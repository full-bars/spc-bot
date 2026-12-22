"""Layout of Environment Canada bulletins."""

from pathlib import Path

from cogs.warning_format import build_concise_warning_text
from utils.eccc_format import format_bulletin

_TEXT = (Path(__file__).parent / "fixtures" / "eccc_sps_cwul.txt").read_text()


def test_sections_areas_and_boilerplate():
    region, body = format_bulletin(_TEXT)
    assert region == "Quebec"
    assert body.startswith("**Areas:** Restigouche - Bonaventure · New Carlisle - Chandler")
    assert "**What:** Prolonged period of freezing rain" in body
    assert "**When:** Thursday and Friday (Christmas Eve and Christmas Day)" in body
    assert "**Additional information:** Precipitation will begin" in body
    assert "-----" not in body and "HTTP" not in body.upper().replace("**", "")
    assert "qcstorm" not in body.lower()


def test_used_for_canadian_offices_only():
    vtec = {"office": "CWUL", "phenom": "SPS", "action": "NEW"}
    text = build_concise_warning_text("Special Weather Statement", vtec, raw_text=_TEXT)
    assert "for Quebec\n\n**Areas:**" in text
    vtec["office"] = "KOUN"
    text = build_concise_warning_text("Special Weather Statement", vtec, raw_text=_TEXT)
    assert "**Areas:**" not in text
