"""Ablations (sora/eval/ablations.py) on the synthetic forecast: switches restore, the indoor model matters."""
import numpy as np

from sora.eval import ablations
from sora.exposure import dose as dosing, indoor
from sora.field import correction, point_layers, recent_bias

PAIRS = [((28.52, 77.185), (28.64, 77.245)), ((28.53, 77.19), (28.60, 77.23)), ((28.55, 77.20), (28.62, 77.24))]


def test_switches_turn_layers_off_and_always_restore():
    real = (correction.load, recent_bias.factors, point_layers.for_ctx, indoor.dose_weights)
    with ablations.off(*ablations.LAYERS):
        assert correction.load("delhi") == {} and recent_bias.factors() is None and point_layers.for_ctx() is None
        assert dosing.indoor.dose_weights is ablations.steady_weights
    assert (correction.load, recent_bias.factors, point_layers.for_ctx, indoor.dose_weights) == real
    try:
        with ablations.off("correction"):
            raise RuntimeError
    except RuntimeError:
        pass
    assert correction.load is real[0]                                     # restored after an error too


def test_steady_indoor_weights_have_no_lag():
    t, w = ablations.steady_weights(10.0, 12.0, "ac_sealed", 12)
    assert np.isclose(w.sum(), 120 * 12 / 1000 * indoor.f_inf("ac_sealed")) and t.min() > 10.0
    td, wd = indoor.dose_weights(10.0, 12.0, "ac_sealed", 12)
    assert td.min() < 10.0                                                # the dynamic model looks back (warm-up)


def test_effects_on_real_plans():
    from datetime import datetime, timedelta, timezone
    # trips 6 h out: the indoor warm-up before them lies inside the forecast (before its first hour the field is flat)
    out = ablations.run("delhi", PAIRS, pollutants=("pm25",), now=datetime.now(timezone.utc) + timedelta(hours=4))
    e = out["pm25"]
    assert e["correction"]["n"] == 3 and e["correction"]["median_dose_change_pct"] == 0   # no models in tests
    assert e["indoor_dynamic"]["median_dose_change_pct"] > 0                             # the lag changes doses
    assert set(e) == set(ablations.LAYERS)
