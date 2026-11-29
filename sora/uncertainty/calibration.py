"""Are stated probabilities honest? Reliability, Brier score and expected calibration error (spec §19.6, §31.5):
when Sora says "80% chance it's lower", it should be lower about 80% of the time."""
import numpy as np

BINS = np.linspace(0, 1, 11)


def reliability(p, outcome, bins=BINS) -> list[dict]:
    """Per probability bin: mean stated probability, observed frequency, count."""
    p, y = np.asarray(p, float), np.asarray(outcome, float)
    ok = np.isfinite(p) & np.isfinite(y)
    p, y = p[ok], y[ok]
    idx = np.clip(np.digitize(p, bins) - 1, 0, len(bins) - 2)
    return [{"bin": f"{bins[k]:.1f}-{bins[k + 1]:.1f}", "stated": round(float(p[idx == k].mean()), 3),
             "observed": round(float(y[idx == k].mean()), 3), "n": int((idx == k).sum())}
            for k in range(len(bins) - 1) if (idx == k).any()]


def brier(p, outcome) -> float:
    p, y = np.asarray(p, float), np.asarray(outcome, float)
    ok = np.isfinite(p) & np.isfinite(y)
    return float(np.mean((p[ok] - y[ok]) ** 2))


def ece(p, outcome, bins=BINS) -> float:
    """Expected calibration error: count-weighted |stated − observed| over bins."""
    rows = reliability(p, outcome, bins)
    n = sum(r["n"] for r in rows)
    return float(sum(r["n"] * abs(r["stated"] - r["observed"]) for r in rows) / max(n, 1))
