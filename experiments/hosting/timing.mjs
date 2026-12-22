import assert from 'node:assert/strict';
import { setTimeout as wait } from 'node:timers/promises';
import { laboratory } from './runtime.mjs';

// Allow the local runtime to deliver both 6 s and 60 s alarms with no client polling.
await laboratory(async ({ rpc, calls }) => {
  for (const vehicle of ['north', 'south']) await rpc(vehicle, 'start');
  await wait(63_000);
  for (const vehicle of ['north', 'south']) {
    const { samples, gaps } = await rpc(vehicle, 'stop');
    const rows = samples.reverse();
    const drift = rows.map(row => row.started - row.due);
    const intervals = rows.slice(1).map((row, i) => row.started - rows[i].started);
    console.log(JSON.stringify({ vehicle, count: rows.length, driftMs: drift, intervalsMs: intervals, gaps }));
    assert.equal(rows.length, calls.filter(call => call.vehicle === vehicle).length);
    assert.ok(rows.length >= 2);
  }
});
