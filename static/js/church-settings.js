// Only index labels rendered for this role. Keep field values out of results.
(() => {
  const page = document.querySelector('.settings-layout.enhanced');
  if (!page) return;
  const form = page.querySelector('.settings-content > form');
  const nav = Array.from(page.querySelectorAll('#tabs [data-tab]'));
  const search = page.querySelector('#findSetting');
  const results = page.querySelector('#matchingSettings');
  const summary = page.querySelector('#settingsMatches');
  const entries = [];
  const clean = text => text.toLowerCase().replace(/[-_]+/g, ' ').trim();
  function index(target, text, extra = '') {
    const pane = target.closest('[data-pane]');
    const button = nav.find(b => b.dataset.tab === pane?.dataset.pane);
    if (!text || !button) return;
    entries.push({button, text, target, keywords: clean([text, extra, button.textContent].join(' '))});
  }
  for (const title of page.querySelectorAll('.tabpane .card > .hd, .tabpane .section-title, .setup-tile')) {
    const text = (title.querySelector('.st-title') || title).textContent.trim();
    index(title, text, title.querySelector('.st-desc')?.textContent || '');
    if (title.tagName !== 'A') {
      title.tabIndex = -1;
      if (!title.querySelector('a, button, input, select')) {
        title.setAttribute('role','heading');
        title.setAttribute('aria-level','2');
      }
    }
  }
  for (const field of page.querySelectorAll('.tabpane :is(input, select, textarea)[id]')) {
    const row = field.closest('.form-row');
    const help = row?.querySelector(':scope > .help');
    if (help) {
      if (!help.id) help.id = field.id + '_helptext';
      field.setAttribute('aria-describedby', help.id);
    }
    if (!field.closest('.check-grid, .lcb-picker') && field.labels?.length) {
      index(field, field.labels[0].textContent.trim(), field.name);
    }
  }
  document.querySelectorAll('[data-field-error]').forEach(link => {
    const field = document.getElementById(link.dataset.fieldError);
    const row = field?.closest('.form-row');
    if (!row) return;
    let note = row.querySelector('.errorlist');
    if (!note) {
      note = document.createElement('div');
      note.className = 'errorlist';
      note.textContent = link.parentNode.textContent.slice(link.textContent.length).replace(/^\s*—\s*/, '');
      row.append(note);
    }
    note.id = field.id + '_error';
    field.setAttribute('aria-describedby', [row.querySelector('.help')?.id, note.id].filter(Boolean).join(' '));
  });

  function closeResults() {
    results.hidden = true;
    summary.textContent = '';
    results.replaceChildren();
  }
  function showMatches() {
    closeResults();
    const words = clean(search.value).split(/\s+/).filter(Boolean);
    if (!words.length) return;
    const matches = entries.filter(entry => words.every(word => entry.keywords.includes(word)));
    results.hidden = false;
    if (!matches.length) {
      results.textContent = summary.textContent = 'No matching settings. Try a shorter search.';
      return;
    }
    summary.textContent = matches.length + (matches.length === 1 ? ' result' : ' results');
    for (const {button, text, target} of matches) {
      const choice = document.createElement('button');
      choice.type = 'button';
      const section = document.createElement('small');
      section.textContent = button.textContent;
      choice.append(text, section);
      choice.onclick = () => {
        search.value = '';
        closeResults();
        button.click();
        for (const el of page.querySelectorAll('details')) if (el.contains(target)) el.open = true;
        const destination = target.disabled ? target.closest('.form-row') : target;
        if (target.disabled) destination.tabIndex = -1;
        destination.focus({preventScroll:true});
        destination.scrollIntoView({block:'center'});
      };
      results.appendChild(choice);
    }
  }
  const finder = search.closest('.settings-find');
  finder.hidden = false;
  search.addEventListener('input', showMatches);
  search.addEventListener('focus', showMatches);
  finder.addEventListener('focusout', e => {
    if (!finder.contains(e.relatedTarget)) closeResults();
  });
  finder.addEventListener('keydown', e => {
    if (e.key === 'Escape') {
      e.preventDefault();
      search.value = '';
      search.focus();
      closeResults();
      return;
    }
    if (e.key === 'Enter' && e.target === search) {
      e.preventDefault();
      results.querySelector('button')?.click();
    }
    if (!['ArrowDown', 'ArrowUp'].includes(e.key)) return;
    e.preventDefault();
    const choices = [search, ...results.querySelectorAll('button')];
    const pos = choices.indexOf(e.target) + (e.key === 'ArrowDown' ? 1 : -1);
    choices[(pos + choices.length) % choices.length].focus();
  });
  // Moving between sections should also work from the bottom of a long panel.
  for (const button of nav) button.addEventListener('click', () => {
    const body = page.querySelector('.settings-content');
    if (body.getBoundingClientRect().top < 0) body.scrollIntoView({block:'start'});
  });

  // Multiple select checklists can contain hundreds of funds. Filter the rows
  // without disabling any checked items or altering the submitted selection.
  const filters = [];
  for (const list of page.querySelectorAll('#id_lcb_departments, #id_telegram_envelope_funds')) {
    const boxes = Array.from(list.querySelectorAll('input[type=checkbox]'));
    if (boxes.length < 6) continue;
    const wrap = document.createElement('div');
    wrap.className = 'fund-filter';
    const filter = document.createElement('input');
    filter.type = 'search';
    filter.className = 'field';
    filter.placeholder = 'Filter funds';
    filter.setAttribute('aria-label', list.id.includes('lcb') ? 'Filter local budget funds' : 'Filter Telegram funds');
    filter.setAttribute('aria-controls', list.id);
    filter.addEventListener('keydown', e => { if (e.key === 'Enter') e.preventDefault(); });
    const total = document.createElement('span');
    total.setAttribute('role','status');
    const update = () => {
      let selected = 0, visible = 0;
      for (const box of boxes) {
        const item = box.parentElement.closest('div');
        if (!item || item === list) continue;
        item.hidden = !clean(item.textContent).includes(clean(filter.value));
        if (!item.hidden) visible++;
        if (box.checked) selected++;
      }
      total.textContent = visible + ' shown · ' + selected + ' selected';
    };
    wrap.append(filter, total);
    list.before(wrap);
    filters.push(update);
    filter.addEventListener('input', update);
    list.addEventListener('change', update);
    update();
  }

  const dirty = new Set();
  const state = page.querySelector('#settingsState');
  const original = state.textContent;
  const undo = page.querySelector('#settingsUndo');
  const cleanup = page.querySelector('#cleanReceipts');
  const invalid = !!document.querySelector('[data-field-error]');
  function refresh() {
    undo.hidden = !dirty.size;
    state.textContent = dirty.size ? dirty.size + (dirty.size === 1 ? ' unsaved change' : ' unsaved changes') : original;
    for (const button of nav) {
      const changed = Array.from(dirty).some(el => el.closest('[data-pane]')?.dataset.pane === button.dataset.tab);
      button.classList.toggle('has-change', changed);
    }
    if (cleanup) cleanup.disabled = !!dirty.size || invalid;
  }
  const fields = new Set(Array.from(form.elements).filter(el =>
    el.name && el.type !== 'hidden' && el.tagName !== 'BUTTON' && el.name !== 'email_test_to'));
  function value(el) { return el.type === 'checkbox' || el.type === 'radio' ? el.checked : el.value; }
  const baseline = new Map(Array.from(fields, el => [el, value(el)]));
  function track(event) {
    const el = event.target;
    if (!fields.has(el)) return;
    if (value(el) === baseline.get(el)) dirty.delete(el);
    else dirty.add(el);
    refresh();
  }
  form.addEventListener('input', track);
  form.addEventListener('change', track);
  undo.addEventListener('click', () => {
    if (!confirm('Discard unsaved changes in all sections?')) return;
    form.reset();
    dirty.clear();
    filters.forEach(update => update());
    refresh();
    page.querySelector('.tabpane.active :is(input,select,textarea):not([disabled])')?.focus();
  });
  refresh();
  let saving = false;
  form.addEventListener('submit', e => {
    if (!e.defaultPrevented && !e.submitter?.hasAttribute('formaction')) saving = true;
  });
  window.addEventListener('pageshow', () => { saving = false; });
  window.addEventListener('beforeunload', event => {
    if (!dirty.size || saving) return;
    event.preventDefault();
    event.returnValue = true;
  });
})();
