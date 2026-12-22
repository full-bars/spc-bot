"""Coverage round 11: radar rotation formatting helpers + recorder mission persistence."""

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cogs.radar import (
    _bearing_to_compass,
    _fmt_z,
    _format_debris_field,
    _format_rotation_field,
    _format_site_line,
    _ptds_tier,
)
from cogs import recorder


@pytest.fixture
def tmp_recording_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(recorder, "RECORDING_DIR", str(tmp_path / "recordings"))
    return tmp_path / "recordings"


# ── Bearing to compass ───────────────────────────────────────────────────────


def test_bearing_to_compass():
    assert _bearing_to_compass(0) == "N"
    assert _bearing_to_compass(22.5) == "NNE"
    assert _bearing_to_compass(45) == "NE"
    assert _bearing_to_compass(90) == "E"
    assert _bearing_to_compass(180) == "S"
    assert _bearing_to_compass(270) == "W"
    assert _bearing_to_compass(360) == "N"  # wraps


# ── ISO time formatting ──────────────────────────────────────────────────────


def test_fmt_z():
    assert _fmt_z("2026-08-11T20:15:00Z") == "20:15Z"
    assert _fmt_z("garbage") == "garbage"  # passthrough on parse failure


# ── PTDS tiers ──────────────────────────────────────────────────────────────


def test_ptds_tier_thresholds():
    assert _ptds_tier(70)[1] == "Strong match"
    assert _ptds_tier(69.9)[1] == "Possible match"
    assert _ptds_tier(40)[1] == "Possible match"
    assert _ptds_tier(39.9)[1] == "No match"


# ── Site line formatting ─────────────────────────────────────────────────────


def test_format_site_line_tvs():
    line = _format_site_line(
        {
            "strength": "tvs",
            "azimuth_deg": 90.0,
            "vrot_mps": 45.2,
            "gtg_dv_mps": 30.1,
            "range_km": 40.5,
            "depth_tilts": 3,
        }
    )
    assert "🌪️ **TVS**" in line
    assert "Vrot 45 m/s" in line
    assert "ΔV 30 m/s" in line
    assert "E @ 40km" in line
    assert "3 tilts deep" in line


# ── Rotation field formatting ────────────────────────────────────────────────


def test_format_rotation_field_missing_sidecar():
    text = _format_rotation_field(Path("/nonexistent/sidecar.json"))
    assert text == "No rotation data (detection may have failed or found nothing)."


def test_format_rotation_field_bad_json(tmp_path):
    sidecar = tmp_path / "sidecar.json"
    sidecar.write_text("{not-json")
    text = _format_rotation_field(sidecar)
    assert text == "No rotation data available."


def test_format_rotation_field_full(tmp_path):
    sidecar = tmp_path / "sidecar.json"
    sidecar.write_text(
        json.dumps(
            {
                "volume_time": "2026-08-11T20:15:00Z",
                "sites": [
                    {
                        "strength": "tvs",
                        "azimuth_deg": 90.0,
                        "vrot_mps": 45.2,
                        "gtg_dv_mps": 30.1,
                        "range_km": 40.5,
                        "depth_tilts": 3,
                    },
                    {
                        "strength": "weak_circulation",
                        "azimuth_deg": 180.0,
                        "vrot_mps": 10.0,
                        "gtg_dv_mps": 5.0,
                        "range_km": 80.0,
                        "depth_tilts": 1,
                    },
                ],
                "peak_vrot": {
                    "time": "2026-08-11T20:10:00Z",
                    "strength": "mesocyclone",
                    "vrot_mps": 50.0,
                },
                "peak_dv": {"time": "2026-08-11T20:05:00Z", "gtg_dv_mps": 40.0},
            }
        )
    )
    text = _format_rotation_field(sidecar)
    assert "**Current (20:15Z):**" in text
    assert "🌪️ **TVS**" in text
    assert "**Peak this loop:**" in text
    assert "**Peak ΔV:**" in text


# ── PTDS field ───────────────────────────────────────────────────────────────


def _debris_text(tmp_path, timeline, fallout=None):
    sidecar = tmp_path / "loop.rotation.json"
    sidecar.write_text(json.dumps({"tds_timeline": timeline, "debris_fallout": fallout}))
    text = _format_debris_field(sidecar)
    assert len(text) <= 1024  # Discord embed field limit
    return text


def _scan(minute, score, **evidence):
    return {
        "time": "2026-08-11T20:{:02d}:00Z".format(minute),
        "status": "scored",
        "tds_score": score,
        "sweeps": 4,
        "sweeps_reported": 3 if score >= 40 else 0,
        **evidence,
    }


_EVIDENCE = {
    "azimuth_deg": 231.0,
    "range_km": 85.7,
    "beam_height_km": 1.22,
    "cc": 0.52,
    "reflectivity_dbz": 61.0,
    "zdr_db": 0.9,
    "delta_v_mps": 43.0,
    "confirmed": True,
}


def test_debris_field_strong_match(tmp_path):
    text = _debris_text(tmp_path, [_scan(5, 10.0), _scan(10, 91.6, **_EVIDENCE), _scan(15, 30.0)])
    assert "**Strong match: 92/100** at 20:10Z · 86 km SW · beam 1.2 km up" in text
    assert "CC 0.52, 61 dBZ, ZDR +0.9 dB, ΔV 43 m/s" in text
    assert "Seen in 3 of 12 low-level sweeps" in text
    assert "20:05Z to 20:15Z: 10 → 92 → 30" in text
    assert "not a probability" in text
    assert "%" not in text


def test_debris_field_says_when_nothing_was_found(tmp_path):
    text = _debris_text(tmp_path, [_scan(5, 0.0), _scan(10, 39.0, **_EVIDENCE)])
    assert "**None found** in 8 low-level sweeps, 20:05Z to 20:10Z" in text
    assert "does NOT rule out a tornado" in text


@pytest.mark.parametrize(
    ("status", "reason"), [("no_dual_pol", "no dual-pol data"), ("no_velocity", "no velocity data")]
)
def test_debris_field_says_when_it_was_not_checked(tmp_path, status, reason):
    text = _debris_text(tmp_path, [{**_scan(5, 0.0), "status": status}])
    assert text.startswith("Not checked")
    assert reason in text


def test_debris_field_fallout_is_separate_from_the_score(tmp_path):
    fallout = {
        "first_seen": "2026-08-11T20:20:00Z",
        "last_seen": "2026-08-11T20:40:00Z",
        "azimuth_deg": 8.0,
        "range_km": 117.0,
        "area_km2": 490.0,
    }
    timeline = [_scan(m, 100.0, **_EVIDENCE) for m in range(0, 40, 2)]
    text = _debris_text(tmp_path, timeline, fallout)
    assert "**Possible debris fallout** 117 km N of the radar, 20:20Z to 20:40Z" in text
    assert "Not part of the score" in text


def test_debris_field_without_evidence_or_sidecar(tmp_path):
    text = _debris_text(tmp_path, [{"time": "2026-08-11T20:10:00Z", "tds_score": 55.0}])
    assert "**Possible match: 55/100** at 20:10Z" in text
    missing = _format_debris_field(tmp_path / "missing.json")
    assert missing == "No debris signature data available."


# ── Recorder mission persistence ─────────────────────────────────────────────


def _recorder_cog(bot=None):
    return recorder.RecorderCog(bot or MagicMock())


async def test_persist_missions_writes_json(tmp_recording_dir):
    cog = _recorder_cog()
    cog.active_missions = {"KTLX": recorder.VADRecordingMission("KTLX", 1000.0)}
    with patch("cogs.recorder.set_state", new_callable=AsyncMock) as mock_set:
        await cog._persist_missions()

    mock_set.assert_awaited_once()
    data = json.loads(mock_set.await_args.args[1])
    assert data["KTLX"]["site_id"] == "KTLX"
    assert data["KTLX"]["trigger_ts"] == 1000.0


async def test_load_missions_restores(tmp_recording_dir):
    cog = _recorder_cog()
    payload = json.dumps(
        {
            "KTLX": {
                "site_id": "KTLX",
                "trigger_ts": 1000.0,
                "event_ids": ["EVT-1"],
                "start_ts": 1000.0 - 3600,
                "end_ts": 1000.0 + 5400,
                "processed_timestamps": [1500.0],
            }
        }
    )
    with patch("cogs.recorder.get_state", new_callable=AsyncMock, return_value=payload):
        await cog._load_missions()

    assert "KTLX" in cog.active_missions
    assert cog.active_missions["KTLX"].event_ids == {"EVT-1"}
    assert cog.active_missions["KTLX"].processed_timestamps == {1500.0}


async def test_start_mission_new_and_extend(tmp_recording_dir):
    cog = _recorder_cog()
    with patch("cogs.recorder.set_state", new_callable=AsyncMock):
        await cog.start_mission("KTLX", 1000.0, event_id="EVT-1")
        assert "KTLX" in cog.active_missions
        assert cog.active_missions["KTLX"].event_ids == {"EVT-1"}

        await cog.start_mission("KTLX", 2000.0, event_id="EVT-2")
        assert cog.active_missions["KTLX"].event_ids == {"EVT-1", "EVT-2"}
        assert cog.active_missions["KTLX"].end_ts == 2000.0 + 5400
