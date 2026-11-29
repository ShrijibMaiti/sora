"""Training and evaluation of the regional operator (notebook 05).

Data: hourly fields [T, ny, nx] (sora/operator/data.py for real CAMS + ERA5, sora/sim/toy_mixed_layer.py for
synthetic). A sample is one STEP_H transition; the target is the change in log1p concentration. Split by time:
the newest TEST_DAYS for reporting, VAL_DAYS before them for early stopping, the rest for training.
Evaluation rolls the operator forward up to 72 h from each issue time, with the weather of each step given (as the
live forecast would give it), against the true field and simple persistence.
"""
import math
import time

import numpy as np
import torch

from .fno import FNO2d

STEP_H = 3
TEST_DAYS, VAL_DAYS = 91, 61
LEADS_H = (3, 6, 12, 24, 48, 72)


def inputs(d: dict, i: int, step: int = STEP_H) -> np.ndarray:
    """(10, ny, nx) raw inputs for the transition from hour index i to i + step."""
    j = i + step
    hour = (int(d["times"][i]) // 3600) % 24
    ny, nx = d["pm25"].shape[1:]
    full = lambda x: np.full((ny, nx), x, np.float32)
    return np.stack([
        np.log1p(np.clip(d["pm25"][i], 0, None)), d["u"][i], d["v"][i], d["u"][j], d["v"][j],
        np.log(np.clip(d["blh"][i], 20, None)), np.log(np.clip(d["blh"][j], 20, None)),
        d["rain"][i + 1: j + 1].sum(0), full(math.sin(2 * math.pi * hour / 24)), full(math.cos(2 * math.pi * hour / 24)),
    ]).astype(np.float32)


def samples(d: dict, step: int = STEP_H, every: int = 1):
    """X (N, 10, ny, nx), Y (N, 1, ny, nx) = Δ log1p C over the step, idx (N) start hours; gaps and NaNs skipped."""
    t = np.asarray(d["times"])
    ok_time = np.r_[np.diff(t) == 3600, False]
    idx, X, Y = [], [], []
    for i in range(0, len(t) - step, every):
        if not ok_time[i: i + step].all():
            continue
        x = inputs(d, i, step)
        y = np.log1p(np.clip(d["pm25"][i + step], 0, None)) - x[0]
        if np.isfinite(x).all() and np.isfinite(y).all():
            idx.append(i), X.append(x), Y.append(y[None])
    return np.stack(X), np.stack(Y), np.array(idx)


def split(d: dict, idx: np.ndarray) -> dict:
    """Boolean masks over samples: train / val / test by time (newest = test)."""
    t = np.asarray(d["times"])[idx]
    end = t.max()
    te = t >= end - TEST_DAYS * 86400
    va = (t >= end - (TEST_DAYS + VAL_DAYS) * 86400) & ~te
    return {"train": ~(te | va), "val": va, "test": te}


class Norm:
    def __init__(self, X, Y):
        self.xm, self.xs = X.mean((0, 2, 3), keepdims=True), X.std((0, 2, 3), keepdims=True) + 1e-6
        self.ys = float(Y.std()) + 1e-6

    def x(self, X):
        return (X - self.xm[0] if X.ndim == 3 else X - self.xm) / (self.xs[0] if X.ndim == 3 else self.xs)

    def to_dict(self):
        return {"x_mean": self.xm.ravel().tolist(), "x_std": self.xs.ravel().tolist(), "y_std": self.ys}


def fit(X, Y, masks, device="cpu", epochs=120, lr=2e-3, batch=64, patience=15, seed=0, init_state=None,
        physics=None, lam_phys=0.1, lam_src=0.01, ramp=0.3, **model_kw):
    """Train on masks['train'], early-stop on masks['val'] (MSE on the normalised change); `init_state` starts
    from earlier weights (e.g. the synthetic model's).

    physics: a physics/pde.Residual: its squared PDE residual (scaled by the data's typical rate of change) and its
    emission-prior penalty join the loss, weight ramped up over the first `ramp` of the epochs (data first, then
    physics: the usual PINO curriculum); its coefficients are learned with the operator. Early stopping still
    watches the data loss only, so the two variants are chosen the same way."""
    torch.manual_seed(seed)
    norm = Norm(X[masks["train"]], Y[masks["train"]])
    Xt = torch.tensor(norm.x(X), dtype=torch.float32)
    Yt = torch.tensor(Y / norm.ys, dtype=torch.float32)
    Xr = torch.tensor(X, dtype=torch.float32)
    tr, va = np.flatnonzero(masks["train"]), np.flatnonzero(masks["val"])
    model = FNO2d(**model_kw).to(device)
    if init_state is not None:
        model.load_state_dict(init_state)
    params = list(model.parameters())
    if physics is not None:
        physics = physics.to(device)
        params += list(physics.parameters())
        rate = np.expm1(X[masks["train"], 0] + Y[masks["train"], 0]) - np.expm1(X[masks["train"], 0])
        phys_scale = float(np.std(rate) / STEP_H) + 1e-6
    opt = torch.optim.AdamW(params, lr=lr, weight_decay=1e-4)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, epochs)
    best, best_state, wait, hist, t0 = math.inf, None, 0, [], time.time()
    for ep in range(epochs):
        model.train()
        for b in np.array_split(np.random.default_rng(seed + ep).permutation(tr), max(1, len(tr) // batch)):
            xb, yb = Xt[b].to(device), Yt[b].to(device)
            opt.zero_grad()
            out = model(xb)
            loss = ((out - yb) ** 2).mean()
            if physics is not None:
                w = min(1.0, 0.25 + ep / max(1.0, ramp * epochs))  # never zero: a run that stops early still saw physics
                res, pen = physics(Xr[b].to(device), out * norm.ys)
                loss = loss + w * (lam_phys * torch.mean((res / phys_scale) ** 2) + lam_src * pen)
            loss.backward()
            opt.step()
        sched.step()
        model.eval()
        with torch.no_grad():
            vl = float(np.mean([((model(Xt[b].to(device)) - Yt[b].to(device)) ** 2).mean().item()
                                for b in np.array_split(va, max(1, len(va) // 256))]))
        hist.append(vl)
        if vl < best - 1e-5:
            best, best_state, wait = vl, {k: v.detach().clone() for k, v in model.state_dict().items()}, 0
        else:
            wait += 1
            if wait >= patience:
                break
    model.load_state_dict(best_state)
    info = {"epochs": len(hist), "best_val_mse": round(best, 5), "seconds": round(time.time() - t0)}
    if physics is not None:
        info["physics"] = {k: round(v, 4) for k, v in physics.coefficients().items()}
    return model.eval(), norm, info


@torch.no_grad()
def physics_residual(model, norm, X, mask, physics, device="cpu") -> float:
    """RMS PDE residual (µg m⁻³ h⁻¹) of the model's steps on the masked samples, with the given coefficients."""
    idx = np.flatnonzero(mask)
    out = []
    for b in np.array_split(idx, max(1, len(idx) // 256)):
        dy = model(torch.tensor(norm.x(X[b]), dtype=torch.float32, device=device)) * norm.ys
        res, _ = physics(torch.tensor(X[b], dtype=torch.float32, device=device), dy)
        out.append(float(torch.mean(res ** 2)))
    return float(np.sqrt(np.mean(out)))


@torch.no_grad()
def rollout(model, norm, d: dict, i0: int, n_steps: int, logc0: np.ndarray | None = None, device="cpu") -> np.ndarray:
    """(n_steps, ny, nx) predicted log1p concentration at i0 + k·STEP_H, k = 1..n_steps, from log1p field `logc0`
    (default: the true field at i0), with the true weather of each step."""
    logc = np.log1p(np.clip(d["pm25"][i0], 0, None)) if logc0 is None else logc0
    out = []
    for k in range(n_steps):
        i = i0 + k * STEP_H
        x = inputs(d, i)
        x[0] = logc
        dy = model(torch.tensor(norm.x(x)[None], dtype=torch.float32, device=device))[0, 0].cpu().numpy() * norm.ys
        logc = logc + dy
        out.append(logc)
    return np.stack(out)


def evaluate(model, norm, d: dict, issues, device="cpu") -> dict:
    """MAE (µg/m³, all cells) by lead for the operator and persistence, against the true field."""
    n = max(LEADS_H) // STEP_H
    res = {L: {"operator": [], "persistence": []} for L in LEADS_H}
    T = len(d["times"])
    for i0 in issues:
        if i0 + n * STEP_H >= T:
            continue
        roll = np.expm1(rollout(model, norm, d, int(i0), n, device=device))
        for L in LEADS_H:
            truth = d["pm25"][i0 + L]
            res[L]["operator"].append(np.abs(roll[L // STEP_H - 1] - truth).mean())
            res[L]["persistence"].append(np.abs(d["pm25"][i0] - truth).mean())
    return {f"{L}h": {k: round(float(np.mean(v)), 3) for k, v in r.items()} for L, r in res.items() if r["operator"]}


def pino_ablation(d: dict, s_prior: np.ndarray, device="cpu", fracs=(1.0, 0.25), log=print, **fit_kw) -> dict:
    """Ablation A2 (spec §16.7): the operator trained with and without the PDE residual (physics/pde.py), on all
    training months and on only the newest quarter of them (short records are where physics should help most).
    Scores on the test months: rollout MAE by lead (and persistence), and the RMS PDE residual of each model's
    steps under the physics-informed run's learned coefficients."""
    from ..physics.pde import Residual
    X, Y, idx = samples(d)
    masks = split(d, idx)
    issues = idx[masks["test"]][::8]
    out = {}
    for frac in fracs:
        tr = masks["train"].copy()
        if frac < 1:
            ti = np.flatnonzero(tr)
            tr = np.zeros_like(tr)
            tr[ti[int(len(ti) * (1 - frac)):]] = True
        m = {**masks, "train": tr}
        phys = Residual(s_prior)
        mp, n_p, ip = fit(X, Y, m, device, physics=phys, **fit_kw)
        md, n_d, i_d = fit(X, Y, m, device, **fit_kw)
        row = {"train_samples": int(tr.sum())}
        for name, (mod, nrm, info) in (("data only", (md, n_d, i_d)), ("physics-informed", (mp, n_p, ip))):
            row[name] = {"rollout_mae": evaluate(mod, nrm, d, issues, device),
                         "pde_residual_rms": round(physics_residual(mod, nrm, X, masks["test"], phys, device), 3), "trained": info}
        key = f"{round(100 * frac)}% of training months"
        out[key] = row
        log(key, {k: (row[k]["rollout_mae"].get("24h"), row[k]["pde_residual_rms"]) for k in ("data only", "physics-informed")})
    return out
