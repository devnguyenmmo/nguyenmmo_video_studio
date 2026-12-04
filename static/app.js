'use strict';
const $ = id => document.getElementById(id);
const csrf = document.querySelector('meta[name="csrf-token"]').content;
const isAdmin = document.body.dataset.role === 'admin';
const ownerFilter = isAdmin ? new URLSearchParams(location.search).get('owner') : null;
if (ownerFilter && $('owner-filter-note')) {
  $('owner-filter-note').hidden = false;
  $('owner-filter-note').textContent = `Đang xem tác vụ của user #${ownerFilter}. `;
  const reset = document.createElement('a'); reset.href = '/'; reset.textContent = 'Xem tất cả';
  $('owner-filter-note').append(reset);
}
const tabs = [...document.querySelectorAll('.workspace-tabs [role="tab"]')].filter(tab => !tab.hidden);
// Keep suppression while visible: removing it replays every card entrance.
// ponytail: one panel fade; use explicit classes if new cards need separate entrances.
function markPanelEnter(panel) {
  if (!panel || matchMedia('(prefers-reduced-motion: reduce)').matches) return;
  for (const stale of document.querySelectorAll('.panel-enter')) stale.classList.remove('panel-enter');
  panel.classList.add('panel-enter');
}
function selectTab(selected) {
  if (!tabs.includes(selected)) return;
  for (const tab of document.querySelectorAll('.workspace-tabs [role="tab"]')) {
    const active = tab === selected;
    tab.setAttribute('aria-selected', String(active));
    tab.tabIndex = active ? 0 : -1;
    $(tab.getAttribute('aria-controls')).hidden = !active;
  }
  markPanelEnter($(selected.getAttribute('aria-controls')));
  history.replaceState(null, '', location.pathname + location.search + '#' + selected.getAttribute('aria-controls'));
  if (selected.id === 'workflow-tab') requestAnimationFrame(() => {
    centerWorkflowTrees();
    if ($('workflow-rules-tab').getAttribute('aria-selected') === 'true') loadWorkflowRules();
  });
}
for (const [index, tab] of tabs.entries()) {
  tab.addEventListener('click', () => {
    selectTab(tab);
  });
  tab.addEventListener('keydown', event => {
    let next;
    if (event.key === 'ArrowRight' || event.key === 'ArrowDown') next = tabs[(index + 1) % tabs.length];
    else if (event.key === 'ArrowLeft' || event.key === 'ArrowUp') next = tabs[(index + tabs.length - 1) % tabs.length];
    else if (event.key === 'Home') next = tabs[0];
    else if (event.key === 'End') next = tabs[tabs.length - 1];
    if (next) { event.preventDefault(); selectTab(next); next.focus(); }
  });
}
const linkedTab = tabs.find(tab => '#' + tab.getAttribute('aria-controls') === location.hash);
if (linkedTab) selectTab(linkedTab);
else if (!tabs.some(tab => tab.getAttribute('aria-selected') === 'true')) selectTab(tabs.find(tab => tab.id === 'history-tab') || tabs[0]);
const workflowTabs = [...document.querySelectorAll('.workflow-tabs [role="tab"]')];
function selectWorkflowTab(selected) {
  const order = ['workflow-rules-tab', 'workflow-active-tab', 'workflow-history-tab'];
  const previous = workflowTabs.find(tab => tab.getAttribute('aria-selected') === 'true');
  const direction = previous ? Math.sign(order.indexOf(selected.id) - order.indexOf(previous.id)) : 0;
  for (const tab of workflowTabs) {
    const active = tab === selected;
    tab.setAttribute('aria-selected', String(active));
    tab.tabIndex = active ? 0 : -1;
    const panel = $(tab.getAttribute('aria-controls'));
    panel.hidden = !active;
    if (active && previous !== selected) {
      panel.style.setProperty('--workflow-slide', direction < 0 ? '-8px' : direction > 0 ? '8px' : '0px');
    }
  }
  requestAnimationFrame(centerWorkflowTrees);
  if (selected.id === 'workflow-rules-tab') loadWorkflowRules();
}
for (const [index, tab] of workflowTabs.entries()) {
  tab.addEventListener('click', () => selectWorkflowTab(tab));
  tab.addEventListener('keydown', event => {
    let next;
    if (event.key === 'ArrowRight') next = workflowTabs[(index + 1) % workflowTabs.length];
    else if (event.key === 'ArrowLeft') next = workflowTabs[(index + workflowTabs.length - 1) % workflowTabs.length];
    else if (event.key === 'Home') next = workflowTabs[0];
    else if (event.key === 'End') next = workflowTabs[workflowTabs.length - 1];
    if (next) { event.preventDefault(); selectWorkflowTab(next); next.focus(); }
  });
}
let historyKind = 'video';
const historyTabs = [...document.querySelectorAll('.history-tabs [role="tab"]')];
function selectHistoryTab(selected) {
  historyKind = selected.id === 'history-image-tab' ? 'image' : 'video';
  for (const tab of historyTabs) {
    const active = tab === selected;
    tab.setAttribute('aria-selected', String(active));
    tab.tabIndex = active ? 0 : -1;
    $(tab.getAttribute('aria-controls')).hidden = !active;
  }
  updateHistorySummary();
}
for (const [index, tab] of historyTabs.entries()) {
  tab.addEventListener('click', () => selectHistoryTab(tab));
  tab.addEventListener('keydown', event => {
    let next;
    if (event.key === 'ArrowRight' || event.key === 'ArrowLeft') next = historyTabs[1 - index];
    else if (event.key === 'Home') next = historyTabs[0];
    else if (event.key === 'End') next = historyTabs[historyTabs.length - 1];
    if (next) { event.preventDefault(); selectHistoryTab(next); next.focus(); }
  });
}
const cards = new Map(), accountRows = new Map(), historyCards = new Map();
let settings, previews = [], selectedFiles = [], lastJobs = [], remainingCredits = null;
function updateCreditButton() {
  const insufficient = !isAdmin && remainingCredits !== null && remainingCredits < Number($('count').value || 1);
  if ($('submit').getAttribute('aria-busy') !== 'true') $('submit').disabled = insufficient;
  $('submit').title = insufficient ? 'Không đủ lượt. Liên hệ admin để được cộng lượt.' : '';
}
const labels = {preparing:'Muse đang chuẩn bị', queued:'Đang chờ', running:'Đang chạy', done:'Hoàn tất', error:'Lỗi'};
const errorToast = document.createElement('div');
errorToast.className = 'error-toast';
errorToast.setAttribute('role', 'alert');
errorToast.hidden = true;
document.body.append(errorToast);
let toastTimer;
function showErrorToast(text) { showToast(text, true); }
function showToast(text, error = false) {
  clearTimeout(toastTimer);
  errorToast.dataset.kind = error ? 'error' : 'success';
  errorToast.setAttribute('role', error ? 'alert' : 'status');
  errorToast.textContent = text;
  errorToast.hidden = false;
  toastTimer = setTimeout(() => { errorToast.hidden = true; }, 6000);
}
function friendlyQuotaError(message) {
  if (/hết token|hết lượt tạo video/i.test(message || '')) return 'Hết token/lượt video. Đổi tài khoản hoặc chờ reset.';
  return (message || 'Tạo video thất bại.') + ' Không tự gửi lại.';
}
function confirmDialog(message, {title: heading = 'Xác nhận', ok = 'Xác nhận', cancel = 'Hủy', danger = false} = {}) {
  return new Promise(resolve => {
    const dialog = node('dialog', null, 'confirm-toast');
    dialog.setAttribute('aria-labelledby', 'delete-confirm-title');
    dialog.setAttribute('aria-describedby', 'delete-confirm-message');
    const title = node('h2', heading);
    title.id = 'delete-confirm-title';
    const detail = node('p', message);
    detail.id = 'delete-confirm-message';
    const form = node('form');
    form.method = 'dialog';
    if (cancel) {
      const keep = node('button', cancel, 'secondary-button');
      keep.type = 'submit';
      keep.value = 'cancel';
      keep.autofocus = true;
      form.append(keep);
    }
    const accept = node('button', ok, danger ? 'secondary-button confirm-delete' : 'secondary-button');
    accept.type = 'submit';
    accept.value = 'ok';
    if (!cancel) accept.autofocus = true;
    form.append(accept);
    dialog.append(title, detail, form);
    dialog.addEventListener('close', () => {
      const confirmed = dialog.returnValue === 'ok';
      dialog.remove();
      resolve(confirmed);
    }, {once: true});
    document.body.append(dialog);
    dialog.showModal();
    anchorToast(dialog);
  });
}
// Centre the toast on the visible results panel, so it appears over the work it is
// asking about. Measured after showModal: the dialog has no box until it is open,
// and set as a top-left position rather than a translate, because an animation's
// end state resets transform and would leave it half a box off centre.
function anchorToast(dialog) {
  const anchor = [...document.querySelectorAll('.preview-panel')]
    .find(panel => panel.getClientRects().length && !panel.closest('[hidden]'));
  const box = anchor?.getBoundingClientRect();
  if (!box || box.width < 160 || box.height < 160) return;
  const self = dialog.getBoundingClientRect();
  const gap = 8;
  const left = box.left + (box.width - self.width) / 2;
  const top = box.top + (box.height - self.height) / 2;
  dialog.classList.add('confirm-toast-anchored');
  dialog.style.left = `${Math.max(gap, Math.min(left, innerWidth - self.width - gap))}px`;
  dialog.style.top = `${Math.max(gap, Math.min(top, innerHeight - self.height - gap))}px`;
}
function confirmDelete(message, title = 'Xóa?') {
  return confirmDialog(message, {title, ok: 'Xóa', cancel: 'Giữ lại', danger: true});
}
function notifyCenter(message, title = 'Thông báo') {
  return confirmDialog(message, {title, ok: 'Đã hiểu', cancel: ''});
}
function notice(id, text, error = false) {
  $(id).textContent = text;
  $(id).dataset.error = String(error);
  if (id === 'form-status' && error) showErrorToast(text);
}
function node(tag, text, cls) { const n = document.createElement(tag); if (text != null) n.textContent = text; if (cls) n.className = cls; return n; }
async function api(url, options = {}) {
  const response = await fetch(url, {...options, headers: {...options.headers, 'X-CSRF-Token':csrf},
    signal: options.signal || AbortSignal.timeout(120000)});
  const text = await response.text();
  let data = {};
  try { data = text ? JSON.parse(text) : {}; }
  catch { data = {error: text.slice(0, 200) || `HTTP ${response.status}`}; }
  if (!response.ok) {
    if (response.status === 401) location.assign('/login');
    const raw = data.error || `HTTP ${response.status}`;
    const error = new Error(/requested URL was not found/i.test(raw)
      ? 'Không tìm thấy đường dẫn. Cần khởi động lại server Muse để dùng chức năng mới.' : raw);
    error.status = response.status;
    error.retryAfter = Math.min(120, Math.max(0, Number(response.headers.get('Retry-After')) || 0));
    throw error;
  }
  return data;
}
function layout() {
  $('jobs').style.setProperty('--preview-size', `${Number($('size').value)}px`);
  $('size-value').textContent = `${$('size').value} px`;
}
function updateVideoDuration() {
  $('mode2-duration-value').textContent = `${$('mode2-duration').value}s`;
  const needsAnalysis = Number($('mode2-duration').value) > 10;
  if (needsAnalysis) $('mode2-analysis').checked = true;
  $('mode2-analysis').disabled = needsAnalysis;
  $('mode2-duration').required = true;
}
$('mode2-duration').addEventListener('input', updateVideoDuration);
$('mode2-duration').value = '10';
updateVideoDuration();
renderSelectedImages();
$('form').addEventListener('keydown', event => { if (event.key === 'Enter' && (event.ctrlKey || event.metaKey)) { event.preventDefault(); if (!$('submit').disabled) $('form').requestSubmit(); } });
$('size').addEventListener('input', layout);

function renderSelectedImages() {
  previews.forEach(URL.revokeObjectURL);
  previews = [];
  $('previews').replaceChildren();
  const activeCount = selectedFiles.length;
  $('images-count').textContent = activeCount ? `${activeCount}/10 ảnh đã chọn` : 'Chưa chọn ảnh';
  $('images').closest('.workflow-upload').dataset.selected = String(activeCount > 0);
  if ($('clear-images')) $('clear-images').hidden = selectedFiles.length === 0;
  if ($('submit')) {
    $('submit').textContent = activeCount > 0
      ? `Tạo video (kèm ${activeCount} tệp tham chiếu)`
      : 'Tạo video';
  }
  selectedFiles.forEach((file, idx) => {
    const item = node('div', null, 'ref-thumb-item');
    const img = node('img');
    const blobUrl = URL.createObjectURL(file);
    previews.push(blobUrl);
    img.src = blobUrl;
    img.alt = file.name;
    const meta = node('span', file.name, 'ref-thumb-name');
    meta.title = `${file.name} (${(file.size / 1024).toFixed(0)} KB)`;
    const rmBtn = node('button', '×', 'ref-thumb-remove');
    rmBtn.type = 'button';
    rmBtn.title = `Xóa tệp ${file.name}`;
    rmBtn.setAttribute('aria-label', rmBtn.title);
    rmBtn.addEventListener('click', () => {
      selectedFiles.splice(idx, 1);
      renderSelectedImages();
    });
    item.append(img, meta, rmBtn);
    $('previews').append(item);
  });
}

function addReferenceFiles(incomingFiles) {
  const errors = [];
  for (const file of incomingFiles) {
    if (!/\.(png|jpe?g|webp)$/i.test(file.name)) {
      errors.push(`"${file.name}": chỉ nhận PNG, JPEG hoặc WebP.`);
      continue;
    }
    if (!file.size || file.size > 20 * 1024 * 1024) {
      errors.push(`"${file.name}" rỗng hoặc vượt giới hạn 20 MiB.`);
      continue;
    }
    const exists = selectedFiles.some(f => f.name === file.name && f.size === file.size && f.lastModified === file.lastModified);
    if (exists) continue;
    if (selectedFiles.length >= 10) {
      errors.push('Chỉ được đính kèm tối đa 10 tệp tham chiếu.');
      break;
    }
    if (selectedFiles.reduce((sum, f) => sum + f.size, 0) + file.size > 80 * 1024 * 1024) {
      errors.push('Tổng ảnh vượt giới hạn 80 MiB.');
      continue;
    }
    selectedFiles.push(file);
  }
  renderSelectedImages();
  notice('form-status', errors.length ? errors.join(' ') : `Đã chọn ${selectedFiles.length}/10 tệp tham chiếu.`, errors.length > 0);
}

$('images').addEventListener('change', () => {
  if ($('images').files && $('images').files.length) {
    addReferenceFiles($('images').files);
    $('images').value = '';
  }
});

if ($('clear-images')) {
  $('clear-images').addEventListener('click', () => {
    selectedFiles = [];
    $('images').value = '';
    renderSelectedImages();
  });
}

$('form').addEventListener('paste', event => {
  const items = event.clipboardData?.items;
  if (!items) return;
  const files = [];
  for (const it of items) {
    if (it.kind === 'file') {
      const f = it.getAsFile();
      if (f) files.push(f.name === 'image.png' ? new File([f], `paste-${Date.now()}.png`, { type: f.type }) : f);
    }
  }
  if (files.length) {
    event.preventDefault();
    addReferenceFiles(files);
  }
});

function isFileDrag(event) { return Array.from(event.dataTransfer?.types || []).includes('Files'); }
// All upload fields share the same picker and file-drop behavior.
for (const picker of document.querySelectorAll('[data-upload-input]')) {
  const input = $(picker.dataset.uploadInput);
  const box = picker.closest('.workflow-upload');
  const form = box.closest('form');
  picker.addEventListener('click', () => input.click());
  form.addEventListener('dragover', event => {
    if (!isFileDrag(event)) return;
    event.preventDefault();
    box.classList.add('is-dragging');
  });
  form.addEventListener('dragleave', event => {
    if (!form.contains(event.relatedTarget)) box.classList.remove('is-dragging');
  });
  form.addEventListener('drop', event => {
    box.classList.remove('is-dragging');
    if (!event.dataTransfer?.files?.length) return;
    event.preventDefault();
    const files = [...event.dataTransfer.files];
    if (input.id === 'images') addReferenceFiles(files);
    else if (input.id === 'image-references') addImageReferences(files);
    else if (input.id === 'workflow-images') {
      const combined = [...input.files, ...files];
      if (!validWorkflowImages(combined)) { notice('workflow-status', workflowImagesError, true); return; }
      setWorkflowImages(combined);
    } else {
      const transfer = new DataTransfer();
      transfer.items.add(files[0]);
      input.files = transfer.files;
      input.dispatchEvent(new Event('change'));
    }
  });
}

for (const key of ['workers', 'videos_per_muse', 'count', 'size']) {
  const el = $(key);
  if (el) {
    el.addEventListener('input', () => { el.dataset.userEdited = '1'; });
    el.addEventListener('change', () => { el.dataset.userEdited = '1'; });
  }
}

let watchIds = [];
$('form').addEventListener('invalid', event => {
  event.preventDefault();
  const field = event.target;
  showErrorToast(field.id === 'mode2-duration'
    ? 'Thời lượng phải là số nguyên từ 10 đến 150 giây.'
    : field.validationMessage);
}, true);
$('form').addEventListener('submit', async event => {
  event.preventDefault();
  if ($('submit').disabled) return;
  const pasted = ($('paste-media')?.value || '').trim();
  const files = selectedFiles;
  if (!pasted) { notice('form-status', 'Nhập prompt tạo video.', true); return; }
  const durationValue = $('mode2-duration').value.trim();
  const videoDuration = Number(durationValue);
  const analysis = videoDuration > 10 || $('mode2-analysis').checked;
  if (!/^(?:[1-9][0-9]|1[0-4][0-9]|150)$/.test(durationValue)) {
    notice('form-status', 'Thời lượng phải là số nguyên từ 10 đến 150 giây.', true); return;
  }
  const countVal = String(Math.max(1, Math.min(10, parseInt(($('count').value || '1').trim(), 10) || 1)));
  $('count').value = countVal;
  $('submit').disabled = true;
  $('submit').setAttribute('aria-busy', 'true');
  const cooldown = new Promise(resolve => setTimeout(resolve, 2000));
  notice('form-status', `Đang tạo ${countVal} video${files.length ? ` với ${files.length} ảnh` : ''}…`);
  try {
    const body = new FormData();
    body.append('mode', '2');
    body.append('prompt', $('video-keep-shape').checked ? pasted + KEEP_SHAPE_VIDEO_PROMPT : pasted);
    body.append('count', countVal);
    body.append('duration', String(videoDuration));
    body.append('aspect_ratio', $('video-ratio').value);
    body.append('analysis', analysis ? '1' : '0');
    body.append('workers', $('workers').value);
    for (const file of files) body.append('images', file, file.name);
    const result = await api('/api/generate', {method:'POST', headers:{'X-Request-ID':crypto.randomUUID()}, body});
    watchIds.push(...result.ids);
    notice('form-status', '');
  } catch (error) { notice('form-status', friendlyQuotaError(error.message), true); }
  finally {
    await cooldown;
    $('submit').disabled = false;
    $('submit').setAttribute('aria-busy', 'false');
    updateCreditButton();
  }
});
function duration(seconds) { seconds = Math.max(0, Math.floor(seconds)); return `${Math.floor(seconds / 60).toString().padStart(2,'0')}:${(seconds % 60).toString().padStart(2,'0')}`; }
function tick() {
  const now = Date.now() / 1000;
  for (const card of [...cards.values(), ...imageCards.values()]) {
    const job = card.job, end = job.finished_at || now;
    const isActive = Boolean(job.started_at || job.status === 'preparing');
    card.querySelector('.elapsed').textContent = `${isActive ? 'Chạy' : 'Chờ'} ${duration(end - job.created_at)}`;
    card.querySelector('.elapsed').title = isActive ? `Tổng thời gian từ lúc nhận yêu cầu: ${duration(end - job.created_at)}` : 'Đang chờ tài khoản hoặc luồng trống';
  }
  for (const elapsed of document.querySelectorAll('#workflow-panel .workflow-elapsed')) {
    const job = elapsed.workflowJob;
    if (!Number.isFinite(job?.created_at)) { elapsed.textContent = ''; continue; }
    const running = Boolean(job.started_at || job.status === 'preparing');
    const start = running && Number.isFinite(job.started_at) ? job.started_at : job.created_at;
    const end = Number.isFinite(job.finished_at) ? job.finished_at : now;
    elapsed.textContent = `${running ? 'Chạy' : 'Chờ'} ${duration(end - start)}`;
  }
}
function videoUrl(job, index) {
  return job.videos[index] + '?revision=' + encodeURIComponent(job.video_revision || '');
}

function previewVideoIndex(job) {
  const preferred = Number.isInteger(job.history_index) && job.history_index >= 0 && job.history_index < job.videos.length
    ? job.history_index : job.videos.length - 1;
  const matches = i => typeof job.video_durations?.[i] === 'number'
    && Math.abs(job.video_durations[i] - job.duration) <= 0.5;
  if (matches(preferred)) return preferred;
  const matching = job.videos.findLastIndex((_, i) => matches(i));
  if (matching >= 0) return matching;
  const distance = i => Number.isFinite(job.video_durations?.[i]) && job.video_durations[i] > 0
    ? Math.abs(job.video_durations[i] - job.duration) : Infinity;
  return job.videos.reduce((best, _, i) => distance(i) < distance(best) ? i : best, preferred);
}

function videoNotice(job) {
  const index = previewVideoIndex(job);
  const seconds = videoDurationText(job, index);
  const target = Number(job.duration);
  const mismatch = target > 0 && (!seconds || Math.abs(job.video_durations[index] - target) > 0.5);
  const active = ['preparing', 'queued', 'running'].includes(job.status);
  const draft = active || job.draft || mismatch || job.status === 'error';
  const label = draft ? 'Bản nháp' : 'Video';
  const duration = `${seconds ? ` ${seconds}` : ''}${target > 0 ? ` / yêu cầu ${target}s` : ''}`;
  if (active) return `${label}${duration} · Đang xử lý, chưa hoàn tất.`;
  if (job.status === 'error') {
    const message = (job.message || '').replace(/Chưa có video đúng \d+ giây hoặc thiếu âm thanh gốc; bản nháp vẫn xem\/tải được\.\s*/, '');
    return `${label}${duration}${target > 0 && !mismatch ? ' · Đạt thời lượng' : ''} · ${message || 'Tác vụ thất bại.'}`;
  }
  if (mismatch) return `${label}${duration} · Chưa có bản đúng thời lượng.`;
  return `${label}${duration}${job.draft ? ' · QA chưa đạt hoặc chưa hoàn tất.' : ' · Hoàn tất.'}`;
}


function videoDurationText(job, index) {
  const value = job.video_durations?.[index];
  return (typeof value === 'number' && Number.isFinite(value) && value > 0) ? `${value.toFixed(1)}s` : '';
}

function videoChoiceLabel(job, index) {
  const seconds = videoDurationText(job, index);
  const total = job.videos ? job.videos.length : 0;
  return seconds ? `Video ${index + 1} / ${total} · ${seconds}` : `Video ${index + 1} / ${total}`;
}

function shortMessage(message, response = '') {
  const line = (message || '').split('\n')[0].trim();
  if (line.includes('Muse đã trả kết quả nhưng không có file video')) {
    return response.trim() ? `Muse không trả video: ${shortMessage(response)}` : 'Muse đã phản hồi nhưng không trả video.';
  }
  const cut = line.search(/(?<=[.!?])\s+\p{Lu}/u);
  const sentence = cut > 0 ? line.slice(0, cut) : line;
  return sentence.length > 160 ? sentence.slice(0, 160) + '…' : sentence;
}
function briefMessage(message) {
  const firstLine = (message || '').split('\n')[0].replace(/^\[Luồng #\d+\/\d+\]\s*/i, '');
  const text = firstLine.replace(/^(?:Luna|Muse)\s+/i, '').toLocaleLowerCase('vi');
  if (/phân tích|đối chiếu/.test(text) && /ảnh|mẫu|sản phẩm|hình dáng|cấu tạo/.test(text)) return 'Đang phân tích ảnh.';
  if (/timeline|kịch bản|prompt/.test(text)) return 'Đang tạo kịch bản.';
  if (/render|tạo video|tạo riêng khung|tạo khung/.test(text)) return 'Đang tạo video...';
  if (/sửa|hoàn thiện|trao đổi|phản hồi/.test(text)) return 'Đang hoàn thiện video.';
  if (/kết nối|đánh thức|phiên đăng nhập/.test(text)) return 'Đang khởi động phiên.';
  return firstLine.length > 80 ? firstLine.slice(0, 80) + '…' : firstLine;
}
const selectedVideos = new Set();
const selectedFailed = new Set();
function visibleHistoryInput(input) {
  return !input.closest('.job-group')?.hidden && !input.closest('.history-card')?.hidden;
}
function downloadKeys(panel) {
  if (panel === 'history-panel' && historyKind === 'image') return [];
  const inputs = [...$(panel).querySelectorAll('input[data-download-key]')];
  return [...new Set(inputs.filter(input => panel !== 'history-panel' || visibleHistoryInput(input)).map(input => input.dataset.downloadKey))];
}
function historyFailedKeys() {
  const grid = $(historyKind === 'image' ? 'image-history-grid' : 'history-grid');
  return [...grid.querySelectorAll('input[data-job-key]')].filter(visibleHistoryInput).map(input => input.dataset.jobKey);
}
function setSelectionSummary(id, text, active) {
  const summary = $(id);
  summary.classList.toggle('has-count', active);
  if (summary.textContent === text) return;
  summary.textContent = text;
  summary.classList.remove('pop');
  void summary.offsetWidth;
  summary.classList.add('pop');
}
function historyImageKeys() {
  if (historyKind !== 'image' || typeof selectedImages === 'undefined') return [];
  return [...$('image-history-grid').querySelectorAll('[data-image-key]')].filter(visibleHistoryInput).map(input => input.dataset.imageKey);
}
function updateDownloadSelection() {
  for (const [id, panel] of [['download-selected', 'workspace'], ['history-download-selected', 'history-panel']]) {
    const keys = downloadKeys(panel);
    const count = keys.filter(key => selectedVideos.has(key)).length;
    const all = count > 0 && count === keys.length;
    $(id).disabled = count === 0;
    if (panel === 'workspace') {
      $('select-all-videos').disabled = false;
      $('select-all-videos').setAttribute('aria-pressed', String(all));
      $('select-all-videos').textContent = all ? 'Bỏ chọn tất cả' : 'Chọn tất cả';
      $('clear-all-videos').hidden = count === 0 || all;
      setSelectionSummary('video-selection-summary', count ? `Đã chọn ${count}/${keys.length} video` : keys.length ? `${keys.length} video sẵn sàng` : 'Chưa có video để tải', count > 0);
      $(id).textContent = count > 1 ? `Tải ZIP (${count})` : count === 1 ? 'Tải 1 video' : 'Tải video';
      $(id).title = count > 1 ? 'Tải các video đã chọn trong một tệp ZIP' : count ? 'Tải video đã chọn' : 'Chọn video để tải';
    }
    if (panel === 'history-panel') {
      const imageKeys = historyImageKeys();
      const imageCount = imageKeys.filter(key => selectedImages.has(key)).length;
      const failedKeys = historyFailedKeys();
      const failedCount = failedKeys.filter(key => selectedFailed.has(key)).length;
      const total = count + imageCount;
      const picked = total + failedCount;
      const imageAll = imageCount > 0 && imageCount === imageKeys.length;
      const allItems = (keys.length + imageKeys.length + failedKeys.length) > 0
        && count === keys.length && imageCount === imageKeys.length && failedCount === failedKeys.length;
      $(id).disabled = total === 0;
      $(id).hidden = total === 0;
      $(id).dataset.allSelected = String(allItems && total > 0);
      const del = $('history-delete-selected');
      del.hidden = false;
      del.disabled = keys.length + imageKeys.length + failedKeys.length === 0;
      del.dataset.allSelected = String(allItems);
      const videoItems = count + (historyKind === 'video' ? failedCount : 0);
      if (!picked) del.textContent = historyKind === 'image' ? 'Xóa tất cả ảnh' : 'Xóa tất cả video';
      else if (historyKind === 'image') {
        $(id).textContent = `Tải đã chọn (${imageCount})`;
        del.textContent = allItems ? `Xóa tất cả ảnh (${picked})` : `Xóa đã chọn (${picked} ảnh)`;
      } else if (videoItems && imageCount) {
        $(id).textContent = count ? `Tải đã chọn (${count} video, ${imageCount} ảnh)` : `Tải đã chọn (${imageCount})`;
        del.textContent = allItems ? `Xóa tất cả (${videoItems} video, ${imageCount} ảnh)` : `Xóa đã chọn (${videoItems} video, ${imageCount} ảnh)`;
      } else if (imageCount) {
        $(id).textContent = imageAll ? `Tải tất cả ảnh (${imageCount})` : `Tải đã chọn (${imageCount})`;
        del.textContent = imageAll ? `Xóa tất cả ảnh (${imageCount})` : `Xóa đã chọn (${imageCount})`;
      } else {
        $(id).textContent = all && !failedCount ? `Tải tất cả video (${count})` : `Tải đã chọn (${count})`;
        del.textContent = allItems ? `Xóa tất cả video (${videoItems})` : `Xóa đã chọn (${videoItems})`;
      }
    }
  }
  document.querySelectorAll('input[data-download-key]').forEach(input => {
    input.checked = selectedVideos.has(input.dataset.downloadKey);
  });
  document.querySelectorAll('input[data-job-key]').forEach(input => {
    input.checked = selectedFailed.has(input.dataset.jobKey);
  });
  if (typeof selectedImages !== 'undefined') {
    document.querySelectorAll('input[data-image-key]').forEach(input => {
      input.checked = selectedImages.has(input.dataset.imageKey);
    });
  }
  document.querySelectorAll('.job-group-select input').forEach(input => {
    const boxes = [...input.closest('.job-group').querySelectorAll('input[data-download-key], input[data-image-key], input[data-job-key]')].filter(visibleHistoryInput);
    const on = boxes.filter(box => box.checked).length;
    input.checked = boxes.length > 0 && on === boxes.length;
    input.indeterminate = on > 0 && on < boxes.length;
  });
}
function setAllDownloadSelection(selected, panel) {
  const keys = downloadKeys(panel);
  if (selected) keys.forEach(key => selectedVideos.add(key));
  else keys.forEach(key => selectedVideos.delete(key));
  if (panel === 'history-panel' && typeof selectedImages !== 'undefined') {
    const imageKeys = historyImageKeys();
    if (selected) imageKeys.forEach(key => selectedImages.add(key));
    else imageKeys.forEach(key => selectedImages.delete(key));
    const failed = historyFailedKeys();
    if (selected) failed.forEach(key => selectedFailed.add(key));
    else failed.forEach(key => selectedFailed.delete(key));
  }
  updateDownloadSelection();
}
for (const [id, selected] of [['select-all-videos', true], ['clear-all-videos', false],
                              ['history-select-all-videos', true], ['history-clear-all-videos', false]]) {
  $(id).addEventListener('click', () => {
    if (id === 'select-all-videos' && !downloadKeys('workspace').length) {
      showToast('Chưa có video nào.');
      return;
    }
    setAllDownloadSelection(
      id === 'select-all-videos' ? $(id).getAttribute('aria-pressed') !== 'true' : selected,
      id.startsWith('history-') ? 'history-panel' : 'workspace');
  });

}
function videoSelection(url) {
  const match = url.match(/^\/api\/jobs\/([a-f0-9]{32})\/videos\/(\d+)$/);
  const label = node('label', null, 'video-select');
  if (!match) return label;
  const key = `${match[1]}:${match[2]}`;
  const input = node('input');
  input.type = 'checkbox';
  input.setAttribute('aria-label', 'Chọn video để tải');
  label.title = 'Chọn video để tải';
  input.dataset.downloadKey = key;
  input.checked = selectedVideos.has(key);
  input.addEventListener('change', () => {
    if (input.checked) selectedVideos.add(key);
    else selectedVideos.delete(key);
    updateDownloadSelection();
  });
  label.append(input, node('span', 'Chọn tải'));
  return label;
}
function jobSelection(jobId) {
  const label = node('label', null, 'video-select');
  const input = node('input');
  input.type = 'checkbox';
  input.dataset.jobKey = jobId;
  input.setAttribute('aria-label', 'Chọn tác vụ lỗi để xóa');
  label.title = 'Chọn để xóa';
  input.checked = selectedFailed.has(jobId);
  input.addEventListener('change', () => {
    if (input.checked) selectedFailed.add(jobId);
    else selectedFailed.delete(jobId);
    updateDownloadSelection();
  });
  label.append(input, node('span', 'Chọn xóa'));
  return label;
}
function selectGroup(group, selected) {
  group.querySelectorAll('input[data-download-key]').forEach(input => {
    if (!visibleHistoryInput(input)) return;
    if (selected) selectedVideos.add(input.dataset.downloadKey);
    else selectedVideos.delete(input.dataset.downloadKey);
  });
  group.querySelectorAll('input[data-image-key]').forEach(input => {
    if (!visibleHistoryInput(input)) return;
    if (selected) selectedImages.add(input.dataset.imageKey);
    else selectedImages.delete(input.dataset.imageKey);
  });
  group.querySelectorAll('input[data-job-key]').forEach(input => {
    if (!visibleHistoryInput(input)) return;
    if (selected) selectedFailed.add(input.dataset.jobKey);
    else selectedFailed.delete(input.dataset.jobKey);
  });
  updateDownloadSelection();
}
function downloadFile(href, filename) {
  const link = node('a');
  link.href = href;
  if (filename) link.download = filename;
  document.body.append(link);
  link.click();
  link.remove();
}
async function downloadArchive(kind, keys) {
  const response = await fetch(`/api/${kind}s/download`, {
    method: 'POST',
    headers: {'Content-Type': 'application/json', 'X-CSRF-Token': csrf},
    body: JSON.stringify({[kind]: keys})
  });
  if (!response.ok) {
    const data = await response.json().catch(() => ({}));
    throw new Error(data.error || `Không tải được tệp ZIP (HTTP ${response.status}).`);
  }
  const url = URL.createObjectURL(await response.blob());
  downloadFile(url, `muse-${kind}s.zip`);
  setTimeout(() => URL.revokeObjectURL(url), 60000);
}
for (const id of ['download-selected', 'history-download-selected']) {
  $(id).addEventListener('click', async () => {
    const history = id.startsWith('history-');
    const keys = downloadKeys(history ? 'history-panel' : 'workspace').filter(key => selectedVideos.has(key));
    const imageKeys = history ? historyImageKeys().filter(key => selectedImages.has(key)) : [];
    if (!keys.length && !imageKeys.length) return;
    $(id).disabled = true;
    try {
      if (keys.length === 1) {
        const [jobId, index] = keys[0].split(':');
        downloadFile(`/api/jobs/${jobId}/videos/${index}?download=1`);
      } else if (keys.length) await downloadArchive('video', keys);
      if (imageKeys.length === 1) {
        const [jobId, index] = imageKeys[0].split(':');
        downloadFile(`/api/jobs/${jobId}/images/${index}?download=1`, `image-${jobId}.png`);
      } else if (imageKeys.length) await downloadArchive('image', imageKeys);
    } catch (error) {
      showErrorToast(error.message);
    } finally {
      updateDownloadSelection();
    }
  });
}
$('history-delete-selected').addEventListener('click', async () => {
  let keys = downloadKeys('history-panel').filter(key => selectedVideos.has(key));
  let imageKeys = historyImageKeys().filter(key => selectedImages.has(key));
  let failed = historyFailedKeys().filter(key => selectedFailed.has(key));
  if (!keys.length && !imageKeys.length && !failed.length) {
    keys = downloadKeys('history-panel');
    imageKeys = historyImageKeys();
    failed = historyFailedKeys();
  }
  const ids = [...new Set([...keys.map(key => key.split(':')[0]), ...imageKeys.map(key => key.split(':')[0]), ...failed])];
  const what = `${ids.length} ${historyKind === 'image' ? 'tác vụ ảnh' : 'tác vụ video'}`;
  if (!ids.length || !await confirmDelete(`Xóa ${what} đã chọn cùng toàn bộ tệp của các tác vụ này? Không thể hoàn tác.`, 'Xóa đã chọn?')) return;
  const button = $('history-delete-selected');
  button.disabled = true;
  let deleted = 0;
  try {
    for (const id of ids) {
      await api(`/api/jobs/${id}/delete`, {method: 'POST'});
      keys.filter(key => key.startsWith(id + ':')).forEach(key => selectedVideos.delete(key));
      imageKeys.filter(key => key.startsWith(id + ':')).forEach(key => selectedImages.delete(key));
      selectedFailed.delete(id);
      deleted++;
    }
    notice('history-status', `Đã xóa ${deleted} tác vụ.`);
  } catch (error) {
    notice('history-status', `Đã xóa ${deleted}/${ids.length} tác vụ. ${error.message}`, true);
    showErrorToast(error.message);
  } finally {
    button.disabled = false;
    updateDownloadSelection();
    try { await pollOnce(); } catch (error) { showErrorToast(error.message); }
  }
});
function createVideoPreview() {
  const video = node('video');
  video.controls = true;
  video.playsInline = true;
  video.preload = 'metadata';
  video.dataset.retries = '0';
  let previewTime = 0;
  const showFrame = () => {
    previewTime = 0;
    video.dataset.retries = '0';
    if (video.paused && video.currentTime < 0.01 && Number.isFinite(video.duration) && video.duration > 0) {
      previewTime = Math.min(0.04, video.duration / 50);
      video.currentTime = previewTime;
    }
  };
  video.addEventListener('loadedmetadata', showFrame);
  video.addEventListener('loadeddata', showFrame);
  video.addEventListener('error', () => {
    const tries = Number(video.dataset.retries || 0);
    const source = video.dataset.source;
    if (source && tries < 3) {
      video.dataset.retries = String(tries + 1);
      setTimeout(() => { video.src = source; video.load(); }, 1500 * (tries + 1));
    }
  });
  video.addEventListener('play', () => {
    if (previewTime && Math.abs(video.currentTime - previewTime) < 0.1) video.currentTime = 0;
    previewTime = 0;
  });
  return video;
}
function renderVideoPreview(card, job) {
  const count = job.videos.length;
  const index = Math.max(previewVideoIndex(job), 0);
  card.videoIndex = index;
  const stage = card.querySelector('.preview-stage');
  stage.style.setProperty('--video-ratio', (job.aspect_ratio || '9:16').replace(':', '/'));
  let notice = card.querySelector('.video-notice');
  if (count && (job.status === 'error' || job.draft)) {
    if (!notice) {
      notice = node('div', null, 'video-notice');
      const indicator = node('button', '!', 'video-notice-icon');
      indicator.type = 'button';
      indicator.setAttribute('aria-label', 'Xem chi tiết trạng thái video');
      const detail = node('p', null, 'video-notice-detail');
      detail.id = `video-notice-${card.classList.contains('history-card') ? 'history' : 'preview'}-${job.id}`;
      detail.setAttribute('role', 'tooltip');
      indicator.setAttribute('aria-describedby', detail.id);
      indicator.addEventListener('keydown', event => {
        if (event.key === 'Escape') notice.classList.add('dismissed');
      });
      indicator.addEventListener('click', () => notice.classList.remove('dismissed'));
      notice.addEventListener('mouseenter', () => notice.classList.remove('dismissed'));
      indicator.addEventListener('focus', () => notice.classList.remove('dismissed'));
      notice.append(indicator, detail);
      stage.after(notice);
    }
    const message = videoNotice(job);
    notice.querySelector('.video-notice-detail').textContent = message;
    notice.dataset.error = String(job.status === 'error');
  } else {
    notice?.remove();
  }
  let video = stage.querySelector('video');
  if (count) {
    if (!video) {
      video = createVideoPreview();
      stage.append(video);
    }
    const source = videoUrl(job, index);
    if (video.dataset.source !== source || !video.getAttribute('src')) {
      video.pause();
      video.dataset.source = source;
      video.src = source;
      video.load();
    }
  } else if (video) {
    video.pause();
    video.remove();
  }
  if (card.classList.contains('history-card')) {
    if (!job.videos.length) {
      const link = card.querySelector('.primary-link');
      if (link) link.hidden = true;
      return;
    }
    const link = card.querySelector('.primary-link');
    link.hidden = false;
    link.href = videoUrl(job, index) + '&download=1';
    const seconds = videoDurationText(job, index);
    link.title = seconds ? `Tải video · ${seconds}` : 'Tải video';
    link.setAttribute('aria-label', link.title);
    return;
  }
}

function renderPromptResult(card, job) {
  // Prompt-only check jobs show Muse's prompt (or full reply) instead of a video.
  let box = card.querySelector('.prompt-result');
  if (!(job.prompt_only && job.status === 'done')) { box?.remove(); return; }
  if (!box) {
    box = node('details', null, 'prompt-result'); box.open = true;
    const area = node('textarea'); area.readOnly = true; area.rows = 16;
    area.setAttribute('aria-label', 'Prompt Muse đã tạo');
    box.append(node('summary', job.simple_prompt ? 'Prompt Muse đã tạo' : 'Toàn bộ trả lời của Muse'), area);
    card.querySelector('.preview-stage').after(box);
  }
  const area = box.querySelector('textarea');
  const value = job.simple_prompt || job.text || '';
  if (area.value !== value) area.value = value;
}

$('prompt-form').addEventListener('submit', async event => {
  event.preventDefault();
  const button = $('prompt-submit');
  if (button.disabled) return;
  const instructions = $('prompt-instructions').value.trim(), draft = $('prompt-draft').value.trim();
  if (!instructions || !draft) { notice('prompt-status', 'Nhập hướng dẫn và prompt sơ sài.', true); return; }
  button.disabled = true; button.setAttribute('aria-busy', 'true');
  $('prompt-result').setAttribute('aria-busy', 'true');
  notice('prompt-status', 'Muse đang viết prompt…');
  try {
    const data = await api('/api/prompts', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({instructions, draft})});
    $('prompt-result').value = data.prompt;
    $('prompt-copy').disabled = !data.prompt;
    notice('prompt-status', 'Đã tạo prompt.');
  } catch (error) { notice('prompt-status', error.message, true); }
  finally {
    button.disabled = false; button.setAttribute('aria-busy', 'false');
    $('prompt-result').setAttribute('aria-busy', 'false');
  }
});
$('prompt-copy').addEventListener('click', async () => {
  try { await navigator.clipboard.writeText($('prompt-result').value); notice('prompt-status', 'Đã sao chép prompt.'); }
  catch { notice('prompt-status', 'Không sao chép được; chọn nội dung và sao chép thủ công.', true); }
});

let imageReferenceFiles = [];
let imageReferenceUrls = [];
function renderImageReferences() {
  imageReferenceUrls.forEach(url => URL.revokeObjectURL(url));
  imageReferenceUrls = [];
  $('image-reference-previews').replaceChildren();
  $('image-references-count').textContent = imageReferenceFiles.length ? `${imageReferenceFiles.length}/10 ảnh đã chọn` : 'Chưa chọn ảnh';
  $('image-references').closest('.workflow-upload').dataset.selected = String(imageReferenceFiles.length > 0);
  $('clear-image-references').hidden = !imageReferenceFiles.length;
  const keepShape = $('image-keep-shape');
  if (keepShape) {
    keepShape.disabled = !imageReferenceFiles.length;
    if (!imageReferenceFiles.length) keepShape.checked = false;
  }
  imageReferenceFiles.forEach((file, index) => {
    const item = node('div', null, 'ref-thumb-item');
    const img = node('img');
    img.src = URL.createObjectURL(file);
    img.alt = file.name;
    imageReferenceUrls.push(img.src);
    const name = node('span', file.name, 'ref-thumb-name');
    name.title = file.name;
    const remove = node('button', '×', 'ref-thumb-remove');
    remove.type = 'button';
    remove.setAttribute('aria-label', `Xóa ảnh ${file.name}`);
    remove.addEventListener('click', () => {
      imageReferenceFiles.splice(index, 1);
      renderImageReferences();
    });
    item.append(img, name, remove);
    $('image-reference-previews').append(item);
  });
}
function addImageReferences(files) {
  const errors = [];
  for (const file of files) {
    if (!/^image\/(png|jpeg|webp)$/.test(file.type) || !/\.(png|jpe?g|webp)$/i.test(file.name)) {
      errors.push(`"${file.name}": chỉ nhận PNG, JPEG hoặc WebP.`);
      continue;
    }
    if (!file.size || file.size > 20 * 1024 * 1024) {
      errors.push(`"${file.name}" rỗng hoặc vượt giới hạn 20 MiB.`);
      continue;
    }
    if (imageReferenceFiles.some(f => f.name === file.name && f.size === file.size && f.lastModified === file.lastModified)) continue;
    if (imageReferenceFiles.length >= 10) {
      errors.push('Chỉ được đính kèm tối đa 10 ảnh tham chiếu.');
      break;
    }
    if (imageReferenceFiles.reduce((sum, f) => sum + f.size, 0) + file.size > 80 * 1024 * 1024) {
      errors.push('Tổng ảnh vượt giới hạn 80 MiB.');
      continue;
    }
    imageReferenceFiles.push(file);
  }
  renderImageReferences();
  notice('image-status', errors.length ? errors.join(' ') : `Đã chọn ${imageReferenceFiles.length}/10 ảnh tham chiếu.`, errors.length > 0);
}
$('image-references').addEventListener('change', () => {
  addImageReferences($('image-references').files);
  $('image-references').value = '';
});
$('clear-image-references').addEventListener('click', () => {
  imageReferenceFiles = [];
  renderImageReferences();
});
$('image-form').addEventListener('paste', event => {
  const files = Array.from(event.clipboardData?.items || [])
    .filter(item => item.kind === 'file').map(item => item.getAsFile()).filter(Boolean);
  if (!files.length) return;
  event.preventDefault();
  addImageReferences(files);
});
renderImageReferences();

// Appended when "Giữ nguyên hình dáng và kích thước vật thể" is ticked: it locks the
// object's identity and geometry while leaving scene, background and lighting free.
const KEEP_SHAPE_PROMPT = '\n\nSHAPE AND SCALE LOCK: reproduce the object from the reference images exactly as it is. '
  + 'Preserve its silhouette, outline and contours, its proportions and aspect ratio between every part, '
  + 'its real-world size and scale relative to its own parts, and the number, position and orientation of all '
  + 'components, seams, buttons, ports, hoses, cables, logos, labels and printed text. '
  + 'Do not stretch, squash, bend, taper, slim, fatten, round off, simplify, restyle, redesign or re-model any part. '
  + 'Do not add, remove, resize, move or merge any component or accessory. Keep the same model and variant: '
  + 'this must be recognisable as the identical physical object, not a similar one. '
  + 'Only the background, camera framing, lighting and shadows may change; the object geometry must not.';
// Video variant of the lock: the object must also hold its geometry across frames.
const KEEP_SHAPE_VIDEO_PROMPT = '\n\nSHAPE AND SCALE LOCK: keep the object from the reference images exactly as it is in every frame. '
  + 'Preserve its silhouette, outline and contours, its proportions and aspect ratio between every part, its real-world size '
  + 'and scale relative to its own parts, and the number, position and orientation of all components, seams, buttons, ports, '
  + 'hoses, cables, logos, labels and printed text. Do not stretch, squash, bend, taper, slim, fatten, round off, simplify, '
  + 'restyle, redesign, morph or re-model any part, and do not let its shape or size drift, warp or rescale between frames. '
  + 'Do not add, remove, resize, move or merge any component or accessory. Keep the same model and variant for the whole clip: '
  + 'it must stay recognisable as the identical physical object from the first frame to the last. '
  + 'Camera movement, framing, background, lighting and shadows may change; the object geometry must not.';
// The "Sửa ảnh" tab talks to the external editor through our own proxy. It is
// admin-only and deliberately separate from the Muse pipeline (no ratio, count
// or credits), so it lives in its own workspace rather than inside Tạo ảnh.
if ($('image-edit-form')) {
  let editPreviewUrl = null;
  const renderEditPreview = () => {
    const file = $('image-edit-source').files[0];
    $('image-edit-source-name').textContent = file ? '1/1 ảnh đã chọn' : 'Chưa chọn ảnh';
    $('image-edit-source-name').title = file?.name || '';
    $('image-edit-source-clear').hidden = !file;
    $('image-edit-source').closest('.workflow-upload').dataset.selected = String(Boolean(file));
    if (editPreviewUrl) { URL.revokeObjectURL(editPreviewUrl); editPreviewUrl = null; }
    const grid = $('image-edit-previews');
    grid.replaceChildren();
    if (!file) return;
    const item = node('div', null, 'ref-thumb-item workflow-thumb');
    const image = node('img');
    editPreviewUrl = URL.createObjectURL(file);
    image.src = editPreviewUrl; image.alt = file.name; image.title = file.name;
    const remove = node('button', '×', 'ref-thumb-remove workflow-thumb-remove');
    remove.type = 'button'; remove.title = 'Bỏ ảnh này';
    remove.setAttribute('aria-label', `Bỏ ảnh ${file.name}`);
    remove.addEventListener('click', event => {
      event.preventDefault(); event.stopPropagation();
      $('image-edit-source').value = '';
      renderEditPreview();
    });
    item.append(image, node('span', file.name, 'ref-thumb-name'), remove);
    grid.append(item);
  };
  $('image-edit-source').addEventListener('change', renderEditPreview);
  $('image-edit-source-clear').addEventListener('click', () => {
    $('image-edit-source').value = '';
    renderEditPreview();
  });
  // Pasting an image anywhere in the form fills the file input, like the Tạo ảnh
  // and quy trình forms. A screenshot arrives as a generic "image.png", so give it
  // a unique name before storing it.
  $('image-edit-form').addEventListener('paste', event => {
    const file = Array.from(event.clipboardData?.items || [])
      .filter(item => item.kind === 'file').map(item => item.getAsFile()).find(Boolean);
    if (!file || !file.type.startsWith('image/')) return;
    event.preventDefault();
    const transfer = new DataTransfer();
    transfer.items.add(file.name === 'image.png'
      ? new File([file], `paste-${Date.now()}.png`, {type: file.type}) : file);
    $('image-edit-source').files = transfer.files;
    renderEditPreview();
  });
  renderEditPreview();
  // Clamp as they type. Leaving an out-of-range number in the field makes the
  // browser block submit with its own validation bubble instead of running.
  const runsField = $('image-edit-runs');
  if (runsField) {
    runsField.addEventListener('input', () => {
      if (runsField.value === '') return;
      const runs = Math.round(Number(runsField.value));
      if (!Number.isFinite(runs)) { runsField.value = '1'; return; }
      const clamped = Math.min(10, Math.max(1, runs));
      if (String(clamped) !== runsField.value) runsField.value = String(clamped);
    });
    runsField.addEventListener('blur', () => {
      if (!runsField.value) runsField.value = '1';
    });
  }
  const editPrompt = $('image-edit-prompt');
  const updateEditCount = () => { $('image-edit-count').textContent = `${editPrompt.value.length}/1000`; };
  editPrompt.addEventListener('input', updateEditCount);
  updateEditCount();
  $('image-edit-form').addEventListener('submit', async event => {
    event.preventDefault();
    const button = $('image-edit-submit');
    if (button.disabled) return;
    const file = $('image-edit-source').files[0];
    const prompt = editPrompt.value.trim();
    if (!file) { notice('image-edit-status', 'Chọn một ảnh nguồn.', true); return; }
    if (!prompt) { notice('image-edit-status', 'Nhập yêu cầu sửa ảnh.', true); return; }
    const runs = Math.min(10, Math.max(1, Math.round(Number($('image-edit-runs')?.value) || 1)));
    button.disabled = true;
    let sent = 0;
    let failure = '';
    // Persist all requested edits locally; the server sends them one at a time.
    for (let index = 0; index < runs; index++) {
      notice('image-edit-status', `Đang thêm lượt ${index + 1}/${runs} vào hàng chờ…`);
      try {
        const body = new FormData();
        body.append('prompt', prompt);
        body.append('image', file, file.name);
        await api('/api/image-edits', {method: 'POST', body});
        sent++;
      } catch (error) { failure = error.message; break; }
    }
    // The image and the prompt stay put: clearing them left the thumbnail on screen
    // with an empty file input, so the next submit tripped the browser's own
    // "please select a file" on an image the user could still see.
    if (sent) notice('image-edit-status', failure
      ? `Đã xếp hàng ${sent}/${runs} lượt; lượt sau lỗi: ${failure}`
      : `Đã xếp hàng ${sent} lượt; xử lý lần lượt từng ảnh.`, Boolean(failure));
    else notice('image-edit-status', failure || 'Không gửi được yêu cầu.', true);
    await refreshImageEdits();
    button.disabled = false;
  });
}
if ($('image-edit-delete-all')) {
  $('image-edit-delete-all').addEventListener('click', async () => {
    const button = $('image-edit-delete-all');
    const ids = button.imageEditIds || [];
    if (!ids.length) return;
    if (!await confirmDelete(
      `Xóa ${ids.length} tác vụ sửa ảnh đã kết thúc cùng toàn bộ tệp? Không thể hoàn tác.`,
      'Xóa tất cả?')) return;
    button.disabled = true;
    notice('image-edit-delete-status', `Đang xóa 0/${ids.length}…`);
    let removed = 0;
    let failure = '';
    for (const id of ids) {
      try {
        await api(`/api/image-edits/${id}/delete`, {method: 'POST'});
        removed++;
        notice('image-edit-delete-status', `Đang xóa ${removed}/${ids.length}…`);
      } catch (error) { failure = error.message; }
    }
    notice('image-edit-delete-status', failure
      ? `Đã xóa ${removed}/${ids.length}; lỗi: ${failure}` : `Đã xóa ${removed} tác vụ.`,
      Boolean(failure));
    await refreshImageEdits();
  });
}
let imageEditSeq = 0;
async function refreshImageEdits() {
  if (!$('image-edit-results')) return;
  const seq = ++imageEditSeq;
  try {
    const data = await api('/api/image-edits');
    if (seq === imageEditSeq) renderImageEdits(data.jobs || []);
  } catch { /* the next refresh retries */ }
}
function renderImageEdits(list) {
  const grid = $('image-edit-results');
  if (!grid) return;
  const existing = new Map([...grid.children].map(card => [card.dataset.editId, card]));
  for (const job of list) {
    let card = existing.get(job.id);
    if (!card) {
      card = node('article', null, 'image-edit-card');
      card.dataset.editId = job.id;
      const head = node('div', null, 'image-edit-card-head');
      head.append(node('strong', '', 'image-edit-card-title'), node('time', '', 'image-edit-card-time'));
      card.append(head, node('p', '', 'image-edit-card-prompt'), node('p', '', 'image-edit-card-status'),
                  node('div', null, 'image-edit-pair'), node('div', null, 'image-edit-actions'));
      grid.prepend(card);
      if (!grid.closest('[hidden]') && !matchMedia('(prefers-reduced-motion: reduce)').matches) {
        card.animate([{opacity: 0, transform: 'translateY(8px)'}, {opacity: 1, transform: 'none'}],
          {duration: 350, easing: 'cubic-bezier(.22, .68, 0, 1)'});
      }
    }
    card.dataset.state = job.status;
    card.querySelector('.image-edit-card-title').textContent =
      {queued: 'Đang chờ', running: 'Đang xử lý', done: 'Hoàn tất', error: 'Lỗi'}[job.status] || job.status;
    const created = new Date(Number(job.created_at) * 1000);
    card.querySelector('.image-edit-card-time').textContent = Number.isFinite(created.getTime())
      ? created.toLocaleTimeString('vi-VN') : '';
    card.querySelector('.image-edit-card-prompt').textContent = job.prompt || '';
    card.querySelector('.image-edit-card-status').textContent = job.message || '';
    const signature = JSON.stringify([job.source, job.result, job.status]);
    if (card.editSignature !== signature) {
      const pair = card.querySelector('.image-edit-pair'); pair.replaceChildren();
      const active = ['queued', 'running'].includes(job.status);
      // Both slots always exist: the source keeps the left side and the result the
      // right, so while the service works the spinner holds the result's place and
      // the finished image lands there instead of shoving the pair sideways.
      // Thumbnails stay small; clicking one opens the shared full-size viewer.
      const zoom = (url, caption) => {
        const button = node('button', null, 'image-edit-zoom');
        button.type = 'button';
        button.title = `${caption} · bấm để xem lớn`;
        button.setAttribute('aria-label', `Xem lớn ${caption.toLowerCase()}`);
        const image = node('img'); image.src = url; image.alt = caption; image.loading = 'lazy';
        button.append(image);
        button.addEventListener('click', () => {
          const viewer = $('image-viewer');
          if (!viewer) return;
          viewer.querySelector('img').src = url;
          viewer.querySelector('img').alt = caption;
          viewer.showModal();
        });
        return button;
      };
      const left = node('figure', null, 'image-edit-slot');
      if (job.source) left.append(zoom(job.source, 'Ảnh gốc'));
      else left.append(node('div', 'Không còn ảnh nguồn', 'image-edit-missing'));
      left.append(node('figcaption', 'Ảnh gốc'));
      const arrow = node('span', '→', 'image-edit-arrow');
      arrow.setAttribute('aria-hidden', 'true');
      const right = node('figure', null, 'image-edit-slot image-edit-result');
      if (job.result) {
        right.append(zoom(job.result, 'Ảnh đã sửa'));
      } else {
        // Same loading treatment as Tạo ảnh.
        const stage = node('div', null, 'preview-stage image-edit-stage');
        const loading = node('div', null, 'loading');
        if (active) loading.setAttribute('aria-busy', 'true');
        const spinner = node('div', null, 'spinner');
        spinner.setAttribute('aria-hidden', 'true');
        loading.append(spinner, node('p', job.message || '', 'stage-message'));
        stage.append(loading);
        right.append(stage);
      }
      right.append(node('figcaption', job.result ? 'Ảnh đã sửa' : active ? 'Đang sửa…' : 'Chưa có ảnh'));
      pair.append(left, arrow, right);
      const actions = card.querySelector('.image-edit-actions'); actions.replaceChildren();
      if (job.result) {
        const link = node('a', 'Tải ảnh', 'secondary-button');
        link.href = job.result + '?download=1'; link.download = `edit-${job.id}.png`;
        actions.append(link);
      }
      if (['done', 'error'].includes(job.status)) {
        const remove = node('button', 'Xóa', 'secondary-button danger-btn'); remove.type = 'button';
        remove.addEventListener('click', async () => {
          if (!await confirmDelete('Xóa tác vụ sửa ảnh này cùng tệp? Không thể hoàn tác.', 'Xóa?')) return;
          remove.disabled = true;
          try { await api(`/api/image-edits/${job.id}/delete`, {method: 'POST'}); await refreshImageEdits(); }
          catch (error) { remove.disabled = false; notice('image-edit-status', error.message, true); }
        });
        actions.append(remove);
      }
      card.editSignature = signature;
    }
    existing.delete(job.id);
  }
  for (const card of existing.values()) card.remove();
  $('image-edit-empty').hidden = grid.children.length > 0;
  const removable = list.filter(job => ['done', 'error'].includes(job.status));
  const deleteAll = $('image-edit-delete-all');
  if (deleteAll) {
    deleteAll.disabled = !removable.length;
    deleteAll.textContent = removable.length ? `Xóa tất cả (${removable.length})` : 'Xóa tất cả';
    deleteAll.imageEditIds = removable.map(job => job.id);
  }
  if (list.some(job => ['queued', 'running'].includes(job.status))) {
    clearTimeout(renderImageEdits.timer);
    renderImageEdits.timer = setTimeout(refreshImageEdits, 3000);
  }
}
$('image-count').value = '4';
$('image-count-value').textContent = '4 ảnh';
$('image-count').addEventListener('input', () => {
  $('image-count-value').textContent = `${$('image-count').value} ảnh`;
});
$('image-form').addEventListener('submit', async event => {
  event.preventDefault();
  const button = $('image-submit');
  if (button.disabled) return;
  const count = Number($('image-count').value);
  const prompt = $('image-prompt').value.trim();
  if (!prompt || !Number.isInteger(count) || count < 1 || count > 4) {
    notice('image-status', 'Nhập mô tả và số lượng từ 1 đến 4 ảnh.', true); return;
  }
  button.disabled = true;
  button.setAttribute('aria-busy', 'true');
  const cooldown = new Promise(resolve => setTimeout(resolve, 2000));
  try {
    const body = new FormData();
    body.append('media_kind', 'image'); body.append('mode', '2');
    body.append('prompt', $('image-keep-shape').checked ? prompt + KEEP_SHAPE_PROMPT : prompt);
    body.append('count', String(count));
    body.append('aspect_ratio', $('image-ratio').value);
    for (const file of imageReferenceFiles) body.append('images', file, file.name);
    const result = await api('/api/generate', {method: 'POST', headers: {'X-Request-ID': crypto.randomUUID()}, body});
    watchIds.push(...result.ids);
    notice('image-status', `Đã xếp lịch ${count} ảnh; Muse sẽ phân tích và tạo prompt.`);
    await pollOnce();
  } catch (error) { notice('image-status', error.message + ' Kiểm tra danh sách trước khi gửi lại.', true); }
  finally { await cooldown; button.disabled = false; button.setAttribute('aria-busy', 'false'); }
});
let workflowRulesLoaded = false, workflowRulesLoading = false;
async function loadWorkflowRules() {
  if (workflowRulesLoaded || workflowRulesLoading) return;
  workflowRulesLoading = true;
  notice('workflow-rules-status', 'Đang tải quy tắc…');
  try {
    const rules = await api('/api/workflows/rules');
    $('workflow-image-rules').value = rules.image;
    $('workflow-video-rules').value = rules.video;
    $('workflow-image-rules').disabled = false;
    $('workflow-video-rules').disabled = false;
    $('workflow-rules-save').disabled = false;
    workflowRulesLoaded = true;
    notice('workflow-rules-status', 'Quy tắc đã lưu tự áp dụng khi chạy quy trình mới.');
  } catch (error) {
    notice('workflow-rules-status', `${error.message} Mở lại tab Quy tắc để thử lại.`, true);
  } finally { workflowRulesLoading = false; }
}
$('workflow-rules-form').addEventListener('submit', async event => {
  event.preventDefault();
  const button = $('workflow-rules-save');
  if (button.disabled) return;
  const inputs = [$('workflow-image-rules'), $('workflow-video-rules')];
  button.disabled = true; inputs.forEach(input => { input.disabled = true; });
  notice('workflow-rules-status', 'Đang lưu quy tắc…');
  try {
    const rules = await api('/api/workflows/rules', {method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({image: inputs[0].value, video: inputs[1].value})});
    inputs[0].value = rules.image; inputs[1].value = rules.video;
    notice('workflow-rules-status', 'Đã lưu. Quy trình mới sẽ gửi kèm quy tắc này.');
    showToast('Đã lưu quy tắc.');
  } catch (error) {
    notice('workflow-rules-status', `Chưa lưu được quy tắc: ${error.message}`, true);
  } finally { button.disabled = false; inputs.forEach(input => { input.disabled = false; }); }
});
let workflowMultiPrompt = false;
function updateWorkflowOptions() {
  const count = Number($('workflow-count').value);
  const branches = $('workflow-branches').querySelectorAll('.workflow-branch');
  const total = count * branches.length;
  $('workflow-cost').textContent = !Number.isInteger(count) || count < 1 || count > 50
    ? 'Chọn số video mỗi nhánh từ 1 đến 50.'
    : total > 50 ? `Tổng ${total} video vượt giới hạn 50 video.`
    : `Giữ tối đa ${total + 1} lượt: 1 ảnh và ${total} video (${branches.length} nhánh × ${count}). Lượt chưa gửi được hoàn.`;
  $('workflow-add-branch').disabled = !workflowMultiPrompt || branches.length >= 10;
  const needsAnalysis = Number($('workflow-duration').value) > 10;
  if (needsAnalysis) $('workflow-analysis').checked = true;
  $('workflow-analysis').disabled = needsAnalysis;
}
$('workflow-count').addEventListener('input', updateWorkflowOptions);
$('workflow-duration').addEventListener('input', updateWorkflowOptions);
function labelWorkflowBranches() {
  $('workflow-branches').querySelectorAll('.workflow-branch').forEach((branch, index) => {
    branch.querySelector('label').textContent = `B2 · Prompt video ${index + 1}`;
    const remove = branch.querySelector('.workflow-branch-remove');
    if (remove) remove.setAttribute('aria-label', `Xóa nhánh video ${index + 1}`);
  });
  updateWorkflowOptions();
}
function addWorkflowBranch(prompt = '') {
  const branches = $('workflow-branches');
  const branch = node('div', null, 'workflow-branch');
  const head = node('div', null, 'workflow-branch-head');
  const label = node('label');
  const remove = node('button', 'Xóa', 'workflow-branch-remove');
  const input = node('textarea', null, 'workflow-video-prompt');
  input.id = `workflow-video-prompt-${crypto.randomUUID()}`;
  input.rows = 5; input.maxLength = 12000; input.required = true;
  input.placeholder = $('workflow-video-prompt').placeholder;
  label.htmlFor = input.id;
  input.value = prompt;
  remove.type = 'button';
  remove.addEventListener('click', () => { branch.remove(); labelWorkflowBranches(); $('workflow-add-branch').focus(); });
  head.append(label, remove); branch.append(head, input); branches.append(branch);
  labelWorkflowBranches();
  return input;
}
$('workflow-add-branch').addEventListener('click', () => {
  if (!workflowMultiPrompt || $('workflow-branches').children.length >= 10) return;
  addWorkflowBranch().focus();
});
updateWorkflowOptions();
const workflowImagesError = 'Chọn 1–10 ảnh PNG, JPEG hoặc WebP; tối đa 20 MiB/ảnh và 80 MiB tổng.';
function validWorkflowImages(files) {
  return files.length > 0 && files.length <= 10 && !files.some(file => !/^image\/(png|jpeg|webp)$/.test(file.type)
    || !/\.(png|jpe?g|webp)$/i.test(file.name) || !file.size || file.size > 20 * 1024 * 1024)
    && files.reduce((sum, file) => sum + file.size, 0) <= 80 * 1024 * 1024;
}
let workflowPreviewUrls = [];
function setWorkflowImages(files) {
  const transfer = new DataTransfer();
  files.forEach(file => transfer.items.add(file));
  $('workflow-images').files = transfer.files;
  updateWorkflowImages();
}
function updateWorkflowImages() {
  const files = [...$('workflow-images').files];
  $('workflow-images-selection').textContent = files.length ? `${files.length}/10 ảnh đã chọn` : 'Chưa chọn ảnh';
  $('workflow-images-clear').hidden = !files.length;
  $('workflow-images').closest('.workflow-upload').dataset.selected = String(files.length > 0);
  // Real <img> elements, so the browser's own right-click "Copy image" works.
  workflowPreviewUrls.forEach(url => URL.revokeObjectURL(url));
  workflowPreviewUrls = [];
  const grid = $('workflow-image-previews');
  if (!grid) return;
  grid.replaceChildren();
  files.forEach((file, index) => {
    const item = node('div', null, 'ref-thumb-item workflow-thumb');
    const image = node('img');
    image.src = URL.createObjectURL(file);
    image.alt = file.name;
    image.title = `${file.name} · ${Math.round(file.size / 1024)} KB`;
    workflowPreviewUrls.push(image.src);
    const name = node('span', file.name, 'ref-thumb-name');
    name.title = file.name;
    const remove = node('button', '×', 'ref-thumb-remove workflow-thumb-remove');
    remove.type = 'button';
    remove.setAttribute('aria-label', `Bỏ ảnh ${file.name}`);
    remove.title = 'Bỏ ảnh này';
    remove.addEventListener('click', event => {
      event.preventDefault();
      event.stopPropagation();
      const kept = [...$('workflow-images').files].filter((_, at) => at !== index);
      setWorkflowImages(kept);
      const invalid = kept.length > 0 && !validWorkflowImages(kept);
      notice('workflow-status', invalid ? workflowImagesError : '', invalid);
    });
    item.append(image, name, remove);
    grid.append(item);
  });
}
$('workflow-images-clear').addEventListener('click', () => { setWorkflowImages([]); notice('workflow-status', ''); });
$('workflow-images').addEventListener('change', () => {
  updateWorkflowImages();
  const files = [...$('workflow-images').files];
  const invalid = files.length > 0 && !validWorkflowImages(files);
  notice('workflow-status', invalid ? workflowImagesError : '', invalid);
});
updateWorkflowImages();
$('workflow-form').addEventListener('paste', event => {
  const pasted = Array.from(event.clipboardData?.items || [])
    .filter(item => item.kind === 'file').map(item => item.getAsFile()).filter(Boolean);
  if (!pasted.length) return;
  event.preventDefault();
  const input = $('workflow-images');
  const files = [...input.files, ...pasted];
  if (!validWorkflowImages(files)) { notice('workflow-status', workflowImagesError, true); return; }
  const transfer = new DataTransfer();
  files.forEach(file => transfer.items.add(file));
  input.files = transfer.files;
  updateWorkflowImages();
  notice('workflow-status', `Đã chọn ${files.length}/10 ảnh sản phẩm.`);
});
let workflowRequest = null;
const watchedWorkflows = new Set();
$('workflow-form').addEventListener('submit', async event => {
  event.preventDefault();
  const button = $('workflow-submit');
  if (button.disabled) return;
  const files = [...$('workflow-images').files];
  if (!validWorkflowImages(files)) {
    notice('workflow-status', workflowImagesError, true); return;
  }
  const prompts = [...$('workflow-branches').querySelectorAll('.workflow-video-prompt')].map(input => input.value.trim());
  if (!$('workflow-image-prompt').value.trim() || !prompts.length || prompts.some(prompt => !prompt)) {
    notice('workflow-status', 'Nhập prompt cho bước tạo ảnh và từng nhánh video.', true); return;
  }
  const count = Number($('workflow-count').value);
  if (!Number.isInteger(count) || count < 1 || count * prompts.length > 50) {
    notice('workflow-status', 'Tổng số video của các nhánh phải từ 1 đến 50.', true); return;
  }
  if (workflowRequest && !await confirmDialog('Yêu cầu trước có thể đã được nhận. Gửi lại cùng mã và dữ liệu ban đầu để tránh tạo trùng; thay đổi trên form chưa được áp dụng.',
      {title: 'Kiểm tra yêu cầu trước', ok: 'Gửi lại', cancel: 'Đóng'})) return;
  if ((workflowRequest ? workflowRequest.body.getAll('video_prompt').length : prompts.length) > 1 && !workflowMultiPrompt) {
    notice('workflow-status', 'Server chưa hỗ trợ nhiều nhánh. Cần cập nhật server trước khi gửi.', true); return;
  }
  button.disabled = true;
  if (!workflowRequest) {
    const body = new FormData();
    body.append('image_prompt', $('workflow-image-prompt').value.trim());
    for (const prompt of prompts) body.append('video_prompt', prompt);
    body.append('count', $('workflow-count').value);
    body.append('duration', $('workflow-duration').value);
    body.append('aspect_ratio', $('workflow-ratio').value);
    body.append('analysis', $('workflow-analysis').checked ? '1' : '0');
    for (const file of files) body.append('images', file, file.name);
    workflowRequest = {body, key: crypto.randomUUID()};
  }
  notice('workflow-status', 'Đang gửi quy trình…');
  try {
    const result = await api('/api/workflows', {method: 'POST', headers: {'X-Request-ID': workflowRequest.key}, body: workflowRequest.body});
    watchedWorkflows.add(result.id);
    workflowRequest = null;
    notice('workflow-status', 'Đã nhận quy trình. B2 sẽ tự chạy khi B1 hoàn tất.');
    pollOnce().catch(() => notice('workflow-status', 'Đã nhận quy trình; chưa cập nhật được kết quả. Trang sẽ tự thử lại.', true));
  } catch (error) {
    if (error.status && error.status < 500 && (error.status !== 409 || !/đã được nhận hoặc gián đoạn/.test(error.message))) workflowRequest = null;
    notice('workflow-status', error.message + ' Kiểm tra kết quả trước khi gửi lại.', true);
  } finally { button.disabled = false; }
});
function centerWorkflowTrees() {
  document.querySelectorAll('.workflow-steps').forEach(steps => steps.fitWorkflow?.());
}
function workflowResultGroups(root) {
  if (root.workflow_recovered) return root.workflow.recovered_groups.map(([index, ids]) => ({index, ids}));
  const {video_ids: ids = [], video_branches: branches, branch_source: source} = root.workflow;
  if (!Array.isArray(branches) || !['exact', 'inferred'].includes(source)
      || JSON.stringify(branches.flat()) !== JSON.stringify(ids)) return ids.length ? [{index: null, ids}] : [];
  return branches.map((group, index) => ({index: index + 1, ids: group}));
}
let workflowReuseLoading = false;
async function recreateWorkflow(workflowId, button) {
  const submit = $('workflow-submit');
  if (workflowReuseLoading || submit.disabled) return;
  const root = lastJobs.find(job => job.id === workflowId);
  if (!root?.workflow) { notifyCenter('Không tìm thấy dữ liệu quy trình gốc.'); return; }
  const groups = workflowResultGroups(root);
  if (!groups.length || groups.some(group => group.index == null)) {
    notifyCenter('Không xác định được các nhánh prompt để tạo lại quy trình.'); return;
  }
  workflowReuseLoading = true;
  try {
    if (workflowRequest && !await confirmDialog('Yêu cầu trước có thể đã được nhận. Mở bản sao sẽ bỏ mã gửi lại trên form và tạo một quy trình riêng khi bấm Chạy quy trình.',
      {title: 'Mở bản sao quy trình?', ok: 'Mở bản sao', cancel: 'Giữ lại'})) return;
    if (submit.disabled) return;
    button.disabled = true; button.textContent = 'Đang mở…';
    submit.disabled = true; $('workflow-form').inert = true;
    selectTab($('workflow-tab'));
    selectWorkflowTab($('workflow-active-tab'));
    notice('workflow-status', 'Đang mở bản sao để chỉnh sửa; chưa chạy quy trình.');
    const refs = await Promise.allSettled((root.refs || []).map(async (_, index) => {
      const response = await fetch(`/api/jobs/${root.id}/refs/${index}`, {signal: AbortSignal.timeout(20000)});
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const blob = await response.blob();
      const extension = {'image/png': 'png', 'image/jpeg': 'jpg', 'image/webp': 'webp'}[blob.type] || 'png';
      return new File([blob], root.ref_names?.[index] || `san-pham-${index + 1}.${extension}`, {type: blob.type});
    }));
    const files = refs.filter(result => result.status === 'fulfilled').map(result => result.value);
    const byId = new Map(lastJobs.map(job => [job.id, job]));
    const videos = groups.map(group => group.ids.map(id => byId.get(id)).find(job => job?.requirements));
    const options = videos.find(Boolean) || root;
    workflowRequest = null;
    $('workflow-image-prompt').value = root.requirements || '';
    [...$('workflow-branches').children].slice(1).forEach(branch => branch.remove());
    $('workflow-video-prompt').value = videos[0]?.requirements || '';
    videos.slice(1).forEach(job => addWorkflowBranch(job?.requirements || ''));
    $('workflow-count').value = groups[0].ids.length;
    $('workflow-duration').value = options.duration || 10;
    $('workflow-ratio').value = options.aspect_ratio || '9:16';
    $('workflow-analysis').checked = Boolean(options.analysis);
    setWorkflowImages(validWorkflowImages(files) ? files : []);
    labelWorkflowBranches();
    const notes = [`Đã sao chép quy trình ${workflowId.slice(0, 6)}. Sửa prompt hoặc thay ảnh rồi bấm Chạy quy trình để tạo lịch sử mới; quy trình cũ giữ nguyên.`];
    if (!files.length || files.length !== refs.length || !validWorkflowImages(files)) notes.push('Một số ảnh cũ không còn tải được; chọn lại ảnh sản phẩm.');
    if (!root.requirements || videos.some(job => !job?.requirements)) notes.push('Thiếu prompt gốc; bổ sung các ô còn trống.');
    if (root.workflow.branch_source === 'inferred') notes.push('Nhánh được suy luận từ lịch sử cũ; kiểm tra số nhánh và số video.');
    notice('workflow-status', notes.join(' '));
    $('workflow-form').inert = false;
    $('workflow-form').scrollIntoView({block: 'start'});
    $('workflow-image-prompt').focus({preventScroll: true});
  } catch (error) {
    notifyCenter(error.message, 'Không mở được bản sao quy trình');
  } finally {
    if ($('workflow-form').inert) $('workflow-form').inert = false;
    if (button.disabled) { submit.disabled = false; button.disabled = false; button.textContent = 'Tạo lại quy trình'; }
    workflowReuseLoading = false;
  }
}
const workflowSelections = new Map();
const workflowShuffleTasks = new Map();
function workflowShuffleControls(card) {
  const workflowId = card.dataset.workflowId;
  const shuffle = node('div', null, 'workflow-shuffle');
  const button = node('button', 'Xào video', 'secondary-button workflow-shuffle-open'); button.type = 'button';
  button.setAttribute('aria-expanded', 'false');
  const details = node('div', null, 'workflow-shuffle-details'); details.hidden = true;
  const summary = node('p', '', 'field-note workflow-shuffle-summary'); summary.setAttribute('role', 'status');
  const create = node('button', 'Tạo tất cả', 'secondary-button workflow-shuffle-create'); create.type = 'button'; create.disabled = true;
  const cancel = node('button', 'Hủy xào', 'secondary-button workflow-shuffle-cancel'); cancel.type = 'button'; cancel.hidden = true;
  const download = node('button', 'Tải ZIP tất cả', 'secondary-button workflow-shuffle-download'); download.type = 'button'; download.hidden = true;
  const results = node('section', null, 'workflow-shuffle-results'); results.hidden = true;
  const resultTitle = node('h3');
  const resultSelection = node('span', '', 'workflow-selection-summary'); resultSelection.setAttribute('role', 'status');
  const downloadSelected = node('button', 'Tải đã chọn', 'secondary-button workflow-shuffle-download-selected');
  downloadSelected.type = 'button'; downloadSelected.disabled = true;
  const resultToolbar = node('div', null, 'workflow-selection'); resultToolbar.append(resultSelection, downloadSelected);
  const gallery = node('div', null, 'workflow-shuffle-gallery');
  const playerBox = node('div', null, 'workflow-shuffle-player');
  const player = node('video'); player.controls = true; player.playsInline = true; player.preload = 'metadata';
  const playerTitle = node('p', '', 'field-note');
  playerBox.append(player, playerTitle);
  const resultList = node('ul', null, 'workflow-shuffle-list');
  gallery.append(playerBox, resultList);
  results.append(resultTitle, node('p', 'Xem trước hoặc chọn tối đa 100 video để tải. Kết quả giữ trong 1 giờ.', 'field-note'), resultToolbar, gallery);
  const selectedResults = new Set();
  const audioOptions = node('fieldset', null, 'workflow-shuffle-audio');
  const audioNote = node('p', 'Đang tải âm thanh…', 'field-note'); audioNote.setAttribute('role', 'status');
  const audioRefresh = node('button', 'Làm mới âm thanh', 'secondary-button'); audioRefresh.type = 'button';
  const audioList = node('div', null, 'workflow-shuffle-audio-list');
  audioOptions.append(node('legend', 'Chọn âm thanh đã tạo (tùy chọn)'),
    node('p', 'Không chọn: giữ tiếng gốc. Chọn nhiều: dùng lần lượt, lặp lại cho các video. Thay tiếng gốc; âm thanh dài thì cắt, ngắn thì để im lặng phần còn lại.', 'field-note'),
    audioRefresh, audioNote, audioList);
  const audioIds = new Set();
  let resultsTaskId = null;
  let preview = null, taskId = null, timer = null, closed = false, busy = false, previewSeq = 0;
  const base = `/api/workflows/${workflowId}/shuffle`;
  const chosenKeys = () => [...(workflowSelections.get(workflowId) || [])];
  const previewQuery = () => {
    const keys = chosenKeys();
    if (!keys.length) return base;
    const query = new URLSearchParams();
    keys.forEach(key => query.append('video', key));
    return `${base}?${query}`;
  };
  const shuffleApi = (url, options = {}) => api(url, {...options, signal: options.signal || AbortSignal.timeout(20000)});
  const updateAudioNote = () => {
    audioNote.textContent = audioList.children.length
      ? `Đã chọn ${audioIds.size}/${audioList.children.length} âm thanh.` : 'Chưa có âm thanh hoàn tất. Tạo âm thanh ở tab Audio rồi làm mới.';
  };
  const loadAudio = async () => {
    audioRefresh.disabled = true;
    audioNote.textContent = 'Đang tải âm thanh…';
    try {
      const data = await shuffleApi('/api/audio/jobs');
      const jobs = (data.jobs || []).filter(job => job.status === 'done' && job.audio);
      const available = new Set(jobs.map(job => job.id));
      for (const id of audioIds) if (!available.has(id)) audioIds.delete(id);
      audioList.querySelectorAll('audio').forEach(audio => audio.pause());
      audioList.replaceChildren();
      jobs.forEach(job => {
        const row = node('div', null, 'workflow-shuffle-audio-item');
        const label = node('label', null, 'video-select');
        const input = node('input'); input.type = 'checkbox'; input.checked = audioIds.has(job.id);
        const name = `${job.voice_name || 'Audio'} · ${(job.text || '').slice(0, 100)}`;
        input.setAttribute('aria-label', `Chọn âm thanh ${name}`);
        input.addEventListener('change', () => {
          if (input.checked) audioIds.add(job.id); else audioIds.delete(job.id);
          updateAudioNote();
        });
        label.append(input, node('span', name));
        const audio = node('audio'); audio.controls = true; audio.preload = 'none'; audio.src = job.audio;
        audio.setAttribute('aria-label', `Nghe ${name}`);
        row.append(label, audio); audioList.append(row);
      });
      updateAudioNote();
    } catch (error) {
      audioNote.textContent = `Không tải được danh sách âm thanh: ${error.message}`;
    } finally { audioRefresh.disabled = false; }
  };
  audioRefresh.addEventListener('click', loadAudio);
  const expandCard = () => {
    const content = card.querySelector('.workflow-run-content');
    const toggle = card.querySelector('.workflow-toggle');
    if (content?.hidden) {
      content.hidden = false;
      toggle?.setAttribute('aria-expanded', 'true');
      requestAnimationFrame(centerWorkflowTrees);
    }
  };
  const showPreview = data => {
    preview = data;
    const counts = data.counts.map((count, index) => `Prompt ${index + 1}: ${count}`).join(' · ');
    const notes = [];
    if (data.selected) notes.push('Chỉ dùng video đã chọn.');
    else notes.push('Chưa chọn thì dùng tất cả video sẵn có.');
    if (data.pending) notes.push('Quy trình còn chạy; số video có thể tăng.');
    if (data.source === 'inferred') notes.push('Nhánh được suy luận; prompt trùng có thể bị gộp.');
    if (!data.total) notes.push('Mỗi nhánh cần ít nhất một video.');
    else if (data.total > data.limit) notes.push(`Vượt giới hạn ${data.limit} tổ hợp; không tạo một phần.`);
    summary.textContent = [`${counts} — ${data.total} tổ hợp.`, ...notes].join(' ');
    create.disabled = busy || !data.total || data.total > data.limit || !cancel.hidden;
    create.title = create.disabled ? (busy || !cancel.hidden ? 'Đang xào video…' : summary.textContent) : 'Tạo ZIP tất cả tổ hợp';
  };
  const updateResultSelection = () => {
    resultSelection.textContent = `Đã chọn ${selectedResults.size}/${resultList.children.length} video`;
    downloadSelected.disabled = !selectedResults.size;
    downloadSelected.textContent = selectedResults.size ? `Tải đã chọn (${selectedResults.size})` : 'Tải đã chọn';
  };
  const showResults = task => {
    if (task?.status !== 'done') {
      if (resultsTaskId) { player.pause(); player.removeAttribute('src'); player.load(); }
      results.hidden = true; resultsTaskId = null;
      selectedResults.clear(); resultList.replaceChildren(); updateResultSelection();
      return;
    }
    if (resultsTaskId === task.id) return;
    resultsTaskId = task.id;
    selectedResults.clear(); resultList.replaceChildren();
    const videos = task.videos || [];
    resultTitle.textContent = `Video đã xào (${videos.length})`;
    resultList.setAttribute('aria-label', 'Danh sách video đã xào');
    const showVideo = (item, button) => {
      player.pause(); player.src = item.url;
      playerTitle.textContent = item.name;
      player.setAttribute('aria-label', `Xem ${item.name}`);
      resultList.querySelector('[aria-pressed="true"]')?.setAttribute('aria-pressed', 'false');
      button.setAttribute('aria-pressed', 'true');
    };
    videos.forEach((item, index) => {
      const row = node('li', null, 'workflow-shuffle-item');
      const label = node('label', null, 'video-select');
      const input = node('input'); input.type = 'checkbox';
      input.setAttribute('aria-label', `Chọn ${item.name}`);
      input.addEventListener('change', () => {
        if (input.checked && selectedResults.size >= 100) {
          input.checked = false; notifyCenter('Mỗi lượt chọn tối đa 100 video.', 'Không chọn thêm'); return;
        }
        if (input.checked) selectedResults.add(item.index); else selectedResults.delete(item.index);
        updateResultSelection();
      });
      label.append(input, node('span', 'Chọn'));
      const view = node('button', `Video ${index + 1}`, 'secondary-button workflow-shuffle-view'); view.type = 'button';
      view.setAttribute('aria-pressed', 'false'); view.setAttribute('aria-label', `Xem ${item.name}`);
      view.addEventListener('click', () => showVideo(item, view));
      const link = node('a', 'Tải', 'secondary-button'); link.href = `${item.url}?download=1`; link.download = item.name;
      link.setAttribute('aria-label', `Tải ${item.name}`);
      row.append(label, view, link); resultList.append(row);
      if (!index) showVideo(item, view);
    });
    results.hidden = !videos.length;
    updateResultSelection();
  };
  player.addEventListener('error', () => { playerTitle.textContent = 'Không phát được video; kết quả có thể đã hết hạn. Mở lại Xào video để kiểm tra.'; });
  downloadSelected.addEventListener('click', () => {
    if (!resultsTaskId || !selectedResults.size) return;
    if (selectedResults.size === 1) {
      downloadFile(`${base}/${resultsTaskId}/videos/${[...selectedResults][0]}?download=1`);
    } else {
      const query = new URLSearchParams();
      selectedResults.forEach(index => query.append('video', index));
      downloadFile(`${base}/${resultsTaskId}/download?${query}`, `muse-xao-${workflowId.slice(0, 6)}.zip`);
    }
  });
  const setTask = task => {
    taskId = task?.id || null;
    if (taskId) workflowShuffleTasks.set(workflowId, taskId); else workflowShuffleTasks.delete(workflowId);
    showResults(task);
    audioOptions.disabled = busy || task?.status === 'running';
    if (!task) { cancel.hidden = true; download.hidden = true; return; }
    cancel.hidden = task.status !== 'running'; cancel.disabled = task.status !== 'running';
    download.hidden = task.status !== 'done';
    create.disabled = task.status === 'running' || !preview || !preview.total || preview.total > preview.limit;
    summary.textContent = `${task.message} (${task.completed}/${task.total})`;
  };
  const pollTask = async () => {
    clearTimeout(timer);
    if (!taskId || closed) return;
    try {
      const task = await shuffleApi(`${base}/${taskId}`);
      setTask(task);
      if (task.status === 'running') timer = setTimeout(pollTask, 1500);
      else if (task.status !== 'done') {
        taskId = null; workflowShuffleTasks.delete(workflowId);
        if (preview) showPreview(preview);
        summary.textContent = task.message;
      }
    } catch (error) {
      if (error.status === 404) {
        setTask(null);
        if (preview) showPreview(preview);
      } else timer = setTimeout(pollTask, 3000);
      summary.textContent = error.message;
    }
  };
  button.addEventListener('click', async event => {
    event.stopPropagation();
    expandCard();
    if (!details.hidden) {
      details.hidden = true; button.setAttribute('aria-expanded', 'false');
      closed = true; clearTimeout(timer); player.pause();
      audioList.querySelectorAll('audio').forEach(audio => audio.pause()); return;
    }
    details.hidden = false; button.setAttribute('aria-expanded', 'true');
    const seq = ++previewSeq;
    closed = false; preview = null; create.disabled = true;
    summary.textContent = 'Đang tính tổ hợp…';
    loadAudio();
    try {
      const current = await shuffleApi(`${base}/current`);
      if (seq !== previewSeq) return;
      if (current.task?.status === 'running') { setTask(current.task); pollTask(); return; }
      setTask(current.task?.status === 'done' ? current.task : null);
      showPreview(await shuffleApi(previewQuery()));
    } catch (error) {
      if (seq !== previewSeq) return;
      summary.textContent = error.name === 'TimeoutError' ? 'Hết thời gian tính tổ hợp. Thử lại.' : error.message;
      create.disabled = true;
    }
  });
  let refreshTimer = null;
  shuffle.refreshPreview = () => {
    if (details.hidden || busy || !cancel.hidden) return;
    clearTimeout(refreshTimer);
    refreshTimer = setTimeout(async () => {
      const seq = ++previewSeq;
      try {
        const data = await shuffleApi(previewQuery());
        if (seq === previewSeq) showPreview(data);
      } catch (error) {
        if (seq !== previewSeq) return;
        summary.textContent = error.name === 'TimeoutError' ? 'Hết thời gian tính tổ hợp. Thử lại.' : error.message;
        create.disabled = true;
      }
    }, 250);
  };
  create.addEventListener('click', async () => {
    if (create.disabled || !preview || busy) return;
    if (preview.source === 'inferred' && !await confirmDialog('Các nhánh được suy luận từ prompt cũ; prompt giống nhau có thể bị gộp. Tiếp tục?',
      {title: 'Nhánh suy luận', ok: 'Tiếp tục', cancel: 'Hủy'})) return;
    busy = true; audioOptions.disabled = true; create.disabled = true; create.title = 'Đang gửi yêu cầu xào video…';
    summary.textContent = 'Đang gửi yêu cầu xào video…';
    try {
      const task = await shuffleApi(base, {method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({token: preview.token, confirm_inferred: preview.source === 'inferred',
          videos: chosenKeys(), audio_ids: [...audioIds]})});
      setTask(task); pollTask();
    } catch (error) {
      summary.textContent = error.name === 'TimeoutError' ? 'Hết thời gian gửi yêu cầu. Server có thể đang bận; thử lại.' : error.message;
    } finally {
      busy = false; audioOptions.disabled = !cancel.hidden;
      create.disabled = !preview || !preview.total || preview.total > preview.limit || !cancel.hidden;
      create.title = create.disabled ? 'Đang xào video…' : 'Tạo ZIP tất cả tổ hợp';
    }
  });
  cancel.addEventListener('click', async () => {
    if (!taskId) return;
    cancel.disabled = true;
    try { setTask(await shuffleApi(`${base}/${taskId}/cancel`, {method: 'POST'})); }
    catch (error) { summary.textContent = error.message; cancel.disabled = false; }
  });
  download.addEventListener('click', () => {
    if (taskId) downloadFile(`${base}/${taskId}/download`, `muse-xao-${workflowId.slice(0, 6)}.zip`);
  });
  details.append(summary, audioOptions, create, cancel, download, results); shuffle.append(details);
  shuffle.open = button;
  shuffle.stopPolling = () => {
    closed = true; clearTimeout(timer); clearTimeout(refreshTimer); player.pause();
    audioList.querySelectorAll('audio').forEach(audio => audio.pause());
  };
  return shuffle;
}
function updateWorkflowSelection(card) {
  const selected = workflowSelections.get(card.dataset.workflowId);
  const inputs = [...card.querySelectorAll('input[data-workflow-key]')];
  const available = new Set(inputs.map(input => input.dataset.workflowKey));
  for (const key of selected) if (!available.has(key)) selected.delete(key);
  inputs.forEach(input => { input.checked = selected.has(input.dataset.workflowKey); });
  const updateAll = (input, boxes) => {
    if (!input) return;
    const count = boxes.filter(box => box.checked).length;
    input.disabled = !boxes.length;
    input.checked = count > 0 && count === boxes.length;
    input.indeterminate = count > 0 && count < boxes.length;
  };
  updateAll(card.querySelector('.workflow-select-all input'), inputs);
  card.querySelectorAll('.workflow-result-branch').forEach(group => {
    updateAll(group.querySelector('.workflow-branch-select input'), [...group.querySelectorAll('input[data-workflow-key]')]);
  });
  card.querySelector('.workflow-selection-summary').textContent = `Đã chọn ${selected.size}/${inputs.length} video`;
  const download = card.querySelector('.workflow-download');
  download.disabled = !selected.size;
  download.textContent = selected.size ? `Tải ZIP (${selected.size})` : 'Tải ZIP';
}
function notifyWorkflowShuffle(card) {
  card.querySelector('.workflow-shuffle')?.refreshPreview?.();
}
function workflowSelectAll(label, className, card) {
  const wrapper = node('label', null, `video-select ${className}`);
  const input = node('input'); input.type = 'checkbox';
  input.addEventListener('change', () => {
    const selected = workflowSelections.get(card.dataset.workflowId);
    const scope = className === 'workflow-select-all' ? card : wrapper.closest('.workflow-result-branch');
    const boxes = [...scope.querySelectorAll('input[data-workflow-key]')];
    if (input.checked && new Set([...selected, ...boxes.map(box => box.dataset.workflowKey)]).size > 100) {
      notifyCenter('Mỗi lượt chọn tối đa 100 video.', 'Không chọn thêm');
    } else boxes.forEach(box => {
      if (input.checked) selected.add(box.dataset.workflowKey);
      else selected.delete(box.dataset.workflowKey);
    });
    updateWorkflowSelection(card);
    notifyWorkflowShuffle(card);
  });
  wrapper.append(input, node('span', label));
  return wrapper;
}
// Bulk delete for finished workflows. The ids live here rather than in the DOM so a
// poll that reuses or moves a card cannot silently drop or revive a tick.
const workflowHistorySelection = new Set();
function workflowHistoryCards() {
  return [...($('workflow-history-results')?.children || [])]
    .filter(card => !card.querySelector('.workflow-run-select input')?.disabled);
}
function updateWorkflowHistorySelection() {
  const cards = workflowHistoryCards();
  const ids = cards.map(card => card.dataset.workflowId);
  // Drop ids whose run is gone or has gone active again.
  for (const id of [...workflowHistorySelection]) {
    if (!ids.includes(id)) workflowHistorySelection.delete(id);
  }
  for (const card of cards) {
    const box = card.querySelector('.workflow-run-select input');
    const picked = workflowHistorySelection.has(card.dataset.workflowId);
    if (box && box.checked !== picked) box.checked = picked;
  }
  const count = workflowHistorySelection.size;
  const all = $('workflow-history-select-all');
  if (all) {
    all.checked = count > 0 && count === cards.length;
    all.indeterminate = count > 0 && count < cards.length;
    all.disabled = !cards.length;
  }
  const button = $('workflow-history-delete');
  if (button) {
    button.disabled = !count;
    button.textContent = `Xóa đã chọn · ${count}/${cards.length} quy trình`;
  }
}
if ($('workflow-history-results')) {
  // Delegated: polling rebuilds and moves these cards, so one listener on the
  // container is steadier than re-attaching one to every checkbox.
  $('workflow-history-results').addEventListener('change', event => {
    const box = event.target.closest('.workflow-run-select input');
    const card = box?.closest('.workflow-run');
    if (!card) return;
    if (box.checked) workflowHistorySelection.add(card.dataset.workflowId);
    else workflowHistorySelection.delete(card.dataset.workflowId);
    updateWorkflowHistorySelection();
  });
}
if ($('workflow-history-select-all')) {
  $('workflow-history-select-all').addEventListener('change', event => {
    workflowHistorySelection.clear();
    if (event.target.checked) {
      for (const card of workflowHistoryCards()) workflowHistorySelection.add(card.dataset.workflowId);
    }
    updateWorkflowHistorySelection();
  });
  $('workflow-history-delete').addEventListener('click', async () => {
    const button = $('workflow-history-delete');
    const ids = [...workflowHistorySelection];
    if (!ids.length) return;
    if (!await confirmDelete(
      `Xóa ${ids.length} quy trình đã chọn cùng toàn bộ ảnh và video liên quan? Không thể hoàn tác.`,
      'Xóa quy trình đã chọn?')) return;
    button.disabled = true;
    let removed = 0;
    let failure = '';
    for (const id of ids) {
      try {
        await api(`/api/workflows/${id}/delete`, {method: 'POST'});
        workflowHistorySelection.delete(id);
        removed++;
      } catch (error) { failure = error.message; }
    }
    await pollOnce();
    updateWorkflowHistorySelection();
    if (failure) notifyCenter(`Đã xóa ${removed}/${ids.length} quy trình. Lỗi: ${failure}`,
                              'Không xóa được hết');
  });
}
function renderWorkflows(list) {
  const byId = new Map(list.map(job => [job.id, job]));
  const roots = list.filter(job => job.workflow);
  const orphans = new Map();
  for (const job of list) {
    if (job.workflow_id && !byId.get(job.workflow_id)?.workflow) {
      if (!orphans.has(job.workflow_id)) orphans.set(job.workflow_id, []);
      if (job.id !== job.workflow_id) orphans.get(job.workflow_id).push(job);
    }
  }
  for (const [id, children] of orphans) {
    children.sort((a, b) => (Number(a.variant_index) || 0) - (Number(b.variant_index) || 0));
    const grouped = new Map();
    for (const job of children) {
      const key = Number.isInteger(job.workflow_branch_index) && job.workflow_branch_index > 0 ? job.workflow_branch_index : null;
      if (!grouped.has(key)) grouped.set(key, []);
      grouped.get(key).push(job.id);
    }
    roots.push({...byId.get(id), id, status: byId.get(id)?.status || 'missing',
      created_at: byId.get(id)?.created_at || children[0]?.created_at, workflow_recovered: true,
      workflow: {video_ids: children.map(job => job.id), recovered_groups: [...grouped],
        message: 'Không tìm thấy thông tin quy trình gốc.'}});
  }
  roots.sort((a, b) => (Number(b.created_at) || 0) - (Number(a.created_at) || 0));
  const activeResults = $('workflow-results'), historyResults = $('workflow-history-results');
  const existing = new Map([...activeResults.children, ...historyResults.children].map(card => [card.dataset.workflowId, card]));
  for (const root of roots) {
    if (!workflowSelections.has(root.id)) workflowSelections.set(root.id, new Set());
    let card = existing.get(root.id);
    const members = [root, ...(root.workflow.video_ids || []).map(id => byId.get(id) || {id, status: 'missing'})];
    const active = members.some(job => ['waiting_image', 'preparing', 'queued', 'running'].includes(job.status));
    let container = active || watchedWorkflows.has(root.id) ? activeResults : historyResults;
    if (card?.parentElement === activeResults && container === historyResults
        && [...card.querySelectorAll('video')].some(video => !video.paused && !video.ended)) container = activeResults;
    if (!card) {
      card = node('article', null, 'card workflow-run'); card.dataset.workflowId = root.id;
      const header = node('div', null, 'workflow-run-head');
      const title = node('h2');
      const toggle = node('button', `Quy trình ${root.id.slice(0, 6)}`, 'workflow-toggle'); toggle.type = 'button';
      const content = node('div', null, 'workflow-run-content'); content.id = `workflow-content-${root.id}`; content.hidden = true;
      toggle.setAttribute('aria-expanded', 'false');
      toggle.setAttribute('aria-controls', content.id);
      toggle.addEventListener('click', () => {
        const opening = toggle.getAttribute('aria-expanded') !== 'true';
        const startHeight = content.hidden ? 0 : content.getBoundingClientRect().height;
        const startMargin = content.hidden ? 0 : parseFloat(getComputedStyle(content).marginTop);
        content.getAnimations().forEach(animation => animation.cancel());
        content.hidden = false;
        toggle.setAttribute('aria-expanded', String(opening));
        if (opening) content.querySelector('.workflow-steps').fitWorkflow();
        if (opening) content.querySelectorAll('video[data-source]:not([src])').forEach(video => { video.src = video.dataset.source; video.load(); });
        const endHeight = opening ? content.offsetHeight : 0;
        const endMargin = opening ? parseFloat(getComputedStyle(content).marginTop) : 0;
        if (window.matchMedia('(prefers-reduced-motion: reduce)').matches || startHeight === endHeight) {
          content.hidden = !opening;
        } else {
          const animation = content.animate(
            [{height: `${startHeight}px`, marginTop: `${startMargin}px`, overflow: 'clip'},
              {height: `${endHeight}px`, marginTop: `${endMargin}px`, overflow: 'clip'}],
            {duration: 380, easing: 'cubic-bezier(.22, .68, 0, 1)'});
          animation.onfinish = () => { content.hidden = !opening; };
        }
      });
      title.append(toggle);
      const cancel = node('button', 'Hủy quy trình', 'secondary-button workflow-cancel'); cancel.type = 'button';
      cancel.addEventListener('click', async () => {
        if (!await confirmDialog('Các tác vụ đã gửi Muse có thể vẫn chạy từ xa.', {title: 'Hủy quy trình?', ok: 'Hủy quy trình', cancel: 'Giữ lại'})) return;
        cancel.disabled = true;
        try { await api(`/api/workflows/${root.id}/cancel`, {method: 'POST'}); await pollOnce(); }
        catch (error) { notice('workflow-status', error.message, true); cancel.disabled = false; }
      });
      const remove = node('button', null, 'workflow-delete'); remove.type = 'button';
      remove.title = 'Xóa quy trình'; remove.setAttribute('aria-label', 'Xóa quy trình');
      remove.addEventListener('click', async () => {
        if (!await confirmDelete('Xóa quy trình cùng toàn bộ ảnh và video liên quan? Không thể hoàn tác.', 'Xóa quy trình?')) return;
        remove.disabled = true;
        try { await api(`/api/workflows/${root.id}/delete`, {method: 'POST'}); await pollOnce(); }
        catch (error) { notifyCenter(error.message, 'Không xóa được quy trình'); }
        finally { remove.disabled = false; }
      });
      const actions = node('div', null, 'workflow-run-actions');
      const recreate = node('button', 'Tạo lại quy trình', 'secondary-button workflow-recreate'); recreate.type = 'button';
      recreate.title = 'Mở bản sao để sửa prompt, ảnh và chạy thành quy trình mới';
      recreate.addEventListener('click', () => recreateWorkflow(root.id, recreate));
      const shuffle = workflowShuffleControls(card);
      // Lets several finished runs be deleted in one go. Keyed by workflow id, not
      // by position, so a poll that reuses this card keeps the tick.
      const pick = node('label', null, 'video-select workflow-run-select');
      const pickBox = node('input');
      pickBox.type = 'checkbox';
      pickBox.setAttribute('aria-label', `Chọn quy trình ${root.id.slice(0, 6)}`);
      pick.append(pickBox, node('span', 'Chọn'));
      actions.append(pick, recreate, cancel, remove);
      header.append(title, actions);
      const selection = node('div', null, 'workflow-selection');
      const download = node('button', 'Tải ZIP', 'secondary-button workflow-download'); download.type = 'button';
      download.addEventListener('click', () => {
        const query = new URLSearchParams();
        workflowSelections.get(root.id).forEach(key => query.append('video', key));
        if (query.size) downloadFile(`/api/workflows/${root.id}/download?${query}`, `muse-workflow-${root.id.slice(0, 6)}.zip`);
      });
      selection.append(workflowSelectAll('Chọn tất cả', 'workflow-select-all', card),
        node('span', '', 'workflow-selection-summary'), download, shuffle.open);
      const steps = node('div', null, 'workflow-steps');
      steps.tabIndex = 0;
      steps.setAttribute('role', 'region');
      steps.setAttribute('aria-label', 'Sơ đồ ngang; lăn chuột để thu phóng, giữ và kéo để di chuyển');
      const tree = node('div', null, 'workflow-tree');
      tree.append(node('div', null, 'workflow-result-branches'));
      steps.append(tree);
      steps.dataset.zoom = '1'; steps.dataset.fit = 'true';
      const zoomBar = node('div', null, 'workflow-zoom');
      zoomBar.setAttribute('role', 'group'); zoomBar.setAttribute('aria-label', 'Thu phóng sơ đồ');
      const zoomOut = node('button', '−', 'workflow-zoom-button'); zoomOut.type = 'button';
      zoomOut.title = 'Thu nhỏ sơ đồ'; zoomOut.setAttribute('aria-label', 'Thu nhỏ sơ đồ');
      const zoomLabel = node('span', '100%', 'workflow-zoom-label');
      const zoomIn = node('button', '+', 'workflow-zoom-button'); zoomIn.type = 'button';
      zoomIn.title = 'Phóng to sơ đồ'; zoomIn.setAttribute('aria-label', 'Phóng to sơ đồ');
      const zoomFit = node('button', 'Vừa khít', 'workflow-zoom-button workflow-zoom-fit'); zoomFit.type = 'button';
      zoomFit.title = 'Thu vừa khít, không cần cuộn';
      const applyZoom = level => {
        steps.dataset.zoom = String(level);
        tree.style.zoom = String(level);
        zoomLabel.textContent = `${Math.round(level * 100)}%`;
        zoomFit.setAttribute('aria-pressed', steps.dataset.fit);
      };
      steps.fitWorkflow = () => {
        if (steps.dataset.fit !== 'true' || !steps.clientWidth || !tree.offsetWidth || !tree.offsetHeight) return;
        const style = getComputedStyle(steps);
        const width = steps.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight) - 2;
        const height = parseFloat(style.maxHeight) - parseFloat(style.paddingTop) - parseFloat(style.paddingBottom) - 4;
        applyZoom(Math.min(1, width / tree.offsetWidth, height / tree.offsetHeight));
        steps.scrollLeft = 0; steps.scrollTop = 0;
      };
      const changeZoom = (delta, x = steps.clientWidth / 2, y = steps.clientHeight / 2) => {
        const old = Number(steps.dataset.zoom);
        const level = Math.min(2, Math.max(0.02, old + delta));
        const left = steps.scrollLeft, top = steps.scrollTop;
        steps.dataset.fit = 'false';
        applyZoom(level);
        steps.scrollLeft = (left + x) * level / old - x;
        steps.scrollTop = (top + y) * level / old - y;
      };
      zoomOut.addEventListener('click', () => changeZoom(-0.1));
      zoomIn.addEventListener('click', () => changeZoom(0.1));
      zoomFit.addEventListener('click', () => { steps.dataset.fit = 'true'; steps.fitWorkflow(); });
      zoomBar.append(zoomOut, zoomLabel, zoomIn, zoomFit);
      steps.addEventListener('wheel', event => {
        if (!event.deltaY || event.ctrlKey) return;
        event.preventDefault();
        const rect = steps.getBoundingClientRect();
        changeZoom(event.deltaY < 0 ? 0.1 : -0.1, event.clientX - rect.left, event.clientY - rect.top);
      }, {passive: false});
      let panning = false, panX = 0, panY = 0, panLeft = 0, panTop = 0, panMoved = false;
      steps.addEventListener('pointerdown', event => {
        if (event.button !== 0 || !event.isPrimary) return;
        if (event.target.closest('video, audio, a, button, input, label, summary, textarea, select')) return;
        if (steps.scrollWidth <= steps.clientWidth && steps.scrollHeight <= steps.clientHeight) return;
        event.preventDefault();
        panning = true; panMoved = false;
        panX = event.clientX; panY = event.clientY;
        panLeft = steps.scrollLeft; panTop = steps.scrollTop;
        steps.setPointerCapture(event.pointerId);
        steps.dataset.panning = 'true';
      });
      steps.addEventListener('pointermove', event => {
        if (!panning) return;
        const dx = event.clientX - panX, dy = event.clientY - panY;
        if (Math.abs(dx) + Math.abs(dy) > 3) panMoved = true;
        steps.scrollLeft = panLeft - dx;
        steps.scrollTop = panTop - dy;
      });
      const endPan = () => { panning = false; delete steps.dataset.panning; };
      steps.addEventListener('pointerup', endPan);
      steps.addEventListener('pointercancel', endPan);
      steps.addEventListener('lostpointercapture', endPan);
      steps.addEventListener('click', event => {
        if (panMoved) { event.preventDefault(); event.stopPropagation(); panMoved = false; }
      }, true);
      const tools = node('div', null, 'workflow-tools');
      tools.append(node('span', 'Lăn chuột để zoom · Giữ và kéo để di chuyển', 'workflow-tools-hint'), zoomBar);
      card.workflowResize = new ResizeObserver(steps.fitWorkflow);
      card.workflowResize.observe(steps);
      card.workflowResize.observe(tree);
      content.append(node('p', '', 'field-note workflow-message'), selection, shuffle, tools, steps);
      card.append(header, content);
    }
    if (card.parentElement !== container) container.append(card);
    card.querySelector('.workflow-recreate').hidden = Boolean(root.workflow_recovered);
    card.querySelector('.workflow-cancel').hidden = !active || root.workflow_recovered;
    card.querySelector('.workflow-delete').hidden = container !== historyResults || active;
    // Only finished runs in the history list can be ticked for bulk delete.
    const runPick = card.querySelector('.workflow-run-select');
    runPick.hidden = container !== historyResults || active;
    runPick.querySelector('input').disabled = runPick.hidden;
    const branchNote = root.workflow.branch_source === 'inferred'
      ? ' Nhánh khôi phục theo prompt đã lưu; prompt trùng có thể được gộp.'
      : root.workflow.branch_source === 'unknown' ? ' Không đủ dữ liệu để xác định nhánh prompt.' : '';
    card.querySelector('.workflow-message').textContent = (root.workflow_recovered ? root.workflow.message : active
      ? root.workflow.message || '' : 'Quy trình đã dừng; xem trạng thái từng bước bên dưới.') + branchNote;
    const tree = card.querySelector('.workflow-tree');
    const branchList = tree.querySelector('.workflow-result-branches');
    const existingSteps = new Map([...tree.querySelectorAll('.workflow-step')].map(step => [step.dataset.jobId, step]));
    const playing = video => video && !video.paused && !video.ended;
    const groups = workflowResultGroups(root);
    members.forEach((job, index) => {
      let step = existingSteps.get(job.id);
      if (!step) {
        step = node('section', null, 'workflow-step'); step.dataset.jobId = job.id;
        step.append(node('h3'), node('p', '', 'field-note workflow-step-status'), node('p', '', 'field-note workflow-elapsed'), node('div', null, 'workflow-media'));
        if (index) branchList.append(step); else tree.insertBefore(step, branchList);
      }
      const group = index && groups.find(group => group.ids.includes(job.id));
      step.querySelector('h3').textContent = !index ? 'B1 · Ảnh sản phẩm'
        : group?.index != null ? `B2 · Prompt${group.index} · ${group.ids.indexOf(job.id) + 1}` : `B2 · Video ${index}`;
      if (step.dataset.status !== job.status) step.dataset.status = job.status;
      const state = job.status === 'preparing' ? 'Đang chuẩn bị' : labels[job.status] || (job.status === 'waiting_image' ? 'Chờ ảnh B1' : 'Không tìm thấy tác vụ');
      const status = step.querySelector('.workflow-step-status');
      status.hidden = index > 0 && job.status === 'done';
      status.textContent = `${state}${job.message ? ` · ${job.message}` : ''}`;
      step.querySelector('.workflow-elapsed').workflowJob = job;
      // Each step keeps the prompt that produced it, so the saved workflow explains itself.
      const stepPrompt = job.requirements || job.prompt || '';
      let promptBox = step.querySelector('.workflow-step-prompt');
      if (stepPrompt) {
        if (!promptBox) {
          promptBox = node('details', null, 'history-prompt-details workflow-step-prompt');
          promptBox.append(node('summary', index ? 'Prompt video' : 'Prompt ảnh B1'),
                           node('p', '', 'history-prompt'));
          step.querySelector('.workflow-media').before(promptBox);
        }
        const promptText = promptBox.querySelector('.history-prompt');
        if (promptText.textContent !== stepPrompt) promptText.textContent = stepPrompt;
      } else promptBox?.remove();
      const url = index ? job.videos?.[job.history_index || 0] : job.images?.[0];
      const visible = url && (index ? ['done', 'error'].includes(job.status) : job.status === 'done');
      const mediaBox = step.querySelector('.workflow-media');
      const choice = mediaBox.querySelector('input[data-workflow-key]');
      if (choice && (!visible || url !== `/api/jobs/${choice.dataset.workflowKey.replace(':', '/videos/')}`)) {
        workflowSelections.get(root.id).delete(choice.dataset.workflowKey);
        choice.closest('label').remove();
      }
      const mediaKey = visible ? JSON.stringify([url, job.video_revision]) : '';
      const existingMedia = mediaBox.querySelector('video');
      if (!playing(existingMedia) && mediaBox.dataset.key !== mediaKey) {
        mediaBox.replaceChildren(); mediaBox.dataset.key = mediaKey;
        if (visible) {
          const media = index ? createVideoPreview() : node('img');
          const source = index ? `${url}?revision=${encodeURIComponent(job.video_revision || '')}` : url;
          const open = !card.querySelector('.workflow-run-content')?.hidden;
          if (index) media.dataset.source = source;
          if (!index || open) { media.src = source; if (index) media.load(); }
          if (!index) media.alt = 'Ảnh sản phẩm mới từ B1';
          const link = node('a', index ? null : 'Tải ảnh'); link.href = source + (index ? '&' : '?') + 'download=1'; link.download = '';
          mediaBox.append(media);
          const actions = index ? node('div', null, 'workflow-media-actions') : mediaBox;
          if (index) {
            link.title = 'Tải video'; link.setAttribute('aria-label', 'Tải video');
            link.innerHTML = '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 3v12m-5-5 5 5 5-5M5 16v5h14v-5"/></svg>';
            mediaBox.append(actions);
          }
          actions.append(link);
          const match = index && url.match(/^\/api\/jobs\/([a-f0-9]{32})\/videos\/(\d+)$/);
          if (match && match[1] === job.id) {
            const label = node('label', null, 'video-select workflow-video-select'); label.title = 'Chọn video để tải';
            const input = node('input'); input.type = 'checkbox'; input.dataset.workflowKey = `${match[1]}:${match[2]}`;
            input.setAttribute('aria-label', `Chọn video ${index} để tải`);
            input.addEventListener('change', () => {
              const selected = workflowSelections.get(root.id);
              if (input.checked && selected.size >= 100) {
                input.checked = false;
                notifyCenter('Mỗi lượt chọn tối đa 100 video.', 'Không chọn thêm');
              } else if (input.checked) selected.add(input.dataset.workflowKey);
              else selected.delete(input.dataset.workflowKey);
              updateWorkflowSelection(card);
              notifyWorkflowShuffle(card);
            });
            label.append(input); actions.append(label);
          }
        }
      }
    });
    const layout = JSON.stringify(groups);
    // ponytail: defer layout changes while video plays; next poll applies them after pause.
    if (branchList.dataset.layout !== layout && ![...branchList.querySelectorAll('video')].some(playing)) {
      const steps = new Map([...branchList.querySelectorAll('.workflow-step')].map(step => [step.dataset.jobId, step]));
      const groupsByKey = new Map([...branchList.children].filter(group => group.classList.contains('workflow-result-branch'))
        .map(group => [group.dataset.branch, group]));
      groups.forEach(({index, ids}, position) => {
        const key = index === null ? 'unknown' : String(index);
        let group = groupsByKey.get(key);
        if (!group) {
          group = node('section', null, 'workflow-result-branch'); group.dataset.branch = key;
          group.append(node('h3', index === null ? 'Nhánh chưa xác định' : `B2 · Prompt video ${index}`, 'workflow-result-label'),
            workflowSelectAll('Chọn nhánh', 'workflow-branch-select', card), node('div', null, 'workflow-videos'));
        }
        if (branchList.children[position] !== group) branchList.insertBefore(group, branchList.children[position] || null);
        const videos = group.querySelector('.workflow-videos');
        ids.forEach((id, i) => {
          const step = steps.get(id);
          if (step && videos.children[i] !== step) videos.insertBefore(step, videos.children[i] || null);
        });
        groupsByKey.delete(key);
      });
      for (const group of groupsByKey.values()) group.remove();
      for (const [id, step] of steps) if (!members.some(job => job.id === id)) step.remove();
      branchList.dataset.layout = layout;
    }
    updateWorkflowSelection(card);
    existing.delete(root.id);
  }
  for (const card of existing.values()) {
    workflowSelections.delete(card.dataset.workflowId);
    card.querySelector('.workflow-shuffle')?.stopPolling();
    card.workflowResize.disconnect();
    card.remove();
  }
  $('workflow-empty').hidden = activeResults.children.length > 0;
  $('workflow-history-empty').hidden = historyResults.children.length > 0;
  // A poll can add, remove or re-activate runs, so re-sync the bulk-delete state.
  updateWorkflowHistorySelection();
  centerWorkflowTrees();
}
// History keeps the inputs beside the result: the prompt that was sent, and thumbnails
// of any reference images, which the server still serves from the job folder.
// Defined above its first caller so slice-based tests see it too.
function renderHistoryInputs(box, job) {
  if (!box) return;
  const prompt = job.requirements || job.prompt || '';
  const refs = job.refs || [];
  const names = job.ref_names || [];
  const signature = JSON.stringify([prompt, refs, names]);
  if (box.inputsSignature === signature) return;
  box.inputsSignature = signature;
  box.replaceChildren();
  if (refs.length) {
    const strip = node('div', null, 'history-refs');
    const previous = node('button', null, 'history-ref-nav');
    const next = node('button', null, 'history-ref-nav');
    for (const [button, label, path] of [[previous, 'Ảnh tham chiếu trước', 'm14 6-6 6 6 6'], [next, 'Ảnh tham chiếu tiếp', 'm10 6 6 6-6 6']]) {
      button.type = 'button'; button.title = label; button.setAttribute('aria-label', label);
      button.hidden = refs.length <= 3;
      button.innerHTML = `<svg width="13" height="13" viewBox="0 0 24 24" aria-hidden="true"><path d="${path}"/></svg>`;
    }
    const thumbnails = node('div', null, 'history-ref-thumbnails');
    const position = node('span', null, 'history-ref-position');
    position.setAttribute('aria-live', 'polite');
    let index = 0;
    const show = () => {
      thumbnails.replaceChildren();
      const end = Math.min(index + 3, refs.length);
      for (let i = index; i < end; i++) {
        const name = names[i] || `Ảnh ${i + 1}`;
        const open = node('a', null, 'history-ref');
        open.target = '_blank'; open.rel = 'noopener';
        open.href = refs[i]; open.title = `${name} · mở ảnh gốc`;
        const image = node('img'); image.loading = 'lazy';
        image.src = refs[i]; image.alt = name;
        open.append(image); thumbnails.append(open);
      }
      position.textContent = ` · ${index + 1}${end > index + 1 ? `–${end}` : ''}/${refs.length}`;
      previous.disabled = index === 0; next.disabled = end === refs.length;
    };
    previous.addEventListener('click', () => { if (index > 0) { index -= 3; show(); } });
    next.addEventListener('click', () => { if (index + 3 < refs.length) { index += 3; show(); } });
    show();
    strip.append(previous, thumbnails, next);
    const heading = node('p', 'Ảnh đã dùng', 'history-sub');
    heading.append(position);
    box.append(heading, strip);
  }
  if (prompt) {
    const details = node('details', null, 'history-prompt-details');
    details.append(node('summary', 'Prompt đã gửi'), node('p', prompt, 'history-prompt'));
    box.append(details);
  }
}

const imageCards = new Map();
const selectedImages = new Set();
function updateImageSelection() {
  const inputs = $('image-jobs').querySelectorAll('[data-image-key]');
  let count = 0;
  for (const input of inputs) {
    input.checked = selectedImages.has(input.dataset.imageKey);
    if (input.checked) count++;
  }
  const all = count > 0 && count === inputs.length;
  const button = $('image-download-selected');
  $('select-all-images').disabled = !inputs.length;
  $('select-all-images').setAttribute('aria-pressed', String(all));
  $('select-all-images').textContent = all ? 'Bỏ chọn tất cả' : 'Chọn tất cả';
  $('clear-all-images').hidden = count === 0 || all;
  setSelectionSummary('image-selection-summary', count ? `Đã chọn ${count}/${inputs.length} ảnh` : inputs.length ? `${inputs.length} ảnh sẵn sàng` : 'Chưa có ảnh để tải', count > 0);
  button.disabled = count === 0;
  button.textContent = count > 1 ? `Tải ZIP (${count})` : count === 1 ? 'Tải 1 ảnh' : 'Tải ảnh';
  button.title = count > 1 ? 'Tải các ảnh đã chọn trong một tệp ZIP' : count ? 'Tải ảnh đã chọn' : 'Chọn ảnh để tải';
  updateDownloadSelection();
}
for (const [id, checked] of [['select-all-images', true], ['clear-all-images', false]]) {
  $(id).addEventListener('click', () => {
    const selected = id === 'select-all-images' ? $(id).getAttribute('aria-pressed') !== 'true' : checked;
    for (const input of $('image-jobs').querySelectorAll('[data-image-key]')) {
      if (selected) selectedImages.add(input.dataset.imageKey); else selectedImages.delete(input.dataset.imageKey);
    }
    updateImageSelection();
  });
}
$('image-download-selected').addEventListener('click', async () => {
  const keys = [...$('image-jobs').querySelectorAll('[data-image-key]')].map(input => input.dataset.imageKey).filter(key => selectedImages.has(key));
  if (!keys.length) return;
  $('image-download-selected').disabled = true;
  try {
    if (keys.length === 1) downloadFile(`/api/jobs/${keys[0].split(':')[0]}/images/${keys[0].split(':')[1]}?download=1`, `image-${keys[0].split(':')[0]}.png`);
    else await downloadArchive('image', keys);
  } catch (error) {
    notice('image-status', error.message, true);
  } finally {
    updateImageSelection();
  }
});
const imageViewer = $('image-viewer');
imageViewer.addEventListener('click', event => {
  if (event.target === imageViewer) imageViewer.close();
});
imageViewer.addEventListener('close', () => imageViewer.querySelector('img').removeAttribute('src'));

function renderJobProgress(card, job) {
  let box = card.querySelector('.job-progress');
  if (!box) {
    box = node('div', null, 'job-progress');
    box.append(node('span', null, 'job-progress-label'));
    card.querySelector('.downloads').before(box);
  }
  const stages = {
    plan: 'Lập kế hoạch', analysis: 'Phân tích video gốc',
    drawing: 'Tạo bản vẽ 3D', script: 'Lên kịch bản và đối chiếu', ready: 'Đang tạo video',
  };
  let label = job.message || 'Đang xử lý';
  if (job.status === 'queued') label = 'Chờ lượt';
  else if (job.status === 'preparing') label = 'Chuẩn bị';
  else if (job.status === 'running') {
    label = job.qa_status === 'checking' ? 'Kiểm tra từng frame'
      : stages[job.preparation_stage] || label;
    if (job.media_kind === 'image' && job.image_retry_attempt) label = `Thử lại chat mới (${job.image_retry_attempt}/3)`;
  } else if (job.status === 'done') label = job.draft ? 'Đã có bản nháp' : 'Hoàn tất';
  else if (job.status === 'error') label = job.cancel_requested ? 'Đã hủy' : 'Đã dừng';
  box.querySelector('.job-progress-label').textContent = label;
  box.hidden = card.classList.contains('history-card');
}

function placeInGroup(grid, card, job) {
  const batch = job.batch_id || job.id;
  let group = [...grid.children].find(el => el.dataset?.batch === batch);
  if (!group) {
    group = node('section', null, 'job-group is-single');
    group.dataset.batch = batch;
    const head = node('div', null, 'job-group-head');
    head.append(node('span', '', 'job-group-label'));
    group.append(head);
    grid.append(group);
  }
  const index = Number(job.variant_index) || 1;
  const siblings = [...group.children].filter(el => el.classList?.contains('card'));
  const before = siblings.find(el => el !== card && ((Number(el.job?.variant_index) || 1) > index
    || ((Number(el.job?.variant_index) || 1) === index && el.job.id > job.id)));
  if (before) {
    if (card.nextElementSibling !== before) group.insertBefore(card, before);
  } else if (group.lastElementChild !== card) group.append(card);
}
function finishGroups(grid, jobs) {
  const order = [];
  const sorted = [...jobs].sort((a, b) => (Number(b.created_at) || 0) - (Number(a.created_at) || 0));
  for (const job of sorted) {
    const id = job.batch_id || job.id;
    if (!order.includes(id)) order.push(id);
  }
  const kind = grid.id.includes('image') ? 'ảnh' : 'video';
  const history = grid.id === 'history-grid' || grid.id === 'image-history-grid';
  for (const group of [...grid.querySelectorAll(':scope > .job-group')]) {
    const count = group.querySelectorAll(':scope > .card').length;
    if (!count) { group.remove(); continue; }
    group.classList.toggle('is-single', count < 2);
    const sample = [...group.children].find(el => el.classList.contains('card'))?.job;
    const total = Number(sample?.variant_total) || count;
    const shown = total > count ? `${count}/${total}` : String(count);
    const label = history && kind === 'ảnh' ? `${shown} ${kind}` : `Cùng phiên · ${shown} ${kind}`;
    const labelNode = group.querySelector('.job-group-label');
    if (labelNode.textContent !== label) labelNode.textContent = label;
    labelNode.hidden = history && kind === 'ảnh';
    if (history && !group.querySelector('.job-group-select')) {
      const pick = node('label', null, 'job-group-select');
      const input = node('input');
      input.type = 'checkbox';
      input.setAttribute('aria-label', 'Chọn cả phiên');
      input.addEventListener('change', () => selectGroup(group, input.checked));
      pick.append(input, node('span', 'Chọn phiên'));
      group.querySelector('.job-group-head').prepend(pick);
    }
    if (history) {
      const pick = group.querySelector('.job-group-select');
      pick.querySelector('span').textContent = kind === 'ảnh' ? `${shown} ảnh` : 'Chọn phiên';
      pick.querySelector('input').setAttribute('aria-label', `Chọn cả phiên ${shown} ${kind}`);
      let toggle = group.querySelector('.job-group-toggle');
      if (count > 1) {
        if (!toggle) {
          toggle = node('button', null, 'job-group-toggle');
          toggle.type = 'button';
          toggle.innerHTML = '<span></span><svg width="16" height="16" viewBox="0 0 24 24" aria-hidden="true"><path d="m6 9 6 6 6-6"/></svg>';
          group.id = `${grid.id}-batch-${sample.batch_id || sample.id}`;
          toggle.setAttribute('aria-controls', group.id);
          toggle.addEventListener('click', () => {
            setGroupExpanded(group, !group.classList.contains('is-expanded'));
          });
          const close = node('button', '×', 'job-group-close');
          close.type = 'button'; close.hidden = true;
          close.title = 'Đóng'; close.setAttribute('aria-label', 'Đóng phiên');
          close.addEventListener('click', () => setGroupExpanded(group, false));
          group.querySelector('.job-group-head').append(toggle, close);
        }
        const expanded = group.classList.contains('is-expanded');
        toggle.setAttribute('aria-expanded', String(expanded));
        toggle.querySelector('span').textContent = expanded ? 'Thu gọn' : `Xem thêm ${count - 1}`;
        toggle.setAttribute('aria-label', toggle.querySelector('span').textContent);
      } else {
        if (group.classList.contains('is-expanded')) setGroupExpanded(group, false);
        toggle?.remove();
        group.querySelector('.job-group-close')?.remove();
      }
    }
  }
  const wanted = order.map(id => [...grid.children].find(el => el.dataset?.batch === id)).filter(Boolean);
  const current = [...grid.children];
  if (wanted.length !== current.length || wanted.some((group, index) => group !== current[index])) {
    const fragment = document.createDocumentFragment();
    wanted.forEach(group => fragment.append(group));
    grid.append(fragment);
  }
}
// Keep cards in place so polling and selection survive opening the popup.
function setGroupExpanded(group, expanded) {
  if (expanded) {
    for (const other of document.querySelectorAll('.job-group.is-expanded')) {
      if (other !== group) setGroupExpanded(other, false);
    }
  }
  group.classList.toggle('is-expanded', expanded);
  const toggle = group.querySelector('.job-group-toggle');
  if (toggle) {
    const count = group.querySelectorAll(':scope > .card').length;
    const label = expanded ? 'Thu gọn' : `Xem thêm ${count - 1}`;
    toggle.querySelector('span').textContent = label;
    toggle.setAttribute('aria-expanded', String(expanded));
    toggle.setAttribute('aria-label', label);
  }
  const close = group.querySelector('.job-group-close');
  if (close) close.hidden = !expanded;
  if (expanded) {
    group.setAttribute('role', 'dialog');
    group.setAttribute('aria-modal', 'true');
    group.setAttribute('aria-label', 'Kết quả cùng phiên');
    close?.focus({preventScroll: true});
  } else {
    group.removeAttribute('role');
    group.removeAttribute('aria-modal');
    group.removeAttribute('aria-label');
    group.querySelectorAll(':scope > .card ~ .card video').forEach(video => video.pause());
    toggle?.focus({preventScroll: true});
  }
}
function closeExpandedGroups() {
  for (const group of document.querySelectorAll('.job-group.is-expanded')) setGroupExpanded(group, false);
}
document.addEventListener('keydown', event => {
  const open = document.querySelector('.job-group.is-expanded');
  if (!open) return;
  if (event.key === 'Escape') {
    event.preventDefault();
    closeExpandedGroups();
  } else if (event.key === 'Tab') {
    const focusable = [...open.querySelectorAll('button, a[href], input, video[controls], summary, [tabindex="0"]')]
      .filter(element => !element.disabled && element.getClientRects().length);
    const first = focusable[0], last = focusable[focusable.length - 1];
    if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last?.focus(); }
    else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first?.focus(); }
  }
});
document.addEventListener('pointerdown', event => {
  const open = document.querySelector('.job-group.is-expanded');
  if (open && !open.contains(event.target)) closeExpandedGroups();
});
function showImageChatSlide(chat) {
  const slides = chat.slides || [];
  if (!slides.length) return;
  let index = slides.findIndex(slide => slide.id === chat.dataset.shown);
  if (index < 0) index = slides.length - 1;
  chat.dataset.shown = slides[index].id;
  const slide = slides[index];
  const frame = chat.querySelector('.image-chat-frame');
  const previous = chat.querySelector('.image-chat-prev');
  const next = chat.querySelector('.image-chat-next');
  previous.disabled = index === 0;
  next.disabled = index === slides.length - 1;
  // One version needs no navigation at all.
  chat.querySelector('.image-chat-viewer').dataset.single = String(slides.length < 2);
  chat.querySelector('.image-chat-position').textContent = slides.length > 1 ? `${index + 1}/${slides.length}` : '';
  chat.querySelector('.image-chat-current').textContent = slide.label;
  const media = frame.querySelector('img, .image-chat-placeholder');
  if (slide.ready) {
    let image = frame.querySelector('img');
    if (!image) { image = node('img'); image.loading = 'lazy'; media?.replaceWith(image); }
    if (image.getAttribute('src') !== slide.image) image.src = slide.image;
    image.alt = slide.label;
  } else {
    const text = slide.status || 'Đang sửa ảnh…';
    let box = frame.querySelector('.image-chat-placeholder');
    if (!box) { box = node('div', null, 'image-chat-placeholder'); media?.replaceWith(box); }
    if (box.textContent !== text) box.textContent = text;
    box.dataset.error = String(Boolean(slide.failed));
  }
  const promptLine = chat.querySelector('.image-chat-prompt');
  promptLine.textContent = slide.prompt || '';
  promptLine.hidden = !slide.prompt;
  const download = chat.querySelector('.image-chat-download');
  download.hidden = !slide.ready;
  if (slide.ready) {
    download.href = slide.image + '?download=1';
    download.download = `image-${slide.id}.png`;
  }
  const pick = chat.querySelector('.image-chat-pick');
  const chosen = chat.dataset.selected === slide.id;
  pick.hidden = !slide.ready;
  pick.disabled = chosen;
  pick.setAttribute('aria-pressed', String(chosen));
  pick.textContent = chosen ? 'Đang chọn để sửa' : 'Chọn ảnh này để sửa';
  const selected = slides.find(item => item.id === chat.dataset.selected);
  chat.querySelector('.image-chat-selected-note').textContent =
    selected ? `Yêu cầu sửa sẽ áp dụng cho: ${selected.label}` : '';
}

function renderImageChat(card, job, list) {
  if (job.status !== 'done' || !job.images?.length) return;
  let chat = card.querySelector('.image-chat');
  if (!chat) {
    chat = node('section', null, 'image-chat');
    chat.hidden = true;
    chat.id = `image-chat-${job.id}`;
    const messages = node('div', null, 'image-chat-messages');
    messages.setAttribute('aria-live', 'polite');
    const viewer = node('div', null, 'image-chat-viewer');
    // Focusable so the left/right arrow keys reach the handler below.
    viewer.tabIndex = 0;
    viewer.setAttribute('role', 'group');
    viewer.setAttribute('aria-label', 'Các phiên bản ảnh; dùng mũi tên trái/phải để chuyển');
    const previous = node('button', '‹', 'image-chat-nav image-chat-prev');
    previous.type = 'button'; previous.setAttribute('aria-label', 'Ảnh trước');
    const next = node('button', '›', 'image-chat-nav image-chat-next');
    next.type = 'button'; next.setAttribute('aria-label', 'Ảnh sau');
    const frame = node('div', null, 'image-chat-frame');
    frame.append(node('div', 'Đang tải…', 'image-chat-placeholder'));
    const meta = node('div', null, 'image-chat-meta');
    meta.append(node('span', '', 'image-chat-current'), node('span', '', 'image-chat-position'));
    const actions = node('div', null, 'image-chat-meta');
    const download = node('a', 'Tải ảnh', 'image-chat-download');
    const pick = node('button', 'Chọn ảnh này để sửa', 'secondary-button image-chat-pick');
    pick.type = 'button';
    actions.append(pick, download);
    frame.append(meta, actions);
    viewer.append(previous, frame, next);
    const promptLine = node('p', '', 'image-chat-prompt');
    messages.append(viewer, promptLine);
    const step = delta => {
      const slides = chat.slides || [];
      const at = slides.findIndex(slide => slide.id === chat.dataset.shown);
      const target = slides[Math.min(slides.length - 1, Math.max(0, (at < 0 ? slides.length - 1 : at) + delta))];
      if (target) { chat.dataset.shown = target.id; showImageChatSlide(chat); }
    };
    previous.addEventListener('click', () => step(-1));
    next.addEventListener('click', () => step(1));
    viewer.addEventListener('keydown', event => {
      if (event.key === 'ArrowLeft') { event.preventDefault(); step(-1); }
      else if (event.key === 'ArrowRight') { event.preventDefault(); step(1); }
    });
    pick.addEventListener('click', () => {
      chat.dataset.selected = chat.dataset.shown;
      showImageChatSlide(chat);
    });
    const form = node('form', null, 'image-chat-form');
    const label = node('label', 'Yêu cầu sửa ảnh');
    const input = node('textarea'); input.rows = 2; input.maxLength = 100000; input.required = true;
    input.placeholder = 'Mô tả thay đổi bạn muốn…';
    label.append(input);
    const status = node('p', '', 'image-chat-status'); status.setAttribute('role', 'status');
    const submit = node('button', 'Gửi sửa ảnh', 'secondary-button'); submit.type = 'submit';
    form.append(node('p', '', 'image-chat-selected-note'), label, submit, status);
    form.addEventListener('submit', async event => {
      event.preventDefault();
      const prompt = input.value.trim();
      if (!prompt || submit.disabled) return;
      const sourceId = chat.dataset.selected || card.job.id;
      const body = new FormData(); body.append('source_id', sourceId); body.append('prompt', prompt);
      chat.sending = true; submit.disabled = true; status.textContent = 'Đang gửi yêu cầu…';
      try {
        const result = await api(`/api/jobs/${card.job.id}/image-edit`, {
          method: 'POST', headers: {'X-Request-ID': crypto.randomUUID()}, body
        });
        if (input.value.trim() === prompt) input.value = '';
        chat.pendingId = result.id; watchIds.push(...result.ids);
        status.textContent = 'Đã xếp lịch sửa ảnh.';
        try { await pollOnce(); } catch { status.textContent = 'Đã xếp lịch; đang chờ cập nhật.'; }
      } catch (error) {
        if (!error.status) chat.pendingUnknown = true;
        status.textContent = error.status ? error.message : 'Chưa xác định yêu cầu đã được nhận; kiểm tra lịch sử trước khi gửi lại.';
      }
      finally { chat.sending = false; submit.disabled = Boolean(chat.pendingId || chat.pendingUnknown || card.job.image_chat_busy || !card.job.image_chat_available); }
    });
    chat.append(messages, form);
    card.append(chat);
  }
  // ponytail: show direct edits in this card; open an edited image's card for its own replies.
  const turns = list.filter(item => item.image_chat_anchor === job.id)
    .sort((a, b) => (Number(a.created_at) || 0) - (Number(b.created_at) || 0));
  if (chat.pendingId && list.some(item => item.id === chat.pendingId)) chat.pendingId = null;
  // A later poll with no in-flight turn means the server never accepted one; stop blocking the form.
  if (!chat.sending && !job.image_chat_busy && !job.image_chat_unresolved) { chat.pendingId = null; chat.pendingUnknown = false; }
  // Every version is a slide: the original, each finished edit, and each pending edit.
  const slides = [{id: job.id, image: job.images[0], label: 'Ảnh gốc', ready: true}];
  for (const [index, turn] of turns.entries()) {
    const ready = turn.status === 'done' && Boolean(turn.images?.length);
    slides.push({
      id: turn.id, image: ready ? turn.images[0] : null, label: `Ảnh sửa ${index + 1}`,
      ready, prompt: turn.prompt || '', failed: turn.status === 'error',
      status: turn.status === 'error' ? (turn.message || 'Không sửa được ảnh.') : (turn.message || 'Đang sửa ảnh…'),
    });
  }
  const signature = JSON.stringify([job.id, job.images, slides.map(s =>
    [s.id, s.image, s.ready, s.failed, s.prompt, s.status])]);
  if (chat.renderSignature !== signature) {
    const readyIds = slides.filter(slide => slide.ready).map(slide => slide.id);
    const newestReady = readyIds[readyIds.length - 1];
    // Follow the newest finished image unless the user deliberately picked an older one.
    const following = !chat.dataset.selected || chat.dataset.selected === chat.latestVersion
      || !slides.some(slide => slide.id === chat.dataset.selected);
    if (following) {
      // Auto-following the newest finished image: show what the form will edit,
      // otherwise the viewer and the request would point at different versions.
      const advanced = chat.dataset.selected !== newestReady;
      chat.dataset.selected = newestReady;
      if (advanced || !slides.some(slide => slide.id === chat.dataset.shown)) chat.dataset.shown = newestReady;
    }
    chat.latestVersion = newestReady;
    if (!slides.some(slide => slide.id === chat.dataset.shown)) chat.dataset.shown = chat.dataset.selected;
    chat.slides = slides;
    chat.renderSignature = signature;
  } else {
    chat.slides = slides;
  }
  showImageChatSlide(chat);
  // Open on its own while a turn runs or a new version lands, so progress is visible
  // without a click; a deliberate close is remembered until then.
  const live = Boolean(job.image_chat_busy || turns.some(turn => turn.status !== 'done'));
  if (live || (chat.lastSlideCount !== undefined && slides.length > chat.lastSlideCount)) chat.hidden = false;
  chat.lastSlideCount = slides.length;
  const toggle = card.querySelector('.image-chat-open');
  if (toggle) {
    toggle.setAttribute('aria-expanded', String(!chat.hidden));
    toggle.title = chat.hidden ? 'Chỉnh sửa ảnh' : 'Đóng chỉnh sửa';
    toggle.setAttribute('aria-label', toggle.title);
    toggle.querySelector('span').textContent = toggle.title;
  }
  const submit = chat.querySelector('button[type="submit"]');
  submit.disabled = Boolean(chat.sending || chat.pendingId || chat.pendingUnknown || job.image_chat_busy || !job.image_chat_available);
  const status = chat.querySelector('.image-chat-status');
  if (job.image_chat_unresolved) status.textContent = 'Kết quả lượt trước chưa xác định; chat đang khóa, chưa có chức năng khôi phục.';
  else if (job.image_chat_busy) status.textContent = 'Chat đang xử lý; chưa thể gửi thêm.';
  else if (!job.image_chat_available) status.textContent = 'Không thể khôi phục phiên Muse của ảnh này.';
  else if (!chat.sending && /^(Kết quả lượt trước|Chat đang xử lý|Không thể khôi phục phiên Muse)/.test(status.textContent)) status.textContent = '';
}

function renderImageJobs(list) {
  for (const job of list) {
    if (['preparing', 'queued', 'running'].includes(job.status) && !watchIds.includes(job.id)) watchIds.push(job.id);
  }
  const ids = new Set(list.map(job => job.id));
  for (const [id, card] of imageCards) if (!ids.has(id)) { card.remove(); imageCards.delete(id); }
  const available = new Set(list.flatMap(job => (job.images || []).map((_, i) => `${job.id}:${i}`)));
  for (const key of selectedImages) if (!available.has(key)) selectedImages.delete(key);
  $('image-empty').hidden = list.some(job => ['preparing', 'queued', 'running'].includes(job.status) || watchIds.includes(job.id));
  $('image-history-empty').hidden = list.some(job => job.status === 'done' && job.images?.length && !watchIds.includes(job.id));
  const newestFirst = [...list].sort((a, b) => (Number(b.created_at) || 0) - (Number(a.created_at) || 0));
  for (const job of newestFirst) {
    let card = imageCards.get(job.id);
    if (!card) {
      card = $('job-template').content.firstElementChild.cloneNode(true);
      card.classList.add('image-card');
      card.querySelector('.card-title').textContent = `Luồng ${job.variant_index || 1} · Ảnh`;
      card.querySelector('.preview-stage').append(node('div', null, 'image-results'));
      card.querySelector('.downloads').before(node('time', null, 'history-created'));
      $('image-jobs').prepend(card); imageCards.set(job.id, card);
    }
    card.job = job;
    card.dataset.state = job.status;
    const active = ['preparing', 'queued', 'running'].includes(job.status);
    card.querySelector('.loading').setAttribute('aria-busy', String(active));
    card.querySelector('.loading').hidden = Boolean(job.images?.length);
    card.querySelector('.stage-message').textContent = active && job.image_retry_attempt
      ? `Thử lại chat mới (${job.image_retry_attempt}/3)` : shortMessage(job.message) || statusLabel(job.status);
    card.querySelector('.stage-message').title = job.message || '';
    const inHistory = !active && !watchIds.includes(job.id);
    if (inHistory && (job.status !== 'done' || !job.images?.length)) { card.remove(); imageCards.delete(job.id); continue; }
    card.classList.toggle('history-card', inHistory);
    card.classList.toggle('preview-card', !inHistory);
    card.querySelector('.card-head').hidden = inHistory;
    card.querySelector('.preview-stage').classList.toggle('history-stage', inHistory);
    card.querySelector('.downloads').classList.toggle('history-actions', inHistory);
    const created = card.querySelector('.history-created');
    const date = new Date(Number(job.created_at) * 1000);
    created.hidden = !inHistory || !job.created_at || !Number.isFinite(date.getTime());
    if (!created.hidden) {
      created.dateTime = date.toISOString();
      created.textContent = `Tạo lúc ${shortTime(job.created_at)}`;
      created.title = date.toLocaleString('vi-VN');
    }
    const target = $(inHistory ? 'image-history-grid' : 'image-jobs');
    placeInGroup(target, card, job);
    card.querySelector('.preview-stage').style.setProperty('--image-ratio', (job.aspect_ratio || '1:1').replace(':', '/'));
    const signature = JSON.stringify([job.images || [], active, inHistory]);
    if (card.imageSignature !== signature) {
      const results = card.querySelector('.image-results'); results.replaceChildren();
      const downloads = card.querySelector('.downloads'); downloads.replaceChildren();
      for (const [i, url] of (job.images || []).entries()) {
        const image = node('img'); image.src = url; image.alt = `Ảnh tạo ${job.variant_index || 1}`; image.loading = 'lazy';
        const link = node('a');
        link.innerHTML = '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 3v12m-5-5 5 5 5-5M5 16v5h14v-5"/></svg>';
        if (!inHistory) link.append(node('span', 'Tải ảnh'));
        else link.className = 'history-btn primary-link';
        link.setAttribute('aria-label', 'Tải ảnh'); link.title = 'Tải ảnh';
        link.href = url + '?download=1'; link.download = `image-${job.id}-${i + 1}.png`;
        const selection = node('label', null, 'video-select');
        const input = node('input'); input.type = 'checkbox'; input.dataset.imageKey = `${job.id}:${i}`;
        input.setAttribute('aria-label', `Chọn ảnh ${job.variant_index || 1}`);
        input.addEventListener('change', () => {
          if (input.checked) selectedImages.add(input.dataset.imageKey); else selectedImages.delete(input.dataset.imageKey);
          updateImageSelection();
        });
        selection.append(input, node('span', 'Chọn'));
        const expand = node('button', null, 'image-expand'); expand.type = 'button';
        expand.setAttribute('aria-label', `Phóng to ảnh ${job.variant_index || 1}`);
        expand.append(image);
        expand.addEventListener('click', () => {
          const large = imageViewer.querySelector('img'); large.src = url; large.alt = image.alt;
          imageViewer.showModal();
        });
        results.append(expand); downloads.append(selection, link);
      }
      if ((job.images || []).length) {
        // Opens the folded chat; its label and state are refreshed in renderImageChat.
        const edit = node('button', null, `secondary-button image-chat-open${inHistory ? ' history-btn' : ''}`);
        edit.append(node('span', 'Chỉnh sửa ảnh'));
        edit.title = 'Chỉnh sửa ảnh';
        edit.setAttribute('aria-label', edit.title);
        edit.type = 'button';
        edit.setAttribute('aria-expanded', 'false');
        edit.setAttribute('aria-controls', `image-chat-${job.id}`);
        edit.addEventListener('click', () => {
          const panel = card.querySelector('.image-chat');
          if (!panel) return;
          panel.hidden = !panel.hidden;
          edit.setAttribute('aria-expanded', String(!panel.hidden));
          edit.title = panel.hidden ? 'Chỉnh sửa ảnh' : 'Đóng chỉnh sửa';
          edit.setAttribute('aria-label', edit.title);
          edit.querySelector('span').textContent = edit.title;
          if (!panel.hidden) panel.querySelector('textarea')?.focus();
        });
        downloads.append(edit);
      }
      if (inHistory && !(job.images || []).length) downloads.append(jobSelection(job.id));
      if (inHistory) {
        let inputs = card.querySelector('.history-inputs');
        if (!inputs) {
          inputs = node('div', null, 'history-inputs');
          downloads.before(inputs);
        }
        renderHistoryInputs(inputs, job);
      } else card.querySelector('.history-inputs')?.remove();
      if (inHistory) {
        const delBtn = node('button', null, 'history-btn danger-btn');
        delBtn.type = 'button'; delBtn.title = 'Xóa ảnh'; delBtn.setAttribute('aria-label', delBtn.title);
        delBtn.innerHTML = '<svg width="20" height="20" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13M10 10v7m4-7v7"/></svg>';
        delBtn.addEventListener('click', async () => {
          if (!await confirmDelete('Xóa ảnh này cùng toàn bộ tệp của tác vụ? Không thể hoàn tác.', 'Xóa ảnh?')) return;
          delBtn.disabled = true;
          try {
            await api(`/api/jobs/${job.id}/delete`, {method: 'POST'});
            notice('history-status', `Đã xóa ảnh ${job.id.slice(0, 6)}.`);
            await pollOnce();
          } catch (error) { delBtn.disabled = false; notice('history-status', error.message, true); }
        });
        downloads.append(delBtn);
      }
      if (active) {
        const cancel = node('button', 'Hủy', 'cancel-job'); cancel.type = 'button';
        cancel.addEventListener('click', async () => {
          if (!await confirmDialog('Hủy tác vụ đang tạo ảnh?', {title: 'Hủy tác vụ?', ok: 'Hủy tác vụ', danger: true})) return;
          cancel.disabled = true;
          try { await api(`/api/jobs/${job.id}/cancel`, {method: 'POST'}); await pollOnce(); }
          catch (error) { cancel.disabled = false; notice('image-status', error.message, true); }
        });
        downloads.append(cancel);
      }
      card.imageSignature = signature;
    }
    renderJobProgress(card, job);
    renderImageChat(card, job, list);
  }
  const liveIds = new Set(newestFirst.filter(job => ['preparing', 'queued', 'running'].includes(job.status) || watchIds.includes(job.id)).map(job => job.id));
  finishGroups($('image-jobs'), newestFirst.filter(job => liveIds.has(job.id)));
  finishGroups($('image-history-grid'), newestFirst.filter(job => !liveIds.has(job.id) && job.status === 'done' && job.images?.length));
  updateImageSelection();
}

function renderJobs(list) {
  list = list.map(job => ['preparing', 'queued', 'running'].includes(job.status)
    ? {...job, videos: []} : job);
  for (const job of list) {
    if (['preparing', 'queued', 'running'].includes(job.status) && !watchIds.includes(job.id)) watchIds.push(job.id);
  }
  const availableDownloads = new Set(list.flatMap(job => (job.videos || []).map(url => {
    const match = url.match(/^\/api\/jobs\/([a-f0-9]{32})\/videos\/(\d+)$/);
    return match ? `${match[1]}:${match[2]}` : '';
  })));
  for (const key of selectedVideos) if (!availableDownloads.has(key)) selectedVideos.delete(key);
  updateDownloadSelection();
  const visible = list.filter(j => ['preparing', 'queued', 'running'].includes(j.status) || watchIds.includes(j.id));
  const alive = new Set(visible.map(j => j.id));
  for (const [id, card] of cards) if (!alive.has(id)) { card.remove(); cards.delete(id); }
  for (const job of visible) {
    let card = cards.get(job.id);
    if (!card) {
      card = $('job-template').content.firstElementChild.cloneNode(true);
      cards.set(job.id, card);
    }
    card.job = job; card.dataset.state = job.status;
    placeInGroup($('jobs'), card, job);
    const head = card.querySelector('.card-head');
    const title = head.querySelector('.card-title');
    title.replaceChildren(node('span', `Luồng ${job.variant_index || 1} · Video`));
    if (isAdmin && job.account_name) title.append(node('span', job.account_name, 'card-account'));
    head.title = [isAdmin ? job.account_name : '', job.prompt].filter(Boolean).join(' · ');
    head.tabIndex = job.prompt ? 0 : -1;
    const stage = card.querySelector('.stage-message');
    stage.textContent = job.status === 'done'
      ? (job.prompt_only ? shortMessage(job.message) || 'Đã tạo prompt (không tạo video).' : 'Tạo video hoàn tất.')
      : job.status === 'error' ? shortMessage(job.message, job.text) || 'Tạo video thất bại.'
      : job.status === 'running' ? shortMessage(job.message, job.text) || 'Đang tạo video...' : briefMessage(job.message);
    stage.title = job.message || '';
    const downloads = card.querySelector('.downloads');
    const active = ['preparing', 'queued', 'running'].includes(job.status);
    card.querySelector('.loading').setAttribute('aria-busy', String(active));
    function cancelJobButton() {
      const cancel = node('button', 'Hủy', 'cancel-job');
      cancel.type = 'button';
      cancel.addEventListener('click', async () => {
        if (!await confirmDialog('Hủy tác vụ đang tạo?', {title: 'Hủy tác vụ?', ok: 'Hủy tác vụ', danger: true})) return;
        cancel.disabled = true;
        try { await api(`/api/jobs/${job.id}/cancel`, {method: 'POST'}); await pollOnce(); }
        catch (error) { cancel.disabled = false; notice('form-status', error.message, true); }
      });
      return cancel;
    }
    const view = job;
    card.querySelector('.loading').hidden = Boolean(view.videos.length);
    renderVideoPreview(card, view);
    renderPromptResult(card, job);
    renderJobProgress(card, job);
    const downloadSignature = JSON.stringify([view.videos, job.video_revision, job.history_index, active]);
    if (card.downloadSignature !== downloadSignature) {
      if (view.videos.length) {
        const i = previewVideoIndex(job);
        const link = node('a');
        link.innerHTML = '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 3v12m-5-5 5 5 5-5M5 16v5h14v-5"/></svg>';
        link.append(node('span', 'Tải video'));
        link.setAttribute('aria-label', 'Tải video');
        link.title = 'Tải video';
        link.href = videoUrl(job, i) + '&download=1';
        card.querySelector('.downloads').replaceChildren(videoSelection(job.videos[i]), link);
      } else {
        card.querySelector('.downloads').replaceChildren();
      }
      if (active) card.querySelector('.downloads').append(cancelJobButton());
      card.downloadSignature = downloadSignature;
    }
  }
  finishGroups($('jobs'), visible);
  $('empty').hidden = [...cards.values()].some(card => !card.hidden);
  tick();
}

function statusLabel(status) {
  return status === 'error' ? 'Thất bại' : status === 'done' ? 'Hoàn tất' : status === 'running' ? 'Đang làm' : status === 'queued' ? 'Đang chờ' : status === 'preparing' ? 'Đang chuẩn bị' : status;
}

function countHistoryVideos(list) {
  return list.filter(job => job.videos?.length).length;
}

function formatBytes(bytes) {
  if (typeof bytes !== 'number' || !Number.isFinite(bytes) || bytes <= 0) return '';
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function renderHistory(list) {
  const finished = list.filter(job => ['done', 'error'].includes(job.status) && !watchIds.includes(job.id));
  const historyEntries = finished.filter(job => job.status === 'done' && job.videos?.length).map(job => {
    const index = previewVideoIndex(job);
    return index >= 0
      ? {...job, videos: [job.videos[index]], sizes: [job.sizes?.[index]], video_qa: [job.video_qa?.[index]], video_durations: [job.video_durations?.[index]]}
      : {...job, videos: [], sizes: [], video_qa: [], video_durations: []};
  });
  const totalVideos = countHistoryVideos(historyEntries);
  if ($('history-count')) $('history-count').textContent = totalVideos;
  if ($('history-total')) $('history-total').textContent = totalVideos;

  const visibleEntries = historyEntries
    .sort((a, b) => (Number(b.created_at) || 0) - (Number(a.created_at) || 0))
    .map(job => ({ key: job.id, job }));

  const aliveKeys = new Set(visibleEntries.map(e => e.key));
  for (const [k, card] of historyCards) {
    if (!aliveKeys.has(k)) { card.remove(); historyCards.delete(k); }
  }

  const anyVisible = visibleEntries.length > 0;
  if ($('history-empty')) $('history-empty').hidden = anyVisible;

  for (const entry of visibleEntries) {
    let card = historyCards.get(entry.key);
    const { job } = entry;
    if (!card) {
      card = node('article', null, 'card history-card');
      const stage = node('div', null, 'preview-stage history-stage');
      const error = node('div', null, 'history-error');
      error.setAttribute('role', 'status');
      error.append(node('strong', 'Tạo video thất bại'), node('p', null, 'stage-message'));
      stage.append(error);
      const actions = node('div', null, 'history-actions');
      const dlLink = node('a', null, 'history-btn primary-link');
      dlLink.innerHTML = '<svg width="20" height="20" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3v12m-4-4 4 4 4-4M5 16v4h14v-4"/></svg>';
      dlLink.title = 'Tải video';
      dlLink.setAttribute('aria-label', dlLink.title);

      const delBtn = node('button', null, 'history-btn danger-btn');
      delBtn.innerHTML = '<svg width="20" height="20" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13M10 10v7m4-7v7"/></svg>';
      delBtn.title = 'Xóa video';
      delBtn.setAttribute('aria-label', delBtn.title);
      delBtn.type = 'button';
      delBtn.addEventListener('click', async () => {
        if (!await confirmDelete('Xóa video này cùng toàn bộ tệp của tác vụ? Không thể hoàn tác.', 'Xóa video?')) return;
        delBtn.disabled = true;
        try {
          await api(`/api/jobs/${job.id}/delete`, { method: 'POST' });
          watchIds = watchIds.filter(id => id !== job.id);
          notice('history-status', `Đã xóa video ${job.id.slice(0, 6)}.`);
          await pollOnce();
        } catch (err) {
          notice('history-status', err.message, true);
          delBtn.disabled = false;
        }
      });

      const selection = node('span', null, 'download-selection');
      actions.append(selection, dlLink, delBtn);
      card.append(stage, node('div', null, 'history-inputs'),
                  node('time', null, 'history-created'), actions);
      historyCards.set(entry.key, card);
    }
    card.job = job;
    renderHistoryInputs(card.querySelector('.history-inputs'), job);
    placeInGroup($('history-grid'), card, job);
    const downloadKey = job.videos[previewVideoIndex(job)] || '';
    const mark = downloadKey || `fail:${job.id}`;
    if (card.selectionUrl !== mark) {
      card.querySelector('.download-selection').replaceChildren(downloadKey ? videoSelection(downloadKey) : jobSelection(job.id));
      card.selectionUrl = mark;
    }
    const error = card.querySelector('.history-error');
    error.hidden = job.status !== 'error' || Boolean(job.videos.length);
    error.querySelector('.stage-message').textContent = shortMessage(job.message, job.text) || 'Không có thông tin nguyên nhân lỗi.';
    error.querySelector('.stage-message').title = job.message || '';
    renderVideoPreview(card, job);
    card.dataset.state = job.status;
    card.setAttribute('aria-label', `Video luồng ${job.variant_index || 1}`);
    const created = card.querySelector('.history-created');
    const date = new Date(Number(job.created_at) * 1000);
    created.hidden = !job.created_at || !Number.isFinite(date.getTime());
    if (!created.hidden) {
      created.dateTime = date.toISOString();
      created.textContent = `Tạo lúc ${shortTime(job.created_at)}`;
      created.title = date.toLocaleString('vi-VN');
    }
    card.querySelector('.danger-btn').disabled = ['preparing', 'queued', 'running'].includes(job.status);
    card.hidden = false;
  }
  finishGroups($('history-grid'), visibleEntries.map(entry => entry.job));
  updateDownloadSelection();
}

function meter(cell, percent, label) {
  if (typeof percent !== 'number' || !Number.isFinite(percent) || percent < 0 || percent > 100) return;
  const track = node('div', null, 'quota-track');
  track.style.setProperty('--quota-color', `hsl(${percent * 1.2} 65% 42%)`);
  track.setAttribute('role', 'progressbar');
  track.setAttribute('aria-valuemin', '0');
  track.setAttribute('aria-valuemax', '100');
  track.setAttribute('aria-valuenow', String(percent));
  track.setAttribute('aria-label', label);
  track.title = `${percent}% token còn lại`;
  track.setAttribute('aria-valuetext', `${percent}% còn lại`);
  const fill = node('div', null, 'quota-fill');
  fill.style.width = `${percent}%`;
  if (percent === 0) track.dataset.level = 'empty';
  track.append(fill);
  cell.append(track);
}
let accountsPage = 1, accountsPageSize = 20;
function filteredAccounts() {
  const query = $('account-search').value.trim().toLocaleLowerCase();
  const filter = $('account-filter').value;
  return settings.accounts.filter(account => `${account.email || ''} ${account.name || ''}`.toLocaleLowerCase().includes(query)
    && (filter === 'all' || (filter === 'enabled' ? account.enabled
      : account.stale || account.usage_error || account.invite_error || account.video_check?.status === 'no')));
}
for (const id of ['account-search', 'account-filter']) $(id).addEventListener('input', () => { accountsPage = 1; paginateAccounts(); });
function paginateAccounts() {
  const accounts = filteredAccounts();
  for (const row of accountRows.values()) row.hidden = true;
  $('account-no-match').hidden = accounts.length > 0;
  const pages = Math.max(1, Math.ceil(accounts.length / accountsPageSize));
  accountsPage = Math.min(accountsPage, pages);
  const start = (accountsPage - 1) * accountsPageSize;
  accounts.forEach((account, index) => {
    accountRows.get(account.id).hidden = index < start || index >= start + accountsPageSize;
  });
  $('accounts-range').textContent = `Hiển thị ${accounts.length ? start + 1 : 0}–${Math.min(start + accountsPageSize, accounts.length)} / ${accounts.length}`;
  $('accounts-page-label').textContent = `Trang ${accountsPage} / ${pages}`;
  $('accounts-first').disabled = $('accounts-prev').disabled = accountsPage === 1;
  $('accounts-last').disabled = $('accounts-next').disabled = accountsPage === pages;
}
$('accounts-page-size').addEventListener('change', event => {
  const custom = event.target.value === 'custom';
  $('accounts-custom-size').hidden = !custom;
  accountsPageSize = custom ? Number($('accounts-custom-size').value) : Number(event.target.value);
  if (!Number.isInteger(accountsPageSize) || accountsPageSize < 1 || accountsPageSize > 500) accountsPageSize = 20;
  accountsPage = 1;
  paginateAccounts();
  if (custom) $('accounts-custom-size').focus();
});
$('accounts-custom-size').addEventListener('input', event => {
  const size = Number(event.target.value);
  if (!Number.isInteger(size) || size < 1 || size > 500) return;
  accountsPageSize = size;
  accountsPage = 1;
  paginateAccounts();
});
for (const action of ['first', 'prev', 'next', 'last']) {
  $(`accounts-${action}`).addEventListener('click', () => {
    const pages = Math.max(1, Math.ceil(filteredAccounts().length / accountsPageSize));
    accountsPage = action === 'first' ? 1 : action === 'last' ? pages
      : Math.max(1, Math.min(pages, accountsPage + (action === 'next' ? 1 : -1)));
    paginateAccounts();
  });
}
let statsAccountId = null, statsRequest = 0;
const statsDialog = $('account-stats-dialog');
function setAccountStatsDates() {
  const preset = $('account-stats-range').value;
  if (preset === 'custom') return;
  const today = new Date(Date.now() + 7 * 3600000).toISOString().slice(0, 10);
  const start = new Date(`${today}T00:00:00Z`);
  if (preset === 'month') start.setUTCDate(1);
  else start.setUTCDate(start.getUTCDate() - Number(preset) + 1);
  $('account-stats-start').value = start.toISOString().slice(0, 10);
  $('account-stats-end').value = today;
}
function openAccountStats(id) {
  statsAccountId = id;
  const account = settings.accounts.find(account => account.id === id);
  $('account-stats-email').textContent = account.email || account.name;
  $('account-stats-content').replaceChildren();
  setAccountStatsDates();
  statsDialog.showModal();
  loadAccountStats();
}
$('account-stats-close').addEventListener('click', () => statsDialog.close());
statsDialog.addEventListener('close', () => { statsRequest++; });
$('account-stats-range').addEventListener('change', () => {
  setAccountStatsDates();
  if ($('account-stats-range').value !== 'custom') loadAccountStats();
});
for (const id of ['account-stats-start', 'account-stats-end']) $(id).addEventListener('input', () => { $('account-stats-range').value = 'custom'; });
$('account-stats-form').addEventListener('submit', event => { event.preventDefault(); loadAccountStats(); });
async function loadAccountStats() {
  const seq = ++statsRequest;
  const content = $('account-stats-content');
  const start = $('account-stats-start').value, end = $('account-stats-end').value;
  if (!start || !end || start > end) { notice('account-stats-status', 'Chọn ngày bắt đầu không sau ngày kết thúc.', true); return; }
  content.setAttribute('aria-busy', 'true');
  notice('account-stats-status', 'Đang tải thống kê…');
  try {
    const data = await api(`/api/accounts/${encodeURIComponent(statsAccountId)}/analytics?${new URLSearchParams({start, end})}`);
    if (seq !== statsRequest || !statsDialog.open) return;
    const summary = node('p', `${data.total.video} video · ${data.total.image} ảnh`, 'account-stats-total');
    const legend = node('div', null, 'account-chart-legend');
    for (const [kind, label] of [['video', 'Video'], ['image', 'Ảnh']]) {
      const key = node('span', label); key.dataset.kind = kind; legend.append(key);
    }
    const max = Math.max(1, ...data.periods.flatMap(row => [row.video, row.image]));
    const ceiling = Math.ceil(max / 4) * 4;
    const chart = node('div', null, 'account-chart');
    const axis = node('div', null, 'account-chart-axis');
    for (let tick = 4; tick >= 0; tick--) axis.append(node('span', String(ceiling * tick / 4)));
    axis.setAttribute('aria-hidden', 'true');
    const scroll = node('div', null, 'account-chart-scroll');
    scroll.tabIndex = 0; scroll.setAttribute('role', 'region'); scroll.setAttribute('aria-label', 'Biểu đồ số tệp hoàn tất theo ngày, giờ Việt Nam');
    const plot = node('div', null, 'account-chart-plot');
    const readout = node('p', 'Rê chuột hoặc dùng Tab trên cột để xem số lượng.', 'account-chart-readout');
    readout.setAttribute('role', 'status');
    const table = node('table');
    table.append(node('caption', 'Số tệp hoàn tất mỗi ngày · UTC+7'));
    const head = node('tr');
    for (const label of ['Ngày', 'Video', 'Ảnh']) { const th = node('th', label); th.scope = 'col'; head.append(th); }
    const thead = node('thead'); thead.append(head); table.append(thead);
    const body = node('tbody');
    data.periods.forEach((row, index) => {
      const column = node('div', null, 'account-chart-column');
      const bars = node('div', null, 'account-chart-bars');
      for (const [kind, label] of [['video', 'Video'], ['image', 'Ảnh']]) {
        const hit = node('button', null, 'account-chart-hit'); hit.type = 'button';
        hit.title = `${row.date} · ${label}: ${row[kind]}`;
        hit.setAttribute('aria-label', hit.title);
        const bar = node('span', null, 'account-chart-bar'); bar.dataset.kind = kind;
        bar.style.height = `${row[kind] / ceiling * 100}%`;
        hit.append(bar);
        const show = () => { readout.textContent = `${row.date} · ${row.video} video · ${row.image} ảnh (UTC+7)`; };
        hit.addEventListener('pointerenter', show); hit.addEventListener('focus', show); hit.addEventListener('click', show);
        bars.append(hit);
      }
      column.append(bars, node('span', row.date.slice(8) + '/' + row.date.slice(5, 7), 'account-chart-date'));
      if (index === data.periods.length - 1) column.append(node('small', `Video ${row.video} · Ảnh ${row.image}`, 'account-chart-end'));
      plot.append(column);
      const tr = node('tr');
      const day = node('th', row.date); day.scope = 'row';
      tr.append(day, node('td', String(row.video)), node('td', String(row.image))); body.append(tr);
    });
    table.append(body);
    const details = node('details', null, 'account-stats-table');
    details.append(node('summary', 'Xem bảng dữ liệu'), table);
    scroll.append(plot); chart.append(axis, scroll);
    content.replaceChildren(summary, legend, chart, readout, details);
    notice('account-stats-status', data.total.video || data.total.image ? `${data.start} — ${data.end} · UTC+7` : 'Không có tệp hoàn tất trong khoảng đã chọn.');
  } catch (error) {
    if (seq === statsRequest) notice('account-stats-status', `Không tải được thống kê: ${error.message}`, true);
  } finally { if (seq === statsRequest) content.setAttribute('aria-busy', 'false'); }
}
function renderAccounts(data, resetInputs = false) {
  settings = data;
  const held = $('held-video-slots');
  const heldKey = JSON.stringify(data.held_video_slots || []);
  if (held.dataset.key !== heldKey && !held.querySelector('button:disabled')) {
    held.dataset.key = heldKey;
    held.replaceChildren();
    for (const job of data.held_video_slots || []) {
      const row = node('p', `Muse ${job.account_name} · ${job.id.slice(0, 6)}: kết quả chưa rõ, vẫn giữ lượt. `);
      const button = node('button', 'Xác nhận đã dừng trên Muse', 'secondary-button'); button.type = 'button';
      button.addEventListener('click', async () => {
        button.disabled = true;
        try {
          if (!await confirmDialog('Chỉ nhả lượt sau khi đã kiểm tra tác vụ trên Muse thực sự kết thúc. Nhả sớm có thể vượt giới hạn video đồng thời.',
            {title: 'Xác nhận tác vụ Muse đã dừng?', ok: 'Đã kiểm tra, nhả lượt'})) return;
          await api(`/api/admin/video-slots/${job.id}/release`, {method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({confirmed_stopped: true})});
          notice('muse-limit-status', 'Đã nhả lượt Muse.');
          held.dataset.key = '';
        } catch (error) { notice('muse-limit-status', error.message, true); }
        finally { button.disabled = false; }
      });
      row.append(button); held.append(row);
    }
  }
  $('account-count').textContent = data.accounts.length;
  const ids = new Set(data.accounts.map(a => a.id));
  for (const [id,row] of accountRows) if (!ids.has(id)) { row.remove(); accountRows.delete(id); }
  for (const [index, account] of data.accounts.entries()) {
    let row = accountRows.get(account.id);
    if (!row) {
      row = node('tr', null, 'account-row');
      const numCell = node('td', null, 'account-number');
      numCell.append(node('span', String(index + 1).padStart(2, '0'), 'index-pill'));

      const identity = node('td', null, 'identity-cell');
      const idTop = node('div', null, 'identity-top');
      const avatar = node('span', null, 'identity-avatar');
      const idText = node('div', null, 'identity-text');
      const emailStrong = node('strong', null, 'identity-email');
      const subName = node('p', null, 'identity-name field-note');
      idText.append(emailStrong, subName);

      const enabled = node('input'); enabled.type = 'checkbox'; enabled.className = 'account-enabled';
      enabled.setAttribute('aria-label', `Cho phép tạo video: ${account.email || account.name}`);
      const toggleLabel = node('label', null, 'switch-label');
      toggleLabel.append(enabled, node('span', null, 'switch-slider'), node('span', 'Đang bật', 'switch-text'));
      enabled.addEventListener('change', () => {
        toggleLabel.querySelector('.switch-text').textContent = enabled.checked ? 'Đang bật' : 'Đang tắt';
        saveSettings();
      });
      idTop.append(avatar, idText, toggleLabel);

      identity.append(idTop);

      const actions = node('td', null, 'account-actions');
      const login = node('button', 'Đăng nhập', 'secondary-button account-login');
      login.type = 'button';
      login.addEventListener('click', () => loginAccount(login, account.id));
      const remove = node('button', 'Xóa', 'secondary-button account-delete');
      remove.type = 'button';
      remove.addEventListener('click', () => deleteAccount(remove, account.id));
      const videoCheck = node('button', 'Kiểm tra tạo video', 'secondary-button account-video-check');
      videoCheck.type = 'button';
      videoCheck.addEventListener('click', () => checkVideoAbility(videoCheck, account.id));
      const stats = node('button', 'Thống kê', 'secondary-button account-stats');
      stats.type = 'button';
      stats.addEventListener('click', () => openAccountStats(account.id));
      const actionList = node('div', null, 'account-action-list');
      actionList.append(stats, login, videoCheck, remove);
      actions.append(actionList);
      const inviteCell = node('td', null, 'invite-cell');
      const inviteWarning = node('span', null, 'account-invite-warning');
      const warningButton = node('button', '!', 'account-invite-warning-button');
      warningButton.type = 'button'; warningButton.setAttribute('aria-label', 'Thông báo cập nhật mã invite');
      const warningText = node('span', null, 'account-invite-error');
      warningText.id = `invite-warning-${account.id}`; warningText.setAttribute('role', 'tooltip');
      warningButton.setAttribute('aria-describedby', warningText.id);
      warningButton.addEventListener('keydown', event => {
        if (event.key === 'Escape') { inviteWarning.dataset.dismissed = 'true'; event.stopPropagation(); }
      });
      for (const event of ['pointerenter', 'focusin']) inviteWarning.addEventListener(event, () => {
        delete inviteWarning.dataset.dismissed;
        const rect = warningButton.getBoundingClientRect();
        warningText.style.left = `${Math.max(8, Math.min(rect.right - 230, innerWidth - 238))}px`;
        warningText.style.top = `${Math.max(8, Math.min(rect.bottom, innerHeight - warningText.offsetHeight - 8))}px`;
      });
      inviteWarning.append(warningButton, warningText);
      const inviteLine = node('div', null, 'account-invite-line');
      inviteLine.append(node('p', null, 'account-invite field-note'), inviteWarning);
      inviteCell.append(inviteLine);
      row.append(numCell, identity, node('td', null, 'balance-cell'), inviteCell, actions);
      accountRows.set(account.id, row); $('accounts').append(row);
      row.fresh = true;
    }
    row.querySelector('.index-pill').textContent = String(index + 1).padStart(2, '0');
    if (row.fresh || resetInputs) {
      row.querySelector('.account-enabled').checked = account.enabled;
      row.fresh = false;
    }
    const login = row.querySelector('.account-login');
    login.disabled = login.dataset.pending === 'true' || account.login_pending || account.busy || !account.email;
    login.textContent = login.dataset.pending === 'true' || account.login_pending ? 'Đang đăng nhập…' : 'Đăng nhập';
    login.title = !account.email ? 'Thêm email trước khi đăng nhập' : account.busy ? 'Chờ tác vụ tài khoản hoàn tất' : `Đăng nhập lại ${account.email}`;
    const videoCheck = row.querySelector('.account-video-check');
    videoCheck.disabled = videoCheck.dataset.pending === 'true' || account.video_checking || account.login_pending || !account.email;
    videoCheck.textContent = account.video_checking ? 'Đang kiểm tra…' : 'Kiểm tra tạo video';
    videoCheck.title = 'Gửi: Hãy tạo video con mèo đi trong 3s — chờ video thật, có sử dụng lượt tạo video';
    const remove = row.querySelector('.account-delete');
    remove.disabled = deletingAccount || savingSettings || account.busy || account.login_pending;
    remove.title = `Gỡ ${account.email || account.name} khỏi ứng dụng`;
    remove.setAttribute('aria-label', remove.title);
    const signature = JSON.stringify(account);
    if (row.signature === signature) continue;
    row.signature = signature;
    const [number, identity, balance] = row.children;
    const plan = node('div', null, 'balance-summary');
    const displayEmail = account.email || account.name || '?';
    identity.querySelector('.identity-avatar').textContent = displayEmail[0].toUpperCase();
    identity.querySelector('.identity-email').textContent = displayEmail;
    identity.querySelector('.identity-email').title = displayEmail;
    const invite = account.invite;
    const code = typeof invite?.code === 'string' ? invite.code : '';
    const remaining = invite?.uses_remaining;
    row.querySelector('.account-invite').textContent = code
      ? `Mã invite: ${code}${Number.isInteger(remaining) && remaining >= 0 ? ` · Còn ${remaining} lượt` : ''}`
      : 'Chưa có mã invite';
    const inviteError = row.querySelector('.account-invite-error');
    inviteError.textContent = account.invite_error || '';
    row.querySelector('.account-invite-warning').hidden = !account.invite_error;
    identity.querySelector('.switch-text').textContent = account.enabled ? 'Đang bật' : 'Đang tắt';
    const subName = identity.querySelector('.identity-name');
    if (account.email && account.name && account.name !== account.email) {
      subName.textContent = account.name; subName.hidden = false;
    } else if (!account.email) {
      subName.textContent = 'Chưa có email'; subName.hidden = false;
    } else {
      subName.textContent = ''; subName.hidden = true;
    }
    balance.replaceChildren(plan);
    const rawTopup = typeof account.subscription?.topupRowValueLabel === 'string' ? account.subscription.topupRowValueLabel : '';
    const match = rawTopup.match(/^(\d+(?:\.\d+)?)%\s*used\s*\(([^)]+)\)\s*$/i);
    if (match && Number(match[1]) <= 100) {
      const remaining = Number((100 - Number(match[1])).toFixed(2));
      const leftText = match[2].replace(/\s+left$/i, '');
      const credit = node('div', null, 'quota-head');
      credit.append(node('strong', leftText, 'token-chip'), node('span', `${remaining}% còn lại`, 'field-note'));
      plan.append(credit);
      meter(plan, remaining, `${displayEmail}: token còn lại`);
    } else {
      plan.append(node('span', rawTopup || 'Chưa có dữ liệu token', 'field-note'));
    }
    const status = node('div', null, 'balance-status');
    if (account.stale) {
      const stale = node('span', 'Chưa cập nhật', 'balance-note field-note');
      stale.title = 'Dữ liệu cũ · đang chờ cập nhật';
      status.append(stale);
    }
    if (account.usage_error) {
      const error = node('p', account.usage_error, 'usage-error field-note');
      error.dataset.error = 'true';
      balance.append(error);
    }
    status.append(videoStatusNode(account));
    balance.append(status);

  }
  paginateAccounts();
  if (data.error) notice('config-status',data.error,true);
}
function shortTime(seconds) {
  return new Date(seconds * 1000).toLocaleString('vi-VN', {hour: '2-digit', minute: '2-digit', day: '2-digit', month: '2-digit'});
}
function videoStatusNode(account) {
  // Only Có / Không; details stay in the tooltip.
  const check = account.video_check;
  const yes = check?.status === 'yes';
  const text = account.video_checking ? 'Tạo video: đang kiểm tra…'
    : check ? `Tạo video: ${yes ? 'Có' : 'Không'}` : 'Tạo video: chưa kiểm tra';
  const line = node('p', text, 'video-status field-note');
  line.dataset.status = account.video_checking ? 'checking' : check ? (yes ? 'yes' : 'no') : 'none';
  if (check && !yes) line.dataset.error = 'true';
  if (check?.checked_at) line.title = `Kiểm tra lúc ${shortTime(check.checked_at)}${check.detail ? ` · ${check.detail}` : ''}`;
  return line;
}
async function checkVideoAbility(button, accountId) {
  button.dataset.pending = 'true'; button.disabled = true;
  try {
    const result = await api(`/api/accounts/${accountId}/video-check`, {method: 'POST'});
    notice('account-status', result.message);
    await pollOnce();
  } catch (error) { notice('account-status', error.message, true); }
  finally { button.dataset.pending = 'false'; button.disabled = false; }
}
let savingSettings = false, saveSettingsAgain = false, deletingAccount = false;
async function deleteAccount(button, accountId) {
  if (deletingAccount || savingSettings) return;
  const account = settings.accounts.find(a => a.id === accountId);
  if (!account || account.busy || account.login_pending) return;
  if (!await confirmDialog(`Gỡ ${account.email || account.name} khỏi ứng dụng? Tài khoản Muse, file session và video đã tạo vẫn được giữ lại.`, {title: 'Gỡ tài khoản?', ok: 'Gỡ tài khoản', danger: true})) return;
  deletingAccount = true;
  button.disabled = true;
  button.textContent = 'Đang xóa…';
  $('save-config').disabled = true;
  try {
    const data = await api(`/api/accounts/${encodeURIComponent(accountId)}/delete`, {method: 'POST'});
    renderAccounts(data);
    notice('account-status', 'Đã gỡ tài khoản khỏi ứng dụng.');
  } catch (error) { notice('account-status', error.message, true); }
  finally {
    deletingAccount = false;
    button.textContent = 'Xóa';
    $('save-config').disabled = false;
    renderAccounts(settings);
    if (saveSettingsAgain) { saveSettingsAgain = false; saveSettings(); }
  }
}
async function saveSettings() {
  if (deletingAccount) { saveSettingsAgain = true; return; }
  if (savingSettings) { saveSettingsAgain = true; return; }
  savingSettings = true;
  const statusId = $('accounts-panel').hidden ? 'config-status' : 'account-status';
  notice(statusId, 'Đang lưu…');
  $('save-config').disabled = true;
  try {
    const payload = {workers:Number($('workers').value),videos_per_muse:Number($('videos_per_muse').value),count:Number($('count').value),columns:0,size:Number($('size').value),prompt:settings.prompt || '',
      accounts:settings.accounts.map(a => {
        const row = accountRows.get(a.id);
        return {id:a.id, name:a.name, email:a.email || '', enabled:row.querySelector('.account-enabled').checked};
      })};
    const data = await api('/api/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
    renderAccounts(data); notice(statusId,'Đã lưu app_config.json trên máy.');
  } catch(error) { notice(statusId,error.message,true); }
  finally {
    savingSettings = false;
    $('save-config').disabled = false;
    if (saveSettingsAgain) { saveSettingsAgain = false; saveSettings(); }
  }
}
$('save-config').addEventListener('click', saveSettings);
$('muse-limit-form').addEventListener('submit', async event => {
  event.preventDefault();
  const button = event.currentTarget.querySelector('button');
  button.disabled = true;
  try {
    const data = await api('/api/config', {method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({videos_per_muse: Number($('videos_per_muse').value)})});
    $('videos_per_muse').value = data.videos_per_muse;
    renderAccounts(data);
    notice('muse-limit-status', `Đã lưu: mỗi Muse tối đa ${data.videos_per_muse} video đồng thời.`);
  } catch (error) { notice('muse-limit-status', error.message, true); }
  finally { button.disabled = false; }
});

function appendLoginLog(message, status = 'info') {
  const list = $('login-log-list');
  const row = node('li', null, 'login-log-entry');
  row.dataset.status = status;
  const time = node('time', new Date().toLocaleTimeString('vi-VN'));
  time.dateTime = new Date().toISOString();
  row.append(time, node('span', {info: 'Đang xử lý', success: 'Thành công', warning: 'Chờ OTP', error: 'Lỗi'}[status]), node('span', message));
  list.append(row);
  // ponytail: keep 100 entries in this tab; add server storage if persistent history is needed.
  while (list.children.length > 100) list.firstElementChild.remove();
  $('login-log-empty').hidden = true;
  list.parentElement.scrollTop = list.parentElement.scrollHeight;
}
$('clear-login-log').addEventListener('click', () => {
  $('login-log-list').replaceChildren();
  $('login-log-empty').hidden = false;
});

function parseLoginEmails(text) {
  const seen = new Set();
  const emails = [];
  for (const part of String(text || '').split(/[\s,;]+/)) {
    const email = part.trim();
    if (!email || seen.has(email.toLowerCase())) continue;
    seen.add(email.toLowerCase());
    emails.push(email);
  }
  return emails;
}

function otpQueueRow(email, accountId = null) {
  const key = email.toLowerCase();
  let row = $('otp-queue').querySelector(`tr[data-email="${CSS.escape(key)}"]`);
  if (row) return row;
  row = node('tr');
  row.dataset.email = key;
  const mailCell = node('td', email);
  const otp = node('input');
  otp.type = 'text';
  otp.inputMode = 'numeric';
  otp.maxLength = 6;
  otp.autocomplete = 'one-time-code';
  otp.placeholder = '6 chữ số';
  otp.setAttribute('aria-label', `OTP ${email}`);
  otp.pattern = '[0-9]{6}';
  const otpCell = node('td');
  otpCell.append(otp);
  const send = node('button', 'Gửi', 'secondary-button');
  send.type = 'button';
  otp.required = true;
  send.addEventListener('click', () => {
    if (otp.reportValidity()) loginAccount(send, accountId, email, otp.value.trim());
  });
  otp.addEventListener('keydown', event => {
    if (event.key === 'Enter') { event.preventDefault(); send.click(); }
  });
  const sendCell = node('td');
  sendCell.append(send);
  row.append(mailCell, otpCell, sendCell);
  $('otp-queue').append(row);
  $('otp-queue-empty').hidden = true;
  return row;
}

function removeOtpQueueRow(email) {
  $('otp-queue').querySelector(`tr[data-email="${CSS.escape(email.toLowerCase())}"]`)?.remove();
  $('otp-queue-empty').hidden = $('otp-queue').children.length > 0;
}

async function loginAccount(button, accountId = null, emailOverride = null, otpOverride = null) {
  if (button.dataset.pending === 'true') return;
  const account = settings.accounts.find(a => a.id === accountId);
  const email = emailOverride || (accountId === null ? '' : account?.email);
  if (!email) return;
  const otp = (otpOverride || '').trim();
  button.dataset.pending = 'true';
  button.disabled = true;
  const isOtp = otpOverride !== null;
  const defaultLabel = isOtp ? 'Gửi' : accountId === null ? 'Thêm danh sách' : 'Đăng nhập';
  button.textContent = otp ? 'Đang xác nhận OTP…' : 'Đang đăng nhập…';
  const message = otp ? `Đang xác nhận OTP cho ${email}…` : `Đang đăng nhập ${email}…`;
  notice('account-status', message);
  appendLoginLog(message);
  try {
    const body = accountId === null ? {email} : {};
    if (otp) body.otp = otp;
    const res = await api(accountId === null ? '/api/accounts/login-email' : `/api/accounts/${encodeURIComponent(accountId)}/login`, {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(body)
    });
    if (res.status === 'otp_required') {
      const row = otpQueueRow(email, accountId);
      if (button.id !== 'send-otp-btn') row.querySelector('input').focus();
      notice('account-status', res.message, true);
      appendLoginLog(`${email}: ${res.message}`, 'warning');
      return true;
    }
    removeOtpQueueRow(email);
    notice('account-status', res.message);
    appendLoginLog(`${email}: ${res.message}`, 'success');
    renderAccounts(await api('/api/config'));
    return true;
  } catch(error) {
    notice('account-status', error.message, true);
    appendLoginLog(`${email}: ${error.message}`, 'error');
    return false;
  }
  finally {
    delete button.dataset.pending;
    if (button.id !== 'send-otp-btn') {
      button.textContent = defaultLabel;
      const current = settings.accounts.find(a => a.id === accountId);
      button.disabled = !isOtp && accountId !== null && (!current?.email || current.busy || current.login_pending);
    }
  }
}
$('login-email-form').addEventListener('submit', async event => {
  event.preventDefault();
  const button = $('send-otp-btn');
  if (button.disabled) return;
  const input = $('login-email-list');
  const emails = parseLoginEmails(input.value);
  if (!emails.length) {
    notice('account-status', 'Nhập ít nhất một email.', true);
    return;
  }
  button.disabled = true;
  input.readOnly = true;
  const failed = [];
  try {
    for (const email of emails) {
      if (!await loginAccount(button, null, email)) failed.push(email);
    }
    input.value = failed.join('\n');
  } finally {
    input.readOnly = false;
    button.disabled = false;
    button.textContent = 'Thêm danh sách';
  }
});
$('refresh-all').addEventListener('click', async () => {
  $('refresh-all').disabled = true;
  try { for (const a of settings.accounts) await api(`/api/accounts/${a.id}/refresh`,{method:'POST'}); notice('account-status','Đã xếp lịch cập nhật từng tài khoản.'); }
  catch(error) { notice('account-status',error.message,true); }
  finally { $('refresh-all').disabled = false; }
});
function updateHistorySummary() {
  // finishGroups already orders both histories newest first.
  const image = historyKind === 'image';
  const count = $(image ? 'image-history-grid' : 'history-grid').querySelectorAll('.card').length;
  const kind = image ? 'ảnh' : 'video';
  $('history-summary').textContent = count ? `${count} ${kind}` : `Chưa có ${kind}`;
  updateDownloadSelection();
}

const selectedAudio = new Set();
let audioDeleting = false, audioRefreshSeq = 0;
let audioVoicesLoaded = false, audioVoicesLoading = false, audioPreview = null, audioPreviewButton = null;
function updateAudioCount() {
  $('audio-text-count').textContent = `${$('audio-text').value.length}/2000`;
}
$('audio-text').addEventListener('input', updateAudioCount);
updateAudioCount();
function resetAudioPreviewButton() {
  if (!audioPreviewButton) return;
  audioPreviewButton.querySelector('.audio-voice-play-icon').textContent = '▶';
  audioPreviewButton.lastChild.textContent = 'Nghe';
  audioPreviewButton = null;
}
function filterAudioVoices() {
  const query = $('audio-voice-search').value.trim().toLocaleLowerCase('vi');
  let shown = 0;
  $('audio-voice-list').querySelectorAll('.audio-voice').forEach(item => {
    const match = !query || item.dataset.name.includes(query);
    item.hidden = !match;
    if (match) shown++;
  });
  if (audioPreviewButton?.closest('.audio-voice')?.hidden) { audioPreview.pause(); resetAudioPreviewButton(); }
  const total = $('audio-voice-list').children.length;
  $('audio-voices-status').textContent = query ? `${shown}/${total} giọng.` : `${total} giọng từ API.`;
}
$('audio-voice-search').addEventListener('input', filterAudioVoices);
async function loadAudioVoices() {
  if (audioVoicesLoaded || audioVoicesLoading) return;
  audioVoicesLoading = true;
  try {
    const data = await api('/api/audio/voices');
    const list = $('audio-voice-list');
    list.replaceChildren();
    (data.voices || []).forEach((voice, index) => {
      const item = node('label', null, 'audio-voice');
      item.dataset.name = voice.name.toLocaleLowerCase('vi');
      const input = node('input'); input.type = 'radio'; input.name = 'audio-voice'; input.value = String(voice.index);
      if (!index) input.checked = true;
      const play = node('button', null, 'text-button audio-voice-play'); play.type = 'button';
      const icon = node('span', '▶', 'audio-voice-play-icon'); icon.setAttribute('aria-hidden', 'true');
      play.append(icon, document.createTextNode('Nghe'));
      play.addEventListener('click', event => {
        event.preventDefault();
        if (!audioPreview) {
          audioPreview = node('audio'); audioPreview.hidden = true; document.body.append(audioPreview);
          audioPreview.addEventListener('ended', resetAudioPreviewButton);
          audioPreview.addEventListener('error', () => { if (audioPreview.error) resetAudioPreviewButton(); });
        }
        if (audioPreviewButton === play) { audioPreview.pause(); resetAudioPreviewButton(); return; }
        audioPreview.pause();
        resetAudioPreviewButton();
        audioPreview.src = voice.preview;
        audioPreviewButton = play;
        icon.textContent = '■'; play.lastChild.textContent = 'Dừng';
        audioPreview.play().catch(() => { if (audioPreviewButton === play) resetAudioPreviewButton(); });
      });
      item.append(input, node('span', voice.name), play);
      list.append(item);
    });
    audioVoicesLoaded = list.children.length > 0;
    filterAudioVoices();
    if (!audioVoicesLoaded) $('audio-voices-status').textContent = 'Không có giọng.';
  } catch (error) {
    $('audio-voices-status').textContent = error.message;
  } finally { audioVoicesLoading = false; }
}
function updateAudioSelection() {
  const inputs = [...$('audio-jobs').querySelectorAll('.audio-card-select input')];
  const available = inputs.filter(input => !input.disabled);
  const all = available.length > 0 && available.every(input => input.checked);
  $('audio-select-all').disabled = audioDeleting || !available.length;
  $('audio-select-all').setAttribute('aria-pressed', String(all));
  $('audio-select-all').textContent = all ? 'Bỏ chọn tất cả' : 'Chọn tất cả';
  $('audio-delete-selected').disabled = audioDeleting || !selectedAudio.size;
  $('audio-delete-selected').textContent = selectedAudio.size ? `Xóa đã chọn (${selectedAudio.size})` : 'Xóa đã chọn';
  $('audio-selection-summary').textContent = selectedAudio.size ? `Đã chọn ${selectedAudio.size}/${available.length} audio` : 'Chưa chọn audio.';
}
function renderAudioJobs(list) {
  const grid = $('audio-jobs');
  const existing = new Map([...grid.children].map(card => [card.dataset.jobId, card]));
  for (const job of list) {
    let card = existing.get(job.id);
    if (!card) {
      card = node('article', null, 'card audio-card'); card.dataset.jobId = job.id;
      const head = node('div', null, 'audio-card-head');
      const selection = node('label', null, 'video-select audio-card-select');
      const input = node('input'); input.type = 'checkbox'; input.setAttribute('aria-label', 'Chọn audio để xóa');
      input.addEventListener('change', () => {
        if (input.checked) selectedAudio.add(job.id); else selectedAudio.delete(job.id);
        updateAudioSelection();
      });
      selection.append(input, node('span', 'Chọn xóa'));
      head.append(node('h3', '', 'audio-card-title'), selection);
      const textBox = node('div', null, 'audio-text-box');
      const text = node('p', '', 'audio-card-text'); text.tabIndex = 0;
      const copy = node('button', null, 'audio-text-copy'); copy.type = 'button';
      copy.title = 'Sao chép nội dung'; copy.setAttribute('aria-label', copy.title);
      copy.innerHTML = '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><g class="copy-icon"><rect x="8" y="8" width="12" height="12" rx="2"/><path d="M16 8V5a2 2 0 0 0-2-2H5a2 2 0 0 0-2 2v9a2 2 0 0 0 2 2h3"/></g><path class="copy-check" d="m5 12 4 4L19 6"/></svg>';
      const copied = node('span', '', 'sr-only'); copied.setAttribute('role', 'status');
      let copyTimer;
      copy.addEventListener('click', async () => {
        try {
          await navigator.clipboard.writeText(text.textContent);
          clearTimeout(copyTimer);
          copy.dataset.copied = 'true';
          copy.title = 'Đã sao chép'; copy.setAttribute('aria-label', copy.title);
          copied.textContent = 'Đã sao chép nội dung audio.';
          copyTimer = setTimeout(() => {
            delete copy.dataset.copied;
            copy.title = 'Sao chép nội dung'; copy.setAttribute('aria-label', copy.title);
            copied.textContent = '';
          }, 1800);
        } catch {
          showErrorToast('Không sao chép được. Hãy cho phép truy cập clipboard hoặc chọn và chép nội dung thủ công.');
        }
      });
      textBox.append(text, copy, copied);
      card.append(head, node('p', '', 'field-note audio-card-status'), textBox, node('div', null, 'audio-card-media'));
      grid.append(card);
    }
    card.dataset.state = job.status;
    card.querySelector('.audio-card-title').textContent = job.voice_name || 'Audio';
    card.querySelector('.audio-card-status').textContent = `${labels[job.status] || job.status}${job.message ? ` · ${job.message}` : ''}`;
    card.querySelector('.audio-card-text').textContent = job.text || '';
    const input = card.querySelector('.audio-card-select input');
    input.disabled = !['done', 'error'].includes(job.status);
    if (input.disabled) selectedAudio.delete(job.id);
    input.checked = selectedAudio.has(job.id);
    const media = card.querySelector('.audio-card-media');
    if (media.dataset.src !== (job.audio || '')) {
      media.replaceChildren(); media.dataset.src = job.audio || '';
      if (job.audio) {
        const player = node('audio'); player.controls = true; player.src = job.audio; player.preload = 'metadata';
        const link = node('a', 'Tải audio'); link.href = job.audio + '?download=1'; link.download = '';
        media.append(player, link);
      }
    }
    existing.delete(job.id);
  }
  for (const card of existing.values()) { selectedAudio.delete(card.dataset.jobId); card.remove(); }
  $('audio-empty').hidden = grid.children.length > 0;
  updateAudioSelection();
}
$('audio-select-all').addEventListener('click', () => {
  const inputs = [...$('audio-jobs').querySelectorAll('.audio-card-select input:not(:disabled)')];
  const select = $('audio-select-all').getAttribute('aria-pressed') !== 'true';
  for (const input of inputs) {
    input.checked = select;
    const id = input.closest('.audio-card').dataset.jobId;
    if (select) selectedAudio.add(id); else selectedAudio.delete(id);
  }
  updateAudioSelection();
});
$('audio-delete-selected').addEventListener('click', async () => {
  if (audioDeleting || !selectedAudio.size) return;
  const ids = [...selectedAudio];
  audioDeleting = true;
  updateAudioSelection();
  try {
    if (!await confirmDelete(`Xóa ${ids.length} audio đã chọn cùng tệp? Không thể hoàn tác.`, 'Xóa audio?')) return;
    let deleted = 0;
    try {
      for (const id of ids) {
        await api(`/api/audio/jobs/${id}/delete`, {method: 'POST'});
        audioRefreshSeq++;
        selectedAudio.delete(id);
        [...$('audio-jobs').children].find(card => card.dataset.jobId === id)?.remove();
        $('audio-empty').hidden = $('audio-jobs').children.length > 0;
        deleted++;
      }
      notice('audio-delete-status', `Đã xóa ${deleted} audio.`);
    } catch (error) {
      notice('audio-delete-status', `Đã xóa ${deleted}/${ids.length} audio. ${error.message}`, true);
    } finally {
      await refreshAudioJobs();
    }
  } finally {
    audioDeleting = false;
    updateAudioSelection();
  }
});
$('audio-form').addEventListener('submit', async event => {
  event.preventDefault();
  const button = $('audio-submit');
  if (button.disabled) return;
  const voice = document.querySelector('input[name="audio-voice"]:checked');
  const text = $('audio-text').value.trim();
  if (!text) { notice('audio-status', 'Nhập văn bản cần đọc.', true); return; }
  if (!voice) { notice('audio-status', 'Chọn một giọng.', true); return; }
  button.disabled = true;
  try {
    await api('/api/audio/jobs', {method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({text, voice_index: Number(voice.value)})});
    notice('audio-status', 'Đã gửi yêu cầu tạo audio.');
    await refreshAudioJobs();
  } catch (error) { notice('audio-status', error.message, true); }
  finally { button.disabled = false; }
});
async function refreshAudioJobs() {
  const seq = ++audioRefreshSeq;
  try {
    const data = await api('/api/audio/jobs');
    if (seq === audioRefreshSeq) renderAudioJobs(data.jobs || []);
  } catch { /* next poll retries */ }
}
const originalSelectTab = selectTab;
selectTab = function(selected) {
  originalSelectTab(selected);
  if (selected.id === 'audio-tab') { loadAudioVoices(); refreshAudioJobs(); }
  if (selected.id === 'image-edit-tab') refreshImageEdits();
};
if ($('audio-tab')?.getAttribute('aria-selected') === 'true') { loadAudioVoices(); refreshAudioJobs(); }

function updateServerStatus(state, text) {
  const status = $('server-status');
  if (status.textContent !== text) status.textContent = text;
  status.dataset.state = state;
  status.dataset.active = String(state === 'running');
}
let initialized = false;
async function pollOnce() {
  const data = await api('/api/jobs' + (ownerFilter ? '?owner=' + encodeURIComponent(ownerFilter) : ''));
  if (!initialized) {
    for (const key of ['workers','videos_per_muse','count','size']) {
      const el = $(key);
      if (el && !el.dataset.userEdited && document.activeElement !== el) {
        el.value = data.config[key];
      }
    }
    layout(); initialized = true;
  }
  if (isAdmin) renderAccounts(data.config);
  if (data.user) {
    const user = data.user, balance = $('credit-balance');
    remainingCredits = user.remaining;
    updateCreditButton();
    const detail = user.role === 'admin' ? 'Quản trị viên' : `Còn ${user.remaining} lượt · Giữ ${user.reserved} · Đã dùng ${user.used}`;
    const signature = JSON.stringify([user.username, user.role, detail]);
    if (balance.dataset.signature !== signature) {
      balance.dataset.signature = signature;
      balance.dataset.initial = Array.from(user.username || '?')[0].toUpperCase();
      $('studio-username').textContent = user.username;
      $('studio-username').title = user.username;
      $('studio-role').textContent = user.role === 'admin' ? 'Admin' : 'Thành viên';
      $('studio-credit-detail').textContent = detail;
      balance.title = `${user.username} · ${detail}`;
    }
  }
  workflowMultiPrompt = data.workflow_multi_prompt === true;
  $('workflow-update-required').hidden = workflowMultiPrompt;
  updateWorkflowOptions();
  lastJobs = data.jobs;
  renderWorkflows(data.jobs);
  const standalone = data.jobs.filter(job => !job.workflow_id && !job.workflow);
  renderImageJobs(standalone.filter(job => job.media_kind === 'image'));
  renderJobs(standalone.filter(job => job.media_kind !== 'image'));
  renderHistory(standalone.filter(job => job.media_kind !== 'image'));
  updateHistorySummary();
  if (!$('audio-workspace').hidden) refreshAudioJobs();
  const videoCount = Number($('history-count')?.textContent) || 0;
  const imageHistoryCount = standalone.filter(job => job.media_kind === 'image' && job.images?.length && job.status === 'done' && !watchIds.includes(job.id)).length;
  if ($('history-count')) $('history-count').textContent = videoCount + imageHistoryCount;
  const running = data.jobs.filter(j => ['preparing', 'running'].includes(j.status)).length, queued = data.jobs.filter(j => j.status === 'queued').length;
  updateServerStatus(data.router_error ? 'error' : running ? 'running' : queued ? 'queued' : 'ready',
    data.router_error ? 'Dịch vụ gián đoạn' : running ? `${running} đang chạy${queued ? ` · ${queued} chờ` : ''}`
    : queued ? `${queued} đang chờ lượt` : 'Sẵn sàng');
  $('network-error').hidden = true;
  $('router-error').hidden = !data.router_error;
  $('router-error').textContent = data.router_error || '';
}
async function poll() {
  let delay = 2000;
  try {
    await pollOnce();
  } catch(error) {
    const busy = error.status === 429 || error.status === 503;
    if (busy) delay = Math.max(10000, (error.retryAfter || 0) * 1000);
    updateServerStatus('offline', busy ? 'Máy chủ bận · Đang chờ' : 'Mất kết nối · Đang thử lại');
    $('network-error').hidden = false;
    $('network-error').textContent = `${busy ? 'Máy chủ bận' : 'Mất kết nối'}: ${error.message.replace(/[.\s]+$/, '')}. Đang thử đọc lại; không tự gửi lại tác vụ.`;
  }
  finally { setTimeout(poll, delay); }
}
let refreshTimer, refreshing = false;
async function autoRefresh() {
  clearTimeout(refreshTimer);
  if (!isAdmin || refreshing || document.hidden) return;
  refreshing = true;
  try {
    await api('/api/accounts/refresh-due',{method:'POST'});
    notice('auto-refresh-status','Tự cập nhật · 10 giây');
  } catch(error) { notice('auto-refresh-status',`Chưa cập nhật: ${error.message}`,true); }
  finally { refreshing = false; refreshTimer = setTimeout(autoRefresh,10000); }
}
document.addEventListener('visibilitychange',autoRefresh);
$('form').addEventListener('input', updateCreditButton);
$('form').addEventListener('change', updateCreditButton);
setInterval(tick,1000);
poll();
autoRefresh();
