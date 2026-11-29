# Trained models

Produced by `notebooks/` on Colab, loaded by the server (`sora/field/correction.py`). A model is applied only when its
`.meta.json` says `"use": true` (offline gate: beats raw CAMS by ≥10% on the newest 3 months and ≥5% at unseen
stations) **and** the daily live check (`sora/field/live_check.py`) finds it beating CAMS at the stations.
`error_structure` in each meta (how errors hang together, for the sampler) is re-measured in notebook 06 on the field as served.
`recent_bias` and `local_bias` in each meta hold the backtested network-bias and station-layer settings and whether they help;
`delhi/lur.json` is the street layer (fitted, no signal in Delhi, `use: false`).
`delhi/operator.meta.json` holds the neural operator's scores (notebook 05; not used: it lost the decision test).
`delhi/{pollutant}_station_error.json` is the learned station error model's backtest per base (notebook 07); a `.ubj` is shipped only for the bases whose backtest passed (`use: true`), and only those replace the fading-average station layer.
`delhi/lowcost_calibration.json` lists the screened low-cost and unverified sensors and the station-layer test that lets them feed the PM2.5 station layer; `delhi/emissions_posterior.json` holds EDGAR's sector maps and the scalings fitted against stations (notebook 09); `delhi/street_gnn.pt` is the street GNN (not used: R-LINE didn't pass at stations; .pt files stay out of git, rerun notebook 08).
`delhi/met_climatology.json` is the typical mixing height by season and IST hour at the stations (ERA5 2025–26; `python -m sora.events.attribution <grid.npz>`), the baseline event attribution compares each forecast day with; `innovation_sigma` in each meta is the served forecast's measured spread per base, which scales the episode detector (notebook 10).
The travel-mode model runs in the browser, so it lives in `web/public/models/mode_model.json` (notebook 04).

```
models/
├── delhi/                        # one folder per city
│   ├── pm25_correction.ubj       # XGBoost model (binary JSON) · + pm25_correction.meta.json: features, splits,
│   ├── pm10 · no2 · o3 · co · so2#   test metrics vs baselines, unseen-station test, conformal ranges, error structure
└── reports/
    ├── baselines_delhi.json      # all pollutants vs raw CAMS, linear fix, climatology, persistence (notebook 02)
    ├── evaluation_delhi.json     # 1–72 h benchmark B0–B6 vs Sora's layers, calibration, travel mode (notebook 06)
    ├── ablations_delhi.json      # planner on real trips with each layer off (sora/eval/ablations.py)
    ├── uncertainty_sources_delhi.json  # Sobol shares of trip-dose uncertainty on real trips, by mode
    ├── wave2_errors_delhi.json   # station error model, GP length, sensors (notebook 07)
    ├── wave2_street_delhi.json   # R-LINE test, street GNN, LUR retry (notebook 08)
    ├── wave2_physics_delhi.json  # emission inversion, physics-informed operator (notebook 09)
    └── wave3_delhi.json          # personal routine, trade-off learning, attribution, episodes (notebook 10)
```

Retrain: notebook 01 (CPCB years + newest months from OpenAQ), then 02 (corrections), 06 (evaluation, error structure), 07 (station errors, sensors), 09 (emission inversion), 10 (episode spreads); 05 and 08 are research layers that stay off. The mixing-height climatology: `python -m sora.events.attribution data_cache/training/grid_*.npz`. Copy `models/` back and commit.
