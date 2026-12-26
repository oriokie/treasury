// Keep hidden inputs in their row so submission always follows the visible order.
(function () {
  const list = document.querySelector('[data-settings-order]');
  if (!list) return;
  const form = list.closest('form');
  const status = form.querySelector('[data-order-status]');
  const available = form.querySelector('#available');
  const sibling = (row, up) => up ? row.previousElementSibling : row.nextElementSibling;
  const movable = node => node && !node.classList.contains('is-pinned');

  function refresh() {
    for (const row of list.children) {
      row.querySelectorAll('[data-dir]').forEach(button => {
        const next = sibling(row, button.dataset.dir === 'up');
        button.setAttribute('aria-disabled', String(!movable(next)));
      });
    }
    if (available) {
      form.querySelector('#chosen-empty').hidden = !!list.childElementCount;
      form.querySelector('#available-empty').hidden = !!available.childElementCount;
      form.querySelector('[data-save-columns]').disabled = !list.childElementCount;
    }
  }

  function changed(row) {
    refresh();
    const index = Array.from(list.children).indexOf(row);
    status.textContent = row.dataset.label + (index < 0 ? ' removed.' :
      ' moved to position ' + (index + 1) + ' of ' + list.childElementCount + '.') +
      ' Save to apply changes.';
    const result = form.querySelector('[data-probe-result]');
    if (result) result.hidden = true;
  }

  form.addEventListener('click', event => {
    const button = event.target.closest('button');
    if (!button) return;
    const row = button.closest('[data-key]');
    if (!row) return;
    if (button.dataset.dir) {
      const up = button.dataset.dir === 'up';
      const next = sibling(row, up);
      if (!movable(next)) return;
      list.insertBefore(up ? row : next, up ? next : row);
    } else if (available && button.matches('.ci-add, .ci-drop')) {
      const add = button.classList.contains('ci-add');
      row.querySelector('input[name="columns"]').disabled = !add;
      row.querySelector('.ci-move').hidden = !add;
      button.classList.toggle('ci-drop', add);
      button.classList.toggle('btn-ghost', add);
      button.classList.toggle('ci-add', !add);
      button.textContent = add ? 'Remove' : 'Add';
      button.setAttribute('aria-label', button.textContent + ' ' + row.dataset.label);
      (add ? list : available).appendChild(row);
    } else return;
    changed(row);
    button.focus();
  });
  refresh();

  // Dragging remains available for the board. The same controls support touch
  // and keyboard reordering without a pointing device.
  let dragging;
  list.addEventListener('dragstart', event => {
    dragging = event.target.closest('[draggable="true"]');
    if (dragging) dragging.classList.add('dragging');
  });
  list.addEventListener('dragover', event => {
    if (!dragging) return;
    event.preventDefault();
    const after = Array.from(list.children).find(row => {
      const box = row.getBoundingClientRect();
      return row !== dragging && event.clientY < box.top + box.height / 2;
    });
    list.insertBefore(dragging, after || null);
  });
  list.addEventListener('dragend', () => {
    if (!dragging) return;
    dragging.classList.remove('dragging');
    changed(dragging);
    dragging = null;
  });
})();
