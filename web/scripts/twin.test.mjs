// The on-device twin (src/lib/twin.ts) against the Python reference (sora/personal, cases in twin_vectors.json).
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { assignPlaces, ingest, loopUpdate, match, predict, prior, readTwin, recordChoice, reminderLead, stays, summary, trips, update } from '../src/lib/twin.ts';

const V = JSON.parse(readFileSync(new URL('./twin_vectors.json', import.meta.url), 'utf8'));
const close = (a, b, tol = 1e-6) => assert.ok(Math.abs(a - b) <= tol, `${a} vs ${b}`);

test('stay points match Python', () => {
  const s = stays(V.fixes);
  assert.equal(s.length, V.stays.length);
  s.forEach((x, i) => { close(x.start, V.stays[i].start); close(x.end, V.stays[i].end); close(x.lat, V.stays[i].lat); close(x.lon, V.stays[i].lon); });
});

test('places, trips and the routine prediction match Python', () => {
  const visits = assignPlaces(V.stays_in, []);
  assert.deepEqual(visits.map((v) => v.place), V.visits);
  const tr = trips(visits);
  assert.deepEqual(tr, V.trips);
  for (const [day, want] of Object.entries(V.predict)) assert.deepEqual(predict(tr, day), want, day);
});

test('the trade-off posterior matches Python', () => {
  let lp = prior();
  V.choices.sets.forEach((s, i) => { lp = update(lp, s, V.choices.picks[i]); });
  assert.deepEqual(summary(lp, V.choices.picks.length), V.choices.summary);
});

test('the closed loop matches Python', () => {
  const ll = ([lat, lon]) => ({ lat, lon });
  const p = { ...V.loop.planned, o: ll(V.loop.planned.o), d: ll(V.loop.planned.d) };
  const m = match(p, V.loop.actual.map((a) => ({ ...a, o: ll(a.o), d: ll(a.d) })));
  assert.deepEqual(m, V.loop.match);
  let s = null;
  for (let i = 0; i < 3; i++) s = loopUpdate(s, m);
  assert.deepEqual(s, V.loop.state);
  assert.equal(reminderLead(s), V.loop.lead);
});

test('ingest makes final stays into visits once, and choices update the state', () => {
  globalThis.localStorage = { getItem: () => null, setItem: () => {} };
  const fixes = V.fixes.map((f) => ({ t: f.t * 1000, lat: f.lat, lon: f.lon, acc: 10 }));
  const later = [...fixes, { t: fixes[fixes.length - 1].t + 4 * 3600e3, lat: 28.6, lon: 77.3, acc: 10 }]; // 4 h later: all three are final
  let s = ingest(readTwin(), later, later[later.length - 1].t);
  assert.equal(s.visits.length, 3);
  s = ingest(s, later, later[later.length - 1].t);
  assert.equal(s.visits.length, 3, 'the same stays are not added twice');
  s = recordChoice(s, [[0, 0], [20, 5], [10, 1], [-5, -3]], 2);
  assert.equal(s.choices.n, 1);
});
