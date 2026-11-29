"""The station forecasting task every model is judged on (spec §35.1): at issue hour t, forecast each station's
reading at t + lead for LEADS, knowing only what is known at t:

- station readings up to t − LAG_H (they reach OpenAQ ~4 h late, measured Nov 2026);
- the CAMS forecast and the weather (forecast) for the target hour.

A Panel holds one pollutant as hourly time × station matrices; models predict log1p concentrations.
"""
from dataclasses import dataclass

import numpy as np
import pandas as pd

LEADS = (1, 3, 6, 12, 24, 48, 72)
LAG_H = 4
OBS_LAGS = (0, 1, 2, 3, 6, 12, 23)  # hours before t − LAG_H
MET = ("u", "v", "wind_speed", "log_blh", "temperature", "humidity", "rain")


@dataclass
class Panel:
    pollutant: str
    times: pd.DatetimeIndex   # hourly, UTC, no gaps
    stations: np.ndarray
    lat: np.ndarray
    lon: np.ndarray
    obs: np.ndarray           # (T, S) µg/m³ (CO mg/m³), NaN where missing
    cams: np.ndarray          # (T, S)
    met: dict                 # name → (T, S)

    @property
    def T(self):
        return len(self.times)

    @property
    def S(self):
        return len(self.stations)

    def log_obs(self):
        return np.log1p(np.clip(self.obs, 0, None))

    def log_cams(self):
        return np.log1p(np.clip(self.cams, 0, None))


def build(df: pd.DataFrame, p: str) -> Panel:
    """From a training table (station, time, lat, lon, obs_*, cams_*, weather columns) for pollutant p."""
    df = df.drop_duplicates(["station", "time"], keep="last")
    times = pd.date_range(df.time.min(), df.time.max(), freq="h")
    st = df.groupby("station")[["lat", "lon"]].first().sort_index()
    piv = lambda col: df.pivot(index="time", columns="station", values=col).reindex(index=times, columns=st.index).to_numpy(np.float32)
    frm, spd = np.radians(piv("wind_direction_10m")), piv("wind_speed_10m")
    met = {"u": -spd * np.sin(frm), "v": -spd * np.cos(frm), "wind_speed": spd,
           "log_blh": np.log(np.clip(piv("boundary_layer_height"), 10, None)), "temperature": piv("temperature_2m"),
           "humidity": piv("relative_humidity_2m"), "rain": piv("precipitation")}
    return Panel(p, times, st.index.to_numpy(), st.lat.to_numpy(), st.lon.to_numpy(), piv(f"obs_{p}"), piv(f"cams_{p}"), met)


def hour_of(panel: Panel, idx) -> np.ndarray:
    """IST hour of day at time positions."""
    return ((panel.times[np.asarray(idx)].hour + 5.5) % 24).to_numpy(float)


def obs_lags(panel: Panel, issues: np.ndarray) -> np.ndarray:
    """(n, S, len(OBS_LAGS)) log readings at t − LAG_H − k (NaN where missing or before the data starts)."""
    lo = panel.log_obs()
    out = np.full((len(issues), panel.S, len(OBS_LAGS)), np.nan, np.float32)
    for j, k in enumerate(OBS_LAGS):
        src = np.asarray(issues) - LAG_H - k
        ok = src >= 0
        out[ok, :, j] = lo[src[ok]]
    return out


def last_reading(panel: Panel, issues: np.ndarray, within_h: int = 24) -> np.ndarray:
    """(n, S) the newest available log reading at or before t − LAG_H (searching back `within_h` hours)."""
    lo = panel.log_obs()
    out = np.full((len(issues), panel.S), np.nan, np.float32)
    for k in range(within_h, -1, -1):  # older first, newer overwrite
        src = np.asarray(issues) - LAG_H - k
        ok = src >= 0
        v = np.where(ok[:, None], lo[np.clip(src, 0, None)], np.nan)
        out = np.where(np.isfinite(v), v, out)
    return out


def target_covariates(panel: Panel, issues: np.ndarray, lead: int) -> np.ndarray:
    """(n, S, C): log CAMS at the target and at issue, target weather, target hour (sin, cos), lead/72."""
    tgt = np.clip(np.asarray(issues) + lead, 0, panel.T - 1)
    lc = panel.log_cams()
    h = hour_of(panel, tgt)
    cols = [lc[tgt], lc[np.asarray(issues)], *[panel.met[m][tgt] for m in MET],
            np.repeat(np.sin(2 * np.pi * h / 24)[:, None], panel.S, 1), np.repeat(np.cos(2 * np.pi * h / 24)[:, None], panel.S, 1),
            np.full((len(issues), panel.S), lead / 72, np.float32)]
    return np.stack(cols, -1).astype(np.float32)


def targets(panel: Panel, issues: np.ndarray, lead: int) -> np.ndarray:
    """(n, S) the reading at t + lead (NaN past the end)."""
    tgt = np.asarray(issues) + lead
    out = np.full((len(issues), panel.S), np.nan, np.float32)
    ok = tgt < panel.T
    out[ok] = panel.obs[tgt[ok]]
    return out


def issue_positions(panel: Panel, split_mask_times, every: int = 1, margin: int = max(LEADS)) -> np.ndarray:
    """Issue hours whose time is in the split (mask over panel.times), with LAG history before and targets after."""
    m = np.asarray(split_mask_times)
    idx = np.flatnonzero(m)
    idx = idx[(idx >= LAG_H + max(OBS_LAGS) + 1) & (idx < panel.T - 1)]
    return idx[::every]
