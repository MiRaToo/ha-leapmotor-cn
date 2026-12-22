import { Miniflare } from 'miniflare';
import { mkdtemp, readFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

export async function laboratory(run, onRequest = fixture) {
  const name = 'hosting-lab';
  const modules = {};
  for (const file of ['worker.mjs', 'poll.mjs']) {
    modules[file] = { type: 'esm', contents: await readFile(new URL(file, import.meta.url), 'utf8') };
  }
  const path = await mkdtemp(join(tmpdir(), 'leapmore-do-'));
  const calls = [];
  let instance;
  async function outbound(request) {
    const match = /^https:\/\/fixture\.invalid\/telemetry\/(north|south)$/.exec(request.url);
    if (!match || request.method !== 'GET' || request.headers.has('authorization') || request.headers.has('cookie')) {
      calls.push({ vehicle: 'denied' });
      return new Response(null, { status: 403 });
    }
    const vehicle = match[1];
    calls.push({ vehicle, at: Date.now() });
    return onRequest(vehicle, calls.length);
  }
  async function restart() {
    await instance?.dispose();
    instance = new Miniflare({
      host: '127.0.0.1', port: 0, cf: false, logRequests: false, enableDevRegistry: false,
      telemetry: { enabled: false }, resourcePersistencePath: path,
      workers: [{
        config: {
          name, compatibilityDate: '2026-12-01',
          manifest: { mainModule: 'worker.mjs', modulesRoot: import.meta.dirname, modules },
          env: { CARS: { type: 'durable-object', worker: name, exportName: 'Sampler' } },
          exports: { Sampler: { type: 'durable-object', storage: 'sqlite' } },
        },
        dev: { rootPath: import.meta.dirname, outboundService: { type: 'fetcher', handler: outbound } },
      }],
    });
    await instance.ready;
  }
  async function rpc(vehicle, action) {
    const response = await instance.dispatchFetch('https://lab.invalid/' + vehicle + '/' + action, { method: 'POST' });
    if (!response.ok) throw new Error('local worker returned ' + response.status);
    return response.json();
  }
  try {
    await restart();
    return await run({ rpc, restart, calls });
  } finally {
    await instance?.dispose();
    await rm(path, { recursive: true, force: true });
  }
}

export function fixture(vehicle) {
  return Response.json({ vehicle, driving: vehicle === 'north', charging: false, hint: false, soc: 70,
    reportedAt: Date.now(), ignored: 'fixture-only' });
}
