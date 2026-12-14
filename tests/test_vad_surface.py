from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest

from lib.vad_plotter import asos


@pytest.mark.asyncio
async def test_surface_lookup_uses_supported_bbox_precision(monkeypatch):
    fetch = AsyncMock(return_value=(b"[]", 200))
    monkeypatch.setattr(asos, "http_get_bytes", fetch)
    await asos.fetch_asos_observations(30.398, -84.329)
    assert "bbox=29.05,-85.68,31.75,-82.98" in fetch.await_args.args[0]


def test_surface_selection_skips_variable_and_out_of_range():
    now = datetime(2026, 12, 14, 1, tzinfo=timezone.utc)

    def station(name, lat, direction):
        return dict(
            icaoId=name, lat=lat, lon=-84.0, wdir=direction, wspd=10, obsTime=now.timestamp()
        )

    observations = [
        station("VRB", 30.0, "VRB"),
        station("FAR", 32.0, 120),
        station("VALID", 30.1, 90),
    ]
    assert asos.select_asos_surface_wind(observations, 30, -84, now) == (90, 10, "VALID")
