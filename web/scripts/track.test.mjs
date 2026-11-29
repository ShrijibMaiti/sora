// Unit tests for on-device day recording (src/lib/track.ts). Run: npm test (Node ≥ 22.18 strips the TypeScript types).
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { keep, metres, segment } from '../src/lib/track.ts';

const T0 = Date.parse('2027-01-10T02:30:00Z'); // 08:00 IST
const min = 60e3;
const home = { lat: 28.5677, lon: 77.2433 }, college = { lat: 28.545, lon: 77.1926 };
const fix = (m, p, acc = 15) => ({ t: T0 + m * min, lat: p.lat, lon: p.lon, acc });
const jitter = (p, k) => ({ lat: p.lat + ((k * 7) % 5 - 2) * 1e-4, lon: p.lon + ((k * 3) % 5 - 2) * 1e-4 }); // ≤ ~30 m
const along = (a, b, s) => ({ lat: a.lat + (b.lat - a.lat) * s, lon: a.lon + (b.lon - a.lon) * s });

// 30 min at home, 25 min riding to college (~5.6 km, ~13 km/h), 40 min there
function day() {
  const out = [];
  for (let m = 0; m <= 30; m += 2) out.push(fix(m, jitter(home, m)));
  for (let m = 31; m < 55; m += 1) out.push(fix(m, along(home, college, (m - 30) / 25)));
  for (let m = 55; m <= 95; m += 2) out.push(fix(m, jitter(college, m)));
  return out;
}

test('stays and a ride, in order, with dose', () => {
  const p = segment(day(), () => 100);
  assert.deepEqual(p.map((x) => x.kind), ['stay', 'vehicle', 'stay']);
  assert.ok(metres(p[0], home) < 50 && metres(p[2], college) < 50);
  assert.ok(Math.abs(p[1].km - metres(home, college) / 1000) < 0.3);
  // dose = conc × factor × L/min / 1000 × minutes: home 30 min at 0.82 × 12 L/min at 100 µg/m³ ≈ 29.5 µg
  assert.ok(Math.abs(p[0].dose - 100 * 0.82 * 12 / 1000 * 30) < 1, `${p[0].dose}`);
  assert.ok(p.every((x) => x.dose > 0));
});

test('a walk is slower than 7 km/h; long gaps and coarse fixes are not counted', () => {
  const walk = [0, 5, 10, 15].map((m) => fix(m, along(home, college, m / 60))); // ~5.6 km/h
  assert.deepEqual(segment(walk, () => 50).map((x) => x.kind), ['walk']);
  const gap = [fix(0, home), fix(1, home), fix(60, college), fix(61, college)];
  assert.equal(segment(gap, () => 50).reduce((a, x) => a + (x.end - x.start), 0), 2 * min);
  assert.deepEqual(segment([fix(0, home, 500), fix(5, college, 500)], () => 50), []);
});

test('keep thins fixes to 30 s or 25 m', () => {
  const a = fix(0, home);
  assert.equal(keep(undefined, a), true);
  assert.equal(keep(a, { ...a, t: a.t + 10e3 }), false);
  assert.equal(keep(a, { ...a, t: a.t + 31e3 }), true);
  assert.equal(keep(a, { ...a, t: a.t + 5e3, lat: a.lat + 3e-4 }), true);
  assert.equal(keep(a, { ...a, t: a.t + 40e3, acc: 300 }), false);
});

import { existsSync, readFileSync } from 'node:fs';
import { classify, modeFeatures, modeScores, windows } from '../src/lib/track.ts';

test('mode windows match training (10 min, short tail joins)', () => {
  const fx = Array.from({ length: 44 }, (_, k) => ({ t: k * 30e3 })); // 22 min at 30 s
  const w = windows(fx);
  assert.equal(w.length, 2);
  assert.deepEqual([w[0][0], w[w.length - 1][1]], [0, 44]);
});

// tiny two-class model: median speed (feature 1) over 8 km/h → bus, else walk
const TOY = { classes: ['walk', 'bus'], features: [], lr: 1, init: [0, 0],
  trees: [[{ f: [1, -2, -2], t: [8, -2, -2], l: [1, -1, -1], r: [2, -1, -1], v: [0, 1, -1] },
           { f: [1, -2, -2], t: [8, -2, -2], l: [1, -1, -1], r: [2, -1, -1], v: [0, -1, 1] }]] };

test('a walk then a bus ride become two pieces with their modes', () => {
  const fx = [];
  let lon = 77.2, t = T0;
  for (let k = 0; k < 30; k++) { fx.push({ t, lat: 28.6, lon, acc: 10 }); t += 30e3; lon += 5.0 / 3.6 * 30 / (111320 * Math.cos(28.6 * Math.PI / 180)); }
  for (let k = 0; k < 40; k++) { fx.push({ t, lat: 28.6, lon, acc: 10 }); t += 30e3; lon += 22 / 3.6 * 30 / (111320 * Math.cos(28.6 * Math.PI / 180)); }
  const kinds = segment(fx, () => 100, TOY).map((p) => p.kind);
  assert.deepEqual(kinds, ['walk', 'bus']);
  assert.deepEqual(segment(fx, () => 100).map((p) => p.kind), ['walk', 'vehicle']); // no model: speed rule
});

// parity with the Python training code on real GeoLife windows (written by notebook 04)
const VEC = new URL('./mode_vectors.json', import.meta.url), MODEL = new URL('../public/models/mode_model.json', import.meta.url);
test('features and scores match mode_inference.py on GeoLife windows', { skip: !existsSync(VEC) || !existsSync(MODEL) }, () => {
  const cases = JSON.parse(readFileSync(VEC, 'utf8')), model = JSON.parse(readFileSync(MODEL, 'utf8'));
  assert.ok(cases.length >= 10);
  for (const c of cases) {
    const fx = c.t.map((t, k) => ({ t: t * 1000, lat: c.lat[k], lon: c.lon[k] }));
    const f = modeFeatures(fx), want = model.features.map((n) => c.features[n]);
    f.forEach((x, k) => assert.ok(Math.abs(x - want[k]) <= 1e-6 * Math.max(1, Math.abs(want[k])), `${model.features[k]}: ${x} vs ${want[k]}`));
    modeScores(model, want).forEach((s, k) => assert.ok(Math.abs(s - c.raw[k]) < 1e-4));
    assert.equal(classify(model, want), c.mode);
  }
});
