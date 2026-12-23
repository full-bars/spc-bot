# cogs/sounding.py
"""
Sounding cog — observed RAOB sounding plots via SounderPy.
Supports city names, radar site codes, and RAOB station IDs.
"""

import asyncio
import logging
import os
from datetime import datetime, timezone
from typing import Optional

import discord
import pandas as pd
from discord.ext import commands, tasks

from cogs.sounding_utils import (
    fetch_acars_sounding,
    fetch_sounding,
    filter_stations_with_data,
    find_nearest_stations,
    find_nearest_stations_with_data,
    generate_plot,
    get_acars_profiles_in_polygon,
    get_acars_profiles_near,
    get_available_sounding_times,
    get_available_sounding_times_iem,
    get_md_area_centroid,
    get_raob_stations,
    get_user_dark_mode,
    get_watch_area_centroid,
    haversine,
    parse_sounding_time,
    resolve_location,
    set_user_dark_mode,
)
from cogs.sounding_views import CombinedSoundingView, post_sounding, send_sounding_embed
from config import CACHE_DIR, SOUNDING_CHANNEL_ID
from utils.dedup import yearly_key
from utils.db import get_watch_centroid_cache, set_watch_centroid_cache
from utils.spc_outlook import get_high_risk_polygon, is_inside_polygon
from utils.state_store import (
    clear_sounding_handled_watches,
    get_posted_soundings,
    get_sounding_handled_watches,
    get_state,
    prune_posted_soundings,
    set_state,
)

pd_isna = pd.isna

# Max distance from a watch centroid at which we still consider that watch
# "applicable" to a sounding station. RAOB stations are ~400 km apart
# across the CONUS and a typical watch parallelogram is ~300 km wide, so
# 500 km comfortably covers "this sounding represents the environment
# around the watch" without reaching obviously-unrelated systems.
WATCH_APPLICABLE_RADIUS_KM = 500.0

logger = logging.getLogger("spc_bot")


class SoundingCog(commands.Cog):
    MANAGED_TASK_NAMES = [
        ("auto_sounding_watches", "auto_sounding_watches"),
        ("monitor_special_soundings", "monitor_special_soundings"),
        ("monitor_high_risk_soundings", "monitor_high_risk_soundings"),
    ]

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        # Memoized watch_num → (lat, lon). Centroid resolution is an async
        # fetch over NWS zone geometry; caching avoids N re-fetches when
        # building captions that consider every active watch.
        self._watch_centroids: dict = {}
        # How many zones each centroid was based on. Offices join a watch one
        # by one, so a centroid is worked out again when the list grows.
        self._centroid_zone_counts: dict = {}
        # Guard against cog_load not running (observed in v5.2.0 prod:
        # SQLite had today's persisted dedup state but posts were still
        # being replayed on restart, strongly suggesting cog_load's
        # restore path never populated the in-memory sets). Every
        # auto-post entry point re-checks this and restores lazily if
        # the initial hook was skipped.
        self._restore_attempted = False

    async def _ensure_restored(self) -> None:
        """Idempotent restore — safe to call from any auto-post entry
        point. Covers the case where discord.py's cog_load hook didn't
        fire or was elided, so the first actual post attempt still
        benefits from persisted state."""
        if self._restore_attempted:
            return
        self._restore_attempted = True
        await self.cog_load()

    async def cog_load(self):
        """Restore posted-sounding keys from Upstash/SQLite so a restart
        during active wx doesn't re-post every station/watch combo the
        bot already covered today. Entries from previous UTC days are
        dropped on load."""
        self._restore_attempted = True
        logger.debug("cog_load: restoring dedup state from state_store")

        self.auto_sounding_watches.start()
        self.monitor_special_soundings.start()
        self.monitor_high_risk_soundings.start()

        try:
            # Check if we need to clear handled watches (new day)
            today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            last_date = await get_state("sounding_handled_date")
            if last_date != today:
                logger.info(f"New day {today}, clearing handled watches")
                await clear_sounding_handled_watches()
                await set_state("sounding_handled_date", today)

            # Prune old sounding keys
            await prune_posted_soundings(max_days=2)

            self._posted_watch_soundings = await get_posted_soundings()
            self._handled_watches = await get_sounding_handled_watches()

            logger.info(
                f"Restored {len(self._posted_watch_soundings)} "
                f"posted-sounding keys and {len(self._handled_watches)} "
                f"handled watches for {today}"
            )
        except Exception as e:
            logger.exception(f"Could not restore dedup state: {e}")

    async def _mark_sounding_posted(self, pkey: str):
        """Mark a sounding as posted in memory and persistent store."""
        await self.bot.state.add_posted_sounding(pkey)

    async def _mark_watch_handled(self, watch_num: str):
        """Mark a watch as having soundings handled in memory and persistent store."""
        await self.bot.state.add_sounding_handled_watch(yearly_key(watch_num))

    async def _resolve_watch_centroid(self, watch_num: str, info: dict) -> Optional[tuple]:
        """Memoized centroid lookup for a watch. Returns (lat, lon) or None.

        Check order: in-memory dict → DB cache (12h TTL) → NWS zone HTTP calls.
        """
        zones = info.get("affected_zones", []) if isinstance(info, dict) else []
        known = self._watch_centroids.get(watch_num)
        if known is None:
            known = await get_watch_centroid_cache(watch_num)
        if known:
            self._watch_centroids[watch_num] = known
            if len(zones) <= self._centroid_zone_counts.setdefault(watch_num, len(zones)):
                return known

        if not zones:
            return None
        centroid = await get_watch_area_centroid(zones)
        if centroid:
            self._watch_centroids[watch_num] = centroid
            self._centroid_zone_counts[watch_num] = len(zones)
            await set_watch_centroid_cache(watch_num, centroid)
        return centroid or known

    async def _watches_near(
        self,
        station_lat: float,
        station_lon: float,
        max_km: float = WATCH_APPLICABLE_RADIUS_KM,
    ) -> list:
        """Return [(watch_num, label, distance_km), ...] for every active
        watch whose centroid is within `max_km` of (station_lat, station_lon),
        sorted by watch_num ascending.

        Centroids are resolved lazily and memoized, so a caption that asks
        about three stations for three overlapping watches still only
        fetches each watch's geometry once per process lifetime.
        """
        applicable = []
        active = getattr(self.bot.state, "active_watches", {}) or {}
        for watch_num, info in list(active.items()):
            centroid = await self._resolve_watch_centroid(watch_num, info)
            if not centroid:
                continue
            lat, lon = centroid
            dist = haversine(station_lat, station_lon, lat, lon)
            if dist > max_km:
                continue
            wtype = info.get("type", "SVR") if isinstance(info, dict) else "SVR"
            label = "Tornado" if wtype == "TORNADO" else "SVR"
            applicable.append((watch_num, label, dist))
        applicable.sort(key=lambda x: x[0])
        return applicable

    def _format_watches_caption(
        self, applicable: list, fallback_num: str, fallback_label: str
    ) -> str:
        """Build the 'Near active …' caption fragment. With multiple
        applicable watches this lists all of them; with one (or zero —
        the triggering watch is always in-scope), it degrades to the
        single-watch phrasing we had before."""
        if not applicable:
            return f"Near active {fallback_label} #{fallback_num}"
        if len(applicable) == 1:
            wn, lbl, _ = applicable[0]
            return f"Near active {lbl} Watch #{wn}"
        parts = [f"#{wn} ({lbl})" for wn, lbl, _ in applicable]
        return "Near active watches " + ", ".join(parts)

    async def cog_unload(self):
        self.auto_sounding_watches.cancel()
        self.monitor_special_soundings.cancel()
        self.monitor_high_risk_soundings.cancel()

    @tasks.loop(minutes=15)
    async def monitor_special_soundings(self):
        """
        Background task to monitor for 'special' (non-standard) sounding
        releases near active watches. Standard 00z/12z releases are
        handled by auto_sounding_watches.
        """
        await self.bot.wait_until_ready()
        if not self.bot.state.is_primary:
            return

        active_watches = getattr(self.bot.state, "active_watches", {}) or {}
        if not active_watches:
            return

        await self._ensure_restored()

        try:
            stations_df = await get_raob_stations()
        except Exception as e:
            logger.exception(f"Failed to load station list: {e}")
            return

        channel = self.bot.get_channel(SOUNDING_CHANNEL_ID)
        if not channel:
            return

        # 1. Identify all unique stations near all active watches
        station_targets = {}  # sid -> station_info
        for watch_num, info in active_watches.items():
            centroid = await self._resolve_watch_centroid(watch_num, info)
            if not centroid:
                continue
            lat, lon = centroid
            candidates = find_nearest_stations(lat, lon, stations_df, n=5)
            for s in candidates:
                sid = s.get("icao") or s.get("wmo")
                if sid:
                    station_targets[sid] = s

        if not station_targets:
            return

        # 2. Check IEM availability for all targets concurrently
        async def _check_target(sid, station_info):
            # Check last 18 hours to catch special releases
            avail = await get_available_sounding_times_iem(sid, hours_back=18)
            if not avail:
                return None

            # We check ALL available soundings in the window, not just the newest,
            # in case multiple special releases happened (e.g. 18z then 20z).
            # Claim each key atomically (no await between check and add) so a
            # concurrent monitor_high_risk_soundings tick can't race and double-post.
            to_post = []
            for y, mo, d, h in avail:
                tkey = f"{y}-{mo}-{d}_{h}z"
                pkey = f"raob:{sid}:{tkey}"
                if pkey not in self.bot.state.posted_soundings:
                    await self._mark_sounding_posted(pkey)
                    to_post.append((station_info, sid, y, mo, d, h, tkey, pkey))
            return to_post

        check_results = await asyncio.gather(
            *[_check_target(sid, info) for sid, info in station_targets.items()]
        )

        # Flatten and filter
        all_to_post = []
        for res in check_results:
            if res:
                all_to_post.extend(res)

        if not all_to_post:
            return

        logger.info(f"Found {len(all_to_post)} new sounding(s) near active watches")

        # 3. Process new soundings (Fetch -> Plot -> Send)
        # To avoid flooding, we process them in small batches if there are many
        for i in range(0, len(all_to_post), 3):
            batch = all_to_post[i : i + 3]

            # Fetch
            async def _fetch_mon(station, sid, y, mo, d, h, tkey, pkey):
                data = await fetch_sounding(
                    sid,
                    y,
                    mo,
                    d,
                    h,
                    station_name=station["name"],
                    lat=station["lat"],
                    lon=station["lon"],
                )
                if not data:
                    self.bot.state.posted_soundings.discard(pkey)
                return station, sid, y, mo, d, h, data, pkey

            fetched = await asyncio.gather(*[_fetch_mon(*r) for r in batch])

            # Plot
            plot_jobs = []
            for station, sid, y, mo, d, h, data, pkey in fetched:
                if not data:
                    continue
                opath = os.path.join(CACHE_DIR, f"sounding_{sid}_{y}{mo}{d}_{h}z")
                plot_jobs.append((station, sid, y, mo, d, h, data, opath, pkey))

            if not plot_jobs:
                continue

            plot_results = await asyncio.gather(
                *[generate_plot(data, opath) for *_, data, opath, _ in plot_jobs]
            )

            # Send — roll back dedup claim if plot failed
            for (station, sid, y, mo, d, h, data, opath, pkey), success in zip(
                plot_jobs, plot_results
            ):
                png_path = opath + ".png"
                if not success or not os.path.exists(png_path):
                    self.bot.state.posted_soundings.discard(pkey)
                    continue

                applicable = await self._watches_near(station["lat"], station["lon"])
                # We know there's at least one applicable watch because that's how we found the station
                watches_frag = self._format_watches_caption(applicable, "0000", "Watch")

                time_label = f"{mo}-{d}-{y} {h}z"
                await send_sounding_embed(
                    interaction=None,
                    station_id=sid,
                    label=station["name"],
                    time_label=time_label,
                    dark_mode=False,
                    png_path=png_path,
                    fallback_note=f" | {watches_frag}",
                    clean_data=data,
                    channel=channel,
                    type_label="Special Sounding",
                    autopost_summary=True,
                )
                self.bot.state.last_post_times["sounding"] = datetime.now(timezone.utc)

    @tasks.loop(minutes=15)
    async def monitor_high_risk_soundings(self):
        """Sweep every RAOB station and ACARS airport inside the SPC Day 1
        MDT/HIGH categorical risk area for new soundings.

        On higher-risk days we want maximum atmospheric coverage, not just
        the few stations near each watch centroid. This runs alongside
        ``auto_sounding_watches`` and ``monitor_special_soundings`` —
        shared dedup keys (``raob:`` / ``acars:`` prefixed) prevent
        duplicate posts when a station qualifies via multiple paths.

        Skips immediately when no MDT/HIGH polygon is active.

        The whole body is wrapped in a single try/except: an unhandled
        exception inside a ``tasks.Loop`` body silently terminates the
        loop, and we don't want a single bad station row to disable
        coverage for the rest of the event.
        """
        try:
            await self._tick_high_risk_soundings()
        except Exception as e:
            logger.exception(f"Tick failed: {e}")

    async def _tick_high_risk_soundings(self):
        await self.bot.wait_until_ready()
        if not self.bot.state.is_primary:
            return

        polygon, labels = await get_high_risk_polygon()
        if polygon is None:
            return

        await self._ensure_restored()

        try:
            stations_df = await get_raob_stations()
        except Exception as e:
            logger.exception(f"Failed to load station list: {e}")
            return

        channel = self.bot.get_channel(SOUNDING_CHANNEL_ID)
        if not channel:
            return

        # Filter RAOB stations to those inside the buffered polygon. Use
        # str() coercion (matching find_nearest_stations) because the CSV
        # has NaN for missing ICAO codes and integer WMO codes — neither
        # supports .strip() directly.
        def _clean(val) -> str:
            if val is None:
                return ""
            try:
                if pd_isna(val):
                    return ""
            except (TypeError, ValueError):
                pass
            s = str(val).strip()
            return "" if s.lower() == "nan" or s == "----" else s

        in_area = []
        for _, row in stations_df.iterrows():
            icao = _clean(row.get("ICAO"))
            wmo = _clean(row.get("WMO"))
            sid = icao or wmo
            if not sid:
                continue
            if is_inside_polygon(row["lat"], row["lon"], polygon):
                in_area.append(
                    {
                        "icao": icao,
                        "wmo": wmo,
                        "name": _clean(row.get("NAME")),
                        "lat": row["lat"],
                        "lon": row["lon"],
                    }
                )

        if not in_area:
            logger.debug(f"No RAOB stations inside Day 1 {sorted(labels)} polygon")
            return

        labels_str = "/".join(sorted(labels))
        # Caption prefix mirrors the most severe active level:
        #  {"MDT"}        → "MDT-Risk"
        #  {"HIGH"}       → "High-Risk"
        #  {"MDT","HIGH"} → "High-Risk"  (HIGH dominates; covers both)
        caption_prefix = "High-Risk" if "HIGH" in labels else "MDT-Risk"
        logger.info(f"{labels_str} active — {len(in_area)} RAOB stations inside polygon")

        # ── RAOB sweep ────────────────────────────────────────────────────
        async def _check_station(station):
            sid = station.get("icao") or station.get("wmo")
            avail = await get_available_sounding_times_iem(sid, hours_back=18)
            if not avail:
                return []
            # Claim atomically (no await between check and add) to prevent a
            # concurrent monitor_special_soundings tick from racing on the same key.
            new_times = []
            for y, mo, d, h in avail:
                tkey = f"{y}-{mo}-{d}_{h}z"
                pkey = f"raob:{sid}:{tkey}"
                if pkey not in self.bot.state.posted_soundings:
                    await self._mark_sounding_posted(pkey)
                    new_times.append((station, sid, y, mo, d, h, tkey, pkey))
            return new_times

        per_station = await asyncio.gather(*[_check_station(s) for s in in_area])
        to_post: list = []
        for batch in per_station:
            to_post.extend(batch)

        if to_post:
            logger.info(f"Found {len(to_post)} new RAOB sounding(s) inside {labels_str} polygon")

            # Process in batches of 3 to keep memory and Discord rate-limit happy
            for i in range(0, len(to_post), 3):
                batch = to_post[i : i + 3]

                async def _fetch(station, sid, y, mo, d, h, tkey, pkey):
                    data = await fetch_sounding(
                        sid,
                        y,
                        mo,
                        d,
                        h,
                        station_name=station["name"],
                        lat=station["lat"],
                        lon=station["lon"],
                    )
                    return station, sid, y, mo, d, h, data

                fetched = await asyncio.gather(*[_fetch(*r) for r in batch])

                plot_jobs = []
                for station, sid, y, mo, d, h, data in fetched:
                    if not data:
                        continue
                    opath = os.path.join(CACHE_DIR, f"sounding_{sid}_{y}{mo}{d}_{h}z")
                    plot_jobs.append((station, sid, y, mo, d, h, data, opath))

                if not plot_jobs:
                    continue

                plot_results = await asyncio.gather(
                    *[generate_plot(data, opath) for *_, data, opath in plot_jobs]
                )

                for (station, sid, y, mo, d, h, data, opath), success in zip(
                    plot_jobs, plot_results
                ):
                    png_path = opath + ".png"
                    if not success or not os.path.exists(png_path):
                        continue

                    time_label = f"{mo}-{d}-{y} {h}z"
                    await send_sounding_embed(
                        interaction=None,
                        station_id=sid,
                        label=station["name"],
                        time_label=time_label,
                        dark_mode=False,
                        png_path=png_path,
                        fallback_note=f" | Inside SPC Day 1 {labels_str} risk area",
                        clean_data=data,
                        channel=channel,
                        type_label=f"{caption_prefix} Sounding",
                        autopost_summary=True,
                    )
                    self.bot.state.last_post_times["sounding"] = datetime.now(timezone.utc)

        # ── ACARS sweep ───────────────────────────────────────────────────
        try:
            acars_in_poly = await get_acars_profiles_in_polygon(
                polygon,
                hours_back=2,
                max_results=15,
                exclude=self.bot.state.posted_soundings,
            )
        except Exception as e:
            logger.warning(f"ACARS poll failed: {e}")
            acars_in_poly = []

        acars_to_post = []
        for p in acars_in_poly:
            pkey = p.get("pkey")
            if pkey and pkey not in self.bot.state.posted_soundings:
                await self._mark_sounding_posted(pkey)
                acars_to_post.append(p)

        if acars_to_post:
            logger.info(
                f"Found {len(acars_to_post)} new ACARS profile(s) inside {labels_str} polygon"
            )

            async def _fetch_acars(p):
                data = await fetch_acars_sounding(
                    p["profile_id"], p["year"], p["month"], p["day"], p["acars_hour"]
                )
                return p, data

            for i in range(0, len(acars_to_post), 3):
                batch = acars_to_post[i : i + 3]
                fetched = await asyncio.gather(*[_fetch_acars(p) for p in batch])

                acars_plot_jobs = []
                for p, data in fetched:
                    if not data:
                        continue
                    opath = os.path.join(
                        CACHE_DIR,
                        f"acars_{p['airport']}_{p['year']}{p['month']}{p['day']}_{p['acars_hour']}z",
                    )
                    acars_plot_jobs.append((p, data, opath))

                if not acars_plot_jobs:
                    continue

                acars_results = await asyncio.gather(
                    *[generate_plot(data, opath) for _, data, opath in acars_plot_jobs]
                )

                for (p, data, opath), success in zip(acars_plot_jobs, acars_results):
                    png_path = opath + ".png"
                    if not success or not os.path.exists(png_path):
                        continue

                    await send_sounding_embed(
                        interaction=None,
                        station_id=p["airport"],
                        label=p["airport"],
                        time_label=p["time_label"],
                        dark_mode=False,
                        png_path=png_path,
                        fallback_note=f" | Inside SPC Day 1 {labels_str} risk area",
                        clean_data=data,
                        channel=channel,
                        is_acars=True,
                        type_label=f"{caption_prefix} ACARS",
                        autopost_summary=True,
                    )
                    self.bot.state.last_post_times["sounding"] = datetime.now(timezone.utc)

    @monitor_high_risk_soundings.after_loop
    async def after_high_risk_loop(self):
        if self.monitor_high_risk_soundings.is_being_cancelled():
            return
        task = self.monitor_high_risk_soundings.get_task()
        try:
            exc = task.exception() if task else None
        except Exception:
            exc = None
        if exc:
            logger.error(
                f"[TASK] monitor_high_risk_soundings stopped: {type(exc).__name__}: {exc}",
                exc_info=exc,
            )

    async def prewarm_soundings_for_md(self, md_num: str, raw_text: str):
        """
        Background task to 'warm' the cache for soundings near an MD.
        Triggered when MesoscaleCog detects a high probability of watch issuance.
        """
        centroid = await get_md_area_centroid(raw_text)
        if not centroid:
            logger.debug(f"[SOUNDING-PREWARM] No centroid for MD #{md_num}")
            return

        lat, lon = centroid
        logger.info(f"[SOUNDING-PREWARM] Warming cache for MD #{md_num} at {lat:.2f}, {lon:.2f}")

        try:
            stations_df = await get_raob_stations()
        except Exception as e:
            logger.exception(f"[SOUNDING-PREWARM] Failed to load station list: {e}")
            return

        candidates = find_nearest_stations(lat, lon, stations_df, n=4)
        candidates = [s for s in candidates if s.get("icao") or s.get("wmo")]

        # We don't post, just fetch to fill the internal/disk caches
        for station in candidates:
            station_id = station.get("icao") or station.get("wmo") or ""
            logger.debug(f"[SOUNDING-PREWARM] Pre-fetching IEM availability for {station_id}")
            # This fills the get_available_sounding_times_iem internal cache
            await get_available_sounding_times_iem(station_id, hours_back=24)

    async def post_soundings_for_watch(self, watch_num: str, nws_info: dict, channel):
        """
        Triggered immediately when a new watch is posted.
        Finds nearest RAOB stations using the most recent IEM-available sounding
        time (any hour, not locked to 00z/12z), posts up to 3 RAOB + 2 ACARS.
        """
        await self._ensure_restored()
        if yearly_key(watch_num) in self.bot.state.sounding_handled_watches:
            return

        # Use SOUNDING_CHANNEL_ID if configured, fallback to passed channel.
        # config.py may carry the ID as int or str, so cast for the lookup.
        target_channel = (
            self.bot.get_channel(int(SOUNDING_CHANNEL_ID)) if SOUNDING_CHANNEL_ID else channel
        )

        affected_zones = nws_info.get("affected_zones", []) if isinstance(nws_info, dict) else []
        if not affected_zones:
            logger.warning(f"No affected zones for watch #{watch_num} — skipping")
            return

        await self._mark_watch_handled(watch_num)
        wtype = nws_info.get("type", "SVR") if isinstance(nws_info, dict) else "SVR"
        watch_label = "Tornado Watch" if wtype == "TORNADO" else "SVR Watch"

        centroid = await get_watch_area_centroid(affected_zones)
        if not centroid:
            logger.warning(f"Could not get centroid for watch #{watch_num}")
            return
        lat, lon = centroid

        try:
            stations_df = await get_raob_stations()
        except Exception as e:
            logger.exception(f"Failed to load station list: {e}")
            return

        candidates = find_nearest_stations(lat, lon, stations_df, n=6)
        candidates = [s for s in candidates if s.get("icao") or s.get("wmo")]
        verified = await filter_stations_with_data(candidates)

        # ── Phase 1: gather IEM availability for all stations concurrently ──
        async def _check_avail(station):
            sid = station.get("icao") or station.get("wmo")
            # Utilize per-hour data cached by prewarm_soundings_for_md
            avail = await get_available_sounding_times_iem(sid, hours_back=24)
            if not avail:
                return None
            y, mo, d, h = avail[0]
            tkey = f"{y}-{mo}-{d}_{h}z"
            pkey = f"raob:{sid}:{tkey}"
            if pkey in self.bot.state.posted_soundings:
                return None
            # Claim atomically before returning so a concurrent task that runs
            # during the gather's yield points cannot grab the same key.
            # Use add_posted_sounding (persists to SQLite/Redis) so an
            # exception between the in-memory claim and the batch persist
            # below doesn't leave a ghost claim that vanishes on restart.
            await self.bot.state.add_posted_sounding(pkey)
            return station, sid, y, mo, d, h, tkey, pkey

        avail_results = await asyncio.gather(*[_check_avail(s) for s in verified[:3]])
        to_fetch = [r for r in avail_results if r]

        # ── Phase 1: fetch all sounding data concurrently ─────────────────
        async def _fetch_raob(station, sid, y, mo, d, h, tkey, pkey):
            logger.info(f"Fetching {sid} {h}z near {watch_label} #{watch_num}")
            data = await fetch_sounding(
                sid,
                y,
                mo,
                d,
                h,
                station_name=station["name"],
                lat=station["lat"],
                lon=station["lon"],
            )
            if not data:
                logger.warning(f"No data for {sid} at {tkey}")
            return station, sid, y, mo, d, h, data

        fetch_results = await asyncio.gather(*[_fetch_raob(*r) for r in to_fetch])

        # ── Phase 2: generate all plots concurrently (ProcessPoolExecutor) ─
        plot_jobs = []
        for station, sid, y, mo, d, h, data in fetch_results:
            if not data:
                continue
            opath = os.path.join(CACHE_DIR, f"sounding_{sid}_{y}{mo}{d}_{h}z")
            plot_jobs.append((station, sid, y, mo, d, h, data, opath))

        plot_results = await asyncio.gather(
            *[generate_plot(data, opath) for *_, data, opath in plot_jobs]
        )

        for (station, sid, y, mo, d, h, data, opath), success in zip(plot_jobs, plot_results):
            png_path = opath + ".png"
            if not success or not os.path.exists(png_path):
                continue
            applicable = await self._watches_near(station["lat"], station["lon"])
            watches_frag = self._format_watches_caption(applicable, watch_num, watch_label)

            time_label = f"{mo}-{d}-{y} {h}z"
            await send_sounding_embed(
                interaction=None,
                station_id=sid,
                label=station["name"],
                time_label=time_label,
                dark_mode=False,
                png_path=png_path,
                fallback_note=f" | {watches_frag}",
                clean_data=data,
                channel=target_channel,  # type: ignore[arg-type]  # get_channel union incl. non-messageable
                type_label="Auto Sounding",
                autopost_summary=True,
            )
            self.bot.state.last_post_times["sounding"] = datetime.now(timezone.utc)

        acars_profiles = await get_acars_profiles_near(lat, lon, max_dist_km=300, hours_back=1)
        acars_eligible = []
        for profile in acars_profiles[:2]:
            pkey = profile.get("pkey")
            if pkey and pkey not in self.bot.state.posted_soundings:
                await self._mark_sounding_posted(pkey)
                acars_eligible.append(profile)

        async def _fetch_acars(p):
            logger.info(f"Fetching ACARS {p['airport']} near {watch_label} #{watch_num}")  # noqa: B023  # immediate-use per-iteration closure
            data = await fetch_acars_sounding(
                p["profile_id"], p["year"], p["month"], p["day"], p["acars_hour"]
            )
            return p, data

        acars_fetched = await asyncio.gather(*[_fetch_acars(p) for p in acars_eligible])

        acars_plot_jobs = []
        for p, data in acars_fetched:
            if not data:
                continue
            opath = os.path.join(
                CACHE_DIR,
                f"acars_{p['airport']}_{p['year']}{p['month']}{p['day']}_{p['acars_hour']}z",
            )
            acars_plot_jobs.append((p, data, opath))

        acars_plot_results = await asyncio.gather(
            *[generate_plot(data, opath) for _, data, opath in acars_plot_jobs]
        )

        for (p, data, opath), success in zip(acars_plot_jobs, acars_plot_results):
            png_path = opath + ".png"
            if not success or not os.path.exists(png_path):
                continue
            applicable = await self._watches_near(p["lat"], p["lon"])
            watches_frag = self._format_watches_caption(applicable, watch_num, watch_label)

            await send_sounding_embed(
                interaction=None,
                station_id=p["airport"],
                label=p["airport"],
                time_label=p["time_label"],
                dark_mode=False,
                png_path=png_path,
                fallback_note=f" | {watches_frag}",
                clean_data=data,
                channel=target_channel,  # type: ignore[arg-type]  # get_channel union incl. non-messageable
                is_acars=True,
                type_label="Auto ACARS",
                autopost_summary=True,
            )
            self.bot.state.last_post_times["sounding"] = datetime.now(timezone.utc)

    @tasks.loop(minutes=30)
    async def auto_sounding_watches(self):
        """Post soundings for RAOB stations near active watches at 00z/12z."""
        if not self.bot.state.is_primary:
            return
        await self.bot.wait_until_ready()
        await self._ensure_restored()
        now = datetime.now(timezone.utc)
        hour = now.hour

        # Only run within 30 minutes after 00z or 12z
        if not ((0 <= hour < 1) or (12 <= hour < 13)):
            return

        sounding_time = "00" if hour < 12 else "12"
        date_key = now.strftime("%Y-%m-%d")
        time_key = f"{date_key}_{sounding_time}z"

        if not self.bot.state.active_watches:
            return

        channel = self.bot.get_channel(SOUNDING_CHANNEL_ID)
        if not channel:
            return

        logger.info(f"Checking {len(self.bot.state.active_watches)} active watches for {time_key}")

        try:
            stations_df = await get_raob_stations()
        except Exception as e:
            logger.exception(f"Failed to load station list: {e}")
            return

        year = now.strftime("%Y")
        month = now.strftime("%m")
        day = now.strftime("%d")

        for watch_num, info in list(self.bot.state.active_watches.items()):
            affected_zones = info.get("affected_zones", []) if isinstance(info, dict) else []
            if not affected_zones:
                continue

            centroid = await get_watch_area_centroid(affected_zones)
            if not centroid:
                logger.warning(f"Could not get centroid for watch #{watch_num}")
                continue

            lat, lon = centroid
            candidates = find_nearest_stations(lat, lon, stations_df, n=6)
            candidates = [s for s in candidates if s.get("icao") or s.get("wmo")]

            verified = await filter_stations_with_data(candidates)
            if not verified:
                logger.info(f"No verified stations near watch #{watch_num}")
                continue

            wtype = info.get("type", "SVR") if isinstance(info, dict) else "SVR"
            watch_label = "Tornado Watch" if wtype == "TORNADO" else "SVR Watch"

            # Collect eligible stations and claim their post keys before
            # launching parallel fetches to prevent double-posts.
            eligible = []
            for station in verified[:3]:
                station_id = station.get("icao") or station.get("wmo")
                pkey = f"raob:{station_id}:{time_key}"
                if pkey not in self.bot.state.posted_soundings:
                    await self._mark_sounding_posted(pkey)
                    eligible.append((station, station_id))

            # ── Phase 1: fetch all RAOB data concurrently ─────────────────
            async def _fetch_std(station, sid):
                logger.info(f"Fetching {sid} {sounding_time}z near {watch_label} #{watch_num}")  # noqa: B023  # immediate-use per-iteration closure
                data = await fetch_sounding(sid, year, month, day, sounding_time)
                if not data:
                    logger.warning(f"No data for {sid} at {time_key}")
                return station, sid, data

            fetch_results = await asyncio.gather(*[_fetch_std(s, sid) for s, sid in eligible])

            # ── Phase 2: generate all plots concurrently ───────────────────
            import config as _cfg

            plot_jobs = []
            for station, sid, data in fetch_results:
                if not data:
                    continue
                opath = os.path.join(
                    _cfg.CACHE_DIR, f"sounding_{sid}_{year}{month}{day}_{sounding_time}z"
                )
                plot_jobs.append((station, sid, data, opath))

            plot_results = await asyncio.gather(
                *[generate_plot(data, opath) for *_, data, opath in plot_jobs]
            )

            for (station, sid, data, opath), success in zip(plot_jobs, plot_results):
                png_path = opath + ".png"
                if not success or not os.path.exists(png_path):
                    continue
                applicable = await self._watches_near(station["lat"], station["lon"])
                watches_frag = self._format_watches_caption(applicable, watch_num, watch_label)

                time_label = f"{month}-{day}-{year} {sounding_time}z"
                await send_sounding_embed(
                    interaction=None,
                    station_id=sid,
                    label=station["name"],
                    time_label=time_label,
                    dark_mode=False,
                    png_path=png_path,
                    fallback_note=f" | {watches_frag}",
                    clean_data=data,
                    channel=channel,
                    type_label="Auto Sounding",
                    autopost_summary=True,
                )
                self.bot.state.last_post_times["sounding"] = datetime.now(timezone.utc)

            # ── ACARS auto-posting ────────────────────────────────────────────
            acars_profiles = await get_acars_profiles_near(lat, lon, max_dist_km=300, hours_back=1)
            acars_eligible2 = []
            for profile in acars_profiles[:2]:
                pkey = profile.get("pkey")
                if pkey and pkey not in self.bot.state.posted_soundings:
                    await self._mark_sounding_posted(pkey)
                    acars_eligible2.append(profile)

            async def _fetch_acars2(p):
                logger.info(f"Fetching ACARS {p['airport']} near {watch_label} #{watch_num}")  # noqa: B023  # immediate-use per-iteration closure
                data = await fetch_acars_sounding(
                    p["profile_id"], p["year"], p["month"], p["day"], p["acars_hour"]
                )
                return p, data

            acars_fetched2 = await asyncio.gather(*[_fetch_acars2(p) for p in acars_eligible2])

            acars_plot_jobs2 = []
            for p, data in acars_fetched2:
                if not data:
                    continue
                opath = os.path.join(
                    _cfg.CACHE_DIR,
                    f"acars_{p['airport']}_{p['year']}{p['month']}{p['day']}_{p['acars_hour']}z",
                )
                acars_plot_jobs2.append((p, data, opath))

            acars_plot_results2 = await asyncio.gather(
                *[generate_plot(data, opath) for _, data, opath in acars_plot_jobs2]
            )

            for (p, data, opath), success in zip(acars_plot_jobs2, acars_plot_results2):
                png_path = opath + ".png"
                if not success or not os.path.exists(png_path):
                    continue
                applicable = await self._watches_near(p["lat"], p["lon"])
                watches_frag = self._format_watches_caption(applicable, watch_num, watch_label)

                await send_sounding_embed(
                    interaction=None,
                    station_id=p["airport"],
                    label=p["airport"],
                    time_label=p["time_label"],
                    dark_mode=False,
                    png_path=png_path,
                    fallback_note=f" | {watches_frag}",
                    clean_data=data,
                    channel=channel,
                    is_acars=True,
                    type_label="Auto ACARS",
                    autopost_summary=True,
                )
                self.bot.state.last_post_times["sounding"] = datetime.now(timezone.utc)

    @discord.app_commands.command(
        name="sounding",
        description="Plot an observed RAOB sounding for a location",
    )
    @discord.app_commands.describe(
        location="City name, state, radar site (e.g. KTLX), or RAOB station (e.g. OUN)",
        time="Sounding time: MM-DD-YYYY HHz (e.g. 04-11-2026 18z) — any hour supported",
        dark="Use dark mode (saves your preference)",
    )
    async def sounding(
        self,
        interaction: discord.Interaction,
        location: str,
        time: Optional[str] = None,
        dark: Optional[bool] = None,
    ):
        await interaction.response.defer(thinking=True)

        # Resolve dark mode preference
        if dark is not None:
            await set_user_dark_mode(interaction.user.id, dark)
            dark_mode = dark
        else:
            dark_mode = await get_user_dark_mode(interaction.user.id)

        # Parse time if provided
        time_args = None
        if time:
            try:
                time_args = parse_sounding_time(time)
            except ValueError as e:
                await interaction.followup.send(str(e), ephemeral=True)
                return

        # Resolve location to lat/lon
        try:
            lat, lon, location_desc = await resolve_location(location)
        except ValueError as e:
            await interaction.followup.send(str(e), ephemeral=True)
            return
        except Exception as e:
            logger.exception(f"[SOUNDING] Location resolution error: {e}")
            await interaction.followup.send(
                "Could not resolve that location. Try a city name or station code.",
                ephemeral=True,
            )
            return

        # Find nearest RAOB stations
        try:
            stations_df = await get_raob_stations()
            nearest = find_nearest_stations(lat, lon, stations_df, n=3)
        except Exception as e:
            logger.exception(f"[SOUNDING] Station lookup error: {e}")
            await interaction.followup.send(
                "Could not load station list. Try again later.",
                ephemeral=True,
            )
            return

        # Filter to stations with valid IDs
        nearest = [s for s in nearest if s.get("icao") or s.get("wmo")]

        if not nearest:
            await interaction.followup.send(
                "No upper air stations found near that location.",
                ephemeral=True,
            )
            return

        checking_embed = discord.Embed(
            title="⏳ Checking Station Availability...",
            description="Verifying which nearby stations have sounding data...",
            color=discord.Color.blurple(),
        )
        await interaction.followup.send(embed=checking_embed)
        status_msg = await interaction.original_response()

        # Run RAOB verification and ACARS search concurrently.  The RAOB search
        # widens outward (up to the configured cap) until stations with live
        # data are found — all three nearest stations can be silent at once
        # (e.g. the Tucson-area trio near KEMX), and a fixed window would
        # leave the user with nothing to select.
        acars_task = asyncio.create_task(get_acars_profiles_near(lat, lon, max_dist_km=400))
        verified, candidates = await find_nearest_stations_with_data(lat, lon, stations_df)
        try:
            acars_profiles = await asyncio.wait_for(acars_task, timeout=15.0)
        except Exception as e:
            # Aircraft profiles are an extra. Show the stations without them.
            logger.warning(f"[SOUNDING] ACARS search failed: {type(e).__name__}: {e}")
            acars_profiles = []
        # Fall back to unverified nearest stations if even a wide search found
        # nothing. Sources may be temporarily unavailable — still offer the
        # picker so the user can attempt a fetch (post_sounding handles the
        # "no data" case).
        nearest = verified or candidates[:3]

        if not nearest and not acars_profiles:
            error_embed = discord.Embed(
                title="❌ No Sounding Data Available",
                description=(
                    "No nearby upper air stations or aircraft profiles found.\n"
                    "Try a different location."
                ),
                color=discord.Color.red(),
            )
            await status_msg.edit(embed=error_embed)
            return

        await status_msg.delete()

        # If only one RAOB station, no ACARS, and time specified — go straight to plot
        if len(nearest) == 1 and not acars_profiles and time_args:
            year, month, day, hour = time_args
            await post_sounding(
                interaction,
                nearest[0],
                year,
                month,
                day,
                hour,
                dark_mode,
            )
            return

        # Build combined embed
        description_lines = []

        if nearest:
            description_lines.append("**\U0001f4e1 RAOB Upper Air Stations:**")
            for s in nearest:
                sid = s.get("icao") or s.get("wmo") or ""
                avail = await get_available_sounding_times(sid, hours_back=36)
                time_strs = [f"`{t[3]}z`" for t in avail[:4]]
                times_note = " | ".join(time_strs) if time_strs else "no recent data"
                description_lines.append(
                    "• {} `{}` — {} km | {}".format(s["name"], sid, s["dist_km"], times_note)
                )

        if acars_profiles:
            description_lines.append("")
            description_lines.append("**\u2708\ufe0f ACARS Aircraft Profiles:**")
            for p in acars_profiles:
                description_lines.append(
                    "• `{}` — {} km | {}".format(p["airport"], p["dist_km"], p["time_label"])
                )

        embed = discord.Embed(
            title="Nearest Sounding Data to {}".format(location_desc),
            description="\n".join(description_lines),
            color=discord.Color.blurple(),
        )
        mode_str = "\U0001f319 Dark" if dark_mode else "\u2600\ufe0f Light"
        embed.set_footer(text="Mode: {} | Select below".format(mode_str))

        view = CombinedSoundingView(
            raob_stations=nearest,
            acars_profiles=acars_profiles,
            time_args=time_args,
            dark_mode=dark_mode,
            original_user=interaction.user,
            location_desc=location_desc,
            description="\n".join(description_lines),
        )
        await interaction.followup.send(embed=embed, view=view, ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(SoundingCog(bot))
