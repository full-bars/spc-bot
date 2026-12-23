"""Profiles keep the levels, surface, times and parameters they were sent with."""

from unittest.mock import AsyncMock, patch

import numpy as np
import pytest

from cogs import sounding_utils as su


def _iem(profile):
    return su._iem_to_clean_data(
        profile, "KOUN", "Norman", 35.2, -97.4, 357, "2026-05-20T18:00:00Z"
    )


def _level(pres, hght, tmpc, dwpc, drct=None, sknt=None):
    return {"pres": pres, "hght": hght, "tmpc": tmpc, "dwpc": dwpc, "drct": drct, "sknt": sknt}


def test_iem_levels_without_wind_are_kept_and_filled_in():
    out = _iem(
        [
            _level(1000, 100, 25, 20, 180, 10),
            _level(900, None, 28, 5),  # the cap: no wind reported
            _level(800, 2000, 15, 2, 180, 30),
            _level(790, 2100, 14, 1),  # above the last wind
        ]
    )
    assert list(out["p"].m) == [1000, 900, 800]
    assert out["T"].m[1] == 28
    assert 10 < out["v"].m[1] < 30
    assert 100 < out["z"].m[1] < 2000


def test_iem_bad_wind_still_rejects_the_level():
    out = _iem(
        [
            _level(1000, 100, 25, 20, 180, 10),
            _level(900, 1000, 20, 10, 180, 999),
            _level(800, 2000, 15, 2, 180, 30),
        ]
    )
    assert list(out["p"].m) == [1000, 800]


def test_iem_equal_pressures_keep_the_level_with_a_wind():
    out = _iem(
        [
            _level(1000, 100, 25, 20),
            _level(1000, 100, 25, 20, 180, 10),
            _level(800, 2000, 15, 2, 180, 30),
        ]
    )
    assert out["v"].m[0] == pytest.approx(10)


def test_quality_warning_counts_reported_winds_only():
    thermo_only = [_level(p, 10000 - 10 * p, 10, 0) for p in range(990, 300, -10)]
    out = _iem(
        [_level(1000, 0, 25, 20, 180, 10), *thermo_only, _level(300, 9000, -40, -50, 240, 60)]
    )
    assert "only 2 valid wind levels" in su.sounding_quality_warning(out)


FSL = """    254     12     20    DEC    2026
      1      3  72357  35.23  97.47    357   1105
      2    500   1200    950     60  99999      3
      3           OUN                66     kt
      9   9630    357    158    136    180      9
      4  10000     40  99999  99999  99999  99999
      4   9250    700    120    100    200     30
      5   8800   1100    110     20    210     35
"""


async def _gsl(day):
    with patch.object(su, "http_get_text", AsyncMock(return_value=FSL)):
        return await su.fetch_gsl_sounding("KOUN", "2026", "12", day, "12")


async def test_gsl_profile_starts_at_the_surface():
    out = await _gsl("20")
    assert list(out["p"].m) == [963.0, 925.0, 880.0]


async def test_gsl_answer_for_another_time_is_not_used():
    assert await _gsl("21") is None


async def test_md_longitudes_west_of_100w():
    lat, lon = await su.get_md_area_centroid("LAT...LON   36009900 36000100 ")
    assert (lat, lon) == (pytest.approx(36.0), pytest.approx(-100.0))


def _deep_profile():
    z = np.arange(0.0, 14000, 250)
    return _iem(
        [
            _level(1000 * np.exp(-h / 8000), h, 30 - 7.0 * h / 1000, 22 - 9.0 * h / 1000, 180, 20)
            | {"drct": min(180 + h / 100, 260), "sknt": 10 + h / 250}
            for h in z
        ]
    )


def test_ai_text_has_the_composite_parameters():
    """Runs the real libraries, so a changed return value fails here."""
    text = su._compute_params_text(_deep_profile())
    for name in ("STP (Effective)", "SCP", "DCAPE", "SB LFC Pressure"):
        value = text.split(f"{name}: ")[1].split("|")[0].split("\n")[0]
        assert "N/A" not in value, name
    assert "m AGL" in text


def test_kernel_values_are_kept_when_sounderpy_fails():
    pytest.importorskip("spc_rust_core")
    with patch("sounderpy.sounding_params", side_effect=ValueError("bad profile")):
        text = su._compute_params_text(_deep_profile())
    assert "SBCAPE: N/A" not in text
    assert "SCP: N/A" in text


def test_placeholder_plot_accepts_missing_values(tmp_path):
    data = _deep_profile()
    data["Td"].m[5] = np.nan
    data["u"].m[7] = np.nan
    su._plot_skewt_fast(data, str(tmp_path / "fast"), False)
    assert (tmp_path / "fast.png").exists()


def test_an_iem_profile_plots(tmp_path):
    su._plot_sync(_deep_profile(), str(tmp_path / "plot"), False)
    assert (tmp_path / "plot.png").exists()
