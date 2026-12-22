import assert from 'node:assert/strict';
import test from 'node:test';
import { claim, finish, initial, lease, normalize, readFixture, drive, park } from './poll.mjs';
import { budget } from './pricing.mjs';

const t = Date.UTC(2026, 0, 1);
const frame = (reportedAt, overrides) => ({ reportedAt, driving: true, charging: false, hint: false, soc: 50, ...overrides });
function step(state, outcome, now = state.due) {
  const ticket = claim(state, now);
  return finish(ticket, ticket, outcome, now + 100);
}

test('a claim expires after interruption and a stopped or replaced owner cannot publish', () => {
  const state = initial('north', t);
  const first = claim(state, t);
  assert.equal(claim(state, t - 1), null);
  assert.equal(claim(first, t + lease - 1), null);
  assert.equal(finish(first, first, frame(t), t + lease), null);
  const resumed = claim(first, t + lease);
  assert.equal(finish(resumed, first, frame(t), t + lease), null);
  assert.equal(finish({ ...first, active: false }, first, frame(t), t), null);
  assert.equal(finish({ ...first, generation: 2 }, first, frame(t), t), null);
  const saved = finish(resumed, resumed, frame(t), t + lease + 10);
  assert.equal(finish(saved.state, resumed, frame(t), t + lease + 20), null);
  assert.equal(claim(saved.state, t + lease + 100), null);
  assert.equal(saved.state.due, t + lease + drive);
});

test('a 72 h gap produces one fresh frame and no catch-up loop', () => {
  const start = step(initial('north', t), frame(t)).state;
  const wake = t + 72 * 3_600_000;
  const resumed = step(start, frame(wake), wake);
  assert.deepEqual(resumed.gaps, ['late']);
  assert.equal(resumed.state.sequence, 2);
  assert.equal(resumed.state.due, wake + drive);
  assert.equal(resumed.frame.reportedAt, wake);
  const duplicate = step(resumed.state, frame(wake));
  assert.equal(duplicate.frame, undefined);
  const old = step(duplicate.state, frame(wake - 1));
  assert.deepEqual(old.gaps, ['out_of_order']);
  assert.equal(old.frame, undefined);
  assert.equal(old.state.last, wake);
});

test('bounded offline backoff, cooldown, launch boost and short stop', () => {
  let state = initial('north', t);
  for (const delay of [30, 60, 120, 240, 300, 300]) {
    const attempt = step(state, { error: 'offline' });
    assert.equal(attempt.frame, undefined);
    assert.equal(attempt.state.due, state.due + delay * 1000);
    state = attempt.state;
  }
  const limited = step(state, { error: 'limited' }).state;
  const slowed = step(limited, frame(limited.due)).state;
  assert.equal(slowed.interval, 120_000);
  state = step(slowed, frame(slowed.cooldown), slowed.cooldown).state;
  assert.equal(state.interval, drive);
  const stopped = step(state, frame(state.due, { driving: false })).state;
  assert.equal(stopped.interval, drive);
  const charging = step(stopped, frame(stopped.due, { driving: false, charging: true })).state;
  assert.equal(charging.interval, park);
  const ready = step(charging, frame(charging.due, { driving: false, hint: true })).state;
  assert.equal(ready.interval, drive);
  const expired = step(ready, frame(ready.boost, { driving: false, hint: true }), ready.boost).state;
  assert.equal(expired.interval, park);
  assert.equal(step(expired, { error: 'revoked' }).state.active, false);
});

test('reject stale, wrong-car and malformed input, accept only allowlisted values', async () => {
  const valid = { ...frame(t), vehicle: 'north', extra: 'discard' };
  assert.deepEqual(normalize(valid, 'north', t), frame(t));
  for (const patch of [{ soc: null }, { soc: -1 }, { driving: 1 }, { vehicle: 'south' }, { reportedAt: t + 6000 },
    { reportedAt: t - 1_800_001 }, { charging: 'true' }]) {
    assert.deepEqual(normalize({ ...valid, ...patch }, 'north', t), { error: 'invalid' });
  }
  assert.deepEqual(await readFixture('https://elsewhere.invalid/'), { error: 'invalid' });
});

test('planning numbers keep GB-seconds, daemon GB-hours and CPU-hours separate', () => {
  const base = budget();
  assert.equal(base.pollsPerCarDay, 2520);
  assert.equal(base.totalPolls, 75_600);
  assert.equal(base.cpuHours, 0.21);
  assert.equal(base.doGBsPerDay, 315);
  assert.equal(base.doGBsIfAlwaysActive, 10_800);
  assert.equal(base.daemon.hobbyMaxDaysByMemory, 17.5);
  assert.equal(base.daemon.proWithFullCreditUSD, 20);
  const two = budget({ memoryGiB: 2 }).daemon;
  assert.equal(two.hobbyMaxDaysByMemory, 8.75);
  assert.equal(two.computeUSD.toFixed(2), '30.55');
  assert.equal(budget({ hoursDriving: 0 }).pollsPerCarDay, 1440);
  assert.equal(budget({ hoursDriving: 24, cars: 2, days: 1 }).totalPolls, 28_800);
  assert.throws(() => budget({ memoryGiB: 0 }));
});
