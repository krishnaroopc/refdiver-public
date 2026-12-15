// Font size buttons. Loaded NON-deferred in <head> so the saved size
// is applied before first paint (no flash). The A- / A / A+ strip goes into the library page's
// toolbar row (right-aligned), or at the top of <body> on other pages, once the DOM is ready. No network calls.
(function () {
  "use strict";
  var STEP = 5, MIN = 40, MAX = 150, DEFAULT = 90;
  // v2: the old default was 70, and a saved 70 must not keep the new 90 default away.
  var KEY = "refdiver.fontpct.v2";

  function storageReadPct() {
    try {
      var raw = window.localStorage.getItem(KEY);
      var n = parseInt(raw, 10);
      if (isNaN(n)) { return DEFAULT; }
      return clampPct(n);
    } catch (e) {
      return DEFAULT;
    }
  }

  function storageWritePct(pct) {
    try {
      window.localStorage.setItem(KEY, String(pct));
    } catch (e) {
      /* storage unavailable: the size just is not remembered */
    }
  }

  function clampPct(n) {
    if (n < MIN) { return MIN; }
    if (n > MAX) { return MAX; }
    return Math.round(n / STEP) * STEP;
  }

  var current = storageReadPct();

  function applyPct(pct) {
    current = pct;
    document.documentElement.style.fontSize = pct + "%";
  }

  function change(pct) {
    pct = clampPct(pct);
    applyPct(pct);
    storageWritePct(pct);
  }

  applyPct(current);

  function makeButton(text, aria, onclick) {
    var b = document.createElement("button");
    b.type = "button";
    b.textContent = text;
    b.setAttribute("aria-label", aria);
    b.title = aria;
    b.addEventListener("click", onclick);
    return b;
  }

  function buildStrip() {
    if (document.getElementById("fontsize-strip") || !document.body) { return; }
    var strip = document.createElement("div");
    strip.id = "fontsize-strip";
    strip.setAttribute("role", "group");
    strip.setAttribute("aria-label", "Font size");
    var minus = makeButton("A-", "Decrease font size", function () { change(current - STEP); });
    var plus = makeButton("A+", "Increase font size", function () { change(current + STEP); });
    var label = makeButton("A", "Reset font size to " + DEFAULT + "%", function () { change(DEFAULT); });
    label.className = "fontsize-reset";
    strip.appendChild(minus);
    strip.appendChild(label);
    strip.appendChild(plus);
    var toolbar = document.getElementById("toolbar");
    if (toolbar) { toolbar.appendChild(strip); }
    else { document.body.insertBefore(strip, document.body.firstChild); }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", buildStrip);
  } else {
    buildStrip();
  }
})();
