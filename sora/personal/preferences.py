"""How much exposure someone will trade for time (spec §27.3, revealed preference; Wave 3), mirrored on the device
(web/src/lib/twin.ts).

Each time a person acts on a plan option (sets a reminder for it), the options shown are a choice set:
option i lowers the dose by d_i % and adds m_i minutes against their own plan (the plan itself: 0, 0). A logit model

    P(choose i) ∝ exp(β · (d_i − κ · m_i))

with κ = how many percent less exposure one extra minute has to buy. κ gets a grid posterior (log-normal prior around
the planner's default, Bayesian update per choice); the planner then uses the person's κ instead of the default
(routing.plan: `exposure_pct_per_min`).
"""
import numpy as np

BETA = 0.15                                   # logit scale per % (a 10% difference ≈ 82/18 between two options)
GRID = np.geomspace(0.05, 5.0, 61)            # κ, % per minute
DEFAULT = 10 / 15                              # routing default: the whole 15-min detour budget must save > 10%
PRIOR_SD = 1.0                                 # in log κ
MIN_CHOICES = 5                                # before this many, the planner keeps its default


def prior() -> np.ndarray:
    lp = -0.5 * ((np.log(GRID) - np.log(DEFAULT)) / PRIOR_SD) ** 2
    return lp - np.logaddexp.reduce(lp)


def choice_loglik(options: list[tuple[float, float]], chosen: int) -> np.ndarray:
    """log P(chosen | κ) on the grid; options: (dose reduction %, extra minutes) each."""
    d = np.array([o[0] for o in options], float)
    m = np.array([o[1] for o in options], float)
    u = BETA * (d[None, :] - GRID[:, None] * m[None, :])
    return u[:, chosen] - np.logaddexp.reduce(u, axis=1)


def update(logpost: np.ndarray, options, chosen: int) -> np.ndarray:
    lp = logpost + choice_loglik(options, chosen)
    return lp - np.logaddexp.reduce(lp)


def summary(logpost: np.ndarray, n: int) -> dict:
    """Posterior median κ and 80% interval; `use` once there are MIN_CHOICES choices."""
    c = np.cumsum(np.exp(logpost))
    q = lambda x: float(GRID[min(np.searchsorted(c, x), len(GRID) - 1)])
    return {"kappa": round(q(0.5), 3), "lo": round(q(0.1), 3), "hi": round(q(0.9), 3), "n": n, "use": n >= MIN_CHOICES}


def time_weight(kappa: float, max_extra_min: float) -> float:
    """The planner's time weight (routing score) for a person's κ: using the whole detour budget must save
    κ × budget percent. Clamped to a sane range."""
    return float(np.clip(kappa * max(max_extra_min, 1) / 100, 0.02, 0.5))


def simulate(kappa: float, n: int, seed: int = 0) -> tuple[list, list]:
    """Synthetic choices of someone with a true κ, from option sets shaped like the planner's (own plan, lowest
    exposure, balanced, fastest)."""
    rng = np.random.default_rng(seed)
    sets, picks = [], []
    for _ in range(n):
        opts = [(0.0, 0.0), (rng.uniform(10, 40), rng.uniform(4, 15)), (rng.uniform(5, 25), rng.uniform(0, 6)), (rng.uniform(-10, 5), rng.uniform(-8, 0))]
        u = BETA * np.array([d - kappa * m for d, m in opts])
        p = np.exp(u - u.max())
        picks.append(int(rng.choice(4, p=p / p.sum())))
        sets.append(opts)
    return sets, picks


def recovery(kappas=(0.2, 0.67, 2.0), ns=(5, 10, 20, 40), reps: int = 50) -> dict:
    """How well κ is learned from n choices, and how often the learned κ predicts the next choice vs the default."""
    out = {}
    for k in kappas:
        row = {}
        for n in ns:
            errs, hit_l, hit_d = [], 0, 0
            for r in range(reps):
                sets, picks = simulate(k, n + 20, seed=1000 * r + n)
                lp = prior()
                for s, c in zip(sets[:n], picks[:n]):
                    lp = update(lp, s, c)
                est = summary(lp, n)["kappa"]
                errs.append(abs(np.log(est / k)))
                for s, c in zip(sets[n:], picks[n:]):  # predict the next 20 choices
                    best = lambda kk: int(np.argmax([d - kk * m for d, m in s]))
                    hit_l += best(est) == c
                    hit_d += best(DEFAULT) == c
            row[str(n)] = {"median_abs_log_error": round(float(np.median(errs)), 3), "next_choice_hit_learned": round(hit_l / (reps * 20), 3),
                           "next_choice_hit_default": round(hit_d / (reps * 20), 3)}
        out[str(k)] = row
    return out
