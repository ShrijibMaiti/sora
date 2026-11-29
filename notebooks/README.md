# Training notebooks (Google Colab from VS Code)

Run in order. Each notebook is thin: the real code lives in `sora/` (e.g. `sora/field/correction.py`), so it is tested
and shared with the server.

| Notebook | Trains | Output (in `models/`) | Runtime |
|---|---|---|---|
| `01_data_prep` | — (data) | `data/{city}_hourly.parquet` | CPU |
| `02_field_correction` | XGBoost correction of CAMS, conformal ranges, baselines B0–B3 | `{city}/{pollutant}_correction.json` + `.meta.json`, `{city}/conformal.json`, `reports/baselines.json` | CPU |
| `03_lur` | land-use regression (street level) | `{city}/lur.json` | CPU |
| `04_mode_inference` | walk / bike / bus / car / train from GPS | `mode_model.json` | CPU |
| `05_operator` | Geo-FNO neural operator | `{city}/operator.onnx` + `.meta.json` | GPU (T4) |

## Running

1. VS Code extensions: **Jupyter** (Microsoft) and **Colab** (Google).
2. Open a notebook → **Select Kernel → Colab → New Colab Server** (pick a GPU only for `05`).
3. Run the first cell every session: it clones this repo onto the Colab machine and mounts Google Drive.
4. Code changes under `sora/` reach Colab through GitHub: commit and push, then rerun the first cell (it pulls).

Files are kept in `MyDrive/sora/{data,models}` when Drive mounts. If it doesn't (Drive mounting is limited in the VS Code
extension), use the extension's **Mount Google Drive to Server** command, or the files stay on the Colab machine
until it stops: copy them out before closing.

Copy finished models into this repo's `models/` folder (same layout) and commit the JSON files. Keep `.onnx` files over
~50 MB out of git (GitHub release asset); `.pt` checkpoints stay on Drive.
