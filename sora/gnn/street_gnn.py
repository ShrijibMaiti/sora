"""Street-network GNN (spec §15.3; Wave 2): road segments as nodes, exchanging pollutant in flux form.

    C_v ← C_v + Δ · [ s_θ(v) + Σ_{w→v} φ_θ(wind-relative geometry of w→v) · (C_w − C_v) − κ_θ(v) · C_v ]

s_θ is the segment's own source (from its traffic weight and how the wind meets it), φ_θ ≥ 0 the exchange along
edge w→v (learned from where v sits downwind/crosswind of w, distance, wind speed and stability: the upwind flux of
the spec), κ_θ ≥ 0 the loss to the roof-level background. What leaves one segment enters its neighbour (flux form)
and concentrations stay ≥ 0 by construction. K steps of exchange reach ~K × the edge radius.

Trained to reproduce R-LINE (sim/rline.py) over the scenario ensemble (sim/ensemble.py) on tiles of Delhi's road
network, scored on tiles and weather it never saw (notebook 08). Once trained it gives a whole city's street field
for an hour in one pass instead of millions of plume sums.
"""
import numpy as np

EDGE_M = 400.0
STEPS = 5
CLASSES = ("B", "C", "D", "E", "F")


def segment_frame(roads, idx):
    """Per segment in idx: midpoint (m), unit direction, weight, length (from rline.Roads)."""
    mid = roads.mid[idx]
    # direction from the emitting points of each segment (first to last)
    first = np.searchsorted(roads.seg, idx, side="left")
    last = np.searchsorted(roads.seg, idx, side="right") - 1
    d = np.c_[roads.px[last] - roads.px[first], roads.py[last] - roads.py[first]]
    n = np.hypot(d[:, 0], d[:, 1])
    d = np.where(n[:, None] > 0, d / np.maximum(n, 1e-9)[:, None], np.array([1.0, 0.0]))
    return mid, d, roads.weight[idx], roads.length[idx]


def graph(mid: np.ndarray, radius: float = EDGE_M):
    """Directed edges (src, dst) between segment midpoints within `radius` (both directions, no self loops)."""
    from scipy.spatial import cKDTree
    pairs = cKDTree(mid).query_pairs(radius, output_type="ndarray")
    src = np.r_[pairs[:, 0], pairs[:, 1]]
    dst = np.r_[pairs[:, 1], pairs[:, 0]]
    return src, dst


def features(mid, direc, weight, length, src, dst, wind_to_deg, wind_ms, cls):
    """(node features (N, 9), edge features (E, 9)) for one weather state."""
    th = np.radians(wind_to_deg)
    u = np.array([np.sin(th), np.cos(th)])
    one = np.zeros(len(CLASSES))
    one[CLASSES.index(cls)] = 1
    lw = np.log(max(wind_ms, 0.2))
    align = (direc @ u) ** 2                              # 1: road along the wind, 0: across it
    nodes = np.c_[weight, np.log(np.maximum(length, 1)) / 5, align, np.full(len(mid), lw), np.tile(one, (len(mid), 1))]
    e = mid[dst] - mid[src]                               # from w (src) to v (dst)
    along = e @ u                                         # > 0: v is downwind of w
    cross = np.abs(e[:, 0] * u[1] - e[:, 1] * u[0])
    r = np.hypot(e[:, 0], e[:, 1])
    edges = np.c_[along / EDGE_M, cross / EDGE_M, r / EDGE_M, weight[src], np.full(len(src), lw), np.tile(one, (len(src), 1))[:, :4]]
    return nodes.astype(np.float32), edges.astype(np.float32)


def make_model(hidden: int = 32, steps: int = STEPS):
    import torch
    from torch import nn

    def mlp(i, o):
        return nn.Sequential(nn.Linear(i, hidden), nn.SiLU(), nn.Linear(hidden, hidden), nn.SiLU(), nn.Linear(hidden, o))

    class StreetGNN(nn.Module):
        def __init__(self):
            super().__init__()
            self.source, self.exchange, self.loss = mlp(9, 1), mlp(9, 1), mlp(9, 1)
            self.dt = nn.Parameter(torch.tensor(0.5))
            self.steps = steps

        def forward(self, nodes, edges, src, dst):
            sp = nn.functional.softplus
            s = sp(self.source(nodes))[:, 0]
            k = sp(self.loss(nodes))[:, 0]
            phi = sp(self.exchange(edges))[:, 0]
            dt = torch.sigmoid(self.dt)                    # a stable step
            C = s
            for _ in range(self.steps):
                flux = phi * (C[src] - C[dst])             # what leaves w enters v
                inflow = torch.zeros_like(C).index_add(0, dst, flux)
                C = torch.relu(C + dt * (s + inflow - k * C))
            return C

    return StreetGNN()


def tiles(roads, n: int, size_m: float = 2500.0, margin_m: float = 1000.0, seed: int = 0, min_nodes: int = 300):
    """n random square tiles of the network: (segments scored, segments in the graph = tile + margin), so roads just
    outside a tile still send their pollution in."""
    from scipy.spatial import cKDTree
    rng = np.random.default_rng(seed)
    tree = cKDTree(roads.mid)
    out = []
    while len(out) < n:
        c = roads.mid[rng.integers(len(roads.mid))]
        ctx = np.asarray(tree.query_ball_point(c, (size_m / 2 + margin_m) * np.sqrt(2)), int)
        ctx = np.sort(ctx[(np.abs(roads.mid[ctx] - c) <= size_m / 2 + margin_m).all(1)])
        inner = (np.abs(roads.mid[ctx] - c) <= size_m / 2).all(1)
        if inner.sum() >= min_nodes:
            out.append((ctx, inner))
    return out


def sample(roads, tile, scen):
    """One example: a tile (graph segments, which are scored) under scenario (dir_to, speed, period, class), with
    R-LINE truth at the scored segments' midpoints."""
    from ..sim import rline
    idx, inner = tile
    mid, direc, w, L = segment_frame(roads, idx)
    src, dst = graph(mid)
    d, u, _, cls = scen
    nodes, edges = features(mid, direc, w, L, src, dst, d, u, cls)
    truth = np.zeros(len(idx), np.float32)
    truth[inner] = rline.concentrations(roads, mid[inner], d, u, cls)
    return {"nodes": nodes, "edges": edges, "src": src, "dst": dst, "y": truth, "mask": inner}


def train(examples, val, epochs: int = 30, lr: float = 3e-3, device: str = "cpu", log=print, scale: float | None = None):
    """Fit on log1p(C / scale) of R-LINE; returns (model, scale, history)."""
    import torch
    scale = scale or float(np.median(np.concatenate([e["y"][e["mask"]] for e in examples])))
    T = lambda a, dt=torch.float32: torch.as_tensor(a, dtype=dt, device=device)
    pack = lambda e: (T(e["nodes"]), T(e["edges"]), T(e["src"], torch.long), T(e["dst"], torch.long),
                      T(np.log1p(e["y"] / scale)), T(e["mask"], torch.bool))
    tr, va = [pack(e) for e in examples], [pack(e) for e in val]
    model = make_model().to(device)
    opt = torch.optim.Adam(model.parameters(), lr=lr)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, epochs)
    hist, best, best_state = [], np.inf, None
    for ep in range(epochs):
        model.train()
        for i in np.random.default_rng(ep).permutation(len(tr)):
            n, e, s, d, y, m = tr[i]
            loss = torch.mean((torch.log1p(model(n, e, s, d))[m] - y[m]) ** 2)
            opt.zero_grad()
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            opt.step()
        sched.step()
        model.eval()
        with torch.no_grad():
            v = float(np.mean([torch.mean((torch.log1p(model(n, e, s, d))[m] - y[m]) ** 2).item() for n, e, s, d, y, m in va]))
        hist.append(v)
        if v < best:
            best, best_state = v, {k: x.detach().clone() for k, x in model.state_dict().items()}
        log(f"epoch {ep + 1}: val mse(log) {v:.4f}")
    model.load_state_dict(best_state)
    return model, scale, hist


def score(model, examples, scale: float, device: str = "cpu") -> dict:
    """R² and median relative error against R-LINE on held-out examples (log1p space and concentrations)."""
    import torch
    ys, ps = [], []
    with torch.no_grad():
        for e in examples:
            T = lambda a, dt=torch.float32: torch.as_tensor(a, dtype=dt, device=device)
            p = model(T(e["nodes"]), T(e["edges"]), T(e["src"], torch.long), T(e["dst"], torch.long)).cpu().numpy() * scale
            ys.append(e["y"][e["mask"]]), ps.append(p[e["mask"]])
    y, p = np.concatenate(ys), np.concatenate(ps)
    ly, lp = np.log1p(y / scale), np.log1p(p / scale)
    return {"r2_log": round(float(1 - np.mean((ly - lp) ** 2) / np.var(ly)), 3), "r2": round(float(1 - np.mean((y - p) ** 2) / np.var(y)), 3),
            "spearman": round(float(_spearman(y, p)), 3), "median_rel_err": round(float(np.median(np.abs(p - y) / np.maximum(y, 1e-9 + 0.05 * np.median(y)))), 3)}


def _spearman(a, b):
    ra, rb = np.argsort(np.argsort(a)), np.argsort(np.argsort(b))
    return np.corrcoef(ra, rb)[0, 1]
