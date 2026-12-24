// node --test server/tests/test_admin_pairing.mjs
// Use the shipped form and script with synthetic controls and no HTTP requests.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { runInNewContext } from 'node:vm';

const read = name => readFileSync(new URL('../static/' + name, import.meta.url), 'utf8');

function diagnostics(studio = false) {
  const context = {
    document: { documentElement: { dataset: { studio: studio ? '1' : '0' } },
      getElementById: () => ({ addEventListener() {} }),
      createElement: () => ({ children: [], append(...nodes) { this.children.push(...nodes); } }) },
    window: { addEventListener() {} },
  };
  runInNewContext(read('admin.js'), context);
  return context;
}

test('a failed read is distinct from 347 skips and a past gap ending at the next sample', () => {
  const { recordStatus, historySummary, diagnosisLines, samplingTimes } = diagnostics(true);
  const at = t => Date.parse('2026-12-24T' + t);
  const car = { record: true, grants: { mileage: true }, problem: 'unavailable',
    reported_at: at('17:09:49'), received_at: at('17:16:57'), last_sample: at('17:12:10'),
    unchanged: 347, gap_count: 7, last_gap: [at('14:29:59'), at('17:12:10')] };
  const status = { checked_at: at('17:21:00'), archive_ready: true };
  assert.equal(recordStatus(car, status)[0], '读取失败');
  assert.match(diagnosisLines(car, status, 'warning').join(''), /检查魔搭空间/);
  assert.match(historySummary(car), /347.*不代表连续失败.*7 次.*已有新数据/);
  assert.deepEqual(Array.from(samplingTimes(car, status.checked_at).children, e => e.textContent),
    ['车辆上报', '17:09:49', '后端接收', '17:16:57', '有效采样', '17:12:10']);
  car.problem = '';
  car.collecting = true;
  assert.equal(recordStatus(car, status)[2], 'active');
  car.health = { sample: 'repeated' };
  assert.equal(recordStatus(car, status)[2], 'waiting');
  car.health.moving_or_charging = true;
  assert.equal(recordStatus(car, status)[2], 'warning');
  car.last_sample = at('14:29:59');
  assert.match(historySummary(car), /尚无新数据/);
});

test('diagnosis offers distinct actions for login, grants, rate limit, write and transport failures', () => {
  const { recordStatus, diagnosisLines } = diagnostics();
  const car = { record: true, grants: { mileage: true }, problem: 'unavailable', health: { read_error: 'empty' } };
  assert.match(recordStatus(car, {})[1], /没有可用车况/);
  assert.match(diagnosisLines(car, {}, 'warning').join(''), /容器/);
  assert.match(recordStatus(car, { problem: 'upstream_auth' })[1], /重新验证/);
  assert.match(recordStatus(car, { problem: 'rate_limited' })[1], /避免反复刷新/);
  assert.match(recordStatus(car, { archive_ready: false })[1], /写入权限/);
  car.problem = '';
  car.health = { delayed: true };
  assert.equal(recordStatus(car, {})[0], '接收延迟');
  car.record = false;
  assert.equal(recordStatus(car, {})[0], '未开启');
  car.grants.mileage = false;
  assert.match(recordStatus(car, {})[1], /刷新车辆列表/);
});

test('a blocked read explains the affected step and retry without blaming the host or login', () => {
  const { accountHint, recordStatus, diagnosisLines, samplingTimes } = diagnostics(true);
  const now = Date.parse('2026-12-24T18:24:38');
  const car = { record: true, grants: { mileage: true }, problem: 'waf_blocked',
    health: { stage: 'signal', retry_at: now + 900000, delayed: true, moving_or_charging: true, sample: 'repeated' } };
  const [label, hint, tone] = recordStatus(car, {});
  assert.equal(label, '访问受限');
  assert.match(hint, /自动重试.*请勿反复刷新/);
  const advice = diagnosisLines(car, {}, tone).join('');
  assert.match(advice, /读取车况.*防火墙.*保留现有配对.*预计重试/);
  assert.doesNotMatch(advice, /休眠|重启|账号|登录|共享|IP|封禁|容器/);
  assert.deepEqual(Array.from(samplingTimes(car, now).children.slice(-2), e => e.textContent),
    ['预计重试', '18:39:38']);
  car.health = { stage: 'vehicle_list' };
  const listAdvice = diagnosisLines(car, {}, tone).join('');
  assert.match(listAdvice, /核对车辆列表.*防火墙/);
  assert.doesNotMatch(listAdvice, /预计重试/);
  car.problem = '';
  const status = { problem: 'waf_blocked' };
  assert.equal(recordStatus(car, status)[0], label);
  assert.match(accountHint(status.problem), /限制访问.*车辆列表/);
  assert.doesNotMatch(accountHint(status.problem), /刷新车辆列表|确认共享/);
  car.record = false;
  assert.equal(recordStatus(car, status)[0], '未开启');
  assert.equal(diagnosisLines(car, status, 'idle').length, 0);
});

test('only suspected outages prompt a host check, even when old samples are delayed', () => {
  const { recordStatus, diagnosisLines, historySummary } = diagnostics(true);
  const car = { record: true, grants: { mileage: true }, health: { delayed: true, stage: 'vehicle_list' } };
  assert.match(diagnosisLines(car, {}, 'warning').join(''), /是否休眠或重启/);
  for (const problem of ['rate_limited', 'upstream_auth', 'forbidden', 'archive_unavailable']) {
    car.problem = problem;
    assert.doesNotMatch(diagnosisLines(car, {}, recordStatus(car, {})[2]).join(''), /休眠|重启|防火墙/);
  }
  car.problem = 'unavailable';
  assert.match(recordStatus(car, {})[1], /核对车辆列表/);
  assert.equal(recordStatus(car, { problem: 'upstream_auth' })[0], '登录失效');
  assert.match(historySummary({ last_possible_gap: [1, 2] }), /可能有采集空档/);
});

test('storage estimates use real backup sizes and handle missing, declining and over-limit data', () => {
  let values, warnings;
  const context = {
    document: {
      getElementById: id => ({ addEventListener() {}, replaceChildren(...nodes) {
        const text = nodes.flatMap(n => n.children || [n]).map(n => n.textContent);
        if (id === 'storage') values = text;
        if (id === 'storage-summary') warnings = text;
      } }),
      createElement: () => ({ append(...nodes) { (this.children ??= []).push(...nodes); } }),
    },
    window: { addEventListener() {} },
  };
  runInNewContext(read('admin.js'), context);
  const field = label => values[values.indexOf(label) + 1];
  context.renderStorage({ used_bytes: null, backup_limit_bytes: 2048 });
  assert.equal(field('单包估算余量'), '未知');
  assert.equal(field('最近单包大小'), '未知');
  assert.match(field('备份日均变化'), /至少一天/);
  context.renderStorage({ used_bytes: 1024, backup_limit_bytes: 2048, last_backup_bytes: 800,
    backup_change_per_day: -55 });
  assert.equal(field('最近单包大小'), '800 B');
  assert.equal(field('单包估算余量'), '1 KiB');
  assert.equal(field('备份日均变化'), '−55 B');
  context.renderStorage({ used_bytes: 4096, backup_limit_bytes: 2048, backup_change_per_day: 2048,
    warnings: ['backup_limit'] });
  assert.equal(field('单包估算余量'), '0 B');
  assert.equal(field('备份日均变化'), '+2 KiB');
  assert.match(warnings.at(-1), /命令行分卷导出/);
});

test('dashboard, backup and restore use the dedicated header without credentials in URLs or payloads', async () => {
  const nodes = {}, calls = [];
  const context = {
    document: { getElementById: id => nodes[id] ??= { addEventListener(event, fn) { this[event] = fn; } } },
    window: { addEventListener() {}, isSecureContext: true },
    setTimeout() {}, clearTimeout() {}, AbortSignal,
    async fetch(path, options) {
      calls.push([path, options]);
      return { ok: true, status: 200, async json() { return { result: {} }; } };
    },
  };
  runInNewContext(read('admin.js'), context);
  const secret = 'synthetic-admin-credential-for-test';
  context.render = () => {};
  context.document.getElementById('admin').value = secret;
  await nodes.unlock.submit({ preventDefault() {} });
  assert.equal(nodes.admin.value, '');
  await context.transfer('backup', '{"confirm":"export"}', 'application/json');
  await context.transfer('restore', 'synthetic-data', 'application/octet-stream');
  assert.deepEqual(calls.map(([path]) => path), ['./admin/v1/status', './admin/v1/backup', './admin/v1/restore']);
  for (const [, options] of calls) {
    assert.equal(options.headers['X-LeapMore-Authorization'], 'Bearer ' + secret);
    assert.equal(options.headers.Authorization, undefined);
    assert.equal(options.body.includes(secret), false);
    assert.equal(options.credentials, 'omit');
    assert.equal(options.redirect, 'error');
  }
});

function invitationForm({ locked = false } = {}) {
  const html = read('index.html');
  const elements = Object.fromEntries([...html.matchAll(/\bid="([^"]+)"/g)].map(([, id]) => [id, {
    addEventListener(event, fn) { this[event] = fn; }, removeAttribute(name) { delete this[name]; },
    scrollIntoView() {}, select() { this.selected = true; }, replaceChildren() {}, append() {},
  }]));
  const form = html.match(/<fieldset id="scopes">([\s\S]*?)<\/fieldset>/)[1];
  const choices = [...form.matchAll(/<input\b[^>]*value="([^"]+)"[^>]*>/g)].map(([tag, value]) => ({
    value, checked: /\bchecked\b/.test(tag), disabled: /\bdisabled\b/.test(tag), parentElement: { textContent: value },
  }));
  const byName = name => choices.find(box => box.value === name);
  const key = elements['bluetooth-key'] = byName('bluetooth_key');
  const all = ['state', 'mileage', 'location', 'media', 'control', 'bluetooth', 'bluetooth_key'];
  const cars = ['first', 'second'].map((value, index) => ({
    value, checked: !index, dataset: Object.fromEntries(all.map(name => [name, 'true'])),
  }));
  elements.cars.querySelectorAll = () => cars.filter(car => car.checked);
  elements.scopes.querySelectorAll = selector => choices.filter(box => !selector.includes(':checked') || box.checked);
  elements.invite.querySelectorAll = () => [elements.cars, elements.scopes];
  elements.address.value = '';
  const context = {
    document: { getElementById: name => elements[name], createElement: () => ({}), forms: [] },
    window: { isSecureContext: true, addEventListener(event, fn) { this[event] = fn; } }, AbortSignal,
    location: { origin: 'https://example.invalid', pathname: '/studio/' }, URL, URLSearchParams,
    setTimeout() {}, clearTimeout() {},
  };
  runInNewContext(read('admin.js'), context);
  context.renderStorage = () => {};
  const configure = (public_url = '', signed_in = true, problem = '') =>
    context.setServiceAddress({ public_url, signed_in, problem });
  if (!locked) {
    runInNewContext("admin = 'fixture-admin'", context);
    configure();
  }
  const issue = () => elements.invite.submit({ preventDefault() {}, submitter: elements['make-code'] });
  return { context, choices, elements, byName, key, all, cars, configure, issue };
}

test('interval settings hide on an older backend, preserve edits and post all four fields without a refresh', async () => {
  const html = read('index.html').match(/<form id="intervals">([\s\S]+?)<\/form>/)[1];
  for (const [key, min] of Object.entries({ driving: 6, parked: 20, charging: 20, viewing: 6 })) {
    const tag = html.match(new RegExp('<input name="' + key + '"[^>]*>'))[0];
    assert.ok(tag.includes('min="' + min + '"') && tag.includes('max="3600"') && tag.includes('step="1"'));
    assert.equal(tag.includes('required'), ['driving', 'parked'].includes(key));
  }
  const { context, elements } = invitationForm();
  const panel = elements['interval-panel'], form = elements.intervals;
  const defaults = { driving: 15, parked: 60, charging: null, viewing: null };
  form.elements = Object.fromEntries(Object.keys(defaults).map(key => [key, {
    validity: {}, focus() {}, get valueAsNumber() { return Number(this.value); },
    set defaultValue(value) { this.initial = String(value); }, get defaultValue() { return this.initial; },
  }]));
  form.reportValidity = () => true;
  elements.vehicles.querySelector = () => null;
  const save = () => form.submit({ preventDefault() {} });
  const calls = [];
  let latest;
  context.send = async (method, body) => {
    calls.push(method);
    if (body) latest = { ...body };
    if (calls.length === 1) throw new Error('lost response');
    return { intervals: latest, vehicles: [] };
  };
  context.renderIntervals(undefined);
  assert.equal(panel.hidden, true);
  await save();
  context.renderIntervals(defaults);
  assert.equal(panel.hidden, false);
  const { driving, parked, charging, viewing } = form.elements;
  assert.deepEqual([driving.value, parked.value, charging.value, viewing.value], ['15', '60', '', '']);
  driving.value = '61';
  await save();
  assert.match(elements.notice.textContent, /行驶间隔不能超过驻车间隔/);
  assert.equal(calls.length, 0);
  driving.value = '20';
  charging.value = '55';
  context.renderIntervals({ ...defaults, viewing: 25 });
  assert.equal(charging.value, '55');
  assert.equal(viewing.value, '25');
  await save();
  assert.deepEqual(latest, { driving: 20, parked: 60, charging: 55, viewing: 25 });
  assert.match(elements.notice.textContent, /已保存/);
  charging.value = '';
  await save();
  assert.deepEqual(calls, ['intervals', 'status', 'intervals']);
  assert.equal(latest.charging, null);
  assert.equal(charging.defaultValue, '');
  assert.equal(elements.vehicles.inert, false);
  assert.equal(elements.refresh.disabled, false);
  context.lock();
  assert.equal(panel.hidden, true);
  assert.equal(panel.open, false);
});

test('pairing links stay in the fragment, copy only on request, expire and lock cleanly', async () => {
  const { context, elements, configure } = invitationForm();
  const writes = [];
  let now = Date.now();
  context.Date = class extends Date { static now() { return now; } };
  context.navigator = { clipboard: { writeText: async value => writes.push(value) } };
  context.send = async () => ({ code: 'fixture-pair', expires_at: now + 300_000 });
  const issue = () => elements.invite.submit({ preventDefault() {}, submitter: elements['make-code'] });
  const copy = () => elements['copy-link'].click({ preventDefault() {} });
  configure();
  elements.address.value = 'https://edited.invalid';
  await issue();
  assert.equal(elements['copy-link'].hidden, false);
  assert.deepEqual(writes, []);
  await copy();
  assert.deepEqual(writes, [elements['open-app'].href]);
  const link = new URL(writes[0]);
  assert.equal(link.protocol, 'com.leapmore.app:');
  assert.equal(link.host, 'pair');
  assert.equal(link.search, '');
  assert.deepEqual(Object.fromEntries(new URLSearchParams(link.hash.slice(1))), {
    kind: 'server', url: 'https://example.invalid/studio', code: 'fixture-pair',
  });
  now += 300_001;
  await copy();
  assert.equal(elements.ticket.hidden, true);
  assert.equal(writes.length, 1);
  configure('https://studio.invalid:8443/');
  await issue();
  context.navigator.clipboard = {};
  await copy();
  assert.ok(elements['link-value'].selected && !elements['manual-link'].hidden);
  assert.equal(new URLSearchParams(new URL(elements['link-value'].value).hash.slice(1)).get('url'),
    'https://studio.invalid:8443');
  context.lock();
  assert.equal(elements['link-value'].value, '');
  assert.equal(elements['open-app'].href, undefined);
  assert.ok(elements['copy-link'].hidden && elements['manual-link'].hidden);
});

function studioFrame(context) {
  context.window.top = {};
  context.document.documentElement = { dataset: { studio: '1' } };
  context.location = new URL('https://my-c10.ms.show/preview/?t=123&studio_token=synthetic-secret#private');
}

test('Studio sends just the mobile API origin and pairing code, never the browser URL or credentials', async () => {
  const { context, elements, issue } = invitationForm({ locked: true });
  studioFrame(context);
  const calls = [], writes = [];
  context.navigator = { clipboard: { writeText: async value => writes.push(value) } };
  context.fetch = async (path, options) => {
    calls.push([path, options]);
    const result = path.endsWith('/status')
      ? { signed_in: true, simulated: true, vehicles: [], devices: [] }
      : { code: 'fixture-pair', expires_at: Date.now() + 300_000 };
    return { ok: true, status: 200, async json() { return { result }; } };
  };
  const unlock = async () => {
    elements.admin.value = 'fixture-admin';
    await elements.unlock.submit({ preventDefault() {} });
  };
  await issue();
  assert.deepEqual(calls, []);
  await unlock();
  const api = 'https://studio-my-c10.api-inference.modelscope.net';
  assert.equal(elements.address.value, api);
  await issue();
  assert.deepEqual(calls.map(([path]) => path), ['./admin/v1/status', './admin/v1/invite']);
  for (const [, options] of calls) {
    assert.equal(options.headers['X-LeapMore-Authorization'], 'Bearer fixture-admin');
    assert.equal(options.headers.Authorization, undefined);
    assert.equal(options.credentials, 'same-origin');
    assert.equal(options.redirect, 'error');
    assert.doesNotMatch(JSON.stringify(options), /studio_token|synthetic-secret|preview/);
  }
  assert.equal(elements['studio-help'].hidden, false);
  assert.deepEqual(writes, []);
  await elements['copy-link'].click({ preventDefault() {} });
  const link = new URL(elements['open-app'].href);
  assert.deepEqual(writes, [link.href]);
  assert.equal(link.search, '');
  assert.deepEqual([...new URLSearchParams(link.hash.slice(1))], [
    ['kind', 'server'], ['url', api], ['code', 'fixture-pair'],
  ]);
  context.window.pagehide();
  assert.ok(elements['studio-help'].hidden && elements.ticket.hidden);
  assert.equal(elements['open-app'].href, undefined);
  assert.equal(elements.address.value, '');
  assert.equal(elements.invitation.value, '');
  await elements['copy-link'].click({ preventDefault() {} });
  await issue();
  assert.equal(calls.length, 2);
  assert.equal(writes.length, 1);
});

test('only a genuine Studio HTTPS preview inside a frame derives the API address', async () => {
  const { context, elements, configure, issue } = invitationForm();
  context.send = async () => ({ code: 'fixture-pair', expires_at: Date.now() + 300_000 });
  studioFrame(context);
  context.location = { pathname: '/', origin: '' };
  for (const host of ['https://sample.ms.show.invalid', 'https://demo.forged.ms.show',
    'https://user@demo.ms.show', 'https://-demo.ms.show', 'https://demo-.ms.show',
    'https://demo.ms.show:8080', 'http://demo.ms.show', 'https://' + 'a'.repeat(57) + '.ms.show']) {
    context.location.origin = host;
    configure();
    await issue();
    assert.ok(elements['studio-help'].hidden && elements['copy-link'].hidden, host);
    assert.equal(elements.address.value, '');
  }
  for (const slug of ['a', 'a'.repeat(56)]) {
    context.location.origin = 'https://' + slug + '.ms.show';
    configure();
    await issue();
    assert.equal(elements.address.value, 'https://studio-' + slug + '.api-inference.modelscope.net');
    assert.equal(elements['studio-help'].hidden, false);
  }
  context.document.documentElement.dataset.studio = '0';
  configure();
  await issue();
  assert.ok(elements['copy-link'].hidden);
  context.window.top = context.window.self;
  configure();
  await issue();
  assert.equal(elements.address.value, context.location.origin);
  assert.ok(elements['studio-help'].hidden);
  context.document.documentElement.dataset.studio = '1';
  configure();
  await issue();
  assert.ok(elements['studio-help'].hidden && elements['copy-link'].hidden);
});

test('explicit Studio public URL wins, unsafe overrides are not copied or displayed', async () => {
  const { context, elements, configure, issue } = invitationForm();
  studioFrame(context);
  context.send = async () => ({ code: 'fixture-pair', expires_at: Date.now() + 300_000 });
  configure('https://custom.invalid:8443/server/');
  await issue();
  const target = new URLSearchParams(new URL(elements['open-app'].href).hash.slice(1));
  assert.equal(target.get('url'), 'https://custom.invalid:8443/server');
  assert.ok(elements['studio-help'].hidden);
  for (const bad of ['https://demo.ms.show/?studio_token=synthetic-secret', 'https://secret@demo.ms.show',
    'https://example.invalid/#private', 'http://example.invalid']) {
    configure(bad);
    await issue();
    assert.equal(elements.address.value, '');
    assert.equal(elements['open-app'].href, undefined);
    assert.ok(elements['copy-link'].hidden && elements['studio-help'].hidden);
  }
});

test('signed-out, reauthentication and relocked sessions cannot expose stale invitations', async () => {
  const { context, elements, configure, issue } = invitationForm();
  studioFrame(context);
  let resolveInvitation;
  context.send = () => new Promise(resolve => { resolveInvitation = resolve; });
  configure('', false);
  await issue();
  configure('', true, 'upstream_auth');
  await issue();
  assert.equal(resolveInvitation, undefined);
  assert.equal(elements.address.value, '');
  configure();
  const waiting = issue();
  context.lock();
  runInNewContext("admin = 'fixture-admin'", context);
  configure();
  resolveInvitation({ code: 'expired-fixture-pair', expires_at: Date.now() + 300_000 });
  await waiting;
  assert.ok(elements['studio-help'].hidden && elements.ticket.hidden);
  assert.equal(elements.invitation.value, '');
  assert.equal(elements['open-app'].href, undefined);
  assert.equal(elements['link-value'].value, '');
});

test('Studio pairing guidance links only to the token settings without a referrer', () => {
  const template = read('index.html');
  const help = template.match(/<div id="studio-help"[^>]*hidden>([\s\S]*?)<\/div>/)[1];
  assert.match(help, /href="https:\/\/modelscope\.cn\/my\/settings\/token".*rel="noopener noreferrer".*referrerpolicy="no-referrer"/);
  assert.match(help, /只读.*平台资源.*完整连接.*控车.*HA/);
  assert.match(help, /请勿分享个人令牌/);
});

test('insecure, embedded or malformed service addresses cannot produce a pairing link', async () => {
  const { context, elements, configure } = invitationForm();
  context.send = async () => ({ code: 'fixture-pair', expires_at: Date.now() + 300_000 });
  for (const address of ['http://127.0.0.1:7860', 'https://bad.invalid:0', 'https://bad.invalid:65536',
    'https://name@bad.invalid', 'https://@bad.invalid', 'https://bad.invalid/path%2froute',
    'https://bad.invalid?payload=1', 'https://bad.invalid/#fragment', 'https://embedded.invalid']) {
    if (address.includes('embedded')) context.window.top = {};
    configure(address);
    await elements.invite.submit({ preventDefault() {}, submitter: elements['make-code'] });
    assert.ok(elements['copy-link'].hidden && elements['open-app'].hidden);
    assert.equal(elements['open-app'].href, undefined);
    assert.equal(elements.invitation.value, 'fixture-pair');
  }
});

test('full mode selects per-car grants, keeps manual exclusions and isolates history location', async () => {
  const { context, choices, elements, byName, key, all, cars } = invitationForm();
  let sent;
  context.send = async (op, body) => {
    assert.equal(op, 'invite');
    sent = JSON.parse(JSON.stringify(body));
    return { code: 'test', expires_at: Date.now() + 1000 };
  };
  const change = (target, checked) => {
    target.checked = checked;
    elements.invite.change({ target });
  };
  const issue = () => elements.invite.submit({ preventDefault() {}, submitter: elements['make-code'] });
  assert.ok(choices.every(box => box.checked));
  change(cars[0], false);
  assert.ok(elements['make-code'].disabled && choices.every(box => !box.checked));
  change(cars[0], true);
  assert.ok(!key.disabled && key.checked);
  await issue();
  assert.deepEqual(sent, { purpose: 'full', grants: { first: all } });
  assert.match(elements['ticket-how'].textContent, /允许远程控车/);
  assert.match(elements['ticket-how'].textContent, /不会自动开通/);
  change(cars[1], true);
  await issue();
  assert.deepEqual(sent.grants, { first: all, second: all });
  delete cars[1].dataset.bluetooth_key;
  delete cars[1].dataset.location;
  delete cars[1].dataset.mileage;
  cars[0].dataset.suffix = '0001';
  change(cars[1], true);
  assert.ok(key.checked && !key.disabled && byName('location').checked);
  assert.match(elements['scope-note'].textContent, /location仅限尾号 0001/);
  await issue();
  assert.deepEqual(sent.grants.first, all);
  assert.deepEqual(sent.grants.second, ['state', 'media', 'control', 'bluetooth']);
  assert.match(elements['ticket-how'].textContent, /已为支持定位的车辆开启位置与轨迹/);
  cars[1].dataset.controlRequiresLocation = 'true';
  change(cars[1], true);
  await issue();
  assert.deepEqual(sent.grants.first, all);
  assert.deepEqual(sent.grants.second, ['state', 'media', 'bluetooth']);
  delete cars[1].dataset.controlRequiresLocation;
  change(elements['history-purpose'], true);
  assert.ok(elements['make-code'].disabled);
  change(cars[1], false);
  assert.ok(byName('mileage').disabled && byName('mileage').checked);
  assert.ok(!byName('location').checked && !byName('location').disabled);
  assert.ok(key.disabled && !key.checked);
  await issue();
  assert.deepEqual(sent, { purpose: 'history', grants: { first: ['state', 'mileage'] } });
  change(elements['history-purpose'], false);
  assert.ok(choices.every(box => box.checked));
  change(byName('media'), false);
  change(byName('control'), false);
  assert.ok(key.disabled && !key.checked);
  change(elements['history-purpose'], true);
  assert.ok(!byName('location').checked);
  change(byName('location'), true);
  await issue();
  assert.deepEqual(sent, { purpose: 'history', grants: { first: ['state', 'mileage', 'location'] } });
  change(elements['history-purpose'], false);
  await issue();
  assert.deepEqual(sent.grants.first, ['state', 'mileage', 'location', 'bluetooth']);
  assert.match(elements['ticket-how'].textContent, /不授予远程控车/);
  change(byName('control'), true);
  assert.ok(!key.disabled && !key.checked);
  for (const dependency of ['control', 'bluetooth']) {
    change(key, true);
    change(byName(dependency), false);
    assert.ok(key.disabled && !key.checked);
    change(byName(dependency), true);
    assert.ok(!key.disabled && !key.checked);
  }
  cars[1].dataset.control = 'false';
  change(cars[1], true);
  assert.ok(!key.disabled && !key.checked && byName('control').checked);
  await issue();
  assert.ok(sent.grants.first.includes('control') && !sent.grants.second.includes('control'));
  change(cars[1], false);
  assert.ok(byName('control').checked && !key.checked && !byName('media').checked);
  cars[0].dataset.controlRequiresLocation = 'true';
  change(byName('location'), false);
  assert.ok(byName('control').disabled && !byName('location').checked);
  change(byName('location'), true);
  assert.ok(!byName('control').disabled && byName('control').checked);
  delete cars[0].dataset.control;
  change(cars[0], true);
  assert.ok(byName('control').disabled && !byName('control').checked);
});

test('the per-car action requires confirmation, never edits a history phone and permits offline withdrawal', async () => {
  const element = tag => ({
    tag, children: [], addEventListener(event, fn) { this[event] = fn; },
    append(...nodes) { this.children.push(...nodes); }, replaceChildren() { this.children.length = 0; },
    setAttribute(name, value) { this[name] = value; },
  });
  const nodes = {};
  const context = {
    document: { createElement: element, getElementById: id => nodes[id] ??= element(id) },
    window: { addEventListener() {} },
  };
  runInNewContext(read('admin.js'), context);
  const actions = [], warnings = [], rendered = [];
  let confirmed = false;
  context.confirm = message => { warnings.push(message); return confirmed; };
  context.send = async (op, params) => { actions.push([op, JSON.parse(JSON.stringify(params))]); return 'updated'; };
  context.render = reply => rendered.push(reply);
  context.renderDevices({
    vehicles: [
      { name: 'A', suffix: '1010', vehicle_ref: 'a', grants: { control: true, location: true },
        pairing_scopes: ['state', 'location', 'media', 'control'] },
      { name: 'B', suffix: '2020', vehicle_ref: 'b', grants: { control: false, location: false },
        pairing_scopes: ['state', 'media'] },
      { name: 'C', suffix: '3030', vehicle_ref: 'c', grants: { control: true, location: true },
        pairing_scopes: ['state', 'location', 'media', 'control'], control_requires_location: true },
    ],
    devices: [
      { device_id: 'first', label: '手机甲', history_only: false,
        grants: { a: ['state'], b: ['state'], c: ['state'],
          offline: ['state', 'control', 'bluetooth', 'bluetooth_key', 'location', 'media'] } },
      { device_id: 'second', label: '手机乙', history_only: true, grants: { a: ['state', 'mileage'] } },
    ],
  });
  const [first, second] = nodes.devices.children;
  const [, available, restricted, needsLocation, offline] = first.children;
  const action = (row, scope) => row.children[1].children.find(button => button['data-scope'] === scope);
  assert.ok(action(needsLocation, 'control').disabled && !action(needsLocation, 'location').disabled);
  assert.ok(action(restricted, 'location').disabled && !action(restricted, 'media').disabled);
  assert.equal(second.children[1].children.length, 1);
  const expected = [];
  for (const [scope, label] of [['control', '控车'], ['location', '位置'], ['media', '媒体']]) {
    assert.equal(action(available, scope).textContent, '开启' + label);
    assert.match(action(available, scope)['aria-label'], /手机甲.*1010/);
    assert.equal(action(offline, scope).textContent, '收回' + label);
    const click = row => action(row, scope).click({ preventDefault() {} });
    confirmed = false;
    await click(available);
    assert.equal(actions.length, expected.length);
    confirmed = true;
    await click(available);
    if (scope !== 'media') await click(restricted);
    await click(offline);
    expected.push([scope, { device_id: 'first', vehicle_ref: 'a', enabled: true }],
      [scope, { device_id: 'first', vehicle_ref: 'offline', enabled: false }]);
    assert.deepEqual(actions, expected);
    assert.match(warnings.at(-1), scope === 'control' ? /蓝牙钥匙.*重新配对/ : /停车照片/);
  }
  assert.deepEqual(rendered, Array(6).fill('updated'));
});

test('pairing instructions follow the transport and the requested phone mode', async () => {
  const { context, elements, configure, issue } = invitationForm();
  context.send = async () => ({ code: 'fixture-pair', expires_at: Date.now() + 300_000 });
  configure('https://127.0.0.1:7860');
  await issue();
  assert.ok(elements['copy-link'].hidden && elements['token-step'].hidden);
  assert.match(elements['manual-help'].textContent, /HTTPS/);
  assert.match(elements['phone-finish'].textContent, /确认连接/);
  studioFrame(context);
  configure();
  elements['history-purpose'].checked = true;
  context.updateInvitation();
  await issue();
  assert.match(elements['phone-path'].textContent, /记录同步.*仅同步记录.*魔搭/);
  assert.match(elements['phone-finish'].textContent, /配对并同步记录/);
  assert.equal(elements['manual-link'].hidden, false);
  assert.equal(elements['link-value'].value, elements['open-app'].href);
  assert.equal(elements['token-step'].hidden, false);
  assert.equal(elements.invitation.value, 'fixture-pair');
  const ticket = read('index.html').split('id="ticket"')[1].split('id="ticket-how"')[0];
  assert.doesNotMatch(ticket, /<details/);
  assert.match(ticket, /id="copy-link".*class="secondary pair-copy"[\s\S]*?id="studio-help"[\s\S]*?id="invitation"[\s\S]*?id="copy".*class="secondary pair-copy"/);
  assert.equal(elements['studio-help'].hidden, false);
});

const studioStatus = { backend_version: '0.4.9', deployment: 'studio', managed_updates: true };

test('a managed update requires an explicit backup check, exact version, and separate redeployment', async () => {
  const { context, elements } = invitationForm();
  const calls = [], notes = [];
  elements['update-notes'].replaceChildren = (...items) => notes.splice(0, notes.length, ...items);
  elements.notice.textContent = '配对码已生成';
  context.send = async (op, body) => {
    calls.push([op, JSON.parse(JSON.stringify(body ?? {}))]);
    if (op === 'status') return studioStatus;
    if (op === 'updates') return { version: '0.4.10', notes: ['<script>test</script>', 12] };
    return op === 'prepare' ? { version: body.version } : {};
  };
  await context.startUpdateCheck(studioStatus);
  await context.startUpdateCheck(studioStatus);
  assert.match(elements['update-title'].textContent, /可更新至 0\.4\.10/);
  assert.deepEqual(notes.map(note => note.textContent), ['<script>test</script>']);
  assert.equal(elements['update-prepare'].hidden, false);
  assert.equal(elements['update-prepare'].disabled, true);
  await elements['update-prepare'].click();
  assert.deepEqual(calls, [['updates', {}]]);
  elements['update-backed-up'].checked = true;
  elements['update-backed-up'].change();
  assert.equal(elements['update-prepare'].disabled, false);
  await Promise.all([elements['update-prepare'].click(), elements['update-prepare'].click()]);
  assert.equal(elements['update-redeploy'].hidden, false);
  assert.equal(elements['update-guide'].hidden, true);
  assert.equal(elements['update-backed-up'].checked, false);
  assert.match(elements['update-title'].textContent, /后端 0\.4\.9 .*已准备 0\.4\.10/);
  await elements['update-cancel'].click();
  assert.equal(elements['update-redeploy'].hidden, true);
  assert.match(elements['update-message'].textContent, /已取消/);
  await elements['update-check'].click();
  assert.deepEqual(calls.slice(1), [['prepare', { version: '0.4.10' }], ['cancelupdate', {}],
    ['status', {}], ['updates', { manual: true }]]);
  assert.equal(elements.notice.textContent, '配对码已生成');
});

test('older dashboards skip checks, Docker and unmanaged Studios only show manual instructions', async () => {
  for (const deployment of ['studio', 'docker']) {
    const { context, elements } = invitationForm();
    const calls = [];
    context.send = async op => { calls.push(op); return { version: '1.0.0' }; };
    await context.startUpdateCheck({});
    assert.equal(calls.length, 0);
    await context.startUpdateCheck({ ...studioStatus, deployment, managed_updates: deployment === 'docker' });
    assert.match(elements['update-method'].textContent, deployment === 'docker' ? /原数据卷/ : /手动更新/);
    assert.equal(elements['update-prepare'].hidden, true);
    assert.equal(elements['update-cancel'].hidden, true);
    elements['update-backed-up'].checked = true;
    await elements['update-prepare'].click();
    await elements['update-cancel'].click();
    assert.deepEqual(calls, ['updates']);
  }
});

test('older, malformed, or unreachable releases never offer an upgrade, and pending work survives offline checks', async () => {
  const { context, elements } = invitationForm();
  for (const version of ['0.4.8', '0.4.9', '0.5.0-rc.1', '1.2', '2.0.0/invalid', undefined]) {
    context.send = async op => op === 'status' ? studioStatus : { version };
    await context.startUpdateCheck(studioStatus);
    await elements['update-check'].click();
    assert.equal(elements['update-guide'].hidden, true);
    assert.equal(elements['update-prepare'].hidden, true);
    assert.doesNotMatch(elements['update-title'].textContent, /可更新/);
  }
  context.send = async op => {
    if (op === 'status') return { ...studioStatus, update_pending: '0.5.0' };
    throw new Error('update_unavailable');
  };
  await elements['update-check'].click();
  assert.match(elements['update-message'].textContent, /暂时无法/);
  assert.match(elements['update-title'].textContent, /已准备 0\.5\.0/);
  assert.equal(elements['update-cancel'].hidden, false);
  assert.equal(elements['update-redeploy'].hidden, false);
});

test('an interrupted or rejected preparation never claims a successful deployment', async () => {
  for (const problem of ['busy_recording', 'invalid_update', 'insufficient_space', 'update_conflict', 'mismatch']) {
    const { context, elements } = invitationForm();
    context.send = async op => {
      if (op === 'updates') return { version: '0.5.0' };
      if (problem === 'mismatch') return { version: '0.5.1' };
      throw new Error(problem);
    };
    await context.startUpdateCheck({ ...studioStatus, update_result: 'failed' });
    assert.match(elements['update-message'].textContent, /上次更新未完成/);
    elements['update-backed-up'].checked = true;
    await elements['update-prepare'].click();
    assert.equal(elements['update-message'].className, 'warning');
    assert.equal(elements['update-redeploy'].hidden, true);
    assert.equal(elements['update-backed-up'].checked, false);
    assert.equal(elements['update-check'].disabled, false);
  }
});

test('a delayed 401 from a prior check cannot lock or overwrite a new session with the same admin token', async () => {
  const { context, elements } = invitationForm();
  let finish;
  context.fetch = () => new Promise(resolve => { finish = resolve; });
  const previous = context.startUpdateCheck(studioStatus);
  context.lock();
  runInNewContext("admin = 'fixture-admin'", context);
  context.fetch = async () => ({ ok: true, status: 200, json: async () => ({ result: { version: '0.6.0' } }) });
  await context.startUpdateCheck({ ...studioStatus, update_pending: '0.5.0' });
  finish({ ok: false, status: 401, json: async () => ({ error: { code: 'unauthorized' } }) });
  await previous;
  assert.equal(elements['backend-update'].hidden, false);
  assert.equal(elements['backend-update'].open, true);
  assert.match(elements['update-title'].textContent, /已准备 0\.5\.0/);
});

test('a lost cancel reply requires a fresh status before recommending a redeploy', async () => {
  const { context, elements } = invitationForm();
  const status = { ...studioStatus, update_pending: '0.5.0' };
  context.send = async op => {
    if (op === 'status') return status;
    if (op === 'cancelupdate') throw new Error('interrupted');
    return { version: '0.5.0' };
  };
  await context.startUpdateCheck(status);
  await elements['update-cancel'].click();
  assert.match(elements['update-message'].textContent, /无法确认/);
  assert.equal(elements['update-redeploy'].hidden, true);
  await elements['update-check'].click();
  assert.equal(elements['update-redeploy'].hidden, false);
});

test('simulation checks on request only and incompatible dependency updates require manual deployment', async () => {
  const { context, elements } = invitationForm();
  const calls = [];
  context.send = async op => {
    calls.push(op);
    return op === 'status' ? studioStatus : { version: '0.5.0', compatible: false };
  };
  await context.startUpdateCheck({ ...studioStatus, simulated: true });
  assert.deepEqual(calls, []);
  await elements['update-check'].click();
  assert.deepEqual(calls, ['status', 'updates']);
  assert.equal(elements['update-prepare'].hidden, true);
  assert.match(elements['update-method'].textContent, /手动更新/);
});
