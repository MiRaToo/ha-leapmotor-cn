import test from 'node:test';
import assert from 'node:assert/strict';
import { DatabaseSync } from 'node:sqlite';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { drive, lease } from './poll.mjs';

// Two independent connections represent overlapping daemon deployments. The
// SQLite file stands in for an external transactional store, never a Vercel disk.
function sampler(path) {
  const db = new DatabaseSync(path);
  db.exec(`
    CREATE TABLE IF NOT EXISTS work (car TEXT PRIMARY KEY, epoch INTEGER, due INTEGER, until_ms INTEGER);
    INSERT OR IGNORE INTO work VALUES ('north',0,0,0), ('south',0,0,0);
    CREATE TABLE IF NOT EXISTS frames (car TEXT, at_ms INTEGER, PRIMARY KEY (car,at_ms));
  `);
  const acquire = db.prepare(`UPDATE work SET epoch=epoch+1, until_ms=?
    WHERE car=? AND due<=? AND until_ms<=? RETURNING car, epoch`);
  const complete = db.prepare(`UPDATE work SET due=?,until_ms=0
    WHERE car=? AND epoch=? AND until_ms>?`);
  const insert = db.prepare('INSERT OR IGNORE INTO frames VALUES (?,?)');
  const count = db.prepare('SELECT count(*) AS n FROM frames');
  return {
    claim: (car, now) => acquire.get(now + lease, car, now, now),
    submit(ticket, at, now) {
      db.exec('BEGIN IMMEDIATE');
      try {
        const active = complete.run(now + drive, ticket.car, ticket.epoch, now).changes === 1;
        if (active) insert.run(ticket.car, at);
        db.exec('COMMIT');
        return active;
      } catch (error) {
        db.exec('ROLLBACK');
        throw error;
      }
    },
    count: () => count.get().n,
    close: () => db.close(),
  };
}

test('daemon handoff rejects late writers and duplicate frames across two connections', t => {
  const scratch = mkdtempSync(join(tmpdir(), 'leapmore-daemon-'));
  const store = join(scratch, 'shared.sqlite');
  const prior = sampler(store), next = sampler(store);
  t.after(() => { prior.close(); next.close(); rmSync(scratch, { recursive: true, force: true }); });
  const expired = prior.claim('north', 0);
  assert.equal(next.claim('north', lease - 1), undefined);
  assert.ok(next.submit(next.claim('south', 1), 1, 2));
  const current = next.claim('north', lease);
  assert.equal(prior.submit(expired, 1, lease + 1), false);
  assert.ok(next.submit(current, lease, lease + 2));
  assert.equal(prior.submit(current, lease, lease + 3), false);
  const due = lease + 2 + drive;
  assert.ok(next.submit(next.claim('north', due), lease, due + 1));
  assert.equal(prior.count(), 2);
  const freshDisk = sampler(':memory:');
  try { assert.equal(freshDisk.count(), 0); } finally { freshDisk.close(); }
});

test('a scheduler triggered once per minute leaves 1,080 daily driving intervals unobserved', () => {
  const target = 2 * 3600 / (drive / 1000);
  assert.equal(target - 2 * 60, 1080);
});
