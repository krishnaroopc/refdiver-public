// Row interaction and details panel (event delegation on #rows, which htmx re-renders).
// Single click opens the details panel after 250 ms; a second click inside
// that time (double-click) cancels it and POSTs /open instead, so the panel
// does not flicker. Clicks on a checkbox, link or [data-no-panel] are ignored.
// Loaded with `defer`; every part feature-detects its elements and does nothing
// on a page that lacks #rows / #panel / #open-msg.
(function () {
  function init() {
    var rows = document.getElementById("rows"), panel = document.getElementById("panel");
    var timer = null, style = null;
    function row(e) {
      if (e.target.closest("a, input, button, select, label, [data-no-panel]")) return null;
      return e.target.closest("tr[data-item-id]");
    }
    function mark() {  // highlight the row whose item the panel shows
      if (!rows || !panel) return;
      var body = panel.querySelector("[data-item-id]");
      var id = body ? body.dataset.itemId : null;
      rows.querySelectorAll("tr[data-item-id]").forEach(function (tr) {
        tr.classList.toggle("selected", tr.dataset.itemId === id);
      });
    }
    function closePanel() { if (!panel) return; panel.innerHTML = ""; mark(); }
    // Inline editing. The metadata controls of #panel-edit-form carry their stored value in data-orig;
    // Save (data-edit-save) and Cancel (data-edit-cancel) are enabled only while a control differs from it.
    // The comparison ignores what the server ignores (whitespace, CRLF), like panel_edit_ui._as_shown.
    function editNorm(value, name) {
      value = String(value == null ? "" : value);
      return name === "abstract" ? value.replace(/\r\n?/g, "\n").trim() : value.split(/\s+/).filter(Boolean).join(" ");
    }
    function editForm() { return panel ? panel.querySelector("#panel-edit-form") : null; }
    function panelEditDirty() {
      var form = editForm();
      if (!form) return false;
      return Array.prototype.some.call(form.querySelectorAll("[data-orig]"), function (c) {
        var orig = c.getAttribute("data-orig");
        if (c.tagName === "INPUT") orig = orig.replace(/[\r\n]/g, "");  // a text input drops line breaks from its value
        return editNorm(c.value, c.name) !== editNorm(orig, c.name);
      });
    }
    function syncEditButtons() {
      var dirty = panelEditDirty();
      panel.querySelectorAll("[data-edit-save], [data-edit-cancel]").forEach(function (b) { b.disabled = !dirty; });
    }
    function cancelEdit() {
      var form = editForm();
      if (!form) return;
      form.querySelectorAll("[data-orig]").forEach(function (c) { c.value = c.getAttribute("data-orig"); });
      syncEditButtons();
    }
    function confirmDiscard() {
      return !panelEditDirty() || window.confirm("Discard unsaved changes?");
    }
    if (rows && panel) {
      rows.addEventListener("click", function (e) {
        var tr = row(e);
        if (!tr) return;
        clearTimeout(timer);
        if (e.detail > 1) return;  // later click of a double-click
        var id = tr.dataset.itemId;
        timer = setTimeout(function () {
          // Asked here, not on the click: a double-click (open the PDF) must not prompt.
          if (!confirmDiscard()) return;
          cancelEdit();  // agreed to discard: the htmx:beforeRequest guard below must not ask again
          htmx.ajax("GET", rows.dataset.panelUrl.replace("{id}", id),
                    { target: "#panel", swap: "innerHTML", values: style ? { style: style } : {} });
        }, 250);
      });
      rows.addEventListener("dblclick", function (e) {
        var tr = row(e);
        if (!tr || !document.getElementById("open-msg")) return;
        clearTimeout(timer);
        if (window.getSelection) window.getSelection().removeAllRanges();
        htmx.ajax("POST", rows.dataset.openUrl,
                  { target: "#open-msg", swap: "innerHTML", values: { item_id: tr.dataset.itemId } });
      });
      document.addEventListener("keydown", function (e) {
        // Not while typing in a field: Esc there must not throw away an unsaved edit.
        if (e.target.closest && e.target.closest("input, textarea, select")) return;
        if (e.key === "Escape" && panel.firstElementChild && confirmDiscard()) closePanel();
      });
      // A saved edit sends the item's table row out of band; keep its tick box state.
      document.body.addEventListener("htmx:oobBeforeSwap", function (e) {
        var t = e.detail.target, f = e.detail.fragment;
        var was = t && t.querySelector ? t.querySelector("input[name=ids]") : null;
        var now = f && f.querySelector ? f.querySelector("input[name=ids]") : null;
        if (was && now) now.checked = was.checked;
      });
      document.addEventListener("change", function (e) {
        if (e.target.id === "cite-style") style = e.target.value;  // kept for the next item
      });
      document.body.addEventListener("htmx:afterSwap", mark);
      // htmx's settle step resets the attributes of a row swapped out of band (same id).
      document.body.addEventListener("htmx:afterSettle", mark);
    }
    if (panel) {
      document.addEventListener("input", function (e) {
        if (e.target.closest && e.target.closest("#panel-edit-form")) syncEditButtons();
      });
      // Any other request that replaces the whole panel (re-fetch, group add/remove, Rename selected)
      // would drop unsaved edits as well, so it asks first; the edit form's own Save is exempt.
      document.body.addEventListener("htmx:beforeRequest", function (e) {
        if (e.detail.target !== panel) return;
        var elt = e.detail.elt;
        if (elt && elt.closest && elt.closest("#panel-edit-form")) return;
        if (!confirmDiscard()) e.preventDefault();
      });
      // A new panel (saved, rejected with the typed text kept, or another item) starts from its own state.
      document.body.addEventListener("htmx:afterSettle", syncEditButtons);
      syncEditButtons();
    }
    document.addEventListener("click", function (e) {
      if (panel && e.target.closest("[data-edit-cancel]")) cancelEdit();
      if (panel && e.target.closest("[data-panel-close]") && confirmDiscard()) closePanel();
      var copy = e.target.closest("[data-copy-target]");
      var src = copy ? document.getElementById(copy.dataset.copyTarget) : null;
      if (copy && src) copyText(src.textContent, copy);
    });
    function copyText(text, btn) {
      var done = function () {
        var old = btn.textContent; btn.textContent = "Copied";
        setTimeout(function () { btn.textContent = old; }, 1200);
      };
      if (navigator.clipboard && window.isSecureContext) {
        navigator.clipboard.writeText(text).then(done, function () { fallback(text, done); });
      } else { fallback(text, done); }
    }
    function fallback(text, done) {
      var ta = document.createElement("textarea");
      ta.value = text; document.body.appendChild(ta); ta.select();
      try { document.execCommand("copy"); done(); } catch (err) {}
      document.body.removeChild(ta);
    }
    // htmx 2 does not swap 4xx/5xx responses; the panel, /open and bulk-group
    // messages are error fragments the user must see. Non-HTML errors (e.g. the
    // 403 text of the Origin check) are shown as escaped text.
    document.body.addEventListener("htmx:beforeSwap", function (e) {
      var t = e.detail.target, xhr = e.detail.xhr;
      if (xhr.status < 400 || !t || ["panel", "open-msg", "panel-cite", "bulk-msg"].indexOf(t.id) < 0) return;
      e.detail.shouldSwap = true;
      e.detail.isError = false;
      if ((xhr.getResponseHeader("Content-Type") || "").indexOf("text/html") !== 0) {
        var span = document.createElement("span");
        span.textContent = "Error " + xhr.status + ": " + (xhr.responseText || "").slice(0, 200);
        e.detail.serverResponse = span.outerHTML;
      }
    });
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();
