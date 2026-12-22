import assert from 'node:assert/strict';
import test from 'node:test';
import { setTimeout as wait } from 'node:timers/promises';
import { laboratory, fixture } from './runtime.mjs';

async function eventually(read, ready, timeout = 4000) {
  const end = Date.now() + timeout;
  let result;
  do {
    result = await read();
    if (ready(result)) return result;
    await wait(40);
  } while (Date.now() < end);
  assert.fail('timed out waiting for a local alarm: ' + JSON.stringify(result));
}

test('workerd SQLite replays a day without scheduling real alarms or making HTTP requests', async () => {
  await laboratory(async ({ rpc, calls }) => {
    const base = await rpc('minimal', 'replay');
    assert.equal(base.frames, 2520);
    assert.equal(base.sqlReads, 15120);
    assert.equal(base.sqlWrites, 10080);
    assert.equal(base.alarmWrites + base.sqlWrites, 15120);
    assert.equal((await rpc('boost', 'replay')).frames, 2700);
    const repeat = await rpc('repeat', 'replay');
    assert.equal(repeat.attempts, base.attempts);
    assert.equal(repeat.frames, 1332);
    assert.ok(repeat.sqlWrites < base.sqlWrites);
    const week = await rpc('week', 'replay');
    assert.equal(week.frames, 17_640);
    assert.equal(week.sqlWrites, 7 * base.sqlWrites);
    assert.deepEqual(calls, []);
  });
});

test('duplicate starts, independent timers, persisted frames and rearming after a local restart', async () => {
  await laboratory(async ({ rpc, calls, restart }) => {
    const starts = await Promise.all([rpc('north', 'start'), rpc('north', 'start'), rpc('south', 'start')]);
    assert.equal(starts[0].state.generation, starts[1].state.generation);
    for (const vehicle of ['north', 'south']) {
      const result = await eventually(() => rpc(vehicle, 'inspect'), row => row.samples.length && row.alarm === row.state.due);
      assert.equal(result.samples[0].driving, +(vehicle === 'north'));
      assert.equal(result.state.interval, vehicle === 'north' ? 6_000 : 60_000);
      assert.doesNotMatch(JSON.stringify(result), /fixture-only/);
    }
    assert.equal(calls.length, 2);
    await restart();
    await eventually(() => calls.length, n => n === 3, 10_000);
    assert.equal(calls.at(-1).vehicle, 'north');
    const north = await eventually(() => rpc('north', 'inspect'), row => row.samples.length === 2);
    assert.equal(north.state.sequence, 2);
    const south = await rpc('south', 'stop');
    assert.equal(south.samples.length, 1);
    assert.equal(south.alarm, null);
    assert.equal((await rpc('north', 'stop')).alarm, null);
  });
});

test('a slow response cannot revive a stopped sampler', async () => {
  let release;
  const blocked = new Promise(resolve => { release = resolve; });
  await laboratory(async ({ rpc, calls }) => {
    await rpc('north', 'start');
    try {
      await eventually(() => calls.length, n => n === 1);
      await rpc('north', 'stop');
    } finally { release(); }
    await wait(100);
    const result = await rpc('north', 'inspect');
    assert.equal(result.state.active, false);
    assert.equal(result.samples.length, 0);
    assert.equal(result.alarm, null);
  }, async vehicle => { await blocked; return fixture(vehicle); });
});

test('outbound adapter blocks redirects and handles 429, wrong vehicle and authorization loss', async () => {
  const cases = [
    ['offline', () => Response.redirect('https://elsewhere.invalid/')],
    ['limited', () => new Response(null, { status: 429 })],
    ['invalid', () => fixture('south')],
    ['revoked', () => new Response(null, { status: 401 })],
  ];
  let respond;
  await laboratory(async ({ rpc, calls }) => {
    for (const [expected, response] of cases) {
      respond = response;
      await rpc('north', 'start');
      const next = await eventually(() => rpc('north', 'inspect'), row => row.gaps[0]?.reason === expected
          && row.alarm === (expected === 'revoked' ? null : row.state.due));
      assert.equal(next.samples.length, 0);
      assert.equal(next.state.active, expected !== 'revoked');
      if (expected === 'limited') assert.equal(next.state.interval, 120_000);
      await rpc('north', 'stop');
    }
    assert.deepEqual(calls.map(row => row.vehicle), cases.map(() => 'north'));
  }, () => respond());
});
