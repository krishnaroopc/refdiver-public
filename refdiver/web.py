"""Localhost web UI: a searchable table of library items (FastAPI + htmx)."""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.trustedhost import TrustedHostMiddleware

from refdiver import about_ui, bibtex, db, duplicates, duplicates_ui, groups_ui, rename_ui
from refdiver import open_ui, panel_edit_ui, panel_ui, review, watched_ui
from refdiver import citations, contact_ui, folderdialog
from refdiver.contact import Contact, as_contact
from refdiver.csrf import OriginCheckMiddleware
from refdiver.scanjob import ScanManager

PACKAGE_DIR = Path(__file__).resolve().parent
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
# Host header values (port ignored) the app answers. Anything else, e.g. a
# DNS-rebinding page's own domain pointed at 127.0.0.1, gets 400.
ALLOWED_HOSTS = ("127.0.0.1", "localhost")
LIST_LIMIT = 500

# Sortable columns: query value -> ORDER BY expression (fixed strings only).
SORTS = {
    "title": "i.title COLLATE NOCASE",
    "year": "i.year",
    "journal": "i.journal COLLATE NOCASE",
    # First author (lowest position): family, then given; \x01 sorts below any
    # letter so "Smith" comes before "Smithson". No authors -> NULL -> last.
    "authors": (
        "(SELECT a.family || char(1) || a.given FROM item_authors ia "
        "JOIN authors a ON a.id = ia.author_id WHERE ia.item_id = i.id "
        "ORDER BY ia.position LIMIT 1) COLLATE NOCASE"
    ),
    "status": "i.status",
    # Last segment of the first file's (lowest id) folder; library root -> "(root)";
    # no file or folder -> NULL -> last.
    "folder": (
        "(SELECT CASE WHEN fo.rel_path = '' THEN '(root)' ELSE fo.name END FROM files f "
        "JOIN folders fo ON fo.id = f.folder_id WHERE f.item_id = i.id "
        "ORDER BY f.id LIMIT 1) COLLATE NOCASE"
    ),
}


def doi_url(doi: str | None) -> str | None:
    """Return the https://doi.org/ link for a DOI, or None if blank."""
    doi = (doi or "").strip()
    if doi.lower().startswith("https://doi.org/"):
        doi = doi[len("https://doi.org/"):]
    return f"https://doi.org/{quote(doi, safe='/()')}" if doi else None


def _format_author(author: dict[str, str]) -> str:
    return f"{author['family']}, {author['given']}" if author["given"] else author["family"]


_DOI_QUERY = re.compile(r"(?:https?://(?:dx\.)?doi\.org/|doi:\s*)?(10\.\d{4,9}/\S*)", re.I)


def _doi_matches(conn: sqlite3.Connection, query: str) -> list[int]:
    """Items whose DOI starts with the query, if the query looks like a DOI.

    The full-text index does not cover DOIs, so a pasted DOI (bare,
    ``doi:`` or a doi.org link) is matched against ``items.doi`` directly.
    """
    m = _DOI_QUERY.fullmatch(query.strip())
    if m is None:
        return []
    prefix = re.sub(r"([\\%_])", r"\\\1", m.group(1))
    return [r[0] for r in conn.execute(
        "SELECT id FROM items WHERE doi LIKE ? ESCAPE '\\' ORDER BY id", (prefix + "%",)
    )]


def _matching_ids(
    conn: sqlite3.Connection, query: str, group: int | None
) -> list[int] | None:
    """Ids for the search box and group filter, best match first; None = all items."""
    if group is None and not query.strip():
        return None
    if group is not None:
        ids = db.list_group_items(conn, group, query)
    else:
        ids = db.search_items(conn, query, limit=-1)  # -1: no limit
    doi_ids = _doi_matches(conn, query)
    if group is not None and doi_ids:
        members = set(db.list_group_items(conn, group))
        doi_ids = [i for i in doi_ids if i in members]
    return list(dict.fromkeys([*doi_ids, *ids]))


def list_page(
    conn: sqlite3.Connection,
    query: str = "",
    sort: str = "title",
    desc: bool = False,
    group: int | None = None,
    page: int = 1,
) -> tuple[list[dict[str, Any]], int]:
    """One page (``LIST_LIMIT`` rows) of the table and the total number of rows.

    All items, or the search matches, or a group's items (narrowed by
    ``query``). Sorted by ``sort`` with blanks last in both directions;
    search matches with an unknown ``sort`` keep best-match-first order. The
    total lets the page say "1-500 of N" and offer paging.
    """
    offset = (max(page, 1) - 1) * LIST_LIMIT
    ids = _matching_ids(conn, query, group)
    direction = "DESC" if desc else "ASC"
    if ids is None:
        total = conn.execute("SELECT count(*) FROM items").fetchone()[0]
        order = SORTS.get(sort, SORTS["title"])
        page_ids = [r[0] for r in conn.execute(
            f"SELECT i.id FROM items i ORDER BY {order} IS NULL, "
            f"{order} {direction}, i.id LIMIT ? OFFSET ?",
            (LIST_LIMIT, offset),
        )]
    elif sort in SORTS:
        total = len(ids)
        order = SORTS[sort]
        page_ids = [r[0] for r in conn.execute(
            "SELECT i.id FROM items i WHERE i.id IN (SELECT value FROM json_each(?)) "
            f"ORDER BY {order} IS NULL, {order} {direction}, i.id LIMIT ? OFFSET ?",
            (json.dumps(ids), LIST_LIMIT, offset),
        )]
    else:
        total = len(ids)
        page_ids = ids[offset:offset + LIST_LIMIT]
    items = [it for it in (db.get_item(conn, i) for i in page_ids) if it]
    return decorate_items(items), total


def decorate_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Add the display fields the table template uses."""
    return [
        {
            **it,
            "folder_name": (
                None if it.get("folder_rel") is None
                else it["folder_rel"].rsplit("/", 1)[-1] or "(root)"
            ),
            "author_text": "; ".join(_format_author(a) for a in it["authors"]),
            "doi_link": doi_url(it["doi"]),
        }
        for it in items
    ]


def create_app(
    db_path: str | Path,
    onedrive_root: str | Path | None = None,
    mailto: str | Contact | None = None,
    *,
    lookup_factory: review.LookupFactory | None = None,
    page_fetcher: review.PageFetcher | None = None,
    file_opener: open_ui.FileOpener | None = None,
    folder_opener: open_ui.FileOpener | None = None,
    config_path: str | Path | None = None,
    scan_manager: ScanManager | None = None,
    folder_picker: folderdialog.FolderPicker | None = None,
) -> FastAPI:
    """Build the app; each request opens its own connection to ``db_path``.

    ``file_opener`` / ``folder_opener`` replace ``os.startfile`` for
    ``POST /open`` / ``POST /open-folder`` (tests).

    ``onedrive_root`` enables the rename and duplicate-removal routes
    (removed duplicates go to the Recycle Bin); ``mailto`` enables the DOI/URL lookups
    of the review page and the scans: the optional Crossref contact address (``""`` for
    none) or a ``Contact`` shared with the watcher. None: no lookups.

    ``config_path`` (the ``config.local.toml`` whose ``watched_folders`` the
    ``/watched`` page edits) has NO default here, so a test or a stray
    ``create_app(db)`` can never reach the real config: without it (or without
    ``onedrive_root``) the ``/watched`` routes answer 503. ``serve`` passes the
    real path. ``scan_manager`` runs the background scans of that page; the
    default is a real ``ScanManager`` when ``onedrive_root``, ``mailto`` and a
    database file are known (tests inject one with a fake runner).
    ``folder_picker`` replaces the system's folder window that the Browse button of
    that page opens (tests).
    ``lookup_factory`` and ``page_fetcher`` replace the real Crossref client
    and page fetcher (tests). Every POST (or other
    unsafe method) must pass the same-origin check (``csrf``), else 403.
    """
    app = FastAPI(title="refdiver", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(OriginCheckMiddleware, allowed_hosts=ALLOWED_HOSTS)
    app.add_middleware(
        TrustedHostMiddleware, allowed_hosts=list(ALLOWED_HOSTS), www_redirect=False
    )
    templates = Jinja2Templates(directory=str(PACKAGE_DIR / "templates"))
    templates.env.autoescape = True

    @app.exception_handler(OverflowError)
    async def number_out_of_range(request: Request, exc: OverflowError) -> PlainTextResponse:
        # An id or page number beyond SQLite's 64-bit integers: a bad request, not a crash.
        return PlainTextResponse("Number out of range.", status_code=400)

    app.mount("/static", StaticFiles(directory=str(PACKAGE_DIR / "static")), name="static")
    db.open_db(db_path).close()  # ensure schema exists
    contact = None if mailto is None else as_contact(mailto, config_path)
    if scan_manager is None and onedrive_root is not None and contact is not None \
            and str(db_path) != ":memory:":
        scan_manager = ScanManager(db_path, onedrive_root, contact)

    def context(q: str, sort: str, desc: bool, group: str, page: int) -> dict[str, Any]:
        try:
            gid = int(group) if group.strip() else None
        except ValueError:
            gid = None
        page = max(page, 1)
        conn = db.connect(db_path)
        try:
            rows, total = list_page(conn, q, sort, desc, gid, page)
            if total and not rows:  # past the last page (stale link): show the last one
                page = (total - 1) // LIST_LIMIT + 1
                rows, total = list_page(conn, q, sort, desc, gid, page)
            first = (page - 1) * LIST_LIMIT + 1
            return {
                "items": rows, "total": total, "page": page,
                "first": first, "last": first + len(rows) - 1,
                "q": q, "sort": sort, "desc": desc,
                "group": gid, "groups": db.list_groups(conn),
            }
        finally:
            conn.close()

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request, q: str = "", sort: str = "title", desc: bool = False,
              group: str = "", page: int = 1):
        return templates.TemplateResponse(
            request, "index.html", context(q, sort, desc, group, page))

    @app.get("/items", response_class=HTMLResponse)
    def items(request: Request, q: str = "", sort: str = "title", desc: bool = False,
              group: str = "", page: int = 1):
        return templates.TemplateResponse(
            request, "_rows.html", context(q, sort, desc, group, page))

    app.include_router(bibtex.make_router(db_path))  # GET /export.bib (read-only)
    app.include_router(citations.make_router(db_path))  # GET /cite (read-only)
    app.include_router(groups_ui.make_router(db_path))  # /groups
    app.include_router(about_ui.make_router())  # /about (author, licence, notices)
    app.include_router(rename_ui.make_router(db_path, onedrive_root))  # /rename
    app.include_router(open_ui.make_router(  # POST /open, /open-folder
        db_path, onedrive_root, file_opener, folder_opener))
    app.include_router(panel_ui.make_router(db_path, onedrive_root))  # /items/{id}/panel
    app.include_router(panel_edit_ui.make_router(  # /items/{id}/edit, /refetch
        db_path, onedrive_root, contact, lookup_factory=lookup_factory, page_fetcher=page_fetcher
    ))
    app.include_router(  # /duplicates
        duplicates_ui.make_router(db_path, onedrive_root)
    )
    app.include_router(  # /review (needs-review queue, manual DOI/URL entry)
        review.make_router(
            db_path, contact, lookup_factory=lookup_factory, page_fetcher=page_fetcher
        )
    )
    app.include_router(contact_ui.make_router(contact))  # /contact (only when Crossref wants one)
    app.include_router(  # /watched (watch list editor, background scans, folder removal)
        watched_ui.make_router(db_path, onedrive_root, config_path, scan_manager,
                               folder_picker)
    )
    return app


def serve(
    db_path: str | Path,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    onedrive_root: str | Path | None = None,
    mailto: str | None = None,
    config_path: str | Path | None = None,
) -> None:
    """Run the app with uvicorn (blocking). ``config_path``: the config file the
    ``/watched`` page edits (``create_app`` has the details).

    First reconciles a duplicate removal that a crash left half-done (a no-op
    when nothing is pending, and never moves a file). Says so when it starts
    a new, empty database, so a wrong ``db_path`` does not go unnoticed.
    """
    import uvicorn

    if str(db_path) != ":memory:" and not Path(db_path).exists():
        print(f"refdiver: no database at {db_path}; starting a new, empty library there "
              "(check db_path in the config if you expected your library)")
    conn = db.open_db(db_path)
    try:
        duplicates.recover_on_startup(conn, onedrive_root)
    finally:
        conn.close()
    uvicorn.run(
        create_app(db_path, onedrive_root, mailto, config_path=config_path),
        host=host, port=port,
    )
