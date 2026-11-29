"""Measure OpenAQ's real units per station and pollutant against the CPCB files, written to sora/data/openaq_units.csv.

OpenAQ's labels are unreliable for Indian gases (CPCB CO in mg/m³ labelled µg/m³; µg/m³ values labelled ppb), so the
factor is measured on hours both sources cover: the median of CPCB / OpenAQ-raw, snapped to the nearest plausible
conversion (1, ×1000, ÷1000, ppb→µg/m³, ...). Further than 1.5× from every candidate: no factor (data dropped).

    $env:OPENAQ_API_KEY = "..."
    python scripts/openaq_units.py delhi data_cache/training/delhi_hourly.parquet 2025-12-01 2025-12-31
"""
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sora.data import openaq, training  # noqa: E402

TOL = np.log(1.5)


def candidates(p: str) -> dict:
    m = openaq.PARAMS[p][1]
    c = {"same": 1.0, "÷1000": 1e-3, "×1000": 1e3}
    if m:
        k = m / 24.45  # ppb → µg/m³
        c |= {"ppb→µg/m³": k, "ppm→µg/m³": 1000 * k, "µg/m³→ppb": 1 / k}
        if p == "co":  # Sora keeps CO in mg/m³
            c |= {"ppb→mg/m³": k / 1000, "ppm→mg/m³": k}
    return c


def main(city, cpcb_path, start, end):
    st = training.stations(city)
    cpcb = pd.read_parquet(cpcb_path)
    raw = openaq.fetch_hours(st.openaq_id.tolist(), pd.Timestamp(start, tz="UTC"), pd.Timestamp(end, tz="UTC") + pd.Timedelta(days=1))
    raw = raw.join(st.set_index("openaq_id")[["station_id"]], on="openaq_id")
    rows = []
    for (oid, p), g in raw.groupby(["openaq_id", "pollutant"]):
        sid = g.station_id.iloc[0]
        ref = cpcb[cpcb.station == sid][["time", f"obs_{p}"]].dropna()
        both = g.merge(ref, on="time")
        both = both[(both.raw > 0) & (both[f"obs_{p}"] > 0)]
        row = {"openaq_id": oid, "station_id": sid, "pollutant": p, "units_label": g.units.iloc[0], "hours": len(both)}
        if len(both) >= 48:
            r = float(np.median(both[f"obs_{p}"] / both.raw))
            name, c = min(candidates(p).items(), key=lambda kv: abs(np.log(r / kv[1])))
            ok = abs(np.log(r / c)) < TOL
            row |= {"ratio": round(r, 4), "conversion": name if ok else "unknown", "factor": c if ok else np.nan}
        rows.append(row)
    new = pd.DataFrame(rows)
    old = pd.read_csv(openaq.UNITS_TABLE) if openaq.UNITS_TABLE.exists() else pd.DataFrame()
    keep = old[~old.openaq_id.isin(new.openaq_id)] if len(old) else old
    out = pd.concat([keep, new], ignore_index=True).sort_values(["pollutant", "station_id"])
    out.to_csv(openaq.UNITS_TABLE, index=False)
    print(out.groupby(["pollutant", "units_label", "conversion"], dropna=False).size().to_string())


if __name__ == "__main__":
    main(*sys.argv[1:5])
