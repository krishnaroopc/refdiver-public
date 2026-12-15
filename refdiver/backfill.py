"""Backfill item fields from cached Crossref responses (no network).

Article numbers
---------------

Items matched before schema version 6 have ``article_number`` NULL even when
Crossref gave one, because it was dropped at the time. The raw Crossref body
is still in ``api_cache`` (source ``crossref``, key = normalised DOI), so the
value can be recovered without any HTTP call and without reading any file.

- Only items whose ``article_number`` IS NULL and that have a DOI are looked
  at; a value already set (even ``''`` from an edit) is never overwritten.
- Only a cached HTTP 200 body is used; a missing, 404 or corrupt cache row is
  skipped (``python -m refdiver scan`` refetches such items, not this).
- Idempotent: a second run finds nothing left to fill.
- ``dry_run`` reports what would change and writes nothing.

CLI: ``python -m refdiver backfill-article-number [--dry-run] [--config PATH]``.

Years
-----
The year used to come from Crossref ``issued`` (the earliest of print and
online), so online-first articles got the year before the print year that
citations and filenames use. ``crossref.work_year`` now prefers
``published-print``; ``backfill_years`` re-derives the year of items matched
before that change.

- Only an item whose stored year still equals what the old rule gives for its
  cached response is changed; a year edited by hand is never overwritten
  (it is recorded in ``items.edited_fields``, or just differs from both rules).
- Same cache rules, idempotence and ``dry_run`` as above.

CLI: ``python -m refdiver backfill-year [--dry-run] [--config PATH]``.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from refdiver import db
from refdiver.crossref import SOURCE, normalize_doi, normalize_work, work_year


@dataclass
class BackfillResult:
    """Counts from one backfill run; ``filled`` lists ``(item_id, article_number)``."""

    checked: int = 0
    filled: list[tuple[int, str]] = field(default_factory=list)
    no_cache: int = 0
    no_article_number: int = 0
    bad_doi: int = 0
    edited: int = 0


def _cached_message(conn: sqlite3.Connection, doi: str) -> dict[str, Any] | None:
    """The cached Crossref ``message`` for a normalised DOI, if a usable 200 is cached."""
    row = db.cache_get(conn, SOURCE, doi)
    if row is None or row["http_status"] != 200:
        return None
    try:
        data = json.loads(row["response"])
    except ValueError:
        return None
    message = data.get("message") if isinstance(data, dict) else None
    return message if isinstance(message, dict) else None


def backfill_article_numbers(conn: sqlite3.Connection, *, dry_run: bool = False) -> BackfillResult:
    """Fill NULL ``items.article_number`` from cached Crossref data; returns the counts.

    Reads only the database (``items`` and ``api_cache``). Writes, in one
    transaction, only ``article_number`` (and ``updated_at``) of the items filled.
    """
    result = BackfillResult()
    rows = conn.execute(
        "SELECT id, doi, edited_fields FROM items WHERE article_number IS NULL "
        "AND doi IS NOT NULL AND TRIM(doi) != '' ORDER BY id"
    ).fetchall()
    for row in rows:
        result.checked += 1
        if "article_number" in db.parse_edited_fields(row["edited_fields"]):
            result.edited += 1
            continue
        try:
            key = normalize_doi(row["doi"])
        except ValueError:
            result.bad_doi += 1
            continue
        message = _cached_message(conn, key)
        if message is None:
            result.no_cache += 1
            continue
        article_number = normalize_work(message)["article_number"]
        if not article_number:
            result.no_article_number += 1
            continue
        result.filled.append((row["id"], article_number))
    if result.filled and not dry_run:
        with conn:
            for item_id, article_number in result.filled:
                db.update_item(conn, item_id, article_number=article_number)
    return result


def format_result(result: BackfillResult, dry_run: bool = False) -> str:
    """One-paragraph summary for the CLI."""
    verb = "would fill" if dry_run else "filled"
    lines = [f"item {i}: article_number = {n}" for i, n in result.filled]
    lines.append(
        f"checked {result.checked} item(s) with a DOI and no article number: "
        f"{verb} {len(result.filled)}, no article number in Crossref data "
        f"{result.no_article_number}, no cached Crossref response {result.no_cache}, "
        f"invalid DOI {result.bad_doi}"
        + (f", edited by hand (left alone) {result.edited}." if result.edited else ".")
    )
    return "\n".join(lines)


# The order ``crossref.work_year`` used before the print year was preferred.
OLD_YEAR_FIELDS = ("issued", "published-print", "published-online", "published", "created")


@dataclass
class YearBackfillResult:
    """Counts from one year backfill; ``changed`` lists ``(item_id, old_year, new_year)``."""

    checked: int = 0
    changed: list[tuple[int, int, int]] = field(default_factory=list)
    same: int = 0
    edited: int = 0
    no_cache: int = 0
    bad_doi: int = 0


def backfill_years(conn: sqlite3.Connection, *, dry_run: bool = False) -> YearBackfillResult:
    """Re-derive item years from cached Crossref data with the print year preferred.

    Reads only the database. Writes, in one transaction, only ``year`` (and
    ``updated_at``) of the items changed.
    """
    result = YearBackfillResult()
    rows = conn.execute(
        "SELECT id, doi, year, edited_fields FROM items WHERE year IS NOT NULL "
        "AND doi IS NOT NULL AND TRIM(doi) != '' ORDER BY id"
    ).fetchall()
    for row in rows:
        result.checked += 1
        if "year" in db.parse_edited_fields(row["edited_fields"]):
            result.edited += 1
            continue
        try:
            key = normalize_doi(row["doi"])
        except ValueError:
            result.bad_doi += 1
            continue
        message = _cached_message(conn, key)
        if message is None:
            result.no_cache += 1
            continue
        new_year = work_year(message)
        if new_year == row["year"]:
            result.same += 1
        elif new_year is not None and row["year"] == work_year(message, OLD_YEAR_FIELDS):
            result.changed.append((row["id"], row["year"], new_year))
        else:
            result.edited += 1
    if result.changed and not dry_run:
        with conn:
            for item_id, _old, new_year in result.changed:
                db.update_item(conn, item_id, year=new_year)
    return result


def format_year_result(result: YearBackfillResult, dry_run: bool = False) -> str:
    """One-paragraph summary for the CLI."""
    verb = "would change" if dry_run else "changed"
    lines = [f"item {i}: year {old} -> {new}" for i, old, new in result.changed]
    lines.append(
        f"checked {result.checked} item(s) with a DOI and a year: {verb} "
        f"{len(result.changed)}, already the print year {result.same}, year differs "
        f"from Crossref (edited, left alone) {result.edited}, no cached Crossref "
        f"response {result.no_cache}, invalid DOI {result.bad_doi}."
    )
    return "\n".join(lines)


def add_backfill_parser(sub: Any) -> None:
    """Register the ``backfill-article-number`` sub-command."""
    cmd = sub.add_parser(
        "backfill-article-number",
        help="fill missing article numbers from cached Crossref responses (no network)",
    )
    cmd.add_argument("--dry-run", action="store_true", help="show what would change only")
    cmd.add_argument("--config", type=Path, default=None, help="path to config.local.toml")
    cmd = sub.add_parser(
        "backfill-year",
        help="re-derive years (print year first) from cached Crossref responses (no network)",
    )
    cmd.add_argument("--dry-run", action="store_true", help="show what would change only")
    cmd.add_argument("--config", type=Path, default=None, help="path to config.local.toml")


def cmd_backfill(args: argparse.Namespace) -> int:
    """Run ``backfill-article-number`` or ``backfill-year``; returns the exit code (2 for config errors)."""
    from refdiver.config import ConfigError, load_config

    try:
        config = load_config(args.config)
    except ConfigError as exc:
        print(f"refdiver: {exc}", file=sys.stderr)
        return 2
    conn = db.open_db(config.db_path)
    try:
        if args.command == "backfill-year":
            text = format_year_result(backfill_years(conn, dry_run=args.dry_run), args.dry_run)
        else:
            text = format_result(backfill_article_numbers(conn, dry_run=args.dry_run), args.dry_run)
    finally:
        conn.close()
    print(text)
    return 0


__all__: Sequence[str] = (
    "BackfillResult", "backfill_article_numbers", "format_result",
    "YearBackfillResult", "backfill_years", "format_year_result",
    "add_backfill_parser", "cmd_backfill",
)
