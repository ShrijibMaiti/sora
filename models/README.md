# Trained models

Produced by `notebooks/` on Colab, loaded by the server (`sora/field/correction.py`). A model is applied only when its
`.meta.json` says `"use": true` (offline gate: beats raw CAMS by ≥10% on the newest 3 months and ≥5% at unseen
stations) **and** the daily live check (`sora/field/live_check.py`) finds it beating CAMS at the stations.
`error_structure` in each meta (how errors hang together, for the sampler) is re-measured in notebook 06 on the field as served.
`recent_bias` and `local_bias` in each meta hold the backtested network-bias and station-layer settings and whether they help;
`delhi/lur.json` is the street layer (fitted, no signal in Delhi, `use: false`).
`delhi/operator.meta.json` holds the neural operator's scores (notebook 05; not used: it lost the decision test).
The travel-mode model runs in the browser, so it lives in `web/public/models/mode_model.json` (notebook 04).

```
models/
├── delhi/                        # one folder per city
│   ├── pm25_correction.ubj       # XGBoost model (binary JSON) · + pm25_correction.meta.json: features, splits,
│   ├── pm10 · no2 · o3 · co · so2#   test metrics vs baselines, unseen-station test, conformal ranges, error structure
└── reports/
    ├── baselines_delhi.json      # all pollutants vs raw CAMS, linear fix, climatology, persistence (notebook 02)
    ├── evaluation_delhi.json     # 1–72 h benchmark B0–B6 vs Sora's layers, calibration, travel mode (notebook 06)
    └── ablations_delhi.json      # planner on real trips with each layer off (sora/eval/ablations.py)
```

Retrain: notebook 01 (CPCB years + newest months from OpenAQ), then 02; copy `models/` back and commit.
