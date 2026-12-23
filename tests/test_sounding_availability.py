"""A failed availability check must not hide a sounding."""

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest

from cogs import sounding_utils as su
from utils import http

HAS_DATA = {"profiles": [{"profile": [{"pres": 1000}]}]}
EMPTY = {"profiles": []}
START = datetime(2026, 5, 20, 12, 5, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _clean_cache():
    su._HOUR_CACHE.clear()
    yield
    su._HOUR_CACHE.clear()


async def _check(answer, now=START, hours_back=12):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    get = AsyncMock(return_value=answer)
    with patch.object(su, "datetime", Clock), patch.object(su, "http_get_json", get):
        found = await su.get_available_sounding_times_iem("KOUN", hours_back)
    return found, get.await_count


async def test_an_outage_is_not_remembered_as_no_sounding():
    assert await _check(None) == ([], 13)
    found, _ = await _check(HAS_DATA)
    assert len(found) == 13


async def test_a_late_sounding_is_found():
    await _check(EMPTY, hours_back=5)
    found, _ = await _check(HAS_DATA, START + timedelta(hours=3), hours_back=5)
    assert ("2026", "05", "20", "12") in found
    assert ("2026", "05", "20", "10") in found


async def test_answers_are_cached():
    await _check(HAS_DATA)
    assert (await _check(HAS_DATA))[1] == 0
    su._HOUR_CACHE.clear()
    await _check(EMPTY)
    assert (await _check(EMPTY, START + timedelta(minutes=10)))[1] == 0


async def test_json_uses_the_proxy_fallback_for_blocked_hosts(monkeypatch):
    url = "https://mesonet.agron.iastate.edu/json/raob.py"
    monkeypatch.setattr(http, "_eligible_for_proxy", lambda _url: True)
    get = AsyncMock(return_value=(b'{"profiles": []}', 200))
    monkeypatch.setattr(http, "http_get_bytes", get)
    assert await http.http_get_json(url) == EMPTY
    get.return_value = (b"<html>Service Notice</html>", 200)
    assert await http.http_get_json(url) is None
