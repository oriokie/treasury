// Django renders split date/time prompts and tabular inline headings as text.
// Use their displayed names without replacing any widget's own accessible name.
(() => {
  function needsName(field) {
    return !field.labels?.length && !field.hasAttribute('aria-label') &&
      !field.hasAttribute('aria-labelledby') && !field.title;
  }

  function linkFields(root) {
    for (const field of root.querySelectorAll('p.datetime input')) {
      if (!needsName(field)) continue;
      const group = field.closest('.flex-container')?.querySelector('label');
      const part = field.previousSibling?.textContent.trim().replace(/:$/, '');
      if (group && part) {
        field.setAttribute('aria-label', group.textContent.trim() + ' ' + part);
      }
    }
    for (const field of root.querySelectorAll('.tabular td :is(input:not([type=hidden]), select, textarea)')) {
      if (!needsName(field) || field.closest('.empty-form')) continue;
      const cell = field.closest('td');
      const row = cell.closest('tr');
      const head = row.closest('table').tHead?.rows[0]?.cells[cell.cellIndex];
      const label = head?.textContent.trim();
      if (label) field.setAttribute('aria-label', label);
    }
  }

  linkFields(document);
  document.addEventListener('formset:added', event => linkFields(event.target));
})();
