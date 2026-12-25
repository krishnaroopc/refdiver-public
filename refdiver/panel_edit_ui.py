"""Editing in the details panel: hand edits and DOI / URL re-fetch.

Routes (answered with the whole refreshed panel; errors show in ``#panel-msg``;
POSTs are covered by ``csrf.OriginCheckMiddleware``):

- ``POST /items/{id}/edit``: save the form fields (``db.EDITABLE_FIELDS``:
  title, authors, year, journal, volume, issue, pages, article number, DOI,
  abstract) and the status (Needs review or Matched, the only two the panel
  offers; the status is not a hand-edited field, rescans never set it back).
  Everything is validated first and saved in one transaction or not
  at all. Only fields whose value changed are written, and exactly those are
  recorded in ``items.edited_fields``, so rescans, ``backfill-*``, OCR and
  ``retitle`` leave them alone (see ``review.apply_to_item``).
- ``POST /items/{id}/refetch``: look a DOI or publisher URL up (the review
  page's ``find_candidate``) and show what would change. Nothing is written.
- ``POST /items/{id}/refetch/apply``: after the explicit ``confirm=yes`` of
  the preview form, write the candidate (``review.apply_to_item`` with
  ``overwrite_edited``): this is the only path that replaces hand edits, and
  the overwritten fields are no longer recorded as edited.

Validation: year is four digits in ``MIN_YEAR``..next year or blank; a DOI is
normalised with ``extract.normalize_doi`` and refused if another item has it;
authors are ``Family, Given; Family, Given`` (a name without a comma is one
family name only if it is a single word or an author the item already has;
write ``Family,`` for other names without a given name).
"""

from __future__ import annotations

import contextlib
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from markupsafe import escape

from refdiver import db, extract, review
from refdiver.contact import Contact
from refdiver.panel_ui import DEFAULT_STYLE, panel_context
from refdiver.pipeline import DoiLookup, matched_fields

PACKAGE_DIR = Path(__file__).resolve().parent

MIN_YEAR = 1400
MAX_AUTHORS = 500
# Longest accepted text per field (characters).
MAX_CHARS = {
    "title": 2000, "authors": 20000, "year": 20, "journal": 500, "volume": 100,
    "issue": 100, "pages": 100, "article_number": 100, "doi": 300, "abstract": 50000,
}
LABELS = {
    "title": "Title", "authors": "Authors", "year": "Year", "journal": "Journal",
    "volume": "Volume", "issue": "Issue", "pages": "Pages",
    "article_number": "Article number", "doi": "DOI", "abstract": "Abstract",
}
# Statuses the panel can switch between by hand, with the labels it shows.
STATUS_CHOICES = {"needs_review": "Needs review", "matched": "Matched"}
AUTHOR_FORMAT_HELP = (
    "Write authors as 'Family, Given; Family, Given'. A name without a comma "
    "must be a single word; for a longer name without a given name (a group) "
    "write 'Name,' with a trailing comma."
)

_DOI_PREFIX = re.compile(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", re.IGNORECASE)
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


class EditError(ValueError):
    """An edit value the user must fix; the message is shown in the panel."""


@dataclass
class EditPlan:
    """What a form changes: item ``columns``, a new author list, the fields named."""

    columns: dict[str, Any] = field(default_factory=dict)
    authors: list[tuple[str, str]] | None = None
    changed: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    status: str | None = None  # new status when the form changes it


def author_text(authors: list[dict[str, str]]) -> str:
    """``Family, Given; Family`` text for an author list (inverse of ``parse_authors``)."""
    return "; ".join(f"{a['family']}, {a['given']}" if a["given"] else a["family"] for a in authors)


def parse_authors(text: str, known_family_only: frozenset[str] = frozenset()) -> list[tuple[str, str]]:
    """``[(family, given)]`` from ``Family, Given; Family, Given``; raises ``EditError``.

    ``known_family_only`` are the item's current authors without a given name,
    accepted as they are even if they contain spaces (so an unchanged list
    always parses).
    """
    authors: list[tuple[str, str]] = []
    for segment in text.split(";"):
        segment = " ".join(segment.split())
        if not segment:
            continue
        if segment.count(",") > 1:
            raise EditError(f"Author {segment!r} has more than one comma. {AUTHOR_FORMAT_HELP}")
        if "," in segment:
            family, _, given = (part.strip() for part in segment.partition(","))
            if not family:
                raise EditError(f"Author {segment!r} has no family name. {AUTHOR_FORMAT_HELP}")
            authors.append((family, given))
        elif " " not in segment or segment in known_family_only:
            authors.append((segment, ""))
        else:
            raise EditError(f"Author {segment!r} needs a comma. {AUTHOR_FORMAT_HELP}")
    if len(authors) > MAX_AUTHORS:
        raise EditError(f"At most {MAX_AUTHORS} authors can be entered.")
    return authors


def parse_year(text: str) -> int | None:
    """The year, or None for blank; raises ``EditError`` unless it is four digits in range."""
    if not text:
        return None
    last = date.today().year + 1
    if not re.fullmatch(r"\d{4}", text) or not MIN_YEAR <= int(text) <= last:
        raise EditError(f"Year must be four digits between {MIN_YEAR} and {last}, or blank.")
    return int(text)


def parse_doi(text: str) -> str | None:
    """The normalised DOI, or None for blank; raises ``EditError`` if it is not a DOI."""
    if not text:
        return None
    bare = _DOI_PREFIX.sub("", text)
    doi = None if re.search(r"\s", bare) else extract.normalize_doi(bare)
    if doi is None:
        raise EditError(f"Not a valid DOI (10.xxxx/...): {text[:80]!r}")
    return doi


def clean_text(value: str, name: str) -> str:
    """The value with line breaks tidied (collapsed to spaces except in the abstract)."""
    if name == "abstract":
        text = value.replace("\r\n", "\n").replace("\r", "\n").strip()
    else:
        text = " ".join(value.split())
    if _CONTROL.search(text):
        raise EditError(f"{LABELS[name]} contains control characters.")
    if len(text) > MAX_CHARS[name]:
        raise EditError(f"{LABELS[name]} is too long (at most {MAX_CHARS[name]} characters).")
    return text


def current_values(item: dict[str, Any]) -> dict[str, str]:
    """The item's editable fields as the form shows them."""
    return {
        name: author_text(item["authors"]) if name == "authors"
        else "" if item[name] is None else str(item[name])
        for name in db.EDITABLE_FIELDS
    }


def plan_edit(conn: sqlite3.Connection, item: dict[str, Any], posted: dict[str, str | None]) -> EditPlan:
    """Validate the posted form values against the item; a field not posted is unchanged.

    A value equal to the stored one is not validated or recorded (an old
    value that would no longer pass, such as a short DOI, can stay).
    """
    plan = EditPlan()
    current = current_values(item)
    for name in db.EDITABLE_FIELDS:
        raw = posted.get(name)
        if raw is None or _as_shown(raw, current[name], name):
            continue
        try:
            if name == "authors":
                _plan_authors(item, raw, current[name], plan)
                continue
            text = clean_text(raw, name)
            if text == current[name]:
                continue
            value: Any
            if name == "year":
                value = parse_year(text)
            elif name == "doi":
                value = parse_doi(text)
                if value is not None and value.lower() == current[name].lower():
                    continue  # the same DOI typed in another spelling
                owner = review.doi_owner(conn, value, item["id"])
                if owner is not None:
                    raise EditError(f"Item {owner} already has the DOI {value}.")
            else:
                value = text or None
            plan.columns[name] = value
            plan.changed.append(name)
        except EditError as exc:
            plan.errors.append(str(exc))
    return plan


def plan_status(item: dict[str, Any], raw: str | None, plan: EditPlan) -> None:
    """Add a status change to ``plan``: only needs_review <-> matched, only on such an item."""
    if raw is None or item["status"] not in STATUS_CHOICES or raw == item["status"]:
        return
    if raw not in STATUS_CHOICES:
        plan.errors.append("Status must be Needs review or Matched.")
    else:
        plan.status = raw


def _as_shown(raw: str, shown: str, name: str) -> bool:
    """True if ``raw`` is the stored value as the form showed it, give or take what a
    browser changes (CRLF line ends, the newline after ``<textarea>``) and spacing.

    Values from PDFs can hold doubled spaces, line breaks or control characters;
    without this an untouched field would be rewritten, recorded as edited (so
    re-matching would skip it) or refused by validation. A text input (every
    field but title, authors and abstract) drops line breaks from its value
    (HTML value sanitisation), so "J.\\nOdd" comes back as "J.Odd".
    """
    if name == "abstract":
        def norm(s: str) -> str:
            return s.replace("\r\n", "\n").replace("\r", "\n").strip()
    else:
        def norm(s: str) -> str:
            return " ".join(s.split())
    if norm(raw) == norm(shown):
        return True
    return name not in _TEXTAREAS and norm(raw) == norm(shown.replace("\r", "").replace("\n", ""))


# Fields the panel shows in a <textarea> (line breaks survive); the others are text inputs.
_TEXTAREAS = frozenset({"title", "authors", "abstract"})


def _plan_authors(item: dict[str, Any], raw: str, shown: str, plan: EditPlan) -> None:
    text = clean_text(raw, "authors")
    if text == shown:
        return
    family_only = frozenset(a["family"] for a in item["authors"] if not a["given"])
    parsed = parse_authors(text, family_only)
    if parsed != [(a["family"], a["given"]) for a in item["authors"]]:
        plan.authors = parsed
        plan.changed.append("authors")


def _equal(a: Any, b: Any) -> bool:
    return ("" if a is None else str(a)) == ("" if b is None else str(b))


@dataclass
class PreviewRow:
    """One line of the re-fetch preview."""

    label: str
    current: str
    new: str
    changes: bool  # the candidate has a different value
    replaces_edit: bool  # ... for a field the user edited by hand


def build_preview(item: dict[str, Any], candidate: review.Candidate) -> list[PreviewRow]:
    """Current vs candidate value per field that applying the candidate could write."""
    new = matched_fields(candidate.meta, candidate.doi or "")
    new["doi"] = new["doi"] or None
    new["authors"] = author_text(candidate.meta.get("authors") or []) or None
    if not candidate.meta.get("type"):
        new["item_type"] = None  # apply_to_item keeps the type then
    current = current_values(item)
    current["url"], current["item_type"] = item["url"] or "", item["item_type"] or ""
    edited = set(item["edited_fields"])
    rows = []
    for name in (*db.EDITABLE_FIELDS, "url", "item_type"):
        label = LABELS.get(name, "URL" if name == "url" else "Type")
        shown = "" if new.get(name) is None else str(new[name])
        changes = new.get(name) is not None and not _equal(new[name], current[name])
        rows.append(PreviewRow(label, current[name], shown, changes, changes and name in edited))
    return rows


def make_router(
    db_path: str | Path,
    onedrive_root: str | Path | None = None,
    mailto: str | Contact | None = None,
    *,
    lookup_factory: review.LookupFactory | None = None,
    page_fetcher: review.PageFetcher | None = None,
) -> APIRouter:
    """Router for the panel's edit and re-fetch forms (see the module docstring).

    ``mailto``, ``lookup_factory`` and ``page_fetcher`` are as for
    ``review.make_router``; without a factory or a mailto the re-fetch routes
    answer 503 in the panel.
    """
    router = APIRouter()
    templates = Jinja2Templates(directory=str(PACKAGE_DIR / "templates"))
    templates.env.autoescape = True
    has_root = onedrive_root is not None
    factory = review.resolve_lookup_factory(mailto, lookup_factory)
    fetch = page_fetcher or review.fetch_page

    def lookup_for(conn: sqlite3.Connection) -> contextlib.AbstractContextManager[DoiLookup]:
        if factory is None:
            raise review.ReviewError("DOI lookups are not available on this server.", 503)
        return factory(conn)

    def respond(request: Request, conn: sqlite3.Connection, item_id: int, style: str, *,
                message: str = "", status: int = 200, **extra: Any) -> HTMLResponse:
        ctx = panel_context(conn, item_id, style, has_root=has_root, message=message)
        if ctx is None:
            return HTMLResponse(
                f"<span>{escape(f'No item with id {item_id}.')}</span>", status_code=404
            )
        ctx.update(extra)
        return templates.TemplateResponse(request, "_panel.html", ctx, status_code=status)

    def table_row(conn: sqlite3.Connection, item_id: int) -> dict[str, Any] | None:
        """The item as the table row shows it (sent out of band after a change)."""
        from refdiver.web import decorate_items  # imported late: web imports this module

        item = db.get_item(conn, item_id)
        return None if item is None else decorate_items([item])[0]

    @router.post("/items/{item_id}/edit", response_class=HTMLResponse)
    async def edit_item(request: Request, item_id: int):
        # Read the raw form: a typed Form(None) parameter cannot tell a blank
        # field (clear it) from one that was not sent (leave it).
        form = await request.form()
        style = str(form.get("style") or DEFAULT_STYLE)
        posted = {name: str(form[name]) if name in form else None for name in db.EDITABLE_FIELDS}
        conn = db.connect(db_path)
        try:
            item = db.get_item(conn, item_id)
            if item is None:
                return respond(request, conn, item_id, style)
            plan = plan_edit(conn, item, posted)
            posted_status = str(form["status"]) if "status" in form else None
            plan_status(item, posted_status, plan)
            if plan.errors:
                shown = {**current_values(item), **{k: v for k, v in posted.items() if v is not None}}
                if posted_status is not None:
                    shown["status"] = posted_status
                return respond(request, conn, item_id, style, message=" ".join(plan.errors),
                               status=400, edit_form=shown)
            if not plan.changed and plan.status is None:
                return respond(request, conn, item_id, style, edit_notice="No changes to save.")
            with conn:
                columns = dict(plan.columns)
                if plan.status is not None:
                    columns["status"] = plan.status
                db.update_item(conn, item_id, **columns)
                if plan.authors is not None:
                    db.set_item_authors(conn, item_id, plan.authors)
                if plan.changed:
                    db.mark_edited(conn, item_id, plan.changed)
            names = [LABELS[n].lower() for n in plan.changed]
            if plan.status is not None:
                names.append(f"status ({STATUS_CHOICES[plan.status]})")
            saved = ", ".join(names)
            return respond(request, conn, item_id, style, edit_notice=f"Saved: {saved}.",
                           row_item=table_row(conn, item_id))
        finally:
            conn.close()

    def preview(request: Request, conn: sqlite3.Connection, item: dict[str, Any], style: str,
                candidate: review.Candidate, query: str, *, owner_error: bool = False) -> HTMLResponse:
        owner = review.doi_owner(conn, candidate.doi, item["id"])
        rows = build_preview(item, candidate)
        data = {
            "kind": candidate.kind, "doi": candidate.doi, "source_url": candidate.source_url,
            "rows": rows, "owner": owner, "query": query,
            "any_change": any(r.changes for r in rows),
            "replaces": [r.label for r in rows if r.replaces_edit],
        }
        message = (f"Item {owner} already has this DOI. Tick the box to apply it anyway."
                   if owner_error and owner is not None else "")
        return respond(request, conn, item["id"], style, message=message,
                       status=409 if message else 200, refetch=data, refetch_query=query)

    @router.post("/items/{item_id}/refetch", response_class=HTMLResponse)
    def refetch_lookup(request: Request, item_id: int, query: str = Form(""),
                       style: str = Form(DEFAULT_STYLE)):
        conn = db.connect(db_path)
        try:
            item = db.get_item(conn, item_id)
            if item is None:
                return respond(request, conn, item_id, style)
            try:
                with lookup_for(conn) as lookup:  # the preview asks Crossref again; apply reuses it
                    candidate = review.find_candidate(conn, query, lookup, fetch, refresh=True)
            except review.ReviewError as exc:
                return respond(request, conn, item_id, style, message=str(exc),
                               status=exc.status, refetch_query=query)
            return preview(request, conn, item, style, candidate, query)
        finally:
            conn.close()

    @router.post("/items/{item_id}/refetch/apply", response_class=HTMLResponse)
    def refetch_apply(
        request: Request,
        item_id: int,
        doi: str = Form(""),
        source_url: str = Form(""),
        query: str = Form(""),
        confirm: str = Form(""),
        dup_ok: str = Form(""),
        style: str = Form(DEFAULT_STYLE),
    ):
        conn = db.connect(db_path)
        try:
            item = db.get_item(conn, item_id)
            if item is None:
                return respond(request, conn, item_id, style)
            try:
                if confirm != "yes":
                    raise review.ReviewError("Confirm to apply the new metadata.")
                if source_url.strip():
                    candidate = review.page_candidate(conn, source_url)
                elif doi.strip():
                    with lookup_for(conn) as lookup:
                        candidate = review.find_candidate(conn, doi, lookup, fetch)
                else:
                    raise review.ReviewError("Nothing to apply: no DOI or URL was sent.")
                if review.doi_owner(conn, candidate.doi, item_id) is not None and dup_ok != "yes":
                    return preview(request, conn, item, style, candidate, query, owner_error=True)
                written = review.apply_to_item(conn, item_id, candidate, overwrite_edited=True)
            except review.ReviewError as exc:
                return respond(request, conn, item_id, style, message=str(exc),
                               status=exc.status, refetch_query=query)
            saved = ", ".join(LABELS[n].lower() for n in written) or "no fields"
            return respond(request, conn, item_id, style,
                           edit_notice=f"Metadata re-fetched; updated: {saved}.",
                           row_item=table_row(conn, item_id))
        finally:
            conn.close()

    return router
