"""B4, spatiotemporal graph network on stations, no physics (spec §35.1): the B3 encoder per station, then graph
layers that mix each station's state with its neighbours' (edges weighted by distance), then the same head."""
import numpy as np
import torch
from torch import nn

from ..baselines.lstm import LSTMForecaster


def adjacency(lat, lon, length_km=15.0) -> torch.Tensor:
    """Row-normalised Gaussian distance weights, self-loops included."""
    la, lo = np.radians(lat), np.radians(lon)
    x = (lo[:, None] - lo[None, :]) * np.cos((la[:, None] + la[None, :]) / 2)
    d = 6371 * np.hypot(x, la[:, None] - la[None, :])
    A = np.exp(-(d ** 2) / (2 * length_km ** 2))
    return torch.tensor(A / A.sum(1, keepdims=True), dtype=torch.float32)


class StationGNN(LSTMForecaster):
    name = "station graph network (B4)"

    def __init__(self, n_stations, A: torch.Tensor, future_channels=12, hidden=64, emb=8, layers=2):
        super().__init__(n_stations, future_channels, hidden, emb)
        self.register_buffer("A", A)
        self.mix = nn.ModuleList(nn.Linear(hidden, hidden) for _ in range(layers))

    def forward(self, past, fut):
        h = self.encode(past)
        for lin in self.mix:
            h = h + torch.relu(lin(torch.einsum("st,ntd->nsd", self.A, h)))
        return self.decode(h, fut)
