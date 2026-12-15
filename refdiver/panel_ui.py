"""Routes for the library's details panel (the right-hand side of ``/``).

- ``GET /items/{id}/panel``: HTML fragment with the item's metadata, files,
  groups, formatted citation and BibTeX entry (``?style=`` picks the CSL style).
- ``GET /items/{id}/citation``: just the citation block (style switcher).
- ``POST /items/{id}/groups/add`` and ``.../remove`` (form field ``group_id``):
  change the item's groups with the ``db`` helpers and answer with the
  refreshed panel.

Everything is read from the database; the citation and the BibTeX entry come
from ``citations.cite_items`` and ``bibtex.export_bibtex`` (the same code as
``/cite`` and ``/export.bib``). POSTs are covered by
``csrf.OriginCheckMiddleware``. Templates autoescape.

Later panel features add their own partials, included by ``_panel.html``
(``_panel_edit.html``, ``_panel_rename.html``); they receive the context
built by ``panel_context`` and can re-render the whole panel with
``render_panel``.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from markupsafe import escape

from refdiver import bibtex, citations, db

PACKAGE_DIR = Path(__file__).resolve().parent
DEFAULT_STYLE = "apa"


def style_names() -> list[str]:
    """Styles to offer: the bundled short names, then custom ones (by name)."""
    known = set(citations.BUNDLED_ALIASES) | set(citations.BUNDLED_ALIASES.values())
    bundled = {p.stem.lower() for p in citations.BUNDLED_DIR.glob("*.csl")}
    custom = sorted(n for n in citations.available_styles() if n not in known | bundled)
    return [*citations.BUNDLED_ALIASES, *custom]


STYLE_LABELS = {
    "apa": "APA",
    "nature": "Nature",
    "ieee": "IEEE",
    "acs": "ACS",
    "vancouver": "Vancouver",
    "chicago": "Chicago",
}


def style_label(name: str) -> str:
    """Display name for a style (the option label); unknown styles get a title-cased name."""
    return STYLE_LABELS.get(name) or name.replace("-", " ").replace("_", " ").title()


def item_files(conn: sqlite3.Connection, item_id: int) -> list[dict[str, Any]]:
    """The item's files (lowest id first): ``rel_path``, ``name`` (basename), ``folder`` (from the
    folders table), ``folder_path`` / ``folder_name`` (the rel_path's parent and its last segment,
    ``""`` / ``"(root)"`` for the library root, as ``POST /open-folder`` computes it), ``cloud_only``."""
    rows = conn.execute(
        "SELECT f.rel_path, f.cloud_only, fo.rel_path AS folder FROM files f "
        "LEFT JOIN folders fo ON fo.id = f.folder_id WHERE f.item_id = ? ORDER BY f.id",
        (item_id,),
    ).fetchall()
    files = []
    for r in rows:
        rel = r["rel_path"] or ""
        parent = rel.rpartition("/")[0]
        files.append({
            "rel_path": rel,
            "name": rel.rpartition("/")[2] or rel,
            "folder": r["folder"],
            "folder_path": parent,
            "folder_name": parent.rpartition("/")[2] or "(root)",
            "cloud_only": bool(r["cloud_only"]),
        })
    return files


def citation_text(conn: sqlite3.Connection, item_id: int, style: str) -> tuple[str, str]:
    """``(citation, error)`` for one item in one style; exactly one of them is empty.

    Plain text on purpose: it is what the copy button copies and needs no
    markup escaping.
    """
    try:
        entries = citations.cite_items(conn, [item_id], style)
    except citations.CiteError as exc:  # unknown style or item
        return "", str(exc)
    return (entries[0] if entries else ""), ""


def panel_context(
    conn: sqlite3.Connection,
    item_id: int,
    style: str = DEFAULT_STYLE,
    *,
    has_root: bool = False,
    message: str = "",
) -> dict[str, Any] | None:
    """Template context of ``_panel.html`` for an item, or None if it does not exist.

    Keys: ``item`` (``db.get_item`` plus ``author_text``, ``doi_link``,
    ``url_link``), ``files``, ``item_groups``, ``other_groups``, ``style``,
    ``styles``, ``citation``, ``cite_error``, ``bibtex_text``, ``can_open``,
    ``message``.
    """
    from refdiver.web import doi_url  # imported late: web imports this module

    item = db.get_item(conn, item_id)
    if item is None:
        return None
    url = (item["url"] or "").strip()
    item["author_text"] = "; ".join(
        f"{a['family']}, {a['given']}" if a["given"] else a["family"] for a in item["authors"]
    )
    item["doi_link"] = doi_url(item["doi"])
    # Only http(s) URLs become links (a stored "javascript:" URL stays text).
    item["url_link"] = url if url.lower().startswith(("http://", "https://")) else None
    in_groups = db.get_item_groups(conn, item_id)
    member = {g["id"] for g in in_groups}
    cite, cite_error = citation_text(conn, item_id, style)
    files = item_files(conn, item_id)
    return {
        "item": item,
        "files": files,
        "item_groups": in_groups,
        "other_groups": [g for g in db.list_groups(conn) if g["id"] not in member],
        "style": style,
        "styles": style_names(),
        "style_labels": {n: style_label(n) for n in style_names()},
        "citation": cite,
        "cite_error": cite_error,
        "bibtex_text": bibtex.export_bibtex(conn, item_ids=[item_id]).strip(),
        "can_open": has_root and bool(files),
        "message": message,
    }


def make_router(
    db_path: str | Path, onedrive_root: str | Path | None = None
) -> APIRouter:
    """Router for the panel fragments (see the module docstring).

    ``onedrive_root`` only decides whether the panel's file and folder names
    are links (``POST /open`` and ``/open-folder`` need the root).
    """
    router = APIRouter()
    templates = Jinja2Templates(directory=str(PACKAGE_DIR / "templates"))
    templates.env.autoescape = True
    has_root = onedrive_root is not None

    def render_panel(request: Request, ctx: dict[str, Any], status: int = 200) -> HTMLResponse:
        return templates.TemplateResponse(request, "_panel.html", ctx, status_code=status)

    def not_found(item_id: int) -> HTMLResponse:
        return HTMLResponse(f"<span>{escape(f'No item with id {item_id}.')}</span>", status_code=404)

    def panel_for(request: Request, item_id: int, style: str, message: str = "",
                  status: int = 200) -> HTMLResponse:
        conn = db.connect(db_path)
        try:
            ctx = panel_context(conn, item_id, style, has_root=has_root, message=message)
        finally:
            conn.close()
        return not_found(item_id) if ctx is None else render_panel(request, ctx, status)

    @router.get("/items/{item_id}/panel", response_class=HTMLResponse)
    def item_panel(request: Request, item_id: int, style: str = DEFAULT_STYLE):
        return panel_for(request, item_id, style)

    @router.get("/items/{item_id}/citation", response_class=HTMLResponse)
    def item_citation(request: Request, item_id: int, style: str = DEFAULT_STYLE):
        conn = db.connect(db_path)
        try:
            ctx = panel_context(conn, item_id, style, has_root=has_root)
        finally:
            conn.close()
        if ctx is None:
            return not_found(item_id)
        return templates.TemplateResponse(
            request, "_panel_cite.html", ctx, status_code=400 if ctx["cite_error"] else 200
        )

    def change_group(request: Request, item_id: int, group_id: str, style: str,
                     assign: bool) -> HTMLResponse:
        conn = db.connect(db_path)
        try:
            if db.get_item(conn, item_id) is None:
                return not_found(item_id)
            try:
                gid = int(group_id)
            except ValueError:
                gid = None
            if gid is None or conn.execute(
                "SELECT 1 FROM user_groups WHERE id = ?", (gid,)
            ).fetchone() is None:
                ctx = panel_context(conn, item_id, style, has_root=has_root,
                                    message="Choose an existing group.")
                return render_panel(request, ctx, 400)
            with conn:
                if assign:
                    db.assign_to_group(conn, gid, [item_id])
                else:
                    db.unassign_from_group(conn, gid, [item_id])
            ctx = panel_context(conn, item_id, style, has_root=has_root)
        finally:
            conn.close()
        return render_panel(request, ctx)

    @router.post("/items/{item_id}/groups/add", response_class=HTMLResponse)
    def group_add(request: Request, item_id: int, group_id: str = Form(""),
                  style: str = Form(DEFAULT_STYLE)):
        return change_group(request, item_id, group_id, style, True)

    @router.post("/items/{item_id}/groups/remove", response_class=HTMLResponse)
    def group_remove(request: Request, item_id: int, group_id: str = Form(""),
                     style: str = Form(DEFAULT_STYLE)):
        return change_group(request, item_id, group_id, style, False)

    return router
