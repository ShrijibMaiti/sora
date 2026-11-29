"""Station quality control (sora/data/qc.py): impossible, flat-lined and spiking readings go; nothing is invented."""
import numpy as np
import pandas as pd

from sora.data import qc


def test_qc_drops_bad_values_and_never_fills():
    t = pd.date_range("2026-11-01", periods=48, freq="h", tz="UTC")
    v = 80 + 10 * np.sin(np.arange(48) / 4)
    v[5] = -3            # impossible
    v[10:16] = 77.0      # flat-lined analyser (6 h)
    v[30] = 900          # isolated spike
    v[40] = np.nan       # missing stays missing
    df = pd.DataFrame({"station": "s1", "time": t, "lat": 28.6, "lon": 77.2, "value": v})
    out = qc.clean(pd.concat([df, df.iloc[[20]]]))                          # a duplicate hour is averaged, not doubled
    kept = set(out.time)
    assert t[5] not in kept and t[30] not in kept and t[40] not in kept
    assert not any(t[i] in kept for i in range(10, 16))
    assert t[20] in kept and (out.time.value_counts() == 1).all()
    assert len(out) == 48 - 1 - 6 - 1 - 1
