// Synthetic frame format only. These are the planning intervals, in milliseconds.
export const drive = 6_000, park = 60_000, day = 86_400_000;
export const lease = 8_000;

export function initial(vehicle, due, generation = 1) {
  return { vehicle, due, generation, active: true, sequence: 0, until: 0, failures: 0, last: 0,
    interval: park, driving: false, hint: false, boost: 0, shortStop: 0, cooldown: 0 };
}

// A duplicate delivery can repair a lost alarm without owning a second fetch.
export function claim(state, now) {
  if (!state?.active || now < Math.max(state.due, state.until)) return null;
  return { ...state, sequence: state.sequence + 1, until: now + lease, started: now };
}

export function finish(current, ticket, outcome, now, shortStopMs = 300_000) {
  if (!current?.active || current.generation !== ticket.generation || current.sequence !== ticket.sequence
      || current.until !== ticket.until || !current.until || now >= ticket.until) return null;
  const state = { ...current, until: 0 };
  const gaps = [];
  if (ticket.started - ticket.due >= ticket.interval) gaps.push('late');
  let frame;
  if (outcome.error) {
    gaps.push(outcome.error);
    state.failures++;
    if (outcome.error === 'revoked') state.active = false;
    if (outcome.error === 'limited') state.cooldown = now + 900_000;
    state.interval = Math.min(300_000, 30_000 * 2 ** Math.min(4, state.failures - 1));
  } else {
    state.failures = 0;
    if (outcome.reportedAt > state.last) {
      frame = outcome;
      if (state.driving && !frame.driving) state.shortStop = now + shortStopMs;
      if (!state.hint && frame.hint) state.boost = now + 600_000;
      state.hint = frame.hint;
      state.driving = frame.driving;
      state.charging = frame.charging;
      state.last = frame.reportedAt;
    } else if (outcome.reportedAt < state.last) gaps.push('out_of_order');
    const fast = state.driving || state.hint && now < state.boost || !state.charging && now < state.shortStop;
    state.interval = fast ? drive : park;
  }
  if (now < state.cooldown) state.interval = Math.max(120_000, state.interval);
  // Never synthesize the missed periods or accelerate to catch up.
  state.due = ticket.started + state.interval;
  if (state.due <= now) state.due = now + state.interval;
  return { state, frame, gaps };
}

export function normalize(data, vehicle, now) {
  if (data?.vehicle !== vehicle || !Number.isSafeInteger(data.reportedAt) || data.reportedAt <= 0
      || data.reportedAt > now + 5_000 || now - data.reportedAt > 30 * 60_000
      || [data.driving, data.charging, data.hint].some(value => typeof value !== 'boolean')
      || !Number.isFinite(data.soc) || data.soc < 0 || data.soc > 100) return { error: 'invalid' };
  const { reportedAt, driving, charging, hint, soc } = data;
  return { reportedAt, driving, charging, hint, soc };
}

// The simulator intercepts every request. No caller-supplied URL or credential is accepted.
export async function readFixture(vehicle) {
  if (vehicle !== 'north' && vehicle !== 'south') return { error: 'invalid' };
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 2500);
  try {
    const response = await fetch('https://fixture.invalid/telemetry/' + vehicle, {
      redirect: 'manual', signal: controller.signal,
    });
    if (response.status === 429) return { error: 'limited' };
    if (response.status === 401 || response.status === 403) return { error: 'revoked' };
    if (response.status !== 200) return { error: 'offline' };
    if (!response.headers.get('content-type')?.startsWith('application/json')) return { error: 'invalid' };
    const body = await response.text();
    if (body.length > 4096) return { error: 'invalid' };
    return normalize(JSON.parse(body), vehicle, Date.now());
  } catch { return { error: 'offline' }; }
  finally { clearTimeout(timer); }
}
