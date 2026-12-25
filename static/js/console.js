/* The platform console: tabs on a church's page, the phone menu, and a busy
   mark on a button while its form is sent. Every page works without it. */
(function () {
  "use strict";

  // ---- tabs. The address keeps the open tab (#licence), so a link or a saved
  // form comes back to it. An id inside a panel opens the panel it is in.
  var box = document.querySelector("[data-tabs]");
  if (box) {
    var links = Array.prototype.slice.call(box.querySelectorAll(".tabs a"));
    var panels = Array.prototype.slice.call(box.querySelectorAll(".tab-panel"));
    var show = function () {
      var id;
      try { id = decodeURIComponent(location.hash.slice(1)); }
      catch (_) { id = ""; } // A truncated bookmark still opens the first panel.
      var target = id && document.getElementById(id);
      var panel = (target && target.closest(".tab-panel")) || panels[0];
      if (!panel) { return; }
      panels.forEach(function (p) { p.classList.toggle("on", p === panel); });
      links.forEach(function (a) {
        var on = a.getAttribute("href") === "#" + panel.id;
        a.classList.toggle("on", on);
        if (on) { a.setAttribute("aria-current", "true"); } else { a.removeAttribute("aria-current"); }
      });
      if (target && target.tagName === "DETAILS") { target.open = true; }
    };
    box.classList.add("js-tabs");
    show();
    var bar = box.querySelector(".tabs"), on = box.querySelector(".tabs a.on");
    if (bar && on) { bar.scrollLeft = on.offsetLeft - bar.offsetLeft - 60; }   // phones
    window.addEventListener("hashchange", show);
    box.addEventListener("click", function (e) {
      var a = e.target.closest(".tabs a");
      if (!a) { return; }
      e.preventDefault();               // no jump down the page
      history.pushState(null, "", a.getAttribute("href"));
      show();
    });
    window.addEventListener("popstate", show);
  }

  // ---- phone menu
  var side = document.getElementById("sidebar");
  var scrim = document.getElementById("navscrim");
  var toggle = document.getElementById("menuToggle");
  if (side && scrim && toggle) {
    var narrow = window.matchMedia("(max-width: 900px)");
    var main = document.querySelector(".main"), skip = document.querySelector(".skip-link");
    var closeMenu = document.getElementById("menuClose");
    var menu = function (open) {
      var wasOpen = side.classList.contains("open");
      open = open && narrow.matches;
      side.classList.toggle("open", open);
      scrim.classList.toggle("show", open);
      toggle.setAttribute("aria-expanded", String(open));
      side.inert = narrow.matches && !open;
      if (main) { main.inert = open; }
      if (skip) { skip.inert = open; }
      if (open) { (side.querySelector('a[aria-current]') || side.querySelector("a")).focus(); }
      else if (wasOpen && narrow.matches) { toggle.focus(); }
    };
    menu(false);
    narrow.addEventListener("change", function () {
      var moving = narrow.matches && side.contains(document.activeElement);
      menu(false);
      if (moving) { toggle.focus(); }
    });
    toggle.addEventListener("click", function () { menu(true); });
    if (closeMenu) { closeMenu.addEventListener("click", function () { menu(false); }); }
    scrim.addEventListener("click", function () { menu(false); });
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape" && side.classList.contains("open")) { menu(false); }
    });
    window.addEventListener("pageshow", function () { menu(false); });
  }

  // ---- a sent form shows it is working, and can't be sent twice
  document.addEventListener("submit", function (e) {
    var form = e.target, b = e.submitter;
    // getAttribute: a field called "method" would hide form.method
    if (e.defaultPrevented || (form.getAttribute("method") || "").toLowerCase() !== "post"
        || form.getAttribute("target") === "_blank" || !b) { return; }
    if (form.dataset.sent) { e.preventDefault(); return; }
    form.dataset.sent = "1";
    b.setAttribute("aria-busy", "true");
  });
  window.addEventListener("pageshow", function () {   // back button: usable again
    document.querySelectorAll("form[data-sent]").forEach(function (f) { delete f.dataset.sent; });
    document.querySelectorAll("[aria-busy]").forEach(function (b) { b.removeAttribute("aria-busy"); });
  });

  // ---- copy buttons
  document.addEventListener("click", function (e) {
    var b = e.target.closest("[data-copy]");
    if (!b) { return; }
    var code = b.parentNode.querySelector("code");
    var manual = function () {
      var range = document.createRange(), selection = window.getSelection();
      range.selectNodeContents(code);
      selection.removeAllRanges();
      selection.addRange(range);
      b.textContent = "Selected. Copy manually";
      setTimeout(function () { b.textContent = "Copy"; }, 4000);
    };
    if (!navigator.clipboard) { manual(); return; }
    navigator.clipboard.writeText(code.textContent).then(function () {
      b.textContent = "Copied";
      setTimeout(function () { b.textContent = "Copy"; }, 1800);
    }, manual);
  });

  // ---- a new church's progress, redrawn when something on it changes
  var watch = function () {
    var now = document.getElementById("setup");
    if (!now || !now.hasAttribute("data-live")) { return; }
    setTimeout(function () {
      fetch(location.pathname, { credentials: "same-origin" }).then(function (r) { return r.text(); })
        .then(function (html) {
          var next = new DOMParser().parseFromString(html, "text/html").getElementById("setup");
          var link = now.querySelector(".flash.success");   // a sign-in link being copied stays
          if (next && !link && next.dataset.signature !== now.dataset.signature) { now.replaceWith(next); }
          watch();
        }).catch(watch);
    }, 3000);
  };
  watch();

  // ---- the new-church and signup wizards: one form, a step at a time. Each step is
  // checked by the server before the next one opens.
  var wiz = document.querySelector("[data-wizard]");
  if (wiz) {
    var secs = Array.prototype.slice.call(wiz.querySelectorAll("[data-step]"));
    var names = secs.map(function (s) { return s.dataset.step; });
    var marks = names.map(function (n) { return wiz.querySelector('[data-go="' + n + '"]'); });
    var back = wiz.querySelector("[data-back]"), next = wiz.querySelector("[data-next]");
    var finish = wiz.querySelector("[data-finish]");
    var at = 0, reached = 0, busy = false;
    var el = function (n) { return wiz.elements[n]; };
    var val = function (n) { return el(n) ? el(n).value.trim() : ""; };

    // licence cards set the plain licence and plan fields
    var pick = function () {
      var c = wiz.querySelector("[name=choice]:checked");
      if (!c) { return; }
      el("licence").value = c.value === "open" ? "open" : "trial";
      el("plan").value = c.value === "open" ? "" : c.value;
    };
    var chosen = val("licence") === "open" ? "open" : val("plan");
    Array.prototype.forEach.call(wiz.querySelectorAll("[name=choice]"), function (c) {
      c.checked = c.value === chosen;
      c.addEventListener("change", pick);
    });

    // the address follows the name until it is typed by hand
    var common = ["sda", "church", "adventist", "seventh", "day", "the", "of"];
    var reserved = wiz.dataset.reserved.split(",");
    var typed = !!val("code");
    var suggest = function () {
      var words = val("church_name").toLowerCase().normalize("NFD").replace(/[^a-z0-9 -]/g, "")
        .split(/[ -]+/).filter(Boolean);
      var kept = words.filter(function (w) { return common.indexOf(w) < 0; });
      var code = (kept.length ? kept : words).join("-").replace(/^[^a-z]+/, "").slice(0, 30).replace(/-+$/, "");
      return reserved.indexOf(code) < 0 ? code : code + "-sda";
    };
    el("church_name").addEventListener("input", function () {
      if (!typed) { el("code").value = suggest(); clear(el("code").closest(".cf")); }
    });
    el("code").addEventListener("input", function () { typed = !!val("code"); });

    var host = function () {
      return val("host") || val("code").toLowerCase() + (wiz.dataset.domain ? "." + wiz.dataset.domain : "");
    };
    var fill = function () {
      var db = wiz.dataset.prefix + val("code").toLowerCase().replace(/-/g, "_");
      var set = function (sel, text) { var n = wiz.querySelector(sel); if (n) { n.textContent = text; } };
      set("[data-db-name]", db.slice(0, 64)); set("[data-db-user]", db.slice(0, 47));
      if (el("db_name") && el("db_name").type !== "hidden") {
        el("db_name").placeholder = db.slice(0, 64); el("db_user").placeholder = db.slice(0, 47);
      }
      var c = wiz.querySelector("[name=choice]:checked, [type=radio][name=plan]:checked");
      Array.prototype.forEach.call(wiz.querySelectorAll("[data-sum]"), function (n) {
        var k = n.dataset.sum;
        n.textContent = (k === "host" ? host() : k === "licence" || k === "plan" ? (c ? c.dataset.label : "") : val(k)) || "Not given";
      });
    };

    // "back" on a phone goes to the step before, not off the page
    var openStep = function (i, focus, keep) {
      if (!keep) { history[focus ? "pushState" : "replaceState"]({ step: i }, ""); }
      at = i; reached = Math.max(reached, i);
      secs.forEach(function (s, n) { s.classList.toggle("now", n === i); });
      marks.forEach(function (m, n) {
        m.parentNode.className = n === i ? "now" : n < i ? "past" : "";
        m.disabled = n > reached;
        if (n === i) { m.setAttribute("aria-current", "step"); } else { m.removeAttribute("aria-current"); }
      });
      back.hidden = i === 0;
      next.hidden = i === secs.length - 1;
      finish.hidden = !next.hidden;
      fill();
      if (focus) { secs[i].querySelector("h2").focus({ preventScroll: true }); window.scrollTo(0, 0); }
    };

    var clear = function (sec) {
      Array.prototype.forEach.call(sec.querySelectorAll(".err"), function (n) { n.remove(); });
    };
    var complain = function (sec, errors) {
      clear(sec);
      Object.keys(errors).forEach(function (f, n) {
        var input = el(f);
        if (input && !input.tagName) { input = input[0]; }      // radio buttons
        var box = input && input.closest(".cf");
        var e = document.createElement("span");
        e.className = "err"; e.setAttribute("role", "alert"); e.textContent = errors[f];
        if (box) { var d = box.closest("details"); if (d) { d.open = true; } }
        (box || sec).appendChild(e);
        if (n === 0 && box) { input.focus(); }
      });
    };

    // a complaint goes as soon as its field is changed
    ["input", "change"].forEach(function (kind) {
      wiz.addEventListener(kind, function (e) { var b = e.target.closest(".cf"); if (b) { clear(b); } });
    });

    // go to step i, checking every step from this one up to it
    var go = function (i) {
      if (i <= at) { openStep(i, true); return; }
      if (busy) { return; }
      var data = new FormData(wiz), sec = secs[at];
      data.append("step", names[at]);
      busy = true; next.setAttribute("aria-busy", "true");
      fetch(wiz.dataset.check, { method: "POST", body: data, credentials: "same-origin" })
        .then(function (r) { if (!r.ok) { throw new Error(r.status); } return r.json(); })
        .then(function (d) {
          busy = false; next.removeAttribute("aria-busy");
          if (Object.keys(d.errors).length) { complain(sec, d.errors); return; }
          clear(sec); openStep(at + 1, at + 1 === i);
          if (at < i) { go(i); }
        }).catch(function () {
          busy = false; next.removeAttribute("aria-busy");
          clear(sec);
          var e = document.createElement("span");
          e.className = "err"; e.setAttribute("role", "alert");
          e.textContent = "This couldn't be checked. Reload the page if it keeps happening.";
          sec.appendChild(e);
        });
    };
    back.addEventListener("click", function () { go(at - 1); });
    next.addEventListener("click", function () { go(at + 1); });
    marks.forEach(function (m, i) { m.addEventListener("click", function () { go(i); }); });
    wiz.addEventListener("keydown", function (e) {
      if (e.key === "Enter" && e.target.tagName === "INPUT" && at < secs.length - 1) { e.preventDefault(); go(at + 1); }
    });
    window.addEventListener("popstate", function (e) {
      if (e.state && e.state.step < secs.length) { openStep(Math.min(e.state.step, reached), true, true); }
    });
    wiz.classList.add("on");
    openStep(Math.max(0, names.indexOf(wiz.dataset.open)), false);
  }
})();
