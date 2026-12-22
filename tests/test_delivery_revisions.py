"""Warning revisions, replays, partial cancellations and feed quirks."""

import json
import logging
from unittest.mock import AsyncMock, MagicMock

from cogs import warnings
from cogs.nwws import parse_watch_number_py
from lib.vtec_parser import parse_product_vtec
from utils.log_redact import RedactingFormatter

_CAN = "/O.CAN.KOUN.TO.W.0042.000000T0000Z-300429T2115Z/"
_CON = "/O.CON.KOUN.TO.W.0042.000000T0000Z-300429T2115Z/"


def _feature(area="Cleveland; McClain", action="CON", **params):
    props = MagicMock()
    props.areaDesc = area
    props.description = ""
    params["VTEC"] = [f"/O.{action}.KOUN.TO.W.0042.000000T0000Z-300429T2115Z/"]
    props.parameters.model_dump.return_value = params
    feature = MagicMock()
    feature.properties = props
    return feature


def test_partial_cancellation_is_not_a_cancellation():
    product = f"OKC027-\n{_CAN}\ncancelled part\n$$\nOKC087-\n{_CON}\nstill warned\n$$\n"
    vtec, text = parse_product_vtec(product)
    assert vtec["action"] == "CON"
    assert "still warned" in text and "cancelled part" not in text
    assert parse_product_vtec(f"{_CAN}\n$$\n")[0]["action"] == "CAN"


def test_escalation_in_the_same_area_is_a_revision():
    stored = {"area": "Cleveland; McClain", "severity": "standard"}
    vtec = {"action": "CON", "end": "300429T2115Z"}
    same = warnings.WarningsCog._is_revision
    assert not same(stored, vtec, vtec, _feature(), "Tornado Warning")
    escalated = _feature(tornadoDamageThreat=["CATASTROPHIC"])
    assert same(stored, vtec, vtec, escalated, "Tornado Warning")


def test_one_bad_alert_does_not_hide_the_others():
    cog = warnings.WarningsCog(MagicMock())
    bad = {"id": 5, "properties": {"parameters": {"VTEC": [_CON]}}}
    props = dict.fromkeys(
        "id areaDesc event description status messageType category severity certainty "
        "urgency senderName".split(),
        "x",
    )
    good = {"id": "ok", "properties": props}
    response = cog._parse_alert_response(json.dumps({"features": [bad, good]}).encode())
    assert [f.id for f in response.features] == ["ok"]
    assert response.unreadable_vtec == [_CON]


async def test_subscribers_matched_by_county_code_without_a_polygon(monkeypatch):
    bot = MagicMock()
    bot.get_user.return_value = MagicMock()
    cog = warnings.WarningsCog(bot)
    subs = [{"user_id": 1, "sub_type": "state", "sub_value": "OK"}]
    monkeypatch.setattr("utils.db.get_all_user_subscriptions", AsyncMock(return_value=subs))
    send = AsyncMock()
    monkeypatch.setattr(warnings, "safe_send", send)
    await cog._dispatch_subscriptions({"vtec_id": "v"}, "no polygon", "T", ["OKC027"])
    send.assert_awaited_once()


def test_watch_type_ignores_case():
    assert parse_watch_number_py("TORNADO WATCH NUMBER 123") == ("0123", "TORNADO")


def test_proxy_credentials_are_masked():
    record = logging.makeLogRecord({"msg": "failed url='http://user:secret@10.0.0.1:3129'"})
    text = RedactingFormatter("%(message)s").format(record)
    assert "secret" not in text and "10.0.0.1:3129" in text


async def test_iem_alerts_once_across_a_flapping_outage(monkeypatch):
    import main

    notice = AsyncMock()
    monkeypatch.setattr(main, "_send_dev_notice", notice)
    for name, value in (
        ("_secondary_probe_failures", 0),
        ("_secondary_probe_alerted", False),
        ("_secondary_ok_streak", 0),
    ):
        monkeypatch.setattr(main, name, value)
    for ok in [False] * 3 + [True] + [False] * 3 + [True] * 5:
        await main._track_secondary_probe(ok, True, "https://example.invalid/")
    assert [c.args[0] for c in notice.await_args_list] == [
        "⚠️ Watchdog: IEM unreachable",
        "✅ Watchdog: IEM is back",
    ]
