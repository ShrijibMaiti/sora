# Training notebooks (Google Colab from VS Code)

Run in order. Each notebook is thin: the real code lives in `sora/` (e.g. `sora/field/correction.py`), so it is tested
and shared with the server.

| Notebook | Trains | Output (in `models/`) | Runtime |
|---|---|---|---|
| `01_data_prep` | — (data) | `data/{city}_hourly.parquet` (CPCB years), `data/{city}_recent.parquet` (OpenAQ, newest months) | CPU |
| `02_field_correction` | XGBoost correction of CAMS, conformal ranges, baselines, unseen-station test | `{city}/{pollutant}_correction.ubj` + `.meta.json`, `reports/baselines_{city}.json` | GPU (T4) or CPU |
| `03_lur` | street layer: land-use regression on main-road features | `{city}/lur.json` (Delhi: no signal, off) | GPU (T4) or CPU |
| `04_mode_inference` | walk / cycle / bus / car / rail from phone GPS (GeoLife) | `mode_model.json` → `web/public/models/`, `mode_vectors.json` → `web/scripts/` (parity test) | CPU |
| `05_operator` | Fourier Neural Operator on a regional grid (Open-Meteo CAMS + ERA5, no keys) + toy simulator | `delhi/operator.meta.json` (scores, decision: off); weights `operator.pt` kept out of git | GPU (T4) |
| `06_evaluation` | — (evaluation) baselines B0–B4 (persistence, climatology, seasonal AR, XGBoost, LSTM, station graph network) vs Sora with layers off, calibration of map/dose ranges and "chance it's lower", sampler error structure, travel-mode model vs speed rule | `reports/evaluation_delhi.json`; error structure into `delhi/*_correction.meta.json` | GPU (T4), ~70 min |
| `07_station_errors` | learned station error model (6 pollutants × 2 bases, gated), GP length of local errors (calibration-gated), low-cost / unverified sensor calibration, screening and station-layer test | `delhi/*_station_error.{json,ubj}` (bases that passed), `delhi/lowcost_calibration.json`, error structure in the metas, `reports/wave2_errors_delhi.json` | GPU (T4), ~25 min |
| `08_street_layer` | R-LINE station table and test against station errors, street-network GNN emulating R-LINE, land-use regression retry with WorldCover, Open Buildings (streamed) and R-LINE | `reports/wave2_street_delhi.json`, `delhi/street_gnn.pt` | GPU (T4), ~30 min |
| `09_physics` | EDGAR emission inversion (sector × season, against stations), physics-informed operator vs data-only (ablation A2) | `delhi/emissions_posterior.json`, `reports/wave2_physics_delhi.json` | GPU (T4), ~10 min |
| `10_personal_and_events` | personal twin's routine model on GeoLife (held-out days vs two baselines), trade-off learning (synthetic people), event attribution 2025–26, episodes and sensor faults (each base's spread measured) | `reports/wave3_delhi.json`, `innovation_sigma` in the metas | GPU (T4), ~25 min (GeoLife download) |

## Running

1. VS Code extensions: **Jupyter** (Microsoft) and **Colab** (Google).
2. Open a notebook → **Select Kernel → Colab → New Colab Server** (pick a GPU for `05`–`10`).
3. Run the first cell every session: it clones this repo onto the Colab machine and mounts Google Drive.
4. Code changes under `sora/` reach Colab through GitHub: commit and push, then rerun the first cell (it pulls).

Files are kept in `MyDrive/sora/{data,models}` when Drive mounts. If it doesn't (Drive mounting is limited in the VS Code
extension), use the extension's **Mount Google Drive to Server** command, or the files stay on the Colab machine
until it stops: copy them out before closing.

Copy finished models into this repo's `models/` folder (same layout) and commit the JSON files. Keep `.onnx` files over
~50 MB out of git (GitHub release asset); `.pt` checkpoints stay on Drive.
