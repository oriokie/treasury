// Keep keyboard stops only on tables that actually scroll. Left and right
// borders indicate which side still has figures outside the visible area.
(() => {
  const tables = document.querySelectorAll('[data-ledger-scroll]');
  function measure(box) {
    const overflow = box.scrollWidth - box.clientWidth;
    const scrolls = overflow > 1 || box.scrollHeight > box.clientHeight + 1;
    if (scrolls) {
      box.tabIndex = 0;
      box.setAttribute('role', 'region');
      const table = box.querySelector('table');
      box.setAttribute('aria-label', (table.getAttribute('aria-label') || 'Report') + ', scrollable table');
    } else {
      for (const attr of ['tabindex', 'role', 'aria-label']) box.removeAttribute(attr);
    }
    // Pin only when enough space remains to read the values beside the label.
    const name = box.querySelector('thead th:first-child:not(.num)');
    box.classList.toggle('pin-label', !!name && overflow > 1 &&
      name.offsetWidth < box.clientWidth * .48);
    box.classList.toggle('more-left', box.scrollLeft > 1);
    box.classList.toggle('more-right', overflow - box.scrollLeft > 1);
  }
  const observer = typeof ResizeObserver === 'function' && new ResizeObserver(entries => {
    entries.forEach(entry => measure(entry.target.closest('[data-ledger-scroll]')));
  });
  tables.forEach(box => {
    measure(box);
    if (observer) {
      observer.observe(box);
      observer.observe(box.querySelector('table'));
    }
    box.addEventListener('scroll', () => measure(box), {passive: true});
  });
  if (!observer) window.addEventListener('resize', () => tables.forEach(measure));
})();
