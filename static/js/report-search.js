// Filter only the cards the server has already authorised for this user.
(function () {
  const search = document.getElementById('rxSearch') || document.getElementById('lib-q');
  const groups = document.querySelectorAll('.rx-group, .lib-section');
  const jump = document.getElementById('reportJump');
  const count = document.getElementById('reportCount');
  const empty = document.getElementById('rxEmpty');

  // Include source details even when the reader has them collapsed.
  const glossary = new Map();
  document.querySelectorAll('.registry-entry').forEach(entry => {
    glossary.set(entry, entry.dataset.search + ' ' + entry.textContent.toLowerCase());
  });

  function filter() {
    const query = search.value.trim().toLowerCase();
    // The library's GET search uses a phrase. The directory accepts several keywords.
    const words = jump ? query.split(/\s+/) : [query];
    let total = 0;
    groups.forEach(group => {
      let shown = 0;
      group.querySelectorAll('[data-search]').forEach(card => {
        const text = glossary.get(card) || card.dataset.search;
        card.hidden = !words.every(word => text.includes(word));
        if (!card.hidden) shown++;
      });
      group.hidden = !shown;
      total += shown;
      const badge = group.querySelector('[data-count]');
      if (badge) badge.textContent = shown;
      const label = group.querySelector('.lib-cat .n');
      if (label) label.textContent = shown + (shown === 1 ? ' report' : ' reports');
    });
    if (jump) {
      const chooser = jump.querySelector('select');
      Array.from(chooser.options).forEach(option => {
        if (option.value) option.hidden = document.getElementById(option.value).hidden;
      });
      chooser.disabled = !total;
    }
    document.querySelectorAll('[data-library-shortcuts]').forEach(area => { area.hidden = !!query; });
    count.textContent = total + (total === 1 ? ' result' : ' results');
    empty.hidden = total > 0;
  }

  if (jump) {
    jump.hidden = false;
    jump.querySelector('select').addEventListener('change', event => {
      const target = document.getElementById(event.target.value);
      if (target) {
        location.hash = target.id;
        target.focus({preventScroll: true});
        target.scrollIntoView();
        event.target.value = '';
      }
    });
    // Handle the registry shortcut before the global search listener.
    document.addEventListener('keydown', event => {
      if (event.defaultPrevented || event.isComposing || event.key !== '/' ||
          event.altKey || event.metaKey || event.ctrlKey ||
          event.target.closest('dialog, input, textarea, select, [contenteditable]')) return;
      event.preventDefault();
      search.focus();
    }, {capture: true});
  }
  const clear = document.querySelector('[data-clear-reports]');
  if (clear) clear.addEventListener('click', () => {
    search.value = '';
    filter();
    search.focus();
  });
  search.addEventListener('input', filter);
  filter();
})();
