'use strict';
const $ = id => document.getElementById(id);
let admin = '', timeout, expiry, session = 0;
let updates = null;
let pairingTarget = null, pairingLink = '', validUntil = 0;
const excludedScopes = new Set();
let knownDevices = new Set();
let smsTimer;
const isStudio = () => document.documentElement?.dataset?.studio === '1';
let historyLocation = false;
const errors = {
  unauthorized: '管理员密文无效，请核对部署设置。',
  rate_limited: '请求过于频繁，请等待一段时间再试。零跑风控期间请至少等 15 分钟。',
  waf_blocked: '车辆服务暂时限制访问。请稍后再试，避免反复刷新或登录，无需重新配对。',
  forbidden: '此账号没有对应权限，请在官方 App 检查共享设置。',
  history_only: '这部手机仅同步记录，不能在此更改授权。',
  not_found: '这部手机已被撤销。请点「刷新车辆列表」更新列表。',
  upstream_auth: '零跑登录已失效或验证码不正确，请重新验证。',
  upstream_unavailable: '暂时无法从零跑读取车辆列表。已有配对仍保留，请稍后点「刷新车辆列表」。',
  vehicle_unavailable: '未发现可用车辆，请检查车辆共享状态。',
  expired: '验证码已过期，请重新申请。',
  invalid_format: '请核对填写的内容。',
  invalid_backup: '备份文件不完整，或数据密钥和运行模式与备份不一致。',
  conflict: '此实例已绑定其他账号。请登录原子账号，或为另一个账号使用独立数据目录。',
  archive_unavailable: '后端暂时无法写入档案，请检查存储配额。',
  busy_recording: '正在记录行程或充电，请等记录结束后再试。',
  invalid_update: '新版未通过校验，请重新检查更新。',
  update_unavailable: '暂时无法获取更新，请稍后再试。',
  insufficient_space: '可用存储不足，请先扩容。不要删除原数据目录。',
  update_conflict: '更新状态已变化，请重新检查更新。',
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
  $('device-result').hidden = true;
  $('make-code').textContent = '生成一次性配对码';
  $('invitation').value = '';
  pairingLink = '';
  validUntil = 0;
  $('copy-link').hidden = $('link-help').hidden = $('manual-link').hidden = $('open-app').hidden = true;
  $('studio-help').hidden = true;
  $('token-step').hidden = $('studio-token-tip').hidden = true;
  $('link-value').value = '';
  $('open-app').removeAttribute('href');
}
function studioSlug() {
  if (!isStudio()) return '';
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

  if (typeof raw !== 'string' || !/^https:\/\/[^/\s]/i.test(raw)
      || /[\s\x00-\x1f\x7f?#\\]|%2f|%5c/i.test(raw)) return;
  const authority = raw.slice(8).split('/')[0];
  if (/[@%]/.test(authority) || authority.endsWith(':')) return;
  try {
    const url = new URL(raw);
    if (['localhost', '[::1]'].includes(url.hostname) || url.hostname.startsWith('127.')) return;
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
  updateGuide();
  report('配对码已过期，请重新生成。', true);
  return false;
}
function lock() {
  admin = '';
  session++;
  updates = null;
  $('backend-update').hidden = true;
  $('backend-update').open = $('studio-tutorial').open = $('update-backed-up').checked = false;
  $('update-notes').replaceChildren();
  $('update-title').textContent = $('update-message').textContent = '';
  setServiceAddress(null);
  excludedScopes.clear();
  knownDevices.clear();
  clearTimeout(smsTimer);
  $('send-sms').disabled = false;
  $('send-sms').textContent = '发送验证码';
  $('sms-note').hidden = true;
  historyLocation = false;
  $('interval-panel').hidden = true;
  $('interval-panel').open = false;
  clearTimeout(timeout);
  for (const form of document.forms) form.reset();
  for (const id of ['devices', 'vehicles', 'cars', 'storage', 'storage-summary']) $(id).replaceChildren();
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
  const secret = admin, requestSession = session;
  if (!secret) throw new Error('locked');
  const response = await fetch('./admin/v1/' + method, {
    method: 'POST', headers: { 'X-LeapMore-Authorization': 'Bearer ' + secret, 'Content-Type': 'application/json' },
    body: JSON.stringify(body), cache: 'no-store', credentials: studioSlug() ? 'same-origin' : 'omit', redirect: 'error',
    signal: AbortSignal.timeout(90_000),
  });
  const data = await response.json();
  if (!admin || secret !== admin || requestSession !== session) throw new Error('locked');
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
    node('small', '单个备份上限 ' + bytes(storage.backup_limit_bytes) + '。余量按工作文件估算，实际包大小可能不同。' + reserve));
  $('storage-summary').replaceChildren(
    node('p', '已用 ' + bytes(storage.used_bytes) + ' · 可用 ' + bytes(storage.free_bytes)),
    ...(storage.warnings || []).filter(key => Object.hasOwn(messages, key))
      .map(key => node('small', messages[key], key.startsWith('backup_') && key !== 'backup_limit' ? '' : 'warning')));
}
async function refreshStorage() {
  const status = await send('status');
  renderStorage(status.storage);
  showArchiveState(status);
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
  if (event && validUntil > Date.now()) {
    report('选项已改变。请重新生成配对码，未使用的旧码在重新生成或到期前仍然有效。', true);
  }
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
  $('scopes').hidden = !selected.length;
  $('control-note').hidden = history;
  $('bluetooth-key-note').hidden = history;
  $('base-label').textContent = history ? '获授权车辆列表' : '基础车况';
  $('purpose-description').textContent = history
    ? '手机继续直连零跑。后端只提供行程和充电记录，默认不含轨迹。'
    : '由后端提供车况、记录和控车。默认勾选可用权限，调整会对所选车辆一起生效。';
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
    box.parentElement.hidden = excluded;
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
  $('code-limit').hidden = !canIssue;
  $('address-note').hidden = !pairingTarget || !!pairingTarget.address;
  $('address-note').textContent = isStudio()
    ? '未识别手机地址。请从自己创空间的「内容」页进入，或在 App 的「魔搭」中填写创空间主页地址。'
    : '手机不能使用本机地址。请先准备手机可访问的 HTTPS 服务地址，再生成配对码。';
  updateGuide();
  const note = [...partial, ...(blocked.length ? ['当前无法授予' + blocked.join('、')] : [])];
  $('scope-note').textContent = !selected.length ? '请先勾选要连接的车辆。' :
    history && !canIssue ? '仅同步记录需要里程权限。请取消选择缺少权限的车辆，或请车主补充共享权限后刷新。' :
    note.length ? note.join('。') + '。请核对各车的共享权限。' :
    history ? '查看轨迹需另选「位置与轨迹」。' :
    '手机权限不会超过零跑账号的共享范围。';
}
$('invite').addEventListener('change', updateInvitation);
// Derive progress from the current session. No onboarding flag or credential is stored.
function updateGuide() {
  if ($('setup').hidden) return;
  const signingIn = !$('signin').hidden;
  const missingCar = $('pair-panel').hidden;
  const selected = $('cars').querySelectorAll('input:checked').length;
  const phone = !$('ticket').hidden;
  const step = signingIn ? 0 : missingCar || !selected ? 1 : phone ? 3 : 2;
  const steps = ['step-account', 'step-car', 'step-code', 'step-phone'];
  steps.forEach((id, index) => {
    $(id).className = index < step ? 'done' : index === step ? 'current' : '';
    $(id).ariaCurrent = index === step ? 'step' : null;
  });
  const action = signingIn ? ['用收到车辆共享的手机号登录。', '去登录', '#signin'] :
    missingCar ? ['请先查看「后台记录」中的车辆提示。', '查看说明', '#record-panel'] :
    !selected ? ['选好要连接的车辆，再核对手机权限。', '去选车', '#pair-panel'] :
    phone ? ['配对码已生成，请在手机上完成连接。', '查看步骤', '#ticket'] :
    $('make-code').disabled ? ['所选车辆缺少必要权限，请检查授权。', '查看原因', '#pair-panel'] :
    ['已选 ' + selected + ' 辆车。核对用途和权限后生成配对码。', '去核对', '#pair-panel'];
  $('next-step').textContent = action[0];
  $('next-action').textContent = action[1];
  $('next-action').href = action[2];
}

function showArchiveState(status) {
  $('archive-state').textContent = status.archive_ready ? '已就绪' : '检查存储';
  $('archive-state').className = status.archive_ready ? '' : 'warning';
  $('storage-health').hidden = status.archive_ready;
}

const stableVersion = value => typeof value === 'string' && /^(?:0|[1-9]\d{0,8})(?:\.(?:0|[1-9]\d{0,8})){2}$/.test(value);
function newerVersion(value, current) {
  if (!stableVersion(value)) return false;
  const parts = current.split('.').map(Number);
  for (const [i, part] of value.split('.').map(Number).entries()) {
    if (part !== parts[i]) return part > parts[i];
  }
  return false;
}
function updateStatus(status) {
  const current = status?.backend_version;
  if (!stableVersion(current) || !['studio', 'docker'].includes(status.deployment)) return null;
  const managed = status.deployment === 'studio' && status.managed_updates === true;
  const pending = managed && newerVersion(status.update_pending, current) ? status.update_pending : '';
  return { current, managed, pending, deployment: status.deployment, result: status.update_result };
}
function drawUpdate() {
  const { current, deployment, pending, latest, result, busy, error, notes } = updates;
  const managed = updates.managed && updates.compatible !== false && result !== 'rolled_back';
  const available = !pending && newerVersion(latest, current);
  const title = pending ? '已准备 ' + pending + '，请重新部署' : available ? '可更新至 ' + latest :
    result === 'failed' ? '上次更新未完成' : latest ? '暂无新版' : '检查更新';
  $('update-title').textContent = '后端 ' + current + ' · ' + title;
  const last = result === 'failed' ? '上次更新未完成，仍在运行 ' + current + '。请检查存储后重试。' :
    result === 'rolled_back' ? '已回到上一版本。请移除 LEAPMORE_UPDATE_ROLLBACK 并重新部署后再更新。' :
    result === 'updated' ? '已更新至 ' + current + '，请核对历史记录和手机授权。' :
    result === 'cancelled' ? '已取消准备的更新。' : '';
  $('update-message').textContent = [pending ? '' : last, error || busy].filter(Boolean).join(' ');
  $('update-message').className = error || (!pending && !busy && result === 'failed') ? 'warning' : '';
  $('update-notes').hidden = !available || !notes.length;
  $('update-notes').replaceChildren(...notes.map(line => node('li', line)));
  $('update-guide').hidden = !available;
  $('update-method').textContent = managed ? '点击「准备更新」，等校验完成后再按提示重新部署。' :
    deployment === 'docker' ? '在原部署目录更新程序文件，保留 .env、项目名和原数据卷。使用官方部署包时，在该目录运行 docker compose up -d --build。' :
    '此空间需要手动更新。请按新版说明在原非公开创空间更新代码并重新部署，勿重新复制。';
  $('update-consent').hidden = $('update-prepare').hidden = !managed || !available;
  $('update-backed-up').disabled = $('update-check').disabled = $('update-cancel').disabled = !!busy;
  $('update-prepare').disabled = !!busy || !$('update-backed-up').checked;
  $('update-redeploy').hidden = $('update-cancel').hidden = !pending;
}
// Keep background checks separate from the pairing form and dashboard notices.
async function runUpdate(action, manual = false) {
  const state = updates;
  if (!state || state.busy || !admin) return;
  const checking = action === 'updates', preparing = action === 'prepare';
  if (!checking && !state.managed) return;
  if (preparing && (state.pending || !newerVersion(state.latest, state.current) || !$('update-backed-up').checked)) return;
  if (action === 'cancelupdate' && !state.pending) return;
  state.busy = checking ? '正在检查更新…' : preparing ? '正在下载并校验，请稍候…' : '正在取消…';
  state.error = '';
  $('update-backed-up').checked = false;
  drawUpdate();
  try {
    if (checking && manual) {
      const status = updateStatus(await send('status'));
      if (updates !== state) return;
      if (!status) throw new Error('update_unavailable');
      Object.assign(state, status);
    }
    const response = await send(action, preparing ? { version: state.latest } : manual ? { manual: true } : {});
    if (updates !== state) return;
    if (checking) {
      if (!stableVersion(response?.version)) throw new Error('update_unavailable');
      state.compatible = response.compatible !== false;
      state.latest = response.version;
      state.notes = Array.isArray(response.notes) ? response.notes.filter(line => typeof line === 'string' && line.trim())
        .slice(0, 8).map(line => line.slice(0, 400)) : [];
    } else if (preparing) {
      if (response?.version !== state.latest) throw new Error('update_conflict');
      state.pending = state.latest;
    } else {
      if (!response || typeof response !== 'object' || Array.isArray(response)) throw new Error('update_conflict');
      state.pending = '';
      state.result = 'cancelled';
    }
  } catch (error) {
    // If the reply was lost the server may already have cancelled. Re-read status before advising a redeploy.
    if (action === 'cancelupdate') state.pending = '';
    state.latest = '';
    state.notes = [];
    state.error = errors[error.message] || (checking ? errors.update_unavailable : '无法确认操作结果，请重新检查更新。');
  } finally {
    if (updates === state) {
      state.busy = '';
      drawUpdate();
    }
  }
}
function startUpdateCheck(status) {
  if (updates || !admin) return;
  const info = updateStatus(status);
  if (!info) return;
  updates = { ...info, latest: '', notes: [] };
  $('backend-update').hidden = false;
  $('backend-update').open = !!info.pending || info.result === 'failed';
  if (status.simulated) return drawUpdate();
  return runUpdate('updates');
}
$('update-backed-up').addEventListener('change', () => { if (updates) drawUpdate(); });
$('update-check').addEventListener('click', () => runUpdate('updates', true));
$('update-prepare').addEventListener('click', () => runUpdate('prepare'));
$('update-cancel').addEventListener('click', () => runUpdate('cancelupdate'));

function render(status) {
  setServiceAddress(status);
  renderStorage(status.storage);
  $('entry').hidden = true;
  $('lock').hidden = $('dashboard').hidden = false;
  knownDevices = new Set(status.devices.map(device => device.device_id));
  $('test').hidden = !status.simulated;
  if (status.scenario === 'commute') {
    $('demo-note').textContent = '模拟通勤从 ' + when(status.scenario_started_at) +
      ' 开始。每 24 小时模拟两段行驶和一次充电。服务休眠期间不会补造记录。模拟操作密码为 246810。';
  }
  $('signin').hidden = status.simulated || status.signed_in && status.problem !== 'upstream_auth';
  $('signin-title').textContent = status.problem === 'upstream_auth' ? '登录已失效，请用原子账号重新验证' : '登录零跑子账号';
  if ($('signin').hidden) $('login').hidden = $('sms-note').hidden = true;
  $('account').hidden = status.simulated || !status.signed_in;
  $('refresh').hidden = !status.signed_in;
  $('mode').textContent = status.simulated ? '模拟环境' : '个人后端';
  $('pair-panel').hidden = !status.vehicles.length || !$('signin').hidden;
  $('devices-panel').hidden = !status.devices.length;
  $('setup').hidden = $('signin').hidden && !!status.devices.length && !!status.vehicles.length;
  $('step-account-title').textContent = status.simulated ? '模拟车辆' : '登录子账号';
  $('overview').hidden = !$('setup').hidden;
  $('record-panel').hidden = !$('signin').hidden && !status.vehicles.length;
  $('phone-shortcut').href = status.devices.length ? '#devices-panel' : status.vehicles.length ? '#pair-panel' : '#record-panel';
  $('phone-count').textContent = status.devices.length ? status.devices.length + ' 部已配对' : status.vehicles.length ? '配对新手机' : '暂无设备';
  showArchiveState(status);
  $('connection').textContent = !$('signin').hidden ? '登录后即可添加车辆和配对手机' :
    status.vehicles.length ? '已连接 ' + status.vehicles.length + ' 辆车' :
    status.problem === 'waf_blocked' ? '暂时无法获取车辆列表' : '尚未找到共享车辆';
  if (status.problem) report(accountHint(status.problem), true);
  const selected = new Set(Array.from($('cars').querySelectorAll('input:checked'), el => el.value));
  $('cars').replaceChildren(node('legend', status.vehicles.length === 1 ? '选择车辆' : '选择车辆（可多选）'));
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
  renderRecords(status);
  renderDevices(status);
  void startUpdateCheck(status);
}

function accountHint(problem) {
  if (!problem) return '请在零跑官方 App 把车辆共享给子账号，随后点「刷新车辆列表」。';
  if (problem === 'waf_blocked') return '车辆服务暂时限制访问，车辆列表未能更新。请稍后再查看，无需重新登录或配对。';
  if (problem === 'unavailable') return '上次更新车辆信息未完成，请检查后台网络，稍后点「刷新车辆列表」。';
  return errors[problem] || '暂时无法核对车辆，请稍后点「刷新车辆列表」。';
}

const intervalFields = ['driving', 'parked', 'charging', 'viewing'];
function renderIntervals(values, saved = false) {
  const panel = $('interval-panel'), fields = $('intervals').elements;
  const reset = panel.hidden || saved;
  panel.hidden = !values;
  if (!values) return;
  for (const key of intervalFields) {
    const input = fields[key];
    const edited = !reset && (input.validity.badInput || input.value !== input.defaultValue);
    input.defaultValue = values[key] ?? '';
    if (!edited) input.value = input.defaultValue;
  }
}

bind($('intervals'), 'submit', async () => {
  const form = $('intervals'), fields = form.elements, list = $('vehicles');
  if ($('interval-panel').hidden || form.inert || !form.reportValidity()) return;
  if (list.inert || list.querySelector('[aria-busy="true"]')) {
    report('请等车辆设置保存或诊断完成后再试。');
    return;
  }
  const values = Object.fromEntries(intervalFields.map(key =>
    [key, fields[key].value === '' ? null : fields[key].valueAsNumber]));
  if (values.driving > values.parked) {
    report('行驶间隔不能超过驻车间隔。', true);
    fields.driving.focus();
    return;
  }
  const current = session;
  form.inert = list.inert = $('refresh').disabled = true;
  report('正在保存采集间隔…');
  try {
    let status;
    try {
      status = await send('intervals', values);
    } catch {
      // A timeout can happen after the write. Read back once rather than repeating it.
      if (!admin || current !== session) return;
      status = await send('status');
    }
    const saved = intervalFields.every(key => status.intervals?.[key] === values[key]);
    // Keep the active pairing code and unsaved battery capacities intact.
    renderRecords(status, !$('diagnostic-status').hidden, saved);
    report(saved ? '已保存所有车辆的采集间隔。' : '采集间隔未生效，请核对填写的秒数后重试。', !saved);
  } finally {
    form.inert = list.inert = $('refresh').disabled = false;
  }
});

function renderRecords(status, diagnose = false, intervalsSaved = false) {
  renderIntervals(status.intervals, intervalsSaved);
  $('diagnostic-status').hidden = !diagnose;
  if (diagnose) $('diagnostic-status').textContent = '检查于 ' + when(status.checked_at) + ' · 未唤醒车辆';
  const drafts = new Map();
  for (const form of $('vehicles').children || []) {
    if (form.elements) drafts.set(form.dataset.vehicle, capacityDraft(form));
  }
  $('vehicles').replaceChildren();
  if (!status.vehicles.length) {
    $('vehicles').append(node('p', accountHint(status.problem)));
  }
  for (const car of status.vehicles) {
    $('vehicles').append(recordForm(car, drafts.get(car.vehicle_ref), status, diagnose));
  }
  updateRecordCount();
}

const pauseReasons = {
  forbidden: '里程权限被收回，已自动关闭记录。请在零跑官方 App 恢复共享权限，刷新车辆列表后再开启。',
  vehicle_unavailable: '此前无法访问这辆车，已自动关闭记录。请核对车辆授权后重新开启。',
  logout: '退出零跑账号时已停止记录。如需继续记录，请重新开启。',
};

const readFailures = {
  network: '后端未能连通零跑车况服务。',
  timeout: '等待零跑返回车况超时。',
  rejected: '零跑未接受这次车况请求。',
  empty: '零跑返回的数据里没有可用车况。',
};
const skipped = {
  repeated: '车辆上报时间没有变化',
  older: '这次车况比已保存的数据更早',
  expired: '这次车况已超过 30 分钟',
  missing_time: '这次车况没有可用的上报或采集时间',
  before_resume: '这次车况早于恢复记录的时间或与它相同',
};

function recordStatus(car, status) {
  const h = car.health || {};
  if (car.problem === 'archive_unavailable' || status.archive_ready === false) {
    return ['存储异常', '暂时无法保存记录。请检查「档案存储」的可用空间、平台配额和写入权限，保留原数据目录。', 'warning'];
  }
  if (status.problem === 'upstream_auth' || car.problem === 'upstream_auth') {
    return ['登录失效', '请在管理台用原零跑子账号重新验证，无需删除配对。', 'warning'];
  }
  if (!car.record && car.pause_reason && pauseReasons[car.pause_reason]) {
    return ['已自动关闭', pauseReasons[car.pause_reason], 'warning'];
  }
  if (!car.grants.mileage || car.problem === 'forbidden' || car.problem === 'vehicle_unavailable') {
    return ['核对授权', '请在零跑官方 App 确认已共享这辆车和里程权限，再点「刷新车辆列表」核对记录开关。', 'warning'];
  }
  if (!car.record) return ['未开启', '打开上方开关即可自动记录行程和充电，已有记录会保留。', 'idle'];
  if (status.problem === 'waf_blocked' || car.problem === 'waf_blocked') {
    return ['访问受限', '车辆服务暂时限制访问。后台会自动重试，请勿反复刷新或登录。', 'waiting'];
  }
  if (status.problem === 'rate_limited' || car.problem === 'rate_limited') {
    return ['等待重试', '零跑暂时限制了请求。请等待后台自动重试，避免反复刷新或登录。', 'waiting'];
  }
  if (car.problem) {
    const reason = h.stage === 'vehicle_list' || car.problem === 'upstream_unavailable' ? '暂时无法向零跑核对车辆列表。' :
      readFailures[h.read_error] || '上次未能从零跑读取车况。';
    return ['读取失败', reason + (h.retry_at || h.reading ? '' : '后台会自动重试。'), 'warning'];
  }
  if (h.delayed) return ['接收延迟', '后台已连续多个周期没收到车况。请检查服务运行状态和网络。', 'warning'];
  if (h.sample === 'missing_time') return ['时间异常', '车况缺少有效时间，已跳过。请核对后端系统时间和官方 App 的更新时间。', 'warning'];
  if (skipped[h.sample]) {
    if (h.moving_or_charging) return ['车况未更新', skipped[h.sample] + '，行驶或充电记录可能不完整。', 'warning'];
    return ['等待新数据', skipped[h.sample] + '。停车时可能长时间不更新，收到新车况后会自动记录。', 'waiting'];
  }
  if (!car.collecting || !car.last_sample) return ['等待采集', '开关已开启，正在等待新的车况数据。', 'waiting'];
  return [car.driving ? '行程中' : '采集中', '最近有效采样 ' + when(car.last_sample), 'active'];
}

function gapHistory(car) {
  if (!car.last_gap) return '';
  const [start, end] = car.last_gap;
  const resumed = car.last_sample >= end ? '此后已有有效采样。' : '此后尚未收到有效新样本。';
  return '历史中断共 ' + car.gap_count + ' 次。最近一次' + (car.gap_reason === 'storage_error' ? '因写入失败，' : '') +
    '从 ' + when(start) + ' 到 ' + when(end) + '，这段记录可能不完整。' + resumed;
}

function diagnosisLines(car, status, tone) {
  const h = car.health || {}, lines = [];
  const blocked = status.problem === 'waf_blocked' || car.problem === 'waf_blocked';
  const limited = status.problem === 'rate_limited' || car.problem === 'rate_limited';
  if (h.reading) lines.push('后台正在读取车况，请稍后再诊断。');
  if (blocked && tone === 'waiting') {
    const step = status.problem === 'waf_blocked' || h.stage === 'vehicle_list' ? '核对车辆列表' :
      h.stage === 'signal' ? '读取车况' : '访问车辆服务';
    lines.push('后台' + step + '时收到了防火墙拦截页面。请保留现有配对，' +
      (h.retry_at ? '预计重试时间过后' : '稍后') + '再点「一键诊断」。');
  } else if (car.record && !blocked && !limited && status.problem !== 'upstream_auth' &&
      status.archive_ready !== false && (!car.problem || ['unavailable', 'upstream_unavailable'].includes(car.problem))) {
    if (h.retry_at) lines.push('后台会自动重试，无需重新配对。');
    if (car.problem || h.delayed || h.moving_or_charging && skipped[h.sample]) {
      lines.push('先看零跑官方 App 的车况是否更新。若只有这里停更，' +
        (isStudio() ? '请检查魔搭空间是否休眠或重启，以及后端网络是否正常。' : '请检查容器是否重启，以及后端网络是否正常。'));
    }
  }
  if (status.storage?.warnings?.includes('low_space')) lines.push('备份临时空间可能不足，请查看「档案存储」。');
  if (car.record && status.problem && !blocked && !limited && status.problem !== 'upstream_auth' &&
      !car.problem) lines.push(accountHint(status.problem));
  if (tone === 'active' && !lines.length) lines.push('后台已保存车况。手机缺记录时，请核对所选车辆，在「我的 → 记录同步」点「立即同步」。');
  return lines;
}

function samplingTimes(car, checkedAt) {
  const h = car.health || {}, rows = node('dl', null, 'sampling-times');
  const date = new Date(checkedAt).toDateString();
  for (const [label, value] of [['车辆上报', car.reported_at], ['后端接收', car.received_at],
    ['有效采样', car.last_sample], ...(h.failed_at ? [['上次失败', h.failed_at]] : []),
    ...(h.retry_at ? [['预计重试', h.retry_at]] : [])]) {
    const at = new Date(value);
    const time = value && at.toDateString() === date ? at.toLocaleTimeString('zh-CN', { hour12: false }) : when(value);
    rows.append(node('dt', label), node('dd', time));
  }
  return rows;
}

function historySummary(car) {
  const skippedCount = car.unchanged ? '累计跳过 ' + car.unchanged + ' 次，含重复、过旧或缺少时间的车况，不代表连续失败。' : '';
  const gaps = car.last_gap ? '历史中断 ' + car.gap_count + ' 次，' +
    (car.last_sample >= car.last_gap[1] ? '最近一次中断后已有新数据。' : '最近一次中断后尚无新数据。') : '';
  const possible = car.last_possible_gap && (!car.last_gap || car.last_possible_gap[1] > car.last_gap[1])
    ? '后台缺少正常退出记录，可能有采集空档。' : '';
  return skippedCount + gaps + possible;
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

function recordForm(car, draft, status, diagnose = false) {
  const title = car.name + ' · 尾号 ' + car.suffix;
  const card = node('form', null, 'card vehicle');
  card.dataset.vehicle = car.vehicle_ref;
  const heading = node('div', null, 'split');
  const identity = node('div');
  identity.append(node('h3', title), node('small', [car.model !== car.name && car.model,
    car.shared ? '共享车辆' : '车主车辆'].filter(Boolean).join(' · ')));
  const [state, hint, tone] = recordStatus(car, status);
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
    ...(!diagnose ? [samplingTimes(car, status.checked_at)] : []),
    ...(car.record && !car.health?.retry_at ? [node('small', '当前采集间隔 ' + car.interval + ' 秒。')] : []),
    ...(car.unchanged ? [node('small', '累计跳过 ' + car.unchanged + ' 次重复、过旧或缺少有效时间的车况。停车时重复收到相同车况很常见。')] : []),
    ...(car.last_gap ? [node('small', gapHistory(car))] : []),
    ...(car.last_possible_gap ? [node('small', '历史上有 ' + car.possible_gap_count + ' 次可能中断。最近一次从 ' +
        when(car.last_possible_gap[0]) + ' 到 ' + when(car.last_possible_gap[1]) +
        ' 缺少正常退出标记，未计入已确认的中断。')] : []));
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
  card.append(heading, choice);
  if (diagnose) {
    const result = node('div', null, 'diagnosis');
    result.append(hintText);
    for (const line of diagnosisLines(car, status, tone)) result.append(node('small', line));
    result.append(samplingTimes(car, status.checked_at));
    const history = historySummary(car);
    if (history) result.append(node('small', history));
    card.append(result);
  } else card.append(hintText);
  card.append(stats, details);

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
        const form = recordForm(saved, capacityDraft(card, matches && field === 'capacity'), status);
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
      hintText.textContent = '暂时无法确认设置。当前显示上次的状态，请点「刷新车辆列表」核对。';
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
          description.append(node('small', '部分权限暂不可用，请刷新车辆列表并核对共享设置。'));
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
    report('请在部署电脑用 http://127.0.0.1 加端口打开管理台，或使用可信的 HTTPS 地址。', true);
    return;
  }
  admin = $('admin').value.trim();
  $('admin').value = '';
  try { render(await send('status')); } catch (error) { admin = ''; throw error; }
});
bind($('sms'), 'submit', async () => {
  const phone = $('phone').value;
  $('login').hidden = $('sms-note').hidden = true;
  $('code').value = '';
  $('phone').readOnly = true;
  try { await send('sms', { phone }); }
  finally { $('phone').readOnly = false; }
  if (!admin || $('phone').value !== phone) return;
  $('login').hidden = $('sms-note').hidden = false;
  const retryAt = Date.now() + 60_000;
  function tick() {
    const left = Math.max(0, Math.ceil((retryAt - Date.now()) / 1000));
    $('send-sms').disabled = left > 0;
    $('send-sms').textContent = left ? left + ' 秒后可重发' : '重新发送验证码';
    if (left) smsTimer = setTimeout(tick, 1000);
  }
  clearTimeout(smsTimer);
  smsTimer = setTimeout(tick, 0);
  $('code').focus();
  report('已发送验证码。');
});
$('phone').addEventListener('input', () => {
  $('login').hidden = $('sms-note').hidden = true;
  $('code').value = '';
});
bind($('login'), 'submit', async () => {
  const code = $('code').value;
  $('code').value = '';
  $('phone').readOnly = true;
  let status;
  try { status = await send('login', { code }); }
  finally { $('phone').readOnly = false; }
  clearTimeout(smsTimer);
  $('send-sms').disabled = false;
  $('send-sms').textContent = '发送验证码';
  $('phone').value = '';
  report('已登录。请核对车辆，按页面提示连接手机。');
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
  updateGuide();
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
  const studio = target.studio || isStudio() && !target.address;
  const platform = studio ? '魔搭' : 'Docker';
  $('phone-path').textContent = (history
    ? '手机先登录零跑账号，进入「我的 → 记录同步 → 仅同步记录」，选择「'
    : '在 LeapMore 登录页点「连接个人后端」，选择「') + platform + '」。';
  $('phone-finish').textContent = history
    ? '点「配对并同步记录」，回到记录页查看行程和充电。'
    : '点「验证并查看车辆」，核对车辆尾号和权限，再点「确认连接」。';
  $('ticket-how').textContent = history ? '仅同步记录。' + (scopes.includes('location') ? '已允许同步轨迹。' : '不含位置和轨迹。') :
    (scopes.includes('location') ? '已为支持定位的车辆开启位置与轨迹。' : '');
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
      $('manual-link').hidden = false;
      $('link-value').value = link;
      $('open-app').hidden = $('copy-link').hidden = $('link-help').hidden = false;
    }
  }
  $('make-code').textContent = '重新生成配对码';
  $('token-step').hidden = !studio;
  $('studio-help').hidden = !target.studio;
  $('studio-token-tip').hidden = !studio || target.studio;
  $('code-help').textContent = pairingLink ? '已自动填好就跳过。只有配对码一栏为空时才需要复制。' :
    '复制到 App 的「一次性配对码」栏。';
  $('address-label').hidden = !target.address;
  $('address-title').textContent = pairingLink ? '备用地址（链接无法识别时使用）' : '服务地址';
  $('manual-help').hidden = !!pairingLink;
  $('manual-help').textContent = target.address ? '在 App 的地址栏填写下方服务地址。' : studio
    ? '在 App 第一栏填写自己的创空间主页地址。'
    : '在 App 第一栏填写手机能访问的 HTTPS 服务地址。';
  expiry = setTimeout(() => {
    clearCode();
    updateGuide();
    report('配对码已过期。已连接的手机不受影响，如仍需配对请重新生成。');
  }, Math.max(0, validUntil - Date.now()));
  updateGuide();
  $('ticket').scrollIntoView({ block: 'start' });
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
    $('link-value').select();
    report('浏览器无法直接复制，请复制选中的配对链接。');
  }
});
bind($('copy'), 'click', async () => {
  if (!ticketActive()) return;
  const code = $('invitation').value;
  try {
    await navigator.clipboard.writeText(code);
    if (code === $('invitation').value) report('配对码已复制，请仅在本人的 LeapMore 中使用。');
  } catch {
    if (code !== $('invitation').value || !ticketActive()) return;
    $('invitation').select();
    report('请复制选中的配对码。');
  }
});
bind($('check-device'), 'click', async () => {
  const code = $('invitation').value;
  const status = await send('status');
  if (!code || code !== $('invitation').value) return;
  const added = status.devices.some(device => !knownDevices.has(device.device_id));
  if (!added) {
    $('device-result').hidden = false;
    $('device-result').textContent = '暂未发现新手机。请先在手机完成验证，再点这里检查。';
    return;
  }
  // The server registers a phone during verification. Final confirmation is in the app.
  render(status);
  report('发现新增授权，请核对手机编号和车辆。若手机仍在确认页，请完成确认。');
  $('devices-panel').scrollIntoView({ block: 'start' });
});
// Read the authenticated snapshot only. Rebuilding the pairing panel would clear a live code.
bind($('diagnose'), 'click', async () => {
  const note = $('diagnostic-status'), list = $('vehicles');
  note.hidden = false;
  if (list.querySelector('[aria-busy="true"]') || list.inert) {
    note.textContent = '请等设置保存或车辆列表刷新完成，再点诊断。';
    return;
  }
  const current = session, first = list.firstElementChild;
  list.inert = true;
  $('refresh').disabled = true;
  note.textContent = '正在检查后台最近一次采集、共享权限和存储…';
  try {
    const status = await send('status');
    if (first !== list.firstElementChild) return;
    renderStorage(status.storage);
    showArchiveState(status);
    if (status.problem === 'upstream_auth') {
      $('signin').hidden = false;
      $('signin-title').textContent = '登录已失效，请用原子账号重新验证';
    }
    renderRecords(status, true);
  } catch (error) {
    if (!admin || session !== current || first !== list.firstElementChild) return;
    note.textContent = error.message === 'rate_limited' ? '诊断请求过于频繁，请稍后再试。' :
      '未取得最新状态，下方仍为上次结果。请检查网络和服务是否运行，再重新诊断。';
  } finally {
    list.inert = false;
    $('refresh').disabled = false;
  }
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
    report('已刷新车辆列表和授权。车况由后台按间隔读取。');
    render(status);
  } finally { $('vehicles').inert = false; }
});
bind($('logout'), 'click', async () => {
  if (!confirm('退出零跑子账号并撤销全部手机授权？将停止后台记录。')) return;
  render(await send('logout', { confirm: true }));
});
