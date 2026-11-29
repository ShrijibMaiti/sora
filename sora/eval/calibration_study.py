"""Calibration at every level (spec §19.6), at the stations, on the test months:

(a) map ranges: does the served 90% range hold, lead by lead? (and the same ranges re-fitted per lead on the cal
    months, the candidate fix);
(b) dose ranges: a person outdoors at a station for W hours; the production sampler (uncertainty/ensemble.py) turns
    the served field into dose samples; does the 90% dose range hold, and what is the CRPS?
(c) "chance it's lower": pairs of exposures (now vs 3 h later at one station; one station vs another in the same
    window); P(A < B) from the sampler's paired samples against what was measured.
"""
import numpy as np

from ..field.forecast import SIGMA_PER_H
from ..uncertainty import calibration, conformal, coverage, ensemble, gp_sampler
from .panel import LEADS, Panel, issue_positions, targets

HOURS = 32  # sampled hours after issue: dose windows up to 24 + 8 h
NEAR_KM = 6


def grow(lead) -> np.ndarray:
    """The forecast's widening of ranges past 24 h (field/forecast.py)."""
    return 1.645 * SIGMA_PER_H * np.maximum(0, np.asarray(lead, float) - 24)


def q_at(q_by_lead: dict, lead: float) -> tuple[float, float]:
    """(q05, q95) at any lead, interpolated between the fitted leads (flat beyond them)."""
    ks = sorted(q_by_lead)
    return tuple(float(np.interp(lead, ks, [q_by_lead[k][i] for k in ks])) for i in (0, 1))


def fit_by_lead(model, panel: Panel, cal_times) -> dict:
    """Mondrian conformal per lead on the cal months for a served variant."""
    issues = issue_positions(panel, cal_times, every=3)
    out = {}
    for L in LEADS:
        pred, obs = model.predict_lead(panel, issues, L), targets(panel, issues, L)
        out[L] = conformal.quantiles(np.log1p(obs) - np.log1p(np.clip(pred, 0, None)))
    return out


def field_coverage(model, panel: Panel, test_times, q_meta, q_by_lead) -> dict:
    """{lead: {"meta_range": coverage, "per_lead_range": coverage}} of 90% ranges at the stations."""
    issues = issue_positions(panel, test_times)
    out = {}
    for L in LEADS:
        pred, obs = model.predict_lead(panel, issues, L), targets(panel, issues, L)
        g = float(grow(L))
        lo_m, hi_m = conformal.band(pred, (q_meta[0] - g, q_meta[1] + g))
        lo_l, hi_l = conformal.band(pred, q_by_lead[L])
        out[f"{L}h"] = {"meta_range": coverage.coverage(obs, lo_m, hi_m), "per_lead_range": coverage.coverage(obs, lo_l, hi_l)}
    return out


def samples_at(model, panel: Panel, i: int, q_fn, err: dict, n: int = 128, seed: int = 0):
    """(n, HOURS, S) production-sampler draws of the served field after issue i (all stations as cells)."""
    leads = np.arange(1, HOURS + 1)
    med = np.clip(np.stack([model.predict_lead(panel, [i], int(L))[0] for L in leads]), 0.1, None)   # (HOURS, S)
    med = np.where(np.isfinite(med), med, np.nanmedian(med))
    q = np.array([q_fn(L) for L in leads]) + np.c_[-grow(leads), grow(leads)]
    band = lambda j: np.expm1(np.log1p(med) + q[:, j, None])[:, :, None]          # as field/forecast.py serves it
    field = {"city": "eval", "pollutant": panel.pollutant, "meta": {"built_at": f"eval-{i}-{seed}-{hash(str(err))}", "error": err},
             "median": med[:, :, None], "p05": band(0), "p95": band(1), "cells": (panel.lat, panel.lon)}
    return ensemble.get(field, n=n, seed=seed)["C"][..., 0]


def dose_and_pairs(model, panel: Panel, test_times, q_fn, err: dict, every: int = 6, starts=(1, 6, 24), windows=(1, 3, 8),
                   pairs_per_issue: int = 20, seed: int = 0) -> dict:
    issues = issue_positions(panel, test_times, every=every)
    issues = issues[issues + HOURS < panel.T]
    rng = np.random.default_rng(seed)
    dose = {f"start {a}h, {w}h": {"obs": [], "lo": [], "hi": [], "samples": []} for a in starts for w in windows}
    pairs = {"time (now vs 3 h later)": ([], []), "place (one station vs another)": ([], []),
             f"place, under {NEAR_KM} km apart": ([], []), f"place, {NEAR_KM} km or more apart": ([], [])}
    D = gp_sampler.km(panel.lat, panel.lon)
    for i in issues:
        C = samples_at(model, panel, int(i), q_fn, err, seed=int(i))
        obs = np.stack([panel.obs[i + L] for L in range(1, HOURS + 1)])                  # (HOURS, S)
        for a in starts:
            for w in windows:
                hrs = slice(a - 1, a - 1 + w)
                true = obs[hrs].sum(0)
                ok = np.isfinite(obs[hrs]).all(0)
                d = C[:, hrs].sum(1)                                                      # (n, S)
                lo, hi = np.quantile(d, [0.05, 0.95], 0)
                r = dose[f"start {a}h, {w}h"]
                r["obs"].append(true[ok]), r["lo"].append(lo[ok]), r["hi"].append(hi[ok]), r["samples"].append(d[:, ok].T)
        A, B = C[:, 0:2].sum(1), C[:, 3:5].sum(1)                                          # 1–2 h vs 4–5 h ahead
        tA, tB = obs[0:2].sum(0), obs[3:5].sum(0)
        ok = np.isfinite(tA) & np.isfinite(tB)
        pairs["time (now vs 3 h later)"][0].append((A < B).mean(0)[ok])
        pairs["time (now vs 3 h later)"][1].append((tA < tB)[ok])
        have = np.flatnonzero(np.isfinite(tA))
        for _ in range(min(pairs_per_issue, len(have) // 2)):
            s1, s2 = rng.choice(have, 2, replace=False)
            for k in ("place (one station vs another)", f"place, under {NEAR_KM} km apart" if D[s1, s2] < NEAR_KM else f"place, {NEAR_KM} km or more apart"):
                pairs[k][0].append([(A[:, s1] < A[:, s2]).mean()])
                pairs[k][1].append([tA[s1] < tA[s2]])
    out = {"dose": {}, "chance_lower": {}}
    for k, r in dose.items():
        o, lo, hi = (np.concatenate(r[x]) for x in ("obs", "lo", "hi"))
        out["dose"][k] = {**coverage.coverage(o, lo, hi), "crps": round(coverage.crps_samples(o, np.concatenate(r["samples"])), 2)}
    for k, (p, y) in pairs.items():
        if not p:
            continue
        p, y = np.concatenate(p).astype(float), np.concatenate(y).astype(float)
        conf = (p >= 0.7) | (p <= 0.3)
        right = np.where(p >= 0.5, y, 1 - y)
        out["chance_lower"][k] = {"n": int(len(p)), "brier": round(calibration.brier(p, y), 4), "ece": round(calibration.ece(p, y), 4),
                                  "confident_share": round(float(conf.mean()), 3),
                                  "confident_right": round(float(right[conf].mean()), 3) if conf.any() else None,
                                  "reliability": calibration.reliability(p, y)}
    return out
