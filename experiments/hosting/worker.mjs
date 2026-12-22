import { DurableObject } from 'cloudflare:workers';
import { claim, finish, initial, readFixture, day } from './poll.mjs';

// A local-only test harness. There is no deployment config, account, device or control API.
const vehicles = ['north', 'south'];
const profiles = ['minimal', '1k', '4k', 'boost', 'repeat', 'week'];

export class Sampler extends DurableObject {
  constructor(ctx, env) {
    super(ctx, env);
    this.storage = ctx.storage;
    this.sql = this.storage.sql;
    ctx.blockConcurrencyWhile(async () => {
      this.sql.exec(`CREATE TABLE IF NOT EXISTS clock (id INTEGER PRIMARY KEY, body TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS samples (reported INTEGER PRIMARY KEY, due INTEGER, started INTEGER,
          received INTEGER, driving INTEGER, soc REAL, pad BLOB);
        CREATE INDEX IF NOT EXISTS by_received ON samples(received);
        CREATE TABLE IF NOT EXISTS gaps (seq INTEGER PRIMARY KEY, due INTEGER, observed INTEGER, reason TEXT)`);
    });
  }

  #query(query, ...args) {
    const cursor = this.sql.exec(query, ...args);
    const rows = cursor.toArray();
    if (this.meter) {
      this.meter.read += cursor.rowsRead;
      this.meter.written += cursor.rowsWritten;
    }
    return rows;
  }
  #load() {
    const row = this.#query('SELECT body FROM clock WHERE id=1')[0];
    return row ? JSON.parse(row.body) : null;
  }
  #save(state) {
    this.#query('INSERT INTO clock VALUES(1,?) ON CONFLICT(id) DO UPDATE SET body=excluded.body', JSON.stringify(state));
  }
  #begin(now) {
    return this.storage.transactionSync(() => {
      const before = this.#load();
      const ticket = claim(before, now);
      if (ticket) {
        if (before.until) this.#gap(before, now, 'interrupted');
        this.#save(ticket);
      }
      return ticket;
    });
  }
  #gap(ticket, now, reason) {
    this.#query('INSERT INTO gaps(due,observed,reason) VALUES(?,?,?)', ticket.due, now, reason);
  }
  #current(ticket) {
    const state = this.#load();
    return state?.active && state.generation === ticket.generation && state.sequence === ticket.sequence;
  }
  #commit(ticket, response, now, padding = 0, shortStopMs) {
    return this.storage.transactionSync(() => {
      const update = finish(this.#load(), ticket, response, now, shortStopMs);
      if (!update) return null;
      const { frame, state, gaps } = update;
      if (frame) this.#query('INSERT INTO samples VALUES(?,?,?,?,?,?,zeroblob(?))',
        frame.reportedAt, ticket.due, ticket.started, now, +frame.driving, frame.soc, padding);
      for (const gap of gaps) this.#gap(ticket, now, gap);
      this.#save(state);
      return state;
    });
  }

  async start(vehicle) {
    if (!vehicles.includes(vehicle)) throw new Error('fixture only');
    const prior = this.#load();
    if (!prior?.active) {
      const state = initial(vehicle, Date.now() + 200, (prior?.generation ?? 0) + 1);
      state.last = prior?.last ?? 0;
      this.#save(state);
      await this.storage.setAlarm(state.due);
    }
    return this.inspect();
  }
  async stop() {
    const state = this.#load();
    if (state) this.#save({ ...state, active: false, until: 0 });
    await this.storage.deleteAlarm();
    return this.inspect();
  }
  async alarm() {
    const ticket = this.#begin(Date.now());
    if (!ticket) {
      const current = this.#load();
      if (current?.active) await this.storage.setAlarm(Math.max(current.due, current.until));
      return;
    }
    // Put the recovery alarm on disk before I/O. A successful commit replaces it.
    await this.storage.setAlarm(ticket.until);
    if (!this.#current(ticket)) return;
    const result = await readFixture(ticket.vehicle);
    const next = this.#commit(ticket, result, Date.now());
    if (next?.active) await this.storage.setAlarm(next.due);
    else if (next) await this.storage.deleteAlarm();
  }
  async inspect() {
    const alarm = await this.storage.getAlarm();
    return { alarm, state: this.#load(), bytes: this.sql.databaseSize,
      samples: this.#query('SELECT reported,due,started,received,driving FROM samples ORDER BY reported DESC LIMIT 32'),
      gaps: this.#query('SELECT due,observed,reason FROM gaps ORDER BY seq DESC LIMIT 16') };
  }

  // Exercise the same SQL path with virtual timestamps. No alarm
  // or HTTP requests are executed here. The two setAlarm writes are budgeted separately.
  replay(profile) {
    if (!profiles.includes(profile) || this.#load()) throw new Error('fresh fixture required');
    const start = Date.UTC(2026, 0, 1), hour = 3_600_000;
    const pad = profile === '4k' ? 4096 : profile === '1k' ? 1024 : 0;
    const boosted = profile === 'boost';
    const days = profile === 'week' ? 7 : 1;
    let state = initial('virtual', start);
    this.#save(state);
    const before = this.sql.databaseSize;
    this.meter = { read: 0, written: 0 };
    try {
      while (state.due < start + days * day) {
        const now = state.due, t = (now - start) % day;
        const ticket = this.#begin(now);
        if (!this.#current(ticket)) throw new Error('lost ownership in virtual replay');
        const driving = [6, 17].some(at => t >= at * hour && t < (at + 1) * hour);
        const hint = boosted && [6, 17].some(at => t >= at * hour - 300_000 && t < at * hour);
        const repeat = profile === 'repeat' && !driving && t % 600_000 !== 0;
        state = this.#commit(ticket, { reportedAt: repeat ? state.last : now, driving, charging: false, hint, soc: 70 },
          now, pad, boosted ? 300_000 : 0);
      }
      return { profile, days, attempts: state.sequence, frames: this.sql.exec('SELECT COUNT(*) AS n FROM samples').one().n,
        sqlReads: this.meter.read, sqlWrites: this.meter.written, alarmWrites: state.sequence * 2,
        initialBytes: before, growthBytes: this.sql.databaseSize - before };
    } finally { this.meter = undefined; }
  }
}

export default {
  async fetch(request, env) {
    const { origin, pathname } = new URL(request.url);
    const [, id, action] = pathname.split('/');
    if (origin === 'https://lab.invalid' && pathname === '/' + id + '/' + action && request.method === 'POST') {
      const stub = () => env.CARS.getByName('fixture/' + id);
      if (profiles.includes(id) && action === 'replay') return Response.json(await stub().replay(id));
      if (vehicles.includes(id)) {
        if (action === 'start') return Response.json(await stub().start(id));
        if (action === 'stop') return Response.json(await stub().stop());
        if (action === 'inspect') return Response.json(await stub().inspect());
      }
    }
    return new Response(null, { status: 404 });
  },
};
