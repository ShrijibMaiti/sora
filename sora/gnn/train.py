"""Training for the station sequence models (B3 LSTM, B4 station graph network): windows are cut from hourly
time × station arrays batch by batch, so a few years of 40 stations fit in memory."""
import math
import time

import numpy as np
import torch

from ..eval.panel import LAG_H, LEADS, Panel, target_covariates, targets

WINDOW_H = 48
PAST = ("log_obs", "mask", "log_cams", "u", "v", "log_blh", "rain", "hour_sin", "hour_cos")


def hourly(panel: Panel) -> np.ndarray:
    """(T, S, len(PAST)) past-window channels."""
    lo = panel.log_obs()
    h = ((panel.times.hour + 5.5) % 24).to_numpy(float)
    rep = lambda x: np.repeat(x[:, None], panel.S, 1)
    return np.stack([np.nan_to_num(lo), np.isfinite(lo).astype(np.float32), np.nan_to_num(panel.log_cams()),
                     np.nan_to_num(panel.met["u"]), np.nan_to_num(panel.met["v"]), np.nan_to_num(panel.met["log_blh"]),
                     np.nan_to_num(panel.met["rain"]), rep(np.sin(2 * np.pi * h / 24)), rep(np.cos(2 * np.pi * h / 24))], -1).astype(np.float32)


class Batches:
    """Normalised (past (n,S,W,F), future (n,S,L,C), target (n,L,S)) batches for issue positions."""

    def __init__(self, panel: Panel, train_issues):
        self.panel, self.H = panel, hourly(panel)
        past = self.H[np.clip(np.asarray(train_issues)[:, None] - LAG_H - np.arange(WINDOW_H)[None, ::-1], 0, None)]
        self.pm, self.ps = past.mean((0, 1, 2)), past.std((0, 1, 2)) + 1e-6
        self.pm[1], self.ps[1] = 0, 1  # the mask stays 0/1
        fut = np.stack([target_covariates(panel, train_issues[:2000], L) for L in LEADS], 2)
        self.fm, self.fs = np.nanmean(fut, (0, 1, 2)), np.nanstd(fut, (0, 1, 2)) + 1e-6
        y = np.log1p(np.clip(np.stack([targets(panel, train_issues, L) for L in LEADS], 1), 0, None))
        self.ym, self.ys = float(np.nanmean(y)), float(np.nanstd(y)) + 1e-6

    def make(self, issues, device="cpu"):
        issues = np.asarray(issues)
        past = self.H[np.clip(issues[:, None] - LAG_H - np.arange(WINDOW_H)[None, ::-1], 0, None)]  # (n, W, S, F)
        past = (np.transpose(past, (0, 2, 1, 3)) - self.pm) / self.ps
        fut = (np.stack([target_covariates(self.panel, issues, L) for L in LEADS], 2) - self.fm) / self.fs
        y = (np.log1p(np.clip(np.stack([targets(self.panel, issues, L) for L in LEADS], 1), 0, None)) - self.ym) / self.ys
        t = lambda a: torch.tensor(np.nan_to_num(a), dtype=torch.float32, device=device)
        return t(past), t(fut), t(y), torch.tensor(np.isfinite(y), device=device)


def fit(model, batches: Batches, train_issues, es_issues, device="cpu", epochs=40, lr=1e-3, batch=32, patience=5, seed=0):
    torch.manual_seed(seed)
    model.to(device)
    opt = torch.optim.AdamW(model.parameters(), lr=lr, weight_decay=1e-4)
    best, state, wait, t0 = math.inf, None, 0, time.time()

    def loss_on(idx):
        past, fut, y, m = batches.make(idx, device)
        pred = model(past, fut).transpose(1, 2)  # (n, L, S)
        return (((pred - y) ** 2) * m).sum() / m.sum().clamp(min=1)

    for ep in range(epochs):
        model.train()
        for b in np.array_split(np.random.default_rng(seed + ep).permutation(train_issues), max(1, len(train_issues) // batch)):
            opt.zero_grad()
            loss = loss_on(b)
            loss.backward()
            opt.step()
        model.eval()
        with torch.no_grad():
            vl = float(np.mean([loss_on(b).item() for b in np.array_split(es_issues, max(1, len(es_issues) // 128))]))
        if vl < best - 1e-4:
            best, state, wait = vl, {k: v.detach().clone() for k, v in model.state_dict().items()}, 0
        else:
            wait += 1
            if wait >= patience:
                break
    model.load_state_dict(state)
    return model.eval(), {"epochs": ep + 1, "best_es_loss": round(best, 4), "seconds": round(time.time() - t0)}


@torch.no_grad()
def predict(model, batches: Batches, issues, device="cpu", batch=256) -> np.ndarray:
    """(n, L, S) predictions in concentration units."""
    out = []
    for b in np.array_split(np.asarray(issues), max(1, len(issues) // batch)):
        past, fut, _, _ = batches.make(b, device)
        out.append(model(past, fut).transpose(1, 2).cpu().numpy() * batches.ys + batches.ym)
    return np.expm1(np.concatenate(out))
