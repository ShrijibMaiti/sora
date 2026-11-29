/* Recording a day on this device (spec §27, §40): GPS fixes → stays and moves → estimated dose. Nothing leaves the device.
   Pure functions only (no imports at runtime), so `npm test` runs them under Node.

   Moves are cut into 10-minute windows and each is classified walk / cycle / bus / car / rail by a small model trained
   on GeoLife (notebook 04, sora/mobility/mode_inference.py: same thinning rule, same features — checked by shared
   test vectors). Without the model, or for a window too short to judge, a speed threshold tells walking from riding.
   shortcut: GeoLife is Beijing, so Delhi's autos and two-wheelers mostly read as "car"; every stay counts as a
   naturally ventilated building; letting people correct labels would do better. */

export type Fix = { t: number; lat: number; lon: number; acc: number }; // t: epoch ms; acc: metres (95%)
export type Mode = 'walk' | 'cycle' | 'bus' | 'car' | 'rail';
export type Kind = 'stay' | Mode | 'vehicle'; // 'vehicle': a ride the speed rule can't name
export type Piece = { kind: Kind; start: number; end: number; lat: number; lon: number; km: number; dose: number };
type Tree = { f: number[]; t: number[]; l: number[]; r: number[]; v: number[] };
export type ModeModel = { classes: Mode[]; features: string[]; lr: number; init: number[]; trees: Tree[][] };

export const STAY_M = 150;          // a stay: within this radius ...
export const STAY_MS = 10 * 60e3;   // ... for at least this long (Li et al. 2008 stay points)
export const GAP_MS = 20 * 60e3;    // no fix for longer than this: unknown, not counted
export const WALK_KMH = 7;          // without a model: faster than this is riding something
export const MAX_ACC_M = 100;       // coarser fixes are dropped
export const WINDOW_S = 600, MIN_WINDOW_S = 240, MIN_FIXES = 4; // as mode_inference.py
// breathing (L/min) and fraction of outdoor air, as the planner uses them (sora/exposure/microenv.py); "car" is car or
// auto (the model can't tell them apart, so between AC car 0.5 and auto 1.1), "vehicle" is an unnamed ride
const VENT: Record<Kind, number> = { stay: 12, walk: 20, cycle: 28, bus: 12, car: 12, rail: 12, vehicle: 12 };
const FACTOR: Record<Kind, number> = { stay: 0.82, walk: 1, cycle: 1, bus: 0.9, car: 0.8, rail: 0.4, vehicle: 0.8 };

export function metres(a: { lat: number; lon: number }, b: { lat: number; lon: number }) {
  const r = Math.PI / 180, x = (b.lon - a.lon) * r * Math.cos(((a.lat + b.lat) / 2) * r), y = (b.lat - a.lat) * r;
  return 6371e3 * Math.hypot(x, y);
}

/** Whether to keep a new fix: accurate enough, and 30 s or 25 m since the last kept one (saves storage). */
export const keep = (prev: Fix | undefined, f: Fix) =>
  f.acc <= MAX_ACC_M && (!prev || f.t - prev.t >= 30e3 || metres(prev, f) >= 25);

/** numpy's default (linear) quantile. */
function quantile(a: number[], q: number) {
  if (!a.length) return 0;
  const s = [...a].sort((x, y) => x - y), h = (s.length - 1) * q, i = Math.floor(h);
  return i + 1 < s.length ? s[i] + (h - i) * (s[i + 1] - s[i]) : s[i];
}

/** Window features, in mode_inference.FEATURES order; mirrors mode_inference.features() formula by formula. */
export function modeFeatures(fx: { t: number; lat: number; lon: number }[]): number[] {
  const t = fx.map((f) => f.t / 1000), R = 6371e3, r = Math.PI / 180;
  const v: number[] = [], d: number[] = [], dts: number[] = [], mid: number[] = [], mx: number[] = [], my: number[] = [];
  const lat0 = fx.reduce((s, f) => s + f.lat, 0) / fx.length, c0 = Math.cos(lat0 * r);
  for (let k = 0; k + 1 < fx.length; k++) {
    const dt = t[k + 1] - t[k];
    if (dt <= 0) continue;
    const m = metres(fx[k], fx[k + 1]);
    d.push(m); dts.push(dt); v.push(m / dt * 3.6); mid.push((t[k] + t[k + 1]) / 2);
    mx.push((fx[k + 1].lon - fx[k].lon) * r * c0 * R); my.push((fx[k + 1].lat - fx[k].lat) * r * R);
  }
  const acc = v.slice(1).map((x, k) => Math.abs(x - v[k]) / ((mid[k + 1] - mid[k]) / 60));
  const head: number[] = [];
  d.forEach((m, k) => { if (m > 10) head.push(Math.atan2(mx[k], my[k]) * 180 / Math.PI); });
  const turn = head.slice(1).map((h, k) => Math.abs((((h - head[k] + 180) % 360) + 360) % 360 - 180));
  const path = d.reduce((s, x) => s + x, 0), T = dts.reduce((s, x) => s + x, 0);
  const net = Math.hypot((fx[fx.length - 1].lon - fx[0].lon) * r * c0 * R, (fx[fx.length - 1].lat - fx[0].lat) * r * R);
  return [
    quantile(v, 0.1), quantile(v, 0.5), quantile(v, 0.9), v.length ? Math.max(...v) : 0, T ? path / T * 3.6 : 0,
    quantile(acc, 0.5), quantile(acc, 0.9),
    T ? dts.reduce((s, x, k) => s + (v[k] < 2 ? x : 0), 0) / T : 0,
    turn.reduce((s, x) => s + x, 0) / Math.max(path / 1000, 0.05), path ? net / path : 0,
  ];
}

/** Raw class scores of the exported gradient-boosted trees (mode_inference.raw_scores). */
export function modeScores(m: ModeModel, x: number[]): number[] {
  const out = [...m.init];
  for (const stage of m.trees) stage.forEach((tr, k) => {
    let n = 0;
    while (tr.l[n] !== -1) n = x[tr.f[n]] <= tr.t[n] ? tr.l[n] : tr.r[n];
    out[k] += m.lr * tr.v[n];
  });
  return out;
}
export const classify = (m: ModeModel, x: number[]): Mode => { const s = modeScores(m, x); return m.classes[s.indexOf(Math.max(...s))]; };

/** [a, b) index ranges of WINDOW_S windows over fixes (seconds); a short tail joins the previous one. */
export function windows(fx: { t: number }[]): [number, number][] {
  if (!fx.length) return [];
  const cuts: [number, number][] = [];
  let a = 0;
  for (let i = 1; i < fx.length; i++) if ((fx[i].t - fx[a].t) / 1000 >= WINDOW_S) { cuts.push([a, i]); a = i; }
  if (cuts.length && (fx[fx.length - 1].t - fx[a].t) / 1000 < MIN_WINDOW_S) cuts[cuts.length - 1][1] = fx.length;
  else cuts.push([a, fx.length]);
  return cuts;
}

/** Stays and moves over time-ordered fixes; `conc(tMs, lat, lon)` gives outdoor µg/m³; `model` names the rides. */
export function segment(fixes: Fix[], conc: (t: number, lat: number, lon: number) => number, model?: ModeModel | null): Piece[] {
  const f = fixes.filter((x) => x.acc <= MAX_ACC_M);
  const stayAt: (number | null)[] = f.map(() => null); // stay id per fix
  let i = 0, id = 0;
  while (i < f.length) {
    let j = i;
    while (j + 1 < f.length && metres(f[i], f[j + 1]) <= STAY_M && f[j + 1].t - f[j].t <= GAP_MS) j++;
    if (f[j].t - f[i].t >= STAY_MS) { for (let k = i; k <= j; k++) stayAt[k] = id; id++; i = j + 1; } else i++;
  }
  // kind of each consecutive pair: stay, or the mode of its move window
  const kinds: (Kind | null)[] = f.slice(1).map((b, k) => {
    const dt = b.t - f[k].t;
    if (dt <= 0 || dt > GAP_MS) return null;
    if (stayAt[k] !== null && stayAt[k] === stayAt[k + 1]) return 'stay';
    return metres(f[k], b) / 1000 / (dt / 3600e3) > WALK_KMH ? 'vehicle' : 'walk';
  });
  for (let k = 0; k < kinds.length;) { // runs of moving pairs → windows → one mode each
    if (kinds[k] === null || kinds[k] === 'stay') { k++; continue; }
    let e = k;
    while (e + 1 < kinds.length && kinds[e + 1] !== null && kinds[e + 1] !== 'stay') e++;
    const run = f.slice(k, e + 2);
    for (const [a, b] of windows(run)) {
      const w = run.slice(a, b); // the window's own fixes, as in training (the pair into the next window keeps this mode)
      const long = w.length >= MIN_FIXES && (w[w.length - 1].t - w[0].t) / 1000 >= MIN_WINDOW_S / 2;
      if (!model || !long) continue; // too short to judge: keep the speed rule's walk / vehicle
      const mode = classify(model, modeFeatures(w));
      for (let q = k + a; q < Math.min(k + b, e + 1); q++) kinds[q] = mode;
    }
    k = e + 1;
  }
  const out: Piece[] = [];
  for (let k = 0; k + 1 < f.length; k++) {
    const kind = kinds[k];
    if (!kind) continue;
    const a = f[k], b = f[k + 1], dt = b.t - a.t, km = metres(a, b) / 1000;
    const lat = (a.lat + b.lat) / 2, lon = (a.lon + b.lon) / 2;
    const dose = conc(a.t + dt / 2, lat, lon) * FACTOR[kind] * VENT[kind] / 1000 * (dt / 60e3);
    const last = out[out.length - 1];
    if (last && last.kind === kind && last.end === a.t) {
      const w = (last.end - last.start) / (last.end - last.start + dt); // running centroid, time-weighted
      Object.assign(last, { end: b.t, km: last.km + km, dose: last.dose + dose, lat: last.lat * w + lat * (1 - w), lon: last.lon * w + lon * (1 - w) });
    } else out.push({ kind, start: a.t, end: b.t, lat, lon, km, dose });
  }
  // a short "walk" between two stays at the same place is GPS jitter: fold it into the stay
  return out.filter((p, k) => !(p.kind === 'walk' && p.end - p.start < 3 * 60e3 && out[k - 1]?.kind === 'stay' && out[k + 1]?.kind === 'stay'));
}
