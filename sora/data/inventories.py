"""Emission inventory prior (spec §11.4, §16.5): EDGAR v8.1 PM2.5, 0.1°, 2022, by sector (JRC, open, no key).

Sectors are grouped into what an inversion over Delhi can tell apart:
road transport (TRO), residential burning (RCO), power and industry (ENE + IND), crop-residue burning (AWB) and the
rest (TOTALS minus those). Files: https://jeodpp.jrc.ec.europa.eu/ftp/jrc-opendata/EDGAR/datasets/v81_FT2022_AP_new/
"""
import io
import zipfile
from pathlib import Path

import numpy as np

BASE = "https://jeodpp.jrc.ec.europa.eu/ftp/jrc-opendata/EDGAR/datasets/v81_FT2022_AP_new/PM2.5"
YEAR = 2022
FILES = ("TOTALS", "TRO", "RCO", "ENE", "IND", "AWB")
GROUPS = {"road transport": ("TRO",), "residential": ("RCO",), "power and industry": ("ENE", "IND"),
          "crop burning": ("AWB",)}
OTHER = "other"
SECONDS_PER_YEAR = 365 * 86400


def _name(sector: str) -> str:
    return f"v8.1_FT2022_AP_PM2.5_{YEAR}_{sector}_emi"


def download(folder: Path):
    """Fetch and unzip the sector files (≈ 25 MB in all) into `folder` (skips ones already there)."""
    import httpx
    folder.mkdir(parents=True, exist_ok=True)
    for s in FILES:
        nc = folder / f"{_name(s)}.nc"
        if nc.exists():
            continue
        r = httpx.get(f"{BASE}/{s}/emi_nc/{_name(s)}_nc.zip", timeout=600)
        r.raise_for_status()
        zipfile.ZipFile(io.BytesIO(r.content)).extractall(folder)


def _read(folder: Path, sector: str, box):
    """(lat (n,), lon (m,), tonnes/year (n, m)) inside box = (s, w, n, e)."""
    import h5py
    with h5py.File(folder / f"{_name(sector)}.nc", "r") as f:
        lat, lon = f["lat"][:], f["lon"][:]
        s, w, n, e = box
        i = np.flatnonzero((lat >= s) & (lat <= n))
        j = np.flatnonzero((lon >= w) & (lon <= e))
        em = f["emissions"][i.min(): i.max() + 1, j.min(): j.max() + 1]
    return lat[i], lon[j], np.nan_to_num(np.asarray(em, float))


def on_grid(folder: Path, lats: np.ndarray, lons: np.ndarray) -> dict:
    """{group: (ny, nx) emission flux in µg m⁻² h⁻¹} on a regular grid with cell centres lats × lons."""
    res_y, res_x = float(np.diff(lats).mean()), float(np.diff(lons).mean())
    box = (lats.min() - res_y / 2, lons.min() - res_x / 2, lats.max() + res_y / 2, lons.max() + res_x / 2)
    raw = {s: _read(folder, s, box) for s in FILES}
    la, lo, _ = raw["TOTALS"]
    iy = np.clip(np.floor((la - box[0]) / res_y).astype(int), 0, len(lats) - 1)
    ix = np.clip(np.floor((lo - box[1]) / res_x).astype(int), 0, len(lons) - 1)
    area = (res_y * 111.32e3) * (res_x * 111.32e3 * np.cos(np.radians(lats)))[:, None]  # m² per coarse cell

    def regrid(t):
        out = np.zeros((len(lats), len(lons)))
        np.add.at(out, (iy[:, None].repeat(len(ix), 1), ix[None, :].repeat(len(iy), 0)), t)
        return out * 1e12 / SECONDS_PER_YEAR * 3600 / area   # tonnes/yr → µg/h, per m²
    out = {g: sum(regrid(raw[s][2]) for s in ss) for g, ss in GROUPS.items()}
    out[OTHER] = np.clip(regrid(raw["TOTALS"][2]) - sum(out.values()), 0, None)
    return out
