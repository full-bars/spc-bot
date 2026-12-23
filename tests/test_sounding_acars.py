"""Finding aircraft profiles: newest per airport, one list download, no starvation."""

from unittest.mock import AsyncMock, patch

import pytest
from shapely.geometry import box

from cogs import sounding_utils as su


def _metar_line(icao, lat_deg, lon_deg):
    line = f"XX {'STATION':<16} {icao}  {icao[1:]:<13}{lat_deg:02d} 30N  {lon_deg:03d} 30W"
    return line.ljust(81) + "US"


AIRPORTS = "! comment\n" + "\n".join(
    _metar_line(icao, 39, lon) for icao, lon in (("KDEN", 104), ("KBWI", 76), ("KDCA", 77))
)
CONUS = box(-125, 24, -66, 50)


@pytest.fixture
def archive(monkeypatch):
    """Serve the airport list and the hourly listings, newest hour first."""
    monkeypatch.setattr(su, "_metar_coords", None)
    pages = []

    async def get(url, **_kwargs):
        if url == su.METAR_STATIONS_URL:
            return AIRPORTS
        hour = get.hours.setdefault(url, len(get.hours))
        names = pages[hour] if hour < len(pages) else []
        return "".join(f'<a href="{n}.txt">{n}.txt</a>' for n in names) or None

    get.hours = {}
    mock = AsyncMock(side_effect=get)
    monkeypatch.setattr(su, "http_get_text", mock)
    return pages, mock


def test_airport_positions():
    assert su._parse_metar_stations(AIRPORTS)["KDEN"] == (39.5, -104.5)


async def test_newest_profile_per_airport(archive):
    pages, _ = archive
    pages.extend([["BWI_0030", "BWI_0050", "XYZ_0010"], ["BWI_2350", "DEN_2310"]])
    found = await su.get_acars_profiles_in_polygon(CONUS, hours_back=1)
    assert [p["profile_id"] for p in found] == ["BWI_0050", "DEN_2310"]
    assert found[0]["time_label"] == "00:50z"


async def test_posted_airports_do_not_use_up_the_limit(archive):
    pages, _ = archive
    pages.append(["BWI_0030", "DCA_0030", "DEN_0030"])
    first = await su.get_acars_profiles_in_polygon(CONUS, hours_back=0, max_results=2)
    rest = await su.get_acars_profiles_in_polygon(
        CONUS, hours_back=0, max_results=2, exclude={p["pkey"] for p in first}
    )
    assert len(first) == 2
    assert {p["airport"] for p in first + rest} == {"BWI", "DCA", "DEN"}


async def test_the_airport_list_is_downloaded_once(archive):
    pages, get = archive
    pages.append(["DEN_0030", "XYZ_0010"])
    for _ in range(2):
        with patch.object(su, "haversine", return_value=10.0):
            assert len(await su.get_acars_profiles_near(39.7, -104.9, hours_back=0)) == 1
    urls = [c.args[0] for c in get.await_args_list]
    assert urls.count(su.METAR_STATIONS_URL) == 1
