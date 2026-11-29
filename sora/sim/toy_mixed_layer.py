"""Toy mixed-layer pollution simulator (spec §14, §16.1): physics-made training data for the neural operator.

  dC/dt = −u·∇C + K∇²C + E/h − k·C − λ·rain·C          on a regional grid, hourly steps

Wind u (smooth, slowly turning), mixing height h (diurnal: shallow at night, deep at noon), static emission sources
(a city and a seasonal crop-burning region upwind), deposition k and rain washout λ. Semi-Lagrangian advection
(back-trajectories, bilinear) is stable at any wind speed. It needs no data at all; notebook 05 uses it to check that
the operator can learn transport, and to pretrain it.
"""
import numpy as np

DX_KM = 44.0  # 0.4° at Delhi's latitude


def _smooth(rng, ny, nx, scale):
    """A smooth random field (sum of a few low Fourier modes), mean 0, sd ~1."""
    y, x = np.mgrid[0:ny, 0:nx] / max(ny, nx)
    f = np.zeros((ny, nx))
    for _ in range(6):
        k = rng.uniform(0.5, scale, 2)
        f += np.cos(2 * np.pi * (k[0] * x + k[1] * y) + rng.uniform(0, 2 * np.pi))
    return f / (f.std() + 1e-9)


def advect(C, u, v, dt_h=1.0, dx_km=DX_KM, inflow=None):
    """Semi-Lagrangian step: C at each cell = C upwind at (x − u·dt, y − v·dt); u, v in m/s (v northward, rows go
    south → north). Outside the domain the air brings `inflow` (default: the edge value)."""
    ny, nx = C.shape
    shift = dt_h * 3.6 / dx_km  # cells per (m/s · hour)
    yy, xx = np.mgrid[0:ny, 0:nx].astype(float)
    sy, sx = yy - v * shift, xx - u * shift
    outside = (sy < 0) | (sy > ny - 1) | (sx < 0) | (sx > nx - 1)
    sy, sx = np.clip(sy, 0, ny - 1), np.clip(sx, 0, nx - 1)
    y0, x0 = np.minimum(sy.astype(int), ny - 2), np.minimum(sx.astype(int), nx - 2)
    wy, wx = sy - y0, sx - x0
    out = (C[y0, x0] * (1 - wy) * (1 - wx) + C[y0 + 1, x0] * wy * (1 - wx)
           + C[y0, x0 + 1] * (1 - wy) * wx + C[y0 + 1, x0 + 1] * wy * wx)
    if inflow is not None:
        out = np.where(outside, inflow, out)
    return out


def diffuse(C, K=0.05):
    """Explicit diffusion, K in cells²/step (stable for K < 0.25), zero-gradient edges."""
    P = np.pad(C, 1, mode="edge")
    return C + K * (P[:-2, 1:-1] + P[2:, 1:-1] + P[1:-1, :-2] + P[1:-1, 2:] - 4 * C)


def simulate(hours: int, ny: int = 12, nx: int = 14, seed: int = 0, spinup: int = 48) -> dict:
    """Hourly arrays [T, ny, nx]: pm25 (µg/m³), u, v (m/s), blh (m), rain (mm/h), with emissions E kept for reference."""
    rng = np.random.default_rng(seed)
    E = np.exp(0.6 * _smooth(rng, ny, nx, 3))                 # diffuse background sources
    cy, cx = int(ny * 0.55), int(nx * 0.45)
    E[cy, cx] += 25                                           # the city
    burn = np.zeros((ny, nx))
    burn[int(ny * 0.7):, : int(nx * 0.35)] = 6                 # crop burning to the north-west (switches on and off)
    base_u, base_v = _smooth(rng, ny, nx, 1.5), _smooth(rng, ny, nx, 1.5)
    C = np.full((ny, nx), 40.0)
    out = {k: np.zeros((hours, ny, nx), np.float32) for k in ("pm25", "u", "v", "blh", "rain")}
    phase = rng.uniform(0, 2 * np.pi)
    for t in range(-spinup, hours):
        ang = phase + 2 * np.pi * t / (24 * 7) + 0.4 * np.sin(2 * np.pi * t / 30)   # weather turns over days
        speed = 2.5 + 1.5 * np.sin(2 * np.pi * t / (24 * 3.3))
        u = speed * np.cos(ang) + 0.8 * base_u
        v = speed * np.sin(ang) + 0.8 * base_v
        hour = t % 24
        h = 150 + 1100 * max(0.0, np.sin(np.pi * (hour - 7) / 12)) ** 1.5           # metres: night lid, noon peak
        rain = (rng.random() < 0.03) * rng.gamma(2, 1.5) * np.clip(_smooth(rng, ny, nx, 1) + 0.5, 0, None)
        src = E + burn * (np.sin(2 * np.pi * t / (24 * 20)) > 0.3)
        C = advect(C, u, v, inflow=35.0)
        C = diffuse(C)
        C = C + 1.0 * src * 800 / h - 0.02 * C - 0.15 * rain * C                    # emit into the mixed layer, lose
        C = np.clip(C, 1, None)
        if t >= 0:
            for k, a in (("pm25", C), ("u", u), ("v", v), ("blh", np.full((ny, nx), h)), ("rain", rain)):
                out[k][t] = a
    out["E"] = E
    return out
