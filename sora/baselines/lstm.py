"""B3, neural temporal model per station (spec §35.1): an LSTM reads each station's last 48 h (readings, CAMS,
weather), then a small head combines its state with the forecast for each target hour. One network for all
stations, with a learned station embedding."""
import torch
from torch import nn

from ..gnn.train import PAST


class LSTMForecaster(nn.Module):
    name = "LSTM per station (B3)"

    def __init__(self, n_stations, future_channels=12, hidden=64, emb=8):
        super().__init__()
        self.rnn = nn.LSTM(len(PAST), hidden, batch_first=True)
        self.emb = nn.Embedding(n_stations, emb)
        self.head = nn.Sequential(nn.Linear(hidden + emb + future_channels, 64), nn.GELU(), nn.Linear(64, 1))

    def encode(self, past):
        n, S, W, F = past.shape
        _, (h, _) = self.rnn(past.reshape(n * S, W, F))
        return h[-1].reshape(n, S, -1)

    def decode(self, h, fut):
        n, S, L, _ = fut.shape
        e = self.emb.weight[None].expand(n, S, -1)
        z = torch.cat([h, e], -1)[:, :, None, :].expand(n, S, L, -1)
        return self.head(torch.cat([z, fut], -1))[..., 0]  # (n, S, L)

    def forward(self, past, fut):
        return self.decode(self.encode(past), fut)
