'use strict';
(() => {
  const $ = id => document.getElementById(id);
  const csrf = document.querySelector('meta[name="csrf-token"]').content;
  let page = document.body.dataset.page;
  if (page === 'login' || page === 'register') {
    const form = $('auth-form');
    function switchPage(next) {
      const register = next === 'register';
      page = document.body.dataset.page = next;
      document.title = `${register ? 'Đăng ký' : 'Đăng nhập'} · NguyenMMO`;
      $('auth-title').textContent = register ? 'Tạo tài khoản' : 'Chào mừng trở lại';
      document.querySelector('.auth-subtitle').textContent = register
        ? (document.querySelector('.auth-card').dataset.registration === 'active'
          ? 'Đăng ký và đăng nhập ngay.' : 'Tài khoản được sử dụng sau khi admin duyệt.') + ' Lượt tạo video do admin cấp.'
        : 'Đăng nhập để tiếp tục tạo video của bạn.';
      document.querySelectorAll('.auth-switch a').forEach(link => {
        if (link.pathname === `/${next}`) link.setAttribute('aria-current', 'page');
        else link.removeAttribute('aria-current');
      });
      form.reset();
      const password = $('password'), toggle = form.querySelector('[data-toggle-password]');
      password.type = 'password';
      password.autocomplete = register ? 'new-password' : 'current-password';
      password.placeholder = register ? 'Ít nhất 8 ký tự' : 'Nhập mật khẩu';
      if (register) password.minLength = 8;
      else password.removeAttribute('minlength');
      toggle.textContent = 'Hiện';
      toggle.setAttribute('aria-pressed', 'false');
      toggle.setAttribute('aria-label', 'Hiện mật khẩu');
      $('confirm-label').hidden = !register;
      form.elements.confirm.disabled = !register;
      const submit = form.querySelector('[type="submit"]');
      submit.hidden = false;
      submit.querySelector('span').textContent = register ? 'Tạo tài khoản' : 'Đăng nhập';
      $('auth-message').hidden = true;
      document.querySelector('.auth-footnote').hidden = !register;
      form.elements.username.focus();
    }
    document.querySelector('.auth-switch').addEventListener('click', event => {
      const link = event.target.closest('a');
      if (!link || event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      if (form.querySelector('[type="submit"]').disabled || link.pathname === `/${page}`) return;
      history.pushState(null, '', link.pathname);
      switchPage(link.pathname.slice(1));
    });
    window.addEventListener('popstate', () => {
      if (location.pathname === '/login' || location.pathname === '/register') switchPage(location.pathname.slice(1));
    });
  }
  async function api(url, data) {
    const response = await fetch(url, {method: data === undefined ? 'GET' : 'POST',
      headers: {'Content-Type': 'application/json', 'X-CSRF-Token': csrf},
      ...(data === undefined ? {} : {body: JSON.stringify(data)}), signal: AbortSignal.timeout(30000)});
    const result = await response.json();
    if (!response.ok) {
      if (response.status === 401 && page !== 'login') location.assign('/login');
      throw new Error(result.error || `HTTP ${response.status}`);
    }
    return result;
  }
  function feedback(id, text, error = false) {
    const element = $(id);
    element.textContent = text; element.dataset.error = String(error); element.hidden = !text;
  }
  function busy(form, active) {
    const button = form.querySelector('[type="submit"]');
    button.disabled = active; button.setAttribute('aria-busy', String(active));
  }
  document.querySelectorAll('[data-toggle-password]').forEach(button => button.addEventListener('click', () => {
    const input = $(button.dataset.togglePassword), show = input.type === 'password';
    input.type = show ? 'text' : 'password'; button.textContent = show ? 'Ẩn' : 'Hiện';
    button.setAttribute('aria-pressed', String(show)); button.setAttribute('aria-label', show ? 'Ẩn mật khẩu' : 'Hiện mật khẩu');
  }));
  document.querySelectorAll('[data-logout]').forEach(button => button.addEventListener('click', async () => {
    button.disabled = true;
    try { const result = await api('/api/auth/logout', {}); location.assign(result.redirect); }
    catch (error) { button.disabled = false; alert(error.message); }
  }));
  $('auth-form')?.addEventListener('submit', async event => {
    event.preventDefault(); const form = event.currentTarget, submittedPage = page;
    busy(form, true); feedback('auth-message', '');
    try {
      const result = await api(`/api/auth/${submittedPage}`, Object.fromEntries(new FormData(form)));
      if (result.redirect) location.assign(result.redirect);
      else if (page !== submittedPage) return;
      else { feedback('auth-message', result.message); form.reset(); if (result.pending) form.querySelector('[type="submit"]').hidden = true; }
    } catch (error) { feedback('auth-message', error.message, true); }
    finally { busy(form, false); }
  });
  if (page !== 'admin') return;
  const labels = {pending:'Chờ duyệt', active:'Hoạt động', blocked:'Bị khóa', rejected:'Từ chối'};
  const actions = {permissions:'Phân quyền', create:'Tạo tài khoản', credits:'Cộng lượt', active:'Kích hoạt', blocked:'Khóa', rejected:'Từ chối', password:'Đặt lại mật khẩu', used:'Ghi nhận đã dùng', released:'Hoàn lượt'};
  let users = [], selected = null, loading = false;
  function element(tag, text, cls) { const node = document.createElement(tag); if (text !== undefined) node.textContent = text; if (cls) node.className = cls; return node; }
  function button(text, action) { const node = element('button', text, 'secondary-button'); node.type = 'button'; node.addEventListener('click', action); return node; }
  function openAction(user, action, job = null) {
    selected = {user, action, job, key: crypto.randomUUID()};
    const form = $('user-action-form'); form.reset();
    $('dialog-title').textContent = `${actions[action]} · ${user.username}`;
    $('dialog-description').textContent = action === 'credits' ? 'Cộng thêm vào số lượt hiện có. Gửi lại cùng thao tác không cộng hai lần.' : action === 'password' ? 'Các phiên cũ bị đăng xuất. User cần đổi mật khẩu ở lần đăng nhập tiếp theo.' : job ? `Tác vụ ${job}. Chỉ xác nhận sau khi kiểm tra kết quả Muse.` : 'Thay đổi trạng thái sẽ vô hiệu hóa các phiên đăng nhập cũ.';
    for (const [id, name, active] of [['amount-label','amount',action === 'credits'], ['reset-label','password',action === 'password'], ['note-label','note',Boolean(job)]]) {
      $(id).hidden = !active; form.elements[name].disabled = !active; form.elements[name].required = active;
    }
    const permissions = $('user-permissions');
    permissions.hidden = permissions.disabled = action !== 'permissions';
    permissions.querySelectorAll('input').forEach(input => { input.checked = (user.permissions || []).includes(input.value); });
    if (action === 'permissions') $('dialog-description').textContent = 'Chọn chức năng user được dùng. Bỏ chọn tất cả để chỉ cho xem lịch sử. Quyền được kiểm tra cả tại API.';
    feedback('dialog-message', ''); $('user-dialog').showModal();
  }
  function renderUsers() {
    const search = $('user-search').value.toLowerCase(), state = $('user-filter').value;
    const filtered = users.filter(user => user.username.includes(search) && (!state || user.status === state));
    const fragment = document.createDocumentFragment();
    for (const user of filtered) {
      const row = element('tr');
      const name = element('td'); name.append(element('span', user.username, 'user-name'), element('span', user.role === 'admin' ? 'Quản trị viên' : new Date(user.created * 1000).toLocaleDateString('vi-VN'), 'user-date'));
      const status = element('td'), pill = element('span', labels[user.status], 'user-state'); pill.dataset.state = user.status; status.append(pill);
      const totals = element('td', user.role === 'admin' ? 'Không giới hạn' : `${user.credits} / ${user.used}`);
      const remaining = element('td', user.role === 'admin' ? '—' : `${user.reserved} / ${user.remaining}`);
      const controls = element('td'), group = element('div', undefined, 'user-actions');
      const history = element('a', 'Tác vụ', 'secondary-button'); history.href = `/?owner=${user.id}`; group.append(history);
      if (user.role !== 'admin') {
        group.append(button('Cộng lượt', () => openAction(user, 'credits')));
        if (user.status !== 'active') group.append(button(user.status === 'pending' ? 'Duyệt' : 'Kích hoạt', () => openAction(user, 'active')));
        if (user.status === 'active') group.append(button('Khóa', () => openAction(user, 'blocked')));
        if (user.status === 'pending') group.append(button('Từ chối', () => openAction(user, 'rejected')));
        group.append(button('Mật khẩu', () => openAction(user, 'password')));
        group.append(button('Phân quyền', () => openAction(user, 'permissions')));
      }
      controls.append(group); row.append(name, status, totals, remaining, controls); fragment.append(row);
    }
    $('users-body').replaceChildren(fragment); $('users-empty').hidden = filtered.length > 0;
    $('user-count').textContent = `${filtered.length} / ${users.length}`;
  }
  const analyticsForm = $('analytics-filters');
  const vnDate = new Intl.DateTimeFormat('en-CA', {timeZone: 'Asia/Ho_Chi_Minh', year: 'numeric', month: '2-digit', day: '2-digit'}).format(new Date());
  analyticsForm.elements.start.value = vnDate.slice(0, 7) + '-01';
  analyticsForm.elements.end.value = vnDate;
  let analyticsRequest = 0;
  const metrics = [
    ['total', 'Tác vụ'], ['video', 'Video'], ['image', 'Ảnh'], ['prompt', 'Chỉ prompt'],
    ['done', 'Hoàn tất'], ['error', 'Lỗi'], ['cancelled', 'Đã hủy'], ['active', 'Đang xử lý'],
    ['unknown', 'Chưa rõ trạng thái'], ['unknown_kind', 'Chưa rõ loại'], ['outputs', 'Tệp kết quả'],
    ['sent', 'Đã gửi Muse'], ['used', 'Lượt đã dùng'], ['reserved', 'Lượt đang giữ'],
    ['released', 'Lượt đã hoàn'], ['accounts', 'Tài khoản mới'], ['success_rate', 'Thành công'], ['avg_seconds', 'TB xử lý']
  ];
  function metricValue(row, key) {
    if (row[key] === null) return '—';
    return new Intl.NumberFormat('vi-VN', {maximumFractionDigits: 1}).format(row[key]) +
      (key === 'success_rate' ? '%' : key === 'avg_seconds' ? ' s' : '');
  }
  function analyticsTable(data, id, first, key) {
    const header = element('tr');
    for (const title of [first, ...metrics.map(item => item[1])]) {
      const cell = element('th', title); cell.scope = 'col'; header.append(cell);
    }
    $(id + '-head').replaceChildren(header);
    const body = document.createDocumentFragment();
    for (const row of data) {
      const tr = element('tr'), name = element('th', row[key]); name.scope = 'row'; tr.append(name);
      if (key === 'username') name.append(element('small', `${labels[row.status] || row.status} · ${new Date(row.created * 1000).toLocaleDateString('vi-VN', {timeZone: 'Asia/Ho_Chi_Minh'})}`, 'user-date'));
      for (const [metric] of metrics) tr.append(element('td', metricValue(row, metric)));
      body.append(tr);
    }
    if (!data.length) {
      const row = element('tr'), cell = element('td', 'Không có dữ liệu trong khoảng đã chọn.'); cell.colSpan = metrics.length + 1; row.append(cell); body.append(row);
    }
    $(id === 'analytics-period' ? 'analytics-periods' : 'analytics-people').replaceChildren(body);
  }
  function analyticsChart(title, rows, key, label, unit) {
    const card = element('section', undefined, 'analytics-chart');
    card.append(element('h3', title));
    const peak = Math.max(1, ...rows.map(row => row[key]));
    const scale = Math.ceil(peak / 4) * 4;
    card.append(element('p', `Đơn vị: ${unit} · Thang 0–${scale}`, 'field-note'));
    if (!rows.some(row => row[key])) {
      card.append(element('p', 'Chưa có dữ liệu phát sinh trong khoảng đã chọn.', 'chart-empty'));
      return card;
    }
    const scroll = element('div', undefined, 'chart-scroll');
    scroll.tabIndex = 0; scroll.setAttribute('role', 'region'); scroll.setAttribute('aria-label', title + ', cuộn ngang để xem thêm');
    const plot = element('div', undefined, 'chart-plot');
    const readout = element('p', 'Di chuột, chạm hoặc dùng Tab để xem số liệu.', 'chart-readout');
    readout.setAttribute('aria-live', 'polite');
    for (const row of rows) {
      const column = element('div', undefined, 'chart-column');
      const hit = element('button', undefined, 'chart-hit'); hit.type = 'button';
      const text = `${row[label]} · ${metricValue(row, key)} ${unit}`;
      hit.setAttribute('aria-label', text);
      const bar = element('span', undefined, 'chart-bar');
      bar.style.height = `${row[key] / scale * 100}%`; bar.setAttribute('aria-hidden', 'true');
      hit.append(bar);
      for (const event of ['pointerenter', 'focus', 'click']) hit.addEventListener(event, () => { readout.textContent = text; });
      column.append(hit, element('span', row[label], 'chart-label'));
      if (row[key] === peak) column.append(element('span', metricValue(row, key), 'chart-value'));
      plot.append(column);
    }
    scroll.append(plot); card.append(scroll, readout);
    if (label === 'period') requestAnimationFrame(() => { scroll.scrollLeft = scroll.scrollWidth; });
    return card;
  }
  async function loadAnalytics() {
    const requestId = ++analyticsRequest;
    const params = new URLSearchParams(new FormData(analyticsForm));
    $('analytics-stats').setAttribute('aria-busy', 'true');
    feedback('analytics-message', 'Đang tải thống kê…');
    try {
      const data = await api('/api/admin/analytics?' + params);
      if (requestId !== analyticsRequest) return;
      const selectedUser = analyticsForm.elements.user.value;
      const options = [new Option('Toàn bộ người dùng', '0'), ...data.users.map(user => new Option(user.username, String(user.id)))];
      analyticsForm.elements.user.replaceChildren(...options); analyticsForm.elements.user.value = selectedUser;
      const stats = document.createDocumentFragment();
      for (const [key, title] of metrics) {
        const row = element('tr'), label = element('th', title); label.scope = 'row';
        row.append(label, element('td', metricValue(data.total, key))); stats.append(row);
      }
      $('analytics-stats').replaceChildren(stats);
      $('analytics-charts').replaceChildren(
        analyticsChart('Lượt tạo theo thời gian', data.periods, 'total', 'period', 'tác vụ'),
        analyticsChart('Tài khoản mới theo thời gian', data.periods, 'accounts', 'period', 'tài khoản'),
        analyticsChart('Top 10 người dùng theo lượt tạo', data.people.slice(0, 10), 'total', 'username', 'tác vụ')
      );
      analyticsTable(data.periods, 'analytics-period', 'Thời gian', 'period');
      analyticsTable(data.people, 'analytics-people', 'Người dùng / ngày tạo', 'username');
      feedback('analytics-message', `Đã cập nhật ${data.start} – ${data.end} · ${data.people.length} tài khoản trong phạm vi lọc.`);
    } catch (error) {
      if (requestId !== analyticsRequest) return;
      $('analytics-charts').replaceChildren(); $('analytics-stats').replaceChildren(); $('analytics-periods').replaceChildren(); $('analytics-people').replaceChildren();
      feedback('analytics-message', error.message, true);
    } finally {
      if (requestId === analyticsRequest) $('analytics-stats').setAttribute('aria-busy', 'false');
    }
  }
  analyticsForm.addEventListener('submit', event => { event.preventDefault(); loadAnalytics(); });
  async function load() {
    if (loading) return;
    loading = true; $('refresh-users').disabled = true;
    try {
      const result = await api('/api/admin/users'); users = result.users; renderUsers();
      $('registration-form').elements.mode.value = result.registration;
      $('default-permissions-form').querySelectorAll('input').forEach(input => {
        input.checked = result.default_permissions.includes(input.value);
      });
      const events = document.createDocumentFragment();
      for (const event of result.events) {
        const row = element('div', undefined, 'event-row');
        row.append(element('span', `${event.username} · ${actions[event.action] || event.action}${event.amount ? ` · ${event.action === 'credits' || event.action === 'create' ? '+' : ''}${event.amount} lượt` : ''}${event.note ? ` · ${event.note}` : ''}`), element('small', `${new Date(event.created * 1000).toLocaleString('vi-VN')} · Admin #${event.actor}`)); events.append(row);
      }
      if (!result.events.length) events.append(element('p', 'Chưa có thao tác quản trị.', 'field-note'));
      $('events-list').replaceChildren(events);
      const held = document.createDocumentFragment();
      for (const item of result.held) {
        const row = element('div', undefined, 'event-row'), controls = element('div', undefined, 'head-actions');
        row.append(element('span', `${item.username} · ${item.job_id.slice(0, 8)} · ${item.units} lượt`));
        controls.append(button('Hoàn lượt', () => openAction(item, 'released', item.job_id)), button('Đã dùng', () => openAction(item, 'used', item.job_id)));
        row.append(controls); held.append(row);
      }
      if (!result.held.length) held.append(element('p', 'Không có lượt đã gửi đang giữ chỗ.', 'field-note'));
      $('held-list').replaceChildren(held);
      await loadAnalytics();
    } catch (error) { feedback('admin-message', error.message, true); }
    finally { loading = false; $('refresh-users').disabled = false; }
  }
  $('user-search').addEventListener('input', renderUsers); $('user-filter').addEventListener('change', renderUsers);
  $('refresh-users').addEventListener('click', load);
  $('close-dialog').addEventListener('click', () => $('user-dialog').close());
  $('registration-form').addEventListener('submit', async event => {
    event.preventDefault(); const form = event.currentTarget; busy(form, true);
    try { await api('/api/admin/registration', {mode: form.elements.mode.value}); feedback('admin-message', 'Đã lưu chế độ đăng ký.'); }
    catch (error) { feedback('admin-message', error.message, true); } finally { busy(form, false); }
  });
  $('default-permissions-form').addEventListener('submit', async event => {
    event.preventDefault(); const form = event.currentTarget; busy(form, true);
    try {
      await api('/api/admin/permissions-default', {permissions: new FormData(form).getAll('permissions')});
      feedback('admin-message', 'Đã lưu quyền mặc định cho user mới.');
    } catch (error) { feedback('admin-message', error.message, true); }
    finally { busy(form, false); }
  });
  $('create-user-form').addEventListener('submit', async event => {
    event.preventDefault(); const form = event.currentTarget; busy(form, true);
    const data = Object.fromEntries(new FormData(form)); data.credits = Number(data.credits);
    try { await api('/api/admin/users', data); form.reset(); feedback('admin-message', 'Đã tạo tài khoản.'); await load(); }
    catch (error) { feedback('admin-message', error.message, true); } finally { busy(form, false); }
  });
  $('user-action-form').addEventListener('submit', async event => {
    event.preventDefault(); const form = event.currentTarget; busy(form, true);
    const data = {...Object.fromEntries(new FormData(form)), action: selected.action, key: selected.key};
    if (data.amount) data.amount = Number(data.amount);
    if (selected.action === 'permissions') data.permissions = new FormData(form).getAll('permissions');
    try {
      await api(selected.job ? `/api/admin/usage/${selected.job}` : `/api/admin/users/${selected.user.id}`, data);
      $('user-dialog').close(); feedback('admin-message', 'Đã lưu thao tác.'); await load();
    } catch (error) { feedback('dialog-message', error.message, true); } finally { busy(form, false); }
  });
  load();
})();
