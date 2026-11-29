"""Conformal ranges, coverage/CRPS, reliability (sora/uncertainty) and the calibration study (sora/eval)."""
import numpy as np
import pytest

from sora.uncertainty import calibration, conformal, coverage


def test_conformal_quantiles_cover_ninety_percent():
    rng = np.random.default_rng(0)
    resid = rng.normal(0, 0.3, 20000)
    q = conformal.quantiles(resid)
    assert q[0] == pytest.approx(-0.49, abs=0.02) and q[1] == pytest.approx(0.49, abs=0.02)
    pred = np.full(5000, 100.0)
    obs = np.expm1(np.log1p(pred) + rng.normal(0, 0.3, 5000))
    lo, hi = conformal.band(pred, q)
    assert coverage.coverage(obs, lo, hi)["coverage"] == pytest.approx(0.9, abs=0.02)
    g = conformal.by_group(np.r_[resid[:100], resid[100:200] * 3], np.r_[np.zeros(100), np.ones(100)])
    assert g[1.0][1] > g[0.0][1]                                          # wider where errors are larger


def test_crps_and_reliability_on_known_cases():
    assert coverage.crps_samples([3.0], [[5.0]]) == pytest.approx(2.0)    # one member: plain absolute error
    rng = np.random.default_rng(1)
    obs = rng.normal(size=4000)
    sharp, vague = rng.normal(size=(4000, 64)), rng.normal(0, 3, size=(4000, 64))
    assert coverage.crps_samples(obs, sharp) < coverage.crps_samples(obs, vague)
    p = rng.uniform(size=20000)
    honest, overconfident = rng.uniform(size=20000) < p, rng.uniform(size=20000) < 0.5
    assert calibration.ece(p, honest) < 0.02 < calibration.ece(p, overconfident)
    assert calibration.brier(p, honest) < calibration.brier(p, overconfident)
    rows = calibration.reliability(p, honest)
    assert len(rows) == 10 and all(abs(r["stated"] - r["observed"]) < 0.05 for r in rows)


def test_calibration_study_runs_on_a_known_network():
    from test_eval import table
    from sora.eval import benchmark, calibration_study as cs, panel as P
    from sora.field import train_correction as tc
    df = table(days=420)
    pn = P.build(df, "pm25")
    sp, tm = benchmark.split_times(pn, df)
    tc_trees, tc.MAX_TREES = tc.MAX_TREES, 60
    try:
        model = benchmark.sora_variants(df, pn, {"recent_bias": {"model": {"use": True, "half_life_h": 12, "rho": 0.98}}}, sp)[3]
    finally:
        tc.MAX_TREES = tc_trees
    qbl = cs.fit_by_lead(model, pn, tm["cal"])
    cov = cs.field_coverage(model, pn, tm["test"], (-0.3, 0.3), qbl)
    assert 0.75 < cov["1h"]["per_lead_range"]["coverage"] <= 1.0           # re-fitted per lead: near 90% out of sample
    out = cs.dose_and_pairs(model, pn, tm["test"], lambda L: cs.q_at(qbl, L), {"share_city": 0.5, "rho_h": 0.9}, every=48)
    assert set(out) == {"dose", "chance_lower"} and out["dose"]["start 1h, 1h"]["n"] > 0
    assert 0 <= out["chance_lower"]["time (now vs 3 h later)"]["brier"] <= 1


def test_sampler_keeps_lopsided_bands_and_local_memory():
    from sora.uncertainty import ensemble
    T = 12
    med = np.full((T, 3, 3), 10.0)
    field = {"city": "t", "pollutant": "pm25", "meta": {"built_at": "x", "error": {"share_city": 0.0, "rho_h": 0.9, "rho_local": 0.5}},
             "median": med, "p05": med * 0.3, "p95": med * 1.5}
    C = ensemble.get(field, n=4000, seed=1)["C"]
    lo, hi = np.quantile(C[:, 0], [0.05, 0.95], 0)
    assert np.allclose(lo, 3.0, rtol=0.08) and np.allclose(hi, 15.0, rtol=0.08)     # both tails as served
    z = np.log(C[:, :, 1, 1] / 10.0)
    r3 = np.corrcoef(z[:, 0], z[:, 3])[0, 1]
    assert 0.0 < r3 < 0.35                                                           # 0.5³: a place's error forgets
