// Library table behaviour (loaded with `defer`): header sorting arrows, column
// show/hide, drag-to-move, drag-to-resize, and saving the layout. No network
// calls: the layout is purely local; the only requests are the htmx ones that
// the header cells and search box already declare.
//
// LAYOUT MECHANISM (kept deliberately simple)
//   * The header (<thead>) and <colgroup> are NOT re-rendered by htmx; only
//     #rows is. Every th, td and col carries data-col="<key>" (select, title,
//     authors, year, journal, folder, doi, status). "select" is pinned first.
//   * Order: moving a column re-appends its th, its <col> and every td of
//     every row in the new order. Rows swapped in later (/items, and the
//     out-of-band single-row swap after a panel edit) are put into the same
//     order by relayoutRows(), which runs on htmx:afterSwap, htmx:oobAfterSwap
//     and htmx:afterSettle (afterSwap is synchronous with the swap, so there is
//     no repaint with the wrong order). No MutationObserver.
//   * Hidden columns: table#lib-table[data-hidden="title doi"] plus one CSS rule
//     per key in app.css sets display:none on th, td and col, so new rows are
//     hidden with no per-row work. Rows with a colspan (empty table, pager)
//     get their colspan set to the visible column count.
//   * Widths: table-layout:fixed; each <col> has a default width in HTML. The
//     first resize freezes all visible columns at their current pixel width
//     (so dragging one edge does not rescale the others); the table width is
//     then the sum of the column widths and the pane scrolls horizontally.
//   * Saved layout (browser local storage, key refdiver.columns.v1):
//     {order:[keys], hidden:[keys], widths:{key:px}}. Read and written only by
//     storageRead()/storageWrite(), which wrap every access in try/catch, so the
//     page works when storage is unavailable; corrupt or unknown data is
//     ignored by sanitize(). Keys missing from a saved order (new columns) are
//     inserted at their default position, unknown keys are dropped.
//
// DRAG MECHANISM: pointer events (mouse/pen; touch is ignored) with document
// level move/up listeners, not HTML5 drag-and-drop, because DnD would start a
// native drag image and swallow the click that sorting relies on. A move
// starts only after the pointer travels 5 px, so a plain click still sorts. A
// drag that moved sets a flag and a capture-phase document click listener eats
// the click that the browser fires afterwards, so htmx never sees it. The
// resize handle (.col-resizer, added by this script) stops its pointerdown, so
// it never starts a move. Enter on a header is untouched (htmx keydown).
(function () {
  "use strict";
  var STORE_KEY = "refdiver.columns.v1";
  var MIN_W = 40, MAX_W = 4000, DRAG_PX = 5;

  // ---- storage (the only code that touches browser storage) ----
  function storageRead() {
    try {
      var raw = window.localStorage.getItem(STORE_KEY);
      return raw ? JSON.parse(raw) : null;
    } catch (err) { return null; }
  }
  function storageWrite(value) {
    try {
      if (value === null) window.localStorage.removeItem(STORE_KEY);
      else window.localStorage.setItem(STORE_KEY, JSON.stringify(value));
    } catch (err) { /* unavailable or full: the layout just is not remembered */ }
  }

  // ---- header sorting (moved from the old inline script in index.html) ----
  // Clicking a sortable header: same column flips direction, a new column
  // starts ascending. Updates the hidden sort/desc inputs (which the search
  // box and group select include) and the arrows; htmx reloads #rows only.
  document.body.addEventListener("htmx:configRequest", function (e) {
    var th = e.detail.elt;
    if (!th || !th.dataset || !th.dataset.sort) return;
    var sortIn = document.querySelector("input[name=sort]");
    var descIn = document.querySelector("input[name=desc]");
    if (!sortIn || !descIn) return;
    var key = th.dataset.sort;
    var desc = sortIn.value === key ? descIn.value !== "true" : false;
    sortIn.value = key;
    descIn.value = desc ? "true" : "false";
    e.detail.parameters["sort"] = key;
    e.detail.parameters["desc"] = descIn.value;
    document.querySelectorAll("th.sortable").forEach(function (h) {
      var on = h === th, arrow = h.querySelector(".arrow");
      h.setAttribute("aria-sort", on ? (desc ? "descending" : "ascending") : "none");
      if (arrow) arrow.textContent = on ? (desc ? " ▼" : " ▲") : "";
    });
  });

  function init() {
    var table = document.getElementById("lib-table");
    var pane = document.getElementById("table-pane");
    var tbody = document.getElementById("rows");
    var colgroup = table ? table.querySelector("colgroup") : null;
    var headRow = table && table.tHead ? table.tHead.rows[0] : null;
    if (!table || !pane || !tbody || !colgroup || !headRow) return;

    var menu = document.getElementById("col-menu");
    var defaultOrder = [];                       // movable keys in server order
    Array.prototype.forEach.call(headRow.children, function (th) {
      var k = th.getAttribute("data-col");
      if (k && k !== "select") defaultOrder.push(k);
    });
    var allKeys = ["select"].concat(defaultOrder);
    var cols = {};                               // key -> <col>
    Array.prototype.forEach.call(colgroup.children, function (c) {
      var k = c.getAttribute("data-col");
      if (k) { cols[k] = c; c.setAttribute("data-def", c.style.width || ""); }
    });

    // Status is hidden unless the user shows it. Layouts saved before this default existed (no "v") get it hidden once.
    var DEFAULT_HIDDEN = ["status"];
    var state = sanitize(storageRead());
    var drag = null, suppress = false, suppressTimer = null, line = null;

    function sanitize(raw) {
      var out = { order: defaultOrder.slice(), hidden: DEFAULT_HIDDEN.slice(), widths: {} };
      if (!raw || typeof raw !== "object") return out;
      out.hidden = [];
      var seen = {}, order = [];
      if (Array.isArray(raw.order)) raw.order.forEach(function (k) {
        if (typeof k === "string" && defaultOrder.indexOf(k) >= 0 && !seen[k]) { seen[k] = true; order.push(k); }
      });
      defaultOrder.forEach(function (k, i) {     // new/missing columns: default position
        if (seen[k]) return;
        var at = 0;
        for (var j = i - 1; j >= 0; j--) {
          var p = order.indexOf(defaultOrder[j]);
          if (p >= 0) { at = p + 1; break; }
        }
        order.splice(at, 0, k);
      });
      out.order = order;
      if (Array.isArray(raw.hidden)) raw.hidden.forEach(function (k) {
        if (typeof k === "string" && defaultOrder.indexOf(k) >= 0 && out.hidden.indexOf(k) < 0) out.hidden.push(k);
      });
      if (!raw.v) DEFAULT_HIDDEN.forEach(function (k) { if (out.hidden.indexOf(k) < 0) out.hidden.push(k); });
      if (raw.widths && typeof raw.widths === "object") allKeys.forEach(function (k) {
        var w = Object.prototype.hasOwnProperty.call(raw.widths, k) ? raw.widths[k] : null;
        if (typeof w === "number" && isFinite(w) && w >= MIN_W && w <= MAX_W) out.widths[k] = Math.round(w);
      });
      return out;
    }

    function isDefault() {
      return state.hidden.slice().sort().join() === DEFAULT_HIDDEN.slice().sort().join() &&
             !Object.keys(state.widths).length &&
             state.order.join() === defaultOrder.join();
    }
    function save() { storageWrite(isDefault() ? null : { v: 2, order: state.order, hidden: state.hidden, widths: state.widths }); }

    function rank(key) { return key === "select" ? -1 : (state.order.indexOf(key) < 0 ? 999 : state.order.indexOf(key)); }

    // Put the data-col children of `parent` (a header row, <colgroup> or body row) in column order.
    function reorder(parent) {
      var cells = [], ranks = [], i, sorted = true;
      for (i = 0; i < parent.children.length; i++) {
        var k = parent.children[i].getAttribute("data-col");
        if (k) { cells.push(parent.children[i]); ranks.push(rank(k)); }
      }
      for (i = 1; i < ranks.length; i++) if (ranks[i] < ranks[i - 1]) sorted = false;
      if (sorted) return;
      var idx = cells.map(function (c, n) { return n; });
      idx.sort(function (a, b) { return ranks[a] - ranks[b] || a - b; });
      idx.forEach(function (n) { parent.appendChild(cells[n]); });
    }

    function visibleCount() { return allKeys.length - state.hidden.length; }

    function relayoutRows() {
      var n = String(visibleCount());
      Array.prototype.forEach.call(tbody.children, function (tr) {
        reorder(tr);
        var spans = tr.querySelectorAll("td[colspan]:not([data-col])");
        for (var i = 0; i < spans.length; i++) if (spans[i].getAttribute("colspan") !== n) spans[i].setAttribute("colspan", n);
      });
    }

    function remPx() {
      var f = parseFloat(window.getComputedStyle(document.documentElement).fontSize);
      return f > 0 ? f : 16;
    }
    function defaultPx(key) {
      var d = cols[key] ? cols[key].getAttribute("data-def") || "" : "", v = parseFloat(d);
      if (!(v > 0)) return 120;
      return /rem$/.test(d) ? v * remPx() : v;
    }

    function applyWidths() {
      var custom = Object.keys(state.widths).length > 0, sum = 0;
      allKeys.forEach(function (k) {
        var w = state.widths[k];
        if (cols[k]) cols[k].style.width = w ? w + "px" : cols[k].getAttribute("data-def");
        if (state.hidden.indexOf(k) < 0) sum += w || defaultPx(k);
      });
      table.style.width = custom ? Math.round(sum) + "px" : "";
    }

    function syncMenu() {
      if (!menu) return;
      Array.prototype.forEach.call(menu.querySelectorAll("[data-col-toggle]"), function (cb) {
        cb.checked = state.hidden.indexOf(cb.getAttribute("data-col-toggle")) < 0;
      });
    }

    function applyLayout() {
      reorder(headRow);
      reorder(colgroup);
      table.setAttribute("data-hidden", state.hidden.join(" "));
      applyWidths();
      relayoutRows();
      syncMenu();
    }

    // ---- drag helpers ----
    function visibleHeads() {
      return Array.prototype.filter.call(headRow.children, function (th) {
        var k = th.getAttribute("data-col");
        return k && k !== "select" && state.hidden.indexOf(k) < 0;
      });
    }
    function armSuppress() {
      suppress = true;
      clearTimeout(suppressTimer);
      suppressTimer = setTimeout(function () { suppress = false; }, 400);
    }
    function showLine(x) {
      if (!line) { line = document.createElement("div"); line.id = "col-drop-line"; pane.appendChild(line); }
      line.style.left = Math.round(x - pane.getBoundingClientRect().left + pane.scrollLeft) + "px";
      line.style.display = "block";
    }
    // The th the dragged column would be inserted before (null = at the end).
    function dropBefore(x) {
      var heads = visibleHeads();
      for (var i = 0; i < heads.length; i++) {
        var r = heads[i].getBoundingClientRect();
        if (x < r.left + r.width / 2) return heads[i];
      }
      return null;
    }
    function endDrag(commit) {
      if (!drag) return;
      var d = drag;
      drag = null;
      document.removeEventListener("pointermove", onMove);
      document.removeEventListener("pointerup", onUp);
      document.removeEventListener("pointercancel", onCancel);
      document.body.classList.remove("col-dragging", "col-resizing");
      if (line) line.style.display = "none";
      if (d.th) d.th.classList.remove("col-drag-src");
      if (!d.active) return;
      armSuppress();  // the click the browser fires after a drag must not sort
      if (d.mode === "resize") { save(); return; }
      if (!commit) return;
      var before = dropBefore(d.lastX), key = d.key;
      var next = state.order.filter(function (k) { return k !== key; });
      var at = before ? next.indexOf(before.getAttribute("data-col")) : next.length;
      next.splice(at < 0 ? next.length : at, 0, key);
      if (next.join() !== state.order.join()) { state.order = next; applyLayout(); save(); }
    }
    function onMove(e) {
      if (!drag) return;
      if (drag.mode === "resize") {
        var w = Math.max(MIN_W, Math.min(MAX_W, drag.startW + e.clientX - drag.x0));
        state.widths[drag.key] = Math.round(w);
        applyWidths();
        return;
      }
      drag.lastX = e.clientX;
      if (!drag.active) {
        if (Math.abs(e.clientX - drag.x0) < DRAG_PX) return;
        drag.active = true;
        drag.th.classList.add("col-drag-src");
        document.body.classList.add("col-dragging");
      }
      var before = dropBefore(e.clientX), heads = visibleHeads();
      if (before) showLine(before.getBoundingClientRect().left);
      else if (heads.length) showLine(heads[heads.length - 1].getBoundingClientRect().right);
    }
    function onUp() { endDrag(true); }
    function onCancel() { endDrag(false); }
    function listen() {
      document.addEventListener("pointermove", onMove);
      document.addEventListener("pointerup", onUp);
      document.addEventListener("pointercancel", onCancel);
    }

    function startResize(e, th, key) {
      e.preventDefault();
      e.stopPropagation();  // never starts a column move
      allKeys.forEach(function (k) {  // freeze every column at its current width
        if (state.widths[k]) return;
        var h = headRow.querySelector('[data-col="' + k + '"]');
        state.widths[k] = state.hidden.indexOf(k) >= 0 || !h ? Math.round(defaultPx(k)) : Math.round(h.getBoundingClientRect().width);
      });
      drag = { mode: "resize", key: key, x0: e.clientX, startW: state.widths[key], active: true, th: null };
      document.body.classList.add("col-resizing");
      listen();
    }

    headRow.addEventListener("pointerdown", function (e) {
      if (e.button !== 0 || e.pointerType === "touch" || drag) return;
      var th = e.target.closest ? e.target.closest("th[data-col]") : null;
      if (!th || th.parentNode !== headRow) return;
      suppress = false;
      var key = th.getAttribute("data-col");
      if (e.target.closest(".col-resizer")) { startResize(e, th, key); return; }
      if (key === "select") return;
      drag = { mode: "move", key: key, th: th, x0: e.clientX, lastX: e.clientX, active: false };
      listen();
    });
    // A new press means the next click is the user's, not the end of a drag: Edge/Chrome often fire no
    // click at all after a drag that moved the header, and the flag must not eat the next real click.
    document.addEventListener("pointerdown", function () { suppress = false; }, true);
    // Eats the click that follows a drag (capture phase: before htmx's th listener).
    document.addEventListener("click", function (e) {
      if (!suppress) return;
      suppress = false;
      e.stopPropagation();
      e.preventDefault();
    }, true);

    // Resize handles (not in the server markup; the header is never re-rendered).
    Array.prototype.forEach.call(headRow.children, function (th) {
      if (th.getAttribute("data-col") === "select" || th.querySelector(".col-resizer")) return;
      var h = document.createElement("span");
      h.className = "col-resizer";
      h.setAttribute("aria-hidden", "true");
      th.appendChild(h);
    });

    // ---- Columns menu ----
    if (menu) {
      menu.addEventListener("change", function (e) {
        var key = e.target.getAttribute ? e.target.getAttribute("data-col-toggle") : null;
        if (!key || defaultOrder.indexOf(key) < 0) return;
        var at = state.hidden.indexOf(key);
        if (e.target.checked && at >= 0) state.hidden.splice(at, 1);
        else if (!e.target.checked && at < 0) state.hidden.push(key);
        applyLayout();
        save();
      });
      menu.addEventListener("click", function (e) {
        if (!e.target.closest || !e.target.closest("[data-col-reset]")) return;
        state = sanitize(null);
        storageWrite(null);
        applyLayout();
      });
      document.addEventListener("click", function (e) { if (menu.open && !menu.contains(e.target)) menu.open = false; });
    }
    document.addEventListener("keydown", function (e) {
      if (e.key !== "Escape") return;
      if (drag) endDrag(false);
      if (menu && menu.open) menu.open = false;
    });

    // Rows swapped in by htmx (#rows reloads, out-of-band row refresh) follow the layout.
    ["htmx:afterSwap", "htmx:oobAfterSwap", "htmx:afterSettle"].forEach(function (name) {
      document.body.addEventListener(name, relayoutRows);
    });

    applyLayout();
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();

// MANUAL / HEADLESS CHECK
//  1. Open the app with a library of at least a few items. All 7 columns show,
//     text wraps, there is no horizontal scrollbar at a normal window width.
//  2. Columns menu: untick Folder and DOI; both columns vanish (header and
//     cells); the "No items found." row (search for nonsense) still spans the
//     table. Reload: still hidden. "Reset columns" restores the default (Status hidden).
//  3. Drag the Year header onto the Title header; a blue line shows the drop
//     point; on release the column moves in header and every row. A short
//     click (no movement) on a header still sorts; Tab to a header + Enter sorts.
//     After a drag, no /items request is sent (check the network tab).
//  4. Drag the right edge of Journal: only that column resizes, the table gets a
//     horizontal scrollbar when wider than the pane. Dragging the edge never
//     moves the column and never sorts.
//  5. Type in the search box, change sort, change group, use the pager: rows keep
//     the order, hidden set and widths. Click a row, edit and save in the panel:
//     the refreshed row keeps the layout.
//  6. Reload: order, widths and hidden set are restored. In devtools, set the
//     browser local storage item refdiver.columns.v1 to the text {bad and reload: default
//     layout, no console error. Block storage (private window or site data
//     blocked): everything works, nothing is remembered.
