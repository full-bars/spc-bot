import numpy as np
import matplotlib.pyplot as plt

from lib.vad_plotter.plot import _plot_sr_wind


def test_sr_wind_uses_vector_difference_and_layer_coverage():
    data = {
        "altitude": np.array([0.01, 1.0, 2.0, 4.0, 6.0]),
        "wind_dir": np.array([270.0, 270.0, 270.0, 270.0, 270.0]),
        "wind_spd": np.array([20.0, 30.0, 40.0, 50.0, 60.0]),
        "rms_error": np.array([0.0, 1.0, 1.0, 1.0, 1.0]),
    }
    plt.figure()
    try:
        _plot_sr_wind(data, {"storm_motion": (270.0, 10.0)})
        ax = plt.gcf().axes[-1]
        np.testing.assert_allclose(ax.lines[0].get_xdata(), [10.0, 20.0])
        np.testing.assert_allclose(ax.lines[1].get_xdata(), [20.0, 30.0, 40.0, 50.0])
        assert len(ax.lines) == 4  # surface, profile, and two covered layers
    finally:
        plt.close()


def test_missing_storm_motion_is_explicit():
    plt.figure()
    try:
        _plot_sr_wind(
            {
                "altitude": np.array([1.0]),
                "wind_dir": np.array([0.0]),
                "wind_spd": np.array([10.0]),
                "rms_error": np.array([1.0]),
            },
            {"storm_motion": (np.nan, np.nan)},
        )
        assert any("unavailable" in text.get_text() for text in plt.gca().texts)
    finally:
        plt.close()


def test_gif_renders_sr_wind_in_each_frame(tmp_path):
    from datetime import datetime
    from PIL import Image
    from lib.vad_plotter.plot import plot_hodograph_gif
    from lib.vad_plotter.params import compute_parameters

    data = {
        "rid": "KTLH",
        "time": datetime(2026, 1, 1),
        "altitude": np.array([0.01, 0.5, 1.0, 3.0, 5.5, 6.0, 8.0]),
        "wind_dir": np.array([90.0, 130.0, 170.0, 200.0, 220.0, 230.0, 240.0]),
        "wind_spd": np.array([10.0, 20.0, 25.0, 30.0, 35.0, 40.0, 45.0]),
        "rms_error": np.array([0.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0]),
    }
    second = {**data, "wind_spd": data["wind_spd"] + 5}
    frames = [data, second]
    output = tmp_path / "hodo.gif"
    assert plot_hodograph_gif(
        frames, [compute_parameters(d, "right-mover") for d in frames], str(output)
    )
    with Image.open(output) as img:
        assert img.n_frames == 2
        assert img.width > 700
        for i in range(img.n_frames):
            img.seek(i)
            assert img.size == (img.width, img.height)
