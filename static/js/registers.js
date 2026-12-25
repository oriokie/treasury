/* Progressive enhancement for flat registers. The server owns filtering,
 * pagination, exports, amounts and accounting order. */
(function () {
  "use strict";
  const collator = new Intl.Collator("en", {numeric: true, sensitivity: "base"});
  const regionSelector = ".table-wrap,.table-scroll,.ws-table";
  const initialized = new WeakSet();

  function initRegister(table) {
    if (!table.tHead || table.tHead.rows.length !== 1 || table.tBodies.length !== 1 ||
        table.tFoot || table.querySelector("tbody input,tbody select,tbody textarea,[rowspan],[colspan]")) return;
    const body = table.tBodies[0];
    const rows = Array.from(body.rows);
    if (rows.length < 2) return;
    const headers = Array.from(table.tHead.rows[0].cells);
    const tools = document.createElement("div");
    tools.className = "register-tools no-print";
    const status = document.createElement("span");
    status.setAttribute("role", "status");
    status.textContent = "Sort this page by selecting a column heading.";
    const container = table.closest(regionSelector) || table;
    container.before(tools);
    let count = rows.length;
    let active = null;
    let direction = 0;

    // Sort canonical decimal strings without floating point coercion, display
    // rounding, accounting parentheses or locale-dependent grouping.
    function compareAmount(a, b) {
      const negative = a.startsWith("-");
      if (negative !== b.startsWith("-")) return negative ? -1 : 1;
      const [aa, af = ""] = a.replace(/^-/, "").split(".");
      const [ba, bf = ""] = b.replace(/^-/, "").split(".");
      const width = Math.max(af.length, bf.length);
      const left = aa + af.padEnd(width, "0");
      const right = ba + bf.padEnd(width, "0");
      const order = left.length - right.length || (left === right ? 0 : left < right ? -1 : 1);
      return negative ? -order : order;
    }

    function announce() {
      let sort = "Original order";
      if (active) sort = active.textContent.trim() + ", " + active.getAttribute("aria-sort");
      status.textContent = count + " of " + rows.length + " rows on this page · " + sort;
    }

    if (table.hasAttribute("data-find-rows")) {
      const label = document.createElement("label");
      label.textContent = "Find on this page";
      const input = document.createElement("input");
      input.className = "field";
      input.type = "search";
      label.append(input);
      tools.append(label);
      function filter() {
        const term = input.value.trim().toLocaleLowerCase();
        count = 0;
        for (const row of rows) {
          row.hidden = !row.textContent.toLocaleLowerCase().includes(term);
          if (!row.hidden) count++;
        }
        announce();
      }
      input.addEventListener("input", filter);
      input.addEventListener("keydown", event => {
        if (event.key === "Escape") {
          event.preventDefault();
          input.value = "";
          filter();
        }
      });
    }
    tools.append(status);

    headers.forEach((header, i) => {
      if (!header.hasAttribute("data-order") || header.childElementCount) return;
      const amount = header.dataset.order === "amount";
      const text = header.textContent.trim();
      const values = rows.map(row => {
        const cell = row.cells[i];
        return cell ? (cell.dataset.value ?? cell.textContent.trim()) : "";
      });
      if (amount && values.some(v => !/^-?(?:0|[1-9]\d*)(?:\.\d+)?$/.test(v))) return;
      const button = document.createElement("button");
      button.type = "button";
      button.className = "register-sort";
      button.textContent = text;
      button.setAttribute("aria-label", text + ", sort this page");
      header.replaceChildren(button);
      button.addEventListener("click", () => {
        direction = active !== header ? 1 : direction === 1 ? -1 : 0;
        if (active) active.removeAttribute("aria-sort");
        active = direction ? header : null;
        if (active) active.setAttribute("aria-sort", direction === 1 ? "ascending" : "descending");
        const indices = rows.map((_, index) => index);
        if (direction) indices.sort((a, b) => {
          const order = amount ? compareAmount(values[a], values[b]) : collator.compare(values[a], values[b]);
          return direction * order || a - b;
        });
        body.append(...indices.map(index => rows[index]));
        announce();
      });
    });
  }

  function enhance(root) {
    root.querySelectorAll("table.ledger,table.table").forEach(table => {
      if (initialized.has(table)) return;
      initialized.add(table);
      const region = table.closest(regionSelector);
      if (region && !region.hasAttribute("tabindex")) {
        region.tabIndex = 0;
        if (!region.hasAttribute("role")) region.setAttribute("role", "region");
        if (!region.hasAttribute("aria-label") && !region.hasAttribute("aria-labelledby")) {
          const label = table.caption || table.closest(".card")?.querySelector(".hd") ||
                        document.querySelector("main h1");
          region.setAttribute("aria-label", (label?.textContent.trim() || "Data") + " table");
        }
      }
      if (table.hasAttribute("data-register")) initRegister(table);
    });
  }
  enhance(document);
  document.addEventListener("htmx:afterSwap", event => enhance(event.target.parentElement || document));
})();
