# cogs/sounding_utils.py
"""
Utility functions for the sounding cog:
- Location resolution (city, radar site, RAOB station)
- Nearest station lookup
- SounderPy data fetch and plot generation
- User preference persistence
"""

import asyncio
import contextlib
import io
import logging
import os
import re
import sys
import uuid
from datetime import datetime, timedelta, timezone
from functools import partial
from typing import Awaitable, Callable, Optional

import aiohttp
import matplotlib
import numpy as np
import pandas as pd
from metpy.units import units

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402  # must follow matplotlib.use()

# Suppress SounderPy's startup banner by redirecting stdout during import.
_stdout = sys.stdout
sys.stdout = io.StringIO()
try:
    import sounderpy as spy  # noqa: E402  # silenced banner import
finally:
    sys.stdout = _stdout

from utils.geo import find_nearest_indices, haversine  # noqa: E402
from utils.http import (  # noqa: E402
    CircuitOpenError,
    circuit_breaker,
    ensure_session,
    http_get_json,
)
from utils.state_store import get_state, set_state  # noqa: E402  # follows sounderpy import

logger = logging.getLogger("spc_bot")

RAOB_STATIONS_URL = (
    "https://raw.githubusercontent.com/kylejgillett/sounderpy/main/src/RAOB-STATIONS.txt"
)
NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
USER_AGENT = "spc-bot-sounding/1.0"

# Cache the station list in memory so we don't fetch it every time
_station_cache: Optional[pd.DataFrame] = None
_station_cache_lock: asyncio.Lock = asyncio.Lock()


# ── User preferences ──────────────────────────────────────────────────────────


async def get_user_dark_mode(user_id: int) -> bool:
    """Get user dark mode preference from DB."""
    try:
        raw = await get_state(f"sounding_dark_{user_id}")
        return raw == "1" if raw is not None else False
    except Exception as e:
        logger.debug(f"[SOUNDING] Dark mode lookup failed for {user_id}: {e}")
        return False


async def set_user_dark_mode(user_id: int, dark: bool):
    """Save user dark mode preference to DB."""
    try:
        await set_state(f"sounding_dark_{user_id}", "1" if dark else "0")
    except Exception as e:
        logger.warning(f"[SOUNDING] Failed to save dark mode pref: {e}")


# ── Station list ──────────────────────────────────────────────────────────────


async def get_raob_stations() -> pd.DataFrame:
    """Fetch and cache the RAOB station list."""
    global _station_cache
    if _station_cache is not None:
        return _station_cache

    async with _station_cache_lock:
        if _station_cache is not None:
            return _station_cache
        loop = asyncio.get_running_loop()
        df = await loop.run_in_executor(None, _fetch_stations)
        _station_cache = df
    return _station_cache


def _compute_params_text(clean_data: dict) -> Optional[str]:
    """Worker function — runs in a process pool.  Extracts thermodynamic and
    kinematic parameters with the Rust kernel, plus the composites only
    SounderPy/SHARPpy computes (STP, SCP, DCAPE, ..., 1-5 s)."""

    def _fmt_val(val, unit="", digits=0):
        val = getattr(val, "magnitude", val)
        if val is None:
            return "N/A"
        if hasattr(val, "mask") and val.mask:
            return "N/A"
        if str(val) == "--":
            return "N/A"
        try:
            if isinstance(val, (int, float)):
                if not np.isfinite(val):
                    return "N/A"
                return f"{float(val):.{digits}f}" + (f" {unit}" if unit else "")
            return str(val)
        except (ValueError, TypeError):
            return "N/A"

    thermo: dict = {}
    kinematics: dict = {}

    # ── Fast path: try the Rust kernel ─────────────────────────────────
    try:
        from spc_rust_core import compute_thermo_params

        def _extract(key):
            v = clean_data[key]
            return list(v.m) if hasattr(v, "m") else list(v)

        p = _extract("p")
        t = _extract("T")
        td = _extract("Td")
        u = _extract("u")
        v = _extract("v")
        z = _extract("z")

        result = compute_thermo_params(p, t, td, u, v, z)
        if result:
            thermo = {
                "sbcape": result.get("sbcape"),
                "sbcin": result.get("sbcin"),
                "mucape": result.get("mucape"),
                "mucin": result.get("mucin"),
                "mlcape": result.get("mlcape"),
                "mlcin": result.get("mlcin"),
                "sb3cape": result.get("sb3cape"),
                "mu3cape": result.get("mu3cape"),
                "sb_lcl_p": result.get("sb_lcl_p"),
                "lr_03km": result.get("lr_03km"),
                "lr_36km": result.get("lr_36km"),
            }
            kinematics = {
                "shear_0_to_1000": result.get("shear_0_to_1000"),
                "shear_0_to_6000": result.get("shear_0_to_6000"),
                "srh_0_to_1000": result.get("srh_0_to_1000"),
                "srh_0_to_3000": result.get("srh_0_to_3000"),
            }
            logger.debug("[SOUNDING] Rust thermo params computed")
    except Exception as e:
        logger.debug(f"[SOUNDING] Rust thermo params failed: {e}")

    # ── SounderPy/SHARPpy: composites the Rust kernel does not compute, or
    # everything when the kernel failed ───────────────────────────────
    try:
        import sounderpy as spy

        with contextlib.redirect_stdout(io.StringIO()):
            params = spy.sounding_params(clean_data).calc()
        # Kernel values win even when empty: that means the profile does not
        # reach the layer, and SounderPy may extrapolate there.
        thermo = {**params["thermo"], **thermo}
        kinematics = {**params["kinem"], **kinematics}
    except Exception as e:
        logger.warning(f"[SOUNDING] SounderPy parameters failed: {type(e).__name__}: {e}")
        if not thermo:
            return None

    summary = "SOUNDING PARAMETERS:\n\n"
    summary += "--- THERMODYNAMICS ---\n"

    summary += f"SBCAPE: {_fmt_val(thermo.get('sbcape'), 'J/kg')} | "
    summary += f"MUCAPE: {_fmt_val(thermo.get('mucape'), 'J/kg')} | "
    summary += f"MLCAPE: {_fmt_val(thermo.get('mlcape'), 'J/kg')}\n"
    summary += f"SB 0-3km CAPE: {_fmt_val(thermo.get('sb3cape'), 'J/kg')} | "
    summary += f"MU 0-3km CAPE: {_fmt_val(thermo.get('mu3cape'), 'J/kg')}\n"
    summary += f"SBCIN: {_fmt_val(thermo.get('sbcin'), 'J/kg')} | "
    summary += f"MUCIN: {_fmt_val(thermo.get('mucin'), 'J/kg')}\n"
    summary += f"DCAPE: {_fmt_val(thermo.get('dcape'), 'J/kg')} | "
    summary += f"MUECAPE: {_fmt_val(thermo.get('mu_ecape'), 'J/kg')}\n"
    summary += f"SB LCL Pressure: {_fmt_val(thermo.get('sb_lcl_p'), 'hPa')} | "
    summary += f"SB LFC Pressure: {_fmt_val(thermo.get('sb_lfc_p'), 'hPa')}\n"
    summary += f"Lapse Rate (0-3km): {_fmt_val(thermo.get('lr_03km'), 'K/km', 1)} | "
    summary += f"Lapse Rate (3-6km): {_fmt_val(thermo.get('lr_36km'), 'K/km', 1)}\n\n"

    summary += "--- KINEMATICS ---\n"
    eil = [_fmt_val(edge) for edge in kinematics.get("eil_z") or ()]
    eil_text = f"{eil[0]}-{eil[1]} m AGL" if len(eil) == 2 and "N/A" not in eil else "N/A"
    summary += f"Effective Inflow Layer (EIL): {eil_text}\n"
    summary += f"Bulk Shear (0-1km): {_fmt_val(kinematics.get('shear_0_to_1000'), 'kts')} | "
    summary += f"Bulk Shear (0-6km): {_fmt_val(kinematics.get('shear_0_to_6000'), 'kts')}\n"
    summary += f"SRH (0-1km): {_fmt_val(kinematics.get('srh_0_to_1000'), 'm²/s²')} | "
    summary += f"SRH (0-3km): {_fmt_val(kinematics.get('srh_0_to_3000'), 'm²/s²')}\n"
    summary += f"STP (Effective): {_fmt_val(kinematics.get('eil_stp'), digits=1)} | "
    summary += f"SCP: {_fmt_val(kinematics.get('eil_scp'), digits=1)}\n"

    return summary


async def get_sounding_params_text(
    clean_data: dict, cache_key: Optional[str] = None
) -> Optional[str]:
    """Extract thermodynamic/kinematic parameters for AI analysis.

    Checks the product cache first (keyed on ``cache_key``), then falls back
    to running the heavy MetPy computation in the sounding process pool so it
    never blocks the asyncio event loop. Result is cached for 1 hour."""
    if cache_key:
        try:
            from utils.state_store import get_product_cache

            cached = await get_product_cache(f"raw_text_{cache_key}")
            if cached:
                return cached
        except Exception:
            pass

    try:
        from utils.worker_pool import run_sounding_task

        result = await run_sounding_task(_compute_params_text, clean_data, timeout=30.0)
    except Exception as e:
        logger.debug(f"[SOUNDING] Failed to compute parameters for AI: {e}")
        return None

    if cache_key and result:
        try:
            from utils.state_store import set_product_cache

            await set_product_cache(f"raw_text_{cache_key}", result, ttl=3600)
        except Exception:
            pass

    return result


def _fetch_stations() -> pd.DataFrame:
    df = pd.read_csv(
        RAOB_STATIONS_URL,
        skiprows=8,
        sep=",",
        names=["WMO", "ICAO", "NAME", "LOC", "EL", "LAT", "A", "LON", "B", "X"],
        skipinitialspace=True,
    )
    df = df[pd.to_numeric(df["LAT"], errors="coerce").notna()].copy()

    # Strip string columns once at load so lookups never need per-call .strip()
    df["ICAO"] = df["ICAO"].str.strip()
    df["NAME"] = df["NAME"].str.strip()
    df["LOC"] = df["LOC"].str.strip()
    df["A"] = df["A"].str.strip()
    df["B"] = df["B"].str.strip()

    # Vectorized hemisphere sign: N/E → +1, S/W → -1
    df["lat"] = np.where(
        df["A"].isin(("N", "E")), df["LAT"].astype(float), -df["LAT"].astype(float)
    )
    df["lon"] = np.where(
        df["B"].isin(("N", "E")), df["LON"].astype(float), -df["LON"].astype(float)
    )
    return df


def find_nearest_stations(lat: float, lon: float, df: pd.DataFrame, n: int = 3) -> list[dict]:
    """Return the n nearest RAOB stations as a list of dicts."""
    targets = list(zip(df["lat"], df["lon"]))
    nearest_data = find_nearest_indices(lat, lon, targets, n)

    results = []
    for idx, dist_km in nearest_data:
        row = df.iloc[idx]
        # Columns are pre-stripped at station-list load; no per-call .strip() needed
        icao = str(row["ICAO"])
        results.append(
            {
                "icao": icao if icao != "----" else None,
                "wmo": str(row["WMO"]),
                "name": str(row["NAME"]),
                "loc": str(row["LOC"]),
                "lat": row["lat"],
                "lon": row["lon"],
                "dist_km": round(dist_km, 1),
            }
        )
    return results


# ── Location resolution ───────────────────────────────────────────────────────


async def resolve_location(location: str) -> tuple[float, float, str]:
    """
    Resolve a location string to (lat, lon, description).
    Handles:
    - 4-letter K-site (radar): KTLX
    - RAOB station ID: OUN, KOKC
    - City/keywords: Oklahoma City
    Returns (lat, lon, description) or raises ValueError.
    """
    loc = location.strip().upper()

    # Try as RAOB station first (3-5 chars, all alpha)
    if len(loc) <= 5 and loc.isalpha():
        try:
            stations = await get_raob_stations()
            # Try ICAO match
            match = stations[stations["ICAO"].str.strip() == loc]
            if not match.empty:
                row = match.iloc[0]
                return float(row["lat"]), float(row["lon"]), f"RAOB station {loc}"
        except Exception as e:
            logger.debug(f"[SOUNDING] RAOB lookup for {loc!r} failed: {e}")

        # Try as METAR/radar site (K-prefix 4-letter)
        if len(loc) == 4 and loc.startswith("K"):
            try:
                latlon = await asyncio.get_running_loop().run_in_executor(
                    None, spy.get_latlon, "metar", loc
                )
                return float(latlon[0]), float(latlon[1]), f"radar site {loc}"
            except Exception as e:
                logger.debug(f"[SOUNDING] METAR lookup for {loc!r} failed: {e}")

    # Fall back to Nominatim geocoding
    lat, lon, display = await geocode_city(location)
    return lat, lon, display


async def geocode_city(query: str) -> tuple[float, float, str]:
    """Geocode a city name using Nominatim. Returns (lat, lon, display_name)."""
    from urllib.parse import urlparse

    host = urlparse(NOMINATIM_URL).netloc
    if circuit_breaker.is_open(host):
        raise CircuitOpenError(f"Circuit breaker is open for {host}")
    session = await ensure_session()
    async with session.get(
        NOMINATIM_URL,
        params={"q": query, "format": "json", "limit": 1},
        headers={"User-Agent": USER_AGENT},
        timeout=aiohttp.ClientTimeout(total=10),
    ) as resp:
        data = await resp.json()
        circuit_breaker.record_success(host)

    if not data:
        raise ValueError(
            f"Could not find location: **{query}**\n"
            f"Try a city name, state abbreviation, or a RAOB/radar station code."
        )

    result = data[0]
    # Shorten display name to city, state/country
    display = result.get("display_name", query).split(",")
    display = ", ".join(display[:2]).strip()
    return float(result["lat"]), float(result["lon"]), display


# ── Time resolution ───────────────────────────────────────────────────────────


def parse_sounding_time(time_str: Optional[str]) -> Optional[tuple[str, str, str, str]]:
    """
    Parse a time string like "04-10-2026 00z" or "04-10-2026 12z".
    Returns (year, month, day, hour) or None if not provided.
    """
    if not time_str:
        return None
    time_str = time_str.strip().upper()
    try:
        # Strip the Z
        time_str = time_str.replace("Z", "").strip()
        parts = time_str.split()
        if len(parts) != 2:
            raise ValueError
        date_part, hour_part = parts
        dt = datetime.strptime(date_part, "%m-%d-%Y")
        hour = int(hour_part)
        if not (0 <= hour <= 23):
            raise ValueError("Hour must be 00-23")
        return (
            str(dt.year),
            str(dt.month).zfill(2),
            str(dt.day).zfill(2),
            str(hour).zfill(2),
        )
    except Exception as e:
        raise ValueError(
            f"Invalid time format: **{time_str}**\n"
            f"Use: `MM-DD-YYYY 00z` or `MM-DD-YYYY 12z`\n"
            f"Example: `04-10-2026 12z`"
        ) from e


def get_recent_sounding_times(n: int = 4) -> list[tuple[str, str, str, str]]:
    """
    Return the n most recent 00z/12z sounding times that are in the past.
    """
    now = datetime.now(timezone.utc)
    times = []
    for days_back in range(5):
        for hour in [12, 0]:
            dt = now.replace(hour=hour, minute=0, second=0, microsecond=0) - timedelta(
                days=days_back
            )
            if dt < now:
                times.append(
                    (
                        str(dt.year),
                        str(dt.month).zfill(2),
                        str(dt.day).zfill(2),
                        str(dt.hour).zfill(2),
                    )
                )
            if len(times) >= n:
                return times
    return times


async def get_watch_area_centroid(affected_zones: list) -> tuple[float, float] | None:
    """
    Fetch zone polygons from NWS and return the centroid of the watch area.
    Returns (lat, lon) or None on failure.
    """
    all_lats = []
    all_lons = []

    async with aiohttp.ClientSession(headers={"User-Agent": "spc-bot-sounding/1.0"}) as session:
        for zone_url in affected_zones[:10]:  # cap at 10 zones
            try:
                async with session.get(zone_url, timeout=aiohttp.ClientTimeout(total=5)) as resp:
                    data = await resp.json()
                geometry = data.get("geometry")
                if not geometry:
                    continue
                coords = geometry.get("coordinates", [])
                if geometry["type"] == "Polygon":
                    for lon, lat in coords[0]:
                        all_lats.append(lat)
                        all_lons.append(lon)
                elif geometry["type"] == "MultiPolygon":
                    for polygon in coords:
                        for lon, lat in polygon[0]:
                            all_lats.append(lat)
                            all_lons.append(lon)
            except Exception as e:
                logger.warning(f"[SOUNDING] Zone fetch failed for {zone_url}: {e}")

    if not all_lats:
        return None
    return sum(all_lats) / len(all_lats), sum(all_lons) / len(all_lons)


async def get_md_area_centroid(raw_text: str) -> tuple[float, float] | None:
    """
    Parse the LAT...LON block from SPC MD text and return the centroid.
    Each 8-digit group is latitude then longitude in hundredths of a degree.
    """
    m = re.search(r"LAT\.\.\.LON\s+((?:\d{8}\s*)+)", raw_text, re.MULTILINE)
    if not m:
        return None

    coords_str = re.sub(r"\s+", "", m.group(1))
    lats = []
    lons = []

    for i in range(0, len(coords_str), 8):
        part = coords_str[i : i + 8]
        if len(part) < 8:
            continue
        try:
            lat_raw = int(part[:4])
            lon_raw = int(part[4:])

            lat = lat_raw / 100.0
            lon = lon_raw / 100.0

            # SPC drops the leading 1 west of 100W: 0180 is 101.80W.
            if lon < 50:
                lon += 100

            lats.append(lat)
            lons.append(-lon)
        except Exception as e:
            logger.debug(f"[CENTROID] Coordinate parse failed for part {part!r}: {e}")
            continue

    if not lats:
        return None

    return sum(lats) / len(lats), sum(lons) / len(lons)


# ── IEM sounding functions ────────────────────────────────────────────────────

IEM_RAOB_URL = "https://mesonet.agron.iastate.edu/json/raob.py"

# Per-hour cache: "{station}:{YYYYMMDDHH}" -> (probed_at, result_tuple_or_None)
# Past soundings are immutable — hours > 2 hours old are cached permanently.
# Recent hours (<= 2h) expire after RECENT_HOUR_TTL so a newly-indexed sounding
# is picked up on the next probe.
_HOUR_CACHE: dict = {}
RECENT_HOUR_TTL = 1800  # 30 minutes for recent (<=2h) hours


def _iem_level_is_valid(lv: dict) -> bool:
    """Per-level QC for IEM RAOB data. Rejects levels with physically
    implausible values that produce jagged hodographs or plot crashes."""
    try:
        pres = lv.get("pres")
        tmpc = lv.get("tmpc")
        dwpc = lv.get("dwpc")
        drct = lv.get("drct")
        sknt = lv.get("sknt")
        if pres is None or tmpc is None or dwpc is None or drct is None or sknt is None:
            return False
        pres = float(pres)
        tmpc = float(tmpc)
        dwpc = float(dwpc)
        drct = float(drct)
        sknt = float(sknt)
        if not (1.0 <= pres <= 1100.0):
            return False
        if not (-120.0 <= tmpc <= 60.0):
            return False
        if not (-150.0 <= dwpc <= 60.0) or dwpc > tmpc + 0.5:
            return False
        if not (0.0 <= drct <= 360.0):
            return False
        if not (0.0 <= sknt <= 300.0):
            return False
    except (TypeError, ValueError):
        return False
    return True


def _iem_to_clean_data(
    profile: dict,
    station_id: str,
    station_name: str,
    lat: float,
    lon: float,
    elev: float,
    valid: str,
) -> dict | None:
    """
    Convert IEM RAOB profile dict to SounderPy clean_data format.
    IEM fields: pres, hght, tmpc, dwpc, drct, sknt
    SounderPy fields: p, z, T, Td, u, v, site_info, titles
    """

    raw_count = len(profile) if profile else 0

    # Per-level QC — reject physically implausible values that cause jagged
    # hodographs or downstream plot crashes (issue #87).
    levels = []
    for lv in profile or []:
        has_wind = lv.get("drct") is not None and lv.get("sknt") is not None
        # IEM reports most significant temperature levels without a wind. They
        # carry the inversions and moist layers, so check them as if calm here
        # and fill the wind in from the levels around them below.
        if _iem_level_is_valid(lv if has_wind else {**lv, "drct": 0, "sknt": 0}):
            levels.append({**lv, "has_wind": has_wind})

    if not any(lv["has_wind"] for lv in levels):
        return None

    # Sort by pressure descending (surface → top) and dedupe near-duplicate
    # pressures. IEM sometimes returns multiple wind vectors at the same
    # pressure, which produces starburst hodograph artifacts.
    # Among equal pressures the level with a wind comes first and is kept.
    levels.sort(key=lambda lv: (-float(lv["pres"]), not lv["has_wind"]))
    deduped = []
    last_p = None
    for lv in levels:
        p = float(lv["pres"])
        if last_p is not None and abs(last_p - p) < 0.1:
            continue
        deduped.append(lv)
        last_p = p
    # Wind and height can be interpolated between reported values, not beyond.
    wind_p = [float(lv["pres"]) for lv in deduped if lv["has_wind"]]
    hght_p = [float(lv["pres"]) for lv in deduped if lv.get("hght") is not None]
    if not hght_p:
        return None
    bottom, top = min(wind_p[0], hght_p[0]), max(wind_p[-1], hght_p[-1])
    levels = [lv for lv in deduped if top <= float(lv["pres"]) <= bottom]
    if not levels:
        return None

    if len(levels) < raw_count:
        logger.debug(
            f"[IEM] QC dropped {raw_count - len(levels)}/{raw_count} levels for {station_id}"
        )

    pres = np.array([lv["pres"] for lv in levels], dtype=float)
    tmpc = np.array([lv["tmpc"] for lv in levels], dtype=float)
    dwpc = np.array([lv["dwpc"] for lv in levels], dtype=float)

    # np.interp needs rising x, and height is close to linear in log pressure.
    depth = -np.log(pres)
    reported_hght = [lv for lv in deduped if lv.get("hght") is not None]
    hght = np.interp(
        depth,
        [-np.log(float(lv["pres"])) for lv in reported_hght],
        [float(lv["hght"]) for lv in reported_hght],
    )

    # Convert wind direction/speed to u/v components
    reported_wind = [lv for lv in deduped if lv["has_wind"]]
    wind_depth = [-np.log(float(lv["pres"])) for lv in reported_wind]
    drct = np.array([lv["drct"] for lv in reported_wind], dtype=float)
    sknt = np.array([lv["sknt"] for lv in reported_wind], dtype=float)
    u = np.interp(depth, wind_depth, -sknt * np.sin(np.deg2rad(drct)))
    v = np.interp(depth, wind_depth, -sknt * np.cos(np.deg2rad(drct)))

    # Parse valid time
    try:
        if "Z" in valid:
            dt = datetime.fromisoformat(valid.replace("Z", "+00:00"))
        else:
            # Handle possible alternate formats from IEM
            dt = datetime.strptime(valid, "%Y-%m-%dT%H:%M:%S")
            dt = dt.replace(tzinfo=timezone.utc)

        run_time = [
            str(dt.year),
            str(dt.month).zfill(2),
            str(dt.day).zfill(2),
            f"{dt.hour:02d}:{dt.minute:02d}",
        ]
    except Exception as e:
        logger.debug(f"[IEM] Datetime parse failed for {valid!r}: {e}")
        run_time = ["none", "none", "none", "none"]

    return {
        "p": pres * units("hPa"),
        "z": hght * units("meter"),
        "T": tmpc * units("degC"),
        "Td": dwpc * units("degC"),
        "u": u * units("knot"),
        "v": v * units("knot"),
        "site_info": {
            "site-id": station_id,
            "site-name": station_name,
            "site-lctn": "United States",
            "site-latlon": [lat, lon],
            "site-elv": str(int(elev)) if pd.notna(elev) else "0",
            "source": "RAOB OBSERVED (IEM)",
            "wind-pressures": wind_p,
            "model": "no-model",
            "fcst-hour": "no-fcst-hour",
            "run-time": run_time,
            "valid-time": run_time,
        },
        "titles": {
            "top_title": "RAOB OBSERVED VERTICAL PROFILE",
            "left_title": f"VALID: {run_time[1]}-{run_time[2]}-{run_time[0]} {run_time[3]}Z",
            "right_title": f"{station_id} - {station_name} | {lat:.2f}, {lon:.2f}",
        },
    }


async def fetch_iem_sounding(
    station_id: str,
    year: str,
    month: str,
    day: str,
    hour: str,
    station_name: str = "",
    lat: float = 0,
    lon: float = 0,
    elev: float = 0,
) -> Optional[dict]:
    """
    Fetch a sounding from IEM and convert to SounderPy clean_data format.
    Falls back to SounderPy (Wyoming) if IEM fails.
    """
    # Skip 5-digit WMO IDs as IEM's json/raob.py has a 4-char limit
    if station_id.isdigit() and len(station_id) > 4:
        return None

    ts = f"{year}-{month}-{day}T{hour}:00:00Z"
    url = f"{IEM_RAOB_URL}?station={station_id}&ts={ts}"
    try:
        data = await http_get_json(url, retries=1, timeout=15)
        if not data:
            return None

        profiles = data.get("profiles", [])
        if not profiles or not profiles[0].get("profile"):
            return None

        profile_data = profiles[0]
        clean = _iem_to_clean_data(
            profile_data["profile"],
            station_id=station_id,
            station_name=station_name or station_id,
            lat=lat,
            lon=lon,
            elev=elev,
            valid=profile_data.get("valid", ts),
        )
        if clean:
            logger.debug(f"[IEM] Got sounding for {station_id} at {ts}")
        return clean
    except Exception as e:
        logger.debug(f"[IEM] Failed for {station_id} at {ts}: {e}")
        return None


async def get_available_sounding_times_iem(
    station_id: str,
    hours_back: int = 24,
    any_only: bool = False,
) -> list[tuple[str, str, str, str]]:
    """
    Check IEM for all available sounding times for a station in the last
    N hours.  Returns list of (year, month, day, hour) tuples.

    Uses a per-hour cache: past hours (>2 h old) are cached permanently
    (soundings are immutable once indexed); only the most recent 1-2 hours
    are ever re-probed.  Limits concurrency to 5 simultaneous requests.

    When ``any_only`` is True, stop as soon as one available time is found.
    The nearest-station expansion only needs to know whether a station has
    data, so this avoids probing the full lookback window for every station.
    The returned list is still sorted newest-first (capped at one entry).
    """
    now = datetime.now(timezone.utc)

    # Skip 5-digit WMO IDs — IEM's json/raob.py has a 4-char limit.
    if station_id.isdigit() and len(station_id) > 4:
        return []

    times_to_check = [now - timedelta(hours=h) for h in range(hours_back + 1)]

    # Separate cached from uncached hours
    results: list[tuple[str, str, str, str]] = []
    uncached: list[datetime] = []

    for dt in times_to_check:
        hour_key = f"{station_id}:{dt.strftime('%Y%m%d%H')}"
        if hour_key in _HOUR_CACHE:
            cached_time, cached_tuple = _HOUR_CACHE[hour_key]
            age_hours = (now - dt).total_seconds() / 3600
            if age_hours > 2:
                # Past hour — data is permanent.
                if cached_tuple is not None:
                    results.append(cached_tuple)
                continue
            if (now - cached_time).total_seconds() < RECENT_HOUR_TTL:
                # Recent hour, cache still fresh.
                if cached_tuple is not None:
                    results.append(cached_tuple)
                continue
        uncached.append(dt)

    # any_only: a cached hit is already enough — skip probing entirely.
    if any_only and results:
        results.sort(key=lambda x: (x[0], x[1], x[2], x[3]), reverse=True)
        return results[:1]

    if not uncached:
        results.sort(key=lambda x: (x[0], x[1], x[2], x[3]), reverse=True)
        return results[:1] if any_only else results

    # Shared "first hit found" event: once any_only has what it needs, later
    # hours skip their probes instead of checking every hour in the window.
    hit_event = asyncio.Event()

    async def check_hour(dt: datetime, semaphore: asyncio.Semaphore) -> Optional[tuple]:
        if any_only and hit_event.is_set():
            return None
        async with semaphore:
            # Re-check after acquiring the semaphore: a queued task must not
            # issue an HTTP probe once another task has recorded a hit.
            if any_only and hit_event.is_set():
                return None
            ts = dt.strftime("%Y-%m-%dT%H:00:00Z")
            url = f"{IEM_RAOB_URL}?station={station_id}&ts={ts}"
            hour_key = f"{station_id}:{dt.strftime('%Y%m%d%H')}"
            try:
                data = await http_get_json(url, retries=1, timeout=8)
                if not data:
                    _HOUR_CACHE[hour_key] = (now, None)
                    return None
                profiles = data.get("profiles", [])
                if profiles and profiles[0].get("profile"):
                    result = (
                        str(dt.year),
                        str(dt.month).zfill(2),
                        str(dt.day).zfill(2),
                        str(dt.hour).zfill(2),
                    )
                    _HOUR_CACHE[hour_key] = (now, result)
                    if any_only:
                        hit_event.set()
                    return result
                _HOUR_CACHE[hour_key] = (now, None)
            except Exception as e:
                logger.debug(f"[SOUNDING] IEM probe failed for {station_id}: {e}")
            return None

    semaphore = asyncio.Semaphore(5)
    new_results = await asyncio.gather(*[check_hour(dt, semaphore) for dt in uncached])
    for r in new_results:
        if r is not None:
            results.append(r)
            if any_only:
                break

    # Prune stale cache entries if total grows too large
    if len(_HOUR_CACHE) > 5000:
        stale = [
            k for k, (ts, _) in _HOUR_CACHE.items() if (now - ts).total_seconds() >= RECENT_HOUR_TTL
        ]
        for k in stale:
            del _HOUR_CACHE[k]

    results.sort(key=lambda x: (x[0], x[1], x[2], x[3]), reverse=True)
    return results[:1] if any_only else results


# ── ACARS functions ───────────────────────────────────────────────────────────

_ACARS_STATION_COORDS: dict = {}


async def get_acars_profiles_near(
    lat: float,
    lon: float,
    max_dist_km: float = 400,
    hours_back: int = 3,
) -> list[dict]:
    """
    Find available ACARS profiles near a location.
    Returns list of dicts sorted by distance.
    """
    # sounderpy import is deferred: importing it eagerly triggers
    # network I/O (station list fetch) that we want to avoid at startup.
    import sounderpy as spy  # noqa: PLC0415

    now = datetime.now(timezone.utc)
    results = []
    seen_airports = set()

    for h_back in range(hours_back + 1):
        check_time = now - timedelta(hours=h_back)
        year = check_time.strftime("%Y")
        month = check_time.strftime("%m")
        day = check_time.strftime("%d")
        hour = check_time.strftime("%H")

        try:
            loop = asyncio.get_running_loop()
            acars = await loop.run_in_executor(
                None, partial(spy.acars_data, year, month, day, hour)
            )
            profiles = await loop.run_in_executor(None, acars.list_profiles)
        except Exception as e:
            logger.debug(f"[ACARS] No profiles for {year}/{month}/{day} {hour}z: {e}")
            continue

        for profile_id in profiles:
            airport_code = profile_id.split("_")[0]
            if airport_code in seen_airports:
                continue

            airport_latlon = _ACARS_STATION_COORDS.get(airport_code)
            if airport_latlon is None:
                try:
                    # ACARS uses 3-letter codes; get_latlon needs K prefix for US airports
                    metar_code = airport_code if len(airport_code) == 4 else "K" + airport_code
                    latlon = await loop.run_in_executor(
                        None, partial(spy.get_latlon, "metar", metar_code)
                    )
                    airport_latlon = (float(latlon[0]), float(latlon[1]))
                    _ACARS_STATION_COORDS[airport_code] = airport_latlon
                except Exception as e:
                    logger.debug(f"[ACARS] Airport lookup failed for {airport_code!r}: {e}")
                    continue

            dist = haversine(lat, lon, airport_latlon[0], airport_latlon[1])
            if dist <= max_dist_km:
                seen_airports.add(airport_code)
                time_part = profile_id.split("_")[1] if "_" in profile_id else hour + "00"
                # High-precision deduplication key used by SoundingCog
                pkey = f"acars:{airport_code}:{year}{month}{day}_{time_part}z"
                results.append(
                    {
                        "profile_id": profile_id,
                        "airport": airport_code,
                        "name": airport_code,
                        "lat": airport_latlon[0],
                        "lon": airport_latlon[1],
                        "dist_km": round(dist, 1),
                        "year": year,
                        "month": month,
                        "day": day,
                        "acars_hour": hour,
                        "pkey": pkey,
                        "time_label": f"{time_part[:2]}:{time_part[2:]}z"
                        if len(time_part) >= 4
                        else f"{time_part}z",
                    }
                )

    results.sort(key=lambda x: x["dist_km"])
    return results[:5]


async def get_acars_profiles_in_polygon(
    polygon,
    hours_back: int = 3,
    max_results: int = 25,
) -> list[dict]:
    """Find ACARS profiles whose airport sits inside ``polygon`` (EPSG:4326).

    Mirrors :func:`get_acars_profiles_near` but filters by polygon
    membership instead of distance. Used on MDT/HIGH risk days to sweep
    every airport inside the (buffered) categorical polygon — RAOB
    coverage alone misses the convective boundary layer detail that
    ACARS provides at hub airports.

    ``polygon`` should already include any desired buffer.
    """
    if polygon is None:
        return []

    import sounderpy as spy  # noqa: PLC0415

    from utils.spc_outlook import is_inside_polygon

    now = datetime.now(timezone.utc)
    results: list[dict] = []
    seen_airports: set[str] = set()

    for h_back in range(hours_back + 1):
        check_time = now - timedelta(hours=h_back)
        year = check_time.strftime("%Y")
        month = check_time.strftime("%m")
        day = check_time.strftime("%d")
        hour = check_time.strftime("%H")

        try:
            loop = asyncio.get_running_loop()
            acars = await loop.run_in_executor(
                None, partial(spy.acars_data, year, month, day, hour)
            )
            profiles = await loop.run_in_executor(None, acars.list_profiles)
        except Exception as e:
            logger.debug(f"[ACARS] No profiles for {year}/{month}/{day} {hour}z: {e}")
            continue

        for profile_id in profiles:
            airport_code = profile_id.split("_")[0]
            if airport_code in seen_airports:
                continue

            airport_latlon = _ACARS_STATION_COORDS.get(airport_code)
            if airport_latlon is None:
                try:
                    metar_code = airport_code if len(airport_code) == 4 else "K" + airport_code
                    latlon = await loop.run_in_executor(
                        None, partial(spy.get_latlon, "metar", metar_code)
                    )
                    airport_latlon = (float(latlon[0]), float(latlon[1]))
                    _ACARS_STATION_COORDS[airport_code] = airport_latlon
                except Exception as e:
                    logger.debug(f"[ACARS] Airport lookup failed for {airport_code!r}: {e}")
                    continue

            if is_inside_polygon(airport_latlon[0], airport_latlon[1], polygon):
                seen_airports.add(airport_code)
                time_part = profile_id.split("_")[1] if "_" in profile_id else hour + "00"
                # High-precision deduplication key used by SoundingCog
                pkey = f"acars:{airport_code}:{year}{month}{day}_{time_part}z"
                results.append(
                    {
                        "profile_id": profile_id,
                        "airport": airport_code,
                        "name": airport_code,
                        "lat": airport_latlon[0],
                        "lon": airport_latlon[1],
                        "year": year,
                        "month": month,
                        "day": day,
                        "acars_hour": hour,
                        "pkey": pkey,
                        "time_label": f"{time_part[:2]}:{time_part[2:]}z"
                        if len(time_part) >= 4
                        else f"{time_part}z",
                    }
                )
            if len(results) >= max_results:
                return results

    return results


def _fsl_valid_time(text: str) -> Optional[datetime]:
    """Valid time from the FSL header line: type, hour, day, month name, year."""
    m = re.search(r"^\s*\d+\s+(\d{1,2})\s+(\d{1,2})\s+([A-Za-z]{3})\s+(\d{4})\s*$", text, re.M)
    if not m:
        return None
    try:
        return datetime.strptime(" ".join(m.groups()), "%H %d %b %Y")
    except ValueError:
        return None


def _fsl_to_clean_data(
    text: str,
    station_id: str,
    station_name: str,
    lat: float,
    lon: float,
    elev: float,
    run_time: list[str],
) -> Optional[dict]:
    """Parse GSL 'FSL' format ASCII text into SounderPy clean_data."""
    lines = text.splitlines()
    levels = []

    surface_p = None

    # FSL format data lines (4 mandatory, 5 significant, 6 wind, 9 surface) have 7 fields:
    # Type, Pressure (1/10 mb), Height (m), Temp (1/10 C), Dewpt (1/10 C), Wind Dir (deg), Wind Spd (kt)
    for line in lines:
        parts = line.split()
        if len(parts) < 7:
            continue
        try:
            ltype = int(parts[0])
            if ltype not in (4, 5, 6, 9):
                continue

            p_raw = int(parts[1])
            z_raw = int(parts[2])
            t_raw = int(parts[3])
            td_raw = int(parts[4])
            wdir_raw = int(parts[5])
            wspd_raw = int(parts[6])

            if p_raw == 99999 or z_raw == 99999:
                continue
            if ltype == 9:
                surface_p = p_raw / 10.0

            levels.append(
                {
                    "pres": p_raw / 10.0,
                    "hght": float(z_raw),
                    "tmpc": t_raw / 10.0 if t_raw != 99999 else np.nan,
                    "dwpc": td_raw / 10.0 if td_raw != 99999 else np.nan,
                    "drct": float(wdir_raw) if wdir_raw != 99999 else np.nan,
                    "sknt": float(wspd_raw) if wspd_raw != 99999 else np.nan,
                }
            )
        except (ValueError, IndexError):
            continue

    if surface_p is not None:
        # Mandatory levels are listed even when they are below the ground.
        levels = [lv for lv in levels if lv["pres"] <= surface_p]

    if not levels:
        return None

    # Standardize: sort descending pressure and deduplicate near-duplicate pressures
    levels.sort(key=lambda lv: lv["pres"], reverse=True)
    deduped = []
    last_p = None
    for lv in levels:
        if last_p is not None and abs(last_p - lv["pres"]) < 0.1:
            continue
        deduped.append(lv)
        last_p = lv["pres"]
    levels = deduped

    pres = np.array([lv["pres"] for lv in levels])
    hght = np.array([lv["hght"] for lv in levels])
    tmpc = np.array([lv["tmpc"] for lv in levels])
    dwpc = np.array([lv["dwpc"] for lv in levels])
    drct = np.array([lv["drct"] for lv in levels])
    sknt = np.array([lv["sknt"] for lv in levels])

    # Wind components
    u = -sknt * np.sin(np.deg2rad(drct))
    v = -sknt * np.cos(np.deg2rad(drct))

    return {
        "p": pres * units("hPa"),
        "z": hght * units("meter"),
        "T": tmpc * units("degC"),
        "Td": dwpc * units("degC"),
        "u": u * units("knot"),
        "v": v * units("knot"),
        "site_info": {
            "site-id": station_id,
            "site-name": station_name,
            "site-lctn": "United States",
            "site-latlon": [lat, lon],
            "site-elv": str(int(elev)) if pd.notna(elev) else "0",
            "source": "RAOB OBSERVED (GSL)",
            "model": "no-model",
            "fcst-hour": "no-fcst-hour",
            "run-time": run_time,
            "valid-time": run_time,
        },
        "titles": {
            "top_title": "RAOB OBSERVED VERTICAL PROFILE",
            "left_title": f"VALID: {run_time[1]}-{run_time[2]}-{run_time[0]} {run_time[3]}Z",
            "right_title": f"{station_id} - {station_name} | {lat:.2f}, {lon:.2f}",
        },
    }


async def fetch_gsl_sounding(
    station_id: str,
    year: str,
    month: str,
    day: str,
    hour: str,
    station_name: str = "",
    lat: float = 0,
    lon: float = 0,
    elev: float = 0,
) -> Optional[dict]:
    """
    Fetch a sounding from NOAA/GSL and convert to SounderPy clean_data format.
    Uses the rucsoundings.noaa.gov ASCII 'FSL' format.
    """
    month_map = {
        "01": "JAN",
        "02": "FEB",
        "03": "MAR",
        "04": "APR",
        "05": "MAY",
        "06": "JUN",
        "07": "JUL",
        "08": "AUG",
        "09": "SEP",
        "10": "OCT",
        "11": "NOV",
        "12": "DEC",
    }
    month_name = month_map.get(month, "JAN")

    url = (
        "https://rucsoundings.noaa.gov/get_raobs.cgi?"
        f"data_source=RAOB&latest=latest&start_year={year}&"
        f"start_month_name={month_name}&start_mday={day}&"
        f"start_hour={hour}&start_min=0&n_hrs=1.0&fcst_len=0&"
        f"select_mdstns={station_id}&fsl_data_last=yes"
    )

    try:
        from utils.http import http_get_text

        text = await http_get_text(url, retries=1, timeout=15)
        if not text or "No data available" in text:
            return None

        # The server may answer with its latest sounding instead of ours.
        valid = _fsl_valid_time(text)
        wanted = datetime(int(year), int(month), int(day), int(hour))
        if valid is not None and abs(valid - wanted) > timedelta(hours=1):
            logger.debug(f"[GSL] {station_id}: asked for {wanted}, got {valid}")
            return None

        clean = _fsl_to_clean_data(
            text,
            station_id,
            station_name or station_id,
            lat,
            lon,
            elev,
            [year, month, day, f"{hour}:00"],
        )
        if clean:
            logger.debug(f"[GSL] Got sounding for {station_id} at {year}-{month}-{day} {hour}z")
        return clean
    except Exception as e:
        logger.debug(f"[GSL] Failed for {station_id} at {hour}z: {e}")
        return None


async def fetch_acars_sounding(
    profile_id: str,
    year: str,
    month: str,
    day: str,
    hour: str,
) -> Optional[dict]:
    """Fetch an ACARS sounding profile and return SounderPy clean_data."""
    import sounderpy as spy  # noqa: PLC0415  # deferred; see fetch_sounding

    loop = asyncio.get_running_loop()
    try:
        acars = await loop.run_in_executor(None, lambda: spy.acars_data(year, month, day, hour))
        await loop.run_in_executor(None, acars.list_profiles)
        clean_data = await loop.run_in_executor(None, lambda: acars.get_profile(profile_id))
        if validate_sounding_data(clean_data, min_levels=8):  # ACARS needs a bit more depth
            return clean_data
        logger.warning(f"[ACARS] Profile {profile_id} failed validation (shallow or empty)")
        return None
    except Exception as e:
        logger.warning(f"[ACARS] Fetch failed for {profile_id}: {e}")
        return None


# ── SounderPy fetch and plot ──────────────────────────────────────────────────


async def get_available_sounding_times(
    station_id: str,
    hours_back: int = 24,
    any_only: bool = False,
) -> list[tuple[str, str, str, str]]:
    """
    Unified availability check: Try IEM first, fall back to a direct
    Wyoming/GSL probe for standard hours.

    When ``any_only`` is True, return as soon as the first available time is
    found (used by the /sounding nearest-station expansion).
    """
    # 1. Try IEM (Fastest, covers all hours)
    avail = await get_available_sounding_times_iem(station_id, hours_back, any_only=any_only)
    if avail:
        return avail

    # 2. Try Wyoming Probe for standard hours (00z/12z)
    # This is needed for international stations like SBSM that aren't in IEM.
    # US/Canada domestic stations (K/P/C prefix) are fully covered by IEM — skip
    # the probe for them to avoid slow full-chain fetches when IEM has no data.
    if station_id and (station_id[0].upper() in ("K", "P", "C") or station_id.isdigit()):
        return []

    probe_times = get_recent_sounding_times(n=max(2, (hours_back // 12) + 1))

    # Filter probe times to only those within hours_back
    now = datetime.now(timezone.utc)
    valid_probe_times = []
    for y, mo, d, h in probe_times:
        dt = datetime(int(y), int(mo), int(d), int(h), tzinfo=timezone.utc)
        if (now - dt).total_seconds() / 3600 <= hours_back:
            valid_probe_times.append((y, mo, d, h))

    if not valid_probe_times:
        return []

    if any_only:
        # Sequential probe; stop at the first hit.  Only reached for
        # non-CONUS stations, and valid_probe_times is small.
        for y, mo, d, h in valid_probe_times:
            res = await fetch_sounding(station_id, y, mo, d, h)
            if res is not None:
                return [(y, mo, d, h)]
        return []

    # Parallel probe Wyoming/GSL
    results = await asyncio.gather(
        *[fetch_sounding(station_id, y, mo, d, h) for y, mo, d, h in valid_probe_times]
    )

    return [valid_probe_times[i] for i, res in enumerate(results) if res is not None]


async def filter_stations_with_data(
    stations: list[dict],
    hours_back: int = 24,
    any_only: bool = True,
    batch_size: Optional[int] = None,
) -> list[dict]:
    """
    Check each station in parallel for available sounding data.
    Uses unified availability check (IEM + Wyoming probe).

    ``hours_back`` controls the lookback window.  ``any_only`` stops probing a
    station as soon as one available time is found — every caller only cares
    whether data exists, and the per-hour detail is fetched separately.

    ``batch_size`` bounds how many stations are probed concurrently: without it
    the whole list fires via a single ``asyncio.gather`` (fine for the fixed
    6-station callers, but the widening /sounding search can reach ~100
    stations, and each station allows up to 5 concurrent probes — batching
    keeps worst-case in-flight IEM requests bounded).
    """

    async def has_data(station: dict) -> tuple[dict, bool]:
        station_id = station.get("icao") or station.get("wmo") or ""
        available = await get_available_sounding_times(
            station_id, hours_back=hours_back, any_only=any_only
        )
        return station, len(available) > 0

    if batch_size is None or len(stations) <= batch_size:
        results = await asyncio.gather(*[has_data(s) for s in stations])
    else:
        results = []
        for i in range(0, len(stations), batch_size):
            chunk = stations[i : i + batch_size]
            results.extend(await asyncio.gather(*[has_data(s) for s in chunk]))
    return [s for s, ok in results if ok]


# ── Progressive nearest-station search ───────────────────────────────────────
# CONUS RAOB stations are ~400 km apart, so the nearest handful can all be
# silent at once (e.g. the three Tucson-area stations nearest KEMX).  The
# /sounding command widens the search through these steps until a station
# with live data is found, so the user always has something to select.  The
# cap protects the IEM/Wyoming probe load when an entire region is quiet.
STATION_EXPANSION_STEPS: tuple[int, ...] = (
    6,
    9,
    12,
    15,
    20,
    25,
    30,
    40,
    50,
    65,
    80,
    100,
)
MAX_VERIFIED_STATIONS = 3


async def find_nearest_stations_with_data(
    lat: float,
    lon: float,
    stations_df: pd.DataFrame,
    max_n: int = 100,
    hours_back: int = 36,
) -> tuple[list[dict], list[dict]]:
    """
    Return (verified, candidates) for the nearest RAOB stations that actually
    have sounding data, widening the search outward until data is found.

    ``verified`` holds up to ``MAX_VERIFIED_STATIONS`` stations with at least
    one available time within ``hours_back``, sorted by distance.  ``candidates``
    is the widest pool searched (used as a last-resort fallback when nothing
    has data).  Returns ([], last_candidates) when even the cap finds nothing.
    """
    n_max = len(stations_df)
    effective = min(max_n, n_max)
    steps = [s for s in STATION_EXPANSION_STEPS if s < effective]
    if steps:
        steps.append(effective)
    else:
        steps = [effective]
    candidates: list[dict] = []
    checked_ids: set[str] = set()
    for n in steps:
        candidates = [
            s
            for s in find_nearest_stations(lat, lon, stations_df, n=n)
            if s.get("icao") or s.get("wmo")
        ]
        # Only re-probe stations added by this step. Stations already checked
        # in an earlier (smaller) window were silent then; within this call the
        # availability result cannot change, so re-probing them wastes requests
        # in exactly the silent-region case this search exists for.
        delta = [s for s in candidates if (s.get("icao") or s.get("wmo")) not in checked_ids]
        verified = []
        if delta:
            verified = await filter_stations_with_data(
                delta, hours_back=hours_back, any_only=True, batch_size=10
            )
            checked_ids.update(
                sid for sid in (s.get("icao") or s.get("wmo") for s in delta) if sid is not None
            )
        if verified:
            return verified[:MAX_VERIFIED_STATIONS], candidates
    return [], candidates


def validate_sounding_data(data: Optional[dict], min_levels: int = 5) -> bool:
    """Check if sounding data dict is valid and has enough levels for plotting."""
    if not data or not isinstance(data, dict):
        return False

    # Check for required SounderPy keys
    for key in ("p", "z", "T", "Td", "u", "v"):
        if key not in data or data[key] is None:
            return False

    # Check level count and array consistency
    try:
        p_len = len(data["p"])
        if p_len < min_levels:
            return False

        for key in ("z", "T", "Td", "u", "v"):
            if len(data[key]) != p_len:
                return False
    except (TypeError, KeyError) as e:
        logger.debug(f"[SOUNDING] Structural validation failed: {e}")
        return False

    # Check for sufficient valid data (prevent crashes in SounderPy/ecape-parcel)
    try:
        # Check if we have at least SOME non-zero wind data (prevent jagged hodographs)
        u_vals = np.asarray(getattr(data["u"], "magnitude", data["u"]), dtype=float)
        v_vals = np.asarray(getattr(data["v"], "magnitude", data["v"]), dtype=float)
        if np.all(np.isnan(u_vals) | (u_vals == 0)) and np.all(np.isnan(v_vals) | (v_vals == 0)):
            return False

        # Check temperature validity (prevent fmin/fmax errors on empty/NaN arrays)
        t_vals = np.asarray(getattr(data["T"], "magnitude", data["T"]), dtype=float)
        if np.all(np.isnan(t_vals)):
            return False
    except (KeyError, TypeError, ValueError) as e:
        logger.debug(f"[SOUNDING] Data validation check failed (accepting): {e}")

    return True


def sounding_quality_warning(data: Optional[dict]) -> Optional[str]:
    """
    Return a short human-readable warning string if the sounding is plottable
    but low-quality (sparse winds or shallow pressure coverage). Returns None
    when data looks healthy. Used to annotate Discord captions rather than
    suppress the plot entirely (issue #87).
    """
    if not data:
        return None
    try:
        u_vals = np.asarray(getattr(data["u"], "magnitude", data["u"]), dtype=float)
        v_vals = np.asarray(getattr(data["v"], "magnitude", data["v"]), dtype=float)
        p_vals = np.asarray(getattr(data["p"], "magnitude", data["p"]), dtype=float)

        finite_wind = np.isfinite(u_vals) & np.isfinite(v_vals) & np.isfinite(p_vals)
        # Judge the reported winds, not the ones interpolated between them.
        reported = data.get("site_info", {}).get("wind-pressures")
        wind_p = np.asarray(reported, dtype=float) if reported else p_vals[finite_wind]
        n_wind = wind_p.size
        if n_wind < 8:
            return f"⚠️ Low-quality data: only {n_wind} valid wind levels — hodograph may be sparse."

        span = float(wind_p.max() - wind_p.min())
        if span < 300.0:
            return f"⚠️ Low-quality data: wind coverage only spans {span:.0f} hPa — hodograph may be shallow."
    except (KeyError, TypeError, ValueError) as e:
        logger.debug(f"[SOUNDING] Quality assessment failed: {e}")
    return None


async def fetch_sounding(
    station_id: str,
    year: str,
    month: str,
    day: str,
    hour: str,
    station_name: str = "",
    lat: float = 0,
    lon: float = 0,
    elev: float = 0,
) -> Optional[dict]:
    """
    Fetch sounding data with multi-source fallback and circuit-awareness.
    Returns clean_data dict or None on failure.

    Strategy:
    1. Standard Hours (00z/12z): Try Wyoming first (cleanest data).
    2. IEM: Try IEM if Wyoming fails or for non-standard hours.
    3. GSL: High-authority redundant fallback if IEM is down or circuit is open.
    """
    loop = asyncio.get_running_loop()

    # 1. Wyoming (Preferred for standard hours)
    if hour in ("00", "12"):
        logger.debug(f"[SOUNDING] Fetching Wyoming for {station_id} {hour}z")
        try:
            # SounderPy retries Wyoming up to 10 times internally — use a
            # dedicated thread pool so leaked threads after a timeout don't
            # clog the default executor shared with ACARS fetches and I/O.
            import concurrent.futures

            wyo_data = await asyncio.wait_for(
                loop.run_in_executor(
                    concurrent.futures.ThreadPoolExecutor(max_workers=1),
                    lambda: spy.get_obs_data(station_id, year, month, day, hour),
                ),
                timeout=20.0,
            )
            if validate_sounding_data(wyo_data):
                logger.debug(f"[SOUNDING] Wyoming success for {station_id} {hour}z")
                return wyo_data
        except asyncio.TimeoutError:
            logger.debug(
                f"[SOUNDING] Wyoming timed out for {station_id} {hour}z, falling through to IEM"
            )
        except Exception as e:
            logger.debug(f"[SOUNDING] Wyoming failed for {station_id} {hour}z: {e}")

    # 2. IEM (Primary source for all other times, fallback for standard hours)
    iem_host = "mesonet.agron.iastate.edu"
    if not circuit_breaker.is_open(iem_host):
        logger.debug(f"[SOUNDING] Fetching IEM for {station_id} {hour}z")
        iem_data = await fetch_iem_sounding(
            station_id,
            year,
            month,
            day,
            hour,
            station_name=station_name,
            lat=lat,
            lon=lon,
            elev=elev,
        )
        if validate_sounding_data(iem_data):
            return iem_data
    else:
        logger.info(f"[SOUNDING] IEM circuit open — skipping to GSL for {station_id}")

    # 3. GSL (High-authority redundant fallback)
    logger.debug(f"[SOUNDING] Fetching GSL fallback for {station_id} {hour}z")
    gsl_data = await fetch_gsl_sounding(
        station_id, year, month, day, hour, station_name=station_name, lat=lat, lon=lon, elev=elev
    )
    if validate_sounding_data(gsl_data):
        return gsl_data

    return None


async def generate_plot(
    clean_data: dict,
    output_path: str,
    dark_mode: bool = False,
    on_start: Optional[Callable[[], Awaitable[None]]] = None,
) -> bool:
    """Generate sounding plot headlessly. Returns True on success.

    Runs in a ProcessPoolExecutor worker so multiple plots can execute in
    parallel without matplotlib thread-safety concerns. Waits for a free
    worker first; ``on_start`` is awaited once the plot begins.
    """
    from utils.worker_pool import run_sounding_task

    # Draw under a private name, so two plots of the same sounding never
    # overwrite each other and a half-written image is never posted.
    draft = f"{output_path}_{uuid.uuid4().hex[:8]}"
    try:
        await run_sounding_task(
            _plot_sync, clean_data, draft, dark_mode, timeout=60.0, on_start=on_start
        )
        os.replace(draft + ".png", output_path + ".png")
        return True
    except asyncio.TimeoutError:
        logger.error(f"[SOUNDING] Plot generation timed out for {output_path}")
        return False
    except ValueError as e:
        # SounderPy/MetPy raise ValueError with "zero-size array to reduction"
        # when upstream data quality is insufficient (issue #87). Treat as a
        # clean failure rather than a crash — validation should have caught
        # this, but guard in case a profile slips through.
        msg = str(e)
        if "zero-size array" in msg or "fmin" in msg or "fmax" in msg:
            logger.warning(f"[SOUNDING] Plot failed due to insufficient data quality: {e}")
            return False
        logger.exception(f"[SOUNDING] Plot generation failed: {e}")
        return False
    except Exception as e:
        logger.exception(f"[SOUNDING] Plot generation failed: {e}")
        return False


def _plot_sync(clean_data: dict, output_path: str, dark_mode: bool):
    """Synchronous plot generation — runs in executor."""
    spy.build_sounding(
        clean_data,
        dark_mode=dark_mode,
        radar=None,
        map_zoom=0,
        save=True,
        filename=output_path,
    )
    plt.close("all")


def _plot_skewt_fast(clean_data: dict, output_path: str, dark_mode: bool):
    """Ultra-fast placeholder Skew-T — T, Td, wind barbs only (~0.2s).
    Used as a fast placeholder while the full SounderPy plot renders."""
    try:
        from metpy.plots import SkewT
        from metpy.units import units
        import matplotlib.pyplot as plt
    except ImportError:
        return _plot_sync(clean_data, output_path, dark_mode)

    import numpy as np

    p, t_arr, td_arr, u_arr, v_arr = (
        np.asarray(clean_data[key].m, dtype=float) for key in ("p", "T", "Td", "u", "v")
    )

    fig = plt.figure(figsize=(7, 7))
    skew = SkewT(fig, rotation=45)
    skew.ax.set_xlim(-40, 50)
    skew.ax.set_ylim(1000, 100)

    skew.plot(p * units.hPa, t_arr * units.degC, "r", linewidth=2, label="T")
    skew.plot(p * units.hPa, td_arr * units.degC, "g", linewidth=2, label="Td")

    has_wind = np.isfinite(p) & np.isfinite(u_arr) & np.isfinite(v_arr)
    barb_p = p[has_wind][::2]
    barb_u = u_arr[has_wind][::2]
    barb_v = v_arr[has_wind][::2]
    if len(barb_p) > 1:
        skew.plot_barbs(barb_p * units.hPa, barb_u * units.knots, barb_v * units.knots)

    skew.ax.legend(loc="lower right", fontsize=9)
    skew.ax.set_title("Loading full plot…", fontsize=10, color="gray", style="italic")

    fig.savefig(output_path, bbox_inches="tight", dpi=72)
    plt.close("all")
