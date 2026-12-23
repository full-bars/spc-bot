"""The Python NWWS client runs only while the Rust feed is not delivering."""

import time
from unittest.mock import MagicMock

from cogs.nwws import NWWSCog


def _cog(monkeypatch):
    bot = MagicMock()
    bot.state.is_primary = True
    cog = NWWSCog(bot)
    cog._use_rust = True
    running = {"on": False}
    monitor = MagicMock()
    monitor.is_running.side_effect = lambda: running["on"]
    monitor.start.side_effect = lambda: running.update(on=True)
    monitor.cancel.side_effect = lambda: running.update(on=False)
    monkeypatch.setattr(cog, "monitor_connection", monitor, raising=False)
    return cog, running


def _managed(cog):
    return [task for task, _ in cog.MANAGED_TASK_NAMES]


async def test_python_client_stands_in_only_while_rust_is_quiet(monkeypatch):
    cog, running = _cog(monkeypatch)
    await NWWSCog._supervise_rust.coro(cog)
    assert not running["on"] and "monitor_connection" not in _managed(cog)

    cog._rust_started_at = time.time() - 600
    await NWWSCog._supervise_rust.coro(cog)
    assert running["on"] and "monitor_connection" in _managed(cog)

    cog.rust_product_at = time.time()
    await NWWSCog._supervise_rust.coro(cog)
    assert not running["on"] and "monitor_connection" not in _managed(cog)


def test_a_python_only_host_keeps_the_python_client_supervised(monkeypatch):
    cog, _ = _cog(monkeypatch)
    cog._use_rust = False
    assert _managed(cog) == ["monitor_connection"]
