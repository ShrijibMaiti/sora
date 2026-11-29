# Sora — final evaluation report (Delhi, ML waves 1–3)

Every number here comes from a file in `models/reports/` or a model meta in `models/delhi/`, produced by the
notebooks in `notebooks/` (run on Colab, outputs saved in the notebooks). Data: CPCB stations 2022-08 → 2025-12 and
OpenAQ 2026 (40 Delhi reference stations), CAMS and ERA5 via Open-Meteo, EDGAR v8.1, GeoLife, OSM, ESA WorldCover,
Google Open Buildings. **Test months: 2026-08-24 → 2026-11-22**, never used for fitting or tuning anything reported
on them. Kolkata, Mumbai and Chennai run the same app on raw CAMS; none of the models below was trained for them.

**Rule used throughout:** a layer is switched on only if it beats what is served without it on held-out data
(the gate is stated per layer) and, where it acts between stations, does no harm there. Layers that didn't pass are
off and stay documented with their scores.

## 1. What is served, layer by layer

| Layer | Status | Evidence (test months unless stated) | Source |
|---|---|---|---|
| CAMS correction (XGBoost, 6 pollutants) | On where the daily live check passes (29 Nov: 5 of 6; PM2.5 off that week) | MAE vs raw CAMS −19% PM2.5, −44% PM10, −33% NO₂, −78% O₃, −24% CO, −60% SO₂; unseen stations −5% or better | `baselines_delhi.json`, metas |
| Network bias (city-wide recent error) | On for PM2.5, PM10 | −5–11% PM2.5, −9% PM10 at 1 h on top of the model | metas `recent_bias` |
| Station layer, fading average | On where it beats nothing and the learned model doesn't beat it | −14% PM2.5, −28% NO₂, −31% SO₂, −15% CO at stations, no harm between | metas `local_bias` |
| Learned station error model | On: PM2.5 and SO₂ (both bases), NO₂ and CO on raw CAMS | PM2.5 raw-CAMS base 1 h 28.3 vs 29.8 (fading avg) vs 36.4 (none); 24 h 31.6 vs 34.0 | `wave2_errors_delhi.json` |
| Screened sensors in the PM2.5 station layer | On (9 of 14 sensors) | −3.9 to −4.5% at the 4 reference stations within 3 km, 1–24 h | `lowcost_calibration.json` |
| Street layer (LUR, R-LINE, street GNN) | Off | No signal at stations (LUR CV R² ≤ 0.01; R-LINE gain ≤ 0.1%) | `wave2_street_delhi.json` |
| Neural operator (FNO, physics-informed) | Off | Moving the correction downwind loses to the decaying correction by 12–24% | `operator.meta.json`, `wave2_physics_delhi.json` |
| PM2.5 ≤ PM10 constraint | On | Needed in 0.3% of cell-hours of a live forecast | `physics/constraints.py` |

## 2. Forecast skill at the stations (Wave 1 benchmark)

One task for every model: each station's reading 1–72 h ahead from what is known at issue time (readings 4 h late).

| MAE, 1 h / 24 h / 72 h | PM2.5 µg/m³ | NO₂ µg/m³ | CO mg/m³ |
|---|---|---|---|
| Persistence | 33.9 / 42.0 / 51.3 | 15.7 / 16.7 / 18.2 | 0.64 / 0.70 / 0.76 |
| Raw CAMS | 44.2 / 44.3 / 44.5 | 24.8 / 24.8 / 24.7 | 0.70 / 0.70 / 0.70 |
| LSTM per station (best station-history baseline) | 26.0 / 29.7 / 34.8 | 10.3 / 11.9 / 13.3 | 0.38 / 0.44 / 0.48 |
| Sora as served in Wave 1 | 27.9 / 31.0 / 34.0 | 12.1 / 12.7 / 13.3 | 0.44 / 0.47 / 0.51 |
| + learned station error model (Wave 2, corrected base) | 27.5 / 30.0 / — | (fading avg kept) | (fading avg kept) |

Sora beats raw CAMS by 24–78% at every lead for all six pollutants. At the stations themselves, models fed each
station's history remain 3–17% better at short leads; the learned station error model closes part of that gap for
PM2.5 and SO₂. Sora must give a value everywhere, not only at 40 stations, which is where the station-history models
can't follow. Long leads flatter every model that reads target-hour CAMS and weather: the archives hold near-analysis
values, not 72 h-old forecasts.

## 3. Uncertainty — calibrated at every level

| Check | Result |
|---|---|
| 90% map ranges at stations, ≤ 24 h | 90–93% covered (CO 86%, SO₂ 89%) |
| 90% dose ranges (production sampler) | 86–92% covered after the split log-normal fix (CO was 61%) |
| "Chance it's lower", now vs 3 h later | ECE 0.04–0.07 after local errors got their own memory (was 0.09–0.21) |
| "Chance it's lower", one place vs another | ECE 0.02–0.09; correlated local errors (GP, 7.6 km) adopted for NO₂ only, where near pairs improved |
| AQI category chances | from the same joint samples (§18.5), city mean, CPCB NAQI 2014 |
| Where trip-dose uncertainty comes from (Sobol, 24 real trips) | PM2.5: 73–82% city-wide forecast error; NO₂: 58–67% local error |

## 4. Decisions on real trips (planner ablations, 24 Delhi trips)

The station layer changes the recommended option in 38% of PM2.5 plans and 50% of NO₂ plans, the NO₂ correction in
54%; the dynamic indoor model moves doses 3–10% but rarely changes the advice (`ablations_delhi.json`).

## 5. Physics and emissions

- **Emission inversion** (EDGAR v8.1 × season, against the daily station mean): posterior MAE 35.8 vs 41.5 µg/m³ for
  the inventory on held-out days. Crop burning scaled up 1.8× after the monsoon and 2.7× in winter. Residential and
  industry can't be separated (posterior correlation −0.96).
- **Physics-informed operator** (PDE residual of §14.1 in the loss): 4% better than data-only at 48–72 h with all
  training months, 9–12% better at 24–72 h with a quarter of them, lower PDE residual (5.7 vs 6.5 µg m⁻³ h⁻¹).
- **Attribution 2025–26** (forward model + posterior): modelled vs observed daily PM2.5 correlate at 0.83. Local
  sources dominate Oct–Feb (51–63%), air from beyond the region the monsoon (74–81%). Crop burning stays at 2–6% of
  the daily mean: the annual EDGAR fire map on a 44 km grid without daily fire detections certainly understates peak
  burning days. That is the attribution's main limitation (stated in `sora/events/attribution.py`); FIRMS detections would drive it with a key.

## 6. Events

Episodes (the network reading beyond 1.5× the served forecast's spread, 75% of stations agreeing, 3+ hours), with
each base's spread measured on the cal months, on the test months: PM2.5 14 episodes on the corrected base (2.9% of
hours), 10 on raw CAMS (2.0%); NO₂, SO₂ none (their errors are local, not city-wide). Diwali 2026 is not an episode
against the corrected forecast (its Diwali feature expected it); against raw CAMS it is flagged for CO and O₃.
Sensor faults (one station far off while its neighbours aren't): 0.01–1.2% of station-hours, kept out of the station
layer (`wave3_delhi.json`).

## 7. Personal twin (on the device)

- **Routine** (stays → places → weekday frequency model, GeoLife, 29 people with ≥ 28 active days, held-out last
  quarter of their days): when it predicts a trip (p ≥ 0.5) it is right 48% of the time, against 2% for "same as the
  last active day" or "last same weekday"; it predicts few trips (recall 1.5%) because GeoLife people record
  irregularly. Suggestions use p ≥ 0.6, where precision is what matters. Departure error 27 min.
- **Trade-off learning** (synthetic people, known answer): for someone who values time more than the default (κ = 2),
  the learned κ predicts their next choice 57% vs 48% with the default after 40 choices; near the default it neither
  helps nor hurts. The error in κ falls with the number of choices (from a factor 1.6 after 5 choices to 1.1 after 20, for κ = 2).
- **Closed loop**: typical lateness moves reminders earlier (tested on matched plan/trip pairs).
- Parity: the browser's twin reproduces the Python reference exactly (`web/scripts/twin_vectors.json`, `npm test`).

## 8. Travel mode (Wave 1)

GeoLife, people never seen in training: exposure factor off by 18% with the model vs 32% with the speed rule;
75.6% accuracy over five modes.

## 9. Not built, and why

| Spec item | Why not | What stands in |
|---|---|---|
| WRF-Chem / PALM-4U ensembles (§17.4, §11.8) | Need HPC (days of cluster time per run) and emission pre-processing | Toy mixed-layer simulator, R-LINE ensemble, CAMS fields |
| SIRANE (§11.8) | Not open source | R-LINE (open formulation, implemented) and the street GNN |
| Satellite NO₂ / AOD (§11.3) | Need Copernicus / NASA Earthdata accounts (registration failed) | Station network, CAMS (assimilates satellites itself) |
| Live traffic (§11.5) | Commercial provider key | Typical speeds by road class and hour, traffic profile in R-LINE |
| Measurement campaign (§11.9) | Instruments and a field team | Low-cost and unverified sensors from OpenAQ, screened |
| Generative residual sampler (§19.3, ADR-009) | Needs dense truth fields; 40 stations can't train one | Parametric sampler + GP baseline (A7), calibrated end to end |
| Geo-FNO (§17.3) | For irregular multi-city geometry; one regular grid is enough for Delhi | FNO on the regional grid |
| Map matching (§20.4) | Mode-level dose needs no road match; would need the road graph on the device | Mode model + stay/move segmentation on the device |
| LLM language layer (§29.5, optional) | Needs a provider key; ADR-014 makes it optional | Rule-based parser (`/api/parse`) and template explanations |

## 10. How to reproduce

Notebooks 01 → 10 in order (`notebooks/README.md`); Python tests `pytest` (all synthetic, no network); web
`npm test`, `npm run build`; browser `scripts/smoke.py` and `scripts/a11y.py` against `SORA_FAKE_DATA=1`.
