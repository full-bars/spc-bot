"""Draws a real plot, so a change in SounderPy's interface or a crash on a
shallow profile fails here instead of in production."""

import matplotlib
import numpy as np
from metpy.units import units

matplotlib.use("Agg")

from cogs.sounding_utils import _plot_sync  # noqa: E402


def _aircraft_profile(top_m: float) -> dict:
    """A profile like an aircraft ascent: it stops at ``top_m``, below the
    height needed for a storm motion estimate."""
    z = np.arange(180.0, top_m + 1, 150.0)
    t = 24 - 6.5 * (z - 180) / 1000
    return {
        "p": 1000 * np.exp(-(z - 180) / 8200) * units("hPa"),
        "z": z * units("meter"),
        "T": t * units("degC"),
        "Td": (t - 5) * units("degC"),
        "u": np.linspace(5, 35, z.size) * units("knot"),
        "v": np.linspace(10, 20, z.size) * units("knot"),
        "site_info": {
            "site-id": "DAL",
            "site-name": "test",
            "site-lctn": "TX",
            "site-latlon": [32.8, -96.8],
            "site-elv": "180",
            "source": "ACARS",
            "model": "no-model",
            "fcst-hour": "no-fcst-hour",
            "run-time": ["no-run"] * 4,
            "valid-time": ["2026", "12", "22", "18:00"],
        },
        "titles": {"top_title": "ACARS", "left_title": "test", "right_title": "test"},
    }


def test_a_shallow_profile_still_plots(tmp_path):
    out = tmp_path / "plot"
    _plot_sync(_aircraft_profile(2500), str(out), False)
    assert out.with_suffix(".png").stat().st_size > 0
