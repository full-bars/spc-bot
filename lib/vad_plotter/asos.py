import json
import logging
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

from utils.geo import haversine as _haversine_km
from utils.http import http_get_bytes

logger = logging.getLogger("spc_bot")


async def fetch_asos_observations(
    radar_lat: float, radar_lon: float, radius_km: float = 150,
) -> list:
    deg = radius_km / 111.0
    url = "https://aviationweather.gov/api/data/metar"
    params = {
        "bbox": f"{radar_lat-deg:.2f},{radar_lon-deg:.2f},{radar_lat+deg:.2f},{radar_lon+deg:.2f}",
        "format": "json",
        "hours": 2,
    }

    # Use aiohttp via our shared utility
    query = "&".join(f"{k}={v}" for k, v in params.items())
    full_url = f"{url}?{query}"

    try:
        content, status = await http_get_bytes(
            full_url,
            headers={"User-Agent": "WxAlertSPCBot/1.0"},
            retries=2,
            timeout=10,
        )
        if status != 200 or not content:
            logger.warning(f"[ASOS] Fetch failed with status {status}")
            return []
        stations = json.loads(content)
    except Exception as e:
        logger.warning(f"[ASOS] Fetch failed: {e}")
        return []
    return stations


def select_asos_surface_wind(stations, radar_lat, radar_lon, vwp_time=None, radius_km=150):
    """Choose the nearest usable observation at the profile time."""
    if vwp_time is None:
        ref_ts = datetime.now(timezone.utc).timestamp()
    else:
        ref_ts = vwp_time.replace(tzinfo=timezone.utc).timestamp()

    best_by_station: Dict[str, Dict[str, Any]] = {}
    for s in stations:
        sid = s.get("icaoId", "")
        obs_ts = s.get("obsTime", 0)
        wdir = s.get("wdir")
        wspd = s.get("wspd")
        lat = s.get("lat")
        lon = s.get("lon")

        if lat is None or lon is None or wdir is None or wspd is None:
            continue
        if str(wdir).upper() == "VRB":
            continue

        if obs_ts > ref_ts + 60:
            continue
        if obs_ts < ref_ts - 5400:
            continue

        dist = _haversine_km(radar_lat, radar_lon, lat, lon)
        if dist > radius_km:
            continue

        if sid not in best_by_station or obs_ts > best_by_station[sid]["obs_ts"]:
            best_by_station[sid] = {
                "obs_ts": obs_ts,
                "wdir": int(wdir),
                "wspd": int(wspd),
                "dist": dist,
                "sid": sid,
            }

    if not best_by_station:
        logger.debug("[ASOS] No stations found with valid wind data")
        return None

    candidates = sorted(best_by_station.values(), key=lambda x: x["dist"])
    best = candidates[0]
    obs_dt = datetime.fromtimestamp(best["obs_ts"], tz=timezone.utc).strftime(
        "%H%M"
    )
    logger.debug(
        f"ASOS surface wind: {best['sid']} {best['wdir']:03d}/{best['wspd']:02d}kt "
        f"({best['dist']:.0f} km, ob time {obs_dt}UTC)"
    )
    return (best["wdir"], best["wspd"], best["sid"])


async def get_asos_surface_wind(
    radar_lat: float, radar_lon: float, vwp_time: Optional[datetime] = None,
    radius_km: float = 150,
) -> Optional[Tuple[int, int, str]]:
    stations = await fetch_asos_observations(radar_lat, radar_lon, radius_km)
    return select_asos_surface_wind(stations, radar_lat, radar_lon, vwp_time, radius_km)
