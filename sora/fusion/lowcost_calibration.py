"""Low-cost and unverified sensors (spec §12.3, observation operator y = g(RH; θ)·C + b; Wave 2).

OpenAQ lists, besides Delhi's ~40 reference monitors, outdoor AirGradient sensors (Plantower optical counters) and
newer government sensors not flagged as reference monitors. Optical counters read high in humid air (particles
swell with water), so a raw reading isn't a concentration. Fitted here against the nearest reference station, on
co-located hours:

- "raw": the reading as is;
- "epa": the US EPA's national correction for Plantower sensors, 0.524·PM − 0.0862·RH + 5.75 (no local fit);
- "linear_rh": a + b·PM + c·RH + d·PM·RH (local fit);
- "hygroscopic": PM / (1 + κ·RH/(100 − RH)) × b + a (κ-Köhler growth, local fit of κ, a, b).

Scored leave-one-sensor-out (every fitted model is judged on a sensor it never saw), at hours both report. The
reference is a nearby station, not the same spot, so part of the remaining error is real spatial difference.
"""
import os
import time

import numpy as np
import pandas as pd

API = "https://api.openaq.org/v3"
MAX_KM = 2.5            # co-location radius to the nearest reference station
RH_MAX = 99.0
MODELS = ("raw", "epa", "linear_rh", "hygroscopic")
KAPPAS = np.r_[0, np.geomspace(0.01, 1.5, 40)]


def _client():
    import httpx
    return httpx.Client(base_url=API, headers={"X-API-Key": os.environ["OPENAQ_API_KEY"]}, timeout=60)


def sensors(bbox) -> pd.DataFrame:
    """Outdoor non-reference locations with PM2.5 and humidity: id, name, kind, lat, lon, pm25 / rh sensor ids."""
    s, w, n, e = bbox
    with _client() as c:
        locs = c.get("/locations", params={"bbox": f"{w},{s},{e},{n}", "limit": 1000}).json()["results"]
    rows = []
    for l in locs:
        if l.get("isMonitor"):
            continue
        inst = " ".join(i.get("name", "") for i in l.get("instruments") or [])
        if "ONE" in inst:  # AirGradient ONE is the indoor model
            continue
        ids = {x["parameter"]["name"]: x["id"] for x in l.get("sensors", [])}
        if "pm25" not in ids or "relativehumidity" not in ids:
            continue
        rows.append({"id": l["id"], "name": l["name"], "kind": "low-cost" if "AirGradient" in inst else "unverified government",
                     "lat": l["coordinates"]["latitude"], "lon": l["coordinates"]["longitude"],
                     "pm25_sensor": ids["pm25"], "rh_sensor": ids["relativehumidity"]})
    return pd.DataFrame(rows)


def hours(sensor_id: int, start: str, end: str, pause: float = 1.1) -> pd.Series:
    """Hourly means for one OpenAQ sensor (UTC, hour start), fetched a month at a time (deep pages time out)."""
    out = {}
    edges = list(pd.date_range(pd.Timestamp(start).normalize(), pd.Timestamp(end), freq="MS", tz="UTC"))
    edges = [pd.Timestamp(start)] + [e for e in edges if e > pd.Timestamp(start)] + [pd.Timestamp(end)]
    with _client() as c:
        for a, b in zip(edges, edges[1:]):
            page = 1
            while True:
                for attempt in range(8):
                    r = c.get(f"/sensors/{sensor_id}/hours", params={"datetime_from": a.isoformat(), "datetime_to": b.isoformat(),
                                                                     "limit": 1000, "page": page})
                    if r.status_code in (408, 429) or r.status_code >= 500:
                        time.sleep(5 * (attempt + 1))
                        continue
                    r.raise_for_status()
                    break
                else:  # the API keeps failing on this window: skip it (a gap) rather than lose the sensor
                    break
                res = r.json()["results"]
                for x in res:
                    out[pd.Timestamp(x["period"]["datetimeFrom"]["utc"])] = x["value"]
                time.sleep(pause)  # 60 requests a minute
                if len(res) < 1000:
                    break
                page += 1
    return pd.Series(out, dtype=float).sort_index()


def colocate(sens: pd.DataFrame, readings: dict, ref: pd.DataFrame) -> pd.DataFrame:
    """Rows sensor, time, pm (raw), rh, ref (nearest reference station's PM2.5 that hour), km to it.
    readings: {sensor id: DataFrame(time, pm, rh)}; ref: training rows station, time, lat, lon, obs_pm25."""
    from ..geo import haversine_m
    st = ref.groupby("station")[["lat", "lon"]].first()
    out = []
    for _, s in sens.iterrows():
        d = np.array([haversine_m(s.lat, s.lon, a, b) for a, b in zip(st.lat, st.lon)]) / 1000
        j = int(d.argmin())
        if d[j] > MAX_KM or s.id not in readings:
            continue
        r = ref[ref.station == st.index[j]][["time", "obs_pm25"]].rename(columns={"obs_pm25": "ref"})
        m = readings[s.id].merge(r, on="time").dropna()
        m = m[(m.rh >= 0) & (m.rh <= RH_MAX) & (m.pm >= 0) & (m.ref > 0)]
        out.append(m.assign(sensor=s.id, name=s["name"], kind=s.kind, km=round(float(d[j]), 2), station=st.index[j]))
    return pd.concat(out, ignore_index=True) if out else pd.DataFrame()


def _design(pm, rh):
    return np.c_[np.ones(len(pm)), pm, rh, pm * rh]


def fit(model: str, pm, rh, ref) -> dict:
    pm, rh, ref = (np.asarray(x, float) for x in (pm, rh, ref))
    if model in ("raw", "epa"):
        return {"model": model}
    if model == "linear_rh":
        beta, *_ = np.linalg.lstsq(_design(pm, rh), ref, rcond=None)
        return {"model": model, "beta": beta.round(6).tolist()}
    best = None
    for k in KAPPAS:  # hygroscopic: grid over κ, least squares for (a, b)
        dry = pm / (1 + k * rh / (100 - np.minimum(rh, RH_MAX)))
        A = np.c_[np.ones(len(dry)), dry]
        ab, *_ = np.linalg.lstsq(A, ref, rcond=None)
        sse = float(np.sum((A @ ab - ref) ** 2))
        if best is None or sse < best[0]:
            best = (sse, k, ab)
    return {"model": model, "kappa": round(float(best[1]), 4), "a": round(float(best[2][0]), 4), "b": round(float(best[2][1]), 4)}


def apply(m: dict, pm, rh) -> np.ndarray:
    pm, rh = np.asarray(pm, float), np.asarray(rh, float)
    if m["model"] == "raw":
        out = pm
    elif m["model"] == "epa":
        out = 0.524 * pm - 0.0862 * rh + 5.75
    elif m["model"] == "linear_rh":
        out = _design(pm, rh) @ np.asarray(m["beta"])
    else:
        out = m["a"] + m["b"] * pm / (1 + m["kappa"] * rh / (100 - np.minimum(rh, RH_MAX)))
    return np.clip(out, 0, None)


def evaluate(pairs: pd.DataFrame, kind: str) -> dict:
    """Leave-one-sensor-out scores for each model on one kind of sensor."""
    d = pairs[pairs.kind == kind]
    sens = sorted(d.sensor.unique())
    out = {}
    for model in MODELS:
        pred = np.full(len(d), np.nan)
        for s in sens:
            held = (d.sensor == s).to_numpy()
            if len(sens) > 1:
                m = fit(model, d.pm[~held], d.rh[~held], d.ref[~held])
            else:
                m = fit(model, d.pm[held], d.rh[held], d.ref[held])  # one sensor: in-sample (flagged below)
            pred[held] = apply(m, d.pm[held], d.rh[held])
        err = pred - d.ref.to_numpy()
        per = {int(s): round(float(np.mean(np.abs(err[(d.sensor == s).to_numpy()]))), 2) for s in sens}
        out[model] = {"mae": round(float(np.mean(np.abs(err))), 2), "bias": round(float(np.mean(err)), 2),
                      "r2": round(float(1 - np.mean(err ** 2) / np.var(d.ref)), 3), "mae_by_sensor": per}
    out["sensors"], out["hours"] = len(sens), int(len(d))
    out["leave_one_sensor_out"] = len(sens) > 1
    out["ref_mae_floor_note"] = "reference is the nearest station, up to 2.5 km away"
    return out


def layer_test(ref_obs, ref_base, ref_ll, sen_obs, sen_base, sen_ll, prm: dict, test_mask, near_km: float = 3.0,
               lead_h: int = 5) -> dict:
    """Would these sensors help the station layer (field/recent_bias.py, local part) where it matters?

    At every reference station within near_km of a sensor, the station layer's forecast `lead_h` hours ahead is
    built from the OTHER reference stations (as for any place without its own station), then from the other
    stations plus the sensors; both are scored against the station's own readings on the test hours. All arrays are
    (T, n) hourly; *_base is the served forecast there; prm: the layer's half_life_h, length_km, shrink, rho."""
    from ..field.train_correction import km_matrix
    from .errors import ewm_hours
    R = np.c_[np.log1p(ref_obs) - np.log1p(ref_base), np.log1p(np.clip(sen_obs, 0, None)) - np.log1p(sen_base)]
    nr = ref_obs.shape[1]
    E = ewm_hours(R, prm["half_life_h"])
    with np.errstate(invalid="ignore"):
        A = E - np.nanmean(E[:, :nr], 1, keepdims=True)                 # beyond the reference network's mean
    lat = np.r_[ref_ll[0], sen_ll[0]]
    lon = np.r_[ref_ll[1], sen_ll[1]]
    D = km_matrix(lat, lon)
    W = np.exp(-(D ** 2) / (2 * prm["length_km"] ** 2))
    targets = [i for i in range(nr) if (D[i, nr:] <= near_km).any()]
    shift = lambda M: np.r_[np.full((lead_h, M.shape[1]), np.nan), M[:-lead_h]]
    out = {"stations": len(targets), "lead_h": lead_h}
    for name, cols in (("references only", np.arange(nr)), ("references + sensors", np.arange(len(lat)))):
        maes = []
        for i in targets:
            c = cols[cols != i]
            a = shift(A[:, c])
            ok = np.isfinite(a)
            est = (np.where(ok, a, 0) @ W[i, c]) / (ok @ W[i, c] + prm["shrink"])
            pred = ref_base[:, i] * np.exp(est * prm["rho"] ** lead_h)
            m = test_mask & np.isfinite(pred) & np.isfinite(ref_obs[:, i])
            maes.append((np.abs(pred[m] - ref_obs[m, i]).sum(), m.sum()))
        out[name] = round(float(sum(x for x, _ in maes) / max(1, sum(n for _, n in maes))), 3)
    none = [(np.abs(ref_base[test_mask, i] - ref_obs[test_mask, i])[np.isfinite(ref_obs[test_mask, i])]) for i in targets]
    out["no station layer"] = round(float(np.mean(np.concatenate(none))), 3) if none else None
    out["gain"] = round(1 - out["references + sensors"] / out["references only"], 4) if out["references only"] else 0.0
    return out


MAX_BIAS = 20.0            # µg/m³ against the nearest reference station: beyond this a sensor is misplaced or broken
MIN_HOURS = 1000
SAME_SITE_KM = 0.1         # closer than this it is a reference station under another name
GATE = 0.02                # the station layer must improve ≥ 2% at nearby reference stations, at every lead
LEADS = (1, 5, 24)


def screen(sens: pd.DataFrame, readings: dict, obs: pd.DataFrame, st: pd.DataFrame) -> list[dict]:
    """Per sensor: nearest reference station, distance, hours, mean bias and MAE against it, and whether it passes.
    readings: {id: Series (hourly UTC) PM2.5}; obs: hourly reference PM2.5 (time × station); st: station lat/lon."""
    from ..geo import haversine_m
    out = []
    for s in sens.itertuples():
        if s.id not in readings:
            continue
        d = np.array([haversine_m(s.lat, s.lon, a, b) for a, b in zip(st.lat, st.lon)]) / 1000
        j = int(d.argmin())
        m = pd.concat([readings[s.id], obs[st.index[j]]], axis=1, join="inner").dropna()
        bias = float((m.iloc[:, 0] - m.iloc[:, 1]).mean()) if len(m) else float("nan")
        row = {"id": int(s.id), "name": s.name, "kind": s.kind, "lat": float(s.lat), "lon": float(s.lon),
               "nearest_station": st.index[j], "km": round(float(d[j]), 2), "hours": int(len(m)), "bias": round(bias, 1),
               "mae": round(float((m.iloc[:, 0] - m.iloc[:, 1]).abs().mean()), 1) if len(m) else None}
        row["use"] = bool(d[j] >= SAME_SITE_KM and len(m) >= MIN_HOURS and abs(bias) <= MAX_BIAS)
        out.append(row)
    return out


def build(sens: pd.DataFrame, readings: dict, obs: pd.DataFrame, cams: pd.DataFrame, st: pd.DataFrame, prm: dict,
          test_days: int = 91) -> dict:
    """Screen the sensors, then the station-layer test with the ones that pass; the file the live layer reads."""
    rows = screen(sens, readings, obs, st)
    keep = [r for r in rows if r["use"]]
    times = obs.index
    test = np.asarray(times >= times.max() - pd.Timedelta(days=test_days))
    result = {"sensors": rows, "model": "raw (AirGradient corrects upstream; no local fit beat raw out of sample)", "use": False}
    if keep:
        so = np.stack([readings[r["id"]].reindex(times).to_numpy() for r in keep], 1)
        sb = np.stack([cams[r["nearest_station"]].to_numpy() for r in keep], 1)   # same CAMS cell as the station
        sll = (np.array([r["lat"] for r in keep]), np.array([r["lon"] for r in keep]))
        tests = {f"lead_{L}h": layer_test(obs.to_numpy(), cams.to_numpy(), (st.lat.to_numpy(), st.lon.to_numpy()), so, sb, sll,
                                          prm, test, lead_h=L) for L in LEADS}
        result["layer_test"] = tests
        result["use"] = bool(all(t["gain"] >= GATE for t in tests.values()) and tests["lead_1h"]["stations"] >= 2)
    return result


def live_sensors(city: str) -> list[dict]:
    """Sensors the station layer may use (models/{city}/lowcost_calibration.json), or [] when the gate failed."""
    import json
    from ..field import correction
    try:
        data = json.loads((correction.MODELS / city / "lowcost_calibration.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [s for s in data.get("sensors", []) if s.get("use")] if data.get("use") else []
