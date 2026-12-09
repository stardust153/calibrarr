// Submits forms in the background and swaps the page body in place, so the
// scroll position, open shows/seasons and filter text survive every action.
(() => {
  let queue = Promise.resolve();
  let pollTimer = null;

  const main = () => document.querySelector('main');

  function toast(text) {
    const el = document.createElement('div');
    el.className = 'toast';
    el.setAttribute('role', 'alert');
    el.textContent = text;
    document.body.appendChild(el);
    setTimeout(() => el.remove(), 6000);
  }

  function applyFilter() {
    const input = document.getElementById('filter');
    if (!input) return;
    const q = input.value.toLowerCase();
    document.querySelectorAll('[data-title]').forEach(el => {
      el.style.display = el.dataset.title.toLowerCase().includes(q) ? '' : 'none';
    });
  }

  function toggleReview() {
    const select = document.querySelector('select[name="auto_apply"]');
    if (!select) return;
    const off = select.value !== 'true';
    document.querySelectorAll('.review-threshold').forEach(el => el.classList.toggle('disabled', off));
    document.querySelectorAll('.review-threshold input, .review-threshold select').forEach(el => { el.disabled = off; });
  }

  // Column names for the stacked (mobile) table layout.
  function labelCells() {
    document.querySelectorAll('table.list').forEach(table => {
      const heads = [...table.querySelectorAll('thead th')].map(th => th.textContent.trim());
      table.querySelectorAll('tbody tr').forEach(row => {
        [...row.children].forEach((cell, i) => { cell.dataset.label = heads[i] || ''; });
      });
    });
  }

  function poll() {
    clearTimeout(pollTimer);
    const marker = document.querySelector('[data-scanning]');
    if (!marker) return;
    pollTimer = setTimeout(async () => {
      try {
        const status = await (await fetch(marker.dataset.scanning)).json();
        if (!status.scanning) {
          queue = queue.then(async () => show(await fetch(location.pathname)));
          return;
        }
      } catch (e) { /* try again */ }
      poll();
    }, 2000);
  }

  function setup() {
    applyFilter();
    toggleReview();
    labelCells();
    poll();
  }

  async function show(response) {
    if (!response.ok) {
      let text = `Request failed (${response.status})`;
      try {
        const body = await response.clone().json();
        if (typeof body.detail === 'string') text = body.detail;
      } catch (e) {
        text = (await response.text()) || text;
      }
      toast(text);
      return false;
    }
    const url = new URL(response.url);
    const doc = new DOMParser().parseFromString(await response.text(), 'text/html');
    const samePage = url.pathname === location.pathname;
    const open = new Map([...document.querySelectorAll('details[data-key]')].map(d => [d.dataset.key, d.open]));
    const filter = document.getElementById('filter');
    const filterValue = filter ? filter.value : '';
    const x = window.scrollX, y = window.scrollY;

    main().replaceWith(doc.querySelector('main'));
    document.title = doc.title;
    if (samePage) {
      document.querySelectorAll('details[data-key]').forEach(d => {
        if (open.has(d.dataset.key)) d.open = open.get(d.dataset.key);
      });
      const next = document.getElementById('filter');
      if (next) next.value = filterValue;
      history.replaceState(null, '', url.pathname);
    } else {
      history.pushState(null, '', url.pathname);
    }
    setup();
    window.scrollTo(samePage ? x : 0, samePage ? y : 0);
    return true;
  }

  document.addEventListener('submit', event => {
    const form = event.target;
    if (form.method !== 'post') return;
    event.preventDefault();
    if (form.dataset.confirm && !window.confirm(form.dataset.confirm)) return;
    const submitter = event.submitter;
    const action = (submitter && submitter.getAttribute('formaction')) || form.getAttribute('action');
    // Read the fields now: the page may be swapped before this request starts.
    const body = new URLSearchParams(new FormData(form));
    if (submitter) submitter.disabled = true;
    queue = queue.then(async () => {
      try {
        if (!await show(await fetch(action, { method: 'POST', body }))) form.reset();
      } catch (e) {
        toast('Could not reach Calibrarr.');
      } finally {
        if (submitter) submitter.disabled = false;
        toggleReview();
      }
    });
  });

  document.addEventListener('change', event => {
    const el = event.target;
    if (el.matches('[data-autosubmit]')) el.form.requestSubmit();
    if (el.matches('select[name="auto_apply"]')) toggleReview();
    if (el.id === 'selectAllDismissed') {
      document.querySelectorAll('.dismiss-cb').forEach(cb => { cb.checked = el.checked; });
    }
  });

  document.addEventListener('input', event => {
    if (event.target.id === 'filter') applyFilter();
  });

  window.addEventListener('popstate', () => location.reload());
  setup();
})();
