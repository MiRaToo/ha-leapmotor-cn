// node --test server/tests/test_studio_setup.mjs
// No browser or platform account. The Python test verifies the production payload.
import { strict as assert } from 'node:assert';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { runInNewContext } from 'node:vm';

const template = readFileSync(new URL('../../tools/studio_setup.html', import.meta.url), 'utf8');
const sample = Uint8Array.from([80, 75, 3, 4, 0, 255, 128, 0]);
const code = template.match(/<script>([\s\S]*?)<\/script>/)[1]
  .replace('__UPLOAD_B64__', Buffer.from(sample).toString('base64'));

function exercise({ embedded = false, denyCopy = false, random = 'working' } = {}) {
  let id = 0;
  const timers = new Map(), borrowed = [], copies = [], blobs = [], saved = [], revoked = [];
  const events = () => ({ addEventListener(type, fn) { this[type] = fn; } });
  const elements = [...template.matchAll(/<(button|input|span|code|div|a|section)\b([^>]*)>/g)]
    .map(([markup, tag, attributes], i) => {
      const attrs = Object.fromEntries([...attributes.matchAll(/([\w-]+)="([^"]*)"/g)]
        .map(([, key, value]) => [key, value]));
      return {
        ...events(), ...attrs, tag, hidden: /\bhidden\b/.test(markup), disabled: /\bdisabled\b/.test(markup),
        value: '', textContent: tag === 'code' ? template.split(markup)[1].split('<')[0] : '',
        dataset: { reveal: attrs['data-reveal'], copy: attrs['data-copy'] },
        focus() {}, select() { this.selected = true; },
        setSelectionRange(start, end) { this.selection = [start, end]; },
        setAttribute(key, value) { this[key] = value; },
        removeAttribute(key) { delete this[key]; },
        getBoundingClientRect() { return { top: i * 10 }; },
      };
    });
  const by = key => Object.fromEntries(elements.filter(el => el[key]).map(el => [el[key], el]));
  const controls = by('id'), reveal = by('data-reveal'), copy = by('data-copy');
  const document = {
    ...events(), documentElement: { scrollHeight: 2000 }, body: { append() {} },
    getElementById(name) { return controls[name]; },
    querySelectorAll(selector) {
      if (selector === '[data-reveal]') return Object.values(reveal);
      if (selector === '[data-copy]') return Object.values(copy);
      if (selector === 'section') return elements.filter(el => el.tag === 'section');
      if (selector === 'nav a') return elements.filter(el => el.href?.startsWith('#'));
      throw new Error('unknown selector');
    },
    createElement(tag) {
      assert.equal(tag, 'a');
      return { click() { saved.push([this.href, this.download]); }, remove() {} };
    },
  };
  const window = { ...events(), innerHeight: 700, scrollY: 0 };
  window.self = window;
  window.top = embedded ? {} : window;
  const context = {
    document, window, atob, btoa, Blob, Uint8Array,
    crypto: { getRandomValues(buffer) {
      if (random === 'unsupported') throw new Error('unavailable');
      borrowed.push(buffer);
      buffer.fill(random === 'repeated' || borrowed.length % 2 === 0 ? 255 : 251);
      return buffer;
    } },
    navigator: { clipboard: { async writeText(value) {
      if (denyCopy) throw new Error('denied');
      copies.push(value);
    } } },
    URL: {
      createObjectURL(blob) { blobs.push(blob); return 'blob:fixture-' + blobs.length; },
      revokeObjectURL(url) { revoked.push(url); },
    },
    setTimeout(fn, ms) { timers.set(++id, { fn, ms }); return id; },
    clearTimeout(key) { timers.delete(key); },
  };
  runInNewContext(code, context);
  return { controls, reveal, copy, document, window, borrowed, copies, saved, blobs, revoked, timers };
}

test('one explicit download preserves arbitrary ZIP bytes, gives no credentials and releases the URL', async () => {
  const { controls, blobs, saved, revoked, borrowed, copies, timers, window } = exercise();
  assert.deepEqual([blobs.length, saved.length, borrowed.length, copies.length], [0, 0, 0, 0]);
  controls['save-package'].click();
  assert.equal(blobs.length, 1);
  assert.equal(blobs[0].type, 'application/zip');
  assert.deepEqual(new Uint8Array(await blobs[0].arrayBuffer()), sample);
  assert.deepEqual(saved, [['blob:fixture-1', 'leapmore-studio.zip']]);
  assert.equal(borrowed.length, 0);
  [...timers.values()].find(t => t.ms === 60_000).fn();
  assert.deepEqual(revoked, ['blob:fixture-1']);
  controls['save-package'].click();
  window.pagehide();
  assert.deepEqual(revoked, ['blob:fixture-1', 'blob:fixture-2']);
});

test('two independent 32-byte base64url values, deliberate copying, masking and clearing', async () => {
  const { controls, reveal, copy, window, document, borrowed, copies } = exercise();
  const ids = ['data-key', 'admin-token'];
  const fields = ids.map(id => controls[id]);
  assert.ok(fields.every(field => !field.value && field.type === 'password'));
  assert.ok(ids.every(id => reveal[id].disabled && copy[id].disabled));
  assert.equal(borrowed.length, 0);
  controls.generate.click();
  assert.equal(controls.generate.hidden, true);
  assert.equal(borrowed.length, 2);
  assert.ok(borrowed.every(bytes => bytes.byteLength === 32 && bytes.every(n => n === 0)));
  const values = fields.map(field => field.value);
  assert.deepEqual(values, [251, 255].map(n => Buffer.alloc(32, n).toString('base64url')));
  assert.ok(values.every(value => /^[A-Za-z0-9_-]{43}$/.test(value)));
  assert.ok(fields.every(field => field.type === 'password'));
  assert.equal(copies.length, 0);
  controls.generate.click();
  assert.equal(borrowed.length, 2);
  for (const [index, id] of ids.entries()) {
    reveal[id].click();
    assert.equal(fields[index].type, 'text');
    assert.deepEqual(fields[index].selection, [0, 43]);
    assert.equal(fields[1 - index].type, 'password');
    document.hidden = true;
    document.visibilitychange();
    assert.equal(fields[index].type, 'password');
    document.hidden = false;
    reveal[id].click();
    window.blur();
    assert.equal(fields[index].type, 'password');
    await copy[id].click();
    assert.equal(copies.at(-1), values[index]);
    assert.ok(!controls.feedback.textContent.includes(values[index]));
  }
  for (const id of ['data-name', 'admin-name']) await copy[id].click();
  assert.deepEqual(copies.slice(2), ['LEAPMORE_DATA_KEY', 'LEAPMORE_ADMIN_TOKEN']);
  controls.clear.click();
  assert.ok(!controls.confirm.hidden);
  controls.cancel.click();
  assert.deepEqual(fields.map(field => field.value), values);
  controls.clear.click();
  controls.erase.click();
  assert.ok(fields.every(field => !field.value && field.type === 'password'));
  assert.ok(!controls.generate.hidden && controls.clear.hidden);
  controls.generate.click();
  window.pagehide();
  assert.ok(fields.every(field => !field.value));
  controls.generate.click();
  window.pageshow({ persisted: true });
  assert.ok(fields.every(field => !field.value));
});

test('clipboard denial never reveals the value without an explicit action', async () => {
  const { controls, copy, reveal, copies } = exercise({ denyCopy: true });
  controls.generate.click();
  await copy['data-key'].click();
  assert.match(controls.feedback.textContent, /手动复制/);
  assert.equal(copies.length, 0);
  assert.equal(controls['data-key'].type, 'password');
  reveal['data-key'].click();
  assert.equal(controls['data-key'].type, 'text');
  assert.deepEqual(controls['data-key'].selection, [0, 43]);
});

test('missing or repeated randomness cannot produce a deployable secret', () => {
  for (const random of ['unsupported', 'repeated']) {
    const { controls, copy } = exercise({ random });
    controls.generate.click();
    assert.match(controls.feedback.textContent, /无法安全生成/);
    assert.ok(!controls['data-key'].value && !controls['admin-token'].value);
    assert.ok(copy['admin-token'].disabled && !controls.generate.hidden);
  }
});

test('embedded previews cannot trigger downloads, generation or clipboard writes', async () => {
  const { controls, copy, borrowed, copies, saved } = exercise({ embedded: true });
  assert.ok(controls.generate.disabled && controls['save-package'].disabled);
  controls.generate.click();
  controls['save-package'].click();
  await copy['data-name'].click();
  assert.deepEqual([borrowed.length, saved.length, copies.length], [0, 0, 0]);
});
