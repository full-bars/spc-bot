"""An automatic sounding is posted once, and a failure is tried again."""

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest
from shapely.geometry import box

from cogs import sounding, sounding_views
from utils.state import BotState

NORMAN = {"name": "Norman", "icao": "KOUN", "wmo": "72357", "lat": 35.2, "lon": -97.4, "dist_km": 1}
WATCH = {"type": "TORNADO", "affected_zones": ["zone"]}
AIRCRAFT = {
    "profile_id": "OKC_0030",
    "airport": "OKC",
    "lat": 35.4,
    "lon": -97.6,
    "year": "2026",
    "month": "05",
    "day": "20",
    "acars_hour": "00",
    "pkey": "acars:OKC:20260520_00z",
    "time_label": "00:30z",
}


class World:
    """The outside world of the cog. Change a field to make a step fail."""

    def __init__(self):
        self.now = datetime(2026, 5, 20, 0, 10, tzinfo=timezone.utc)
        self.times = [("2026", "05", "20", "00")]
        self.data = {"p": [1]}
        self.plots = True
        self.discord_up = True
        self.aircraft = []
        self.sent = []


@pytest.fixture
def world(tmp_path):
    w = World()

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return w.now

    async def fetch(*_args, **_kwargs):
        return w.data

    async def plot(_data, path, *_args):
        if w.plots:
            open(path + ".png", "wb").close()
        return w.plots

    async def send(*, on_sent, **kwargs):
        if w.discord_up:
            w.sent.append((kwargs["type_label"], kwargs["station_id"], kwargs["time_label"]))
            await on_sent()

    async def times(*_args, **_kwargs):
        return w.times

    async def aircraft(*_args, **_kwargs):
        return w.aircraft

    replacements = {
        "datetime": Clock,
        "CACHE_DIR": str(tmp_path),
        "fetch_sounding": fetch,
        "fetch_acars_sounding": fetch,
        "generate_plot": plot,
        "send_sounding_embed": send,
        "get_available_sounding_times_iem": times,
        "get_acars_profiles_near": aircraft,
        "get_acars_profiles_in_polygon": aircraft,
        "get_raob_stations": AsyncMock(return_value=MagicMock()),
        "find_nearest_stations": lambda *_a, **_k: [NORMAN],
        "filter_stations_with_data": AsyncMock(return_value=[NORMAN]),
        "get_watch_area_centroid": AsyncMock(return_value=(35.0, -97.0)),
        "get_watch_centroid_cache": AsyncMock(return_value=None),
        "set_watch_centroid_cache": AsyncMock(),
    }
    with patch.multiple(sounding, **replacements):
        yield w


def _cog(posted=()):
    """A cog as after a restart: only what was saved is known."""
    bot = MagicMock()
    bot.state = BotState()
    bot.state.is_primary = True
    bot.state.active_watches = {"0101": dict(WATCH)}
    bot.state.posted_soundings = set(posted)
    bot.state.add_posted_sounding = AsyncMock(side_effect=bot.state.posted_soundings.add)
    bot.state.add_sounding_handled_watch = AsyncMock(
        side_effect=bot.state.sounding_handled_watches.add
    )
    bot.wait_until_ready = AsyncMock()
    cog = sounding.SoundingCog(bot)
    cog._restore_attempted = True
    return cog


async def _auto(cog):
    await cog._tick_auto_soundings()


async def _special(cog):
    await cog._tick_special_soundings()


async def _high_risk(cog):
    import pandas as pd

    stations = pd.DataFrame(
        [{"ICAO": "KOUN", "WMO": "72357", "NAME": "Norman", "lat": 35.2, "lon": -97.4}]
    )
    with patch.object(
        sounding, "get_raob_stations", AsyncMock(return_value=stations)
    ), patch.object(
        sounding,
        "get_high_risk_polygon",
        AsyncMock(return_value=(box(-100, 30, -90, 40), frozenset({"MDT"}))),
    ):
        await cog._tick_high_risk_soundings()


async def test_00z_sounding_is_posted_once_it_is_published(world):
    cog = _cog()
    world.data = None
    await _auto(cog)
    await _special(cog)
    assert world.sent == []
    assert cog.bot.state.posted_soundings == set()

    world.now = world.now.replace(hour=1, minute=40)
    world.data = {"p": [1]}
    await _auto(cog)
    await _special(cog)
    await _high_risk(cog)
    assert world.sent == [("Auto Sounding", "KOUN", "05-20-2026 00z")]


@pytest.mark.parametrize("tick", [_auto, _special, _high_risk])
@pytest.mark.parametrize("broken", [{"data": None}, {"plots": False}, {"discord_up": False}])
async def test_every_loop_tries_again_after_a_failure(world, tick, broken):
    working = {name: getattr(world, name) for name in broken}
    cog = _cog()
    world.aircraft = [AIRCRAFT]
    vars(world).update(broken)
    await tick(cog)
    assert world.sent == []

    vars(world).update(working)
    await tick(cog)
    await tick(cog)
    assert [s[1] for s in world.sent].count("KOUN") == 1
    if tick is not _special:
        assert [s[1] for s in world.sent].count("OKC") == 1


async def test_a_failure_is_not_saved_for_the_next_start(world):
    cog = _cog()
    world.plots = False
    await _special(cog)
    world.plots = True
    restarted = _cog(cog.bot.state.posted_soundings)
    await _special(restarted)
    assert len(world.sent) == 1


async def test_a_profile_that_never_plots_is_given_up(world):
    cog = _cog()
    world.plots = False
    for _ in range(sounding.MAX_PLOT_FAILURES):
        await _special(cog)
    with patch.object(sounding, "generate_plot", AsyncMock()) as plot:
        await _special(cog)
    plot.assert_not_awaited()


async def test_a_sounding_in_progress_is_left_to_its_loop(world):
    cog = _cog()
    assert cog._claim("raob:KOUN:2026-05-20_00z")
    await _special(cog)
    assert world.sent == []


async def test_special_label_is_only_for_special_releases(world):
    world.times = [("2026", "05", "19", "18"), ("2026", "05", "20", "00")]
    await _special(_cog())
    assert [s[0] for s in world.sent] == ["Special Sounding", "Auto Sounding"]


async def test_high_risk_posts_only_the_newest_per_station(world):
    world.times = [("2026", "05", "20", "00"), ("2026", "05", "19", "12")]
    await _high_risk(_cog())
    assert [s[2] for s in world.sent] == ["05-20-2026 00z"]


async def test_a_watch_is_handled_only_after_its_area_is_known(world):
    cog = _cog()
    world.aircraft = [AIRCRAFT]
    with patch.object(sounding, "get_watch_area_centroid", AsyncMock(return_value=None)):
        await cog.post_soundings_for_watch("0101", WATCH, MagicMock())
    assert cog.bot.state.sounding_handled_watches == set()

    for _ in range(2):
        await cog.post_soundings_for_watch("0101", WATCH, MagicMock())
    assert [s[1] for s in world.sent] == ["KOUN", "OKC"]


async def test_watches_may_change_while_the_loop_waits(world):
    cog = _cog()

    async def resolve(*_args):
        cog.bot.state.active_watches.setdefault("0102", dict(WATCH))
        return (35.0, -97.0)

    cog._resolve_watch_centroid = resolve
    await _special(cog)
    assert len(world.sent) == 1


async def test_one_failed_tick_does_not_stop_the_loops():
    cog = _cog()
    boom = AsyncMock(side_effect=RuntimeError)
    with patch.object(cog, "_tick_special_soundings", boom), patch.object(
        cog, "_tick_auto_soundings", boom
    ):
        await cog.monitor_special_soundings()
        await cog.auto_sounding_watches()
    assert boom.await_count == 2


async def test_embed_reports_only_what_discord_accepted(tmp_path):
    image = tmp_path / "x.png"
    image.write_bytes(b"x")
    channel, on_sent = MagicMock(), AsyncMock()

    async def send():
        return await sounding_views.send_sounding_embed(
            None, "KOUN", "Norman", "00z", False, str(image), "", channel=channel, on_sent=on_sent
        )

    channel.send = AsyncMock(side_effect=discord.DiscordException("down"))
    assert await send() is None
    on_sent.assert_not_awaited()
    channel.send = AsyncMock(return_value="message")
    assert await send() == "message"
    on_sent.assert_awaited_once()


async def test_pruning_also_cleans_the_shared_store(isolated_db, monkeypatch):
    from utils import state_store

    recent = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    keys = ["raob:KOUN:2020-05-20_00z", "acars:OKC:20200520_0030z", f"raob:KOUN:{recent}_00z"]
    redis = AsyncMock(return_value=keys)
    monkeypatch.setattr(state_store, "_redis_cmd", redis)
    await state_store.prune_posted_soundings(max_days=2)
    assert redis.await_args.args == ("SREM", "spcbot:posted_soundings", *keys[:2])
