"""Fourier Neural Operator, 2-D (spec §17; Li et al. 2021): one step of the regional field, t → t + STEP_H.

Input channels per cell: log concentration now, wind (u, v) now and at the end of the step, log mixing height now and
then, rain over the step, hour of day (sin, cos); the model adds the cell's coordinates so it can learn where the
sources are. Output: the change in log concentration over the step. The domain isn't periodic, so it is zero-padded
before the Fourier transform and cropped after (the usual FNO practice).
"""
import torch
from torch import nn

IN_CHANNELS = 10  # see sora/operator/train.py inputs()


class SpectralConv2d(nn.Module):
    def __init__(self, cin, cout, m1, m2):
        super().__init__()
        self.m1, self.m2 = m1, m2
        s = 1 / (cin * cout)
        self.w1 = nn.Parameter(s * torch.randn(cin, cout, m1, m2, dtype=torch.cfloat))
        self.w2 = nn.Parameter(s * torch.randn(cin, cout, m1, m2, dtype=torch.cfloat))

    def forward(self, x):
        B, _, H, W = x.shape
        xf = torch.fft.rfft2(x)
        out = torch.zeros(B, self.w1.shape[1], H, W // 2 + 1, dtype=torch.cfloat, device=x.device)
        out[:, :, : self.m1, : self.m2] = torch.einsum("bixy,ioxy->boxy", xf[:, :, : self.m1, : self.m2], self.w1)
        out[:, :, -self.m1:, : self.m2] = torch.einsum("bixy,ioxy->boxy", xf[:, :, -self.m1:, : self.m2], self.w2)
        return torch.fft.irfft2(out, s=(H, W))


class FNO2d(nn.Module):
    def __init__(self, cin=IN_CHANNELS, width=32, modes=(6, 6), layers=4, pad=4):
        super().__init__()
        self.pad = pad
        self.lift = nn.Conv2d(cin + 2, width, 1)
        self.spectral = nn.ModuleList(SpectralConv2d(width, width, *modes) for _ in range(layers))
        self.local = nn.ModuleList(nn.Conv2d(width, width, 1) for _ in range(layers))
        self.proj = nn.Sequential(nn.Conv2d(width, 64, 1), nn.GELU(), nn.Conv2d(64, 1, 1))

    def forward(self, x):
        B, _, H, W = x.shape
        gy = torch.linspace(0, 1, H, device=x.device).view(1, 1, H, 1).expand(B, 1, H, W)
        gx = torch.linspace(0, 1, W, device=x.device).view(1, 1, 1, W).expand(B, 1, H, W)
        h = self.lift(torch.cat([x, gy, gx], 1))
        h = nn.functional.pad(h, (0, self.pad, 0, self.pad))
        for k, (sp, loc) in enumerate(zip(self.spectral, self.local)):
            h = sp(h) + loc(h)
            if k < len(self.spectral) - 1:
                h = nn.functional.gelu(h)
        return self.proj(h[..., :H, :W])
