// Settings and user administration keep the active section in the address.
// Use native grouped options on narrow screens, populated only from the
// server-rendered buttons so module and permission checks stay in one place.
(function () {
  const nav = document.querySelector('[data-admin-sections]');
  if (!nav) return;
  const buttons = Array.from(nav.querySelectorAll('[data-tab]'));
  const panels = Array.from(document.querySelectorAll('.tabpane[data-pane]'));
  const selector = document.getElementById('settings-section');
  const hidden = document.getElementById('activeTab');
  const save = document.getElementById('saveRow');
  const sms = document.getElementById('smsTestCard');

  function activate(name, remember) {
    const current = buttons.find(button => button.dataset.tab === name);
    if (!current) return;
    buttons.forEach(button => {
      button.classList.toggle('active', button === current);
      button.setAttribute('aria-pressed', String(button === current));
    });
    panels.forEach(panel => panel.classList.toggle('active', panel.dataset.pane === name));
    if (selector) selector.value = name;
    if (hidden) hidden.value = name;
    if (save) save.hidden = name === 'setup';
    if (sms) sms.hidden = name !== 'sms';
    if (remember) {
      const url = new URL(location.href);
      url.hash = '';
      url.searchParams.set('tab', name);
      history.replaceState(history.state, '', url);
    }
  }

  panels.forEach(panel => {
    if (!panel.id) panel.id = 'admin-' + panel.dataset.pane;
  });
  buttons.forEach(button => {
    const controls = panels.filter(panel => panel.dataset.pane === button.dataset.tab);
    button.setAttribute('aria-controls', controls.map(panel => panel.id).join(' '));
    button.addEventListener('click', () => activate(button.dataset.tab, true));
  });
  if (selector) {
    nav.querySelectorAll('.st-group').forEach(group => {
      const options = document.createElement('optgroup');
      options.label = group.querySelector('.st-grouplabel').textContent;
      group.querySelectorAll('[data-tab]').forEach(button => {
        options.appendChild(new Option(button.textContent, button.dataset.tab));
      });
      selector.appendChild(options);
    });
    selector.addEventListener('change', () => activate(selector.value, true));
  }
  const initial = buttons.find(button => button.classList.contains('active')) || buttons[0];
  const requested = new URLSearchParams(location.search).get('tab');
  const selected = selector && buttons.find(button => button.dataset.tab === requested);
  activate((selected || initial).dataset.tab, false);
  nav.closest('.admin-sections').classList.add('enhanced');

  function reveal(field) {
    const panel = field.closest('.tabpane');
    if (panel && !panel.classList.contains('active')) activate(panel.dataset.pane, true);
    const details = field.closest('details');
    if (details) details.open = true;
  }

  // Native constraint validation cannot focus fields inside hidden panels.
  // Keep the first failed control visible when several sections have errors.
  let validating = false;
  document.addEventListener('invalid', event => {
    if (validating) return;
    validating = true;
    reveal(event.target);
    setTimeout(() => { validating = false; }, 0);
  }, true);

  const firstError = document.querySelector('.tabpane [aria-invalid="true"]');
  const anchor = location.hash && document.getElementById(location.hash.slice(1));
  if (firstError) {
    reveal(firstError);
    firstError.focus();
  } else if (anchor) {
    reveal(anchor);
    anchor.scrollIntoView();
  }
  document.querySelectorAll('[data-field-error]').forEach(link => {
    link.addEventListener('click', () => {
      const field = document.getElementById(link.dataset.fieldError);
      if (field) { reveal(field); field.focus(); }
    });
  });
})();
