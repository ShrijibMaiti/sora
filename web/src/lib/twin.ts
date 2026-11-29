/* The personal digital twin, on this device only (spec §27; nothing here is sent anywhere except the learned trade-off
   number, as an optional plan parameter). Mirrors sora/personal/{patterns,preferences,closed_loop}.py and
   sora/mobility/stay_points.py; web/scripts/twin_vectors.json (written by the Python side) checks they agree.

   - Routine: stays from recorded fixes → places (150 m) → trips between places → for a day, each trip seen before with
     the share of past same-weekday days that had it (backing off to weekdays / weekends) and its median departure.
   - Trade-off: a logit model of the options someone set reminders for gives κ, the % less exposure an extra minute
     must buy (grid posterior, log-normal prior at the planner's default).
   - Closed loop: planned trips (reminders) matched with recorded ones give typical lateness, which moves reminders
     earlier. */
import { metres, type Fix } from './track.ts'; // .ts: Node runs this file directly in npm test

export const STAY_M = 150, STAY_S = 600, GAP_S = 1200, PLACE_M = 150, MIN_SAME = 3, P_MIN = 0.5;
export const KEEP_DAYS = 84;
const TZ_H = 5.5;

export type Stay = { start: number; end: number; lat: number; lon: number }; // unix seconds
export type Visit = Stay & { place: number };
export type Trip = { from: number; to: number; dep: number; day: string; weekday: number }; // dep: minutes of local day
export type Predicted = { from: number; to: number; p: number; dep: number; spread: number };

/** Stay points (Li et al. 2008), as stay_points.stays: positions are the mean of the stay's fixes. Times in seconds. */
export function stays(fx: { t: number; lat: number; lon: number }[]): Stay[] {
  const out: Stay[] = [];
  let i = 0;
  while (i < fx.length) {
    let j = i;
    while (j + 1 < fx.length && metres(fx[i], fx[j + 1]) <= STAY_M && fx[j + 1].t - fx[j].t <= GAP_S) j++;
    if (fx[j].t - fx[i].t >= STAY_S) {
      const s = fx.slice(i, j + 1);
      out.push({ start: fx[i].t, end: fx[j].t, lat: s.reduce((a, x) => a + x.lat, 0) / s.length, lon: s.reduce((a, x) => a + x.lon, 0) / s.length });
      i = j + 1;
    } else i++;
  }
  return out;
}

/** Greedy place clustering in time order (duration-weighted centres), as patterns.places. Mutates `centres`. */
export function assignPlaces(st: Stay[], centres: [number, number, number][]): Visit[] {
  return st.map((r) => {
    const w = Math.max(r.end - r.start, 1);
    let k = -1, best = Infinity;
    centres.forEach((c, i) => { const d = metres({ lat: c[0], lon: c[1] }, r); if (d < best) { best = d; k = i; } });
    if (k >= 0 && best <= PLACE_M) {
      const c = centres[k];
      centres[k] = [(c[0] * c[2] + r.lat * w) / (c[2] + w), (c[1] * c[2] + r.lon * w) / (c[2] + w), c[2] + w];
    } else { k = centres.length; centres.push([r.lat, r.lon, w]); }
    return { ...r, place: k };
  });
}

const local = (s: number) => new Date((s + TZ_H * 3600) * 1000);

/** Trips between consecutive visits at different places (≤ 3 h apart), as patterns.trips. */
export function trips(v: Visit[]): Trip[] {
  const s = [...v].sort((a, b) => a.start - b.start), out: Trip[] = [];
  for (let i = 0; i + 1 < s.length; i++) {
    const a = s[i], b = s[i + 1];
    if (a.place === b.place || b.start - a.end > 3 * 3600) continue;
    const d = local(a.end);
    out.push({ from: a.place, to: b.place, dep: d.getUTCHours() * 60 + d.getUTCMinutes(), day: d.toISOString().slice(0, 10), weekday: (d.getUTCDay() + 6) % 7 });
  }
  return out;
}

const median = (a: number[]) => { const s = [...a].sort((x, y) => x - y), n = s.length; return n % 2 ? s[(n - 1) / 2] : (s[n / 2 - 1] + s[n / 2]) / 2; };
function pct(a: number[], q: number) { // numpy linear percentile
  const s = [...a].sort((x, y) => x - y), pos = (s.length - 1) * q / 100, lo = Math.floor(pos), hi = Math.ceil(pos);
  return s[lo] + (s[hi] - s[lo]) * (pos - lo);
}

/** Predicted trips for `day` (YYYY-MM-DD, local) from earlier trips, as patterns.predict. */
export function predict(history: Trip[], day: string, pMin = P_MIN): Predicted[] {
  const wd = (new Date(day + 'T00:00:00Z').getUTCDay() + 6) % 7;
  const days = new Map<string, number>();
  history.forEach((t) => { if (t.day < day) days.set(t.day, t.weekday); });
  const grp = (w: number) => (w >= 5 ? 'weekend' : 'weekday');
  const same = [...days].filter(([, w]) => w === wd).map(([d]) => d);
  const pool = new Set(same.length >= MIN_SAME ? same : [...days].filter(([, w]) => grp(w) === grp(wd)).map(([d]) => d));
  if (!pool.size) return [];
  const by = new Map<string, Trip[]>();
  history.filter((t) => pool.has(t.day)).forEach((t) => { const k = t.from + '>' + t.to; by.set(k, [...(by.get(k) ?? []), t]); });
  const out: Predicted[] = [];
  for (const g of by.values()) {
    const p = new Set(g.map((t) => t.day)).size / pool.size;
    if (p < pMin) continue;
    const deps = g.map((t) => t.dep);
    out.push({ from: g[0].from, to: g[0].to, p: Math.round(p * 1000) / 1000, dep: Math.floor(median(deps)), spread: deps.length > 1 ? Math.trunc(pct(deps, 75) - pct(deps, 25)) : 0 });
  }
  return out.sort((a, b) => a.dep - b.dep);
}

/* ---------- trade-off (preferences.py) ---------- */
export const BETA = 0.15, DEFAULT_KAPPA = 10 / 15, PRIOR_SD = 1, MIN_CHOICES = 5;
export const GRID = Array.from({ length: 61 }, (_, i) => Math.exp(Math.log(0.05) + (i * (Math.log(5) - Math.log(0.05))) / 60));
const lse = (a: number[]) => { const m = Math.max(...a); return m + Math.log(a.reduce((s, x) => s + Math.exp(x - m), 0)); };
export function prior(): number[] {
  const lp = GRID.map((k) => -0.5 * ((Math.log(k) - Math.log(DEFAULT_KAPPA)) / PRIOR_SD) ** 2), z = lse(lp);
  return lp.map((x) => x - z);
}
/** One choice: options as [dose reduction %, extra minutes], `chosen` the index acted on. */
export function update(lp: number[], options: [number, number][], chosen: number): number[] {
  const next = lp.map((x, g) => {
    const u = options.map(([d, m]) => BETA * (d - GRID[g] * m));
    return x + u[chosen] - lse(u);
  });
  const z = lse(next);
  return next.map((x) => x - z);
}
export function summary(lp: number[], n: number) {
  let c = 0;
  const cum = lp.map((x) => (c += Math.exp(x)));
  const q = (p: number) => GRID[Math.min(cum.findIndex((x) => x >= p) === -1 ? GRID.length - 1 : cum.findIndex((x) => x >= p), GRID.length - 1)];
  const r = (x: number) => Math.round(x * 1000) / 1000;
  return { kappa: r(q(0.5)), lo: r(q(0.1)), hi: r(q(0.9)), n, use: n >= MIN_CHOICES };
}

/* ---------- closed loop (closed_loop.py) ---------- */
export const MATCH_MIN = 90, NEAR_M = 500, HALF_LIFE = 8, MAX_LEAD_MIN = 20;
type LL = { lat: number; lon: number };
export type Planned = { dep: number; minutes: number; o: LL; d: LL };
export type Actual = { start: number; end: number; o: LL; d: LL };
export type Loop = { delay_min: number; ratio: number; n: number };
const r1 = (x: number) => Math.round(x * 10) / 10;
export function match(pl: Planned, actual: Actual[]): { delay_min: number; ratio: number } | null {
  let best: { delay_min: number; ratio: number } | null = null;
  for (const a of actual) {
    const delay = (a.start - pl.dep) / 60;
    if (Math.abs(delay) > MATCH_MIN || metres(pl.o, a.o) > NEAR_M || metres(pl.d, a.d) > NEAR_M) continue;
    if (!best || Math.abs(delay) < Math.abs(best.delay_min)) best = { delay_min: r1(delay), ratio: Math.round(((a.end - a.start) / 60 / Math.max(pl.minutes, 1)) * 1000) / 1000 };
  }
  return best;
}
export function loopUpdate(s: Loop | null, m: { delay_min: number; ratio: number }): Loop {
  const st = s ?? { delay_min: 0, ratio: 1, n: 0 }, a = st.n ? 1 - 0.5 ** (1 / HALF_LIFE) : 1;
  return { delay_min: Math.round(((1 - a) * st.delay_min + a * m.delay_min) * 100) / 100, ratio: Math.round(((1 - a) * st.ratio + a * m.ratio) * 1000) / 1000, n: st.n + 1 };
}
export const reminderLead = (s: Loop | null) => (!s || s.n < 3 ? 0 : Math.min(Math.max(s.delay_min, 0), MAX_LEAD_MIN));

/* ---------- storage: the twin's state in this browser ---------- */
export const TWIN_KEY = 'sora.twin';
export type TwinState = {
  centres: [number, number, number][]; visits: Visit[]; lastFix: number; // lastFix: end of the newest final stay (s)
  choices: { n: number; lp: number[] }; loop: Loop | null; planned: Planned[];
};
const empty = (): TwinState => ({ centres: [], visits: [], lastFix: 0, choices: { n: 0, lp: prior() }, loop: null, planned: [] });
export function readTwin(): TwinState {
  try { const s = JSON.parse(localStorage.getItem(TWIN_KEY) || 'null'); return s ? { ...empty(), ...s } : empty(); } catch { return empty(); }
}
export function saveTwin(s: TwinState) { try { localStorage.setItem(TWIN_KEY, JSON.stringify(s)); } catch { /* private mode */ } }

/** Fold recorded fixes into the twin. A stay is final once it ended 3 h before the newest fix (it can't grow any more);
    final stays become visits exactly once (places learn from each stay once), 12 weeks are kept, and planned trips
    whose time has passed are matched against the recorded trips (the closed loop). */
export function ingest(s: TwinState, fixes: Fix[], nowMs = Date.now()): TwinState {
  if (!fixes.length) return s;
  const newest = fixes[fixes.length - 1].t / 1000, finalBefore = newest - 3 * 3600;
  const all = stays(fixes.map((f) => ({ t: f.t / 1000, lat: f.lat, lon: f.lon })));
  const fresh = all.filter((x) => x.end < finalBefore && x.start > s.lastFix);
  const centres = s.centres.map((c) => [...c] as [number, number, number]);
  const cut = nowMs / 1000 - KEEP_DAYS * 86400;
  const visits = [...s.visits, ...assignPlaces(fresh, centres)].filter((v) => v.end >= cut);
  const lastFix = fresh.length ? Math.max(s.lastFix, ...fresh.map((x) => x.end)) : s.lastFix;  // newest final stay
  const actual: Actual[] = visits.slice(1).map((b, i) => ({ start: visits[i].end, end: b.start, o: visits[i], d: b })).filter((x) => x.end - x.start <= 3 * 3600);
  let loop = s.loop;
  const pending: Planned[] = [];
  for (const p of s.planned) {
    if (p.dep + (p.minutes + MATCH_MIN) * 60 > lastFix) { pending.push(p); continue; } // its trip may not be final yet
    const m = match(p, actual);
    if (m) loop = loopUpdate(loop, m);
  }
  return { ...s, centres, visits, lastFix, loop, planned: pending.filter((p) => p.dep > cut) };
}

/** Remember an acted-on choice (a reminder for one option): updates the trade-off and queues the trip for the loop. */
export function recordChoice(s: TwinState, options: [number, number][], chosen: number, planned?: Planned): TwinState {
  return { ...s, choices: { n: s.choices.n + 1, lp: update(s.choices.lp, options, chosen) }, planned: planned ? [...s.planned, planned].slice(-30) : s.planned };
}

/** Tomorrow's (or any day's) likely trips with place positions, for Insights and routine-based suggestions. */
export function routineFor(s: TwinState, day: string) {
  return predict(trips(s.visits), day).map((p) => ({ ...p, o: s.centres[p.from], d: s.centres[p.to] }));
}
