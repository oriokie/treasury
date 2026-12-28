(() => {
  const count = document.getElementById("pc-count");
  if (!count) return;
  const balance = Math.round(Number(count.dataset.balance) * 100);
  const format = cents => count.dataset.currency + " " + (cents / 100).toLocaleString(
    "en-KE", {minimumFractionDigits: 2, maximumFractionDigits: 2});
  const triggers = document.querySelectorAll("[data-pc-toggle]");
  function show(active) {
    for (const trigger of triggers) {
      const panel = document.getElementById(trigger.getAttribute("aria-controls"));
      panel.hidden = active !== trigger;
      trigger.setAttribute("aria-expanded", String(!panel.hidden));
    }
    if (active) {
      const panel = document.getElementById(active.getAttribute("aria-controls"));
      panel.querySelector("input:not([type=hidden])").focus({preventScroll: true});
      panel.scrollIntoView({block: "nearest"});
    }
  }
  for (const trigger of triggers) {
    const panel = document.getElementById(trigger.getAttribute("aria-controls"));
    trigger.hidden = false;
    panel.querySelector("[data-pc-close]").hidden = false;
    trigger.addEventListener("click", event => {
      event.preventDefault();
      show(panel.hidden ? trigger : null);
    });
    function close() {
      show(null);
      trigger.focus();
    }
    panel.querySelector("[data-pc-close]").addEventListener("click", close);
    panel.addEventListener("keydown", event => { if (event.key === "Escape") close(); });
  }
  show(null);

  const actual = document.getElementById("pc-actual");
  const difference = document.getElementById("pc-difference");
  actual.addEventListener("input", () => {
    const counted = Math.round(actual.valueAsNumber * 100);
    if (!actual.value || !actual.validity.valid || !Number.isSafeInteger(counted)) {
      difference.textContent = actual.value ? "Enter a non-negative amount with up to two decimals." : "";
      return;
    }
    const diff = counted - balance;
    difference.classList.toggle("pc-variance", diff !== 0);
    difference.textContent = diff === 0 ? "Cash matches the float." :
      (diff > 0 ? "Over by " : "Short by ") + format(Math.abs(diff));
  });

  for (const form of document.querySelectorAll(".pc-entry")) {
    const {date, amount} = form.elements;
    const output = form.querySelector("output");
    const fill = form.querySelector("[data-fill]");
    function preview() {
      const today = date.value === form.dataset.today;
      if (fill) fill.hidden = !today;
      const after = balance + Number(form.dataset.direction) * Math.round(amount.valueAsNumber * 100);
      output.classList.toggle("pc-variance", after < 0);
      output.textContent = today && amount.value && amount.validity.valid ?
        "Expected float after entry · " + format(after) : "";
    }
    if (fill) fill.addEventListener("click", () => { amount.value = fill.dataset.fill; preview(); });
    form.addEventListener("input", preview);
    preview();
  }
  for (const form of document.querySelectorAll("[data-pc-delete]")) {
    form.addEventListener("submit", event => {
      if (!window.confirm(form.dataset.pcDelete)) event.preventDefault();
    });
  }
  if (document.currentScript?.hasAttribute("data-print-register")) {
    window.addEventListener("load", () => window.print(), {once: true});
  }
})();
