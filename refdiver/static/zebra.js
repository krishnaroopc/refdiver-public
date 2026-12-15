// "Alternate row colors" tick box in the library toolbar (loaded with `defer`).
// Toggles the .zebra class on #lib-table (styles in app.css) and remembers the
// choice in local storage. Storage access is wrapped in try/catch: without it
// the box simply starts unticked. No network calls.
(function () {
  "use strict";
  var KEY = "refdiver.zebra";

  function storageRead() {
    try { return window.localStorage.getItem(KEY) === "1"; } catch (e) { return false; }
  }

  function storageWrite(on) {
    try { window.localStorage.setItem(KEY, on ? "1" : "0"); } catch (e) { /* not remembered */ }
  }

  function init() {
    var box = document.getElementById("zebra-toggle"), table = document.getElementById("lib-table");
    if (!box || !table) { return; }
    box.checked = storageRead();
    table.classList.toggle("zebra", box.checked);
    box.addEventListener("change", function () {
      table.classList.toggle("zebra", box.checked);
      storageWrite(box.checked);
    });
  }

  if (document.readyState === "loading") { document.addEventListener("DOMContentLoaded", init); }
  else { init(); }
})();
