'use strict';
(() => {
  const sidebar = document.getElementById('sidebar');
  const toggle = document.getElementById('sidebar-toggle');
  const inner = document.getElementById('sidebar-inner-toggle');
  const close = document.getElementById('sidebar-close');
  const mobile = matchMedia('(max-width: 900px)');
  let expanded = false;
  try { expanded = localStorage.getItem('sidebar-expanded') === 'true'; } catch {}
  function setOpen(open, returnFocus = false) {
    if (!mobile.matches) {
      expanded = open;
      try { localStorage.setItem('sidebar-expanded', String(open)); } catch {}
    }
    document.body.classList.toggle('sidebar-expanded', !mobile.matches && expanded);
    for (const button of [toggle, inner]) {
      button.setAttribute('aria-expanded', String(open));
      button.setAttribute('aria-label', open ? 'Thu gọn menu' : 'Mở menu');
      button.title = open ? 'Thu gọn menu' : 'Mở menu';
    }
    const modal = mobile.matches && open;
    document.body.classList.toggle('sidebar-open', modal);
    sidebar.inert = mobile.matches && !open;
    document.querySelector('.content-column').inert = modal;
    document.querySelector('.nav-wrap').inert = modal;
    document.querySelector('footer')?.toggleAttribute('inert', modal);
    if (modal) {
      sidebar.setAttribute('role', 'dialog');
      sidebar.setAttribute('aria-modal', 'true');
      close.focus();
    } else {
      sidebar.removeAttribute('role');
      sidebar.removeAttribute('aria-modal');
      if (returnFocus) (mobile.matches ? toggle : inner).focus();
    }
  }
  toggle.addEventListener('click', () => setOpen(mobile.matches ? true : !expanded));
  inner.addEventListener('click', () => setOpen(!expanded));
  close.addEventListener('click', () => setOpen(false, true));
  document.querySelector('.sidebar-backdrop').addEventListener('click', () => setOpen(false, true));
  mobile.addEventListener('change', () => setOpen(mobile.matches ? false : expanded,
    sidebar.contains(document.activeElement) && (mobile.matches || document.body.classList.contains('sidebar-open'))));
  sidebar.addEventListener('click', event => {
    if (mobile.matches && event.target.closest('[role="tab"]')) setOpen(false, true);
  });
  document.addEventListener('keydown', event => {
    if (!document.body.classList.contains('sidebar-open')) return;
    if (event.key === 'Escape') { event.preventDefault(); setOpen(false, true); }
    if (event.key === 'Tab') {
      const focusable = [...sidebar.querySelectorAll('button, a[href]')].filter(el => !el.hidden && !el.disabled && el.tabIndex >= 0 && el.getClientRects().length);
      const first = focusable[0], last = focusable.at(-1);
      if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
      else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
    }
  });
  setOpen(mobile.matches ? false : expanded);
})();
