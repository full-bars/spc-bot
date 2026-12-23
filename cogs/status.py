# cogs/status.py
import asyncio
import logging
import resource
import socket
from datetime import datetime, timedelta, timezone
from typing import Optional

import aiohttp
import discord
from discord.ext import commands, tasks

import utils.http as _http
from cogs.mesoscale import (
    clean_md_text_for_discord,
    extract_md_body,
    fetch_latest_md_numbers,
    fetch_md_details,
)
from config import MANUAL_CACHE_FILE, SCP_IMAGE_URLS, SPC_URLS, WPC_IMAGE_URLS, __version__
from utils.channel_health import channel_report
from utils.cache import (
    check_all_urls_exist_parallel,
    download_images_parallel,
    download_single_image,
    format_timedelta,
)
from utils.db import get_write_failure_count
from utils.discord_gateway import update_gateway_info
from utils.spc_outlook import get_current_risk_display, get_high_risk_polygon, peek_active_labels
from utils.spc_urls import get_spc_urls

logger = logging.getLogger("spc_bot")


def format_severity_line(
    emoji: str, phenom: str, total: int, buckets: list[tuple[str, int]]
) -> str:
    """Format one 'Warning Labels' severity line: total + non-zero buckets.

    ``buckets`` is an ordered list of (label, count) pairs whose counts are
    mutually exclusive AND exhaustive — every warning counted in ``total``
    must land in exactly one bucket (the stats query guarantees this via a
    catch-all standard bucket), so the shown sub-counts always sum to
    ``total``. Zero-count buckets are omitted.
    """
    parts = [f"{count} {label}" for label, count in buckets if count > 0]
    suffix = " · " + " · ".join(parts) if parts else ""
    return f"{emoji} **{total}** {phenom}{suffix}"


async def send_with_handling(source, content: str, file_paths=None, view=None):
    file_paths = file_paths or []
    files = []
    for fp in file_paths:
        try:
            files.append(discord.File(fp))
        except Exception as e:
            logger.warning(f"Could not create discord.File from {fp}: {e}")
    try:
        kwargs = {"content": content, "files": files}
        if view:
            kwargs["view"] = view

        if hasattr(source, "response") and getattr(source, "response", None) is not None:
            await source.followup.send(**kwargs)
        else:
            await source.send(**kwargs)
    except discord.HTTPException as e:
        if e.status == 413:
            logger.exception(f"Discord file size limit exceeded: {e}")
        else:
            logger.exception(f"Discord send failed: {e}")
    except Exception as e:
        logger.exception(f"Unexpected error sending message: {e}")


async def fetch_and_send_weather_images(
    source, urls, title: str, state, use_cached: bool = False, view=None
):
    if not await check_all_urls_exist_parallel(urls):
        msg = f"{title.replace('**Latest ', '').replace('**', '')} not currently available."
        try:
            if hasattr(source, "response") and getattr(source, "response", None) is not None:
                await source.followup.send(msg)
            else:
                await source.send(msg)
        except discord.HTTPException as e:
            logger.debug(f"Could not send fallback message: {e}")
        return

    files = await download_images_parallel(
        urls, MANUAL_CACHE_FILE, state.manual_cache, use_cached=use_cached
    )
    if files:
        await send_with_handling(source, title, file_paths=files, view=view)
    else:
        msg = f"No new {title.replace('**Latest ', '').replace('**', '').lower()} available."
        try:
            if hasattr(source, "response") and getattr(source, "response", None) is not None:
                await source.followup.send(msg)
            else:
                await source.send(msg)
        except discord.HTTPException as e:
            logger.debug(f"Could not send fallback message: {e}")


class MDPaginatorView(discord.ui.View):
    def __init__(self, bot, interaction, md_data):
        super().__init__(timeout=300)
        self.bot = bot
        self.interaction = interaction
        self.md_data = md_data
        self.index = 0
        self.message = None
        self._update_buttons()

    def _update_buttons(self):
        self.prev_btn.disabled = self.index == 0
        self.next_btn.disabled = self.index >= len(self.md_data) - 1

    def build_response(self) -> tuple:
        """Returns (content, embeds, files) for the current MD."""
        data = self.md_data[self.index]
        md_num = data["num"]
        raw_text = data["raw_text"]
        from_cache = data["from_cache"]
        cache_path = data["cache_path"]

        # 1. First embed: The Image (on top)
        md_page_url = f"https://www.spc.noaa.gov/products/md/md{md_num}.html"
        img_embed = discord.Embed(
            title=f"🌩️ SPC Mesoscale Discussion #{int(md_num)}",
            url=md_page_url,
            color=discord.Color.dark_orange(),
        )

        files = []
        if cache_path:
            files.append(discord.File(cache_path, filename=f"md_{md_num}.png"))
            img_embed.set_image(url=f"attachment://md_{md_num}.png")

        # 2. Second embed: The Text (below image)
        cleaned_text = clean_md_text_for_discord(raw_text)
        text_embed = discord.Embed(
            description=cleaned_text[:4090],  # Stay under Discord embed limit
            color=discord.Color.dark_orange(),
        )

        footer_text = f"MD {self.index + 1} of {len(self.md_data)}"
        if from_cache:
            footer_text = f"⚠️ SPC website unreachable — image served from cache | {footer_text}"
        text_embed.set_footer(text=footer_text)

        return None, [img_embed, text_embed], files

    @discord.ui.button(label="◀ Prev", style=discord.ButtonStyle.secondary)
    async def prev_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.index = max(0, self.index - 1)
        self._update_buttons()
        content, embeds, files = self.build_response()
        await interaction.response.edit_message(
            content=content, embeds=embeds, attachments=files, view=self
        )

    @discord.ui.button(label="Next ▶", style=discord.ButtonStyle.secondary)
    async def next_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.index = min(len(self.md_data) - 1, self.index + 1)
        self._update_buttons()
        content, embeds, files = self.build_response()
        await interaction.response.edit_message(
            content=content, embeds=embeds, attachments=files, view=self
        )

    @discord.ui.button(label="🪄 TL;DR", style=discord.ButtonStyle.primary)
    async def tldr_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        cog = self.bot.get_cog("AI Summaries")
        if cog:
            md_num = self.md_data[self.index]["num"]
            await cog._handle_md_summary(interaction, str(md_num))
        else:
            await interaction.response.send_message(
                "AI features not currently available.", ephemeral=True
            )

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except Exception:
                pass


async def is_owner(interaction: discord.Interaction) -> bool:
    """Check if the user is the bot owner."""
    if interaction.user.id == interaction.client.owner_id:
        return True
    application = interaction.client.application
    if application is None:
        application = await interaction.client.application_info()

    owner = application.owner
    if isinstance(owner, discord.Team):
        return any(m.id == interaction.user.id for m in owner.members)
    return owner is not None and owner.id == interaction.user.id


class StatusView(discord.ui.View):
    def __init__(self, bot, interaction):
        super().__init__(timeout=300)
        self.bot = bot
        self.interaction = interaction
        self.message = None
        self.detailed = False
        self.should_update = True

    async def _get_cluster_status(self) -> str:
        """Fetch cluster status from Redis (Primary/Standby state)."""
        try:
            from utils.state_store import _get_redis_client
            import time

            redis = _get_redis_client()

            # Get all registered nodes
            nodes_data = await redis.hgetall("spcbot:nodes")
            lease_holder = await redis.get("spcbot:primary_url")
            if isinstance(lease_holder, bytes):
                lease_holder = lease_holder.decode()

            if not nodes_data:
                return "*(No nodes registered)*"

            now = int(time.time())
            stale_threshold = 90  # 3 sync cycles (30s each) + grace period

            lines = []
            for raw_identity, timestamp_str in sorted(nodes_data.items()):
                # Redis may return bytes when decode_responses is off — normalize
                # so the string parsing below is safe on either client config.
                identity = (
                    raw_identity.decode() if isinstance(raw_identity, bytes) else raw_identity
                )
                try:
                    timestamp = int(float(timestamp_str))
                    age = now - timestamp
                    is_stale = age > stale_threshold

                    # Skip stale entries (process restarts from hours ago)
                    if is_stale:
                        continue

                    # Parse identity: "P:hostname:uuid" or "S:hostname:uuid"
                    parts = identity.split(":")
                    if len(parts) >= 2:
                        is_lease_holder = identity == lease_holder
                        lease_mark = " (holds lease)" if is_lease_holder else ""

                        if parts[0] == "P":
                            role = "🟢 PRIMARY"
                        elif is_lease_holder:
                            # Standby-configured node that promoted — show as failover primary
                            role = "🟠 PRIMARY ⚠️ FAILOVER"
                        else:
                            role = "🟡 STANDBY"
                        hostname = parts[1]

                        lines.append(f"{role} `{hostname}` ✓{lease_mark}")
                except (ValueError, IndexError):
                    lines.append(f"`{identity}` *(parse error)*")

            status_text = "\n".join(lines) if lines else "*(Unable to parse node data)*"

            # Add failover stats for the current node
            st = self.bot.state
            stats = []
            if st.failover_count > 0:
                stats.append(f"Failovers: `{st.failover_count}`")
            if st.lease_renewals > 0:
                stats.append(f"Renewals: `{st.lease_renewals}`")
            if st.sync_failures > 0:
                stats.append(f"Sync Errs: `{st.sync_failures}`")

            if stats:
                status_text += "\n" + " | ".join(stats)

            return status_text
        except Exception as e:
            logger.debug(f"Could not fetch cluster status: {e}")
            return "*(Redis unavailable)*"

    async def build_embeds(self) -> list:
        now = datetime.now(timezone.utc)
        hostname = socket.gethostname()
        host_ip = "unknown"
        try:
            # Get public IP from ipinfo.io
            session = await _http.ensure_session()
            async with session.get(
                "https://ipinfo.io/ip", timeout=aiohttp.ClientTimeout(total=5)
            ) as resp:
                if resp.status == 200:
                    host_ip = (await resp.text()).strip()
        except Exception:
            pass

        import os as _os

        _configured_primary = _os.getenv("IS_PRIMARY", "true").lower() == "true"
        _is_failover = self.bot.state.is_primary and not _configured_primary

        if _is_failover:
            role = "PRIMARY ⚠️ FAILOVER"
            color = discord.Color.orange()
        elif self.bot.state.is_primary:
            role = "PRIMARY"
            color = discord.Color.green()
        else:
            role = "STANDBY"
            color = discord.Color.gold()

        embed = discord.Embed(
            title="🛰️ SPCBot System Status",
            description=f"Operational Overview | **{role}** node",
            color=color,
            timestamp=now,
        )

        # System Info
        uptime_str = (
            format_timedelta(now - self.bot.state.bot_start_time)
            if self.bot.state.bot_start_time
            else "unknown"
        )
        rss_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        system_val = (
            f"**Host:** `{hostname}` (`{host_ip}`)\n"
            f"**Uptime:** `{uptime_str}`\n"
            f"**Memory:** `{rss_kb / 1024:.1f} MB`"
        )
        embed.add_field(name="🖥️ System", value=system_val, inline=True)

        # Connectivity
        import importlib.util

        rust_status = "⚪ UNAVAILABLE"
        if importlib.util.find_spec("spc_rust_core"):
            rust_status = "🟢 ACTIVE"

        nwws_status = "🔴 DISCONNECTED"
        nwws_cog = self.bot.get_cog("NWWSCog")
        nwws_queue_depth: int | None = None
        python_client = getattr(nwws_cog, "xmpp_client", None)
        python_up = bool(python_client and python_client.is_connected)
        if nwws_cog and getattr(nwws_cog, "_use_rust", False):
            rust_up = False
            try:
                import spc_rust_core

                rust_stats = spc_rust_core.nwws_stats()
                rust_up = bool(rust_stats.get("is_connected"))
                q = rust_stats.get("queue_depth", 0)
                if q > 0:
                    nwws_queue_depth = q
            except Exception:
                logger.debug("NWWS stats unavailable", exc_info=True)
            if getattr(nwws_cog, "fallback_active", False) is True:
                nwws_status = (
                    "🟠 CONNECTED (Python fallback, Rust is quiet)"
                    if python_up
                    else "🔴 Rust is quiet, Python fallback connecting..."
                )
            elif rust_up:
                nwws_status = "🟢 CONNECTED (Rust)"
            else:
                nwws_status = "🟡 CONNECTING... (Rust)"
        elif python_client:
            nwws_status = "🟢 CONNECTED (Python)" if python_up else "🟡 CONNECTING..."
        elif nwws_cog:
            nwws_status = "🟡 CONNECTING..." if self.bot.state.is_primary else "⚪ STANDBY"

        iembot_status = "🔴 STOPPED"
        iembot_cog = self.bot.get_cog("IEMBotCog")
        if iembot_cog and iembot_cog.poll_iembot_feed.is_running():
            iembot_status = "🟢 POLLING"
        elif iembot_cog:
            iembot_status = "⚪ STANDBY" if not self.bot.state.is_primary else "🔴 STOPPED"

        nwws_ping = self.bot.state.nwws_ping
        iembot_ping = self.bot.state.iembot_ping
        http_lat = self.bot.state.http_latency
        session_ok = _http.http_session is not None and not _http.http_session.closed
        nwws_line = f"**NWWS-OI:** {nwws_status}"
        if nwws_ping:
            nwws_line += f" (`{nwws_ping:.0f}ms`)"
        if nwws_queue_depth:
            nwws_line += f" ⚠️ queue: {nwws_queue_depth}"
        last_product = getattr(nwws_cog, "last_product_at", None)
        if isinstance(last_product, float):
            quiet = now.timestamp() - last_product
            nwws_line += f" · last product {quiet:.0f}s ago" + (" ⚠️" if quiet > 600 else "")
        nwws_line += "\n"
        api_ok = getattr(self.bot.get_cog("WarningsCog"), "last_api_success", None)
        if isinstance(api_ok, float):
            age = now.timestamp() - api_ok
            nwws_line += f"**NWS API:** read {age:.0f}s ago" + (" ⚠️" if age > 300 else "") + "\n"
        conn_val = (
            f"**Rust Core:** {rust_status}\n"
            + nwws_line
            + f"**IEMBot:** {iembot_status}"
            + (f" (`{iembot_ping:.0f}ms`)\n" if iembot_ping else "\n")
            + f"**HTTP:** {'🟢 OK' if session_ok else '🔴 CLOSED'}"
            + (f" (`{http_lat * 1000:.1f}ms`)" if http_lat else "")
        )
        embed.add_field(name="📡 Connectivity", value=conn_val, inline=True)

        # Per-host HTTP latency breakdown (P50 / P95)
        by_host = self.bot.state.http_latency_by_host
        if by_host:
            # Sort hosts by sample count descending — busy endpoints first
            ranked = sorted(by_host.items(), key=lambda kv: -len(kv[1]))[:5]
            host_lines = []
            for host, samples in ranked:
                pct = self.bot.state.http_latency_percentiles(host)
                if pct is None:
                    continue
                p50, p95 = pct
                host_lines.append(
                    f"`{host}` — p50 `{p50 * 1000:.0f}ms` p95 `{p95 * 1000:.0f}ms` "
                    f"(n={len(samples)})"
                )
            if host_lines:
                embed.add_field(
                    name="🌐 HTTP Endpoints",
                    value="\n".join(host_lines),
                    inline=False,
                )

        # Performance metrics
        nwws_tput = self.bot.state.nwws_throughput
        iem_lat = self.bot.state.iembot_latency
        discord_rtt = self.bot.latency * 1000  # Convert to ms

        perf_val = f"**Discord RTT:** `{discord_rtt:.1f}ms`\n"
        if nwws_tput is not None:
            perf_val += f"**NWWS Throughput:** `{nwws_tput * 60:.1f} msg/min`"
        else:
            perf_val += "**NWWS Throughput:** `---`"
        perf_val += (
            f"\n**IEMBot Delay:** `{iem_lat:.1f}s`*"
            if iem_lat is not None
            else "\n**IEMBot Delay:** `---`"
        )

        embed.add_field(name="⏱️ Performance", value=perf_val, inline=True)

        # Discord Gateway Info
        gateway_val = ""
        if self.bot.state.discord_gateway_location:
            gateway_val += f"**Location:** `{self.bot.state.discord_gateway_location}`\n"
        if self.bot.state.discord_gateway_ip:
            gateway_val += f"**IP:** `{self.bot.state.discord_gateway_ip}`"
        else:
            gateway_val = "*(Resolving...)*"

        if gateway_val:
            embed.add_field(name="🌐 Discord Gateway", value=gateway_val, inline=True)

        # Environment — refresh outlook cache (30-min TTL makes this a no-op
        # most of the time, but keeps auto-refresh accurate after new issuances)
        try:
            await get_high_risk_polygon()
        except Exception as e:
            logger.debug(f"Outlook peek failed: {e}")
        risk_label = get_current_risk_display()
        active_high_risk = peek_active_labels()
        env_val = f"**SPC Day 1:** `{risk_label}`\n"
        if active_high_risk:
            env_val += "*(Sounding Sweep Armed)*\n"
        active_warnings = self.bot.state.active_warnings
        warn_total = len(active_warnings)
        if warn_total:
            _phenom_label = {"TO": "🌪️ TOR", "SV": "⛈️ SVR", "FF": "🌊 FFW", "MA": "🚢 MAR"}
            counts: dict[str, int] = {}
            for vtec in active_warnings.values():
                p = vtec.get("phenom", "?") if isinstance(vtec, dict) else "?"
                counts[p] = counts.get(p, 0) + 1
            warn_detail = " | ".join(
                f"{_phenom_label.get(p, p)} `{n}`" for p, n in sorted(counts.items())
            )
            warn_line = f"**Active Warnings:** `{warn_total}` — {warn_detail}"
        else:
            warn_line = "**Active Warnings:** `0`"
        env_val += (
            f"**Active MDs:** `{len(self.bot.state.active_mds)}`\n"
            f"**Active Watches:** `{len(self.bot.state.active_watches)}`\n" + warn_line
        )
        embed.add_field(name="🌩️ Environment", value=env_val, inline=True)

        # AI Metrics
        import config
        from utils.state_store import _get_redis_client

        ai_status = "🔴 DISCONNECTED"
        if config.OPENCODE_API_KEY or config.GEMINI_API_KEY:
            ai_status = "🟢 ACTIVE"

        try:
            redis = _get_redis_client()
            today_str = now.strftime("%Y%m%d")
            ai_calls = int((await redis.get(f"ai_api_calls_{today_str}")) or 0)
            ai_hits = int((await redis.get(f"ai_cache_hits_{today_str}")) or 0)
        except Exception:
            ai_calls = 0
            ai_hits = 0

        total_reqs = ai_calls + ai_hits
        hit_rate = (ai_hits / total_reqs * 100) if total_reqs > 0 else 0
        ai_val = (
            f"**Endpoint:** {ai_status}\n"
            f"**Daily Calls:** `{ai_calls}`\n"
            f"**Cache Hits:** `{ai_hits}` (`{hit_rate:.0f}%`)"
        )
        embed.add_field(name="🧠 AI Subsystem", value=ai_val, inline=True)

        # Warning severity health check
        try:
            from utils.db import get_warning_stats

            stats = await get_warning_stats(since=(now - timedelta(hours=6)).timestamp())
            t, s, f = stats.get("tor", {}), stats.get("svr", {}), stats.get("ffw", {})
            sev_val = "\n".join(
                (
                    format_severity_line(
                        "🌪️",
                        "tor",
                        t.get("total", 0),
                        [
                            ("TOR", t.get("standard", 0)),
                            ("TORP", t.get("pds", 0)),
                            ("TORE", t.get("emergency", 0)),
                        ],
                    ),
                    format_severity_line(
                        "⛈️",
                        "svr",
                        s.get("total", 0),
                        [
                            ("SVR", s.get("standard", 0)),
                            ("SVRC", s.get("considerable", 0)),
                            ("SVRD", s.get("destructive", 0)),
                        ],
                    ),
                    format_severity_line(
                        "🌊",
                        "ffw",
                        f.get("total", 0),
                        [
                            ("FFW", f.get("standard", 0)),
                            ("FFWC", f.get("considerable", 0)),
                            ("FFE", f.get("emergency", 0)),
                        ],
                    ),
                )
            )
        except Exception as e:
            sev_val = f"⚠️ Error: {e}"
        embed.add_field(name="📋 Warning Labels (6h)", value=sev_val, inline=True)

        # Cluster status (Primary/Standby nodes)
        cluster_val = await self._get_cluster_status()
        embed.add_field(name="🔗 Cluster Status", value=cluster_val, inline=False)

        # Posting channels
        try:
            report = await channel_report(self.bot)
            broken = [d for d in report if d.broken]
            if broken:
                channels_val = "\n".join(d.line() for d in broken)[:980]
                channels_val += "\nDetails: `/displaysetup`"
                embed.color = discord.Color.red()
            else:
                channels_val = f"✅ Can post to all {sum(not d.disabled for d in report)}"
        except Exception as e:
            channels_val = f"⚠️ Error: {e}"
        embed.add_field(name="📮 Posting Channels", value=channels_val, inline=False)

        # Circuits
        open_circuits = [
            h for h in _http.circuit_breaker.failures if _http.circuit_breaker.is_open(h)
        ]
        if open_circuits:
            embed.add_field(
                name="🔌 Open Circuits",
                value=", ".join(f"`{h}`" for h in open_circuits),
                inline=False,
            )
            embed.color = discord.Color.red()

        # DB write health
        db_failures = get_write_failure_count()
        if db_failures > 0:
            embed.add_field(
                name="🗄️ DB Write Failures",
                value=f"`{db_failures}` consecutive write failure(s) — check disk / WAL",
                inline=False,
            )
            embed.color = discord.Color.red()

        # Recent activity (condensed)
        recent_lines = []
        sorted_posts = sorted(
            [(k, v) for k, v in self.bot.state.last_post_times.items() if v],
            key=lambda x: x[1],
            reverse=True,
        )[:5]

        for key, dt in sorted_posts:
            ago = now - dt
            recent_lines.append(f"**{key}:** {format_timedelta(ago)} ago")

        if recent_lines:
            embed.add_field(name="🔄 Recent Activity", value="\n".join(recent_lines), inline=False)

        update_msg = " | Live Auto-refresh" if self.should_update else ""
        embed.set_footer(text=f"WXModelBot v{__version__}{update_msg}")

        embeds = [embed]

        if self.detailed:
            task_embed = discord.Embed(title="📋 Bot Task Details", color=color)
            task_labels = {
                "auto_post_spc": "NOAA-SPC outlooks",
                "aggressive_check_spc": "NOAA-SPC aggressive check",
                "auto_post_spc48": "NOAA-SPC Day 4-8",
                "auto_post_md": "NOAA-SPC mesoscale discussions",
                "auto_post_watches": "NOAA-SPC watches",
                "auto_post_scp": "NIU/Gensini SCP graphics",
                "csu_mlp_daily_poll": "CSU-MLP forecasts",
                "wxnext_daily_poll": "NCAR WxNext2",
                "periodic_cleanup": "periodic cache cleanup",
                "poll_iembot_feed": "IEMBot real-time feed",
                "sync_loop": "Failover standby sync",
                "auto_sounding_watches": "Sounding monitor",
                "monitor_special_soundings": "Special-release sounding monitor",
                "monitor_high_risk_soundings": "High-risk sounding sweep",
            }
            task_lines = []
            for _cog_name, cog in self.bot.cogs.items():
                for task_name in dir(cog):
                    task = getattr(cog, task_name, None)
                    if isinstance(task, tasks.Loop):
                        status = "🟢" if task.is_running() else "🔴"
                        label = task_labels.get(task_name, task_name)
                        task_lines.append(f"{status} `{label}`")

            if task_lines:
                task_embed.description = "\n".join(task_lines)
            embeds.append(task_embed)

        return embeds

    async def start_auto_update(self):
        """Refresh the status embed every 5s for the duration of the view timeout (5m)."""
        while self.should_update:
            await asyncio.sleep(5)
            if not self.should_update:
                break
            try:
                embeds = await self.build_embeds()
                await self.message.edit(embeds=embeds, view=self)
            except Exception:
                self.should_update = False
                break

    @discord.ui.button(label="Show Task Details", style=discord.ButtonStyle.secondary, emoji="📋")
    async def toggle_details_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.detailed = not self.detailed
        button.label = "Hide Task Details" if self.detailed else "Show Task Details"
        embeds = await self.build_embeds()
        await interaction.response.edit_message(embeds=embeds, view=self)

    @discord.ui.button(label="Stop Refresh", style=discord.ButtonStyle.danger, emoji="🛑")
    async def stop_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.should_update = False
        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(view=self)
        self.stop()

    async def on_timeout(self):
        self.should_update = False
        for item in self.children:
            item.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except Exception:
                pass


class TaskMgrView(discord.ui.View):
    def __init__(self, bot, interaction):
        super().__init__(timeout=600)
        self.bot = bot
        self.interaction = interaction
        self.message = None
        self.should_update = True

    async def build_embed(self) -> discord.Embed:
        now = datetime.now(timezone.utc)
        color = discord.Color.blue()
        embed = discord.Embed(
            title="🖥️ SPCBot Task Manager",
            description="Real-time background task monitoring",
            color=color,
            timestamp=now,
        )

        task_labels = {
            "auto_post_spc": "NOAA-SPC outlooks",
            "aggressive_check_spc": "NOAA-SPC aggressive check",
            "auto_post_spc48": "NOAA-SPC Day 4-8",
            "auto_post_md": "NOAA-SPC mesoscale discussions",
            "auto_post_watches": "NOAA-SPC watches",
            "auto_post_scp": "NIU/Gensini SCP graphics",
            "csu_mlp_daily_poll": "CSU-MLP forecasts",
            "wxnext_daily_poll": "NCAR WxNext2",
            "periodic_cleanup": "periodic cache cleanup",
            "poll_iembot_feed": "IEMBot real-time feed",
            "sync_loop": "Failover standby sync",
            "auto_sounding_watches": "Sounding monitor",
            "monitor_special_soundings": "Special-release sounding monitor",
            "monitor_high_risk_soundings": "High-risk sounding sweep",
        }

        task_lines = []
        for _cog_name, cog in self.bot.cogs.items():
            for task_name in dir(cog):
                task = getattr(cog, task_name, None)
                if isinstance(task, tasks.Loop):
                    status = "🟢" if task.is_running() else "🔴"
                    label = task_labels.get(task_name, task_name)
                    # Show next iteration time if running
                    next_iter = ""
                    if task.is_running() and task.next_iteration:
                        diff = task.next_iteration - now
                        next_iter = f" (next in {format_timedelta(diff)})"

                    task_lines.append(f"{status} `{label:<28}`{next_iter}")

        if task_lines:
            embed.description = "```\n" + "\n".join(task_lines) + "\n```"

        rss_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        embed.set_footer(text=f"Memory: {rss_kb / 1024:.1f} MB | Auto-refreshing every 30s")
        return embed

    async def start_auto_update(self):
        while self.should_update:
            await asyncio.sleep(30)
            if not self.should_update:
                break
            try:
                embed = await self.build_embed()
                await self.message.edit(embed=embed, view=self)
            except Exception:
                self.should_update = False
                break

    @discord.ui.button(label="Refresh", style=discord.ButtonStyle.primary, emoji="🔄")
    async def refresh_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed = await self.build_embed()
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="Stop Refresh", style=discord.ButtonStyle.danger, emoji="🛑")
    async def stop_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.should_update = False
        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(view=self)
        self.stop()

    async def on_timeout(self):
        self.should_update = False
        for item in self.children:
            item.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except Exception:
                pass


class LogView(discord.ui.View):
    def __init__(self, bot, interaction):
        super().__init__(timeout=300)
        self.bot = bot
        self.interaction = interaction
        self.message = None
        self.should_update = True
        self.prev_logs = set()  # Track which logs we've already shown

    def build_content(self) -> str:
        logs = []
        new_count = 0

        if hasattr(self.bot, "log_handler"):
            all_logs = self.bot.log_handler.get_logs()
            logs = all_logs

            # Count how many logs are new (not in prev_logs)
            for log in logs:
                if log not in self.prev_logs:
                    new_count += 1

            # Remember all current logs for next refresh
            self.prev_logs = set(logs)

        if not logs:
            logs = ["(no logs yet)"]

        content = "🛰️ **SPCBot Live Console Output**\n"
        content += f"*Recent logs (updates every 5s, {new_count} new)*\n"
        content += "```\n"
        content += "\n".join(logs)
        content += "\n```"

        # Truncate to Discord's 2000-character limit
        if len(content) > 2000:
            content = content[:1990] + "\n...*"

        return content

    async def start_auto_update(self):
        logger.debug("LogView: Starting auto-update task")
        update_count = 0
        while self.should_update:
            await asyncio.sleep(5)
            if not self.should_update:
                break
            try:
                content = self.build_content()
                await self.message.edit(content=content, view=self)
                update_count += 1
                logger.debug(f"LogView: Auto-update #{update_count}, tail_index={self.tail_index}")
            except discord.errors.NotFound:
                logger.debug("LogView: Message was deleted, stopping auto-update")
                self.should_update = False
                break
            except Exception as e:
                logger.warning(f"LogView: Failed to update message: {e}")
                self.should_update = False
                break

    @discord.ui.button(label="Stop Stream", style=discord.ButtonStyle.danger, emoji="🛑")
    async def stop_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.should_update = False
        for item in self.children:
            item.disabled = True
        try:
            await interaction.response.defer()
            await self.message.edit(view=self)
            logger.debug("LogView: Stop button pressed, stream ended")
        except Exception as e:
            logger.warning(f"LogView: Failed to handle stop button: {e}")

    async def on_timeout(self):
        self.should_update = False
        for item in self.children:
            item.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except Exception:
                pass


class StatusCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    # ── Prefix commands ──────────────────────────────────────────────────

    @commands.command(name="scp_cmd")
    async def scp_prefix(self, ctx):
        await fetch_and_send_weather_images(
            ctx,
            SCP_IMAGE_URLS,
            "**Latest SCP Forecast Graphics**",
            self.bot.state,
            use_cached=True,
        )

    @commands.command(name="spc1")
    async def spc1_prefix(self, ctx):
        from cogs.outlooks import OutlookSummaryView

        urls = await get_spc_urls(1)
        await fetch_and_send_weather_images(
            ctx,
            urls,
            "**Latest SPC Day 1 Outlooks**",
            self.bot.state,
            use_cached=True,
            view=OutlookSummaryView("1"),
        )

    @commands.command(name="spc2")
    async def spc2_prefix(self, ctx):
        from cogs.outlooks import OutlookSummaryView

        urls = await get_spc_urls(2)
        await fetch_and_send_weather_images(
            ctx,
            urls,
            "**Latest SPC Day 2 Outlooks**",
            self.bot.state,
            use_cached=True,
            view=OutlookSummaryView("2"),
        )

    @commands.command(name="spc3")
    async def spc3_prefix(self, ctx):
        from cogs.outlooks import OutlookSummaryView

        urls = await get_spc_urls(3)
        await fetch_and_send_weather_images(
            ctx,
            urls,
            "**Latest SPC Day 3 Outlooks**",
            self.bot.state,
            use_cached=True,
            view=OutlookSummaryView("3"),
        )

    @commands.command(name="spc48")
    async def spc48_prefix(self, ctx):
        from cogs.outlooks import OutlookSummaryView

        await fetch_and_send_weather_images(
            ctx,
            SPC_URLS["48"],
            "**Latest SPC Day 4-8 Outlook**",
            self.bot.state,
            use_cached=False,
            view=OutlookSummaryView("48"),
        )

    @commands.command(name="wpc")
    async def wpc_prefix(self, ctx):
        await fetch_and_send_weather_images(
            ctx,
            WPC_IMAGE_URLS,
            "**WPC Excessive Rainfall Outlooks (Day 1-3)**",
            self.bot.state,
            use_cached=False,
        )

    # ── Slash commands ───────────────────────────────────────────────────

    @discord.app_commands.command(
        name="help",
        description="Show all available weather and bot commands",
    )
    async def help_slash(self, interaction: discord.Interaction):
        """Display a comprehensive list of bot commands."""
        embed = discord.Embed(
            title="🛰️ WXModelBot Command Help",
            description=(
                "I monitor SPC, WPC, and experimental models to provide real-time "
                "weather updates and analysis tools."
            ),
            color=discord.Color.blue(),
        )

        # Outlooks & Discussions
        embed.add_field(
            name="📅 Outlooks & Discussions",
            value=(
                "`/spc1` [fresh] - Day 1 Convective Outlook\n"
                "`/spc2` [fresh] - Day 2 Convective Outlook\n"
                "`/spc3` [fresh] - Day 3 Convective Outlook\n"
                "`/spc48` - Day 4-8 Probability Outlook\n"
                "`/md` - Show active Mesoscale Discussions"
            ),
            inline=True,
        )

        # Watches & Tornado Tracking
        embed.add_field(
            name="🚨 Watches & Tornadoes",
            value=(
                "`/watches` (`/ww`) - Active SPC watches overview\n"
                "`/recenttornadoes` - List recent confirmed tornadoes\n"
                "`/sigtor` - List significant (EF2+) tornadoes\n"
                "`/archive` - Search the forensics archive"
            ),
            inline=True,
        )

        # Warning Routing
        embed.add_field(
            name="⚙️ Warning Routing",
            value=(
                "`/enablewarnings` - Route a warning type to a channel\n"
                "`/disablewarnings` - Stop posting a warning type\n"
                "`/displaysetup` - Show current routing config"
            ),
            inline=True,
        )

        # Analysis & Analytics
        embed.add_field(
            name="📊 Analysis & Analytics",
            value=(
                "`/sounding` <loc> [time] - Observed soundings\n"
                "`/hodograph` <site> - Radar VWP plots\n"
                "`/topstats` [by] [year] - Tornado leaderboards\n"
                "`/verify` <wfo> [days] - Warning metrics (IEM Cow)\n"
                "`/riskmap` [days] - Historical risk frequency\n"
                "`/dayssince` - Streak since last TOR warning\n"
                "`/dailyrecap` [date] - Daily warning polygon summary\n"
                "`/tornadoheatmap` [days] - Tornado density map"
            ),
            inline=False,
        )

        # Models & System
        embed.add_field(
            name="🧪 Models & System",
            value=(
                "`/csu` <product> - CSU-MLP ML forecasts\n"
                "`/wxnext` - NCAR WxNext2 AI forecasts\n"
                "`/scp` - NIU Supercell Composite\n"
                "`/wpc` - WPC Flash Flood Outlooks\n"
                "`/fronts` - WPC Surface Fronts analysis\n"
                "`/wxsummary` - Project WxEye briefing\n"
                "`/download` <site> - Raw Level 2 Radar data\n"
                "`/downloaderstatus` - Radar downloader latency\n"
                "`/status` - Bot health & circuit status\n"
                "`/taskmgr` - Live task manager\n"
                "`/logs` - Live log stream"
            ),
            inline=False,
        )

        embed.set_footer(text=f"WXModelBot v{__version__} | Host: {socket.gethostname()}")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @discord.app_commands.command(name="scp", description="Get latest SCP Forecast Graphics")
    @discord.app_commands.describe(fresh="Bypass cache and fetch the latest images directly")
    async def scp_slash(self, interaction: discord.Interaction, fresh: Optional[bool] = False):
        await interaction.response.defer()
        await fetch_and_send_weather_images(
            interaction,
            SCP_IMAGE_URLS,
            "**Latest SCP Forecast Graphics**",
            self.bot.state,
            use_cached=not fresh,
        )

    @discord.app_commands.command(name="spc1", description="Get latest SPC Day 1 Outlooks")
    @discord.app_commands.describe(fresh="Bypass cache and fetch the latest images directly")
    async def spc1_slash(self, interaction: discord.Interaction, fresh: Optional[bool] = False):
        from cogs.outlooks import OutlookSummaryView

        await interaction.response.defer()
        urls = await get_spc_urls(1)
        await fetch_and_send_weather_images(
            interaction,
            urls,
            "**Latest SPC Day 1 Outlooks**",
            self.bot.state,
            use_cached=not fresh,
            view=OutlookSummaryView("1"),
        )

    @discord.app_commands.command(name="spc2", description="Get latest SPC Day 2 Outlooks")
    @discord.app_commands.describe(fresh="Bypass cache and fetch the latest images directly")
    async def spc2_slash(self, interaction: discord.Interaction, fresh: Optional[bool] = False):
        from cogs.outlooks import OutlookSummaryView

        await interaction.response.defer()
        urls = await get_spc_urls(2)
        await fetch_and_send_weather_images(
            interaction,
            urls,
            "**Latest SPC Day 2 Outlooks**",
            self.bot.state,
            use_cached=not fresh,
            view=OutlookSummaryView("2"),
        )

    @discord.app_commands.command(name="spc3", description="Get latest SPC Day 3 Outlooks")
    @discord.app_commands.describe(fresh="Bypass cache and fetch the latest images directly")
    async def spc3_slash(self, interaction: discord.Interaction, fresh: Optional[bool] = False):
        from cogs.outlooks import OutlookSummaryView

        await interaction.response.defer()
        urls = await get_spc_urls(3)
        await fetch_and_send_weather_images(
            interaction,
            urls,
            "**Latest SPC Day 3 Outlooks**",
            self.bot.state,
            use_cached=not fresh,
            view=OutlookSummaryView("3"),
        )

    @discord.app_commands.command(name="spc48", description="Get latest SPC Day 4-8 Outlook")
    async def spc48_slash(self, interaction: discord.Interaction):
        await interaction.response.defer()
        await fetch_and_send_weather_images(
            interaction,
            SPC_URLS["48"],
            "**Latest SPC Day 4-8 Outlook**",
            self.bot.state,
            use_cached=False,
        )

    @discord.app_commands.command(name="wpc", description="Get WPC Day 1-3 Rainfall Outlooks")
    async def wpc_slash(self, interaction: discord.Interaction):
        await interaction.response.defer()
        await fetch_and_send_weather_images(
            interaction,
            WPC_IMAGE_URLS,
            "**WPC Excessive Rainfall Outlooks (Day 1-3)**",
            self.bot.state,
            use_cached=False,
        )

    @discord.app_commands.command(
        name="md",
        description="Show all currently active SPC Mesoscale Discussions",
    )
    async def md_slash(self, interaction: discord.Interaction):
        await interaction.response.defer()
        logger.info("[/md] Command invoked (always fresh)")
        try:
            # We'll use a local fetch that doesn't mess with the auto-poster's cache
            md_numbers, _ = await fetch_latest_md_numbers(fresh=True)
            logger.info(f"[/md] Fetched {len(md_numbers) if md_numbers else 0} MD numbers")
        except Exception as e:
            logger.error(f"[/md] fetch_latest_md_numbers failed: {e}")
            await interaction.followup.send("Failed to fetch MD index.")
            return

        if not md_numbers:
            logger.info("[/md] No active MDs found")
            await interaction.followup.send("No active Mesoscale Discussions found.")
            return

        async def _hydrate(md_num: str):
            logger.info(f"[/md] Starting hydration for #{md_num}...")
            try:
                # Add a per-MD timeout to ensure one bad MD doesn't kill the whole command
                res = await asyncio.wait_for(fetch_md_details(md_num), timeout=15.0)
                image_url, summary, from_cache, raw_text = res

                # Extract the actual body text from the HTML
                body_text = extract_md_body(raw_text)
                logger.info(
                    f"[/md] Fetched details for #{md_num} (body size: {len(body_text) if body_text else 0})"
                )

                cache_path = None
                if image_url:
                    logger.info(f"[/md] Downloading image for #{md_num}...")
                    cache_path, _, _ = await download_single_image(
                        image_url, MANUAL_CACHE_FILE, self.bot.state.manual_cache
                    )
                    logger.info(f"[/md] Finished image download for #{md_num} (path: {cache_path})")
                return {
                    "num": md_num,
                    "summary": summary,
                    "from_cache": from_cache,
                    "raw_text": body_text,  # Use extracted body
                    "cache_path": cache_path,
                }
            except asyncio.TimeoutError:
                logger.warning(f"[/md] Hydration timed out for #{md_num}")
                return None
            except Exception as e:
                logger.error(f"[/md] Hydration failed for #{md_num}: {e}")
                return None

        # Hydrate all active MDs (usually 1-5, rarely >10)
        try:
            md_data = await asyncio.wait_for(
                asyncio.gather(*[_hydrate(num) for num in md_numbers]), timeout=45.0
            )
            md_data = [d for d in md_data if d is not None]
        except asyncio.TimeoutError:
            logger.error("[/md] Hydration timed out after 45s")
            await interaction.followup.send("Timed out fetching MD details from SPC.")
            return
        except Exception as e:
            logger.error(f"[/md] Hydration failed: {e}")
            await interaction.followup.send("Failed to load MD details.")
            return

        if not md_data:
            await interaction.followup.send("No MD data could be retrieved.")
            return

        view = MDPaginatorView(self.bot, interaction, md_data)
        if len(md_data) == 1:
            view.prev_btn.disabled = True
            view.next_btn.disabled = True

        content, embeds, files = view.build_response()
        msg = await interaction.followup.send(
            content=content, embeds=embeds, files=files, view=view, wait=True
        )
        view.message = msg
        logger.info("[/md] Successfully sent paginated response")

    @discord.app_commands.command(
        name="status",
        description="Show bot health, last post times, and current task state",
    )
    async def status_slash(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        # Proactively refresh — the 30-min TTL inside get_high_risk_polygon
        # makes this a no-op most of the time, but it guarantees /status is
        # accurate immediately after a restart.
        try:
            await get_high_risk_polygon()
        except Exception as e:
            logger.debug(f"Outlook peek failed: {e}")

        # Update Discord gateway information
        try:
            await update_gateway_info(self.bot)
        except Exception as e:
            logger.debug(f"Could not update gateway info: {e}")

        view = StatusView(self.bot, interaction)
        embeds = await view.build_embeds()
        msg = await interaction.followup.send(embeds=embeds, view=view, ephemeral=True, wait=True)
        view.message = msg
        asyncio.create_task(view.start_auto_update())

    @discord.app_commands.command(
        name="taskmgr",
        description="Live-updating background task manager (htop style)",
    )
    @discord.app_commands.check(is_owner)
    async def taskmgr_slash(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        view = TaskMgrView(self.bot, interaction)
        embed = await view.build_embed()
        msg = await interaction.followup.send(embed=embed, view=view, ephemeral=True, wait=True)
        view.message = msg
        asyncio.create_task(view.start_auto_update())

    @discord.app_commands.command(
        name="logs",
        description="Live-streaming bot console output (virtual terminal)",
    )
    @discord.app_commands.check(is_owner)
    async def logs_slash(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        view = LogView(self.bot, interaction)
        content = view.build_content()
        msg = await interaction.followup.send(content=content, view=view, ephemeral=True, wait=True)
        view.message = msg
        asyncio.create_task(view.start_auto_update())

    @discord.app_commands.command(
        name="compare",
        description="Show the last 4 issuances of a product to track SPC trends",
    )
    @discord.app_commands.describe(
        day="Which day product (day1, day2, day3, day48)",
        product="Which product (categorical, tornado, hail, wind)",
    )
    @discord.app_commands.choices(
        day=[
            discord.app_commands.Choice(name="Day 1", value="1"),
            discord.app_commands.Choice(name="Day 2", value="2"),
            discord.app_commands.Choice(name="Day 3", value="3"),
            discord.app_commands.Choice(name="Day 4-8", value="48"),
        ],
        product=[
            discord.app_commands.Choice(name="All (Cat + Hazards)", value="all"),
            discord.app_commands.Choice(name="Categorical", value="categorical"),
            discord.app_commands.Choice(name="Tornado", value="tornado"),
            discord.app_commands.Choice(name="Hail", value="hail"),
            discord.app_commands.Choice(name="Wind", value="wind"),
        ],
    )
    async def compare_slash(
        self,
        interaction: discord.Interaction,
        day: str,
        product: str,
    ):
        await interaction.response.defer()
        try:
            day_num = int(day)

            # Handle "all" product type
            if product == "all":
                if day_num == 48:
                    await interaction.followup.send(
                        "Day 4-8 does not have hazard breakdowns.", ephemeral=True
                    )
                    return
                products_to_fetch = ["categorical", "tornado", "wind", "hail"]
            else:
                products_to_fetch = [product]

            # Fetch last 4 issuances for each product
            all_files = []
            for prod in products_to_fetch:
                # Get all archived versions, newest first
                from utils.compare_utils import _get_all_versions_for_product, _get_product_key

                product_key = _get_product_key(day_num, prod)
                versions = _get_all_versions_for_product(product_key)

                # Take up to 4 most recent versions
                recent_versions = versions[:4]

                if not recent_versions:
                    logger.info(f"/compare fallback: fetching {prod} for day{day_num} from API")
                    # Fallback: fetch latest from API
                    try:
                        if day_num == 48:
                            urls = SPC_URLS.get("48", [])
                        else:
                            urls = await get_spc_urls(day_num)

                        # Filter to requested product
                        product_url = None
                        for url in urls:
                            url_lower = url.lower()
                            if prod == "categorical":
                                if (
                                    f"day{day_num}otlk" in url_lower
                                    or f"day{day_num}prob" in url_lower
                                ):
                                    if (
                                        "_torn" not in url_lower
                                        and "_wind" not in url_lower
                                        and "_hail" not in url_lower
                                    ):
                                        product_url = url
                                        break
                            elif prod == "tornado" and "_torn" in url_lower:
                                product_url = url
                                break
                            elif prod == "wind" and "_wind" in url_lower:
                                product_url = url
                                break
                            elif prod == "hail" and "_hail" in url_lower:
                                product_url = url
                                break

                        if not product_url:
                            continue  # Skip this product for "all" mode

                        # Download the latest
                        latest_path, _, _ = await download_single_image(
                            product_url, MANUAL_CACHE_FILE, self.bot.state.manual_cache
                        )
                        if latest_path:
                            recent_versions = [latest_path]
                    except Exception as e:
                        logger.debug(f"Fallback fetch failed for {prod}/day{day_num}: {e}")
                        continue

                # Add all recent versions to files
                for version_path in recent_versions:
                    all_files.append((prod, version_path))

            # Build response
            day_label = f"Day {day}" if day != "48" else "Day 4-8"
            if product == "all":
                title = f"{day_label} All Products — Last 4 Issuances"
            else:
                title = f"{day_label} {product.capitalize()} — Last 4 Issuances"

            if not all_files:
                await interaction.followup.send(
                    "❌ Could not load any images",
                    ephemeral=True,
                )
                return

            # Send files
            files = []
            for _prod, version_path in all_files:
                if version_path:
                    try:
                        # Extract timestamp from filename for ordering
                        fname = version_path.split("/")[-1]
                        files.append(discord.File(version_path, filename=fname))
                    except Exception as e:
                        logger.warning(f"Failed to create File: {e}")

            if files:
                embed = discord.Embed(
                    title=title,
                    color=discord.Color.blue(),
                )
                embed.description = f"Showing {len(files)} most recent issuances (newest first)"
                await interaction.followup.send(embed=embed, files=files[:10])
            else:
                await interaction.followup.send(
                    "❌ Could not load comparison images",
                    ephemeral=True,
                )
        except Exception as e:
            logger.exception(f"Error in /compare: {e}")
            await interaction.followup.send(
                f"❌ Failed to fetch comparison: {e}",
                ephemeral=True,
            )

    # ── Error Handling ───────────────────────────────────────────────────

    async def cog_app_command_error(
        self, interaction: discord.Interaction, error: discord.app_commands.AppCommandError
    ):
        if isinstance(error, discord.app_commands.CheckFailure):
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    "❌ You are not authorized to use this command.", ephemeral=True
                )
            else:
                await interaction.followup.send(
                    "❌ You are not authorized to use this command.", ephemeral=True
                )
        else:
            logger.error(f"Command error: {error}")


async def setup(bot: commands.Bot):
    await bot.add_cog(StatusCog(bot))
