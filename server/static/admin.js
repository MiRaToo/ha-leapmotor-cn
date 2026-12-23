'use strict';
const $ = id => document.getElementById(id);
let admin = '', timeout, expiry;
let pairingTarget = null, pairingLink = '', validUntil = 0;
const excludedScopes = new Set();
let historyLocation = false;
const errors = {
  unauthorized: '管理员密文无效，请核对部署设置。',
  rate_limited: '请求过于频繁，请等待一段时间再试。零跑风控期间请至少等 15 分钟。',
  forbidden: '此账号没有对应权限，请在官方 App 检查共享设置。',
  history_only: '这部手机仅同步记录，不能在此更改授权。',
  not_found: '这部手机已被撤销。请点「刷新状态」更新列表。',
  upstream_auth: '零跑登录已失效或验证码不正确，请重新验证。',
  upstream_unavailable: '暂时无法从零跑读取车辆列表。已有配对仍保留，请稍后点「刷新状态」。',
  vehicle_unavailable: '未发现可用车辆，请检查车辆共享状态。',
  expired: '验证码已过期，请重新申请。',
  invalid_format: '请核对填写的内容。',
  invalid_backup: '备份文件不完整，或数据密钥和运行模式与备份不一致。',
  conflict: '此实例已绑定其他账号。请登录原子账号，或为另一个账号使用独立数据目录。',
  archive_unavailable: '后端暂时无法写入档案，请检查存储配额。',
  unavailable: '服务暂时不可用，请检查后端状态。',
};
function report(text, problem = false) {
  $('notice').textContent = text;
  $('notice').hidden = !text;
  $('notice').className = problem ? 'error' : '';
}
function node(tag, text, css) {
  const el = document.createElement(tag);
  if (text != null) el.textContent = text;
  if (css) el.className = css;
  return el;
}
function clearCode() {
  clearTimeout(expiry);
  $('ticket').hidden = true;
  $('invitation').value = '';
  pairingLink = '';
  validUntil = 0;
  $('copy-link').hidden = $('link-help').hidden = $('manual-link').hidden = $('open-app').hidden = true;
  $('studio-help').hidden = true;
  $('link-value').value = '';
  $('open-app').removeAttribute('href');
}
function studioSlug() {
  if (document.documentElement?.dataset?.studio !== '1') return '';
  // Only the actual document origin is trusted. The "studio-" prefix must
  // fit in the same 63-character DNS label. Never read the preview URL.
  return /^https:\/\/([a-z0-9](?:[a-z0-9-]{0,54}[a-z0-9])?)\.ms\.show$/.exec(location.origin)?.[1] || '';
}
function setServiceAddress(status) {
  clearCode();
  $('address').value = '';
  pairingTarget = null;
  if (!admin || !status?.signed_in || status.problem === 'upstream_auth') return;
  pairingTarget = { address: '', studio: false };
  const framed = window.top !== window.self, slug = studioSlug();
  // The server's frame-ancestors policy restricts embedding to ModelScope.
  if (framed && !slug) return;
  const api = framed && slug ? 'https://studio-' + slug + '.api-inference.modelscope.net' : '';
  const raw = status.public_url || api || (slug ? '' : location.origin + location.pathname.replace(/\/$/, ''));
  if (!slug) $('address').value = raw;
  if (typeof raw !== 'string' || !/^https:\/\/[^/\s]/i.test(raw)
      || /[\s\x00-\x1f\x7f?#\\]|%2f|%5c/i.test(raw)) return;
  const authority = raw.slice(8).split('/')[0];
  if (/[@%]/.test(authority) || authority.endsWith(':')) return;
  try {
    const url = new URL(raw);
    if (url.protocol === 'https:' && url.hostname && !url.username && !url.password && url.port !== '0') {
      pairingTarget.address = url.href.replace(/\/+$/, '');
      pairingTarget.studio = pairingTarget.address === api;
      $('address').value = pairingTarget.address;
    }
  } catch { /* An invalid address cannot be shared as a link. */ }
}
function ticketActive() {
  if (!$('ticket').hidden && Date.now() < validUntil) return true;
  clearCode();
  report('配对码已过期，请重新生成。', true);
  return false;
}
function lock() {
  admin = '';
  setServiceAddress(null);
  excludedScopes.clear();
  historyLocation = false;
  clearTimeout(timeout);
  for (const form of document.forms) form.reset();
  for (const id of ['devices', 'vehicles', 'cars', 'storage']) $(id).replaceChildren();
  $('entry').hidden = false;
  $('dashboard').hidden = $('lock').hidden = $('login').hidden = true;
  $('mode').textContent = '个人后端';
  for (const id of ['connection', 'record-count', 'phone-count', 'archive-state']) $(id).textContent = '';
  $('restored').hidden = true;
  $('restore-id').value = '';
  report('');
}
function keepUnlocked() {
  clearTimeout(timeout);
  if (admin) timeout = setTimeout(lock, 10 * 60_000);
}
window.addEventListener('pagehide', lock);
$('lock').addEventListener('click', lock);
async function transfer(method, body, type) {
  const secret = admin;
  if (!secret) throw new Error('locked');
  const response = await fetch('./admin/v1/' + method, {
    method: 'POST', headers: { 'X-LeapMore-Authorization': 'Bearer ' + secret, 'Content-Type': type },
    body, cache: 'no-store', credentials: studioSlug() ? 'same-origin' : 'omit', redirect: 'error', signal: AbortSignal.timeout(600_000),
  });
  if (response.status === 401) lock();
  if (secret !== admin) throw new Error('locked');
  if (!response.ok) throw new Error((await response.json()).error?.code ?? 'unavailable');
  keepUnlocked();
  return response;
}
bind($('backup'), 'click', async () => {
  const current = admin;
  report('正在生成加密备份，请暂时不要操作车辆。');
  const response = await transfer('backup', JSON.stringify({ confirm: 'export' }), 'application/json');
  if (response.headers.get('Content-Type') !== 'application/octet-stream') throw new Error('unavailable');
  const file = await response.blob();
  if (!admin || current !== admin) throw new Error('locked');
  const link = node('a');
  link.href = URL.createObjectURL(file);
  link.download = 'leapmore-' + new Date().toISOString().slice(0, 10) + '.leapmore-backup';
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 60_000);
  await confirmTransfer('加密备份已生成，请确认文件已保存。');
});
bind($('restore'), 'submit', async () => {
  const file = $('restore-file').files[0], current = admin;
  if (!file || file.size < 1 || file.size > 2 * 1024 ** 3) throw new Error('invalid_backup');
  $('restored').hidden = true;
  report('正在验证加密备份。');
  const response = await transfer('restore', file, 'application/octet-stream');
  const result = (await response.json()).result;
  if (!admin || current !== admin) throw new Error('locked');
  if (!/^[a-f0-9]{24}$/.test(result?.restore_id ?? '')) throw new Error('invalid_backup');
  $('restore-file').value = '';
  $('restore-id').value = result.restore_id;
  $('restored').hidden = false;
  await confirmTransfer('已导入独立目录。当前实例未切换。');
});
async function send(method, body = {}) {
  const secret = admin;
  if (!secret) throw new Error('locked');
  const response = await fetch('./admin/v1/' + method, {
    method: 'POST', headers: { 'X-LeapMore-Authorization': 'Bearer ' + secret, 'Content-Type': 'application/json' },
    body: JSON.stringify(body), cache: 'no-store', credentials: studioSlug() ? 'same-origin' : 'omit', redirect: 'error',
    signal: AbortSignal.timeout(90_000),
  });
  const data = await response.json();
  if (!admin || secret !== admin) throw new Error('locked');
  if (response.status === 401) lock();
  if (data.error || !response.ok) throw new Error(data.error?.code ?? 'unavailable');
  keepUnlocked();
  return data.result;
}
function bind(element, event, action) {
  element.addEventListener(event, async e => {
    e.preventDefault();
    const button = e.submitter || element;
    if (button.disabled) return;
    button.disabled = true;
    report('');
    try { await action(); }
    catch (error) {
      if (error.message !== 'locked') report(errors[error.message] || errors.unavailable, true);
    } finally { button.disabled = false; }
  });
}
const when = value => value ? new Date(value).toLocaleString('zh-CN', { hour12: false }) : '暂无';
function bytes(value) {
  if (!Number.isSafeInteger(value) || value < 0) return '未知';
  const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB', 'PiB'];
  let index = 0;
  while (value >= 1024 && index < units.length - 1) { value /= 1024; index++; }
  return Number(value.toFixed(2)) + ' ' + units[index];
}
function renderStorage(storage = {}) {
  const list = node('dl');
  const stamp = value => Number.isSafeInteger(value) && value > 0 ? when(value) : '未知';
  const left = [storage.backup_limit_bytes, storage.used_bytes].every(n => Number.isSafeInteger(n) && n >= 0)
    ? Math.max(0, storage.backup_limit_bytes - storage.used_bytes) : null;
  const change = storage.backup_change_per_day;
  for (const [label, value] of [
    ['加密档案及工作文件', bytes(storage.used_bytes)],
    ['文件系统可用', bytes(storage.free_bytes)],
    ['最近写入账本', stamp(storage.last_ledger_at)],
    ['管理台生成备份', stamp(storage.last_backup_at)],
    ['最近单包大小', bytes(storage.last_backup_bytes)],
    ['单包估算余量', bytes(left)],
    ['备份日均变化', Number.isSafeInteger(change)
      ? (change > 0 ? '+' : change < 0 ? '−' : '') + bytes(Math.abs(change)) : '需两次相隔至少一天的备份'],
  ]) list.append(node('dt', label), node('dd', value));
  const messages = {
    low_space: '可用空间低于建议预留量。请先检查配额并扩容，避免写入中断。',
    backup_limit: '当前用量已接近或超过单包上限。请尽快备份。有数据目录访问权限时，可停机后用命令行分卷导出。',
    backup_missing: '本管理台暂无备份导出记录。请确认已有外部备份，或下载加密备份。',
    backup_due: '管理台上次生成备份已满 7 天。请确认外部备份或重新下载。',
  };
  const reserve = storage.temporary_bytes == null ? '导出前请核对临时空间。' :
    '建议为导出预留至少 ' + bytes(storage.temporary_bytes) + '。';
  $('storage').replaceChildren(list,
    node('small', '单个备份上限 ' + bytes(storage.backup_limit_bytes) + '。余量按工作文件估算，实际包大小可能不同。' + reserve),
    ...(storage.warnings || []).filter(key => Object.hasOwn(messages, key))
      .map(key => node('small', messages[key], key.startsWith('backup_') && key !== 'backup_limit' ? '' : 'warning')));
}
async function refreshStorage() {
  const status = await send('status');
  renderStorage(status.storage);
}
async function confirmTransfer(message) {
  report(message);
  try { await refreshStorage(); }
  catch (error) {
    if (admin && error.message !== 'locked') report(message + '存储信息暂未刷新。');
  }
}
bind($('storage-refresh'), 'click', refreshStorage);
// A less capable car must not remove permissions from another one. Dependencies
// are per car as well, so one car's location cannot unlock another's navigation.
function supports(car, scope, checked) {
  if (car.dataset[scope] !== 'true') return false;
  if (scope === 'control' && car.dataset.controlRequiresLocation === 'true') {
    return checked('location') && car.dataset.location === 'true';
  }
  if (scope === 'bluetooth_key') {
    return checked('control') && supports(car, 'control', checked) &&
      checked('bluetooth') && car.dataset.bluetooth === 'true';
  }
  return true;
}
function updateInvitation(event) {
  clearCode();
  const selected = Array.from($('cars').querySelectorAll('input:checked'));
  const history = $('history-purpose').checked;
  const choices = Array.from($('scopes').querySelectorAll('input[value]'));
  const changed = choices.find(box => box === event?.target && !box.disabled);
  if (changed) {
    if (history) {
      if (changed.value === 'location') historyLocation = changed.checked;
    } else if (changed.checked) {
      excludedScopes.delete(changed.value);
    } else {
      excludedScopes.add(changed.value);
      // Restoring the prerequisite alone must not silently restore the key request.
      if (['control', 'bluetooth'].includes(changed.value)) excludedScopes.add('bluetooth_key');
    }
  }
  $('control-note').hidden = history;
  $('bluetooth-key-note').hidden = history;
  $('base-label').textContent = history ? '获授权车辆列表' : '基础车况';
  $('purpose-description').textContent = history
    ? '只同步行程和充电记录，默认不含轨迹。手机继续直连零跑，不会获得后端实时车况、媒体、控车或蓝牙权限。'
    : '默认授予每辆车可用的全部权限。下方调整会应用到所有选中的车辆。';
  const blocked = [], partial = [];
  let canIssue = Boolean(pairingTarget) && selected.length > 0;
  const checked = name => choices.some(box => box.value === name && box.checked);
  // The form lists location before control, and both key prerequisites before the key.
  for (const box of choices) {
    const scope = box.value;
    const excluded = history && !['location', 'mileage'].includes(scope);
    const eligible = selected.filter(car => supports(car, scope, checked));
    const unavailable = history ? eligible.length !== selected.length : !eligible.length;
    const required = history && scope === 'mileage';
    const available = selected.length > 0 && !excluded && !unavailable;
    box.disabled = required || !available;
    box.checked = available && (history ? required || historyLocation : !excludedScopes.has(scope));
    if (!excluded && unavailable) {
      const needsLocation = scope === 'control' && selected.some(el => el.dataset.controlRequiresLocation === 'true');
      blocked.push(needsLocation ? '远程控车（仅可发送目的地，需位置授权）' : box.parentElement.textContent.trim());
    } else if (box.checked && eligible.length < selected.length) {
      const cars = eligible.map(el => el.dataset.suffix ? '尾号 ' + el.dataset.suffix : '车辆 ' + (selected.indexOf(el) + 1));
      partial.push(box.parentElement.textContent.trim() + '仅限' + cars.join('、'));
    }
    if (required && unavailable) canIssue = false;
  }
  $('make-code').disabled = !canIssue;
  const note = [...partial, ...(blocked.length ? ['当前无法授予' + blocked.join('、')] : [])];
  $('scope-note').textContent = !selected.length ? '请先选择车辆，再核对可用权限。' :
    note.length ? note.join('。') + '。请核对各车的共享权限。' :
    history ? '记录必须包含里程。需要查看轨迹时，另选位置与轨迹。' :
    '授权只在零跑账号已有权限内生效。';
}
$('invite').addEventListener('change', updateInvitation);
function render(status) {
  setServiceAddress(status);
  renderStorage(status.storage);
  $('entry').hidden = true;
  $('lock').hidden = $('dashboard').hidden = false;
  $('test').hidden = !status.simulated;
  if (status.scenario === 'commute') {
    $('test').textContent = '模拟通勤从 ' + when(status.scenario_started_at) +
      ' 开始。每 24 小时模拟两段行驶和一次充电。服务休眠期间不会补造记录。模拟操作密码为 246810。';
  }
  $('signin').hidden = status.simulated || status.signed_in && status.problem !== 'upstream_auth';
  $('login').hidden = true;
  $('account').hidden = status.simulated || !status.signed_in;
  $('refresh').hidden = !status.signed_in;
  $('mode').textContent = status.simulated ? '模拟环境' : '个人后端';
  $('pair-panel').hidden = !status.vehicles.length || !$('signin').hidden;
  $('devices-panel').hidden = !status.devices.length;
  $('overview').hidden = !$('signin').hidden;
  $('record-panel').hidden = !$('signin').hidden && !status.vehicles.length;
  $('phone-shortcut').href = status.devices.length ? '#devices-panel' : status.vehicles.length ? '#pair-panel' : '#record-panel';
  $('phone-count').textContent = status.devices.length ? status.devices.length + ' 部已配对' : status.vehicles.length ? '配对新手机' : '暂无设备';
  $('archive-state').textContent = status.archive_ready ? '已就绪' : '检查存储';
  $('archive-state').className = status.archive_ready ? '' : 'warning';
  $('connection').textContent = !$('signin').hidden ? '登录后即可添加车辆和配对手机' :
    status.vehicles.length ? '已连接 ' + status.vehicles.length + ' 辆车' : '尚未找到共享车辆';
  if (status.problem) report(errors[status.problem] || errors.unavailable, true);
  const selected = new Set(Array.from($('cars').querySelectorAll('input:checked'), el => el.value));
  $('cars').replaceChildren(node('legend', '选择车辆'));
  for (const car of status.vehicles) {
    const title = car.name + ' · 尾号 ' + car.suffix;
    const choose = node('label', null, 'option'), box = node('input');
    box.type = 'checkbox';
    box.value = car.vehicle_ref;
    box.dataset.suffix = car.suffix;
    for (const scope of car.pairing_scopes) box.dataset[scope] = 'true';
    box.dataset.controlRequiresLocation = String(car.control_requires_location);
    box.checked = selected.has(car.vehicle_ref) || (!selected.size && status.vehicles.length === 1);
    choose.append(box, title);
    $('cars').append(choose);
  }
  updateInvitation();
  const drafts = new Map();
  for (const form of $('vehicles').children || []) {
    if (form.elements) drafts.set(form.dataset.vehicle, capacityDraft(form));
  }
  $('vehicles').replaceChildren();
  if (!status.vehicles.length) {
    $('vehicles').append(node('p', '请在零跑官方 App 把车辆共享给子账号，随后点「刷新状态」。'));
  }
  for (const car of status.vehicles) {
    $('vehicles').append(recordForm(car, drafts.get(car.vehicle_ref)));
  }
  updateRecordCount();
  renderDevices(status);
}

const pauseReasons = {
  forbidden: '里程权限被收回，已自动关闭记录。请在零跑官方 App 恢复共享权限，刷新状态后再开启。',
  vehicle_unavailable: '此前无法访问这辆车，已自动关闭记录。请核对车辆授权后重新开启。',
  logout: '退出零跑账号时已停止记录。如需继续记录，请重新开启。',
};

function recordStatus(car) {
  if (!car.record && car.pause_reason && pauseReasons[car.pause_reason]) {
    return ['已自动关闭', pauseReasons[car.pause_reason], 'warning'];
  }
  if (!car.record && !car.grants.mileage) {
    return ['缺少权限', '请在零跑官方 App 给子账号共享里程权限，然后刷新状态。', 'warning'];
  }
  if (car.problem) {
    return [car.record ? '需要处理' : '未开启', errors[car.problem] || errors.unavailable, 'warning'];
  }
  if (!car.record) return ['未开启', '开启后，即使手机不在线也能记录行程和充电。', 'idle'];
  if (!car.collecting) return ['等待采集', '开关已开启，正在等待新的车况数据。', 'waiting'];
  return [car.driving ? '行程中' : '采集中', '最近有效采样 ' + (car.last_sample ? when(car.last_sample) : '暂无'), 'active'];
}

function updateRecordCount() {
  const forms = Array.from($('vehicles').children || []);
  const count = forms.filter(form => form.elements?.record.defaultChecked).length;
  $('record-count').textContent = count + ' 辆已开启';
}

// Only preserve unsaved capacity edits. A switch always reflects the server response.
function capacityDraft(form, saved = false) {
  const input = form.elements.capacity;
  return {
    capacity: !saved && input.value !== input.defaultValue ? input.value : undefined,
    open: form.querySelector('details').open,
  };
}

function recordForm(car, draft) {
  const title = car.name + ' · 尾号 ' + car.suffix;
  const card = node('form', null, 'card vehicle');
  card.dataset.vehicle = car.vehicle_ref;
  const heading = node('div', null, 'split');
  const identity = node('div');
  identity.append(node('h3', title), node('small', [car.model !== car.name && car.model,
    car.shared ? '共享车辆' : '车主车辆'].filter(Boolean).join(' · ')));
  const [state, hint, tone] = recordStatus(car);
  heading.append(identity, node('span', state, 'tag ' + tone));
  const choice = node('label', null, 'record-option');
  const record = node('input');
  record.type = 'checkbox';
  record.name = 'record';
  record.setAttribute('role', 'switch');
  record.setAttribute('aria-label', title + ' 后台采集车况并保存记录');
  record.defaultChecked = car.record;
  record.disabled = !car.grants.mileage && !car.record;
  choice.append('后台采集车况并保存记录', record);
  const hintText = node('small', hint, tone === 'warning' ? 'warning' : '');
  const stats = node('dl', null, 'metrics');
  for (const [name, number] of [['行程', car.trips], ['充电', car.charges], ['采样', car.samples]]) {
    const metric = node('div');
    metric.append(node('dt', name), node('dd', number.toLocaleString('zh-CN')));
    stats.append(metric);
  }
  const details = node('details');
  details.open = !!draft?.open;
  const summary = node('summary', '采集详情与电池容量 · ' + car.capacity + ' kWh');
  details.append(summary,
    node('small', '车辆上报　' + (car.reported_at ? when(car.reported_at) : '暂无')),
    node('small', '后端接收　' + (car.received_at ? when(car.received_at) : '暂无')),
    node('small', '有效采样　' + (car.last_sample ? when(car.last_sample) : '暂无') + (car.record ? ' · 间隔 ' + car.interval + ' 秒' : '')),
    ...(car.unchanged ? [node('small', '重复、过期或缺少时间的响应 ' + car.unchanged + ' 次，未计入有效采样。')] : []),
    ...(car.problem === 'archive_unavailable' ? [node('small', '账本或档案暂时无法写入，请检查平台配额和存储权限。恢复后将记录中断。', 'warning')] : []),
    ...(car.last_gap ? [node('small', '发现 ' + car.gap_count + ' 次采集中断。最近一次' +
        (car.gap_reason === 'storage_error' ? '因写入失败，' : '') + '从 ' +
        when(car.last_gap[0]) + ' 到 ' + when(car.last_gap[1]) + '，期间数据可能不完整。', 'warning')] : []),
    ...(car.last_possible_gap ? [node('small', '检测到 ' + car.possible_gap_count + ' 次非正常结束。' +
        '最近一次从 ' + when(car.last_possible_gap[0]) + ' 到 ' + when(car.last_possible_gap[1]) +
        ' 缺少正常退出标记，采集可能中断，未计入已确认的中断。', 'warning')] : []));
  const options = node('div', null, 'row');
  const label = node('label', '可用电池容量（kWh）');
  const capacity = node('input');
  capacity.type = 'number';
  capacity.name = 'capacity';
  capacity.inputMode = 'decimal';
  capacity.min = '1';
  capacity.max = '300';
  capacity.step = '0.01';
  capacity.defaultValue = car.capacity;
  if (draft?.capacity != null) capacity.value = draft.capacity;
  capacity.required = true;
  label.append(capacity);
  const save = node('button', '保存容量', 'secondary');
  options.append(label, save);
  details.append(options, node('small', '容量仅用于估算后续能耗，不影响已有记录和手机设置。可填 1 到 300，最多两位小数。'));
  card.append(heading, choice, hintText, stats, details);
  if (car.last_gap || car.last_possible_gap) {
    summary.textContent += ' · 有中断提示';
  }

  // Send a single field so a capacity edit cannot switch recording on again.
  async function persist(field, value) {
    const message = field === 'record' ? (value ? '后台记录已开启' : '后台记录已关闭') : '已保存容量 ' + value + ' kWh';
    report('正在保存「' + title + '」的设置…');
    card.setAttribute('aria-busy', 'true');
    hintText.textContent = '正在保存…';
    record.disabled = save.disabled = capacity.disabled = true;
    try {
      let status, failure;
      try {
        status = await send('record', { vehicle_ref: car.vehicle_ref, [field]: value });
      } catch (error) {
        if (!card.isConnected || !admin) return;
        // A lost response does not tell us whether the change reached the server.
        failure = error;
        status = await send('status');
      }
      if (!card.isConnected || !admin) return;
      const saved = status.vehicles.find(item => item.vehicle_ref === car.vehicle_ref);
      const matches = saved?.[field] === value;
      if (!saved) {
        render(status);
      } else {
        // Another vehicle may still be saving. Never replace its in-flight form.
        const form = recordForm(saved, capacityDraft(card, matches && field === 'capacity'));
        card.replaceWith(form);
        updateRecordCount();
        if (document.activeElement === document.body) {
          (field === 'record' ? form.elements.record : form.querySelector('button')).focus({ preventScroll: true });
        }
      }
      if (matches) report('「' + title + '」' + message + '。');
      else report('「' + title + '」设置未生效。' + (errors[failure?.message] || '请核对车辆和权限后重试。'), true);
    } catch (error) {
      if (!card.isConnected || !admin) return;
      record.checked = car.record;
      hintText.textContent = '暂时无法确认设置。当前显示上次的状态，请点「刷新状态」核对。';
      hintText.className = 'warning';
      report(errors[error.message] || hintText.textContent, true);
    } finally {
      card.removeAttribute('aria-busy');
      record.disabled = !car.grants.mileage && !car.record;
      save.disabled = capacity.disabled = false;
    }
  }
  bind(record, 'change', () => persist('record', record.checked));
  bind(card, 'submit', () => persist('capacity', capacity.valueAsNumber));
  return card;
}
function renderDevices(status) {
  $('devices').replaceChildren();
  if (!status.devices.length) $('devices').append(node('p', '目前没有已配对的手机。'));
  for (const device of status.devices) {
    const item = node('div', null, 'card'), heading = node('div', null, 'split'), detail = node('div');
    const revoke = node('button', '撤销', 'secondary danger');
    const identifier = '设备 ' + device.device_id.slice(-6);
    const phone = device.label + ' · ' + identifier;
    detail.append(node('h3', device.label), node('small', identifier + ' · ' + Object.keys(device.grants).length + ' 辆车'),
      node('small', when(device.issued_at)));
    bind(revoke, 'click', async () => {
      if (!confirm('撤销「' + phone + '」的全部车辆授权？该手机需要重新配对。')) return;
      await send('revoke', { device_id: device.device_id });
      render(await send('status'));
      report('设备授权已撤销。');
    });
    heading.append(detail, revoke);
    item.append(heading);
    for (const [ref, scopes] of Object.entries(device.grants)) {
      const car = status.vehicles.find(vehicle => vehicle.vehicle_ref === ref);
      const title = car ? car.name + ' · 尾号 ' + car.suffix : '车辆暂不可用 · 编号 ' + ref.slice(-6);
      const row = node('div', null, 'device-access'), description = node('div');
      const assigned = !device.history_only && scopes.includes('control');
      const needsLocation = car?.control_requires_location && !scopes.includes('location');
      const available = car?.grants.control === true && !needsLocation;
      const key = assigned && scopes.includes('bluetooth_key');
      const mode = device.history_only ? '仅同步记录' : assigned
        ? available ? '已允许远程控车' : '已授权，车辆当前不可控' : '只读';
      const details = [mode, scopes.includes('location') ? '包含位置' : '不含位置'];
      if (!device.history_only) {
        details.push(scopes.includes('media') ? '包含媒体' : '不含媒体');
        if (key) details.push('允许申请蓝牙钥匙');
      }
      description.append(node('strong', title), node('small', details.join(' · ')));
      row.append(description);
      if (!device.history_only) {
        const actions = node('div', null, 'device-actions');
        const warnings = {
          control: key ? '同时收回这辆车的蓝牙钥匙申请权限。恢复钥匙申请需重新配对，已签发的钥匙需单独管理。'
            : assigned ? '其他车辆和手机不受影响。' : '仍需车辆授权和操作密码，不会增加位置或蓝牙权限。',
          location: scopes.includes('location') ? '手机将无法再读取位置、轨迹和停车照片。已下载的记录仍会保留。'
            : '手机可读取车辆位置和已获授权的行程轨迹。已有媒体权限时还可读取停车照片。',
          media: scopes.includes('media') ? '手机将无法再读取车图、模型和停车照片。已下载的内容仍会保留。'
            : '手机可读取车辆图片和模型。已有位置权限时还可读取停车照片。',
        };
        for (const [scope, name] of [['control', '控车'], ['location', '位置'], ['media', '媒体']]) {
          const enabled = scopes.includes(scope);
          const label = (enabled ? '收回' : '开启') + name;
          const toggle = node('button', label, enabled ? 'secondary danger' : 'secondary');
          toggle.setAttribute('data-scope', scope);
          toggle.setAttribute('aria-label', phone + ' · ' + title + ' · ' + label);
          toggle.disabled = !enabled && !(scope === 'control' ? available : car?.pairing_scopes.includes(scope));
          bind(toggle, 'click', async () => {
            if (!confirm('为「' + phone + '」的「' + title + '」' + label + '？' + warnings[scope])) return;
            render(await send(scope, { device_id: device.device_id, vehicle_ref: ref, enabled: !enabled }));
            report('已为「' + phone + '」的「' + title + '」' + label + '。请在手机刷新车辆列表。');
          });
          actions.append(toggle);
        }
        if (needsLocation) description.append(node('small', '该车仅可发送目的地，需要位置权限。'));
        else if (!car || !car.grants.control || !car.grants.location) {
          description.append(node('small', '部分权限暂不可用，请刷新状态并核对共享设置。'));
        }
        row.append(actions);
      }
      item.append(row);
    }
    $('devices').append(item);
  }
}

bind($('unlock'), 'submit', async () => {
  if (!window.isSecureContext) {
    report('请使用 HTTPS 或本机回环地址打开管理台。', true);
    return;
  }
  admin = $('admin').value.trim();
  $('admin').value = '';
  try { render(await send('status')); } catch (error) { admin = ''; throw error; }
});
bind($('sms'), 'submit', async () => {
  await send('sms', { phone: $('phone').value });
  $('login').hidden = false;
  $('code').focus();
  report('已发送验证码。');
});
bind($('login'), 'submit', async () => {
  const code = $('code').value;
  $('code').value = '';
  const status = await send('login', { code });
  $('phone').value = '';
  report('已登录。请核对各车的记录开关和电池容量。');
  render(status);
});
bind($('invite'), 'submit', async () => {
  const target = pairingTarget;
  if (!admin || !target) return;
  const history = $('history-purpose').checked;
  const scopes = ['state', ...Array.from($('scopes').querySelectorAll('input[value]:checked'), el => el.value)];
  const grants = Object.fromEntries(Array.from($('cars').querySelectorAll('input:checked'), el =>
    [el.value, scopes.filter(scope => scope === 'state' || supports(el, scope, name => scopes.includes(name)))]));
  if (!Object.keys(grants).length) { report('请至少选择一辆车。', true); return; }
  clearCode();
  const fields = Array.from($('invite').querySelectorAll('fieldset'));
  fields.forEach(field => { field.disabled = true; });
  let invitation;
  try {
    invitation = await send('invite', { grants, purpose: history ? 'history' : 'full' });
  } finally {
    fields.forEach(field => { field.disabled = false; });
  }
  // Dropping the previous target also invalidates pending requests when a
  // user locks and unlocks with the same admin credential.
  if (!admin || target !== pairingTarget) return;
  $('ticket-how').textContent = history ? '请先在手机登录零跑，在「记录与数据源」选择「仅同步记录」。' +
    (scopes.includes('location') ? '已允许同步轨迹。' : '不含位置和轨迹。') :
    '从登录页选择「连接个人后端」。' + (scopes.includes('location') ? '已为支持定位的车辆开启位置与轨迹。' : '');
  if (!history) $('ticket-how').textContent += scopes.includes('control')
    ? '完整连接允许远程控车，操作时仍需密码。' : '该码不授予远程控车权限。';
  if (scopes.includes('bluetooth_key')) $('ticket-how').textContent += '支持的手机可另行确认申请蓝牙钥匙，配对不会自动开通。';
  $('invitation').value = invitation.code;
  $('expiry').textContent = '有效至 ' + when(invitation.expires_at) + '，过期或使用一次后失效。';
  $('ticket').hidden = false;
  validUntil = Math.min(Date.now() + 300_000, invitation.expires_at);
  if (!ticketActive()) return;
  if (target.address && /^[A-Za-z0-9._~-]{6,256}$/.test(invitation.code)) {
    const link = 'com.leapmore.app://pair#' +
      new URLSearchParams({ kind: 'server', url: target.address, code: invitation.code }).toString();
    if (link.length <= 4096) {
      pairingLink = link;
      $('open-app').href = link;
      $('studio-help').hidden = !target.studio;
      $('open-app').hidden = $('copy-link').hidden = $('link-help').hidden = false;
    }
  }
  expiry = setTimeout(clearCode, Math.max(0, validUntil - Date.now()));
  $('ticket').scrollIntoView({ block: 'nearest' });
});
$('open-app').addEventListener('click', event => { if (!ticketActive()) event.preventDefault(); });
bind($('copy-link'), 'click', async () => {
  if (!ticketActive() || !pairingLink) return;
  const link = pairingLink;
  try {
    await navigator.clipboard.writeText(link);
    if (link === pairingLink) report('配对链接已复制。请仅在本人的 LeapMore 中粘贴。');
  } catch {
    if (link !== pairingLink || !ticketActive()) return;
    $('manual-link').hidden = false;
    $('link-value').value = link;
    $('link-value').select();
    report('浏览器无法直接复制，请复制选中的配对链接。');
  }
});
bind($('copy'), 'click', async () => {
  if (!ticketActive()) return;
  try { await navigator.clipboard.writeText($('invitation').value); report('配对码已复制，请仅在本人的 LeapMore 中使用。'); }
  catch { $('invitation').select(); report('请复制选中的配对码。'); }
});
bind($('refresh'), 'click', async () => {
  if ($('vehicles').querySelector('[aria-busy="true"]')) {
    report('请等车辆设置保存后再刷新。');
    return;
  }
  $('vehicles').inert = true;
  report('正在刷新车辆和手机授权…');
  try {
    const status = await send('refresh');
    report('已刷新车辆和手机授权。');
    render(status);
  } finally { $('vehicles').inert = false; }
});
bind($('logout'), 'click', async () => {
  if (!confirm('退出零跑子账号并撤销全部手机授权？将停止后台记录。')) return;
  render(await send('logout', { confirm: true }));
});
