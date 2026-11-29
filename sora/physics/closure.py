"""Learned closure 𝒳_θ (spec §16.4): what the 2-D mixed-layer equation can't resolve (secondary aerosol formation,
unresolved sources and sinks), as a small per-cell network of the local state, in µg m⁻³ h⁻¹.

shortcut: no temperature, humidity or NH₃ inputs (the regional grid holds wind, mixing height and rain only); the
closure sees concentration, mixing height and hour of day, so it can't be read as nitrate chemistry yet.
"""
import torch
from torch import nn


class Closure(nn.Module):
    def __init__(self, hidden: int = 16, scale: float = 5.0):
        super().__init__()
        self.net = nn.Sequential(nn.Conv2d(4, hidden, 1), nn.SiLU(), nn.Conv2d(hidden, hidden, 1), nn.SiLU(), nn.Conv2d(hidden, 1, 1))
        self.scale = scale
        nn.init.zeros_(self.net[-1].weight)
        nn.init.zeros_(self.net[-1].bias)  # starts as "no closure": physics first, the network only adds what it must

    def forward(self, log_c, log_h, hour_sin, hour_cos):
        z = torch.stack([log_c / 5, (log_h - 6) / 1.5, hour_sin, hour_cos], 1)
        return self.scale * torch.tanh(self.net(z)[:, 0])
