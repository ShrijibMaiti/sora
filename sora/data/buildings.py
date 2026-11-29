"""Land cover and buildings around points (spec §11.6), for the street layer's second try (notebook 08).

- ESA WorldCover 2021 v200, 10 m land-cover classes (open, AWS, one 3° GeoTIFF tile; read with rasterio): share of
  built-up, trees, grass, cropland, bare ground and water within a radius.
- Google Open Buildings v3 footprints as points (open, GCS; Delhi's S2 cell is one 1.9 GB gzip CSV, streamed and
  filtered, never stored whole): number of buildings and share of ground covered within radii.
"""
import numpy as np
import pandas as pd

WORLDCOVER = "https://esa-worldcover.s3.eu-central-1.amazonaws.com/v200/2021/map/ESA_WorldCover_10m_2021_v200_{tile}_Map.tif"
OPEN_BUILDINGS = "https://storage.googleapis.com/open-buildings-data/v3/points_s2_level_4_gzip/{tile}_buildings.csv.gz"
DELHI_OB_TILE = "391"
CLASSES = {10: "tree", 30: "grass", 40: "crop", 50: "built", 60: "bare", 80: "water"}
KM_PER_DEG = 111.32


def worldcover_tile(lat: float, lon: float) -> str:
    """The 3° tile holding a point, e.g. N27E075 for Delhi."""
    la, lo = int(np.floor(lat / 3) * 3), int(np.floor(lon / 3) * 3)
    return f"{'N' if la >= 0 else 'S'}{abs(la):02d}{'E' if lo >= 0 else 'W'}{abs(lo):03d}"


def landcover(tif_path: str, lat, lon, radius_m: float = 500.0) -> pd.DataFrame:
    """Share of each class within radius_m of each point (circle on the 10 m grid)."""
    import rasterio
    from rasterio.windows import from_bounds
    rows = []
    with rasterio.open(tif_path) as src:
        for la, lo in zip(np.atleast_1d(lat), np.atleast_1d(lon)):
            dy = radius_m / 1000 / KM_PER_DEG
            dx = dy / np.cos(np.radians(la))
            win = from_bounds(lo - dx, la - dy, lo + dx, la + dy, src.transform)
            a = src.read(1, window=win)
            yy, xx = np.mgrid[0:a.shape[0], 0:a.shape[1]]
            cy, cx = (a.shape[0] - 1) / 2, (a.shape[1] - 1) / 2
            disk = ((yy - cy) / max(cy, 1)) ** 2 + ((xx - cx) / max(cx, 1)) ** 2 <= 1
            vals = a[disk]
            rows.append({f"lc_{name}_{int(radius_m)}m": float(np.mean(vals == code)) for code, name in CLASSES.items()})
    return pd.DataFrame(rows)


def buildings(lat, lon, radii_m=(300.0, 1000.0), url: str | None = None, chunksize: int = 2_000_000, log=None) -> pd.DataFrame:
    """Building count and ground-cover share within each radius of each point, streaming Open Buildings."""
    from scipy.spatial import cKDTree
    lat, lon = np.atleast_1d(np.asarray(lat, float)), np.atleast_1d(np.asarray(lon, float))
    lat0 = float(lat.mean())
    xy = lambda la, lo: np.c_[lo * KM_PER_DEG * np.cos(np.radians(lat0)), la * KM_PER_DEG] * 1000
    pts = cKDTree(xy(lat, lon))
    rmax = max(radii_m)
    pad = rmax / 1000 / KM_PER_DEG * 1.5
    box = (lat.min() - pad, lat.max() + pad, lon.min() - pad / np.cos(np.radians(lat0)), lon.max() + pad / np.cos(np.radians(lat0)))
    count = {r: np.zeros(len(lat)) for r in radii_m}
    area = {r: np.zeros(len(lat)) for r in radii_m}
    reader = pd.read_csv(url or OPEN_BUILDINGS.format(tile=DELHI_OB_TILE), usecols=["latitude", "longitude", "area_in_meters", "confidence"],
                         chunksize=chunksize, compression="gzip")
    for i, ch in enumerate(reader):
        ch = ch[(ch.latitude.between(box[0], box[1])) & (ch.longitude.between(box[2], box[3])) & (ch.confidence >= 0.7)]
        if len(ch):
            b = xy(ch.latitude.to_numpy(), ch.longitude.to_numpy())
            d, j = pts.query(b, k=min(8, len(lat)), distance_upper_bound=rmax)
            d, j = np.atleast_2d(d), np.atleast_2d(j)
            a = ch.area_in_meters.to_numpy()
            for r in radii_m:
                hit = d <= r
                for col in range(hit.shape[1]):
                    m = hit[:, col]
                    np.add.at(count[r], j[m, col], 1)
                    np.add.at(area[r], j[m, col], a[m])
        if log and i % 20 == 0:
            log(f"chunk {i}: {(i + 1) * chunksize / 1e6:.0f} M rows read")
    out = {}
    for r in radii_m:
        out[f"bld_count_{int(r)}m"] = count[r]
        out[f"bld_cover_{int(r)}m"] = area[r] / (np.pi * r ** 2)
    return pd.DataFrame(out)
