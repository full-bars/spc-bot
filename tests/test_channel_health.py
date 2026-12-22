"""Posting-channel permissions, bot alerts and yearly dedup keys."""

import subprocess
import sys
import textwrap
import time
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from cogs import warnings
from utils import channel_health, db, dedup


def _channel(**denied):
    channel = MagicMock()
    perms = {p: True for p in channel_health.REQUIRED_PERMS} | {p: False for p in denied}
    channel.permissions_for.return_value = discord.Permissions(**perms)
    return channel


async def test_report_flags_missing_perms_and_unknown_channel(monkeypatch):
    monkeypatch.setattr(channel_health, "get_state", AsyncMock(return_value=None))
    bot = MagicMock()
    bot.get_channel.return_value = _channel(view_channel=False, send_messages=False)
    report = await channel_health.channel_report(bot)
    assert all(d.broken for d in report)
    assert "View Channel, Send Messages" in report[0].line()

    bot.get_channel.return_value = None
    report = await channel_health.channel_report(bot)
    assert "channel not found" in report[0].line()


async def test_access_check_alerts_once_and_reports_recovery():
    bot = MagicMock()
    bot.is_ready.return_value = True
    bot.guilds = []
    cog = warnings.WarningsCog(bot)
    bad = channel_health.Destination("Tornado Warnings", 7, missing=["send_messages"])
    good = channel_health.Destination("Tornado Warnings", 7)
    guilds = patch.object(cog, "_guilds_available", return_value=True)
    send = patch("main.send_bot_alert", new_callable=AsyncMock)
    report = patch.object(warnings, "channel_report", AsyncMock(return_value=[bad]))
    with guilds, send as alert, report as reported:
        await cog._check_channel_access()
        await cog._check_channel_access()
        assert alert.await_count == 1
        reported.return_value = [good]
        await cog._check_channel_access()
    assert alert.await_count == 2
    assert alert.await_args.args[0] == "Channel Access Restored"


def test_main_run_as_script_is_importable_as_main():
    code = textwrap.dedent("""
        import asyncio, runpy, sys
        asyncio.run = lambda coro: coro.close()
        ns = runpy.run_path("main.py", run_name="__main__")
        assert "main" in sys.modules
    """)
    subprocess.run([sys.executable, "-c", code], check=True, timeout=120)


def test_yearly_key():
    def at(year, month):
        return datetime(year, month, 2, tzinfo=timezone.utc)

    assert dedup.yearly_key("0001", at(2026, 12)) == "0001"
    assert dedup.yearly_key("0001", at(2027, 1)) == "2027:0001"
    assert dedup.yearly_key("0001", at(2027, 6)) == "2027:0001"
    # still active from December
    assert dedup.yearly_key("2560", at(2027, 1)) == "2560"
    assert dedup.yearly_key("0490", at(2027, 4)) == "2027:0490"
    assert dedup.warning_event_id("X", at(2027, 3)) == "NWS:WARN:2027:X"


async def test_old_warning_rows_are_reported_and_restamped(isolated_db):
    old = time.time() - db.WARNING_DEDUP_SECONDS - 60
    await db.add_posted_warning("KOUN.TO.W.0001", 1, 2, posted_at=old)
    assert await db.get_warning_ids_posted_before(time.time() - db.WARNING_DEDUP_SECONDS) == [
        "KOUN.TO.W.0001"
    ]
    await db.add_posted_warning("KOUN.TO.W.0001", 3, 2, posted_at=time.time())
    assert await db.get_posted_warning_timestamp("KOUN.TO.W.0001") > old + 3600
