"""Emission inversion (spec §16.5; Wave 2): how far the EDGAR inventory is off for Delhi, by sector and season,
judged against what the stations measure.

Forward model: the mixed-layer equation of §14.1 on the regional 0.4° grid with the real ERA5 wind, mixing height
and rain (the same grid as the neural operator, notebook 05):

    C ← advect(C, u) ; diffuse ; C × min(1, h_prev / h)  (entrainment dilution as the layer deepens)
      + S_k · profile_k(hour) / h − C / τ − λ · rain · C

Concentrations are linear in emissions, so one run per sector k gives its footprint X_k(t) at the stations, and

    station mean(t) = b_season + Σ_k α_{k,season} · X_k(t) + ε

with a Gaussian prior α ~ N(1, σ_α²) (the inventory is right on average, ±100%). The posterior α are the corrected
emissions per sector and season (Bayesian linear regression on daily means, which keeps errors closer to
independent). Scored on the newest 91 days: the posterior must predict the station mean better than the prior.

Caveats (stated in the report): 44 km cells dilute a city's own emissions (α > 1 absorbs some of that), and sectors
that share the same cells and hours (road vs residential) are hard to tell apart; their posterior correlation is
reported, not hidden.
"""
import numpy as np
import pandas as pd

from ..sim import rline
from ..sim.toy_mixed_layer import advect, diffuse

LIFETIME_H = 96.0          # PM2.5 lifetime against dry deposition and export
WASHOUT = 0.15             # per mm of rain per hour
DIFFUSION = 0.05           # cells² per hour
H_MIN = 50.0               # m, floor on the mixing height
SIGMA_ALPHA = 1.0
TEST_DAYS = 91
SEASONS = {"winter": (12, 1, 2), "pre-monsoon": (3, 4, 5), "monsoon": (6, 7, 8, 9), "post-monsoon": (10, 11)}
_flat = np.ones(24)
_res = np.array([0.5, 0.4, 0.4, 0.4, 0.6, 1.2, 1.8, 2.0, 1.6, 1.0, 0.7, 0.6,
                 0.6, 0.6, 0.6, 0.7, 0.9, 1.4, 2.0, 2.0, 1.6, 1.1, 0.8, 0.6])   # cooking and heating, morning/evening
_fire = np.array([0.2] * 10 + [0.8, 1.6, 2.6, 3.0, 2.8, 2.2, 1.4, 0.8] + [0.3] * 6)  # satellite fire counts peak ~14 h
PROFILES = {"road transport": rline.TRAFFIC, "residential": _res, "power and industry": _flat, "crop burning": _fire,
            "other": _flat}


def season_of(months) -> np.ndarray:
    lut = {m: s for s, ms in SEASONS.items() for m in ms}
    return np.array([lut[int(m)] for m in months])


def forward(grid: dict, S: np.ndarray, profile: np.ndarray) -> np.ndarray:
    """(T, ny, nx) concentration (µg/m³) from emission flux S (ny, nx, µg m⁻² h⁻¹) × IST-hour profile (mean 1),
    domain emissions only (air entering from outside is the regression's background term)."""
    prof = np.asarray(profile, float) / np.mean(profile)
    T = len(grid["times"])
    hours = (((np.asarray(grid["times"]) // 3600) % 24 + 5.5) % 24).astype(int)
    C = np.zeros(S.shape)
    out = np.zeros((T,) + S.shape, np.float32)
    h_prev = np.maximum(grid["blh"][0], H_MIN)
    for t in range(T):
        h = np.maximum(grid["blh"][t], H_MIN)
        C = advect(C, grid["u"][t], grid["v"][t], inflow=0.0)
        C = diffuse(C, DIFFUSION)
        C = C * np.minimum(1.0, h_prev / h)
        C = C + S * prof[hours[t]] / h - C / LIFETIME_H - WASHOUT * grid["rain"][t] * C
        C = np.clip(C, 0, None)
        out[t] = C
        h_prev = h
    return out


def at_points(field: np.ndarray, lats, lons, plat, plon) -> np.ndarray:
    """(T, P) bilinear interpolation of (T, ny, nx) at points."""
    fy = np.interp(plat, lats, np.arange(len(lats)))
    fx = np.interp(plon, lons, np.arange(len(lons)))
    iy, ix = np.minimum(fy.astype(int), len(lats) - 2), np.minimum(fx.astype(int), len(lons) - 2)
    wy, wx = fy - iy, fx - ix
    return (field[:, iy, ix] * (1 - wy) * (1 - wx) + field[:, iy + 1, ix] * wy * (1 - wx)
            + field[:, iy, ix + 1] * (1 - wy) * wx + field[:, iy + 1, ix + 1] * wy * wx)


def design(footprints: dict, seasons: np.ndarray) -> tuple[np.ndarray, list]:
    """Columns: per season an intercept, then per (sector, season) the footprint (zero outside its season)."""
    cols, names = [], []
    for s in SEASONS:
        cols.append((seasons == s).astype(float)), names.append(("background", s))
    for k, x in footprints.items():
        for s in SEASONS:
            cols.append(np.where(seasons == s, x, 0.0)), names.append((k, s))
    return np.stack(cols, 1), names


def posterior(X, y, names, sigma_alpha: float = SIGMA_ALPHA, iters: int = 3) -> tuple[np.ndarray, np.ndarray, float]:
    """Bayesian linear regression with emission scalings ~ N(1, σ_α²) kept ≥ 0 (an emission can't be negative),
    background flat; the MAP by bounded least squares, the spread from the curvature; noise σ re-estimated."""
    from scipy.optimize import lsq_linear
    is_alpha = np.array([n[0] != "background" for n in names])
    prior_mean = np.where(is_alpha, 1.0, 0.0)
    prec = np.where(is_alpha, 1 / sigma_alpha ** 2, 0.0)
    lo = np.where(is_alpha, 0.0, -np.inf)
    sigma = float(np.std(y))
    for _ in range(iters):
        A = np.r_[X / sigma, np.diag(np.sqrt(prec))[is_alpha]]
        b = np.r_[y / sigma, (np.sqrt(prec) * prior_mean)[is_alpha]]
        mean = lsq_linear(A, b, bounds=(lo, np.full(len(lo), np.inf))).x
        sigma = float(np.sqrt(np.mean((y - X @ mean) ** 2)))
    cov = np.linalg.inv(X.T @ X / sigma ** 2 + np.diag(prec + 1e-8))
    return mean, cov, sigma


def run(grid: dict, inventory: dict, station_mean: pd.Series, plat, plon) -> dict:
    """Footprints at the stations → daily posterior on all but the newest TEST_DAYS → scores on those days."""
    times = pd.to_datetime(np.asarray(grid["times"]), unit="s", utc=True).as_unit("s")
    station_mean = station_mean.set_axis(pd.DatetimeIndex(station_mean.index).tz_convert("UTC").as_unit("s"))  # same units, or the join fails
    hourly = {k: at_points(forward(grid, S, PROFILES[k]), grid["lats"], grid["lons"], plat, plon).mean(1)
              for k, S in inventory.items()}
    df = pd.DataFrame(hourly, index=times).join(station_mean.rename("obs"), how="inner").dropna()
    day = df.resample("D").mean().dropna()
    seasons = season_of(day.index.month)
    X, names = design({k: day[k].to_numpy() for k in inventory}, seasons)
    y = day.obs.to_numpy()
    test = np.asarray(day.index >= day.index.max() - pd.Timedelta(days=TEST_DAYS))
    mean, cov, sigma = posterior(X[~test], y[~test], names)
    is_alpha = np.array([n[0] != "background" for n in names])
    prior = mean.copy()
    prior[is_alpha] = 1.0
    bg_only = np.linalg.lstsq(X[~test][:, ~is_alpha], y[~test], rcond=None)[0]
    # prior run: background re-fitted with every scaling held at 1
    prior[~is_alpha] = np.linalg.lstsq(X[~test][:, ~is_alpha], y[~test] - X[~test][:, is_alpha].sum(1), rcond=None)[0]
    mae = lambda pred: round(float(np.mean(np.abs(pred[test] - y[test]))), 2)
    sd = np.sqrt(np.diag(cov))
    corr = cov / np.outer(sd, sd)
    alpha = {}
    for i, (k, s) in enumerate(names):
        if k != "background":
            alpha.setdefault(k, {})[s] = {"scale": round(float(mean[i]), 3), "sd": round(float(sd[i]), 3)}
    pairs = [(names[i], names[j], corr[i, j]) for i in range(len(names)) for j in range(i + 1, len(names))
             if is_alpha[i] and is_alpha[j] and names[i][1] == names[j][1]]
    worst = sorted(pairs, key=lambda p: p[2])[:3]
    return {"alpha": alpha, "background_ug_m3": {s: round(float(mean[i]), 2) for i, (k, s) in enumerate(names) if k == "background"},
            "noise_sd_daily": round(sigma, 2), "days": {"fit": int((~test).sum()), "test": int(test.sum())},
            "test_mae_daily_station_mean": {"background only": mae(X[:, ~is_alpha] @ bg_only), "EDGAR prior": mae(X @ prior),
                                            "posterior": mae(X @ mean)},
            "hardest_to_separate": [{"a": f"{a[0]}, {a[1]}", "b": f"{b[0]}, {b[1]}", "posterior_corr": round(float(c), 2)} for a, b, c in worst],
            "footprint_mean_ug_m3": {k: round(float(day[k].mean()), 2) for k in inventory}}


def save(path, grid: dict, inventory: dict, report: dict):
    """models/{city}/emissions_posterior.json: the prior maps (µg m⁻² h⁻¹), the scalings by sector and season
    (posterior map = scale × prior), and the scores; read by event attribution and the physics-informed operator."""
    import json
    out = {"grid": {"lats": np.round(grid["lats"], 4).tolist(), "lons": np.round(grid["lons"], 4).tolist()},
           "prior_flux_ug_m2_h": {k: np.round(v, 2).tolist() for k, v in inventory.items()},
           "source": "EDGAR v8.1 PM2.5 2022 (JRC), regridded; scalings fitted to CPCB/OpenAQ station means", **report}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(out, indent=1), encoding="utf-8")
