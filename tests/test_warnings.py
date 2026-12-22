"""Unit tests for cogs.warnings — VTEC and LAT...LON polygon parsers,
narrative extraction, the iembot fast-path entry point, and the NWS API
_tick poll path (disappeared detection, CON area updates, initial discovery)."""

import asyncio
import json
import logging
from collections import deque
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

import cogs.warnings as warnings_mod
import cogs.warning_format as warning_format_mod
from cogs.warnings import WarningsCog
from cogs.warning_format import _extract_narrative, get_warning_style
from lib.vtec_parser import parse_vtec, parse_warning_polygon


# Sample raw VTEC product — typical Severe Thunderstorm Warning shape.
SAMPLE_RAW = """\
WUUS54 KOUN 272018
SVRHGX

BULLETIN - IMMEDIATE BROADCAST REQUESTED
Severe Thunderstorm Warning
National Weather Service Norman OK
318 PM CDT Mon Apr 27 2026

The National Weather Service in Norman has issued a

* Severe Thunderstorm Warning for...
  Northern Cleveland County in central Oklahoma...
  Northwestern Pottawatomie County in central Oklahoma...

* Until 415 PM CDT.

* At 318 PM CDT, severe thunderstorms were located along a line
  extending from 7 miles west of Norman to 7 miles south of Shawnee,
  moving east at 35 mph.

  HAZARD...60 mph wind gusts and quarter size hail.

  SOURCE...Radar indicated.

  IMPACT...Hail damage to vehicles is expected. Expect wind damage to
  roofs, siding, and trees.

LAT...LON 3528 9756 3528 9700 3493 9712 3493 9756
TIME...MOT...LOC 2018Z 270DEG 30KT 3514 9750

HAIL...1.00IN
WIND...60MPH

$$

ABC
/O.NEW.KOUN.SV.W.0042.260427T2018Z-300427T2115Z/
"""


# ── parse_vtec ───────────────────────────────────────────────────────────────


def test_parse_vtec_new_issuance():
    v = parse_vtec(SAMPLE_RAW)
    assert v is not None
    assert v["action"] == "NEW"
    assert v["office"] == "KOUN"
    assert v["phenom"] == "SV"
    assert v["sig"] == "W"
    assert v["etn"] == "0042"
    assert v["vtec_id"] == "KOUN.SV.W.0042"


def test_parse_vtec_handles_continue_and_cancel_actions():
    # CON (continue)
    con = SAMPLE_RAW.replace("/O.NEW.", "/O.CON.")
    v = parse_vtec(con)
    assert v["action"] == "CON"

    # CAN (cancel)
    can = SAMPLE_RAW.replace("/O.NEW.", "/O.CAN.")
    v = parse_vtec(can)
    assert v["action"] == "CAN"


def test_parse_vtec_finds_first_in_multiline_product():
    """VTEC might be buried in the middle/end of the product; the regex
    must be multiline-aware."""
    v = parse_vtec(SAMPLE_RAW)
    assert v["vtec_id"] == "KOUN.SV.W.0042"


def test_parse_vtec_returns_none_for_garbage():
    assert parse_vtec("") is None
    assert parse_vtec("NO VTEC HERE") is None


# ── parse_warning_polygon ───────────────────────────────────────────────────


def test_parse_polygon_basic():
    coords = parse_warning_polygon(SAMPLE_RAW)
    assert coords is not None
    # Four pairs in SAMPLE_RAW
    assert len(coords) == 4
    # Flipped from US convention (lat first, lon negative)
    assert coords[0] == (35.28, -97.56)
    assert coords[3] == (34.93, -97.56)


def test_parse_polygon_multiline():
    body = "LAT...LON 3528 9756 3528 9700\n          3493 9712 3493 9756"
    coords = parse_warning_polygon(body)
    assert len(coords) == 4
    assert coords[2] == (34.93, -97.12)


def test_parse_polygon_clips_implausible_coords():
    """Coords outside the US (e.g. lat=0 or lon=0) should be dropped."""
    body = "LAT...LON 3528 9756 0000 0000 3493 9756"
    coords = parse_warning_polygon(body)
    # The (0, 0) pair is dropped
    assert len(coords) == 2


def test_parse_polygon_returns_none_when_absent():
    assert parse_warning_polygon("No polygon block") is None
    assert parse_warning_polygon("") is None


def test_parse_polygon_odd_number_of_values_drops_orphan():
    """If the LAT...LON block has an odd number of integers, we pair
    what we can and drop the trailing orphan."""
    body = "LAT...LON 4119 8902 4135 8845 4187\n$$\n"
    poly = parse_warning_polygon(body)
    assert poly == [(41.19, -89.02), (41.35, -88.45)]


# ── _extract_narrative ──────────────────────────────────────────────────────


def test_extract_narrative_drops_headers_and_footer():
    """The narrative starts at \"BULLETIN\" or \"The National Weather
    Service\", and ends before LAT...LON / ATTN / $$. Transmission
    metadata at the top and tag boilerplate at the bottom must be
    stripped — we want only the human-readable warning body."""
    narrative = _extract_narrative(SAMPLE_RAW)
    assert narrative is not None
    # Bulletin headers preserved (start of narrative)
    assert narrative.startswith("BULLETIN")
    # WMO header and AFOS PIL trimmed
    assert "WUUS54 KOUN" not in narrative
    assert "SVRHGX\n" not in narrative
    # Substantive content preserved
    assert "318 PM CDT" in narrative
    assert "Severe Thunderstorm Warning for..." in narrative
    assert "HAZARD...60 mph wind gusts" in narrative
    # Footer/tag boilerplate trimmed
    assert "LAT...LON" not in narrative
    assert "$$" not in narrative
    assert "/O.NEW." not in narrative


def test_extract_narrative_returns_none_for_empty():
    assert _extract_narrative(None) is None
    assert _extract_narrative("") is None


def test_extract_narrative_falls_back_when_no_bulletin_header():
    """Some products skip the BULLETIN line. The footer-stripping path
    still produces something useful even if we can't trim the header."""
    body = "Some narrative text\nMore narrative.\n\nLAT...LON 1 2 3 4\n$$"
    narrative = _extract_narrative(body)
    assert narrative is not None
    assert "Some narrative text" in narrative
    assert "LAT...LON" not in narrative


# ── post_warning_now (iembot fast-path) ──────────────────────────────────────


@pytest.mark.asyncio
async def test_download_warning_image_success(monkeypatch):
    http_get_bytes = AsyncMock(return_value=(b"\x89PNG\r\n\x1a\n", 200))
    monkeypatch.setattr(warning_format_mod, "http_get_bytes", http_get_bytes)
    image = await warning_format_mod._download_warning_image(
        "https://example.test/image.png", "warning.png"
    )
    assert image is not None
    assert image.filename == "warning.png"
    http_get_bytes.assert_awaited_once()
    image.close()


@pytest.mark.parametrize(
    ("office", "expected"),
    [
        ("KOUN", True),
        ("PHFO", True),
        ("TJSJ", True),
        ("NSTU", True),
        ("CWTO", False),
        ("", True),
        ("XXXX", True),
    ],
)
def test_should_image_warning_office_truth_table(office, expected):
    assert warnings_mod._should_image_warning({"office": office, "etn": "0001"}) is expected


@pytest.mark.parametrize(
    "vtec, expected",
    [
        ({"office": "KOUN", "etn": "0"}, False),
        ({"office": "KOUN", "etn": "0", "phenom": "SPS"}, True),
        ({"office": "CWTO", "etn": "0", "phenom": "SPS"}, False),
    ],
)
def test_should_image_warning_product_truth_table(vtec, expected):
    assert warnings_mod._should_image_warning(vtec) is expected


async def _post_for_image_gate(monkeypatch, office, path):
    cog = _make_cog()
    cog._dispatch_subscriptions = AsyncMock()
    cog._check_and_log_significant_event = AsyncMock(return_value=None)
    image = AsyncMock()
    monkeypatch.setattr(warning_format_mod, "_attach_warning_image_async", image)
    raw = SAMPLE_RAW.replace("KOUN", office)
    vtec = parse_vtec(raw)
    assert vtec is not None
    channel = cog.bot.get_channel.return_value
    msg = channel.send.return_value
    if path == "fast":
        await cog.post_warning_now("PROD-image", raw, "Severe Thunderstorm Warning")
    else:
        feature = MagicMock()
        feature.properties.description = "Test description."
        feature.properties.parameters = None
        feature.properties.geocode = None
        feature.properties.areaDesc = "Noble"
        feature.model_dump.return_value = {}
        await cog._post_warning(feature, channel, vtec, "Severe Thunderstorm Warning")
    await asyncio.sleep(0)
    channel.send.assert_awaited_once()
    return image, msg, vtec


@pytest.mark.asyncio
@pytest.mark.real_create_task
@pytest.mark.parametrize("path", ["fast", "poll"])
async def test_warning_image_gate_skips_canadian_office(monkeypatch, caplog, path):
    with caplog.at_level(logging.DEBUG, logger="spc_bot.warnings"):
        image, _, _ = await _post_for_image_gate(monkeypatch, "CWTO", path)
    image.assert_not_called()
    skipped = [record for record in caplog.records if "[WARN_IMG_SKIP]" in record.message]
    assert len(skipped) == 1
    assert skipped[0].levelno == logging.DEBUG


@pytest.mark.parametrize("office", ["KOUN", "PHFO", "TJSJ", "NSTU"])
@pytest.mark.parametrize("path", ["fast", "poll"])
@pytest.mark.asyncio
@pytest.mark.real_create_task
async def test_warning_image_gate_fetches_image_for_us_office(monkeypatch, office, path):
    image, msg, vtec = await _post_for_image_gate(monkeypatch, office, path)
    image.assert_awaited_once_with(msg, vtec, vtec["vtec_id"])


def _make_cog(posted: dict | None = None) -> WarningsCog:
    """Build a WarningsCog with mocked bot/channel for unit testing the
    iembot path without touching Discord, the DB, or the network."""
    from utils.state import PostedWarningClaim

    cog = WarningsCog.__new__(WarningsCog)

    cog._subscriptions_sent = {}
    cog._in_flight_vtecs = set()
    cog._perm_warned = set()
    cog._discover_sem = asyncio.Semaphore(5)
    cog._absence_count = {}
    cog._cancelled_warnings = {}
    cog._cancellation_attempts = {}
    cog._cancellation_claims = {}
    cog.bot = MagicMock()
    cog.bot.wait_until_ready = AsyncMock()
    cog.bot.state.is_primary = True
    cog.bot.state.posted_warnings = posted if posted is not None else {}
    cog.bot.state.active_warnings = {}
    cog.bot.state.posted_product_ids = deque(maxlen=1000)
    cog.bot.state.add_posted_warning = AsyncMock()
    cog.bot.state.add_posted_product_id = AsyncMock()
    cog.bot.state.remove_posted_product_id = AsyncMock()
    cog.bot.state.remove_posted_warning = AsyncMock()
    # claim_posted_warning must return a real PostedWarningClaim so the
    # placeholder/confirm/rollback semantics match production. The claim
    # delegates to bot.state.add_posted_warning, which is mocked above.
    cog.bot.state.claim_posted_warning = lambda vtec_id: PostedWarningClaim(cog.bot.state, vtec_id)
    channel = MagicMock()
    channel.send = AsyncMock()
    cog.bot.get_channel = MagicMock(return_value=channel)
    return cog


@pytest.mark.asyncio
async def test_post_warning_now_dedups_against_posted_set(monkeypatch):
    """If a vtec_id is already in posted_warnings, the iembot path is
    a no-op — this is what prevents the NWS API poll from
    double-posting after iembot's fast trigger."""
    cog = _make_cog(posted={"KOUN.SV.W.0042": {"message_id": 1, "channel_id": 2}})

    # Patch the persistence helpers to no-ops so the test never touches
    # the DB. bot.state.add_posted_warning would also be skipped on the dedup
    # path anyway — the assertion is that channel.send was never called.
    async def _mock_add_product_id(pid):
        cog.bot.state.posted_product_ids.append(pid)

    cog.bot.state.add_posted_warning = AsyncMock()
    cog.bot.state.add_posted_product_id = AsyncMock(side_effect=_mock_add_product_id)

    monkeypatch.setattr(warning_format_mod, "_attach_warning_image_async", AsyncMock())
    monkeypatch.setattr(warnings_mod, "http_get_bytes", AsyncMock(return_value=(None, 404)))

    await cog.post_warning_now(
        "202604272018-KOUN-WUUS54-SVRHGX",
        SAMPLE_RAW,
        "Severe Thunderstorm Warning",
    )
    cog.bot.get_channel.return_value.send.assert_not_called()


@pytest.mark.asyncio
async def test_post_warning_now_posts_CON_updates(monkeypatch):
    """SVS / CON / EXT updates arrive via the same iembot stream and
    should be posted as updates if the original issuance was seen."""
    vtec_id = "KOUN.SV.W.0042"
    mapping = {vtec_id: {"message_id": 123, "channel_id": 456, "area": "Noble"}}
    cog = _make_cog(posted=mapping)

    cog.bot.state.add_posted_warning = AsyncMock()
    cog.bot.state.add_posted_product_id = AsyncMock()

    monkeypatch.setattr(warning_format_mod, "_attach_warning_image_async", AsyncMock())

    con_text = SAMPLE_RAW.replace("/O.NEW.KOUN.SV.W.0042.", "/O.CON.KOUN.SV.W.0042.")
    await cog.post_warning_now(
        "202604272030-KOUN-WWUS54-SVSOUN",
        con_text,
        "Severe Thunderstorm Warning",
    )

    channel = cog.bot.get_channel.return_value
    channel.send.assert_called_once()
    embed = channel.send.call_args.kwargs["embed"]
    assert "updates Severe Thunderstorm Warning" in embed.description


@pytest.mark.asyncio
async def test_handle_cancellation_posts_new_message(monkeypatch):
    """Cancellation must post a NEW message in channel — original post is left untouched."""
    vtec_id = "KOUN.SV.W.0042"
    # area is now stored in posted_warnings at post time
    mapping = {vtec_id: {"message_id": 123, "channel_id": 456, "area": "Garfield, Noble"}}
    vtec = {"office": "KOUN", "phenom": "SV", "sig": "W", "etn": "0042", "vtec_id": vtec_id}
    cog = _make_cog(posted=mapping)
    cog.bot.state.active_warnings = {vtec_id: vtec}

    channel = cog.bot.get_channel.return_value

    monkeypatch.setattr("cogs.warnings.http_get_bytes", AsyncMock(return_value=(None, 404)))

    await cog._handle_cancellation(vtec_id, reason="Cancelled", vtec=vtec)

    # A NEW message must be sent
    channel.send.assert_called_once()
    sent_embed = channel.send.call_args.kwargs["embed"]
    assert "cancels" in sent_embed.description
    assert "Severe Thunderstorm Warning" in sent_embed.description
    assert "Garfield" in sent_embed.description
    assert sent_embed.color == discord.Color.dark_gray()


@pytest.mark.asyncio
async def test_post_warning_now_claims_key_before_send(monkeypatch):
    """Dedup key must be added to posted_warnings BEFORE the Discord
    send. Otherwise a concurrent NWS API poll could fire while the
    iembot path is still in-flight and double-post."""
    cog = _make_cog()

    async def _mock_add_warning(vtec_id, msg_id, chan_id, *args, **kwargs):
        cog.bot.state.posted_warnings[vtec_id] = {"message_id": msg_id, "channel_id": chan_id}

    cog.bot.state.add_posted_warning = AsyncMock(side_effect=_mock_add_warning)

    monkeypatch.setattr(warning_format_mod, "_attach_warning_image_async", AsyncMock())
    monkeypatch.setattr(warnings_mod, "http_get_bytes", AsyncMock(return_value=(None, 404)))

    # Stash the membership state observed at the moment of send.
    observed: list = []

    async def _record_send(*args, **kwargs):
        observed.append("KOUN.SV.W.0042" in cog.bot.state.posted_warnings)
        m = MagicMock()
        m.id = 123
        m.channel.id = 456
        return m

    cog.bot.get_channel.return_value.send.side_effect = _record_send

    await cog.post_warning_now(
        "202604272018-KOUN-WUUS54-SVRHGX",
        SAMPLE_RAW,
        "Severe Thunderstorm Warning",
    )
    assert observed == [True], "vtec_id must be claimed before send"


@pytest.mark.asyncio
async def test_post_warning_now_dedups_by_product_id(monkeypatch):
    """Identical products from different sources (IEMBot/NWWS) must be
    deduplicated by product_id even if they are updates."""
    cog = _make_cog()

    async def _mock_add_product_id(pid):
        cog.bot.state.posted_product_ids.append(pid)

    cog.bot.state.add_posted_warning = AsyncMock()
    cog.bot.state.add_posted_product_id = AsyncMock(side_effect=_mock_add_product_id)

    monkeypatch.setattr(warning_format_mod, "_attach_warning_image_async", AsyncMock())

    # First post (e.g. from IEMBot)
    await cog.post_warning_now(
        "PROD-123",
        SAMPLE_RAW,
        "Severe Thunderstorm Warning",
    )
    assert cog.bot.get_channel.return_value.send.call_count == 1
    assert "PROD-123" in cog.bot.state.posted_product_ids

    # Second post of the SAME product (e.g. from NWWS)
    await cog.post_warning_now(
        "PROD-123",
        SAMPLE_RAW,
        "Severe Thunderstorm Warning",
    )
    # Call count should still be 1
    assert cog.bot.get_channel.return_value.send.call_count == 1


@pytest.mark.asyncio
async def test_post_warning_now_timeout_releases_product_for_retry(monkeypatch):
    cog = _make_cog()
    product_id = "PROD-timeout"
    vtec_id = "KOUN.SV.W.0042"
    channel = cog.bot.get_channel.return_value
    cog.bot.state.add_posted_product_id.side_effect = cog.bot.state.posted_product_ids.append
    cog.bot.state.remove_posted_product_id.side_effect = cog.bot.state.posted_product_ids.remove
    channel.send.side_effect = [asyncio.TimeoutError(), MagicMock()]
    monkeypatch.setattr(warning_format_mod, "_attach_warning_image_async", AsyncMock())

    with pytest.raises(asyncio.TimeoutError):
        await cog.post_warning_now(product_id, SAMPLE_RAW, "Severe Thunderstorm Warning")

    assert product_id not in cog.bot.state.posted_product_ids
    assert vtec_id not in cog.bot.state.active_warnings
    await cog.post_warning_now(product_id, SAMPLE_RAW, "Severe Thunderstorm Warning")
    assert channel.send.await_count == 2
    assert product_id in cog.bot.state.posted_product_ids


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["forbidden", "http", "cancelled"])
async def test_post_warning_now_send_failure_releases_product(monkeypatch, failure):
    cog = _make_cog()
    product_id = "PROD-send-failure"
    vtec_id = "KOUN.SV.W.0042"
    channel = cog.bot.get_channel.return_value
    cog.bot.state.add_posted_product_id.side_effect = cog.bot.state.posted_product_ids.append
    cog.bot.state.remove_posted_product_id.side_effect = cog.bot.state.posted_product_ids.remove
    cog._notify_channel_error = AsyncMock()
    response = MagicMock(status=403 if failure == "forbidden" else 500, reason="failed")
    errors = {
        "forbidden": discord.Forbidden(response, "failed"),
        "http": discord.HTTPException(response, "failed"),
        "cancelled": asyncio.CancelledError(),
    }
    channel.send.side_effect = errors[failure]
    monkeypatch.setattr(warning_format_mod, "_attach_warning_image_async", AsyncMock())

    if failure == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            await cog.post_warning_now(product_id, SAMPLE_RAW, "Severe Thunderstorm Warning")
    else:
        await cog.post_warning_now(product_id, SAMPLE_RAW, "Severe Thunderstorm Warning")

    assert product_id not in cog.bot.state.posted_product_ids
    assert vtec_id not in cog.bot.state.active_warnings
    assert vtec_id not in cog._in_flight_vtecs
    if failure == "forbidden":
        cog._notify_channel_error.assert_awaited_once_with(
            channel, ["send_messages (403 Forbidden)"]
        )
    else:
        cog._notify_channel_error.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["CON", "EXT", "EXA"])
@pytest.mark.parametrize("failure", ["http", "timeout", "cancelled"])
async def test_failed_update_retains_active_warning_and_allows_cancellation(
    monkeypatch, action, failure
):
    vtec_id = "KOUN.SV.W.0042"
    cog = _make_cog(posted={vtec_id: {"message_id": 1, "channel_id": 2}})
    cog.bot.state.active_warnings[vtec_id] = parse_vtec(SAMPLE_RAW)
    cog.bot.state.add_posted_product_id.side_effect = cog.bot.state.posted_product_ids.append
    cog.bot.state.remove_posted_product_id.side_effect = cog.bot.state.posted_product_ids.remove
    errors = {
        "http": discord.HTTPException(MagicMock(status=500, reason="failed"), "failed"),
        "timeout": asyncio.TimeoutError(),
        "cancelled": asyncio.CancelledError(),
    }
    cog.bot.get_channel.return_value.send.side_effect = errors[failure]
    monkeypatch.setattr(warning_format_mod, "_attach_warning_image_async", AsyncMock())
    update = SAMPLE_RAW.replace("/O.NEW.", f"/O.{action}.")
    if failure == "http":
        await cog.post_warning_now("PROD-update", update, "Severe Thunderstorm Warning")
    else:
        with pytest.raises(type(errors[failure])):
            await cog.post_warning_now("PROD-update", update, "Severe Thunderstorm Warning")

    assert "PROD-update" not in cog.bot.state.posted_product_ids
    cog.bot.state.remove_posted_product_id.assert_awaited_once_with("PROD-update")
    assert vtec_id in cog.bot.state.active_warnings
    assert vtec_id not in cog._in_flight_vtecs
    cog._handle_cancellation = AsyncMock()
    cancel = SAMPLE_RAW.replace("/O.NEW.", "/O.CAN.")
    await cog.post_warning_now("PROD-cancel", cancel, "Severe Thunderstorm Warning")
    cog._handle_cancellation.assert_awaited_once()
    assert vtec_id not in cog.bot.state.active_warnings


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["runtime", "http"])
async def test_post_warning_now_confirm_failure_keeps_sent_product(monkeypatch, failure):
    cog = _make_cog()
    product_id = "PROD-confirm"
    channel = cog.bot.get_channel.return_value
    cog.bot.state.add_posted_product_id.side_effect = cog.bot.state.posted_product_ids.append
    cog.bot.state.remove_posted_product_id.side_effect = cog.bot.state.posted_product_ids.remove
    error = (
        RuntimeError("confirm failed")
        if failure == "runtime"
        else discord.HTTPException(MagicMock(status=500, reason="failed"), "confirm failed")
    )
    cog.bot.state.add_posted_warning.side_effect = error
    monkeypatch.setattr(warning_format_mod, "_attach_warning_image_async", AsyncMock())

    if failure == "runtime":
        with pytest.raises(RuntimeError, match="confirm failed"):
            await cog.post_warning_now(product_id, SAMPLE_RAW, "Severe Thunderstorm Warning")
    else:
        await cog.post_warning_now(product_id, SAMPLE_RAW, "Severe Thunderstorm Warning")

    assert product_id in cog.bot.state.posted_product_ids
    cog.bot.state.remove_posted_product_id.assert_not_awaited()
    await cog.post_warning_now(product_id, SAMPLE_RAW, "Severe Thunderstorm Warning")
    channel.send.assert_awaited_once()


@pytest.mark.asyncio
async def test_post_warning_now_race_dedup(monkeypatch):
    """If two triggers arrive for the same VTEC ID at the same time,
    the second one must return early due to in-flight set."""
    cog = _make_cog()

    async def _mock_add_product_id(pid):
        cog.bot.state.posted_product_ids.append(pid)

    cog.bot.state.add_posted_product_id.side_effect = _mock_add_product_id

    monkeypatch.setattr(warning_format_mod, "_attach_warning_image_async", AsyncMock())

    # Launch two concurrent tasks for different product IDs but same VTEC ID
    await asyncio.gather(
        cog.post_warning_now("PROD-1", SAMPLE_RAW, "Severe Thunderstorm Warning"),
        cog.post_warning_now("PROD-2", SAMPLE_RAW, "Severe Thunderstorm Warning"),
    )

    # Only one should have been posted because they share the same VTEC ID
    assert cog.bot.get_channel.return_value.send.call_count == 1
    assert (
        "PROD-1" in cog.bot.state.posted_product_ids or "PROD-2" in cog.bot.state.posted_product_ids
    )
    # But only one product ID should be in the set if the second one returned early
    assert len(cog.bot.state.posted_product_ids) == 1


# ── get_warning_style ─────────────────────────────────────────────────────────


class TestGetWarningStyle:
    """NWS API sometimes returns explicit null for damage-threat params.
    Regression: .get("tornadoDamageThreat", []) returns None (not []) when
    the key is present with value null, causing 'in None' TypeError."""

    def test_null_tornado_damage_threat_does_not_raise(self):
        _, display_event, _, _ = get_warning_style(
            "Tornado Warning", "", params={"tornadoDamageThreat": None}
        )
        assert "Tornado Warning" in display_event

    def test_null_thunderstorm_damage_threat_does_not_raise(self):
        _, display_event, _, _ = get_warning_style(
            "Severe Thunderstorm Warning", "", params={"thunderstormDamageThreat": None}
        )
        assert "Severe Thunderstorm Warning" in display_event

    def test_both_null_does_not_raise(self):
        emoji, display_event, _, _ = get_warning_style(
            "Tornado Warning",
            "",
            params={"tornadoDamageThreat": None, "thunderstormDamageThreat": None},
        )
        assert emoji and display_event  # just shouldn't raise

    def test_catastrophic_tornado_threat_detected(self):
        emoji, display_event, color, footer_id = get_warning_style(
            "Tornado Warning",
            "",
            params={"tornadoDamageThreat": ["CATASTROPHIC"]},
        )
        assert "Tornado Emergency" in display_event
        assert emoji == "🚨🚨"
        assert footer_id == "EMERG"

    def test_destructive_thunderstorm_threat_detected(self):
        emoji, display_event, _, footer_id = get_warning_style(
            "Severe Thunderstorm Warning",
            "",
            params={"thunderstormDamageThreat": ["DESTRUCTIVE"]},
        )
        assert "DESTRUCTIVE" in display_event
        assert footer_id == "EWX"


def test_build_concise_warning_text_updates_format():
    """Verify that is_update=True produces the detailed 'updates' format."""
    from cogs.warnings import build_concise_warning_text

    vtec = {
        "action": "CON",
        "office": "KJAN",
        "phenom": "SV",
        "sig": "W",
        "etn": "0001",
        "start": "260429T2200Z",
        "end": "260429T2300Z",
        "vtec_id": "KJAN.SV.W.0001",
    }

    # Previous area: Clarke, Jasper, Jones
    # Current area: Jasper, Jones (Clarke cancelled)
    prev_area = "Clarke, Jasper, Jones"
    feature = {
        "properties": {"areaDesc": "Jasper, Jones", "parameters": {"maxWindGust": ["60 MPH"]}}
    }

    text = build_concise_warning_text(
        "Severe Thunderstorm Warning", vtec, feature=feature, is_update=True, prev_area=prev_area
    )

    assert "updates Severe Thunderstorm Warning" in text
    assert "(**cancels** Clarke, **continues** Jasper, Jones)" in text
    assert "till 23:00Z." in text
    assert text.endswith("]")  # unix timestamp tag


# ── NWS API _tick path ────────────────────────────────────────────────────────


def _nws_feature(
    vtec_str: str,
    event: str = "Severe Thunderstorm Warning",
    area: str = "Noble, Garfield",
    ugc: list | None = None,
    description: str = "Test description.",
) -> dict:
    """Build a minimal NWS GeoJSON feature dict."""
    return {
        "id": "urn:oid:2.49.0.1.840.0.test",
        "type": "Feature",
        "properties": {
            "id": "urn:oid:2.49.0.1.840.0.test",
            "areaDesc": area,
            "event": event,
            "headline": f"{event} until 9:00 PM CDT",
            "description": description,
            "instruction": None,
            "response": "Shelter",
            "parameters": {
                "VTEC": [vtec_str],
                "maxHailSize": None,
                "maxWindGust": ["60 MPH"],
                "tornadoDetection": None,
                "tornadoDamageThreat": None,
                "thunderstormDamageThreat": None,
                "flashFloodDamageThreat": None,
                "flashFloodDetection": None,
                "windDetection": None,
                "hailDetection": None,
            },
            "geocode": {"UGC": ugc or ["OKZ001"], "SAME": []},
            "effective": "2026-04-29T20:18:00+00:00",
            "onset": "2026-04-29T20:18:00+00:00",
            "expires": "2026-04-29T21:15:00+00:00",
            "ends": None,
            "status": "Actual",
            "messageType": "Alert",
            "category": "Met",
            "severity": "Severe",
            "certainty": "Observed",
            "urgency": "Immediate",
            "senderName": "NWS Norman OK",
        },
    }


def _nws_response(features: list) -> bytes:
    return json.dumps(
        {
            "type": "FeatureCollection",
            "features": features,
            "title": "Current watches, warnings, and advisories",
            "updated": "2026-04-29T20:20:00+00:00",
        }
    ).encode()


def _make_tick_cog(active=None, posted=None):
    from utils.state import PostedWarningClaim

    cog = WarningsCog.__new__(WarningsCog)

    cog._subscriptions_sent = {}
    cog._in_flight_vtecs = set()
    cog._perm_warned = set()
    cog._discover_sem = asyncio.Semaphore(5)
    from utils.backoff import TaskBackoff

    cog._backoff = TaskBackoff("auto_poll_warnings")
    cog._validators = {"etag": "", "last_modified": ""}
    cog._cancelled_warnings = {}
    cog._cancellation_attempts = {}
    cog._cancellation_claims = {}
    cog._absence_count = {}
    cog.bot = MagicMock()
    cog.bot.wait_until_ready = AsyncMock()
    cog.bot.state.is_primary = True
    cog.bot.state.posted_warnings = posted or {}
    cog.bot.state.active_warnings = active or {}

    async def _mock_add_warning(vtec_id, msg_id, chan_id, *args, **kwargs):
        area = kwargs.get("area", args[1] if len(args) > 1 else "")
        cog.bot.state.posted_warnings[vtec_id] = {
            "message_id": msg_id,
            "channel_id": chan_id,
            "area": area,
        }

    cog.bot.state.add_posted_warning = AsyncMock(side_effect=_mock_add_warning)
    cog.bot.state.add_posted_product_id = AsyncMock()
    cog.bot.state.remove_posted_product_id = AsyncMock()
    cog.bot.state.remove_posted_warning = AsyncMock()
    cog.bot.state.claim_posted_warning = lambda vtec_id: PostedWarningClaim(cog.bot.state, vtec_id)
    channel = MagicMock()
    channel.id = 12345
    channel.name = "test-channel"
    channel.send = AsyncMock()
    # Mock the channel's guild and permissions for _check_channel_perms
    channel.guild = MagicMock()
    channel.guild.me = MagicMock()
    perms_mock = MagicMock()
    perms_mock.send_messages = True
    perms_mock.embed_links = True
    perms_mock.attach_files = True
    channel.guild.me.permissions_for.return_value = perms_mock
    channel.permissions_for = MagicMock(return_value=perms_mock)
    cog.bot.get_channel.return_value = channel
    return cog, channel


@pytest.mark.asyncio
async def test_tick_disappeared_warning_triggers_cancellation(monkeypatch):
    """A warning absent for ABSENCE_THRESHOLD cycles fires a cancellation embed."""
    vtec_id = "KOUN.SV.W.0042"
    active = {
        vtec_id: {
            "office": "KOUN",
            "phenom": "SV",
            "sig": "W",
            "etn": "0042",
            "vtec_id": vtec_id,
            "action": "NEW",
        }
    }
    posted = {vtec_id: {"message_id": 1, "channel_id": 2, "area": "Noble"}}

    cog, channel = _make_tick_cog(active=active, posted=posted)
    cog._ABSENCE_THRESHOLD = 1  # override for test — cancel on first absence

    # API returns empty features — the warning has "disappeared"
    content = _nws_response([])
    cog.bot.state.add_posted_warning = AsyncMock()
    cog.bot.state.add_posted_product_id = AsyncMock()

    monkeypatch.setattr(
        warnings_mod, "http_get_bytes_conditional", AsyncMock(return_value=(content, 200, {}))
    )
    monkeypatch.setattr(warning_format_mod, "_attach_warning_image_async", AsyncMock())
    monkeypatch.setattr(warnings_mod, "http_get_bytes", AsyncMock(return_value=(None, 404)))

    await cog._tick()

    channel.send.assert_called_once()
    embed = channel.send.call_args.kwargs["embed"]
    assert "expires" in embed.description.lower()
    assert vtec_id not in cog.bot.state.active_warnings


@pytest.mark.asyncio
async def test_tick_disappeared_warning_debounce(monkeypatch):
    """A warning absent for less than ABSENCE_THRESHOLD cycles is NOT cancelled."""
    vtec_id = "KOUN.SV.W.0042"
    active = {
        vtec_id: {
            "office": "KOUN",
            "phenom": "SV",
            "sig": "W",
            "etn": "0042",
            "vtec_id": vtec_id,
            "action": "NEW",
        }
    }
    posted = {vtec_id: {"message_id": 1, "channel_id": 2, "area": "Noble"}}

    cog, channel = _make_tick_cog(active=active, posted=posted)
    cog._ABSENCE_THRESHOLD = 3

    content = _nws_response([])
    cog.bot.state.add_posted_warning = AsyncMock()
    cog.bot.state.add_posted_product_id = AsyncMock()

    monkeypatch.setattr(
        warnings_mod, "http_get_bytes_conditional", AsyncMock(return_value=(content, 200, {}))
    )
    monkeypatch.setattr(warning_format_mod, "_attach_warning_image_async", AsyncMock())
    monkeypatch.setattr(warnings_mod, "http_get_bytes", AsyncMock(return_value=(None, 404)))

    await cog._tick()

    channel.send.assert_not_called()
    assert vtec_id in cog.bot.state.active_warnings

    # Simulate second absence — still below threshold (2 < 3)
    await cog._tick()
    channel.send.assert_not_called()
    assert vtec_id in cog.bot.state.active_warnings

    # Simulate third absence — threshold met, cancellation fires
    await cog._tick()
    channel.send.assert_called_once()
    assert vtec_id not in cog.bot.state.active_warnings


@pytest.mark.asyncio
@pytest.mark.real_create_task
async def test_tick_initial_discovery_posts_active_warning_missed_at_startup(monkeypatch):
    """A CON warning in the API but NOT in posted_warnings (bot was down at issuance)
    triggers an initial-discovery post."""
    vtec_id = "KOUN.SV.W.0099"
    cog, channel = _make_tick_cog()  # empty posted_warnings

    vtec_str = "/O.CON.KOUN.SV.W.0099.260429T2018Z-300429T2115Z/"
    feature = _nws_feature(vtec_str, area="Logan, Kingfisher")
    content = _nws_response([feature])

    msg_mock = AsyncMock()
    msg_mock.id = 1
    msg_mock.channel.id = 2
    channel.send.return_value = msg_mock

    cog.bot.state.add_posted_warning = AsyncMock()
    cog.bot.state.add_posted_product_id = AsyncMock()

    monkeypatch.setattr(
        warnings_mod, "http_get_bytes_conditional", AsyncMock(return_value=(content, 200, {}))
    )
    monkeypatch.setattr(warning_format_mod, "_attach_warning_image_async", AsyncMock())
    monkeypatch.setattr(warnings_mod, "http_get_bytes", AsyncMock(return_value=(None, 404)))
    monkeypatch.setattr(warnings_mod, "add_significant_event", AsyncMock(), raising=False)

    await cog._tick()
    # Discovery fires as a background task; drain all pending tasks before asserting.
    pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)

    channel.send.assert_called_once()
    assert vtec_id in cog.bot.state.posted_warnings


@pytest.mark.asyncio
async def test_tick_con_area_change_posts_partial_update(monkeypatch):
    """When a CON warning's area differs from the stored area, an update embed is posted."""
    vtec_id = "KOUN.SV.W.0042"
    active = {
        vtec_id: {
            "office": "KOUN",
            "phenom": "SV",
            "sig": "W",
            "etn": "0042",
            "vtec_id": vtec_id,
            "action": "CON",
        }
    }
    posted = {vtec_id: {"message_id": 1, "channel_id": 2, "area": "Noble, Garfield, Grant"}}

    cog, channel = _make_tick_cog(active=active, posted=posted)

    # API shows the warning continuing but with a smaller area (partial cancel)
    vtec_str = "/O.CON.KOUN.SV.W.0042.260429T2018Z-300429T2115Z/"
    feature = _nws_feature(vtec_str, area="Noble, Garfield")
    content = _nws_response([feature])

    msg_mock = AsyncMock()
    msg_mock.id = 1
    msg_mock.channel.id = 2
    channel.send.return_value = msg_mock

    async def _mock_add_warning(vtec_id, msg_id, chan_id, *args, **kwargs):
        cog.bot.state.posted_warnings[vtec_id] = {
            "message_id": msg_id,
            "channel_id": chan_id,
            "area": kwargs.get("area", ""),
        }

    cog.bot.state.add_posted_warning = AsyncMock(side_effect=_mock_add_warning)
    cog.bot.state.add_posted_product_id = AsyncMock()

    monkeypatch.setattr(
        warnings_mod, "http_get_bytes_conditional", AsyncMock(return_value=(content, 200, {}))
    )
    monkeypatch.setattr(warning_format_mod, "_attach_warning_image_async", AsyncMock())
    monkeypatch.setattr(warnings_mod, "http_get_bytes", AsyncMock(return_value=(None, 404)))
    monkeypatch.setattr(warnings_mod, "add_significant_event", AsyncMock(), raising=False)

    await cog._tick()

    channel.send.assert_called_once()
    # Stored area should be updated to current area
    assert cog.bot.state.posted_warnings[vtec_id]["area"] == "Noble, Garfield"


@pytest.mark.asyncio
async def test_tick_con_area_change_logs_confirmed_tornado(monkeypatch):
    """A CON area-change update carrying newly-confirmed tornado wording must
    be logged to the significant-events table (regression for the CON path
    previously skipping _check_and_log_significant_event)."""
    vtec_id = "KOUN.TO.W.0042"
    active = {
        vtec_id: {
            "office": "KOUN",
            "phenom": "TO",
            "sig": "W",
            "etn": "0042",
            "vtec_id": vtec_id,
            "action": "CON",
        }
    }
    posted = {vtec_id: {"message_id": 1, "channel_id": 2, "area": "Noble, Garfield, Grant"}}

    cog, channel = _make_tick_cog(active=active, posted=posted)

    vtec_str = "/O.CON.KOUN.TO.W.0042.260429T2018Z-300429T2115Z/"
    feature = _nws_feature(
        vtec_str,
        event="Tornado Warning",
        area="Noble, Garfield",
        description="TORNADO...OBSERVED near Norman, moving east at 35 mph.",
    )
    content = _nws_response([feature])

    msg_mock = AsyncMock()
    msg_mock.id = 1
    msg_mock.channel.id = 2
    channel.send.return_value = msg_mock

    async def _mock_add_warning(vtec_id, msg_id, chan_id, *args, **kwargs):
        cog.bot.state.posted_warnings[vtec_id] = {
            "message_id": msg_id,
            "channel_id": chan_id,
            "area": kwargs.get("area", ""),
        }

    cog.bot.state.add_posted_warning = AsyncMock(side_effect=_mock_add_warning)
    cog.bot.state.add_posted_product_id = AsyncMock()

    monkeypatch.setattr(
        warnings_mod, "http_get_bytes_conditional", AsyncMock(return_value=(content, 200, {}))
    )
    monkeypatch.setattr(warning_format_mod, "_attach_warning_image_async", AsyncMock())
    monkeypatch.setattr(warnings_mod, "http_get_bytes", AsyncMock(return_value=(None, 404)))
    monkeypatch.setattr("utils.state_store.find_matching_tornado", AsyncMock(return_value=None))
    mock_add_sig_event = AsyncMock()
    monkeypatch.setattr(warnings_mod, "add_significant_event", mock_add_sig_event)

    await cog._tick()

    # _post_warning already logs significant events internally; the CON
    # branch must not log it a second time on the success path.
    mock_add_sig_event.assert_awaited_once()
    _, kwargs = mock_add_sig_event.call_args
    assert kwargs["event_type"] == "Tornado"
    assert kwargs["vtec_id"] == vtec_id


@pytest.mark.asyncio
async def test_tick_con_area_change_logs_tornado_when_channel_disabled(monkeypatch):
    """If the target channel is disabled/misconfigured, _resolve_warning_channel
    returns None and _post_warning (which normally logs significant events)
    never runs — the CON branch must still log the confirmed tornado so it
    isn't silently dropped from /recenttornadoes."""
    vtec_id = "KOUN.TO.W.0042"
    active = {
        vtec_id: {
            "office": "KOUN",
            "phenom": "TO",
            "sig": "W",
            "etn": "0042",
            "vtec_id": vtec_id,
            "action": "CON",
        }
    }
    posted = {vtec_id: {"message_id": 1, "channel_id": 2, "area": "Noble, Garfield, Grant"}}

    cog, channel = _make_tick_cog(active=active, posted=posted)

    vtec_str = "/O.CON.KOUN.TO.W.0042.260429T2018Z-300429T2115Z/"
    feature = _nws_feature(
        vtec_str,
        event="Tornado Warning",
        area="Noble, Garfield",
        description="TORNADO...OBSERVED near Norman, moving east at 35 mph.",
    )
    content = _nws_response([feature])

    cog.bot.state.add_posted_warning = AsyncMock()
    cog.bot.state.add_posted_product_id = AsyncMock()

    monkeypatch.setattr(
        warnings_mod, "http_get_bytes_conditional", AsyncMock(return_value=(content, 200, {}))
    )
    monkeypatch.setattr(warning_format_mod, "_attach_warning_image_async", AsyncMock())
    monkeypatch.setattr(warnings_mod, "http_get_bytes", AsyncMock(return_value=(None, 404)))
    monkeypatch.setattr("utils.state_store.find_matching_tornado", AsyncMock(return_value=None))
    monkeypatch.setattr(cog, "_resolve_warning_channel", AsyncMock(return_value=None))
    mock_add_sig_event = AsyncMock()
    monkeypatch.setattr(warnings_mod, "add_significant_event", mock_add_sig_event)

    await cog._tick()

    channel.send.assert_not_called()
    mock_add_sig_event.assert_awaited_once()
    _, kwargs = mock_add_sig_event.call_args
    assert kwargs["event_type"] == "Tornado"
    assert kwargs["vtec_id"] == vtec_id


@pytest.mark.asyncio
async def test_tick_304_returns_early(monkeypatch):
    """HTTP 304 (Not Modified) skips all processing and clears backoff."""
    cog, channel = _make_tick_cog()

    monkeypatch.setattr(
        warnings_mod, "http_get_bytes_conditional", AsyncMock(return_value=(None, 304, {}))
    )

    await cog._tick()

    channel.send.assert_not_called()


@pytest.mark.asyncio
async def test_tick_cancelled_warning_not_reactivated(monkeypatch):
    """A warning in _cancelled_warnings is not posted again even if it
    reappears in the NWS API response (handles index lag)."""
    vtec_id = "KOUN.SV.W.0042"
    cog, channel = _make_tick_cog()
    cog._cancelled_warnings[vtec_id] = None

    vtec_str = "/O.CON.KOUN.SV.W.0042.260429T2018Z-300429T2115Z/"
    feature = _nws_feature(vtec_str)
    content = _nws_response([feature])

    monkeypatch.setattr(
        warnings_mod, "http_get_bytes_conditional", AsyncMock(return_value=(content, 200, {}))
    )

    await cog._tick()

    channel.send.assert_not_called()


def _cancellation_cog(*vtec_ids):
    cog = _make_cog(posted={v: {"message_id": 123, "channel_id": 456} for v in vtec_ids})
    cog._resolve_warning_channel = AsyncMock(return_value=cog.bot.get_channel.return_value)
    return cog


@pytest.mark.asyncio
async def test_cancellation_concurrent_triggers_send_once():
    vtec_id = "KOUN.SV.W.0042"
    cog = _cancellation_cog(vtec_id)
    channel = cog.bot.get_channel.return_value
    entered = asyncio.Event()
    release = asyncio.Event()

    async def send(**kwargs):
        entered.set()
        await release.wait()
        return MagicMock()

    channel.send.side_effect = send
    first = asyncio.ensure_future(cog._handle_cancellation(vtec_id))
    await entered.wait()
    second = asyncio.ensure_future(cog._handle_cancellation(vtec_id))
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(first, second)
    assert channel.send.await_count == 1


@pytest.mark.asyncio
async def test_cancellation_after_completion_is_suppressed():
    vtec_id = "KOUN.SV.W.0042"
    cog = _cancellation_cog(vtec_id)
    await cog._handle_cancellation(vtec_id)
    await cog._handle_cancellation(vtec_id)
    assert cog.bot.get_channel.return_value.send.await_count == 1


@pytest.mark.asyncio
async def test_cancellation_different_vtecs_both_post():
    first, second = "KOUN.SV.W.0042", "KOUN.SV.W.0043"
    cog = _cancellation_cog(first, second)
    await cog._handle_cancellation(first)
    await cog._handle_cancellation(first)
    await cog._handle_cancellation(second)
    assert cog.bot.get_channel.return_value.send.await_count == 2
    assert set(cog._cancelled_warnings) == {first, second}


@pytest.mark.asyncio
async def test_cancellation_failed_send_allows_fast_path_retry(monkeypatch):
    monkeypatch.setattr(warnings_mod, "http_get_bytes", AsyncMock(return_value=(b"image", 200)))
    vtec_id = "KOUN.SV.W.0042"
    cog = _cancellation_cog(vtec_id)
    cog.bot.state.active_warnings[vtec_id] = parse_vtec(SAMPLE_RAW)
    channel = cog.bot.get_channel.return_value
    channel.send.side_effect = [RuntimeError("send failed"), MagicMock()]
    cancel = SAMPLE_RAW.replace("/O.NEW.", "/O.CAN.")
    await cog.post_warning_now("product-1", cancel, "Severe Thunderstorm Warning")
    assert vtec_id in cog.bot.state.active_warnings
    await cog.post_warning_now("product-2", cancel, "Severe Thunderstorm Warning")
    assert channel.send.await_count == 2
    assert vtec_id not in cog.bot.state.active_warnings


@pytest.mark.asyncio
async def test_cancellation_upg_after_can_is_suppressed(monkeypatch):
    monkeypatch.setattr(warnings_mod, "http_get_bytes", AsyncMock(return_value=(b"image", 200)))
    vtec_id = "KOUN.SV.W.0042"
    cog = _cancellation_cog(vtec_id)
    vtec = parse_vtec(SAMPLE_RAW)
    cog.bot.state.active_warnings[vtec_id] = vtec
    cancel = SAMPLE_RAW.replace("/O.NEW.", "/O.CAN.")
    upgrade = SAMPLE_RAW.replace("/O.NEW.", "/O.UPG.")
    await cog.post_warning_now("product-can", cancel, "Severe Thunderstorm Warning")
    # A poll can have snapshotted the active entry before the CAN completed.
    cog.bot.state.active_warnings[vtec_id] = vtec
    await cog.post_warning_now("product-upg", upgrade, "Severe Thunderstorm Warning")
    assert cog.bot.get_channel.return_value.send.await_count == 1
    assert vtec_id not in cog.bot.state.active_warnings


@pytest.mark.asyncio
@pytest.mark.parametrize("rival", ["feed", "poll"])
async def test_cancellation_fast_path_races_other_trigger(monkeypatch, rival):
    monkeypatch.setattr(warnings_mod, "http_get_bytes", AsyncMock(return_value=(b"image", 200)))
    vtec_id = "KOUN.SV.W.0042"
    cog = _cancellation_cog(vtec_id)
    cog._ABSENCE_THRESHOLD = 1
    cog.bot.state.active_warnings[vtec_id] = parse_vtec(SAMPLE_RAW)
    channel = cog.bot.get_channel.return_value
    entered, release = asyncio.Event(), asyncio.Event()

    async def send(**kwargs):
        entered.set()
        await release.wait()
        return MagicMock()

    channel.send.side_effect = send
    cancel = SAMPLE_RAW.replace("/O.NEW.", "/O.CAN.")
    first = asyncio.ensure_future(
        cog.post_warning_now("nwws", cancel, "Severe Thunderstorm Warning")
    )
    await entered.wait()
    if rival == "feed":
        await cog.post_warning_now("iem", cancel, "Severe Thunderstorm Warning")
    else:
        await cog._handle_disappeared_warnings(set(), {})
    assert vtec_id in cog.bot.state.active_warnings
    release.set()
    await first
    assert channel.send.await_count == 1
    assert vtec_id not in cog.bot.state.active_warnings


@pytest.mark.asyncio
async def test_cancellation_failed_poll_retries_next_poll(monkeypatch):
    monkeypatch.setattr(warnings_mod, "http_get_bytes", AsyncMock(return_value=(b"image", 200)))
    vtec_id = "KOUN.SV.W.0042"
    cog = _cancellation_cog(vtec_id)
    cog._ABSENCE_THRESHOLD = 3
    cog._absence_count[vtec_id] = 2
    cog.bot.state.active_warnings[vtec_id] = parse_vtec(SAMPLE_RAW)
    channel = cog.bot.get_channel.return_value
    channel.send.side_effect = [RuntimeError("send failed"), MagicMock()]
    await cog._handle_disappeared_warnings(set(), {})
    assert vtec_id in cog.bot.state.active_warnings
    await cog._handle_disappeared_warnings(set(), {})
    assert channel.send.await_count == 2
    assert vtec_id not in cog.bot.state.active_warnings


@pytest.mark.asyncio
async def test_cancellation_task_cancelled_releases_claim():
    vtec_id = "KOUN.SV.W.0042"
    cog = _cancellation_cog(vtec_id)
    channel = cog.bot.get_channel.return_value
    channel.send.side_effect = [asyncio.CancelledError(), MagicMock()]
    with pytest.raises(asyncio.CancelledError):
        await cog._handle_cancellation(vtec_id)
    await cog._handle_cancellation(vtec_id)
    assert channel.send.await_count == 2


@pytest.mark.asyncio
async def test_cancellation_concludes_when_original_post_is_gone():
    """A warning with no stored post can never produce a notice: stop retrying it."""
    vtec_id = "KOUN.SV.W.0042"
    cog = _cancellation_cog(vtec_id)
    cog._ABSENCE_THRESHOLD = 3
    cog.bot.state.posted_warnings.clear()
    cog.bot.state.active_warnings[vtec_id] = parse_vtec(SAMPLE_RAW)
    channel = cog.bot.get_channel.return_value

    cog._absence_count[vtec_id] = cog._ABSENCE_THRESHOLD
    await cog._handle_disappeared_warnings(set(), {})
    # A second poll must not find anything left to retry.
    await cog._handle_disappeared_warnings(set(), {})

    channel.send.assert_not_awaited()
    assert vtec_id not in cog.bot.state.active_warnings
    assert vtec_id in cog._cancelled_warnings


@pytest.mark.asyncio
async def test_cancellation_concludes_when_channel_is_gone():
    """A deleted channel is permanent too: no send, no endless re-poll."""
    vtec_id = "KOUN.SV.W.0042"
    cog = _cancellation_cog(vtec_id)
    cog._ABSENCE_THRESHOLD = 3
    cog.bot.is_ready.return_value = True
    cog._resolve_warning_channel = AsyncMock(return_value=None)
    cog.bot.get_channel.return_value = None
    cog.bot.state.active_warnings[vtec_id] = parse_vtec(SAMPLE_RAW)

    cog._absence_count[vtec_id] = cog._ABSENCE_THRESHOLD
    await cog._handle_disappeared_warnings(set(), {})

    assert vtec_id not in cog.bot.state.active_warnings
    assert vtec_id in cog._cancelled_warnings


@pytest.mark.asyncio
async def test_cancellation_transient_failure_still_retries(monkeypatch):
    """A failed send must stay retryable, unlike the permanent cases above."""
    monkeypatch.setattr(warnings_mod, "http_get_bytes", AsyncMock(return_value=(b"image", 200)))
    vtec_id = "KOUN.SV.W.0042"
    cog = _cancellation_cog(vtec_id)
    cog._ABSENCE_THRESHOLD = 3
    cog.bot.state.active_warnings[vtec_id] = parse_vtec(SAMPLE_RAW)
    channel = cog.bot.get_channel.return_value
    channel.send.side_effect = [RuntimeError("network"), MagicMock()]

    cog._absence_count[vtec_id] = cog._ABSENCE_THRESHOLD
    await cog._handle_disappeared_warnings(set(), {})
    assert vtec_id in cog.bot.state.active_warnings
    assert vtec_id not in cog._cancelled_warnings

    cog._absence_count[vtec_id] = cog._ABSENCE_THRESHOLD
    await cog._handle_disappeared_warnings(set(), {})
    assert vtec_id not in cog.bot.state.active_warnings
    assert channel.send.await_count == 2


@pytest.mark.asyncio
async def test_cancellation_unresolved_channel_is_transient_while_not_ready():
    """A gateway reconnect hides channels that still exist: retry, do not conclude."""
    vtec_id = "KOUN.SV.W.0042"
    cog = _cancellation_cog(vtec_id)
    cog._ABSENCE_THRESHOLD = 3
    cog.bot.is_ready.return_value = False
    cog._resolve_warning_channel = AsyncMock(return_value=None)
    cog.bot.get_channel.return_value = None
    cog.bot.state.active_warnings[vtec_id] = parse_vtec(SAMPLE_RAW)

    cog._absence_count[vtec_id] = cog._ABSENCE_THRESHOLD
    await cog._handle_disappeared_warnings(set(), {})

    assert vtec_id in cog.bot.state.active_warnings
    assert vtec_id not in cog._cancelled_warnings


@pytest.mark.asyncio
async def test_cancellation_inflight_placeholder_is_not_concluded():
    """An issuance mid-send holds an empty placeholder; its cancellation must retry."""
    vtec_id = "KOUN.SV.W.0042"
    cog = _cancellation_cog(vtec_id)
    cog.bot.state.posted_warnings[vtec_id] = {}
    cog._cancelled_warnings.clear()

    outcome = await cog._handle_cancellation(vtec_id)

    assert outcome is False
    assert vtec_id not in cog._cancelled_warnings
    cog.bot.get_channel.return_value.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_send_cancellation_return_contract(monkeypatch):
    """Pin the tri-state: True sent, False retryable, None impossible."""
    vtec_id = "KOUN.SV.W.0042"
    monkeypatch.setattr(warnings_mod, "http_get_bytes", AsyncMock(return_value=(b"image", 200)))
    cog = _cancellation_cog(vtec_id)
    vtec = parse_vtec(SAMPLE_RAW)
    channel = cog.bot.get_channel.return_value

    cog.bot.state.posted_warnings.pop(vtec_id, None)
    assert await cog._send_cancellation(vtec_id, "Expired", vtec) is None

    cog.bot.state.posted_warnings[vtec_id] = {"channel_id": None, "message_id": None}
    assert await cog._send_cancellation(vtec_id, "Expired", vtec) is None

    cog.bot.state.posted_warnings[vtec_id] = {}
    assert await cog._send_cancellation(vtec_id, "Expired", vtec) is False

    cog.bot.state.posted_warnings[vtec_id] = {"channel_id": 1, "message_id": 2, "area": "Noble"}
    channel.send.side_effect = None
    channel.send.return_value = None
    assert await cog._send_cancellation(vtec_id, "Expired", vtec) is False

    channel.send.return_value = MagicMock(id=9, channel=MagicMock(id=1))
    assert await cog._send_cancellation(vtec_id, "Expired", vtec) is True


@pytest.mark.asyncio
async def test_cancellation_transient_while_a_guild_is_unavailable(monkeypatch):
    """GUILD_UNAVAILABLE keeps the client ready but hides channels: retry, do not conclude."""
    vtec_id = "KOUN.SV.W.0042"
    cog = _cancellation_cog(vtec_id)
    cog.bot.is_ready.return_value = True
    cog.bot.guilds = [MagicMock(unavailable=True)]
    cog._resolve_warning_channel = AsyncMock(return_value=None)
    cog.bot.get_channel.return_value = None
    cog.bot.state.active_warnings[vtec_id] = parse_vtec(SAMPLE_RAW)

    cog._absence_count[vtec_id] = cog._ABSENCE_THRESHOLD
    await cog._handle_disappeared_warnings(set(), {})

    assert vtec_id in cog.bot.state.active_warnings
    assert vtec_id not in cog._cancelled_warnings


@pytest.mark.asyncio
async def test_cancellation_gives_up_after_bounded_attempts(monkeypatch, caplog):
    """A permanently forbidden channel must not retry every poll forever."""
    monkeypatch.setattr(warnings_mod, "http_get_bytes", AsyncMock(return_value=(b"image", 200)))
    vtec_id = "KOUN.SV.W.0042"
    cog = _cancellation_cog(vtec_id)
    cog._ABSENCE_THRESHOLD = 3
    cog.bot.state.active_warnings[vtec_id] = parse_vtec(SAMPLE_RAW)
    channel = cog.bot.get_channel.return_value
    channel.send.side_effect = discord.Forbidden(MagicMock(status=403), "missing permissions")

    with caplog.at_level(logging.WARNING, logger="spc_bot.warnings"):
        for _ in range(cog._CANCELLATION_MAX_ATTEMPTS):
            cog._absence_count[vtec_id] = cog._ABSENCE_THRESHOLD
            await cog._handle_disappeared_warnings(set(), {})

    assert vtec_id not in cog.bot.state.active_warnings
    assert vtec_id in cog._cancelled_warnings
    assert any("Giving up on cancellation" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_cancellation_failure_preserves_the_absence_debounce(monkeypatch):
    """A failed send must not wipe the poll's accumulated absence count."""
    monkeypatch.setattr(warnings_mod, "http_get_bytes", AsyncMock(return_value=(b"image", 200)))
    vtec_id = "KOUN.SV.W.0042"
    cog = _cancellation_cog(vtec_id)
    cog._absence_count[vtec_id] = 2
    cog.bot.state.active_warnings[vtec_id] = parse_vtec(SAMPLE_RAW)
    cog.bot.get_channel.return_value.send.side_effect = RuntimeError("network")

    await cog._handle_cancellation(vtec_id)

    assert cog._absence_count.get(vtec_id) == 2


@pytest.mark.asyncio
async def test_send_cancellation_channel_branches(monkeypatch):
    """Guard 3 must distinguish a transient outage from a genuinely gone channel."""
    monkeypatch.setattr(warnings_mod, "http_get_bytes", AsyncMock(return_value=(b"image", 200)))
    vtec_id = "KOUN.SV.W.0042"
    cog = _cancellation_cog(vtec_id)
    vtec = parse_vtec(SAMPLE_RAW)
    cog._resolve_warning_channel = AsyncMock(return_value=None)
    cog.bot.get_channel.return_value = None

    cog.bot.is_ready.return_value = False
    assert await cog._send_cancellation(vtec_id, "Expired", vtec) is False

    cog.bot.is_ready.return_value = True
    cog.bot.guilds = []
    assert await cog._send_cancellation(vtec_id, "Expired", vtec) is None


@pytest.mark.asyncio
async def test_cancellation_budget_resets_when_the_warning_reappears(monkeypatch):
    """Failures from an earlier episode must not push a later one into giving up early."""
    monkeypatch.setattr(warnings_mod, "http_get_bytes", AsyncMock(return_value=(b"image", 200)))
    vtec_id = "KOUN.SV.W.0042"
    cog = _cancellation_cog(vtec_id)
    cog._ABSENCE_THRESHOLD = 3
    cog.bot.state.active_warnings[vtec_id] = parse_vtec(SAMPLE_RAW)
    channel = cog.bot.get_channel.return_value
    channel.send.side_effect = RuntimeError("network")

    for _ in range(2):
        cog._absence_count[vtec_id] = cog._ABSENCE_THRESHOLD
        await cog._handle_disappeared_warnings(set(), {})
    assert cog._cancellation_attempts[vtec_id] == 2

    # The warning comes back on the next poll.
    await cog._handle_disappeared_warnings({vtec_id}, {})
    assert vtec_id not in cog._cancellation_attempts


@pytest.mark.asyncio
async def test_cancellation_success_leaves_other_budgets_alone(monkeypatch):
    """A notice delivered in one channel must not rescue a warning stuck in another."""
    monkeypatch.setattr(warnings_mod, "http_get_bytes", AsyncMock(return_value=(b"image", 200)))
    ok_id, stuck_id = "KOUN.SV.W.0042", "KOUN.SV.W.0043"
    cog = _cancellation_cog(ok_id, stuck_id)
    cog.bot.state.active_warnings[ok_id] = parse_vtec(SAMPLE_RAW)
    cog.bot.state.active_warnings[stuck_id] = parse_vtec(SAMPLE_RAW)
    cog._cancellation_attempts[stuck_id] = 12
    cog.bot.get_channel.return_value.send.return_value = MagicMock(id=9, channel=MagicMock(id=1))

    assert await cog._handle_cancellation(ok_id) is True
    assert cog._cancellation_attempts == {stuck_id: 12}


@pytest.mark.asyncio
async def test_cancellation_gives_up_at_error_level(monkeypatch, caplog):
    """Giving up leaves the warning posted with no notice, so it must be loud."""
    monkeypatch.setattr(warnings_mod, "http_get_bytes", AsyncMock(return_value=(b"image", 200)))
    vtec_id = "KOUN.SV.W.0042"
    cog = _cancellation_cog(vtec_id)
    cog.bot.state.active_warnings[vtec_id] = parse_vtec(SAMPLE_RAW)
    cog.bot.get_channel.return_value.send.side_effect = discord.Forbidden(
        MagicMock(status=403), "missing permissions"
    )
    cog._cancellation_attempts[vtec_id] = cog._CANCELLATION_MAX_ATTEMPTS - 1

    with caplog.at_level(logging.ERROR, logger="spc_bot.warnings"):
        assert await cog._handle_cancellation(vtec_id) is True

    assert any(r.levelno == logging.ERROR and "Giving up" in r.message for r in caplog.records)
