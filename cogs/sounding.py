# cogs/sounding.py
"""
Sounding cog — observed RAOB sounding plots via SounderPy.
Supports city names, radar site codes, and RAOB station IDs.
"""

import asyncio
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Awaitable, Callable, Iterable, Optional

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


# A profile that cannot be drawn is given up after this many tries.
MAX_PLOT_FAILURES = 3


@dataclass(frozen=True)
class SoundingJob:
    """One sounding to post automatically. ``pkey`` identifies it across all
    the loops, so each sounding is posted once."""

    pkey: str
    station_id: str
    label: str
    time_label: str
    type_label: str
    image_name: str
    fetch: Callable[[], Awaitable[Optional[dict]]]
    caption: Callable[[], Awaitable[str]]
    is_acars: bool = False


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
        # Soundings and watches being worked on right now. They are saved as
        # posted only after Discord accepted them, so a failure is retried.
        self._in_flight: set[str] = set()
        self._watches_in_progress: set[str] = set()
        self._plot_failures: dict[str, int] = {}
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

    def _claim(self, pkey: str) -> bool:
        """Reserve a sounding for the caller. False when it is posted, being
        posted by another loop, or cannot be drawn."""
        if (
            pkey in self.bot.state.posted_soundings
            or pkey in self._in_flight
            or self._plot_failures.get(pkey, 0) >= MAX_PLOT_FAILURES
        ):
            return False
        self._in_flight.add(pkey)
        return True

    def _raob_job(self, station: dict, when: tuple, type_label: str, caption) -> SoundingJob:
        sid = station.get("icao") or station.get("wmo") or ""
        y, mo, d, h = when

        async def fetch() -> Optional[dict]:
            return await fetch_sounding(
                sid,
                y,
                mo,
                d,
                h,
                station_name=station["name"],
                lat=station["lat"],
                lon=station["lon"],
            )

        return SoundingJob(
            pkey=f"raob:{sid}:{y}-{mo}-{d}_{h}z",
            station_id=sid,
            label=station["name"],
            time_label=f"{mo}-{d}-{y} {h}z",
            type_label=type_label,
            image_name=f"sounding_{sid}_{y}{mo}{d}_{h}z",
            fetch=fetch,
            caption=caption,
        )

    def _acars_job(self, p: dict, type_label: str, caption) -> SoundingJob:
        async def fetch() -> Optional[dict]:
            return await fetch_acars_sounding(
                p["profile_id"], p["year"], p["month"], p["day"], p["acars_hour"]
            )

        return SoundingJob(
            pkey=p["pkey"],
            station_id=p["airport"],
            label=p["airport"],
            time_label=p["time_label"],
            type_label=type_label,
            image_name=f"acars_{p['airport']}_{p['year']}{p['month']}{p['day']}_{p['acars_hour']}z",
            fetch=fetch,
            caption=caption,
            is_acars=True,
        )

    def _watch_caption(self, lat: float, lon: float, fallback_num: str, fallback_label: str):
        """Caption for a sounding near a watch, worked out when it is sent."""

        async def caption() -> str:
            applicable = await self._watches_near(lat, lon)
            return self._format_watches_caption(applicable, fallback_num, fallback_label)

        return caption

    async def _post_jobs(self, jobs: Iterable[SoundingJob], channel) -> None:
        """Fetch, plot and send every job that is not posted yet, a few at a time."""
        claimed = [job for job in jobs if self._claim(job.pkey)]
        try:
            for i in range(0, len(claimed), 3):
                await self._post_batch(claimed[i : i + 3], channel)
        finally:
            self._in_flight.difference_update(job.pkey for job in claimed)

    async def _post_batch(self, jobs: list[SoundingJob], channel) -> None:
        fetched = await asyncio.gather(*[job.fetch() for job in jobs])
        ready = []
        for job, data in zip(jobs, fetched):
            if data:
                ready.append((job, data, os.path.join(CACHE_DIR, job.image_name)))
            else:
                logger.info(f"No data yet for {job.pkey}")
        plotted = await asyncio.gather(*[generate_plot(data, path) for _, data, path in ready])

        for (job, data, path), success in zip(ready, plotted):
            png_path = path + ".png"
            if not success or not os.path.exists(png_path):
                failures = self._plot_failures.get(job.pkey, 0) + 1
                self._plot_failures[job.pkey] = failures
                logger.warning(f"Plot failed for {job.pkey} ({failures}/{MAX_PLOT_FAILURES})")
                continue

            async def sent(pkey: str = job.pkey) -> None:
                await self._mark_sounding_posted(pkey)
                self.bot.state.last_post_times["sounding"] = datetime.now(timezone.utc)

            await send_sounding_embed(
                interaction=None,
                station_id=job.station_id,
                label=job.label,
                time_label=job.time_label,
                dark_mode=False,
                png_path=png_path,
                fallback_note=f" | {await job.caption()}",
                clean_data=data,
                channel=channel,
                is_acars=job.is_acars,
                type_label=job.type_label,
                autopost_summary=True,
                on_sent=sent,
            )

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
        Background task to post new soundings near active watches: special
        releases, and 00z/12z ones that auto_sounding_watches did not get.
        """
        try:
            await self._tick_special_soundings()
        except Exception as e:
            logger.exception(f"Tick failed: {e}")

    async def _tick_special_soundings(self):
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
        for watch_num, info in list(active_watches.items()):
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

        # 2. Check IEM availability for all targets concurrently. Only recent
        # soundings: an old one says little about the storms in the watch.
        stations = list(station_targets.items())
        available = await asyncio.gather(
            *[get_available_sounding_times_iem(sid, hours_back=6) for sid, _ in stations]
        )
        jobs = []
        for (_, station), times in zip(stations, available):
            caption = self._watch_caption(station["lat"], station["lon"], "0000", "Watch")
            for when in times:
                special = when[3] not in ("00", "12")
                jobs.append(
                    self._raob_job(
                        station, when, "Special Sounding" if special else "Auto Sounding", caption
                    )
                )

        # 3. Fetch, plot and send the new ones
        await self._post_jobs(jobs, channel)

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

        async def caption() -> str:
            return f"Inside SPC Day 1 {labels_str} risk area"

        # ── RAOB sweep ────────────────────────────────────────────────────
        # The newest sounding per station. New ones are found every 15 minutes,
        # so older ones would only be a burst of history when the risk is raised.
        available = await asyncio.gather(
            *[
                get_available_sounding_times_iem(s["icao"] or s["wmo"], hours_back=12)
                for s in in_area
            ]
        )
        await self._post_jobs(
            [
                self._raob_job(station, times[0], f"{caption_prefix} Sounding", caption)
                for station, times in zip(in_area, available)
                if times
            ],
            channel,
        )

        # ── ACARS sweep ───────────────────────────────────────────────────
        given_up = {k for k, n in self._plot_failures.items() if n >= MAX_PLOT_FAILURES}
        try:
            profiles = await get_acars_profiles_in_polygon(
                polygon,
                hours_back=2,
                max_results=15,
                exclude=self.bot.state.posted_soundings | self._in_flight | given_up,
            )
        except Exception as e:
            logger.warning(f"ACARS poll failed: {e}")
            profiles = []
        await self._post_jobs(
            [self._acars_job(p, f"{caption_prefix} ACARS", caption) for p in profiles], channel
        )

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
        if (
            yearly_key(watch_num) in self.bot.state.sounding_handled_watches
            or watch_num in self._watches_in_progress
        ):
            return
        self._watches_in_progress.add(watch_num)
        try:
            await self._post_soundings_for_watch(watch_num, nws_info, channel)
        finally:
            self._watches_in_progress.discard(watch_num)

    async def _post_soundings_for_watch(self, watch_num: str, nws_info: dict, channel):
        # Use SOUNDING_CHANNEL_ID if configured, fallback to passed channel.
        # config.py may carry the ID as int or str, so cast for the lookup.
        target_channel = (
            self.bot.get_channel(int(SOUNDING_CHANNEL_ID)) if SOUNDING_CHANNEL_ID else channel
        )

        affected_zones = nws_info.get("affected_zones", []) if isinstance(nws_info, dict) else []
        if not affected_zones:
            logger.warning(f"No affected zones for watch #{watch_num} — skipping")
            return

        wtype = nws_info.get("type", "SVR") if isinstance(nws_info, dict) else "SVR"
        watch_label = "Tornado Watch" if wtype == "TORNADO" else "SVR Watch"

        centroid = await self._resolve_watch_centroid(watch_num, nws_info)
        if not centroid:
            logger.warning(f"Could not get centroid for watch #{watch_num}")
            return
        lat, lon = centroid

        try:
            stations_df = await get_raob_stations()
        except Exception as e:
            logger.exception(f"Failed to load station list: {e}")
            return

        # Handled from here on: the loops retry any single sounding that fails.
        await self._mark_watch_handled(watch_num)

        candidates = find_nearest_stations(lat, lon, stations_df, n=6)
        candidates = [s for s in candidates if s.get("icao") or s.get("wmo")]
        verified = (await filter_stations_with_data(candidates))[:3]

        # Utilize per-hour data cached by prewarm_soundings_for_md
        available = await asyncio.gather(
            *[
                get_available_sounding_times_iem(s.get("icao") or s.get("wmo") or "", hours_back=24)
                for s in verified
            ]
        )
        await self._post_jobs(
            [
                self._raob_job(
                    s,
                    times[0],
                    "Auto Sounding",
                    self._watch_caption(s["lat"], s["lon"], watch_num, watch_label),
                )
                for s, times in zip(verified, available)
                if times
            ],
            target_channel,
        )
        await self._post_acars_near_watch(lat, lon, watch_num, watch_label, target_channel)

    async def _post_acars_near_watch(self, lat, lon, watch_num, watch_label, channel) -> None:
        profiles = await get_acars_profiles_near(lat, lon, max_dist_km=300, hours_back=1)
        await self._post_jobs(
            [
                self._acars_job(
                    p,
                    "Auto ACARS",
                    self._watch_caption(p["lat"], p["lon"], watch_num, watch_label),
                )
                for p in profiles[:2]
            ],
            channel,
        )

    @tasks.loop(minutes=30)
    async def auto_sounding_watches(self):
        """Post soundings for RAOB stations near active watches at 00z/12z."""
        try:
            await self._tick_auto_soundings()
        except Exception as e:
            logger.exception(f"Tick failed: {e}")

    async def _tick_auto_soundings(self):
        if not self.bot.state.is_primary:
            return
        await self.bot.wait_until_ready()
        await self._ensure_restored()
        now = datetime.now(timezone.utc)
        hour = now.hour

        # Soundings are published 45 minutes to a few hours after 00z and 12z.
        # Keep trying until then.
        if hour % 12 >= 3:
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
            centroid = await self._resolve_watch_centroid(watch_num, info)
            if not centroid:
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

            await self._post_jobs(
                [
                    self._raob_job(
                        s,
                        (year, month, day, sounding_time),
                        "Auto Sounding",
                        self._watch_caption(s["lat"], s["lon"], watch_num, watch_label),
                    )
                    for s in verified[:3]
                ],
                channel,
            )
            # Aircraft profiles are there on the hour, so once is enough.
            if hour % 12 == 0:
                await self._post_acars_near_watch(lat, lon, watch_num, watch_label, channel)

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
