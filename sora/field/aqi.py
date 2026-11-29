"""India National Air Quality Index (spec §18.5; CPCB NAQI, 2014): a communication layer, never the optimisation
target (ADR-015).

Sub-index per pollutant by linear interpolation between CPCB breakpoints; averaging over 24 h for PM2.5, PM10, NO₂,
SO₂ and the highest 8-hour mean for CO and O₃; the AQI is the highest sub-index and needs at least three pollutants
including PM2.5 or PM10. Days are IST calendar days. The severe band (401–500) runs to the upper concentrations
CPCB's own AQI calculator uses (PM2.5 380, PM10 510, NO₂ 520, O₃ 1028, CO 51, SO₂ 2400); beyond, the index stays 500.

The uncertainty is computed, not guessed: the AQI is evaluated on every joint field sample (uncertainty/ensemble.py,
the same random numbers for every pollutant, so their city-wide errors move together) and the share of samples in
each band is the chance of that category ("70% chance tomorrow is Very poor").
"""
import numpy as np
import pandas as pd

CATEGORIES = ("Good", "Satisfactory", "Moderately polluted", "Poor", "Very poor", "Severe")
INDEX = (0, 50, 100, 200, 300, 400, 500)
# concentration at each index breakpoint (µg/m³; CO mg/m³)
BREAKS = {"pm25": (0, 30, 60, 90, 120, 250, 380), "pm10": (0, 50, 100, 250, 350, 430, 510),
          "no2": (0, 40, 80, 180, 280, 400, 520), "so2": (0, 40, 80, 380, 800, 1600, 2400),
          "o3": (0, 50, 100, 168, 208, 748, 1028), "co": (0, 1, 2, 10, 17, 34, 51)}
EIGHT_HOUR = ("o3", "co")
MIN_POLLUTANTS = 3
MIN_HOURS = 16  # a day needs this many forecast hours (CPCB asks 16 of 24 for a valid daily mean)


def sub_index(p: str, conc) -> np.ndarray:
    """Sub-index for concentrations of pollutant p (any shape), capped at 500."""
    return np.interp(np.clip(np.asarray(conc, float), 0, None), BREAKS[p], INDEX).round()


def category(index) -> np.ndarray:
    """0–5 band of an index (Good … Severe)."""
    return np.searchsorted(np.asarray(INDEX[1:-1]), np.asarray(index, float), side="left").clip(0, 5)


def daily(p: str, hourly: np.ndarray, times) -> tuple[pd.DatetimeIndex, np.ndarray, np.ndarray]:
    """(IST days, averaged concentration (..., D), hours seen per day) for hourly values (..., T)."""
    t = pd.DatetimeIndex(pd.to_datetime(times, utc=True)).tz_convert("Asia/Kolkata")
    days = t.normalize().tz_localize(None)
    uniq = days.unique()
    out, hours = [], []
    for d in uniq:
        m = np.asarray(days == d)
        x = hourly[..., m]
        hours.append(int(m.sum()))
        if p in EIGHT_HOUR:  # highest 8-hour running mean that day (fewer hours: the mean of what there is)
            w = min(8, x.shape[-1])
            c = np.cumsum(np.concatenate([np.zeros(x.shape[:-1] + (1,)), x], -1), -1)
            out.append(((c[..., w:] - c[..., :-w]) / w).max(-1))
        else:
            out.append(x.mean(-1))
    return uniq, np.stack(out, -1), np.array(hours)


def forecast(fields: dict, n: int = 128) -> list[dict]:
    """City NAQI per IST day of the forecast: median index, dominant pollutant, sub-indices, chance of each band.
    fields: {pollutant: contract Field} as forecast.build returns them."""
    from ..uncertainty import ensemble
    have = [p for p in BREAKS if p in fields]
    if len(have) < MIN_POLLUTANTS or not ({"pm25", "pm10"} & set(have)):
        return []
    times = fields[have[0]]["times"]
    subs, med_subs, hours, days = {}, {}, None, None
    for p in have:
        f = fields[p]
        C = ensemble.get(f, n=n)["C"]                                   # (S, T, ny, nx), same seed for every pollutant
        city = C.mean((2, 3))                                           # (S, T) city mean per sample
        days, avg, hours = daily(p, city, times)                       # (S, D)
        subs[p] = sub_index(p, avg)
        _, avg_med, _ = daily(p, np.asarray(f["median"], float).mean((1, 2)), times)
        med_subs[p] = sub_index(p, avg_med)
    S = np.stack([subs[p] for p in have])                               # (P, S, D)
    aqi_s = S.max(0)                                                    # (S, D)
    M = np.stack([med_subs[p] for p in have])                           # (P, D)
    out = []
    for j, d in enumerate(days):
        if hours[j] < MIN_HOURS:
            continue
        cats = category(aqi_s[:, j])
        probs = {CATEGORIES[k]: round(float(np.mean(cats == k)), 2) for k in range(6) if np.mean(cats == k) > 0}
        idx = int(M[:, j].max())
        out.append({"date": d.strftime("%Y-%m-%d"), "aqi": idx, "category": CATEGORIES[int(category(idx))],
                    "dominant": have[int(M[:, j].argmax())], "sub_index": {p: int(M[i, j]) for i, p in enumerate(have)},
                    "probabilities": probs, "hours": int(hours[j])})
    return out
