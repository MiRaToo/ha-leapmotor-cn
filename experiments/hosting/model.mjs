import { laboratory } from './runtime.mjs';
import { budget } from './pricing.mjs';

console.log(JSON.stringify({ baseline: budget(), defaultSize: budget({ memoryGiB: 2 }).daemon }, null, 2));
await laboratory(async ({ rpc, calls }) => {
  for (const profile of ['minimal', 'repeat', 'boost', '1k', '4k', 'week']) {
    const row = await rpc(profile, 'replay');
    const dailyWrites = (row.sqlWrites + row.alarmWrites) / row.days;
    console.log(JSON.stringify({ ...row, dailyWrites, writes30d: dailyWrites * 30,
      linearMiB30d: +(row.growthBytes * 30 / row.days / 1024 ** 2).toFixed(2) }));
  }
  if (calls.length) throw new Error('Unexpected egress in virtual replay');
});
