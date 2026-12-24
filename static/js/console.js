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
      var id = decodeURIComponent(location.hash.slice(1));
      var target = id && document.getElementById(id);
      var panel = (target && target.closest(".tab-panel")) || panels[0];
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
    var menu = function (open) {
      side.classList.toggle("open", open);
      scrim.classList.toggle("show", open);
      toggle.setAttribute("aria-expanded", open ? "true" : "false");
    };
    toggle.addEventListener("click", function () { menu(!side.classList.contains("open")); });
    scrim.addEventListener("click", function () { menu(false); });
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape" && side.classList.contains("open")) { menu(false); toggle.focus(); }
    });
  }

  // ---- a sent form shows it is working, and can't be sent twice
  document.addEventListener("submit", function (e) {
    var form = e.target, b = e.submitter;
    // getAttribute: a field called "method" would hide form.method
    if ((form.getAttribute("method") || "").toLowerCase() !== "post"
        || form.getAttribute("target") === "_blank" || !b) { return; }
    if (form.dataset.sent) { e.preventDefault(); return; }
    form.dataset.sent = "1";
    b.setAttribute("aria-busy", "true");
  });
  window.addEventListener("pageshow", function () {   // back button: usable again
    document.querySelectorAll("form[data-sent]").forEach(function (f) { delete f.dataset.sent; });
    document.querySelectorAll("[aria-busy]").forEach(function (b) { b.removeAttribute("aria-busy"); });
  });
})();
