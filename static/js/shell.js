/* Navigation, breadcrumbs and search share the same role-filtered links. */
(function () {
  "use strict";
  const root = document.documentElement;
  const nav = document.getElementById("mainnav");
  if (!nav) return;
  const sidebar = document.getElementById("sidebar");
  const drawer = document.getElementById("navscrim");
  const mobile = window.matchMedia("(max-width: 900px)");
  const menu = document.querySelector(".menu-toggle");
  const toggle = document.querySelector(".nav-toggle");
  const palette = document.getElementById("palette");
  const input = document.getElementById("paletteInput");
  const list = document.getElementById("paletteList");
  const status = document.getElementById("paletteStatus");

  // Exclude counts from labels without stripping digits from real names.
  function label(el) {
    return Array.from(el.childNodes).filter(n => n.nodeType === Node.TEXT_NODE)
      .map(n => n.textContent).join("").trim();
  }
  const pages = Array.from(nav.querySelectorAll("a:not([data-short])"));
  const current = pages.find(a => a.href === location.href) ||
    pages.find(a => a.classList.contains("active")) ||
    nav.querySelector("[data-short].active");
  nav.querySelectorAll(".active").forEach(a => a.classList.remove("active"));
  if (current) {
    current.classList.add("active");
    current.setAttribute("aria-current", "page");
  }
  const crumb = document.querySelector(".topbar .bc-current");
  const home = document.querySelector(".topbar .breadcrumb a");
  const group = current && current.closest(".navgrp");
  if (location.pathname === home.pathname) {
    home.remove();
    crumb.textContent = current ? label(current) : "Home";
  } else if (!crumb.textContent) {
    const title = document.querySelector("#main h1");
    crumb.textContent = current && current.pathname === location.pathname ? label(current) :
      (title && title.textContent.trim()) || document.title.split("·")[0].trim();
    if (group) {
      const section = document.createElement("span");
      section.className = "bc-section";
      section.textContent = label(group.querySelector("summary"));
      if (section.textContent !== crumb.textContent) crumb.before(section);
    }
  }
  crumb.title = crumb.textContent;
  nav.querySelectorAll(":scope > a, .navgrp summary").forEach(el => { el.title = label(el); });

  // Keep the header and the navigation below the persistent training warning.
  const training = document.getElementById("trainingBanner");
  if (training) {
    const resize = () => root.style.setProperty("--banner-height", training.offsetHeight + "px");
    resize();
    new ResizeObserver(resize).observe(training);
  }

  // Restore accordions before scrolling. Storage may be blocked by the browser.
  function read(key, local = false) {
    try { return JSON.parse((local ? localStorage : sessionStorage).getItem(key)); }
    catch (_) { return null; }
  }
  function write(key, value, local = false) {
    try { (local ? localStorage : sessionStorage).setItem(key, JSON.stringify(value)); }
    catch (_) { /* navigation still works without persistence */ }
  }
  const stored = read("nav-open", true);
  const groups = stored && typeof stored === "object" ? stored : {};
  nav.querySelectorAll("details[data-grp]").forEach(d => {
    const key = d.dataset.grp;
    if (d.contains(current)) d.open = true;
    else if (typeof groups[key] === "boolean") d.open = groups[key];
    d.addEventListener("toggle", () => {
      groups[key] = d.open;
      write("nav-open", groups, true);
    });
  });
  function restoreScroll() {
    nav.scrollTop = Number(read(nav.dataset.scrollKey)) || 0;
    // Keep the selected page in view if an accordion has expanded above it.
    const target = current && (current.offsetHeight ? current : group && group.querySelector("summary"));
    if (!target || !target.offsetHeight) return;
    const box = nav.getBoundingClientRect(), row = target.getBoundingClientRect();
    if (row.top < box.top || row.bottom > box.bottom) nav.scrollTop += row.top - box.top - 60;
  }
  function saveScroll() {
    if (nav.clientHeight) write(nav.dataset.scrollKey, nav.scrollTop);
  }
  let saveTimer;
  nav.addEventListener("scroll", () => {
    clearTimeout(saveTimer);
    saveTimer = setTimeout(saveScroll, 120);
  });
  nav.addEventListener("click", saveScroll);
  window.addEventListener("pagehide", saveScroll);

  // Quick collapse is local to this tab. An explicit Appearance selection wins.
  let preferred = root.dataset.sidebar || "expanded";
  function syncToggle() {
    const expanded = root.dataset.sidebar !== "icon";
    toggle.title = expanded ? "Collapse sidebar" : "Expand sidebar";
    toggle.setAttribute("aria-label", toggle.title);
    toggle.setAttribute("aria-expanded", String(expanded));
  }
  function setSidebar(mode) {
    root.dataset.sidebar = mode;
    write("nav-mode", { preferred, mode });
    syncToggle();
  }
  const last = read("nav-mode");
  if (last && last.preferred === preferred) root.dataset.sidebar = last.mode;
  syncToggle();
  toggle.addEventListener("click", () => {
    setSidebar(root.dataset.sidebar === "icon" ? (preferred === "compact" ? "compact" : "expanded") : "icon");
  });
  root.addEventListener("sidebarpreference", () => {
    preferred = root.dataset.sidebar;
    setSidebar(preferred);
  });
  document.querySelector('button[name="reset"]')?.form?.addEventListener("submit", event => {
    if (!event.defaultPrevented && document.getElementById("prefForm")) write("nav-mode", null);
  });
  nav.querySelectorAll(".navgrp summary").forEach(summary => {
    summary.addEventListener("click", e => {
      if (mobile.matches || root.dataset.sidebar !== "icon") return;
      e.preventDefault();
      setSidebar(preferred === "compact" ? "compact" : "expanded");
      summary.parentElement.open = true;
      summary.scrollIntoView({ block: "nearest" });
    });
  });
  if (!mobile.matches) requestAnimationFrame(restoreScroll);

  // Move the same navigation into a modal on phones. Native dialogs handle
  // focus containment, Escape, return focus and inert background controls.
  menu.addEventListener("click", () => {
    drawer.append(sidebar);
    drawer.showModal();
    menu.setAttribute("aria-expanded", "true");
    restoreScroll();
  });
  sidebar.querySelector(".drawer-close").addEventListener("click", () => drawer.close());
  drawer.addEventListener("close", () => {
    drawer.before(sidebar);
    menu.setAttribute("aria-expanded", "false");
    if (!mobile.matches) restoreScroll();
  });
  mobile.addEventListener("change", () => {
    if (drawer.open) drawer.close();
    else if (!mobile.matches) restoreScroll();
  });
  [drawer, palette].forEach(dialog => {
    dialog.addEventListener("click", e => {
      if (e.target === dialog) dialog.close();
    });
  });
  document.querySelectorAll(".topbar details.dd").forEach(d => {
    d.addEventListener("keydown", e => {
      if (d.open && e.key === "Escape") {
        d.open = false;
        d.querySelector("summary").focus();
      }
    });
    d.addEventListener("focusout", e => {
      if (e.relatedTarget && !d.contains(e.relatedTarget)) d.open = false;
    });
  });

  // Index actual links only. Account actions and favourites are searchable
  // alongside modules, with one entry per destination.
  const links = new Map();
  function index(el, section) {
    if (!links.has(el.href)) links.set(el.href, { href: el.href, label: label(el), group: section });
  }
  pages.forEach(a => {
    const parent = a.closest(".navgrp");
    index(a, parent ? label(parent.querySelector("summary")) : "");
  });
  nav.querySelectorAll("a[data-short]").forEach(a => index(a, a.closest("#navFavourites") ? "Favourites" : "Most used"));
  document.querySelectorAll(".dd-new a").forEach(a => index(a, "New"));
  document.querySelectorAll(".dd-user a").forEach(a => index(a, "Account"));

  let selected = 0, timer, request;
  function select(index) {
    const previous = list.children[selected];
    if (previous) {
      previous.classList.remove("sel");
      previous.setAttribute("aria-selected", "false");
    }
    selected = Math.max(0, Math.min(index, list.children.length - 1));
    const row = list.children[selected];
    if (!row) {
      input.removeAttribute("aria-activedescendant");
      return;
    }
    row.classList.add("sel");
    row.setAttribute("aria-selected", "true");
    input.setAttribute("aria-activedescendant", row.id);
    row.scrollIntoView({ block: "nearest" });
  }
  function addResult(item) {
    const row = document.createElement("a");
    row.href = item.href;
    if (row.origin !== location.origin || !["https:", "http:"].includes(row.protocol)) return;
    row.className = "pi";
    row.tabIndex = -1;
    row.id = "palette-item-" + list.children.length;
    row.setAttribute("role", "option");
    row.setAttribute("aria-selected", "false");
    const name = document.createElement("span");
    name.textContent = item.label;
    if (item.sublabel) {
      const sub = document.createElement("span");
      sub.className = "ps";
      sub.textContent = item.sublabel;
      name.append(sub);
    }
    const section = document.createElement("span");
    section.className = "pg";
    section.textContent = item.group;
    row.append(name, section);
    list.append(row);
  }
  function cancelSearch() {
    clearTimeout(timer);
    if (request) request.abort();
  }
  function search() {
    cancelSearch();
    const q = input.value.trim().toLowerCase();
    const records = palette.dataset.url && q.length >= 2;
    list.replaceChildren();
    // Direct page matches precede group matches ("Funds" before "Refunds").
    const pages = Array.from(links.values());
    const rank = item => item.label.toLowerCase().startsWith(q) ? 0 :
      item.label.toLowerCase().includes(q) ? 1 : 2;
    const matches = q ? pages.filter(i => (i.label + " " + i.group).toLowerCase().includes(q))
      .sort((a, b) => rank(a) - rank(b)) : pages.slice(0, 8);
    matches.forEach(addResult);
    select(0);
    status.textContent = records ? "Searching records…" : list.childElementCount ? "" : "No matches";
    if (!records) return;
    timer = setTimeout(async () => {
      request = new AbortController();
      const signal = request.signal;
      try {
        const response = await fetch(palette.dataset.url + "?q=" + encodeURIComponent(q), {
          signal, headers: { "X-Requested-With": "fetch" }
        });
        if (!response.ok) throw new Error();
        const data = await response.json();
        if (signal.aborted) return;
        data.results.forEach(addResult);
        if (!input.hasAttribute("aria-activedescendant")) select(0);
        status.textContent = list.childElementCount ? "" : "No matches";
      } catch (_) {
        if (!signal.aborted) status.textContent = "Records unavailable. You can still search pages.";
      }
    }, 180);
  }
  window.openPalette = function () {
    if (!palette.open) {
      palette.showModal();
      input.value = "";
      search();
    }
    input.focus();
  };
  document.querySelector(".searchbox").addEventListener("click", window.openPalette);
  palette.querySelector(".palette-close").addEventListener("click", () => palette.close());
  palette.addEventListener("close", cancelSearch);
  input.addEventListener("input", search);
  input.addEventListener("keydown", e => {
    if (e.isComposing) return;
    if (e.key === "Enter") {
      const choice = list.children[selected];
      if (choice) choice.click();
    } else if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      select(selected + (e.key === "ArrowDown" ? 1 : -1));
    }
  });
  document.addEventListener("keydown", e => {
    if (e.defaultPrevented || e.isComposing || e.altKey) return;
    const editing = e.target.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(e.target.tagName);
    if (((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") || (e.key === "/" && !editing)) {
      e.preventDefault();
      window.openPalette();
    }
  });
})();
