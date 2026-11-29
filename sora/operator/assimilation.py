"""Carry station information forward with the wind (the test that decides whether the operator earns a place in Sora).

Today Sora corrects the forecast with the network's recent error, decaying it by lead time where it is (field/
recent_bias.py): the correction never moves. Here the same correction, made at issue time from the stations' latest
city-wide error δ, is put into the field around Delhi and the operator moves it: Δ(τ) = rollout(field + δ·W) −
rollout(field), read at each station. Compared at the stations against (a) raw CAMS and (b) the decaying correction
δ·ρ^(τ+lag) with ρ tuned on the validation months; scored on the test months.
"""
import numpy as np
import pandas as pd

from . import train as tr


def city_residuals(stations: pd.DataFrame, min_stations: int = 5) -> pd.Series:
    """Hourly mean log1p error of CAMS at the stations (station table: time, obs_pm25, cams_pm25)."""
    r = np.log1p(stations.obs_pm25) - np.log1p(stations.cams_pm25.clip(lower=0))
    g = pd.DataFrame({"time": stations.time, "r": r}).dropna().groupby("time").r.agg(["mean", "size"])
    return g.loc[g["size"] >= min_stations, "mean"]


def kernel(d: dict, lat0: float, lon0: float, length_km: float = 30.0) -> np.ndarray:
    """Weight 1 at the stations' centre, fading over `length_km` (the network sits in one or two grid cells)."""
    LA, LO = np.meshgrid(d["lats"], d["lons"], indexing="ij")
    dist = np.hypot((LA - lat0) * 111.32, (LO - lon0) * 111.32 * np.cos(np.radians(lat0)))
    return np.exp(-(dist ** 2) / (2 * length_km ** 2))


def at_points(field: np.ndarray, d: dict, lat, lon) -> np.ndarray:
    """Bilinear value of a [ny, nx] field at points."""
    fy, fx = np.interp(lat, d["lats"], np.arange(len(d["lats"]))), np.interp(lon, d["lons"], np.arange(len(d["lons"])))
    y0, x0 = np.minimum(fy.astype(int), len(d["lats"]) - 2), np.minimum(fx.astype(int), len(d["lons"]) - 2)
    wy, wx = fy - y0, fx - x0
    return (field[y0, x0] * (1 - wy) * (1 - wx) + field[y0 + 1, x0] * wy * (1 - wx)
            + field[y0, x0 + 1] * (1 - wy) * wx + field[y0 + 1, x0 + 1] * wy * wx)


def propagation_test(model, norm, d: dict, stations: pd.DataFrame, lag_h: int = 4, every_h: int = 6,
                     leads=(3, 6, 12, 24), rhos=(0.9, 0.95, 0.98, 0.99), device="cpu") -> dict:
    """MAE at the stations by lead, test months: raw CAMS, decaying correction (ρ tuned on val), operator-moved."""
    times = pd.to_datetime(np.asarray(d["times"]), unit="s", utc=True)
    pos = {t: i for i, t in enumerate(times)}
    resid = city_residuals(stations)
    st = stations.dropna(subset=["obs_pm25", "cams_pm25"])
    by_time = {t: g for t, g in st.groupby("time")}
    lat0, lon0 = st.lat.mean(), st.lon.mean()
    W = kernel(d, lat0, lon0)
    end = times.max()
    windows = {"val": (end - pd.Timedelta(days=tr.TEST_DAYS + tr.VAL_DAYS), end - pd.Timedelta(days=tr.TEST_DAYS)),
               "test": (end - pd.Timedelta(days=tr.TEST_DAYS), end)}
    n = max(leads) // tr.STEP_H
    rows = []
    for name, (a, b) in windows.items():
        for t in pd.date_range(a.ceil("6h"), b - pd.Timedelta(hours=max(leads)), freq=f"{every_h}h"):
            known = t - pd.Timedelta(hours=lag_h)
            if t not in pos or known not in resid.index:
                continue
            delta, i0 = float(resid[known]), pos[t]
            base0 = np.log1p(np.clip(d["pm25"][i0], 0, None))
            roll_b = tr.rollout(model, norm, d, i0, n, base0, device)
            roll_p = tr.rollout(model, norm, d, i0, n, base0 + delta * W, device)
            for L in leads:
                g = by_time.get(t + pd.Timedelta(hours=L))
                if g is None:
                    continue
                moved = at_points(roll_p[L // tr.STEP_H - 1] - roll_b[L // tr.STEP_H - 1], d, g.lat.to_numpy(), g.lon.to_numpy())
                rows.append(pd.DataFrame({"window": name, "lead": L, "delta": delta, "obs": g.obs_pm25.to_numpy(),
                                          "cams": g.cams_pm25.to_numpy(), "moved": moved}))
    df = pd.concat(rows, ignore_index=True)
    lc = np.log1p(df.cams.clip(lower=0))
    mae = lambda m, w: float(np.mean(np.abs(m[w] - df.obs[w])))
    val, test = df.window == "val", df.window == "test"
    decay = lambda rho: np.expm1(lc + df.delta * rho ** (df.lead + lag_h))
    rho = min(rhos, key=lambda r: mae(decay(r), val))
    out = {"rho": rho, "station_hours_per_lead": int(test.sum() // max(1, df[test].lead.nunique())), "by_lead": {}}
    for L in leads:
        w = test & (df.lead == L)
        out["by_lead"][f"{L}h"] = {"cams": round(mae(df.cams, w), 2), "decaying_correction": round(mae(decay(rho), w), 2),
                                   "operator_moved": round(mae(np.expm1(lc + df.moved), w), 2)}
    return out
