# Sora — Urban Personal Exposure Digital Twin

Sora estimates the air pollution **you** breathe, not just the city's air quality: it combines a 0–72 h PM2.5 forecast
with where you go, when, how you travel and the buildings you spend time in, then suggests routes, departure times
and day plans that lower your dose, with an honest confidence for each suggestion.

- Source of truth: [`docs/sora_master_spec.md`](docs/sora_master_spec.md). Section numbers (§) below refer to it.
- API between `web/` and `sora/api/`: [`docs/api_contract.md`](docs/api_contract.md).
- Design system: [`web/DESIGN.md`](web/DESIGN.md).
- Tiers: **T0** MVP · **T1** Competition · **T2** Research.

## Status

**Live for Delhi, Kolkata, Mumbai and Chennai; the ML layers are trained and evaluated for Delhi** (the other three
run on raw CAMS). Everything in the spec is either built or documented as not built with the reason
(`docs/evaluation_report.md` §9). The full evaluation is in **[`docs/evaluation_report.md`](docs/evaluation_report.md)**.

| Area | What works |
|---|---|
| Forecast | Hourly 0–72 h fields for PM2.5, PM10, NO₂, O₃, SO₂ and CO from the CAMS global forecast (Open-Meteo) on a 12×12 grid, rebuilt just after every hour. Where a station-trained correction is beating CAMS, it is applied (see CAMS correction); otherwise raw CAMS with a fixed log-normal band. Labelled degradation **L3** (spec §39: the fallback forecast): no live station assimilation or street-scale downscaling yet. |
| CAMS correction (ML, T0) | XGBoost per pollutant learns how far CPCB stations are from CAMS from all six CAMS pollutants, the weather, the time and the place (`field/correction.py`, trained in `notebooks/02` on Colab with `field/train_correction.py`). Delhi, trained on CPCB 2022–2025 + OpenAQ 2026, rows weighted by recency, tested on the newest 3 months (Aug 24 – Nov 22, 2026): MAE vs raw CAMS −19% PM2.5, −44% PM10, −33% NO₂, −78% O₃, −24% CO, −60% SO₂, and better than a linear fix and climatology for all six; 90% ranges calibrated on held-out station-hours. A model is applied only if it passed that offline gate **and** beat CAMS at the stations over the last 72 h in the daily live check (`field/live_check.py`, needs `OPENAQ_API_KEY`): on 29 Nov 2026 five did, PM2.5 did not (CAMS was accurate that week), so PM2.5 serves raw CAMS until it wins again. Corrected fields carry their measured error structure for the sampler. Every hour the forecast is also scaled by the network's recent city-wide error (`field/recent_bias.py`: latest OpenAQ readings vs what the served base said, an EWMA fading with lead time); backtested on Aug–Nov 2026 it cut PM2.5 error 5–11% on top of the model (13–20% on raw CAMS) and PM10 9%, did nothing for NO₂/CO (local errors), so it is used only where its backtest passed. Trip and day doses also get a **station layer** at exact points (`field/point_layers.py`): each station's own recent error beyond the network's, spread over 0.25–1 km and fading with lead; backtested at stations 1 h ahead it cut error 28% NO₂, 31% SO₂, 15% CO, 14% PM2.5, 15% PM10 on top of the model, with no harm between stations (O₃ failed and stays off); where the learned station error model did better it replaces the fading average, and screened sensors join the PM2.5 layer (Wave 2, below). A **street layer** (land-use regression on main-road features, `notebooks/03`, `field/lur.py`) was fitted and found no signal at Delhi's 40 stations (CV R² ≈ 0), so it is off. Station readings reach OpenAQ ~4 h late, so live gains are nearer the backtests' 3–6 h figures. |
| Alerts | Stagnant air (low mixing height + calm wind), rain washout, smoke from upwind fires (forecast + FIRMS), festival smoke from a calendar (Diwali, Bhogi; `events/calendar.py`, extend yearly), **episodes** when the station network reads well off the forecast as served (`events/episodes.py`, each base's spread measured; isolated faulty stations are kept out of the station layer), and **what drives each forecast day's PM2.5** (local sources, upwind crop burning, air from beyond the region, and how the mixing compares with a typical day; `events/attribution.py`). |
| India AQI | CPCB NAQI (2014) for the city by IST day from all six forecasts (24 h / highest 8 h averaging, AQI = highest sub-index), with the chance of each category from the joint field samples (`field/aqi.py`, `GET /api/aqi`, shown on Live). |
| Stations, fires | OpenAQ station status and NASA FIRMS fires on the map when their keys are set. Shown, not assimilated. |
| Trip planning | Routes on the OSM road network × departure times in your window, dose over a common window (indoors before and after included), 128 shared field samples for every range and "chance it's lower" (spec §23, §24, §31). Options compete on a risk-aware dose (mean + CVaR, §31.2); arrival deadlines must hold on 9 days in 10 given each mode's travel-time spread (§31.3); the full Pareto front, a robustness margin (§31.5–31.6) and a breakdown of where the dose comes from (§22.4) come with every plan. Plans follow the pollutant on the map: NO₂, O₃, SO₂, CO and PM10 use their own near-road, indoor and in-vehicle factors (§22.5). |
| Exposure model | Indoor air follows the dynamic mass-balance model (§21.3): it lags outdoor air by 25–70 min depending on the building, so short peaks are blunted indoors. Breathing rates by activity (§22.2). |
| Explanations | Template sentences built only from computed numbers (`assistant/explain.py`): why the recommendation wins, which road matters most, how robust the advice is, arrival confidence. |
| Metro | Real lines from OpenStreetMap route relations in every city: walk or auto to the station, rides, changes at interchanges, walk or auto at the end (mixed-mode), with a dose for each ride and wait. Typical speeds and waits, not the timetable. |
| Day planning | Whole-day schedule (07:00–23:00): alternative places and departure shifts within your extra-travel budget, scored on the same risk-aware dose (spec §25). Each leg can use its own mode (car to college, metro home). Type your day in words ("home till 8:30, college 9 to 5, gym at 6 for an hour, then home") and a parser fills the stops (`assistant/nl_interface.py`, `POST /api/parse`; no language model, never guesses a place). |
| What if | Leave later, change mode, change destination / building, stay in during the peak, with the building's lag in the reasoning (spec §26). |
| Places | Featured places and an example trip and day per city; search over ~2,500 OSM neighbourhoods, stations, destinations and roads, served by Sora's own API. |
| Web app | Landing page, map app (Live, Trip, Day, What if, Insights), `/styleguide`. Insights shows the days you planned and, if you turn it on, the trips you actually made while Sora was open: stays and moves from GPS, each 10-minute stretch of a move labelled walk / cycle / bus / car or auto / metro or train by a small model that runs in the browser (notebook 04: gradient-boosted trees trained on GeoLife thinned like the phone records, 75.6% accurate on people it never saw, walk-vs-vehicle 90.6% against the old speed rule's 87.8%; Beijing data, so autos and two-wheelers mostly read as cars), with a rough dose per mode; both stay on your device only. A **personal twin** learns from those recordings and from the options you act on, on the device only (`web/src/lib/twin.ts`, mirrored and evaluated in `sora/personal/`): your usual trips by weekday ("tomorrow around 08:30: home → college"), how many minutes you trade for less exposure (then used by the planner), and how late you usually leave (reminders come that much earlier); routine-based suggestions follow the same §28.2 rule. WCAG 2.1 AA clean (axe) on every screen, dark and light, desktop and phone. |
| Installable + offline | Web app manifest and service worker (`web/public/sw.js`): installable, works offline on the last saved forecast and says so; trip and day planning need a connection. |
| Notifications | Opt-in, in settings: alerts for the city (smoke, stagnant air, festivals, episodes) and suggestions for your saved trip and your usual trips (spec §28.2: ≥15% lower, ≥80% likely, at most one a day), delivered by Web Push even when Sora is closed. Reminder texts and your trip stay on the device; the server keeps only where to push and when (`sora/push.py`). |
| Ops | One process serves API + app, gzip, security headers (CSP with hashed inline script, no framing), per-IP rate limits, `/api/health`, `/api/metrics` (Prometheus), Docker image. CI runs backend tests, the web build, the Docker build, and the browser smoke and accessibility tests on synthetic data (`SORA_FAKE_DATA=1`). |

**Evaluation (Delhi, notebook 06, `sora/eval/`, report `models/reports/evaluation_delhi.json`).** One task for every model: forecast each station's reading 1–72 h ahead from what is known at issue time (station readings 4 h late), test months Aug 24 – Nov 22, 2026.

| MAE at the stations, 1 h / 24 h / 72 h | PM2.5 µg/m³ | NO₂ µg/m³ | CO mg/m³ |
|---|---|---|---|
| Persistence (B0) | 33.9 / 42.0 / 51.3 | 15.7 / 16.7 / 18.2 | 0.64 / 0.70 / 0.76 |
| Raw CAMS (B6) | 44.2 / 44.3 / 44.5 | 24.8 / 24.8 / 24.7 | 0.70 / 0.70 / 0.70 |
| Best station-history model (LSTM per station, B3) | 26.0 / 29.7 / 34.8 | 10.3 / 11.9 / 13.3 | 0.38 / 0.44 / 0.48 |
| **Sora as served** (correction + network bias + station layer) | 27.9 / 31.0 / 34.0 | 12.1 / 12.7 / 13.3 | 0.44 / 0.47 / 0.51 |

Sora as served beats raw CAMS at every lead for all six pollutants (24–78%) and beats persistence, climatology and a seasonal AR. **At the stations themselves**, models fed each station's own history (XGBoost, LSTM, a station graph network) are 3–17% better at short leads (O₃: 40–76%, where Sora has no live layer); Sora catches up by 72 h. Sora needs a value everywhere, not just at 40 stations, so these are not drop-in replacements; carrying the LSTM's skill into the station layer is Wave 2 work. Long leads flatter every model that reads the CAMS and weather for the target hour: the archives hold near-analysis values, not 72 h-old forecasts, so the served ranges keep widening past 24 h. Layers switched off one at a time: the correction is worth 6–13% for PM2.5 and 23–68% for the other pollutants; the network bias 5–10% for PM up to 24 h, nothing by 72 h; the station layer 9–30% up to 24 h (measured at the stations it learns from, its best case; O₃ has none).

Calibration (test months, at the stations): served 90% map ranges cover 90–93% up to 24 h (CO 86%, SO₂ 89%); re-fitting them per lead did not help, so they are unchanged. The production sampler was re-checked end to end and fixed: it now draws lopsided bands from p05 and p95 and lets each place's error fade hour to hour (measured, `rho_local`). 90% dose ranges now cover 86–92% (CO was 61%), and "chance it's lower" between now and 3 h later is honest (ECE 0.04–0.07, was 0.09–0.21; between two places 0.02–0.09). Corrected ranges are applied in the log1p space they were measured in. Travel mode on GeoLife, unseen people: exposure factor off by 18% with the model vs 32% with the old speed rule. Planner ablations on 24 real Delhi trips (`models/reports/ablations_delhi.json`): the station layer changes the recommended option in 38% of PM2.5 plans and 50% of NO₂ plans, the NO₂ correction in 54%; the dynamic indoor model moves doses 3–10% but rarely changes the advice.

**Wave 2 (Delhi, notebooks 07–09; every layer gated on held-out data, off where it didn't pass).**

- **Learned station error model** (`fusion/errors.py`): a gradient-boosted forecast of the served forecast's error at each station from its recent errors, the target hour's served value and the city weather, trained on errors that are out of sample at every hour (cross-fitted correction, all seasons). It replaces the station layer's fading average where it beat it on the test months without harming places between stations. In use: PM2.5 and SO₂ on both bases, NO₂ and CO when they serve raw CAMS. PM2.5 on today's live base: 1 h MAE 28.3 against 29.8 for the fading average, 24 h 31.6 against 34.0. Off: PM10, O₃, and NO₂/CO on the corrected base, where the fading average stays better. Live state, features and serving are tested for parity with training.
- **Sensors** (`fusion/lowcost_calibration.py`): OpenAQ lists 3 outdoor AirGradient sensors and 9 government sensors not flagged as reference monitors. AirGradient readings are already corrected upstream (no local humidity model beat raw on unseen sensors; the EPA formula made them worse). Screening drops misplaced or broken ones (bias > 20 µg/m³ to the nearest station, a duplicate of a station, too few hours), leaving 9. Added to the PM2.5 station layer, they cut error 3.9–4.5% at the 4 reference stations within 3 km of them (1–24 h ahead, stations left out), so they feed it live, never the city-wide bias.
- **Uncertainty**: local errors can be spatially correlated (`uncertainty/gp_sampler.py`, exponential correlation fitted on station errors, ~7.6 km). That improved "chance it's lower" between nearby places only for NO₂, so it is used for NO₂ alone. Every plan now says where its dose uncertainty comes from (Sobol shares, `uncertainty/sobol.py`, `uncertainty_sources` in `/api/plan`): on 24 real Delhi trips, PM2.5 is 73–82% the city-wide forecast error, NO₂ 58–67% local error (`models/reports/uncertainty_sources_delhi.json`).
- **Street layer, physics**: R-LINE line-source dispersion (`sim/rline.py`) over a 240-scenario ensemble gives each station an hourly road contribution; it does not explain station errors (gain ≤ 0.1%, correlation ≈ 0.01), so the street layer stays off. The street-network GNN (`gnn/street_gnn.py`, flux form) reproduces R-LINE on tiles it never saw (Spearman 0.84) 74× faster; not used, since R-LINE itself didn't pass. Land-use regression retried with ESA WorldCover land cover, Google Open Buildings footprints and the R-LINE contribution: still no signal (CV R² ≤ 0.01).
- **Emission inversion** (`physics/inversion.py`): EDGAR v8.1 PM2.5 sectors carried to the stations by the mixed-layer equation with ERA5 winds and mixing height, scaled per sector and season (Bayesian, non-negative). The posterior predicts the daily station mean on the newest 91 days better than the inventory (MAE 35.8 vs 41.5 µg/m³). Crop burning is scaled up 1.8× after the monsoon and 2.7× in winter. Residential and industry share cells and can't be told apart (posterior correlation −0.96); maps in `models/delhi/emissions_posterior.json`.
- **Physics-informed operator** (`physics/pde.py`, `closure.py`): the regional FNO trained with the §14.1 PDE residual (learned emissions near the inversion posterior, lifetime, washout, diffusion, a learned closure). Better than data-only at every lead from 6 h: 4% at 48–72 h with all training months, 9–12% at 24–72 h with a quarter of them, with a lower PDE residual. The operator stays off: notebook 05's decision test (moving the correction downwind lost by 12–24%) isn't flipped by a 4% better emulator.
- **Hard constraint**: PM2.5 ≤ PM10 in every served cell and hour (`physics/constraints.py`); today's forecast needed it in 0.3% of cell-hours.

Research layer (T1), built and evaluated, not used: a Fourier Neural Operator (`sora/operator/`, notebook 05, no API keys: CAMS + ERA5 on a 9 × 10 grid around Delhi from Open-Meteo, plus a toy physics simulator `sora/sim/toy_mixed_layer.py`). It emulates CAMS's evolution better than persistence at every lead (3 h: 7.7 vs 10.7 µg/m³, 72 h: 20.2 vs 27.6), but moving today's station correction downwind lost to Sora's decaying correction (24 h: 42.4 vs 37.2): CAMS's error over Delhi is a persistent bias, not a passing plume. Scores in `models/delhi/operator.meta.json`.

**Wave 3 (Delhi, notebook 10).** India AQI with category chances; event attribution from the inversion's emissions and the forecast weather (modelled vs observed daily PM2.5 correlate at 0.83 over 2025–26; local sources 51–63% in Oct–Feb, air from beyond the region 74–81% in the monsoon; crop burning certainly understated without daily fire data); episodes and sensor faults (PM2.5: ~3% of test hours in episodes, about one a week; faults 0.01–1.2% of station-hours); the personal twin (on GeoLife's held-out days its routine predictions are right 48% of the time against 2% for repeating yesterday or last week; a learned trade-off predicts the next choice of someone who values time differently from the default better: 57% vs 48%); a typed-plan parser.

Not built, by design or for lack of access, with what stands in (details in `docs/evaluation_report.md` §9): WRF-Chem and PALM-4U ensembles (HPC), SIRANE (closed source; R-LINE and the street GNN instead), satellite NO₂/AOD (accounts), live traffic (provider key), a measurement campaign (instruments; screened OpenAQ sensors instead), a generative residual sampler (no dense truth to train it; parametric + GP sampler, calibrated), Geo-FNO (one regular grid suffices), map matching (not needed for mode-level dose), an LLM language layer (optional per ADR-014; rule-based parser and templates instead).

Shortcuts the answers state in their caveats: fixed microenvironment, near-road, indoor and speed priors instead of
fitted values and live traffic; one travel-time spread per mode; metro at typical speeds and waits, not the timetable; field uncertainty
from calibrated station errors where corrected (a fixed prior otherwise), not an ensemble; robustness as one uniform perturbation, not per-region sensitivities.

## Run

Development (two terminals):

```
pip install -e ".[dev]"
uvicorn sora.api.main:app --reload            # API on :8000. First start fetches CAMS (~10 s), the OSM road graph (~40 s)
                                              # and the OSM place names (~40 s); the OSM files are cached in data_cache/
cd web; npm install
$env:VITE_USE_MOCK='false'; npm run dev       # app on :5173 against the API (omit the variable for the in-browser mock)
pytest                                        # backend tests on synthetic data, no network
cd web; npm test; cd ..                       # on-device logic (trip recording), Node 22.18+
```

Production, one process serving the API and the built app (`/`, `/app`, `/styleguide`, `/api/*`):

```
cd web; npm ci; npm run build; cd ..
uvicorn sora.api.main:app --host 0.0.0.0 --port 8000
python scripts/smoke.py http://localhost:8000  # release check in a real browser (pip install -e ".[e2e]"; playwright install chromium)
```

Docker: `docker build -t sora .` then `docker run -p 8000:8000 -v sora-data:/data sora`. `/api/health` returns 200
while every live city has a field to serve, and the image's HEALTHCHECK uses it.

`npm run dev` uses the in-browser mock (Delhi demo data); production builds call the real API. Override either with
`VITE_USE_MOCK=true|false`.

| Variable | Default | Purpose |
|---|---|---|
| `OPENAQ_API_KEY` | unset | Station status on the map and the daily live check that switches the CAMS correction on ([free key](https://explore.openaq.org/register)); without it the forecast stays raw CAMS |
| `FIRMS_MAP_KEY` | unset | Active fires and the upwind-smoke alert ([free key](https://firms.modaps.eosdis.nasa.gov/api/map_key/)) |
| `SORA_CACHE` | `data_cache/` (`/data` in Docker) | OSM road graph and place-name cache |
| `SORA_WEB_DIST` | `web/dist` | Built web app to serve; nothing is served if the folder is missing |
| `SORA_LOG_LEVEL` | `INFO` | Python log level |
| `SORA_VAPID_SUBJECT` | `mailto:push@sora.invalid` | Contact the push services see (VAPID `sub`): set your site URL or a contact address in production. The key pair is created in `SORA_CACHE` on first use; keep that folder |
| `SORA_TRUST_PROXY` | unset | `1` behind a reverse proxy: rate limits use `X-Forwarded-For`, HSTS follows `X-Forwarded-Proto` |
| `SORA_METRICS_TOKEN` | unset | If set, `/api/metrics` needs `Authorization: Bearer <token>` |
| `SORA_RATE_LIMIT` | on | `off` disables rate limits (tests) |
| `SORA_FAKE_DATA` | unset | `1` serves synthetic, deterministic data with no network (CI browser tests) |

CI (`.github/workflows/ci.yml`): backend tests, web typecheck and build, Docker build, and an `e2e` job that serves the
built app on synthetic data and runs `scripts/smoke.py` (every screen + offline) and `scripts/a11y.py` (WCAG 2.1 AA).

### Hosting

**Live:** web app **https://sora-beta-lime.vercel.app** (Vercel), API https://sora-api-clvg.onrender.com (Render),
state in Supabase Postgres. Pushing to `main` redeploys both.

| Piece | Where | Config |
|---|---|---|
| Web app (`web/`) | Vercel, Hobby | `web/vercel.json` (written by `scripts/vercel_config.py`): `/api/*` forwarded to Render, the backend's security headers and CSP hash |
| API (Docker image) | Render, free, Singapore | `render.yaml`; listens on `$PORT`; secrets set in Render: `OPENAQ_API_KEY`, `FIRMS_MAP_KEY`, `SORA_DATABASE_URL` |
| State | Supabase Postgres, free | private schema `sora`: live-check verdict, stations' recent errors, push key, push subscriptions (`sora/kv.py`, `sora/push.py`); files when `SORA_DATABASE_URL` is unset |
| Keep-alive | GitHub Actions | `.github/workflows/keepalive.yml` pings the API every 10 min 05:30–00:30 IST (free instance hours are shared across the Render workspace) |

Free-plan limits: the API sleeps when not pinged (first request after that takes ~1 min) and its disk is wiped on
each deploy (road graph, places and transit are fetched again from OpenStreetMap on start, ~1 min). `SORA_DATABASE_URL`
must be the transaction pooler (port 6543) with the password URL-encoded. Any other container host works the same way.
Before a public launch, move map tiles from tile.openstreetmap.org (light use only) to a keyed tile provider and add
it to the CSP in `sora/api/middleware.py` (then rerun `scripts/vercel_config.py`).

## API

All under `/api`, JSON; full shapes and error codes in [`docs/api_contract.md`](docs/api_contract.md).

| Endpoint | |
|---|---|
| `GET /cities` | Cities, status, field and routable extents |
| `GET /places?city=` | Featured places + the example trip and day |
| `GET /search?city=&q=` | Place search (OSM names, roads, featured places) |
| `GET /field?city=&pollutant=` | 0–72 h field: median, 90% band, wind, stations, fires, data status |
| `GET /events?city=` | Forecast alerts |
| `POST /plan` | Route × departure options for one trip |
| `POST /day` | Optimized whole day |
| `POST /counterfactual` | "What if" on a trip |
| `GET /health` | Uptime check |

Adding a city: add it to `sora/config.py` `CITIES` (with `built=False` it shows as Preview), then its `PLACES` and
`EXAMPLES` (take coordinates from the OSM extract the server caches in `data_cache/places_{city}.json`), then set
`built=True`. Tests check every featured place is routable, every example uses featured places, and no place key
repeats across cities.

## File tree

Every file is implemented (●); what the spec has that isn't built is listed in `docs/evaluation_report.md` §9.

```text
sora/
├── README.md · pyproject.toml · Dockerfile · .dockerignore
├── .github/workflows/ci.yml          ● tests, web build, Docker build
├── docs/                             spec, API contract, evaluation report, original plan, session history
├── notebooks/                        ● 01–10: data, models and evaluations (Colab); see notebooks/README.md
├── models/                           ● trained models, metas and reports (see models/README.md)
│
├── sora/                             ── backend + ML (Python) ──
│   ├── config.py                     ● cities, featured places, example trip/day, constants   §3.3
│   ├── geo.py                        ● distances, projections
│   ├── pipeline.py                   ● hourly refresh of field, road graph, place index       §18.2
│   ├── push.py                       ● Web Push store (SQLite) and sender (wake-ups, alerts)  §28
│   ├── fake.py                       ● synthetic data for tests and SORA_FAKE_DATA=1
│   │
│   ├── data/                         L1 ingestion                                              §11
│   │   ├── openmeteo.py              ● CAMS PM2.5 + ERA5/IFS met (point API)                    T0
│   │   ├── openaq.py                 ● station status + hourly PM2.5 (OpenAQ v3)                T0
│   │   ├── qc.py                     ● range / stuck / spike checks                             §12.4  T0
│   │   ├── osm.py                    ● road network, place names, metro lines (Overpass)        T0
│   │   ├── fires.py                  ● FIRMS active fires                                       §11.3
│   │   ├── training.py               ● CPCB years, OpenAQ recent months, CAMS/ERA5 history (notebook 01)
│   │   ├── inventories.py            ● EDGAR v8.1 PM2.5 by sector, regridded (inversion prior)  §11.4
│   │   └── buildings.py              ● WorldCover land cover, Open Buildings footprints (LUR retry) §11.6
│   │
│   ├── fusion/                       L2                                                        §12.3
│   │   ├── errors.py                 ● learned station error model (replaces the fading average where better)
│   │   └── lowcost_calibration.py    ● low-cost / unverified sensors: calibration, screening, station-layer test
│   ├── representation/               L3                                                        §13
│   │   ├── road_graph.py             ● OSM graph as arrays, snapping, scipy shortest paths
│   │   ├── places.py                 ● place search index (featured + OSM names + roads)
│   │   ├── street.py                 ● main-road features around any point (LUR)               §15.2
│   │   └── transit.py                ● metro network: stations, lines, rides, interchanges     §23.6
│   │
│   ├── field/                        T0 field model                                            §43
│   │   ├── forecast.py               ● 0–72 h fields, six pollutants (CAMS, L3), cache, backoff  §18
│   │   ├── correction.py · train_correction.py · live_check.py · recent_bias.py  ● CAMS correction + network bias §43
│   │   ├── point_layers.py · lur.py   ● station layer and street layer for the planner's doses   §15.2
│   │   └── aqi.py                    ● India NAQI by day with category chances (/api/aqi)      §18.5
│   │
│   ├── physics/                      ● PDE residual, learned closure, PM2.5 ≤ PM10 constraint, emission inversion  §14, §16
│   ├── operator/                     ● regional FNO (notebook 05) + physics-informed training (notebook 09), off  §17
│   ├── sim/                          ● R-LINE line sources + scenario ensemble, toy mixed-layer simulator  §11.8
│   │
│   ├── uncertainty/                  L6                                                        §19
│   │   ├── ensemble.py               ● joint field samples: lopsided bands, city + local error with measured memory
│   │   ├── conformal.py · coverage.py · calibration.py  ● ranges, coverage, CRPS, reliability, ECE
│   │   └── gp_sampler.py · sobol.py  ● spatially correlated local errors; Sobol shares of a dose's uncertainty
│   │
│   ├── events/                       abnormal episodes                                         §30
│   │   ├── detect.py                 ● stagnation, rain, upwind-smoke alerts from forecasts
│   │   ├── calendar.py               ● festival smoke alerts (Diwali, Bhogi dates table)
│   │   ├── episodes.py               ● episodes and sensor faults from station innovations     §30.3
│   │   └── attribution.py            ● what drives each forecast day's PM2.5 (sources, mixing)  §30.4
│   │
│   ├── mobility/                     L7                                                        §20
│   │   ├── travel_time.py            ● travel-time spread by mode, late-arrival risk
│   │   ├── mode_inference.py         ● travel mode from GPS windows (notebook 04)
│   │   └── stay_points.py            ● stay points, the phone's rule (GeoLife evaluation)
│   │
│   ├── exposure/                     L8                                                        §21–22
│   │   ├── microenv.py               ● modes, buildings, breathing rates, near-road priors
│   │   ├── dose.py                   ● inhaled dose on samples, indoor dwell
│   │   ├── indoor.py                 ● dynamic mass-balance indoor model (lag, F_inf)
│   │   └── attribution.py            ● dose by indoor time, walking, named road
│   │
│   ├── decision/                     L9                                                        §23–26, §31
│   │   ├── routing.py                ● route × departure planning (/api/plan)
│   │   ├── schedule.py               ● whole-day optimization (/api/day)
│   │   ├── counterfactual.py         ● what-if engine (/api/counterfactual)
│   │   ├── confidence.py             ● paired P(improvement), bands, "not reliably different"
│   │   ├── risk.py                   ● risk-aware dose (mean + CVaR)
│   │   └── voi.py                    ● robustness margin of a recommendation (Pareto front lives in routing.py)
│   │
│   ├── assistant/                    L10                                                       §28–29
│   │   ├── explain.py                ● template explanations and caveats
│   │   └── nl_interface.py           ● typed day / trip → the planner's form (/api/parse)      §29.5
│   ├── personal/                     ● routine, trade-off, closed loop (mirrored on the device) §27
│   ├── baselines/                    ● persistence, climatology, seasonal AR, XGBoost, LSTM     §35
│   ├── gnn/                          ● station graph network (B4), street-network GNN emulating R-LINE (flux form)
│   ├── eval/                         ● splits, metrics, benchmark panel, calibration study, ablations  §34–37
│   │
│   └── api/                          FastAPI                                                   §41.2
│       ├── main.py                   ● app, errors, /health, /metrics, serves web/dist, pipeline + push loops
│       ├── middleware.py             ● security headers (CSP), rate limits, metrics
│       ├── schemas.py                ● request models, contract errors
│       └── routes/field.py (field, aqi) · events.py · plan.py (plan, day, what-if) · places.py (places, search, parse) · push.py   ●
│
├── scripts/
│   ├── smoke.py                      ● end-to-end browser check: every screen, offline mode
│   ├── a11y.py                       ● WCAG 2.1 AA audit (axe-core), dark/light, desktop/phone
│   ├── build_city.py                 ● fetch a city's road graph, places, metro and main roads
│   └── cpcb_stations.py · openaq_units.py  ● station list and OpenAQ unit factors (data prep)
│
├── tests/                            ● synthetic data (sora/fake.py), no network
│   ├── conftest.py · test_api.py · test_decision.py · test_pipeline.py · test_places.py · test_dose.py · test_ops.py
│   ├── test_eval.py · test_uncertainty.py · test_ablations.py   benchmark, calibration, ablations
│   ├── test_station_error.py · test_sensors.py · test_street.py · test_physics.py   Wave 2
│   ├── test_aqi.py · test_attribution.py · test_personal.py · test_nl.py · test_qc.py   Wave 3
│   └── test_operator.py · test_correction.py · test_recent_bias.py · test_mode.py · test_training.py
│
└── web/                              ── Frontend (Vite + React 18 + TypeScript + Leaflet) ──
    ├── package.json · tsconfig.json · vite.config.ts · index.html · scripts/spa-routes.mjs · scripts/make_icons.py
    ├── public/sw.js · manifest.webmanifest · icons/   service worker (offline, push), install manifest
    ├── DESIGN.md · README.md
    └── src/
        ├── main.tsx · App.tsx                         "/" landing, "/app" application, "/styleguide"
        ├── design/tokens.css                          design tokens (source of truth)
        ├── landing/Landing.tsx · landing.css          landing page; live preview via the API
        ├── state/store.tsx                            app state, API loading, places, plan/day/what-if runners,
        │                                              on-device history, reminders
        ├── api/types.ts · client.ts · mock.ts         API layer; mock = in-browser backend for `npm run dev`
        ├── data/sora.ts                               UI constants (AQI, modes, routes) + Delhi demo data and model
        │                                              behind the mock and the fail-safes
        ├── lib/field.ts · time.ts · layout.ts         field sampling, IST times, layout geometry
        ├── lib/device.ts                              service worker, on-device storage, Web Push
        ├── lib/track.ts · recorder.ts                 on-device trip recording: stays, modes (model), dose (npm test)
        ├── lib/twin.ts                                personal twin on the device: routine, trade-off, closed loop
        │                                              (parity with sora/personal via scripts/twin_vectors.json)
        ├── styleguide/Styleguide.tsx                  design system page
        └── components/
            ├── Chrome.tsx · MapView.tsx · MapChrome.tsx · SidePanel.tsx · Overlays.tsx · Icon.tsx
            ├── Insights.tsx                           planned-day history, recorded trips, your routine, suggestions (on device)
            └── panels/LivePanel.tsx (India AQI, events) · TripPanel.tsx · DayPanel.tsx (type your day) · WhatIfPanel.tsx · shared.tsx
```
