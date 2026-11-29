"""PDE residual for the physics-informed operator (spec §14.1, §16.3): how far a predicted step breaks

    ∂C/∂t + u·∇C − ∇·(K∇C) = S/h + (1/h)[∂h/∂t]⁺ (C_ft − C) − C/τ − λ·rain·C + 𝒳_θ

on the operator's regional grid, evaluated on the step's midpoint state (C̄ = (C₀ + C₁)/2, mean wind, mean mixing
height). The coefficients that aren't measured are learned with the operator: emissions S per cell (kept near the
inversion posterior, §16.5), lifetime τ, washout λ, diffusivity K, free-troposphere concentration C_ft, and the
closure 𝒳_θ (closure.py). Edge cells are left out: what flows in from outside the box is unknown there.
"""
import math

import numpy as np
import torch
from torch import nn

from .closure import Closure


class Residual(nn.Module):
    def __init__(self, s_prior: np.ndarray, dx_km: float = 44.0, step_h: float = 3.0):
        super().__init__()
        s0 = torch.log(torch.as_tensor(np.asarray(s_prior, float), dtype=torch.float32) + 1.0)
        self.register_buffer("log_s0", s0)
        self.log_s = nn.Parameter(s0.clone())
        self.log_tau = nn.Parameter(torch.tensor(math.log(96.0)))
        self.log_wash = nn.Parameter(torch.tensor(math.log(0.15)))
        self.log_k = nn.Parameter(torch.tensor(math.log(0.05)))
        self.log_cft = nn.Parameter(torch.tensor(math.log(20.0)))
        self.closure = Closure()
        self.cells_per_ms_h = 3.6 / dx_km
        self.step = step_h

    @staticmethod
    def _grad(c):
        """Central differences in cells: (∂/∂x along columns, ∂/∂y along rows south → north), interior only."""
        return (c[:, 1:-1, 2:] - c[:, 1:-1, :-2]) / 2, (c[:, 2:, 1:-1] - c[:, :-2, 1:-1]) / 2

    @staticmethod
    def _lap(c):
        return c[:, 2:, 1:-1] + c[:, :-2, 1:-1] + c[:, 1:-1, 2:] + c[:, 1:-1, :-2] - 4 * c[:, 1:-1, 1:-1]

    @torch.no_grad()
    def coefficients(self) -> dict:
        return {"tau_h": float(torch.exp(self.log_tau)), "washout_per_mm": float(torch.exp(self.log_wash)),
                "diffusion_cells2_h": float(torch.exp(self.log_k)), "c_free_troposphere": float(torch.exp(self.log_cft)),
                "emission_scale_vs_prior": float(torch.exp(self.log_s - self.log_s0).mean())}

    def forward(self, x_raw: torch.Tensor, dy: torch.Tensor):
        """x_raw (B, 10, ny, nx) raw operator inputs (operator/train.py inputs); dy (B, 1, ny, nx) predicted change
        in log1p C. Returns (residual (B, ny−2, nx−2) µg m⁻³ h⁻¹, emission prior penalty)."""
        c0 = torch.expm1(x_raw[:, 0])
        c1 = torch.expm1(x_raw[:, 0] + dy[:, 0]).clamp_min(0)
        cm = (c0 + c1) / 2
        u = (x_raw[:, 1] + x_raw[:, 3]) / 2 * self.cells_per_ms_h
        v = (x_raw[:, 2] + x_raw[:, 4]) / 2 * self.cells_per_ms_h
        h0, h1 = torch.exp(x_raw[:, 5]), torch.exp(x_raw[:, 6])
        hm, dhdt = (h0 + h1) / 2, (h1 - h0) / self.step
        rain = x_raw[:, 7] / self.step
        gx, gy = self._grad(cm)
        inner = lambda a: a[:, 1:-1, 1:-1]
        lhs = inner((c1 - c0) / self.step) + inner(u) * gx + inner(v) * gy - torch.exp(self.log_k) * self._lap(cm)
        S = torch.exp(self.log_s)[1:-1, 1:-1]
        rhs = (S / inner(hm) + torch.relu(inner(dhdt)) / inner(hm) * (torch.exp(self.log_cft) - inner(cm))
               - inner(cm) / torch.exp(self.log_tau) - torch.exp(self.log_wash) * inner(rain) * inner(cm)
               + inner(self.closure(torch.log1p(cm), torch.log(hm), x_raw[:, 8], x_raw[:, 9])))
        return lhs - rhs, torch.mean((self.log_s - self.log_s0) ** 2)
