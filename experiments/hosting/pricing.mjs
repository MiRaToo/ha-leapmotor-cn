import { day, drive, park } from './poll.mjs';

// Explicit scenarios, not billing data. The two-hour base omits boosts and retries.
export function budget({ days = 30, cars = 1, hoursDriving = 2, wallSeconds = 1, cpuMs = 10, memoryGiB = 1 } = {}) {
  if (!Number.isInteger(days) || days < 1 || !Number.isInteger(cars) || cars < 1 ||
      !Number.isFinite(hoursDriving) || hoursDriving < 0 || hoursDriving > 24 ||
      !Number.isFinite(wallSeconds) || wallSeconds < 0 || !Number.isFinite(cpuMs) || cpuMs < 0 ||
      ![1, 2, 4, 8].includes(memoryGiB)) throw new RangeError('bad model input');
  const driving = hoursDriving * 3_600_000;
  const polls = Math.ceil(driving / drive) + Math.ceil((day - driving) / park);
  const monthly = polls * days * cars;
  const cpuHours = cpuMs * monthly / 3_600_000;
  const memoryHours = 24 * days * memoryGiB;
  const memoryUSD = memoryHours * 0.0212;
  const computeUSD = +(memoryUSD + cpuHours * 0.128).toFixed(6);
  return {
    pollsPerCarDay: polls, totalPolls: monthly, cpuHours,
    doGBsPerDay: Math.min(day / 1000, polls * wallSeconds) * 0.125 * cars,
    doGBsIfAlwaysActive: day / 1000 * cars * 0.125,
    daemon: { memoryGiB, memoryHours, hobbyMaxDaysByMemory: memoryGiB <= 2 ? 420 / (24 * memoryGiB) : null,
      memoryUSD, computeUSD, proWithFullCreditUSD: 20 + Math.max(0, computeUSD - 20) },
  };
}
