# Trained models

Produced by `notebooks/` and loaded by the server. Layout:

```
models/
├── manifest.json                 # every model: version, city, pollutant, training period, sha256 per file
├── delhi/                        # one folder per city
│   ├── pm25_correction.json      # XGBoost (booster.save_model) · + pm25_correction.meta.json
│   ├── no2_correction.json · o3_correction.json (+ .meta.json)
│   ├── conformal.json            # calibrated error ranges per lead hour
│   ├── lur.json                  # land-use regression coefficients
│   └── operator.onnx             # neural operator (T1) · + operator.meta.json
├── mode_model.json               # travel mode from GPS, runs on the phone
└── reports/baselines.json        # B0–B3 comparison (evaluation only)
```
