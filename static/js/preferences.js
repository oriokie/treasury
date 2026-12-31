/* Appearance & Preferences — live apply + auto-save.
   Applies changes to <html> instantly and persists each change to the server
   via /preferences/update/. Modular: every control is wired by data-pref. */
(function () {
  "use strict";
  var root = document.documentElement;
  var form = document.getElementById("prefForm");
  if (!form) return;

  function csrf() {
    var el = form.querySelector("[name=csrfmiddlewaretoken]");
    return el ? el.value : "";
  }

  const read = id => JSON.parse(document.getElementById(id)?.textContent || "{}");
  const saved = read("initialPrefs");
  const looks = read("workspaceLooks");
  const queue = [];
  const status = document.getElementById("prefStatus");
  const error = document.getElementById("prefError");
  const colour = document.getElementById("accentCustom");
  const hex = document.getElementById("accentHex");
  const reset = document.querySelector('button[name="reset"]');
  const desktop = document.getElementById("desktopState");
  const notices = window.__prefs || {};
  const widgets = document.getElementById("widgetList");
  if (widgets) saved.dashboard_widgets = widgetOrder();
  const attrs = {
    theme: "theme", chart_palette: "palette", accent: "accent", font_size: "font", font_family: "fontfamily",
    sidebar_style: "sidebarstyle", layout_width: "width", card_style: "cards",
    density: "density", heading_font: "headings", figure_font: "figures", table_grid: "grid"
  };
  const toggles = {
    table_stripes: ["stripes", false, "off"], sticky_headers: ["stickyhead", false, "off"],
    high_contrast: ["contrast", true, "high"], reduced_motion: ["motion", true, "reduced"],
    large_targets: ["targets", true, "large"], focus_indicators: ["focus", false, "off"]
  };

  function widgetOrder() {
    return Array.from(widgets.querySelectorAll(".wl-item"), li => ({
      key: li.dataset.key, visible: li.querySelector(".wl-vis").checked
    }));
  }

  function describeDesktop() {
    if (!desktop) return;
    if (!notices.desktop) desktop.textContent = "";
    else if (!("Notification" in window)) desktop.textContent = "This browser does not support desktop notifications.";
    else desktop.textContent = {
      default: "Use Test notifications to allow alerts in this browser.",
      denied: "Notifications are blocked. Allow them in your browser settings to receive alerts here.",
      granted: "This browser allows desktop notifications."
    }[Notification.permission];
  }

  function pressed(button, on) {
    button.classList.toggle("on", on);
    button.setAttribute("aria-pressed", on);
  }

  function showLook(values) {
    form.querySelectorAll("[data-look]").forEach(button => {
      const options = looks[button.dataset.look];
      pressed(button, Object.keys(options).every(key => values[key] === options[key]));
    });
    form.querySelectorAll("[data-sample-amount]").forEach(el => {
      el.textContent = values.negatives === "PARENS" ? "(1,234.50)" : "−1,234.50";
    });
  }

  function apply(key, value) {
    const control = form.querySelector('[data-pref="' + key + '"]');
    if (control) {
      if (control.type === "checkbox") control.checked = value;
      else if (control.matches("select,input")) {
        // Do not overwrite a new number still being typed.
        if (control.type !== "number" || document.activeElement !== control) control.value = value;
      } else {
        control.querySelectorAll("[data-val]").forEach(b => pressed(b, b.dataset.val === value));
      }
    }
    if (attrs[key]) root.dataset[attrs[key]] = String(value).toLowerCase();
    if (toggles[key]) {
      const [attr, when, flag] = toggles[key];
      if (value === when) root.dataset[attr] = flag;
      else delete root.dataset[attr];
    }
    switch (key) {
      case "sidebar":
        root.dataset.sidebar = value.toLowerCase();
        root.dispatchEvent(new CustomEvent("sidebarpreference"));
        break;
      case "toasts_enabled": notices.toasts = value; break;
      case "toast_duration": notices.duration = value; break;
      case "desktop_notifications": notices.desktop = value; describeDesktop(); break;
      case "reduced_motion": notices.motion = value ? "reduced" : "normal"; break;
    }
  }

  // Apply just the fields from this edit, preserving newer in-flight choices.
  function display(changes) {
    const current = Object.assign({}, saved, ...queue.map(item => item.changes));
    for (const key of Object.keys(changes)) apply(key, current[key]);
    if ("accent" in changes && hex) {
      const swatch = form.querySelector(".accent-picker button.on");
      const value = swatch ? swatch.dataset.hex : current.accent_custom;
      if (document.activeElement !== hex) hex.value = value;
      colour.value = value;
    }
    showLook(current);
  }

  // Issue requests in order. Do not let a late reply replace a newer choice.
  async function flush() {
    if (reset) reset.disabled = true;
    if (status) status.textContent = "Saving…";
    if (error) error.textContent = "";
    while (queue.length) {
      const {key, value, changes} = queue[0];
      let failed = false;
      try {
        const body = new URLSearchParams({csrfmiddlewaretoken: csrf(), key, value});
        const response = await fetch(form.dataset.url || "/preferences/update/", {
          method: "POST", headers: {"X-Requested-With": "XMLHttpRequest"}, body, keepalive: true
        });
        if (!response.ok) throw new Error("Save failed");
        const result = await response.json();
        if (!result.ok) throw new Error("Invalid preference");
        Object.assign(saved, result.values || changes);
        if ("accent" in changes && result.fill) root.style.setProperty("--pref-accent", result.fill);
      } catch (_) {
        failed = true;
        if (error) error.textContent = "Couldn’t save the change. Check your connection and try again.";
      }
      queue.shift();
      display(changes);
      if (failed && key === "accent_custom" && hex?.value === value) hex.value = colour.value;
      if (failed && key === "dashboard_widgets" && !queue.some(item => item.key === key)) {
        for (const widget of saved.dashboard_widgets) {
          const row = Array.from(widgets.children).find(li => li.dataset.key === widget.key);
          row.querySelector(".wl-vis").checked = widget.visible;
          widgets.append(row);
        }
        document.getElementById("widgetPosition").textContent = "Restored the last saved layout.";
      }
    }
    if (reset) reset.disabled = false;
    if (status) status.textContent = error?.textContent ? "" : "Saved";
  }

  function save(key, value) {
    let changes = {[key]: value};
    if (key === "look") changes = looks[value];
    if (key === "accent_custom") changes = {accent: "custom", accent_custom: value};
    if (key === "dashboard_widgets") value = JSON.stringify(value);
    queue.push({key, value, changes});
    display(changes);
    if (queue.length === 1) flush();
  }
  form.addEventListener("submit", event => event.preventDefault());
  window.addEventListener("beforeunload", event => {
    if (!queue.length) return;
    event.preventDefault();
    event.returnValue = true;
  });

  // --- Tabs ---
  var tabs = Array.from(document.querySelectorAll(".pref-tabs .pt"));
  tabs.forEach(function (tab, index) {
    tab.addEventListener("keydown", function (event) {
      var target;
      switch (event.key) {
        case "ArrowRight": target = (index + 1) % tabs.length; break;
        case "ArrowLeft": target = (index + tabs.length - 1) % tabs.length; break;
        case "Home": target = 0; break;
        case "End": target = tabs.length - 1; break;
        default: return;
      }
      event.preventDefault();
      tabs[target].focus();
      tabs[target].click();
    });
    tab.addEventListener("click", function () {
      var pane = tab.dataset.pane;
      document.querySelectorAll(".pref-tabs .pt").forEach(function (t) {
        var on = t === tab; t.classList.toggle("active", on);
        t.tabIndex = on ? 0 : -1;
        t.setAttribute("aria-selected", on ? "true" : "false");
      });
      document.querySelectorAll(".pref-pane").forEach(function (p) {
        p.hidden = p.dataset.pane !== pane;
      });
    });
  });

  form.querySelectorAll("[data-look]").forEach(button => {
    button.addEventListener("click", () => save("look", button.dataset.look));
  });
  form.querySelectorAll("[data-pref] button[data-val]").forEach(button => {
    pressed(button, button.classList.contains("on"));
    button.addEventListener("click", () => save(button.closest("[data-pref]").dataset.pref, button.dataset.val));
  });
  if (colour && hex) {
    colour.addEventListener("input", () => { hex.value = colour.value; });
    colour.addEventListener("change", () => save("accent_custom", colour.value));
    function useHex() {
      hex.value = hex.value.trim();
      if (hex.reportValidity()) save("accent_custom", hex.value);
    }
    document.getElementById("applyColour").addEventListener("click", useHex);
    hex.addEventListener("keydown", event => {
      if (event.key === "Enter") { event.preventDefault(); useHex(); }
    });
  }

  form.querySelectorAll("input[data-pref],select[data-pref]").forEach(control => {
    control.addEventListener("change", () => {
      if (!control.reportValidity()) {
        control.setAttribute("aria-invalid", "true");
        if (error) error.textContent = "Enter a whole number from " + control.min + " to " + control.max + ".";
        if (status) status.textContent = "";
        return;
      }
      control.removeAttribute("aria-invalid");
      save(control.dataset.pref, control.type === "checkbox" ? control.checked : control.value);
    });
    if (control.type === "number") {
      control.addEventListener("keydown", event => {
        if (event.key === "Enter") { event.preventDefault(); control.blur(); }
      });
    }
  });

  // --- Dashboard widgets: visibility + drag reorder ---
  const list = widgets;
  if (list) {
    function persistWidgets() { save("dashboard_widgets", widgetOrder()); }
    list.addEventListener("click", function (event) {
      var button = event.target.closest("button[data-move]");
      if (!button) return;
      var row = button.closest(".wl-item");
      var up = button.dataset.move === "up";
      var other = up ? row.previousElementSibling : row.nextElementSibling;
      if (!other) return;
      list.insertBefore(row, up ? other : other.nextSibling);
      button.focus();
      var pos = Array.from(list.children).indexOf(row) + 1;
      document.getElementById("widgetPosition").textContent =
        row.querySelector(".wl-label").textContent + " moved to " + pos + " of " + list.children.length;
      persistWidgets();
    });
    list.querySelectorAll(".wl-vis").forEach(function (cb) {
      cb.addEventListener("change", persistWidgets);
    });
    var dragEl = null;
    list.addEventListener("dragstart", function (e) {
      var li = e.target.closest(".wl-item"); if (!li) return;
      dragEl = li; li.classList.add("dragging");
    });
    list.addEventListener("dragend", function () {
      if (dragEl) dragEl.classList.remove("dragging");
      list.querySelectorAll(".drop-target").forEach(function (x) { x.classList.remove("drop-target"); });
      dragEl = null; persistWidgets();
    });
    list.addEventListener("dragover", function (e) {
      e.preventDefault();
      var li = e.target.closest(".wl-item");
      if (!dragEl || !li || li === dragEl) return;
      var rect = li.getBoundingClientRect();
      var after = (e.clientY - rect.top) > rect.height / 2;
      list.insertBefore(dragEl, after ? li.nextSibling : li);
    });
  }

  describeDesktop();
  showLook(saved);
  const test = document.getElementById("testToast");
  if (test) test.addEventListener("click", async () => {
    const message = document.getElementById("noticeResult");
    if (notices.desktop && "Notification" in window && Notification.permission === "default") {
      try { await Notification.requestPermission(); } catch (_) { /* blocked by browser */ }
      describeDesktop();
    }
    const sample = "This is a sample notification.";
    message.textContent = notices.toasts ? "" : "Toasts are off. " + sample;
    if (window.toast) window.toast(sample, "success");
  });
  const editor = document.getElementById("prefEditor");
  if (editor) editor.hidden = false;
})();
