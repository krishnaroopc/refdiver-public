"""BibTeX export of library items (read-only: never writes to the database).

Scopes (at most one; none means the whole library): an explicit selection of
item ids, a folder (its own items and, by default, those in sub-folders), or a
user group.

Choices worth knowing:
- Entry type comes from ``items.item_type``, which mixes vocabularies
  (``article`` from the review path, Crossref ``journal-article`` etc. from
  matched items); ``entry_type`` maps both onto BibTeX types.
- Cite keys are first-author family name + year (``smith2020``). Colliding
  keys are made unique with a letter suffix: the lowest item id keeps the
  plain key, the next gets ``b``, then ``c``... Keys are computed over the
  whole library, so an item has the same key whatever scope is exported.
  (Deleting a colliding item can change the letters of later ones.)
- Output is sorted by cite key (case-insensitive) then item id, so the same
  data always gives byte-identical text.
- Text fields are LaTeX-escaped (special characters and non-ASCII letters).
  Titles protect capitalised words with braces so BibTeX styles keep them.
  ``url`` and ``doi`` are written raw (only ``{ } \\`` are percent-encoded,
  since they would break the entry).
- Article numbers (Crossref article-number, e.g. PLoS ``e0193972``, APS
  ``061103``): ``eid`` always holds the article number (biblatex's field
  for it). ``pages`` holds the real pages when there
  are any (pages are primary), else the article number, as APS and Google
  Scholar exports do, so classic styles that ignore ``eid`` (plain, IEEEtran,
  elsarticle) still print it. ``number`` is only ever the issue: an article
  number there would print as an issue, ``13(e0193972)``. Trade-off: with
  no real pages, biblatex prints the article number twice (eid and pages).
- Empty or missing fields are omitted.
"""

from __future__ import annotations

import argparse
import re
import sqlite3
import sys
import unicodedata
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

from pylatexenc.latexencode import UnicodeToLatexEncoder

from refdiver import db

# Crossref ``type`` values (and refdiver's own ``article``) -> BibTeX types.
# Anything unlisted becomes ``misc``.
_TYPE_MAP = {
    "article": "article",
    "journal-article": "article",
    "journal-issue": "misc",
    "proceedings-article": "inproceedings",
    "proceedings": "proceedings",
    "book": "book",
    "monograph": "book",
    "edited-book": "book",
    "reference-book": "book",
    "book-set": "book",
    "book-series": "book",
    "book-chapter": "incollection",
    "book-section": "incollection",
    "book-part": "incollection",
    "reference-entry": "incollection",
    "report": "techreport",
    "report-component": "techreport",
    "dissertation": "phdthesis",
    "posted-content": "misc",
    "preprint": "misc",
    "dataset": "misc",
    "standard": "misc",
    "peer-review": "misc",
}
# Where the item's ``journal`` (container title) goes, per BibTeX type.
_CONTAINER_FIELD = {
    "article": "journal",
    "inproceedings": "booktitle",
    "incollection": "booktitle",
    "misc": "howpublished",
}

_LATEX_SPECIALS = {
    "\\": r"\textbackslash{}",
    "&": r"\&",
    "%": r"\%",
    "$": r"\$",
    "#": r"\#",
    "_": r"\_",
    "{": r"\{",
    "}": r"\}",
    "~": r"\textasciitilde{}",
    "^": r"\textasciicircum{}",
}
_SPECIALS_RE = re.compile("[" + re.escape("".join(_LATEX_SPECIALS)) + "]")
_ENCODER = UnicodeToLatexEncoder(
    non_ascii_only=True, replacement_latex_protection="braces-almost-all",
    unknown_char_policy="keep", unknown_char_warning=False,
)


class ExportError(ValueError):
    """Bad export request (conflicting scopes, unknown folder or group)."""


def entry_type(item_type: str | None, has_container: bool = True) -> str:
    """Map an ``items.item_type`` value to a BibTeX entry type.

    An ``article`` needs a journal; without one it is exported as ``misc``.
    """
    mapped = _TYPE_MAP.get((item_type or "").strip().lower(), "misc")
    if mapped == "article" and not has_container:
        return "misc"
    return mapped


def latex_escape(text: str) -> str:
    """Escape LaTeX special characters and non-ASCII letters; collapse spaces."""
    text = " ".join(text.split())
    escaped = _SPECIALS_RE.sub(lambda m: _LATEX_SPECIALS[m.group()], text)
    return _ENCODER.unicode_to_latex(escaped)


def protect_title(title: str) -> str:
    """Escape a title, wrapping words whose capitals must survive in braces.

    A word is protected if it has an uppercase letter after its first
    character (``DNA``, ``MnO2``, ``iPhone``), or starts with one and is not
    the first word of the title (``Gaussian``, ``Bayesian``).
    """
    out: list[str] = []
    for index, word in enumerate(" ".join(title.split()).split(" ")):
        lead, core, trail = re.match(r"^(\W*)(.*?)(\W*)$", word, re.DOTALL).groups()
        letters = [c for c in core if c.isalpha()]
        internal_upper = any(c.isupper() for c in core[1:])
        initial_upper = bool(core) and core[0].isupper() and index > 0
        if letters and (internal_upper or initial_upper):
            out.append(f"{latex_escape(lead)}{{{latex_escape(core)}}}{latex_escape(trail)}")
        else:
            out.append(latex_escape(word))
    return " ".join(out)


def format_author(family: str, given: str) -> str:
    """Format one author as ``Last, First`` (braced when BibTeX would misparse it).

    A name without a given part (a collaboration) is braced as a whole; a
    family name containing a comma or the word ``and`` is braced too.
    """
    family_tex = latex_escape(family)
    given_tex = latex_escape(given)
    if not given_tex:
        return "{" + family_tex + "}"
    if "," in family_tex or re.search(r"\band\b", family_tex, re.IGNORECASE):
        family_tex = "{" + family_tex + "}"
    if "," in given_tex or re.search(r"\band\b", given_tex, re.IGNORECASE):
        given_tex = "{" + given_tex + "}"
    return f"{family_tex}, {given_tex}"


def _clean_pages(pages: str) -> str:
    """Use ``--`` for page ranges (``12-15``, ``12–15``); leave other text alone."""
    return re.sub(r"(?<=\w)\s*[-‐-―]+\s*(?=\w)", "--", pages.strip())


def _raw_url(text: str) -> str:
    """Raw URL/DOI text safe inside braces (no whitespace, no ``{ } \\``)."""
    text = "".join(text.split())
    return text.replace("{", "%7B").replace("}", "%7D").replace("\\", "%5C")


def _key_part(text: str) -> str:
    """Lowercase ASCII letters and digits only (accents folded)."""
    folded = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]", "", folded.lower())


def base_key(item: dict[str, Any]) -> str:
    """First-author family name + year, e.g. ``smith2020`` (``anon``/``nd`` if absent)."""
    authors = item["authors"]
    name = _key_part(authors[0]["family"]) if authors else ""
    year = item["year"]
    return (name or "anon") + (str(year) if year else "nd")


def _letters(n: int) -> str:
    """1 -> 'b', 2 -> 'c', ... 25 -> 'z', 26 -> 'aa' (suffix for the n-th duplicate)."""
    n += 1  # the first duplicate gets 'b'
    out = ""
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out = chr(ord("a") + rem) + out
    return out


def assign_keys(items: Iterable[dict[str, Any]]) -> dict[int, str]:
    """Unique (case-insensitive) cite key per item id, deterministic by item id."""
    keys: dict[int, str] = {}
    used: set[str] = set()
    for item in sorted(items, key=lambda it: it["id"]):
        base = base_key(item)
        key, n = base, 0
        while key.lower() in used:
            n += 1
            key = base + _letters(n)
        used.add(key.lower())
        keys[item["id"]] = key
    return keys


def _field(name: str, value: str) -> str:
    return f"  {name} = {{{value}}}"


def format_entry(item: dict[str, Any], key: str) -> str:
    """Render one item as a BibTeX entry; empty fields are left out."""
    container = (item.get("journal") or "").strip()
    etype = entry_type(item.get("item_type"), bool(container))
    fields: list[tuple[str, str]] = []

    def add(name: str, value: Any, render=latex_escape) -> None:
        text = str(value).strip() if value is not None else ""
        if text:
            fields.append((name, render(text)))

    authors = [
        format_author(a["family"], a["given"]) for a in item["authors"] if a["family"].strip()
    ]
    if authors:
        fields.append(("author", " and ".join(authors)))
    add("title", item.get("title"), protect_title)
    add("year", item.get("year"))
    container_field = _CONTAINER_FIELD.get(etype)
    if container_field:
        add(container_field, container)
    add("volume", item.get("volume"))
    # number is the issue only. eid (biblatex) is always the article
    # number; pages are the real pages, else the article number (as APS and
    # Google Scholar export it), so styles that ignore eid still print it.
    article_number = str(item.get("article_number") or "").strip()
    pages = str(item.get("pages") or "").strip()
    add("number", item.get("issue"))
    add("eid", article_number)
    if pages:
        add("pages", pages, lambda t: latex_escape(_clean_pages(t)))
    else:
        add("pages", article_number)  # not a range: no -- rewriting
    add("doi", item.get("doi"), _raw_url)
    add("url", item.get("url"), _raw_url)
    add("abstract", item.get("abstract"))
    body = ",\n".join(_field(n, v) for n, v in fields)
    return f"@{etype}{{{key},\n{body}\n}}\n" if body else f"@{etype}{{{key}\n}}\n"


# --------------------------------------------------------------------------
# Scopes
# --------------------------------------------------------------------------


def _folder_item_ids(conn: sqlite3.Connection, folder: str, recursive: bool) -> list[int]:
    rel = db.normalize_rel_path(folder, allow_root=True).casefold()
    folders = conn.execute("SELECT id, rel_path FROM folders").fetchall()
    if rel and not any(r["rel_path"].casefold() == rel for r in folders):
        raise ExportError(f"Unknown folder: {folder!r}")
    wanted = [
        r["id"]
        for r in folders
        if (c := r["rel_path"].casefold()) == rel
        or (recursive and (not rel or c.startswith(rel + "/")))
    ]
    if not wanted:
        return []
    marks = ",".join("?" for _ in wanted)
    rows = conn.execute(
        f"SELECT DISTINCT item_id FROM files WHERE item_id IS NOT NULL "
        f"AND folder_id IN ({marks})",
        wanted,
    ).fetchall()
    return [r[0] for r in rows]


def _group_item_ids(conn: sqlite3.Connection, group: str | int) -> list[int]:
    if isinstance(group, int):
        found = conn.execute("SELECT id FROM user_groups WHERE id = ?", (group,)).fetchone()
    else:
        found = db.get_group_by_name(conn, group)
    if found is None:
        raise ExportError(f"Unknown group: {group!r}")
    rows = conn.execute(
        "SELECT item_id FROM item_groups WHERE group_id = ?", (found["id"],)
    ).fetchall()
    return [r[0] for r in rows]


def export_bibtex(
    conn: sqlite3.Connection,
    *,
    item_ids: Iterable[int] | None = None,
    folder: str | None = None,
    group: str | int | None = None,
    recursive: bool = True,
) -> str:
    """Return BibTeX text for the chosen scope (whole library if none given).

    ``item_ids``: an explicit selection (unknown ids raise ``ExportError``);
    ``folder``: a folder path relative to the OneDrive root, with its
    sub-folders unless ``recursive`` is false; ``group``: a group name or id.
    Giving more than one scope raises ``ExportError``. Items with status
    ``duplicate`` are never exported (not even when named in ``item_ids``);
    their citation keys still count, so the other keys do not change when
    an item is marked duplicate. Reads only.
    """
    if sum(s is not None for s in (item_ids, folder, group)) > 1:
        raise ExportError("Give at most one of: item_ids, folder, group")
    rows = conn.execute("SELECT id FROM items ORDER BY id").fetchall()
    everything = {r[0]: db.get_item(conn, r[0]) for r in rows}
    keys = assign_keys(everything.values())  # over the whole library: scope-independent
    if item_ids is not None:
        chosen = set(item_ids)
        missing = sorted(chosen - everything.keys())
        if missing:
            raise ExportError(f"Unknown item id(s): {', '.join(map(str, missing))}")
    elif folder is not None:
        chosen = set(_folder_item_ids(conn, folder, recursive))
    elif group is not None:
        chosen = set(_group_item_ids(conn, group))
    else:
        chosen = set(everything)
    chosen = {i for i in chosen if everything[i]["status"] != "duplicate"}
    ordered = sorted(chosen, key=lambda i: (keys[i].lower(), keys[i], i))
    return "\n".join(format_entry(everything[i], keys[i]) for i in ordered)


# --------------------------------------------------------------------------
# Web route and CLI
# --------------------------------------------------------------------------


def make_router(db_path: str | Path):
    """APIRouter with the read-only ``GET /export.bib`` route.

    Query: ``ids`` (comma separated), ``folder`` or ``group`` (at most one).
    400 for bad input, 404 for an unknown id, folder or group.
    """
    from fastapi import APIRouter, HTTPException
    from fastapi.responses import Response

    router = APIRouter()

    @router.get("/export.bib")
    def export_bib(ids: str | None = None, folder: str | None = None, group: str | None = None):
        selection: list[int] | None = None
        if ids is not None:
            try:
                selection = [int(p) for p in ids.split(",") if p.strip()]
            except ValueError:
                raise HTTPException(400, "ids must be comma-separated integers") from None
        conn = db.connect(db_path)
        try:
            text = export_bibtex(conn, item_ids=selection, folder=folder, group=group)
        except ExportError as exc:
            status = 404 if str(exc).startswith("Unknown") else 400
            raise HTTPException(status, str(exc)) from None
        except ValueError as exc:  # bad folder path
            raise HTTPException(400, str(exc)) from None
        finally:
            conn.close()
        return Response(
            text,
            media_type="application/x-bibtex; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="refdiver.bib"'},
        )

    return router


def add_export_bib_parser(sub: Any) -> None:
    """Register the ``export-bib`` sub-command on an argparse sub-parser group."""
    cmd = sub.add_parser("export-bib", help="write library items as BibTeX")
    cmd.add_argument("--ids", default=None, help="comma-separated item ids")
    cmd.add_argument("--folder", default=None, help="folder path relative to the root")
    cmd.add_argument("--group", default=None, help="group name")
    cmd.add_argument("--no-recursive", action="store_true", help="folder: skip sub-folders")
    cmd.add_argument("--out", type=Path, default=None, help="output file (default: stdout)")
    cmd.add_argument("--config", type=Path, default=None, help="path to config.local.toml")


def cmd_export_bib(args: argparse.Namespace) -> int:
    """Run ``export-bib``; returns the exit code (2 for config or request errors)."""
    from refdiver.config import ConfigError, load_config

    try:
        config = load_config(args.config)
        selection = (
            [int(p) for p in args.ids.split(",") if p.strip()] if args.ids is not None else None
        )
        conn = db.open_db(config.db_path)
        try:
            text = export_bibtex(
                conn, item_ids=selection, folder=args.folder, group=args.group,
                recursive=not args.no_recursive,
            )
        finally:
            conn.close()
    except (ConfigError, ValueError) as exc:  # ExportError is a ValueError
        print(f"refdiver: {exc}", file=sys.stderr)
        return 2
    if args.out is not None:
        args.out.write_text(text, encoding="utf-8", newline="\n")
    else:
        sys.stdout.buffer.write(text.encode("utf-8"))
    return 0


__all__: Sequence[str] = (
    "ExportError", "entry_type", "latex_escape", "protect_title", "format_author",
    "assign_keys", "format_entry", "export_bibtex", "make_router",
    "add_export_bib_parser", "cmd_export_bib",
)
