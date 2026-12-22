# cogs/warnings.py
"""NWS warning posting (PR A — foundation).

Polls the NWS API for active TOR / SVR / FFW warnings every 30 seconds,
deduplicates by VTEC event-tracking number (ETN), and posts each new
issuance as a Discord embed in the warnings channel.

This is the v1 baseline. Subsequent PRs add:
  - PR B: iembot fast-trigger fallback (sub-15s latency).
  - PR C: nearest-NEXRAD radar loop GIF on each post.
  - PR D: lifecycle (cancellation/expiration → edit message).
  - PR E: PDS / Tornado Emergency styling.
  - PR F: SPS path with severe-only filter.
"""

from __future__ import annotations

import asyncio
import json as _json
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from io import BytesIO
from typing import Optional, cast

import discord
from discord import app_commands
from discord.ext import commands, tasks

from cogs.warning_format import (
    _area_with_state,
    _canonical_county_set,
    _vtec_unix_ts,
    _vtec_url,
    _WARNING_STYLE,
    build_concise_warning_text,
    get_tornado_attributes,
    get_warning_severity,
    get_warning_style,
    iem_autoplot_url,
)
from cogs.warning_ui import (
    EnvironmentalView,
    TornadoDashboardView,
)
from utils.channel_health import channel_report, missing_perms
from utils.dedup import warning_event_id
from utils.state import _parse_vtec_end_ts
from config import (
    FFW_CHANNEL_ID,
    NWS_ALERTS_WARNINGS_URL,
    SPS_CHANNEL_ID,
    SVR_CHANNEL_ID,
    TOR_CHANNEL_ID,
    WARNINGS_CHANNEL_ID,
)
from lib.vad_plotter.radar_coords import get_nearest_radar
from lib.vtec_parser import parse_product_vtec
from lib.vtec_parser import get_polygon_centroid, parse_vtec, parse_warning_polygon
from utils.backoff import TaskBackoff
from utils.discord_send import safe_send
from utils.http import http_get_bytes, http_get_bytes_conditional
from utils.state_store import (
    add_significant_event,
    get_recent_significant_events,
    get_state,
)

logger = logging.getLogger("spc_bot.warnings")


def _should_image_warning(vtec: dict) -> bool:
    """Skip offices whose warning products IEM cannot plot."""
    has_image_product = (vtec.get("etn") and vtec["etn"] != "0") or vtec.get("phenom") == "SPS"
    if not has_image_product:
        return False

    office = vtec.get("office", "")
    # IEM cannot plot Canadian products and returns a permanent HTTP 400.
    if office.startswith("C"):
        logger.debug(
            "[WARN_IMG_SKIP] %s: unsupported issuing office %s",
            vtec.get("vtec_id", "unknown"),
            office,
        )
        return False
    return True


def _log_task_exception(task: asyncio.Task) -> None:
    """Log any exception raised in a background task."""
    try:
        exc = task.exception()
    except (asyncio.CancelledError, RuntimeError):
        return
    if exc:
        logger.error("Background task failed", exc_info=exc)


def _geometry_points(geometry: dict | None) -> list:
    """(lat, lon) vertices of an NWS GeoJSON polygon or multipolygon."""
    if not geometry:
        return []
    rings = geometry.get("coordinates") or []
    if geometry.get("type") == "Polygon":
        rings = [rings]
    return [(lat, lon) for polygon in rings for ring in polygon[:1] for lon, lat, *_ in ring]


class WarningsCog(commands.Cog):
    MANAGED_TASK_NAMES = [
        ("auto_poll_warnings", "auto_poll_warnings"),
        ("prune_posted_warnings_loop", "prune_posted_warnings_loop"),
    ]

    POSTED_WARNINGS_MAX = 5000

    _ABSENCE_THRESHOLD: int = 3

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._backoff = TaskBackoff("auto_poll_warnings")
        self._validators = {"etag": "", "last_modified": ""}
        self._cancelled_warnings: dict[str, None] = {}
        self._cancellation_claims: dict[str, object] = {}
        self._cancellation_attempts: dict[str, int] = {}
        self._in_flight_vtecs: set[str] = set()
        self._subscriptions_sent: dict[str, None] = {}
        self.last_api_success: float | None = None
        self._perm_warned: set[int] = set()
        self._discover_sem = asyncio.Semaphore(5)
        self._absence_count: dict[str, int] = {}

    async def cog_load(self):
        # posted_warnings already hydrated by _hydrate_state before cog load
        logger.debug(
            f"cog_load: {len(self.bot.state.posted_warnings)} posted warning(s) already in state"
        )
        from cogs.warning_ui import EnvironmentalView

        self.bot.add_view(EnvironmentalView())

        self.auto_poll_warnings.start()
        self.prune_posted_warnings_loop.start()
        self.channel_access_loop.start()

    def cog_unload(self):
        self.auto_poll_warnings.cancel()
        self.prune_posted_warnings_loop.cancel()
        self.channel_access_loop.cancel()

    # ── Warning Channel Routing ─────────────────────────────────────────────

    def _check_channel_perms(self, channel) -> list[str]:
        """Return list of missing permission names needed to post warnings."""
        return missing_perms(channel)

    async def _notify_channel_error(self, channel, missing: list[str]) -> None:
        """Alert the health channel about a permission problem (once per session per channel)."""
        ch_id = getattr(channel, "id", 0)
        if ch_id in self._perm_warned:
            logger.debug(f"Still missing perms {missing} in channel {ch_id}")
            return
        self._perm_warned.add(ch_id)
        ch_name = getattr(channel, "name", str(ch_id))
        logger.error(f"Missing permissions {missing} in warning channel #{ch_name} ({ch_id})")
        try:
            from main import send_bot_alert

            mention = f"<#{ch_id}>"
            await send_bot_alert(
                "Warning Channel — Missing Permissions",
                f"Bot is missing **{', '.join(missing)}** in {mention} (`#{ch_name}`).\n"
                f"Warnings that would post there are being **skipped** until this is fixed.",
                critical=True,
            )
        except Exception as e:
            logger.error(f"Failed to send perm alert for channel {ch_id}: {e}")

    _STATIC_CHANNEL_FOR_PHENOM = {
        "tor": TOR_CHANNEL_ID,
        "svr": SVR_CHANNEL_ID,
        "ffw": FFW_CHANNEL_ID,
        "sps": SPS_CHANNEL_ID,
    }

    @staticmethod
    def _event_to_phenom(event: str) -> str:
        e = event.lower()
        if "tornado warning" in e:
            return "tor"
        if "severe thunderstorm" in e or "severe weather statement" in e:
            return "svr"
        if "flash flood" in e:
            return "ffw"
        if "special weather statement" in e:
            return "sps"
        return "default"

    async def _resolve_warning_channel(
        self, event: str, vtec_phenom: str | None = None
    ) -> Optional[discord.abc.Messageable]:
        """Return the channel to post this warning type to, or None if disabled.

        vtec_phenom: Override event name mapping with explicit VTEC phenom code (TO/SV/FF/SPS).
        """
        phenom = self._event_to_phenom(event)

        # If VTEC phenom is provided, use it to override (more authoritative than event string)
        if vtec_phenom:
            vtec_map = {"TO": "tor", "SV": "svr", "FF": "ffw", "SPS": "sps"}
            vtec_code = vtec_map.get(vtec_phenom)
            if vtec_code:
                phenom = vtec_code

        logger.debug(f"[CH_RESOLVE] event={event!r} phenom={phenom} (vtec_phenom={vtec_phenom})")
        if phenom != "default":
            override = await get_state(f"warning_channel:{phenom}")
            if override == "disabled":
                logger.debug(f"[CH_RESOLVE] {phenom} is disabled")
                return None
            if override:
                ch = self.bot.get_channel(int(override))
                if ch:
                    logger.debug(f"[CH_RESOLVE] using override {override} for {phenom}")
                    missing = self._check_channel_perms(ch)
                    if missing:
                        await self._notify_channel_error(ch, missing)
                        return None
                    return cast(discord.abc.Messageable, ch)
        static_id = self._STATIC_CHANNEL_FOR_PHENOM.get(phenom, WARNINGS_CHANNEL_ID)
        logger.debug(
            f"[CH_RESOLVE] using static channel {static_id} for {phenom} (default fallback: {static_id == WARNINGS_CHANNEL_ID})"
        )
        channel = self.bot.get_channel(int(static_id)) if static_id else None
        if channel:
            missing = self._check_channel_perms(channel)
            if missing:
                await self._notify_channel_error(channel, missing)
                return None
        return cast(discord.abc.Messageable, channel) if channel else None

    @tasks.loop(minutes=5)
    async def channel_access_loop(self):
        """Alert when a posting channel stops working, before a warning needs it."""
        if not self.bot.state.is_primary:
            return
        try:
            await self._check_channel_access()
        except Exception as e:
            logger.exception(f"channel_access_loop failed: {e}")

    @channel_access_loop.before_loop
    async def _before_channel_access(self):
        await self.bot.wait_until_ready()

    async def _check_channel_access(self) -> None:
        # A gateway reconnect or an unavailable guild hides channels that still exist.
        if not self.bot.is_ready() or not self._guilds_available():
            return
        report = [d for d in await channel_report(self.bot) if not d.disabled]
        broken = {d.channel_id for d in report if d.broken}
        new = broken - self._perm_warned
        recovered = self._perm_warned - broken
        if not new and not recovered:
            return
        from main import send_bot_alert

        if new:
            self._perm_warned.update(new)
            lines = "\n".join(d.line() for d in report if d.channel_id in new)
            logger.error(f"Cannot post to channel(s): {sorted(new)}")
            await send_bot_alert(
                "Cannot Post to Channel",
                f"{lines}\nPosts for these are being **skipped** until this is fixed.",
                critical=True,
            )
        if recovered:
            self._perm_warned.difference_update(recovered)
            ids = ", ".join(f"<#{i}>" for i in sorted(recovered))
            await send_bot_alert("Channel Access Restored", f"✅ Posting works again in {ids}.")

    def _subscribe_once(
        self,
        vtec: dict,
        raw_text: str,
        event: str,
        ugc_codes: list | None = None,
        geometry: dict | None = None,
    ) -> None:
        """Start the subscriber DMs for a warning, once, apart from the channel post."""
        vtec_id = vtec["vtec_id"]
        if vtec_id in self._subscriptions_sent:
            return
        self._subscriptions_sent[vtec_id] = None
        if len(self._subscriptions_sent) > 10000:
            self._subscriptions_sent.pop(next(iter(self._subscriptions_sent)))
        t = asyncio.create_task(
            self._dispatch_subscriptions(vtec, raw_text, event, ugc_codes, geometry),
            name=f"warn-subs-{vtec_id}",
        )
        t.add_done_callback(_log_task_exception)

    async def _dispatch_subscriptions(
        self,
        vtec: dict,
        raw_text: str,
        event_title: str,
        ugc_codes: list | None = None,
        geometry: dict | None = None,
    ):
        """Check user subscriptions and dispatch DMs."""
        from utils.db import get_all_user_subscriptions
        from utils.geo import haversine
        from lib.vtec_parser import parse_warning_polygon

        subs = await get_all_user_subscriptions()
        if not subs:
            return

        poly_coords = parse_warning_polygon(raw_text) or _geometry_points(geometry)
        ugc_codes = ugc_codes or []

        text_upper = raw_text.upper()
        matched_users = set()

        for sub in subs:
            user_id = sub["user_id"]
            if user_id in matched_users:
                continue

            if sub["sub_type"] == "state":
                state = sub["sub_value"].upper()
                if any(code.startswith(state) for code in ugc_codes) or re.search(
                    rf"\b{state}[CZ]\d{{3}}\b", text_upper
                ):
                    matched_users.add(user_id)
            elif sub["sub_type"] == "local":
                lat, lon = sub["lat"], sub["lon"]
                radius_km = sub["radius_km"]
                if lat and lon and radius_km and poly_coords:
                    for v_lat, v_lon in poly_coords:
                        dist = haversine(lat, lon, v_lat, v_lon)
                        # Expand radius by 15km to account for the polygon interior
                        # (since we are only checking distance to the boundary vertices)
                        if dist <= (radius_km + 15.0):
                            matched_users.add(user_id)
                            break

        if not matched_users:
            return

        vtec_id = vtec.get("vtec_id", "Unknown")
        embed = discord.Embed(
            title=f"🔔 Subscription Alert: {event_title}",
            description=f"A new warning has been issued in your subscribed area.\n**VTEC**: {vtec_id}",
            color=discord.Color.red(),
        )
        for uid in matched_users:
            try:
                user = self.bot.get_user(uid) or await self.bot.fetch_user(uid)
            except Exception as e:
                logger.error(f"Failed to fetch user {uid} for subscription alert: {e}")
                continue
            if user:
                await safe_send(
                    user, context=f"warning subscription alert to user {uid}", embed=embed
                )

    # ── iembot fast-trigger path ───────────────────────────────────────────
    #
    # IEMBotCog calls this when a TOR/SVR/FFW product hits the botstalk
    # seqnum stream. Latency is typically 5-15s vs. the 30s NWS API
    # poll, so for severe wx the iembot path is the one that lands first.
    # We dedup against the same posted_warnings set as the NWS API
    # path; whichever fires first wins, the other is a no-op.

    async def post_warning_now(self, product_id: str, raw_text: str, event: str):
        """Post a warning triggered by iembot. ``raw_text`` is the full
        VTEC product as plain text from the IEM nwstext API."""
        if not self.bot.state.is_primary:
            return

        vtec, raw_text = parse_product_vtec(raw_text)
        if vtec:
            logger.debug(
                f"[WARN_VTEC] iembot {event}: {vtec['vtec_id']} phenom={vtec.get('phenom')}"
            )
            if "TO" in event or vtec.get("phenom") == "TO":
                logger.debug(f"[WARN_VTEC_RAW] iembot tornado: {raw_text}")
        if not vtec:
            if event == "Special Weather Statement":
                # SPS usually lacks VTEC. Create a mock dict so formatting works.
                vtec_id = product_id
                office = product_id.split("-")[1] if "-" in product_id else "NWS"
                vtec = {
                    "vtec_id": vtec_id,
                    "action": "NEW",
                    "office": office,
                    "phenom": "SPS",
                    "sig": "S",
                    "etn": "0",
                    "start": None,
                    "end": None,
                }
            else:
                logger.warning(f"iembot trigger: no VTEC in {product_id} — skipping")
                return

        vtec_id = vtec["vtec_id"]
        action = vtec["action"]
        office = vtec["office"]

        # ── Pipeline fast-path for product deduplication ──────────────────────
        # NWWS and IEMBot both send the same products. Normalize by product_id.
        if product_id in self.bot.state.posted_product_ids:
            return

        # PR D: Lifecycle fast-path (cancel/expire/upgrade)
        live = action in ("NEW", "CON", "EXT", "EXA")

        # A follow-up that arrives while the issuance is still being sent waits for
        # it, or an escalation is lost. A second copy of the issuance does not.
        if action != "NEW":
            for _ in range(60):
                if vtec_id not in self._in_flight_vtecs:
                    break
                await asyncio.sleep(0.5)

        if action in ("CAN", "EXP", "UPG"):
            if vtec_id not in self.bot.state.posted_warnings:
                # Remember it, so a delayed copy of the issuance is not posted.
                self._cancelled_warnings[vtec_id] = None
            if vtec_id in self.bot.state.active_warnings:
                reason = (
                    "Cancelled"
                    if action == "CAN"
                    else ("Upgraded" if action == "UPG" else "Expired")
                )
                # Use stored vtec if available, or current one
                vtec_to_use = vtec or self.bot.state.active_warnings.get(vtec_id)
                if await self._handle_cancellation(vtec_id, reason=reason, vtec=vtec_to_use):
                    self.bot.state.active_warnings.pop(vtec_id, None)
                    await self.bot.state.add_posted_product_id(product_id)
            return

        # Replays and delayed traffic must not bring back a finished warning.
        end_ts = _parse_vtec_end_ts(vtec.get("end") or "")
        if not live or vtec_id in self._cancelled_warnings:
            return
        if end_ts is not None and end_ts < time.time():
            logger.info(f"Ignoring {product_id}: {vtec_id} has already ended")
            return

        # An update only if we posted the issuance. A CON, EXT or EXA seen first
        # (bot was down, issuance missed) is posted as the issuance.
        is_update = action != "NEW" and vtec_id in self.bot.state.posted_warnings

        if not is_update and vtec_id in self.bot.state.posted_warnings:
            return

        if not is_update:
            # Subscribers are told even when the channel cannot be posted to.
            self._subscribe_once(vtec, raw_text, event)

        channel = await self._resolve_warning_channel(event, vtec_phenom=vtec.get("phenom"))
        if not channel:
            return

        # ── In-Flight Deduplication ──────────────────────────────────────────
        # Check if this VTEC ID is already being processed by another task
        # (e.g. concurrent NWWS and IEMBot triggers).
        if vtec_id in self._in_flight_vtecs:
            return
        # Resolving the channel yielded: the other feed may have posted it since.
        if not is_update and vtec_id in self.bot.state.posted_warnings:
            return

        self._in_flight_vtecs.add(vtec_id)

        # Check product_id again after potential await context switches
        if product_id in self.bot.state.posted_product_ids:
            self._in_flight_vtecs.discard(vtec_id)
            return

        # Claim dedup keys BEFORE any awaits so concurrent tasks hitting
        # the same path see the state immediately. For updates the
        # posted_warnings entry already exists, so the claim no-ops on
        # enter/exit — but claim.confirm() still updates persistence.
        try:
            await self.bot.state.add_posted_product_id(product_id)
        except Exception:
            self._in_flight_vtecs.discard(vtec_id)
            raise

        msg = None
        previous = self.bot.state.active_warnings.get(vtec_id)
        try:
            async with self.bot.state.claim_posted_warning(vtec_id) as claim:
                self.bot.state.active_warnings[vtec_id] = vtec

                # Log significant events (tornadoes, hail, wind) to DB
                try:
                    event_id = await self._check_and_log_significant_event(event, raw_text, vtec)
                except Exception as e:
                    # Archiving must never stand between a warning and the channel.
                    logger.exception(f"Could not log significant event {vtec_id}: {e}")
                    event_id = None

                emoji, display_event, color, footer_id = get_warning_style(
                    event, raw_text, vtec=vtec
                )

                prev_area = self.bot.state.posted_warnings.get(vtec_id, {}).get("area", "")
                concise_text = build_concise_warning_text(
                    display_event, vtec, raw_text=raw_text, is_update=is_update, prev_area=prev_area
                )

                embed = discord.Embed(
                    title=f"{emoji} {display_event}",
                    description=concise_text,
                    color=color,
                    timestamp=datetime.now(timezone.utc),
                )
                footer_text = f"VTEC {vtec_id}"
                if footer_id:
                    footer_text += f" | {footer_id}"
                embed.set_footer(text=footer_text)

                # Add Environmental Button for Tornado Warnings
                view = None
                if event == "Tornado Warning" and event_id:
                    view = EnvironmentalView()

                # Download IEM Autoplot image (only if we have a real ETN, or it's an SPS).
                # Launched in background after the message is sent so the safety-critical
                # warning text is never delayed by IEM's autoplot generation latency.
                should_image = _should_image_warning(vtec)

                try:
                    if view is not None:
                        msg = await channel.send(embed=embed, view=view)
                    else:
                        msg = await channel.send(embed=embed)
                    logger.info(
                        f"Posted (iembot) {event} {vtec_id} ({'Update' if is_update else 'Issuance'})"
                    )

                    if should_image:
                        from cogs.warning_format import _attach_warning_image_async

                        t = asyncio.create_task(
                            _attach_warning_image_async(msg, vtec, vtec_id),
                            name=f"warn-img-{vtec_id}",
                        )
                        t.add_done_callback(_log_task_exception)

                    # Simple area extraction for persistence
                    area_m = re.search(r"for (.+?) till", concise_text)
                    area_desc = area_m.group(1) if area_m else "affected area"

                    tornado_confidence, tornado_severity = get_tornado_attributes(
                        display_event, raw_text
                    )
                    severity = get_warning_severity(display_event, raw_text)
                    await claim.confirm(
                        msg.id,
                        msg.channel.id,
                        time.time(),
                        area=area_desc,
                        tornado_confidence=tornado_confidence,
                        tornado_severity=tornado_severity,
                        severity=severity,
                        raw_text=raw_text,
                    )
                except discord.Forbidden as e:
                    await self._notify_channel_error(channel, ["send_messages (403 Forbidden)"])
                    logger.error(
                        f"iembot send forbidden for {vtec_id} in channel {channel.id}: {e}"
                    )
                    return  # claim auto-rolls back on context exit
                except discord.HTTPException as e:
                    logger.exception(f"iembot send failed for {vtec_id}: {e}")
                    return  # claim auto-rolls back on context exit
        finally:
            try:
                if msg is None:
                    await self.bot.state.remove_posted_product_id(product_id)
                    if not is_update:
                        self.bot.state.active_warnings.pop(vtec_id, None)
                    elif previous is not None:
                        self.bot.state.active_warnings[vtec_id] = previous
            finally:
                self._in_flight_vtecs.discard(vtec_id)

    async def _check_and_log_significant_event(
        self, event: str, raw_text: str, vtec: dict, params: Optional[dict] = None
    ):
        """Parse warning text for confirmed tornadoes and log to DB."""
        text_upper = (raw_text or "").upper()
        vtec_id = vtec.get("vtec_id", "Unknown")

        # 1. Confirmed Tornado Detection
        # Check for OBSERVED tag, CONFIRMED wording, or TORNADO EMERGENCY
        is_confirmed = False
        if (
            "TORNADO...OBSERVED" in text_upper
            or "CONFIRMED TORNADO" in text_upper
            or "CONFIRMED LARGE" in text_upper
            or "TORNADO EMERGENCY" in text_upper
        ):
            is_confirmed = True
        # Structured parameter check (more reliable than text parsing)
        if params:
            t_detect = params.get("tornadoDetection") or []
            if "OBSERVED" in t_detect:
                is_confirmed = True

        # Trigger on Tornado Warning, Tornado Emergency, or SVS with confirmed tornado
        is_tornado = event in ("Tornado Warning", "Tornado Emergency")
        is_svs_with_tornado = event == "Severe Weather Statement" and (
            "TORNADO...OBSERVED" in text_upper
            or "CONFIRMED TORNADO" in text_upper
            or "CONFIRMED LARGE" in text_upper
            or "TORNADO EMERGENCY" in text_upper
        )

        if is_confirmed and (is_tornado or is_svs_with_tornado):
            # Extract location (rough approximation from first line of narrative)
            location = "Unknown Area"
            m_area = re.search(r"(?:near|over)\s+(.+?)(?:,)", raw_text, re.I)
            if m_area:
                location = m_area.group(1).strip()

            # Extract coords
            coords = ""
            m_poly = re.search(r"LAT\.\.\.LON\s+(.+?)(?=\n|\$\$|$)", raw_text, re.DOTALL)
            if m_poly:
                coords = m_poly.group(1).replace("\n", " ").strip()

            office = vtec.get("office", "NWS")
            from utils.state_store import find_matching_tornado

            match = await find_matching_tornado(
                office, time.time(), location, window_hours=1.0, vtec_id=vtec_id
            )

            event_id = match[0] if match else warning_event_id(vtec_id)

            await add_significant_event(
                event_id=event_id,
                event_type="Tornado",
                location=location,
                magnitude="Confirmed",
                vtec_id=vtec_id,
                coords=coords,
                source=office,
                raw_text=raw_text,
            )
            logger.info(f"Logged confirmed tornado for {vtec_id} (match: {match is not None})")

            # 2. Trigger VAD Recorder mission
            try:
                poly_coords = parse_warning_polygon(raw_text)
                if not poly_coords:
                    return
                centroid = get_polygon_centroid(poly_coords)
                if centroid:
                    lat, lon = centroid
                    radar_id = get_nearest_radar(lat, lon)
                    if radar_id:
                        recorder = self.bot.get_cog("RecorderCog")
                        if recorder:
                            recorder.start_mission(radar_id, time.time(), event_id=event_id)
                            logger.info(
                                f"Triggered VAD recorder for {radar_id} near {lat:.2f}, {lon:.2f} (Event: {event_id})"
                            )
            except Exception as e:
                logger.warning(f"Failed to trigger VAD recorder for {vtec_id}: {e}")

            return event_id

        return None

    @app_commands.command(
        name="recenttornadoes",
        description="List confirmed tornadoes from recent warnings and reports",
    )
    @app_commands.describe(range="Time range to look back")
    @app_commands.choices(
        range=[
            app_commands.Choice(name="Last Hour", value=1),
            app_commands.Choice(name="Last 3 Hours", value=3),
            app_commands.Choice(name="Last 6 Hours", value=6),
            app_commands.Choice(name="Last 12 Hours", value=12),
            app_commands.Choice(name="Last 24 Hours", value=24),
            app_commands.Choice(name="Last 48 Hours", value=48),
            app_commands.Choice(name="Last 72 Hours", value=72),
            app_commands.Choice(name="Last 7 Days (Week)", value=168),
            app_commands.Choice(name="Last 30 Days (Month)", value=720),
        ]
    )
    async def recent_tornadoes(self, interaction: discord.Interaction, range: int = 24):
        await interaction.response.defer()

        events = await get_recent_significant_events(event_type="Tornado", since_hours=range)
        if not events:
            await interaction.followup.send(
                "No confirmed tornadoes logged in the requested time frame."
            )
            return

        # Sort by timestamp DESC just in case
        events.sort(key=lambda x: x["timestamp"], reverse=True)

        view = TornadoDashboardView(events, f"🌪️ Confirmed Tornadoes (Last {range}h)")
        embed = view.build_summary_embed()

        await interaction.followup.send(embed=embed, view=view)

    @app_commands.command(
        name="sigtor", description="List significant (EF2+) tornadoes from recent surveys"
    )
    @app_commands.describe(range="Time range to look back (hours)")
    @app_commands.choices(
        range=[
            app_commands.Choice(name="Last 24 Hours", value=24),
            app_commands.Choice(name="Last 48 Hours", value=48),
            app_commands.Choice(name="Last 72 Hours", value=72),
            app_commands.Choice(name="Last 7 Days", value=168),
            app_commands.Choice(name="Last 30 Days", value=720),
        ]
    )
    async def sig_tor(self, interaction: discord.Interaction, range: int = 168):
        await interaction.response.defer()

        events = await get_recent_significant_events(event_type="Tornado", since_hours=range)
        if not events:
            await interaction.followup.send(
                "No confirmed tornadoes logged in the requested time frame."
            )
            return

        # Filter for EF2+ or 'Significant' wording
        sig_events = []
        for e in events:
            mag = (e.get("magnitude") or "").upper()
            is_sig = False
            # Match EF2, EF3, EF4, EF5
            if re.search(r"EF[2-5]", mag):
                is_sig = True
            elif "SIGNIFICANT" in mag or "PDS" in mag:
                is_sig = True

            if is_sig:
                sig_events.append(e)

        if not sig_events:
            await interaction.followup.send(
                f"No significant (EF2+) tornadoes found in the last {range} hours."
            )
            return

        # Sort by timestamp DESC
        sig_events.sort(key=lambda x: x["timestamp"], reverse=True)

        view = TornadoDashboardView(sig_events, f"🚨 Significant Tornadoes (Last {range}h)")
        embed = view.build_summary_embed()

        await interaction.followup.send(embed=embed, view=view)

    # phenom+sig → human-readable event name, for cancellation posts
    # A cancellation that cannot be delivered is retried on later polls, but only this many
    # times. At the 30s poll cadence that is about 15 minutes, long enough to ride out a
    # Discord outage, and bounded so a permanently forbidden channel is not retried forever.
    _CANCELLATION_MAX_ATTEMPTS = 30

    _PHENOM_EVENT = {
        ("TO", "W"): "Tornado Warning",
        ("SV", "W"): "Severe Thunderstorm Warning",
        ("FF", "W"): "Flash Flood Warning",
        ("FF", "A"): "Flash Flood Watch",
        ("TO", "A"): "Tornado Watch",
        ("SV", "A"): "Severe Thunderstorm Watch",
        ("SPS", "S"): "Special Weather Statement",
    }

    def _guilds_available(self) -> bool:
        """False while Discord reports a guild as unavailable (an outage, not a deletion)."""
        guilds = getattr(self.bot, "guilds", None)
        if not isinstance(guilds, (list, tuple, set)):
            return True
        return not any(getattr(guild, "unavailable", False) for guild in guilds)

    async def _handle_cancellation(
        self, vtec_id: str, reason: str = "Expired / Cancelled", vtec: dict | None = None
    ):
        """Claim one terminal post per VTEC, releasing the claim on failure."""
        token = object()
        if self._cancellation_claims.setdefault(vtec_id, token) is not token:
            return False
        try:
            if vtec_id in self._cancelled_warnings:
                return True
            outcome = await self._send_cancellation(vtec_id, reason, vtec)
            if outcome is None:
                self._cancellation_attempts.pop(vtec_id, None)
                # Nothing could ever be posted for this VTEC (the original post is gone
                # or its channel no longer exists). Conclude it as handled: retrying on
                # every poll would never succeed and would keep the warning active.
                self._cancelled_warnings[vtec_id] = None
                return True
            if outcome:
                # Only this warning's budget is settled by its own success. Successes
                # elsewhere must not keep a warning on a failing channel retrying forever.
                self._cancellation_attempts.pop(vtec_id, None)
                self._cancelled_warnings[vtec_id] = None
                return True
            # A send that keeps failing would otherwise retry on every poll forever.
            attempts = self._cancellation_attempts.get(vtec_id, 0) + 1
            self._cancellation_attempts[vtec_id] = attempts
            if attempts >= self._CANCELLATION_MAX_ATTEMPTS:
                logger.error(
                    f"Giving up on cancellation for {vtec_id} after {attempts} failed attempts; "
                    "the original warning stays posted with no cancellation notice"
                )
                self._cancellation_attempts.pop(vtec_id, None)
                self._cancelled_warnings[vtec_id] = None
                return True
            return False
        finally:
            del self._cancellation_claims[vtec_id]

    async def _send_cancellation(self, vtec_id: str, reason: str, vtec: dict | None) -> bool | None:
        """Post a cancellation notice; leave the original warning post untouched.

        Returns True when the notice was posted, False when the send failed and should be
        retried, and None when no notice can ever be posted for this VTEC.
        """
        stored = self.bot.state.posted_warnings
        info = stored.get(vtec_id)
        if vtec_id in stored and not info:
            # Empty entry is the in-flight placeholder written before the send; the ids
            # arrive with claim.confirm(). Treat it as retryable, never as concluded.
            return False
        if not info:
            return None

        channel_id = info.get("channel_id")
        message_id = info.get("message_id")
        if not (channel_id and message_id):
            return None

        # Route the cancellation to the type-specific channel if configured;
        # fall back to the channel the original was posted in.
        phenom = (vtec or {}).get("phenom", "")
        sig = (vtec or {}).get("sig", "")
        event_base = self._PHENOM_EVENT.get((phenom, sig), "")
        channel = None
        if event_base:
            channel = await self._resolve_warning_channel(event_base, vtec_phenom=phenom)
        if not channel:
            channel = cast(Optional[discord.abc.Messageable], self.bot.get_channel(channel_id))
        if not channel:
            # A gateway reconnect or an unavailable guild hides channels that still exist,
            # so an unresolved channel is only permanent once the client is fully ready.
            if not self.bot.is_ready() or not self._guilds_available():
                return False
            return None

        # Area was stored in posted_warnings when the warning was first posted.
        area = info.get("area", "")

        office = (vtec or {}).get("office", vtec_id.split(".", maxsplit=1)[0])
        if office.startswith("K") and len(office) == 4:
            office = office[1:]

        # Use style logic to get display name and footer ID (EMERG, PDS, EWX)
        # Note: we don't have the raw text here usually, so it falls back to basic name
        # unless it's a Tornado Warning, but we can't easily distinguish Emergency vs PDS
        # without the text or params.
        event_base = self._PHENOM_EVENT.get((phenom, sig), f"{phenom}.{sig} Warning")
        _, display_event, _, footer_id = get_warning_style(event_base, "", vtec=vtec or {})

        action_verb = {"Cancelled": "cancels", "Upgraded": "upgrades"}.get(reason, "expires")
        area_str = f" for {area}" if area else ""

        # Build a cancellation vtec dict with CAN/EXP action for the URL.
        # Reconstruct from vtec_id if vtec is None — this happens when the NWWS
        # handler pops the warning from active_warnings between when the tick
        # snapshots the disappeared set and when we get here.
        cancel_vtec = dict(vtec or {})
        if not cancel_vtec.get("phenom") and vtec_id.count(".") == 3:
            office_, phenom_, sig_, etn_ = vtec_id.split(".")
            cancel_vtec.setdefault("office", office_)
            cancel_vtec.setdefault("phenom", phenom_)
            cancel_vtec.setdefault("sig", sig_)
            cancel_vtec.setdefault("etn", etn_)
        cancel_vtec["action"] = {"Cancelled": "CAN", "Upgraded": "UPG"}.get(reason, "EXP")
        if not cancel_vtec.get("start"):
            now = datetime.now(timezone.utc)
            cancel_vtec["start"] = now.strftime("%y%m%dT%H%MZ")
        vtec_link = _vtec_url(cancel_vtec)
        unix_ts = _vtec_unix_ts(cancel_vtec)

        description = (
            f"{office} [{action_verb} {display_event}]({vtec_link}){area_str}\n[<t:{unix_ts}:R>]"
        )

        # Fetch the IEM Autoplot image — for cancelled events IEM marks it
        # "Event No Longer Active" automatically if we pass a late valid time.
        files = []
        if vtec and ((vtec.get("etn") and vtec["etn"] != "0") or phenom == "SPS"):
            # Use current time (Z) to ensure we get the "EVENT NO LONGER ACTIVE" watermark
            now = datetime.now(timezone.utc)
            # If it's an expiration, use +1 minute to definitely hit the "inactive" state
            if reason == "Expired":
                now = now + timedelta(minutes=1)

            valid_time = now.strftime("%Y-%m-%d %H%M")
            image_url = iem_autoplot_url(vtec, valid_time=valid_time)
            filename = f"cancel_{vtec_id.replace('.', '_')}.png"

            # Use a retry loop for cancellations too, as IEM indexing can be slow
            logger.debug(f"[CANCEL_IMG] Requesting watermarked image: {image_url}")
            for attempt in range(5):
                try:
                    content, status = await http_get_bytes(image_url, retries=1, timeout=10)
                    if content and status == 200:
                        files.append(discord.File(BytesIO(content), filename=filename))
                        break

                    if attempt < 4:
                        await asyncio.sleep(2)
                        continue
                except Exception as e:
                    logger.debug(f"Cancellation image attempt {attempt + 1} failed: {e}")
                    if attempt < 4:
                        await asyncio.sleep(2)
                        continue

        embed = discord.Embed(
            description=description,
            color=discord.Color.dark_gray(),  # type: ignore[misc]  # discord.Color generic-stub quirk
            timestamp=datetime.now(timezone.utc),
        )
        if files:
            embed.set_image(url=f"attachment://{files[0].filename}")

        footer_text = f"VTEC {vtec_id}"
        if footer_id:
            footer_text += f" | {footer_id}"
        embed.set_footer(text=footer_text)

        msg = await safe_send(
            channel, context=f"cancellation for {vtec_id}", embed=embed, files=files
        )
        if msg:
            self._absence_count.pop(vtec_id, None)
            logger.info(f"Posted cancellation for {vtec_id}")
            return True
        return False

    @tasks.loop(hours=1)
    async def prune_posted_warnings_loop(self):
        """Cap ``posted_warnings`` growth and sweep stranded entries from
        ``active_warnings`` / ``active_watches``. The active-dict sweep is
        a safety net for the normal NWS expiry path — a single missed
        API poll used to leave entries lingering forever."""
        if not self.bot.state.is_primary:
            return
        try:
            removed = await self.bot.state.prune_posted_warnings(self.POSTED_WARNINGS_MAX)
            if removed:
                logger.info(
                    f"Pruned {removed} posted_warnings entries (cap={self.POSTED_WARNINGS_MAX})"
                )
            await self.bot.state.expire_warning_dedup()
            if len(self._cancelled_warnings) > 10000:
                # FIFO eviction: pop oldest entries.  Python dicts preserve
                # insertion order >= 3.7, so iterating gives oldest-first.
                to_remove = len(self._cancelled_warnings) - 5000
                for _ in range(to_remove):
                    self._cancelled_warnings.pop(next(iter(self._cancelled_warnings)))
        except Exception as e:
            logger.exception(f"prune_posted_warnings_loop failed: {e}")

        try:
            warn_swept, watch_swept = self.bot.state.sweep_active()
            if warn_swept or watch_swept:
                logger.info(
                    f"Swept {warn_swept} expired active_warnings, "
                    f"{watch_swept} expired active_watches"
                )
        except Exception as e:
            logger.exception(f"sweep_active failed: {e}")

    @prune_posted_warnings_loop.before_loop
    async def _before_prune_posted_warnings(self):
        await self.bot.wait_until_ready()

    @tasks.loop(seconds=30)
    async def auto_poll_warnings(self):
        # The body is wrapped so a single bad alert can't kill the loop
        # — same pattern we use for monitor_high_risk_soundings.
        try:
            await self._tick()
        except Exception as e:
            logger.exception(f"Tick failed: {e}")
            await self._backoff.failure(self.bot)

    def _parse_alert_response(self, content: bytes):
        """Parse the NWS payload, one feature at a time.

        One malformed alert must not hide the others. Returns None only when the
        payload itself is unusable.
        """
        try:
            from models.nws import NWSAlertFeature, NWSAlertResponse

            payload = _json.loads(content)
            raw_features = payload.get("features", [])
            if not isinstance(raw_features, list):
                raise ValueError("features is not a list")
        except Exception as e:
            logger.warning(f"NWS alert payload unreadable: {e}")
            return None

        response = NWSAlertResponse()
        for raw in raw_features:
            try:
                response.features.append(NWSAlertFeature.model_validate(raw))
            except Exception as e:
                logger.warning(f"Skipping unreadable NWS alert: {e}")
                try:
                    response.unreadable_vtec.extend(raw["properties"]["parameters"]["VTEC"])
                except Exception:
                    pass
        return response

    @staticmethod
    def _is_revision(stored: dict, delivered: dict, vtec: dict, feature, event: str) -> bool:
        """Has a posted warning changed in a way its readers need to hear about?"""
        props = feature.properties
        prev_area = stored.get("area", "")
        curr_area = props.areaDesc or ""
        if (
            prev_area
            and curr_area
            and _canonical_county_set(prev_area) != _canonical_county_set(curr_area)
        ):
            return True

        old_end = _parse_vtec_end_ts(delivered.get("end") or "")
        new_end = _parse_vtec_end_ts(vtec.get("end") or "")
        if vtec["action"] == "EXT" and old_end and new_end and new_end > old_end:
            return True

        description = props.description or ""
        params = props.parameters.model_dump() if props.parameters else {}
        _, corrected, _, _ = get_warning_style(event, description, params, vtec=vtec)
        confidence, _ = get_tornado_attributes(corrected, description, params)
        severity = get_warning_severity(corrected, description, params)
        # Escalations only: the two feeds word the same warning differently, and
        # a lower reading is more likely a stale copy than a real downgrade.
        rank = {"standard": 0, "considerable": 1, "pds": 1, "destructive": 2, "emergency": 2}
        old_severity = stored.get("severity")
        if old_severity and rank.get(severity or "", 0) > rank.get(old_severity, 0):
            return True
        return confidence == "observed" and stored.get("tornado_confidence") == "radar_indicated"

    async def _handle_disappeared_warnings(
        self,
        current_vtec_ids: set,
        current_vtec_data: dict,
    ) -> None:
        """Cancel or expire warnings absent for N consecutive cycles.

        The NWS API occasionally drops active warnings from its index for 1-2
        poll cycles (~30-90s).  Requiring ``ABSENCE_THRESHOLD`` consecutive
        absences before posting a cancellation avoids a flood of false
        cancellation notices during transient API hiccups.
        """
        # Reset absence count for any warning that reappeared this cycle so
        # a single glitch doesn't put it on the path to cancellation.
        for vtec_id in current_vtec_ids & self._absence_count.keys():
            del self._absence_count[vtec_id]
        # A warning that reappears starts a fresh give-up budget: failures from an earlier
        # episode must not push a later one into giving up early.
        for vtec_id in current_vtec_ids & self._cancellation_attempts.keys():
            del self._cancellation_attempts[vtec_id]

        disappeared = set(self.bot.state.active_warnings.keys()) - current_vtec_ids
        for vtec_id in disappeared:
            # SPS are often absent from the NWS API poll but shouldn't be auto-cancelled
            if ".SPS." in vtec_id or vtec_id.startswith("20"):
                continue

            count = self._absence_count.get(vtec_id, 0) + 1
            self._absence_count[vtec_id] = count
            # Prune entries for warnings no longer in active_warnings
            if len(self._absence_count) > 1000:
                stale = self._absence_count.keys() - set(self.bot.state.active_warnings.keys())
                for k in list(stale)[:500]:
                    del self._absence_count[k]
            if count < self._ABSENCE_THRESHOLD:
                logger.debug(
                    f"[WARN_ABSENT] {vtec_id} absent {count}/{self._ABSENCE_THRESHOLD} cycles — not cancelling yet"
                )
                continue

            vtec_context = current_vtec_data.get(vtec_id) or self.bot.state.active_warnings.get(
                vtec_id
            )
            if await self._handle_cancellation(vtec_id, reason="Expired", vtec=vtec_context):
                self.bot.state.active_warnings.pop(vtec_id, None)
                self._absence_count.pop(vtec_id, None)
            else:
                # Keep the warning eligible for retry on the next absent poll.
                self._absence_count[vtec_id] = self._ABSENCE_THRESHOLD - 1

    async def _tick(self):
        await self.bot.wait_until_ready()
        if not self.bot.state.is_primary:
            return

        content, status, validators = await http_get_bytes_conditional(
            NWS_ALERTS_WARNINGS_URL,
            etag=self._validators.get("etag") or None,
            last_modified=self._validators.get("last_modified") or None,
            retries=2,
            timeout=15,
        )
        if status == 304:
            self.last_api_success = time.time()
            self._backoff.success()
            return
        if not content or status != 200:
            logger.warning(f"NWS API returned status {status} — will retry next cycle")
            await self._backoff.failure(self.bot)
            return
        if validators and (validators.get("etag") or validators.get("last_modified")):
            self._validators["etag"] = validators.get("etag", "")
            self._validators["last_modified"] = validators.get("last_modified", "")

        alert_response = self._parse_alert_response(content)
        if alert_response is None:
            return

        current_vtec_data: dict = {}
        current_vtec_ids = set()
        for raw_vtec in alert_response.unreadable_vtec:
            parsed = parse_vtec(raw_vtec)
            if parsed:
                current_vtec_ids.add(parsed["vtec_id"])

        for feature in alert_response.features:
            try:
                await self._process_feature(feature, current_vtec_ids, current_vtec_data)
            except Exception as e:
                logger.exception(f"Alert {feature.id} failed: {e}")
                self._retry_next_poll()

        await self._handle_disappeared_warnings(current_vtec_ids, current_vtec_data)
        self.last_api_success = time.time()
        self._backoff.success()

    def _retry_next_poll(self) -> None:
        """Forget the cache validators, so an unchanged feed is fetched and read again."""
        self._validators = {"etag": "", "last_modified": ""}

    async def _process_feature(self, feature, current_vtec_ids: set, current_vtec_data: dict):
        props = feature.properties
        event = props.event
        if event not in _WARNING_STYLE:
            return

        vtec_list = (props.parameters.VTEC if props.parameters else None) or []
        vtec_dict: Optional[dict] = None
        for v in vtec_list:
            parsed = parse_vtec(v)
            if parsed:
                vtec_dict = parsed
                logger.debug(
                    f"[WARN_VTEC] nws-api {event}: {parsed['vtec_id']} phenom={parsed.get('phenom')}"
                )
                # We prefer NEW for the initial tracking, but take any for metadata
                if parsed["action"] == "NEW":
                    break
        if not vtec_dict:
            return

        issuance_id = vtec_dict["vtec_id"]
        # Store the vtec dict so disappeared path can use it for graphics
        # A partly cancelled warning has a CAN alert and a live one: keep the live one.
        if vtec_dict["action"] not in ("CAN", "EXP") or issuance_id not in current_vtec_data:
            current_vtec_data[issuance_id] = vtec_dict

        if vtec_dict["action"] == "UPG":
            if issuance_id in self.bot.state.active_warnings:
                if await self._handle_cancellation(issuance_id, "Upgraded", vtec_dict):
                    self.bot.state.active_warnings.pop(issuance_id, None)
                else:
                    current_vtec_ids.add(issuance_id)
                    self._retry_next_poll()
            return

        # If it's in the poll at all, it hasn't disappeared.
        if vtec_dict["action"] in ("NEW", "CON", "EXT", "EXA"):
            current_vtec_ids.add(issuance_id)

        # 1. Skip if we already processed this as cancelled in this session.
        # This prevents mass-cancellation spam when the NWS index lags.
        if issuance_id in self._cancelled_warnings:
            return

        if issuance_id in self.bot.state.posted_warnings:
            # Still active, ensures it stays in the active set
            logger.debug(f"[WARN_SKIP] {issuance_id} already posted (action={vtec_dict['action']})")
            if issuance_id not in self.bot.state.active_warnings:
                self.bot.state.active_warnings[issuance_id] = vtec_dict

            stored_info = self.bot.state.posted_warnings[issuance_id]
            delivered = self.bot.state.active_warnings.get(issuance_id) or {}
            if (
                vtec_dict["action"] not in ("CON", "EXT", "EXA")
                or not stored_info
                or issuance_id in self._in_flight_vtecs
                or not self._is_revision(stored_info, delivered, vtec_dict, feature, event)
            ):
                return

            self._in_flight_vtecs.add(issuance_id)
            try:
                description = props.description or ""
                params = props.parameters.model_dump() if props.parameters else {}
                event_ch = await self._resolve_warning_channel(
                    event, vtec_phenom=vtec_dict.get("phenom")
                )
                if event_ch is None:
                    # No channel to post to (disabled/misconfigured), but still
                    # log confirmed tornadoes to /recenttornadoes; _post_warning
                    # (which normally does this) never runs.
                    await self._check_and_log_significant_event(
                        event, description, vtec_dict, params
                    )
                    return
                msg, _ = await self._post_warning(
                    feature, event_ch, vtec_dict, event, is_update=True
                )
                if msg is None:
                    # Not delivered, so not the new baseline: try again.
                    self._retry_next_poll()
                    return

                _, corrected_event, _, _ = get_warning_style(
                    event, description, params, vtec=vtec_dict
                )
                tornado_confidence, tornado_severity = get_tornado_attributes(
                    corrected_event, description, params
                )
                severity = get_warning_severity(corrected_event, description, params)
                self.bot.state.active_warnings[issuance_id] = vtec_dict
                await self.bot.state.add_posted_warning(
                    issuance_id,
                    stored_info["message_id"],
                    stored_info["channel_id"],
                    area=props.areaDesc or "",
                    tornado_confidence=tornado_confidence,
                    tornado_severity=tornado_severity,
                    severity=severity,
                    raw_text=description,
                )
            finally:
                self._in_flight_vtecs.discard(issuance_id)
            return

        # 2. If NOT in posted_warnings, we should post it!
        # Check in-flight set to avoid racing with concurrent NWWS triggers
        if issuance_id in self._in_flight_vtecs:
            return

        # Final check of posted_warnings to be absolutely sure
        if issuance_id in self.bot.state.posted_warnings:
            return

        # Allow NEW, CON, EXT, and UPG to trigger initial discovery posts.
        # This ensures we catch warnings issued while the bot was down/starting.
        if vtec_dict["action"] not in ("NEW", "CON", "EXT", "EXA"):
            return

        self._in_flight_vtecs.add(issuance_id)
        t = asyncio.create_task(
            self._discover_and_post_warning(issuance_id, feature, vtec_dict, event, props),
            name=f"warn-discover-{issuance_id}",
        )
        t.add_done_callback(_log_task_exception)

    async def _discover_and_post_warning(
        self,
        issuance_id: str,
        feature,
        vtec_dict: dict,
        event: str,
        props,
    ) -> None:
        """Post a newly-discovered warning, bounded by _discover_sem for burst control."""
        async with self._discover_sem:
            try:
                # Subscribers are told even when the channel cannot be posted to.
                self._subscribe_once(
                    vtec_dict,
                    props.description or "",
                    event,
                    ugc_codes=(props.geocode.UGC or []) if props.geocode else [],
                    geometry=feature.geometry,
                )
                async with self.bot.state.claim_posted_warning(issuance_id) as claim:
                    event_ch = await self._resolve_warning_channel(
                        event, vtec_phenom=vtec_dict.get("phenom")
                    )
                    if event_ch is None:
                        self._retry_next_poll()
                        return
                    msg, area_desc = await self._post_warning(feature, event_ch, vtec_dict, event)
                    if msg is None:
                        self._retry_next_poll()
                        return

                    self.bot.state.active_warnings[issuance_id] = vtec_dict
                    try:
                        description = props.description or ""
                        params = props.parameters.model_dump() if props.parameters else {}
                        # Use VTEC-corrected event for severity detection
                        _, corrected_event, _, _ = get_warning_style(
                            event, description, params, vtec=vtec_dict
                        )
                        tornado_confidence, tornado_severity = get_tornado_attributes(
                            corrected_event, description, params
                        )
                        severity = get_warning_severity(corrected_event, description, params)
                        await claim.confirm(
                            msg.id,
                            msg.channel.id,
                            time.time(),
                            area=area_desc,
                            tornado_confidence=tornado_confidence,
                            tornado_severity=tornado_severity,
                            severity=severity,
                            raw_text=description,
                        )
                    except Exception as e:
                        logger.warning(f"Failed to persist {issuance_id}: {e}")
                        # Message already sent — register in-memory to prevent
                        # re-discovery on next poll (duplicate post)
                        self.bot.state.posted_warnings[issuance_id] = {
                            "message_id": msg.id,
                            "channel_id": msg.channel.id,
                            "area": area_desc,
                        }
            except Exception as e:
                logger.exception(f"Unhandled error discovering {issuance_id}: {e}")
                self._retry_next_poll()
            finally:
                self._in_flight_vtecs.discard(issuance_id)

    async def _post_warning(
        self,
        feature,
        channel: discord.abc.Messageable,
        vtec: dict,
        event: str,
        is_update: bool = False,
    ) -> tuple[discord.Message | None, str]:
        props = feature.properties
        description = props.description or ""
        params = props.parameters.model_dump() if props.parameters else {}
        emoji, display_event, color, footer_id = get_warning_style(
            event, description, params, vtec=vtec
        )
        vtec_id = vtec["vtec_id"]

        ugc_codes = (props.geocode.UGC or []) if props.geocode else []
        area_desc = _area_with_state(props.areaDesc or "", ugc_codes)

        prev_area = ""
        if is_update:
            prev_area = self.bot.state.posted_warnings.get(vtec_id, {}).get("area", "")

        concise_text = build_concise_warning_text(
            display_event,
            vtec,
            feature=feature.model_dump(),
            ugc_codes=ugc_codes,
            is_update=is_update,
            prev_area=prev_area,
        )

        # Log significant events (tornadoes, hail, wind) to DB
        try:
            await self._check_and_log_significant_event(event, description, vtec, params)
        except Exception as e:
            logger.exception(f"Could not log significant event {vtec_id}: {e}")

        embed = discord.Embed(
            title=f"{emoji} {display_event}",
            description=concise_text,
            color=color,
            timestamp=datetime.now(timezone.utc),
        )
        footer_text = f"VTEC {vtec_id}"
        if footer_id:
            footer_text += f" | {footer_id}"
        embed.set_footer(text=footer_text)

        # Download IEM Autoplot image (only if we have a real ETN, or it's an SPS).
        # Launched in background after the message is sent so the safety-critical
        # warning text is never delayed by IEM's autoplot generation latency.
        should_image = _should_image_warning(vtec)

        msg = await safe_send(
            channel,
            context=f"warning {event} {vtec_id}",
            embed=embed,
        )
        if not msg:
            return msg, area_desc
        logger.info(f"Posted {event} {vtec_id}")

        if should_image:
            from cogs.warning_format import _attach_warning_image_async

            t = asyncio.create_task(
                _attach_warning_image_async(msg, vtec, vtec_id),
                name=f"warn-img-{vtec_id}",
            )
            t.add_done_callback(_log_task_exception)

        return msg, area_desc

    @auto_poll_warnings.before_loop
    async def before_poll(self):
        await self.bot.wait_until_ready()
        await self._audit_warning_channels()

    async def _audit_warning_channels(self):
        """Check all configured warning channels at startup; report perm issues."""
        channel_ids = {
            TOR_CHANNEL_ID,
            SVR_CHANNEL_ID,
            FFW_CHANNEL_ID,
            SPS_CHANNEL_ID,
            WARNINGS_CHANNEL_ID,
        }
        for ch_id in channel_ids:
            if not ch_id:
                continue
            ch = self.bot.get_channel(ch_id)
            if not ch:
                logger.warning(
                    f"Warning channel {ch_id} not found in cache at startup — may not be visible to bot"
                )
                continue
            missing = self._check_channel_perms(ch)
            if missing:
                await self._notify_channel_error(ch, missing)

    @auto_poll_warnings.after_loop
    async def after_loop(self):
        if self.auto_poll_warnings.is_being_cancelled():
            return
        task = self.auto_poll_warnings.get_task()
        try:
            exc = task.exception() if task else None
        except Exception:
            exc = None
        if exc:
            logger.error(
                f"auto_poll_warnings stopped: {type(exc).__name__}: {exc}",
                exc_info=exc,
            )


async def setup(bot: commands.Bot):
    await bot.add_cog(WarningsCog(bot))
