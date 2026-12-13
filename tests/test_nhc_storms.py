"""
Tests for utils/nhc_storms.py — NHC cyclone page parsing and storm extraction.
"""

from unittest.mock import AsyncMock, patch

import pytest

from utils.nhc_storms import (
    classify_storm_type,
    extract_storm_name,
    get_active_storms,
    split_type_name,
)

# ── extract_storm_name ───────────────────────────────────────────────────────


def test_extract_storm_name_strips_advisory_suffix():
    assert extract_storm_name("HURRICANE FAUSTO ADVISORY NUMBER 14") == "Fausto"


def test_extract_storm_name_plain():
    assert extract_storm_name("HURRICANE ANNA") == "Anna"


def test_extract_storm_name_remnants_of():
    assert extract_storm_name("REMNANTS OF FAY") == "Fay"


def test_extract_storm_name_potential_tropical_cyclone():
    assert extract_storm_name("POTENTIAL TROPICAL CYCLONE NINE") == "Nine"


def test_extract_storm_name_discussion_suffix():
    assert extract_storm_name("TROPICAL STORM FRED DISCUSSION") == "Fred"


def test_extract_storm_name_none_when_absent():
    assert extract_storm_name("SOME UNRELATED TEXT") is None


# ── classify_storm_type ordering ─────────────────────────────────────────────


def test_classify_storm_type_subtropical_before_tropical():
    assert classify_storm_type("SUBTROPICAL DEPRESSION NINE") == "SUBTROPICAL DEPRESSION"


def test_classify_storm_type_major_before_hurricane():
    assert classify_storm_type("MAJOR HURRICANE IRMA") == "MAJOR HURRICANE"


def test_classify_storm_type_plain_hurricane():
    assert classify_storm_type("HURRICANE IRMA") == "HURRICANE"


# ── split_type_name ──────────────────────────────────────────────────────────


def test_split_type_name_hurricane():
    assert split_type_name("Hurricane Polo") == ("Hurricane", "Polo")


def test_split_type_name_post_tropical():
    assert split_type_name("Post-Tropical Cyclone Fay") == ("Post-Tropical Cyclone", "Fay")


def test_split_type_name_no_type():
    assert split_type_name("Some Label") == ("Some Label", None)


# ── _extract_storms_from_html ────────────────────────────────────────────────

# Mirrors the real NHC cyclones page structure (verified Sep 2026): SVG
# storm-system blocks with data-name/data-risk/data-details/data-action plus
# table-row comments mapping serial numbers and storm IDs to full names.
_CYCLONES_HTML = """<!doctype html><html><body>
<table>
<tr><td>
<a href="https://www.star.nesdis.noaa.gov/goes/floater.php?stormid=EP172026">Satellite</a>
<!--storm serial number: EP17-->
<!--storm identification: EP172026 Hurricane Polo-->
</td></tr>
<tr><td>
<!--storm serial number: EP16-->
<!--storm identification: EP162026 Tropical Storm Odalys-->
</td></tr>
</table>
<div class="gtwo-map">
<svg>
<g class="storm-system cursor-pointer"
    data-name="HURRICANE POLO"
    data-risk="storm"
    data-prob="N/A"
    data-details="
  <b>As of 0600 PM CST Tue Sep 22 (Advisory #9A)</b><br>Maximum Sustained Winds: 150 knots; 175 mph<br>Minimum Central Pressure: 900 mb<br>Located at: 14.6N 101.4W<br>Movement: east at 1 knots; 1 mph<br>
"
    data-action="/refresh/graphics_ep2+shtml/222335.shtml?key_messages#contents">
  <circle cx="1" cy="1" r="24" />
</g>
<g class="storm-system"
    data-name="Disturbance 1: 20% Chance of Cyclone Formation in 48 Hours"
    data-risk="low"
    data-prob="20%"
    data-details="some details">
  <circle cx="2" cy="2" r="24" />
</g>
<g class="storm-system cursor-pointer"
    data-name="TROPICAL STORM ODALYS"
    data-risk="storm"
    data-prob="N/A"
    data-details="
  <b>As of 1000 AM CST Tue Sep 22 (Advisory #8)</b><br>Maximum Sustained Winds: 60 knots; 70 mph<br>Minimum Central Pressure: 992 mb<br>Located at: 15.0N 128.5W<br>Movement: west-northwest at 10 knots; 12 mph<br>
"
    data-action="/refresh/graphics_ep1+shtml/222330.shtml?key_messages#contents">
  <circle cx="3" cy="3" r="24" />
</g>
</svg>
</div>
</body></html>"""


def test_extract_storms_from_html_parses_structured_data():
    from utils.nhc_storms import _extract_storms_from_html

    storms = _extract_storms_from_html(_CYCLONES_HTML)

    assert set(storms) == {"EP172026", "EP162026"}

    polo = storms["EP172026"]
    assert polo["name"] == "Polo"
    assert polo["type"] == "Hurricane"
    assert polo["serial"] == "EP17"
    assert polo["advisory"] == "9A"
    assert polo["winds_mph"] == 175.0
    assert polo["pressure"] == 900
    assert polo["position"] == "14.6N 101.4W"
    assert "east" in polo["movement"]
    assert polo["graphics_url"] == "https://www.nhc.noaa.gov/graphics_ep2.shtml?cone"
    assert "0600 PM CST" in polo["issuance"]
    assert (
        polo["satellite_url"]
        == "https://www.star.nesdis.noaa.gov/goes/floater.php?stormid=EP172026"
    )

    odalys = storms["EP162026"]
    assert odalys["name"] == "Odalys"
    assert odalys["type"] == "Tropical Storm"
    assert odalys["serial"] == "EP16"
    assert odalys["advisory"] == "8"


def test_extract_storms_from_html_empty():
    from utils.nhc_storms import _extract_storms_from_html

    assert _extract_storms_from_html("<html><body>no storms here</body></html>") == {}


# ── cone image extraction ────────────────────────────────────────────────────

_GRAPHICS_HTML = """<html><body>
<img src="/storm_graphics/EP17/refresh/EP172026_5day_cone_sm+png/222335_5day_cone_sm.png" width="60" height="48" alt="Warnings and 5-Day Cone">
<img id="coneimage" src = "/storm_graphics/EP17/refresh/EP172026_5day_cone+png/222335_5day_cone.png" alt="cone graphic" />
</body></html>"""


@pytest.mark.asyncio
async def test_download_cone_image_uses_full_coneimage_not_thumbnail():
    """The embed must use the full-size cone graphic, not the 60px _sm thumb."""
    from cogs.tropical_tracker import _download_cone_image

    cone_png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 4096 + b"\x00\x00\x00\x00IEND\xaeB`\x82"

    def _fake_get_bytes(url, retries=2, timeout=15):
        if url.endswith(".shtml?cone"):
            return _GRAPHICS_HTML.encode(), 200
        return cone_png, 200

    with patch("cogs.tropical_tracker.http_get_bytes", side_effect=_fake_get_bytes):
        result = await _download_cone_image("https://www.nhc.noaa.gov/graphics_ep2.shtml?cone")

    assert result == cone_png


@pytest.mark.asyncio
async def test_download_satellite_image_extracts_selected_product():
    """The floater page's FloaterStatic{PRODUCT} frame for the chosen product."""
    from cogs.tropical_tracker import _download_satellite_image

    sat_jpg = b"\xff\xd8\xff\xe0" + b"\x00" * 4096 + b"\xff\xd9"
    floater_html = (
        "<html>"
        "<input type='hidden' id='FloaterStaticGEOCOLOR' value='https://cdn/geocolor.jpg'>"
        "<input type='hidden' id='FloaterStaticSandwich' value='https://cdn/sandwich.jpg'>"
        "</html>"
    )

    def _fake_get_bytes(url, retries=2, timeout=15):
        if "floater.php" in url:
            return floater_html.encode(), 200
        return sat_jpg, 200

    with patch("cogs.tropical_tracker.http_get_bytes", side_effect=_fake_get_bytes):
        result = await _download_satellite_image(
            "https://www.star.nesdis.noaa.gov/goes/floater.php?stormid=EP172026",
            product="Sandwich",
        )

    assert result == sat_jpg


@pytest.mark.asyncio
async def test_download_satellite_image_prefers_animated_gif():
    """The animated FloaterGIF loop is preferred over the static frame."""
    from cogs.tropical_tracker import _download_satellite_image

    import io
    from PIL import Image

    frames = [Image.new("RGB", (100, 100), (i * 30, 0, 0)).convert("P") for i in (1, 2, 3)]
    gif_buf = io.BytesIO()
    frames[0].save(gif_buf, format="GIF", save_all=True, append_images=frames[1:], loop=0)
    gif_bytes = gif_buf.getvalue()

    floater_html = (
        "<html>"
        "<input type='hidden' id='FloaterGIFSandwich' value='https://cdn/loop.gif'>"
        "<input type='hidden' id='FloaterStaticSandwich' value='https://cdn/static.jpg'>"
        "</html>"
    )

    def _fake_get_bytes(url, retries=2, timeout=15):
        if "floater.php" in url:
            return floater_html.encode(), 200
        if url.endswith(".gif"):
            return gif_bytes, 200
        return b"\xff\xd8\xff\xe0", 200

    with patch("cogs.tropical_tracker.http_get_bytes", side_effect=_fake_get_bytes):
        result = await _download_satellite_image(
            "https://www.star.nesdis.noaa.gov/goes/floater.php?stormid=EP172026",
            product="Sandwich",
        )

    assert result is not None
    assert result.startswith(b"GIF8")


def test_compress_gif_fits_discord_limit():
    """A large GIF is downscaled below the 8 MB Discord upload limit."""
    from cogs.tropical_tracker import _compress_gif

    import io
    from PIL import Image

    frames = [Image.new("RGB", (800, 800), (i * 40 % 255, 0, 0)).convert("P") for i in range(6)]
    gif_buf = io.BytesIO()
    frames[0].save(gif_buf, format="GIF", save_all=True, append_images=frames[1:], loop=0)
    small = _compress_gif(gif_buf.getvalue(), target=8_000_000)
    assert small is not None
    assert len(small) <= 8_000_000


@pytest.mark.asyncio
async def test_send_tracker_update_recompresses_gif_on_413():
    """A 413 rejection of the satellite GIF triggers one compress-and-retry."""
    import discord

    from cogs.tropical_tracker import _send_tracker_update

    import io
    from PIL import Image

    frame = Image.new("RGB", (400, 400), (200, 0, 0)).convert("P")
    gif_buf = io.BytesIO()
    frame.save(gif_buf, format="GIF")
    gif_bytes = gif_buf.getvalue()
    cone_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64

    class FakeResp:
        status = 413
        reason = "Request Entity Too Large"

    class FakeChannel:
        id = 99

        def __init__(self):
            self.calls: list = []

        async def send(self, *, embed=None, files=None, view=None):
            self.calls.append(files)
            if len(self.calls) == 1:
                raise discord.HTTPException(
                    FakeResp(), {"code": 40005, "message": "Request entity too large"}
                )
            return "sent"

    channel = FakeChannel()
    embed = discord.Embed(title="storm update")

    msg = await _send_tracker_update(
        channel,
        context="tracker update for EP172026",
        embed=embed,
        cone_bytes=cone_bytes,
        sat_bytes=gif_bytes,
        storm_id="EP172026",
    )

    assert msg == "sent"
    assert len(channel.calls) == 2
    first_names = [f.filename for f in channel.calls[0]]
    retry_names = [f.filename for f in channel.calls[1]]
    # Gallery order is display order: cone first, satellite imagery second.
    assert first_names == ["EP172026_forecast.png", "EP172026_satellite.gif"]
    assert retry_names == ["EP172026_forecast.png", "EP172026_satellite.gif"]


# ── get_active_storms caching ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_active_storms_caches_empty_result_as_authoritative():
    """An explicitly parsed empty page is a valid (empty) cache, and the
    previous cache must not be retained when parsing succeeds with no storms."""
    from utils import nhc_storms

    with patch(
        "utils.nhc_storms.http_get_bytes",
        AsyncMock(return_value=(b"<html>quiet basin</html>", 200)),
    ):
        nhc_storms._active_storms_cache = {"EP172026": {"storm_id": "EP172026"}}
        nhc_storms._active_storms_fetched_at = 0.0
        nhc_storms._last_fetch_ok = None
        result = await get_active_storms()

    assert result == {}
    assert nhc_storms.active_storms_authoritative() is True


@pytest.mark.asyncio
async def test_get_active_storms_retains_cache_on_failure():
    from utils import nhc_storms

    with patch("utils.nhc_storms.http_get_bytes", AsyncMock(return_value=(None, 503))):
        nhc_storms._active_storms_cache = {"EP172026": {"storm_id": "EP172026"}}
        nhc_storms._active_storms_fetched_at = 0.0
        nhc_storms._last_fetch_ok = None
        result = await get_active_storms()

    assert result == {"EP172026": {"storm_id": "EP172026"}}
    assert nhc_storms.active_storms_authoritative() is False


@pytest.mark.asyncio
async def test_get_active_storms_force_bypasses_the_ttl():
    """A tracked storm missing from the cached page must trigger a fresh fetch
    rather than being believed on the strength of a possibly stale parse."""
    import time

    from utils import nhc_storms

    saved = (
        nhc_storms._active_storms_cache,
        nhc_storms._active_storms_fetched_at,
        nhc_storms._last_fetch_ok,
    )
    nhc_storms._active_storms_cache = {"EP172026": {"storm_id": "EP172026"}}
    nhc_storms._active_storms_fetched_at = time.monotonic()
    nhc_storms._last_fetch_ok = True
    try:
        with patch(
            "utils.nhc_storms.http_get_bytes",
            AsyncMock(return_value=(b"<html>quiet basin</html>", 200)),
        ) as mock_get:
            assert (await get_active_storms()) == {"EP172026": {"storm_id": "EP172026"}}
            mock_get.assert_not_awaited()

            await get_active_storms(force=True)
            mock_get.assert_awaited_once()
            assert nhc_storms._active_storms_cache == {}
    finally:
        (
            nhc_storms._active_storms_cache,
            nhc_storms._active_storms_fetched_at,
            nhc_storms._last_fetch_ok,
        ) = saved


# ── tracker state helpers ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_add_remove_tracked_storm_uses_per_storm_keys():
    """Mutations are per-channel-per-storm keys: add twice is idempotent,
    remove returns True once, and state round-trips through JSON."""
    from cogs import tropical_tracker as tracker

    stored: dict[str, str] = {}

    async def _fake_get(key):
        return stored.get(key)

    async def _fake_set(key, value):
        stored[key] = value

    async def _fake_del(key):
        stored.pop(key, None)

    async def _fake_list(prefix):
        return [k[len(prefix) :] for k in stored if k.startswith(prefix)]

    with patch.object(tracker, "get_state", side_effect=_fake_get), patch.object(
        tracker, "set_state", side_effect=_fake_set
    ), patch.object(tracker, "delete_state", side_effect=_fake_del), patch.object(
        tracker, "list_state_keys", side_effect=_fake_list
    ):
        assert await tracker.add_tracked_storm(123, "EP172026") is True
        assert await tracker.add_tracked_storm(123, "EP172026") is False
        assert await tracker.add_tracked_storm(123, "EP162026") is True

        tracked = await tracker.get_tracked_storms(123)
        assert {t["storm_id"] for t in tracked} == {"EP172026", "EP162026"}

        assert await tracker.remove_tracked_storm(123, "EP172026") is True
        assert await tracker.remove_tracked_storm(123, "EP172026") is False

        all_channels = await tracker.get_all_tracked_channels()
        assert all_channels == {123: ["EP162026"]}


def test_storm_id_regex_rejects_path_traversal():
    from cogs.tropical_tracker import _STORM_ID_RE

    assert _STORM_ID_RE.match("AL062026")
    assert _STORM_ID_RE.match("EP172026")
    assert not _STORM_ID_RE.match("AL06../../path")
    assert not _STORM_ID_RE.match("AL06202")
    assert not _STORM_ID_RE.match("EP172026extra")


def test_zoom_earth_url_signs_and_format():
    from utils.nhc_storms import zoom_earth_url

    # Western/Northern hemisphere → negative longitude
    assert zoom_earth_url("22.9N 128.1W") == (
        "https://zoom.earth/maps/satellite/#view=22.9,-128.1,6z"
    )
    # Southern/Eastern hemisphere → negative latitude, positive longitude
    assert zoom_earth_url("15.5S 160.2E") == (
        "https://zoom.earth/maps/satellite/#view=-15.5,160.2,6z"
    )
    # Zero-hemisphere edge cases stay unsigned
    assert zoom_earth_url("10.0N 1.0E") == ("https://zoom.earth/maps/satellite/#view=10,1,6z")


def test_zoom_earth_url_rejects_unparseable_position():
    from utils.nhc_storms import zoom_earth_url

    assert zoom_earth_url("") is None
    assert zoom_earth_url("somewhere over the Atlantic") is None
    assert zoom_earth_url("22.9 N") is None


def test_zoom_earth_gusts_url_signs_and_format():
    from utils.nhc_storms import zoom_earth_gusts_url

    assert zoom_earth_gusts_url("17.1N 106.5W") == (
        "https://zoom.earth/maps/wind-gusts/#view=17.1,-106.5,6z/model=gfs"
    )
    assert zoom_earth_gusts_url("15.5S 160.2E") == (
        "https://zoom.earth/maps/wind-gusts/#view=-15.5,160.2,6z/model=gfs"
    )
    assert zoom_earth_gusts_url("nonsense") is None


def test_zoom_earth_pressure_url_signs_and_format():
    from utils.nhc_storms import zoom_earth_pressure_url

    assert zoom_earth_pressure_url("17.1N 106.5W") == (
        "https://zoom.earth/maps/pressure/#view=17.1,-106.5,6z/model=gfs"
    )
    assert zoom_earth_pressure_url("15.5S 160.2E") == (
        "https://zoom.earth/maps/pressure/#view=-15.5,160.2,6z/model=gfs"
    )
    assert zoom_earth_pressure_url("nonsense") is None


def test_build_location_view_has_both_link_buttons():
    from cogs.tropical_tracker import _build_location_view

    view = _build_location_view("17.1N 106.5W")
    assert view is not None
    labels = [c.label for c in view.children]
    urls = [c.url for c in view.children]
    assert labels == ["Satellite", "Wind Gusts", "Pressure"]
    assert urls == [
        "https://zoom.earth/maps/satellite/#view=17.1,-106.5,6z",
        "https://zoom.earth/maps/wind-gusts/#view=17.1,-106.5,6z/model=gfs",
        "https://zoom.earth/maps/pressure/#view=17.1,-106.5,6z/model=gfs",
    ]
    # Link buttons carry a URL and handle no interaction — they never expire.
    assert all(c.url for c in view.children)


def test_build_location_view_without_position_is_none():
    from cogs.tropical_tracker import _build_location_view

    assert _build_location_view(None) is None
    assert _build_location_view("") is None
    assert _build_location_view("not a coordinate") is None


def test_build_location_view_appends_nhc_button_as_fourth():
    from cogs.tropical_tracker import _build_location_view

    view = _build_location_view(
        "17.1N 106.5W", "https://www.nhc.noaa.gov/archive/x.shtml", "Advisory"
    )
    assert view is not None
    labels = [c.label for c in view.children]
    assert labels == ["Satellite", "Wind Gusts", "Pressure", "Advisory"]
    assert view.children[3].url == "https://www.nhc.noaa.gov/archive/x.shtml"


def test_build_location_view_keeps_nhc_button_without_position():
    """A missing position drops the zoom.earth buttons but must not drop the
    link to the product text."""
    from cogs.tropical_tracker import _build_location_view

    view = _build_location_view(None, "https://example.com/nhc.shtml", "Discussion")
    assert view is not None
    assert [c.label for c in view.children] == ["Discussion"]
    assert _build_location_view("not a coordinate", "https://example.com/nhc.shtml") is not None


# ── parse_movement ───────────────────────────────────────────────────────────


def test_parse_movement_keeps_unit_from_public_advisory():
    from utils.nhc_storms import parse_movement

    raw = "LOCATION...17.1N 104.8W\nPRESENT MOVEMENT...N OR 360 DEGREES AT 5 MPH...7 KM/H\n"
    assert parse_movement(raw) == "N OR 360 DEGREES AT 5 MPH"


def test_parse_movement_handles_forecast_advisory_knots():
    """TCA writes "PRESENT MOVEMENT TOWARD ..." and uses knots — the unit used
    to be dropped entirely."""
    from utils.nhc_storms import parse_movement

    raw = (
        "LOCATION...18.4N 104.2W\n"
        "PRESENT MOVEMENT TOWARD THE NORTH-NORTHWEST OR 330 DEGREES AT   9 KT\n"
    )
    assert parse_movement(raw) == "NORTH-NORTHWEST OR 330 DEGREES AT 9 KT"


def test_parse_movement_collapses_internal_whitespace():
    from utils.nhc_storms import parse_movement

    raw = "PRESENT MOVEMENT TOWARD THE WEST OR 270 DEGREES AT  12 KT"
    assert parse_movement(raw) == "WEST OR 270 DEGREES AT 12 KT"


def test_parse_movement_none_when_absent():
    from utils.nhc_storms import parse_movement

    assert parse_movement("LOCATION...17.1N 104.8W") is None
    assert parse_movement("") is None


# ── nhc_product_url ──────────────────────────────────────────────────────────


def test_nhc_product_url_public_advisory():
    from utils.nhc_storms import nhc_product_url

    assert nhc_product_url("EP202026", "14", "ADVISORY") == (
        "https://www.nhc.noaa.gov/archive/2026/ep20/ep202026.public.014.shtml"
    )


def test_nhc_product_url_intermediate_advisory_drops_letter_from_filename():
    """14A maps to public_a.014 — the letter never appears in the number.
    Putting it there (public_a.014A) 404s."""
    from utils.nhc_storms import nhc_product_url

    assert nhc_product_url("EP202026", "14A", "ADVISORY") == (
        "https://www.nhc.noaa.gov/archive/2026/ep20/ep202026.public_a.014.shtml"
    )
    assert nhc_product_url("EP182026", "55A", "ADVISORY") == (
        "https://www.nhc.noaa.gov/archive/2026/ep18/ep182026.public_a.055.shtml"
    )


def test_nhc_product_url_discussion_uses_discus_file():
    from utils.nhc_storms import nhc_product_url

    assert nhc_product_url("EP202026", "14", "DISCUSSION") == (
        "https://www.nhc.noaa.gov/archive/2026/ep20/ep202026.discus.014.shtml"
    )


def test_nhc_product_url_accepts_lowercase_storm_id():
    from utils.nhc_storms import nhc_product_url

    assert nhc_product_url("ep202026", "14", "ADVISORY") == (
        "https://www.nhc.noaa.gov/archive/2026/ep20/ep202026.public.014.shtml"
    )


def test_nhc_product_url_falls_back_to_iem_for_unarchived_products():
    """TCU (update) and TCE (position estimate) are not in NHC's archive, so
    they resolve through the IEM mirror instead."""
    from utils.nhc_storms import nhc_product_url

    pid = "202610110000-KNHC-WTPZ25-TCUEP5"
    assert nhc_product_url("EP202026", None, "UPDATE", pid) == (
        f"https://mesonet.agron.iastate.edu/api/1/nwstext/{pid}"
    )
    pid = "202610110000-KNHC-WTPZ25-TCEEP5"
    assert nhc_product_url("EP202026", None, "POSITION ESTIMATE", pid) == (
        f"https://mesonet.agron.iastate.edu/api/1/nwstext/{pid}"
    )


def test_nhc_product_url_defaults_to_public_when_no_product_type():
    """The cyclones-page scrape reports the public advisory and has no product
    type, so an advisory number alone must still produce an archive link."""
    from utils.nhc_storms import nhc_product_url

    assert nhc_product_url("EP182026", "55A") == (
        "https://www.nhc.noaa.gov/archive/2026/ep18/ep182026.public_a.055.shtml"
    )


def test_nhc_product_url_falls_back_to_iem_when_advisory_unusable():
    """'latest' is the footer placeholder, not a number — resolve by product ID."""
    from utils.nhc_storms import nhc_product_url

    pid = "202610110000-KNHC-WTPZ35-TCPEP5"
    assert nhc_product_url("EP202026", "latest", "ADVISORY", pid) == (
        f"https://mesonet.agron.iastate.edu/api/1/nwstext/{pid}"
    )


def test_nhc_product_url_returns_none_when_it_cannot_build():
    from utils.nhc_storms import nhc_product_url

    assert nhc_product_url("EP202026", None, "ADVISORY") is None
    assert nhc_product_url("bogus", "14", "ADVISORY") is None
    assert nhc_product_url(None, None, None) is None
    assert nhc_product_url("AL062026", "", "ADVISORY") is None
    # No advisory number and no product ID: nothing to anchor a link on.
    assert nhc_product_url("EP202026", None, "UPDATE") is None


def test_nhc_product_label_by_type():
    from utils.nhc_storms import nhc_product_label

    assert nhc_product_label("ADVISORY") == "Advisory"
    assert nhc_product_label("DISCUSSION") == "Discussion"
    assert nhc_product_label("UPDATE") == "NHC Text"
    assert nhc_product_label("POSITION ESTIMATE") == "NHC Text"
    assert nhc_product_label(None) == "NHC Text"
