"""Run the actual mobile protocol parser against the offline Python service.

Usage from the LeapToHA worktree with pytest and Node 24 or later installed:
    python tools/check_app_contract.py ../LeapMore/app
Add --controls to exercise the simulated standalone service with its SQLCipher dependencies.
"""
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import runpy
import subprocess
import sys
from tempfile import TemporaryDirectory


CLIENT = """
import fs from 'node:fs';
import assert from 'node:assert/strict';
import { registerHooks } from 'node:module';
import { deriveArchive } from './src/data/ha/measurements.ts';
import { backendVehicles, backendCapabilities, backendState, backendRecordingState,
  restrictVehicle, commandPayload } from './src/data/backend/protocol.ts';

const samples = JSON.parse(fs.readFileSync(0, 'utf8'));
const car = backendVehicles(samples.vehicles)[0];
assert.equal(backendState(samples.state, car).soc, 0);
assert.equal(backendRecordingState(samples.state, car.id, true).longitude, samples.state.longitude);
assert.equal(backendCapabilities(samples.capabilities).find(c => c.key === 'lock').status, 'available');
assert.equal(backendState(samples.unknown, car).freshness, 'unknown');
assert.equal(backendState(samples.legacy, car).reportedAt, null);
assert.equal(samples.legacy.recordingFallbackAt, samples.legacy.updatedAt);
assert.deepEqual(restrictVehicle(car, samples.reduced).grants, {
  control: false, mileage: false, location: false,
});
assert.equal(backendState(samples.reduced, car).odometer, null);
assert.throws(() => backendRecordingState(samples.reduced, car.id, true));

// Production reads and writes run against an isolated in-memory IndexedDB.
// An older checkout still returns the whole archive from syncArchive.
const usesBlocks = fs.existsSync('./src/data/ha/archiveStore.ts');
if (usesBlocks) await import('fake-indexeddb/auto');
const replacements = {
  './socket.ts': `export class ArchiveError extends Error {}
    export function usingHASocket() { throw new Error('unexpected legacy request'); }`,
  './backend.ts': `export class BackendError extends Error {}
    export const loadBackend = async () => globalThis.channel.connection;
    export const usingBackendHistory = async (_, run) => run(globalThis.channel);`,
  '../localDatabase.ts': `const store = new Map();
    export const readDataset = async key => structuredClone(store.get(key));
    export const saveDatasets = async (entries, signal) => {
      signal?.throwIfAborted();
      for (const [key, value] of structuredClone(entries)) store.set(key, value);
    };`,
};
registerHooks({ resolve(name, context, next) {
  if ((context.parentURL?.endsWith('/ha/archive.ts') || context.parentURL?.endsWith('/ha/archiveStore.ts'))
      && Object.hasOwn(replacements, name) && (!usesBlocks || name !== '../localDatabase.ts'))
    return { url: 'data:text/javascript,' + encodeURIComponent(replacements[name]), shortCircuit: true };
  return next(name, context);
} });
const { syncArchive, archiveVehicles } = await import('./src/data/ha/archive.ts');
async function readArchive(snapshot, signal) {
  if (!usesBlocks) return snapshot;
  const { archiveReader } = await import('./src/data/ha/archiveStore.ts');
  const reader = archiveReader(snapshot, signal);
  const data = { cursor: reader.cursor, records: {}, membership: {}, observations: {}, events: {} };
  for (const table of ['observations', 'events']) {
    for await (const block of reader[table]()) Object.assign(data[table], block);
    assert.equal(Object.keys(data[table]).length, snapshot[table].count);
  }
  for await (const group of reader.records()) {
    for (const { key, record, membership } of group) {
      data.records[key] = record;
      if (membership) data.membership[key] = membership;
    }
  }
  await reader.verify();
  return data;
}
for (const sample of samples.archives) {
  const connection = { url: 'https://test.invalid', accountScope: 'test', vehicles: [car] };
  const config = { url: connection.url, backendVehicle: car.id, backendScope: 'test',
    localScope: sample.hidden ? 'test:no-position' : 'test', hideLocation: sample.hidden };
  const signal = new AbortController().signal;
  globalThis.channel = { connection, command: async (op, params) => {
    const response = sample.calls.shift();
    assert.equal(op, response.operation);
    assert.deepEqual(params, response.params);
    return response.data;
  } };
  const vehicles = await archiveVehicles(config, signal);
  assert.deepEqual(vehicles.map(v => v.vin), [car.vin]);
  const archive = await readArchive(await syncArchive(config, vehicles[0].vehicle_id, signal), signal);
  assert.equal(Object.keys(archive.events).length, 152);
  assert.equal(archive.membership['trip:t'].observation_ids.length, 151);
  const trip = deriveArchive(archive).trips.find(t => t.id === 'archive-t-t');
  assert.ok(trip?.batteryTemperatures.length);
  assert.equal(trip.route.length > 0, !sample.hidden);
  const updated = await readArchive(await syncArchive(config, vehicles[0].vehicle_id, signal), signal);
  assert.equal(Object.keys(updated.events).length, 153);
  assert.equal(sample.calls.length, 0);
}
const request = {requestId: crypto.randomUUID(), submittedAt: Date.now()};
process.stdout.write(JSON.stringify(commandPayload(car, {kind: 'find'}, samples.mockPin, request)));
"""


CONTROL_CLIENT = """
import fs from 'node:fs';
import assert from 'node:assert/strict';
import { backendCommandKey, backendState, backendVehicles, backendCapabilities,
  commandPayload } from './src/data/backend/protocol.ts';
import { matchesReportedCommand } from './src/data/cloud/remote.ts';
import { confirmsPreparation } from './src/data/cloud/preparation.ts';

const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const car = backendVehicles(input.cars)[0];
if (input.commands) {
  const features = backendCapabilities(input.features);
  const requests = input.commands.map(command => {
    const key = backendCommandKey(command.kind, command);
    assert.equal(features.find(c => c.key === key)?.status, 'available', key);
    return commandPayload(car, command, input.mockPin, {
      requestId: crypto.randomUUID(), submittedAt: Date.now(),
    });
  });
  process.stdout.write(JSON.stringify(requests));
} else {
  assert.equal(new Set(input.rows.map(r => r.command.kind)).size, 16);
  for (const {command, receipt, state, plans} of input.rows) {
    const before = backendState(receipt.before, car);
    const frame = backendState(state, car);
    if (command.kind === 'prepareSchedule') {
      assert.ok(confirmsPreparation(plans, receipt.preparationTarget));
    } else if (command.kind === 'preheat') {
      assert.deepEqual(plans, [receipt.preheatTarget]);
    } else if (command.kind === 'charge' && command.plan) {
      assert.equal(plans.percent, command.plan.limit);
      assert.deepEqual(plans.days, command.plan.days);
      assert.equal(plans.enabled, command.plan.enabled);
    } else if (!['navigation', 'find'].includes(command.kind)) {
      assert.ok(matchesReportedCommand(command, before, frame, receipt.sentAt), command.kind);
    }
  }
}
"""


async def check_controls(app: Path, directory: Path):
    """Run both ends of the real mobile request and subsequent observation checks."""
    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root))
    fixture = runpy.run_path(str(root / "server" / "tests" / "test_simulation_controls.py"))
    async with fixture["simulation"](directory, owner=True) as (phone, _):
        cars = await phone.rt.service.handle("vehicles", {}, phone.token)
        features = await phone.call("capabilities")

        def mobile(**values):
            return subprocess.run(["node", "--input-type=module", "-e", CONTROL_CLIENT], cwd=app,
                                  input=json.dumps({"cars": cars, **values}), text=True,
                                  stdout=subprocess.PIPE, check=True).stdout

        commands = [c for c in fixture["EXAMPLES"] if c["kind"] not in ("stopCharge", "unlockChargeConnector")]
        commands.extend([{"kind": "seat", "feature": "vent", "position": "rearLeft", "level": 3},
                         {"kind": "window", "position": "half"}, {"kind": "charge", "health": True},
                         {"kind": "stopCharge"}, {"kind": "unlockChargeConnector"}])
        requests = json.loads(mobile(commands=commands, features=features, mockPin=fixture["SAMPLE_PIN"]))
        rows = []
        for payload in requests:
            command = payload["command"]
            kind = command["kind"]
            if kind == "stopCharge":
                phone.client.frames[phone.car.vin] = fixture["sample_frame"](phone.car.vin, charging=True)
            receipt = await phone.rt.service.handle("control/submit", payload, phone.token)
            assert await phone.call("control/status", request_id=receipt["msgId"]) == "confirmed"
            row = {"command": command, "receipt": receipt, "state": await phone.call("state", refresh=True)}
            plan = {"preheat": "preheat", "prepareSchedule": "preparation", "charge": "charge"}.get(kind)
            if plan:
                row["plans"] = await phone.call("plans/" + plan)
            rows.append(row)
        mobile(rows=rows)
        print("PASS 16 simulated standalone command families with TypeScript payloads and readback")


def history_sample(host, path, vehicle_ref, hidden):
    from _leapmore_service.sync_archive import SyncArchive

    archive = host.sync_archive = SyncArchive(path)
    archive.run("open")
    try:
        vid = host.sync_vehicle_id = archive.run("ensure_vehicle", host.vin)
        calls = []

        def collect(operation, **args):
            params = {"vehicle_ref": vehicle_ref, **args}
            if hidden:
                params["omit_location"] = True
            data = host.call("history/" + operation, params)
            calls.append({"operation": operation, "params": params, "data": data})
            return data

        def add(i):
            stamp = 1_800_000_000_000 + i * 6_000
            return archive.run("ingest", vid, "signal_map", {
                "2": 119 + i / 10000, "3": 31, "1319": 20, "1318": 1500 + i / 10, "1182": i % 15,
            }, {"collectTime": stamp}, stamp, "gcj02")

        ids = [add(i) for i in range(152)]
        groups = []
        for kind, rid, members in (("trip", "t", ids[:151]), ("charge", "c", ids[151:])):
            archive.run("put_record", vid, kind, rid, {"phase": "completed", "revision": 1})
            rev = archive.run("replace_record_membership", vid, kind, rid, members, "complete")
            groups.append({"kind": kind, "record_id": rid, "membership_revision": rev["membership_revision"]})
        collect("v1/info")
        collect("v1/vehicles")
        collect("v1/info")
        initial = collect("v1/bootstrap", vehicle_id=vid, limit=1000)
        batch = collect("v2/memberships", vehicle_id=vid, records=groups, limit=150)
        collect("v2/membership", vehicle_id=vid, **groups[0], limit=1000,
                page_token=batch["pages"][0]["next_page_token"])
        add(152)
        collect("v1/info")
        collect("v1/pull", vehicle_id=vid, cursor=initial["cursor"], limit=1000)
        return {"hidden": hidden, "calls": calls}
    finally:
        archive.run("close")
        archive.shutdown()


def check(app: Path):
    fixture = runpy.run_path(str(Path(__file__).resolve().parents[1] / "tests" / "test_app_service.py"))
    api, vin = fixture["api"], fixture["VIN"]
    with TemporaryDirectory(prefix="leapmore-contract-") as directory:
        host = fixture["Host"](Path(directory))
        samples = {"vehicles": host.call("vehicles"), "state": host.call("state"),
                   "capabilities": host.call("capabilities"), "mockPin": fixture["PIN"]}
        samples["archives"] = [history_sample(host, Path(directory) / f"{hidden}.sqlite", fixture["REF"], hidden)
                               for hidden in (False, True)]
        host.vehicle.raw.update(moduleRights="", rightList="")
        samples["reduced"] = host.call("state", {"refresh": True})
        host.state = api.parse_car_state({"code": 0, "data": {"vin": vin, "signalMap": {"1204": 0}}})
        samples["unknown"] = host.call("state")
        host.state = api.parse_t03_car_state({"code": 0, "data": {
            "vin": vin, "collectTime": fixture["now_ms"](), "signal": {"soc": 0, "speed": 0},
        }}, vin)
        samples["legacy"] = host.call("state")
        process = subprocess.run(["node", "--input-type=module", "-e", CLIENT], cwd=app,
                                 input=json.dumps(samples), stdout=subprocess.PIPE, text=True, check=True)
        payload = json.loads(process.stdout)
        host.vehicle.raw.update(moduleRights="200,300,400", rightList=fixture["GRANTS"])
        host.state = fixture["frame"]()
        reply = host.call("control/submit", payload)
        assert reply["msgId"] == payload["request_id"] and reply["before"]["controlAllowed"]
        assert host.call("control/status", {"request_id": reply["msgId"]}) == "confirmed"
        print("PASS Python and TypeScript grants, state, T03 clocks, recorder, scoped archive, "
              "membership pages, redaction, mock submit and receipt")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("app", type=Path, help="Path to the LeapMore app directory")
    parser.add_argument("--controls", action="store_true", help="Also exercise 16 standalone simulated controls")
    args = parser.parse_args()
    check(args.app)
    if args.controls:
        with TemporaryDirectory(prefix="leapmore-controls-") as tmp:
            asyncio.run(check_controls(args.app, Path(tmp)))
