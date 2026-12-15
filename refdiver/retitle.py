"""Retry the review backlog through the Crossref title search.

``python -m refdiver retitle [--dry-run] [--limit N]`` takes the items with
status ``needs_review`` and no ``suggested_doi``, reads page 1-2 of their file
again and runs the same title path as the pipeline
(``pipeline.decide_title_match``, guards (a)-(f), with ``exclude_item_id`` set
to the item so it does not count against itself):

- a hit that passes every guard is applied to the item
  (``review.apply_candidate``: metadata, status ``matched``);
- otherwise the best hit is stored as the item's ``suggested_doi`` for
  one-click review in the web UI;
- no hit at all leaves the item as it is.

Only the title path runs here. A DOI printed on the page is the scan's job
(``decide_match``); these items came out of it without a suggestion.

OneDrive policy: a file is opened only after a ``stat`` (the attribute check;
nothing is opened or hydrated by it) shows it is not cloud-only and that its
size and mtime still equal the database row (``file_unchanged``, the same
identity test as ``scan``). A cloud-only, missing or changed file is left
alone, reported, and not recorded as tried, so a later run (after ``scan``, or
once the file is local) picks it up.

An item with several files is tried once, through its first file (lowest file
id) that is local and unchanged. An item without any file row is reported in
``no_file``.

"Already tried" lives in ``api_cache`` (source ``retitle``, key
``<file id>|<size>|<mtime_ns>``, value JSON with the outcome and an attempt
count), so no schema change is needed. ``files.ocr_json`` belongs to ocr.py
(it rewrites the whole column) and ``files.pending_json`` is by contract NULL
for a file that has an item. Because the key holds size and mtime, a file that
changed is tried again, and clearing ``api_cache`` only means one more try.
A record is *settled* (the item is skipped on later runs) after a completed
search (match, suggestion or nothing found), after "no title found on page 1"
and after an unreadable PDF. A Crossref failure is never recorded: the item is
retried next run. An unexpected error while reading is recorded as an attempt
and the item is given up after ``MAX_ATTEMPTS`` of them.

``--dry-run`` changes no ``items``, ``files`` or author row and records no
attempt. It does use the Crossref client as usual, so the search responses it
fetches are cached in ``api_cache`` (that is the only table it writes), which
makes a later real run, or a second dry run, free of network requests.

``--limit N`` caps the items whose file is read in one run (a skipped item does
not count; a Crossref failure does). After ``CROSSREF_BREAKER_THRESHOLD``
failed items in a row the run stops (``stopped_early``).
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from refdiver import db
from refdiver import scan as scan_module
from refdiver.config import ConfigError, load_config
from refdiver.crossref import CrossrefClient, CrossrefError, TitleSearch
from refdiver.extract import ExtractError, ExtractionResult, extract_pdf
from refdiver.pipeline import (
    CROSSREF_BREAKER_THRESHOLD,
    TITLE_SIMILARITY_MIN,
    TitleDecision,
    TitleHitCheck,
    decide_title_match,
)
from refdiver.review import Candidate, ReviewError, apply_candidate

# ``api_cache.source`` of the attempt records (see module docstring).
ATTEMPT_SOURCE = "retitle"
_RECORD_VERSION = 1

# Unexpected read errors (not Crossref failures) after which an item is given up.
MAX_ATTEMPTS = 3

OUTCOME_MATCHED = "matched"
OUTCOME_SUGGESTED = "suggested"
OUTCOME_NOTHING = "nothing"  # searched, Crossref returned no usable hit
OUTCOME_NO_GUESS = "no_guess"  # page 1 yielded no title to search for
OUTCOME_UNREADABLE = "unreadable"  # corrupt or encrypted PDF
OUTCOME_ERROR = "error"  # unexpected error; not settled until MAX_ATTEMPTS
SETTLED_OUTCOMES = frozenset(
    {OUTCOME_MATCHED, OUTCOME_SUGGESTED, OUTCOME_NOTHING, OUTCOME_NO_GUESS, OUTCOME_UNREADABLE}
)

# Labels of the guards in ``TitleHitCheck``, in the order they are listed.
_GUARDS = (
    ("title_close", "(a) title close to the guess"),
    ("title_on_page", "(b) title on page 1-2"),
    ("author_or_year", "(c) author or year on page 1"),
    ("doi_free", "(d) DOI not on another item"),
    ("not_si", "(e) page 1 not Supporting Information"),
    ("type_ok", "(f) Crossref type allowed for a match"),
)


# --------------------------------------------------------------------------
# "Already tried" records (api_cache)
# --------------------------------------------------------------------------


@dataclass
class Attempt:
    """What is recorded about one file's title retry."""

    outcome: str
    attempts: int = 1
    doi: str | None = None
    error: str | None = None

    @property
    def settled(self) -> bool:
        """True if the item must not be tried again (until its file changes)."""
        return self.outcome in SETTLED_OUTCOMES or self.attempts >= MAX_ATTEMPTS


def attempt_key(row: sqlite3.Row) -> str:
    """Cache key of the record for this version of the file (size and mtime included)."""
    return f"{row['id']}|{row['size']}|{row['mtime_ns']}"


def load_attempt(conn: sqlite3.Connection, row: sqlite3.Row) -> Attempt | None:
    """The record for this file version, or None (none, unreadable, other format)."""
    cached = db.cache_get(conn, ATTEMPT_SOURCE, attempt_key(row))
    if cached is None:
        return None
    try:
        data = json.loads(cached["response"])
        if data["v"] != _RECORD_VERSION:
            return None
        return Attempt(
            outcome=str(data["outcome"]),
            attempts=int(data["attempts"]),
            doi=data.get("doi"),
            error=data.get("error"),
        )
    except (ValueError, KeyError, TypeError):
        return None


def save_attempt(conn: sqlite3.Connection, row: sqlite3.Row, attempt: Attempt) -> None:
    """Write the record for this file version (one short transaction)."""
    data = {
        "v": _RECORD_VERSION,
        "outcome": attempt.outcome,
        "attempts": attempt.attempts,
        "doi": attempt.doi,
        "error": attempt.error,
    }
    with conn:
        db.cache_put(conn, ATTEMPT_SOURCE, attempt_key(row), json.dumps(data), 200)


# --------------------------------------------------------------------------
# Result
# --------------------------------------------------------------------------


@dataclass
class RetitleEntry:
    """What one item's retry found (and, unless ``dry_run``, did)."""

    rel_path: str
    item_id: int
    outcome: str
    guesses: tuple[str, ...] = ()
    decision: TitleDecision | None = None
    applied: bool = False  # written to the item (never in a dry run)
    dry_run: bool = False

    @property
    def proposed(self) -> TitleHitCheck | None:
        """The hit that was matched or suggested, with its guard results."""
        if self.decision is None:
            return None
        hit = self.decision.matched or self.decision.suggestion
        if hit is None:
            return None
        return next((c for c in self.decision.checks if c.doi == hit[1]), None)


@dataclass
class RetitleResult:
    """What one run did. All paths are relative to the OneDrive root."""

    dry_run: bool = False
    entries: list[RetitleEntry] = field(default_factory=list)
    # Skipped because an earlier run already tried the item (and nothing changed).
    skipped_tried: int = 0
    # Left alone, not recorded: cloud-only, changed since the scan, not on disk.
    cloud_only: list[str] = field(default_factory=list)
    stale: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    # Item ids with no file row at all.
    no_file: list[int] = field(default_factory=list)
    # Crossref failed: not recorded, retried next run.
    failed: list[str] = field(default_factory=list)
    errors: list[tuple[str, str]] = field(default_factory=list)
    stopped_early: str | None = None

    def with_outcome(self, outcome: str) -> list[RetitleEntry]:
        """The entries that ended with ``outcome``."""
        return [e for e in self.entries if e.outcome == outcome]

    @property
    def searches(self) -> int:
        """Crossref title searches made (cache hits included)."""
        return sum(e.decision.searches for e in self.entries if e.decision is not None)


# --------------------------------------------------------------------------
# Run
# --------------------------------------------------------------------------


def file_unchanged(row: sqlite3.Row, st: os.stat_result) -> bool:
    """True if the file's size and mtime still equal the database row.

    The same identity test as ``scan._record_file`` ("unchanged"), including
    OneDrive's whole-second mtime on moved placeholders (``db.same_mtime``).
    """
    return row["size"] == st.st_size and db.same_mtime(row["mtime_ns"], st.st_mtime_ns)


def candidate_items(conn: sqlite3.Connection) -> list[int]:
    """Ids of ``needs_review`` items without a ``suggested_doi``, oldest first."""
    return [
        int(r[0])
        for r in conn.execute(
            "SELECT id FROM items WHERE status = 'needs_review' "
            "AND (suggested_doi IS NULL OR suggested_doi = '') ORDER BY id"
        )
    ]


def _read_state(root: Path, row: sqlite3.Row) -> str:
    """``"ok"``, ``"missing"``, ``"cloud_only"`` or ``"stale"`` for a file.

    One ``lstat``: it opens and hydrates nothing, and its attributes are fresh
    (the stored ``cloud_only`` flag can be stale: the user may have freed the
    file's space since the scan).
    """
    try:
        st = os.lstat(db.from_rel_path(row["rel_path"], root))
    except OSError:
        return "missing"
    if scan_module.is_cloud_only(scan_module.file_attributes(st)):
        return "cloud_only"
    return "ok" if file_unchanged(row, st) else "stale"


def _apply(conn: sqlite3.Connection, item_id: int, decision: TitleDecision) -> str | None:
    """Write a match or a suggestion to the item; returns why not, or None on success."""
    try:
        if decision.matched is not None:
            meta, doi = decision.matched
            apply_candidate(conn, item_id, Candidate("crossref", meta, meta.get("doi") or doi))
            return None
        assert decision.suggestion is not None
        meta, doi = decision.suggestion
        item = db.get_item(conn, item_id)
        if item is None or item["status"] != "needs_review" or item["suggested_doi"]:
            return "the item changed meanwhile, left unchanged"
        with conn:
            db.update_item(conn, item_id, suggested_doi=meta.get("doi") or doi)
    except ReviewError as exc:  # e.g. the user resolved the item meanwhile
        return f"item left unchanged: {exc}"
    return None


def _try_file(
    conn: sqlite3.Connection,
    root: Path,
    item_id: int,
    row: sqlite3.Row,
    search: TitleSearch,
    result: RetitleResult,
    dry_run: bool,
) -> bool | None:
    """Read one chosen file and run the title path; record and report the outcome.

    Returns True if Crossref failed, False if the title search completed, and
    None if no search was made (nothing to search, unreadable). Unexpected
    errors propagate to ``run_retitle``, which counts them as an attempt.
    """
    rel = row["rel_path"]
    path = db.from_rel_path(rel, root)

    def finish(attempt: Attempt, entry: RetitleEntry | None = None) -> None:
        if entry is not None:
            result.entries.append(entry)
        if not dry_run:
            save_attempt(conn, row, attempt)

    try:
        extraction: ExtractionResult = extract_pdf(path)
    except ExtractError as exc:
        if not os.path.exists(path):  # vanished since the stat: not final
            result.missing.append(rel)
            return None
        result.errors.append((rel, str(exc)))
        finish(
            Attempt(OUTCOME_UNREADABLE, error=str(exc)),
            RetitleEntry(rel, item_id, OUTCOME_UNREADABLE, dry_run=dry_run),
        )
        return None

    guesses = extraction.title_guesses
    if not guesses:
        finish(
            Attempt(OUTCOME_NO_GUESS),
            RetitleEntry(rel, item_id, OUTCOME_NO_GUESS, dry_run=dry_run),
        )
        return None

    try:
        decision = decide_title_match(conn, extraction, search, exclude_item_id=item_id)
    except CrossrefError as exc:
        result.failed.append(rel)
        result.errors.append((rel, f"Crossref lookup failed (will retry): {exc}"))
        return True

    outcome = (
        OUTCOME_MATCHED
        if decision.matched
        else OUTCOME_SUGGESTED if decision.suggestion else OUTCOME_NOTHING
    )
    entry = RetitleEntry(rel, item_id, outcome, guesses, decision, dry_run=dry_run)
    hit = decision.matched or decision.suggestion
    if outcome != OUTCOME_NOTHING and not dry_run:
        problem = _apply(conn, item_id, decision)
        if problem is not None:
            result.errors.append((rel, problem))
            return False  # searched, but the item is not ours to change: not recorded
        entry.applied = True
    finish(Attempt(outcome, doi=hit[1] if hit else None), entry)
    return False


def run_retitle(
    conn: sqlite3.Connection,
    root: str | Path,
    search: TitleSearch,
    *,
    limit: int | None = None,
    dry_run: bool = False,
    on_file: Callable[[str], None] | None = None,
    on_entry: Callable[[RetitleEntry], None] | None = None,
) -> RetitleResult:
    """Run the title path over the review backlog (see the module docstring).

    ``on_file`` is called with a file's relative path before it is read;
    ``on_entry`` with each finished ``RetitleEntry`` (the dry-run report).
    """
    result = RetitleResult(dry_run=dry_run)
    root_path = Path(root)
    worked = failures_in_a_row = 0
    for item_id in candidate_items(conn):
        if limit is not None and worked >= limit:
            break
        rows = conn.execute(
            "SELECT * FROM files WHERE item_id = ? ORDER BY id", (item_id,)
        ).fetchall()
        if not rows:
            result.no_file.append(item_id)
            continue
        attempts = {row["id"]: load_attempt(conn, row) for row in rows}
        if any(a is not None and a.settled for a in attempts.values()):
            result.skipped_tried += 1
            continue
        blocked: dict[str, list[str]] = {"missing": [], "cloud_only": [], "stale": []}
        chosen = None
        for row in rows:
            state = _read_state(root_path, row)
            if state == "ok":
                chosen = row
                break
            blocked[state].append(row["rel_path"])
        if chosen is None:
            result.missing.extend(blocked["missing"])
            result.cloud_only.extend(blocked["cloud_only"])
            result.stale.extend(blocked["stale"])
            continue

        if on_file is not None:
            on_file(chosen["rel_path"])
        before = len(result.entries)
        try:
            failed = _try_file(conn, root_path, item_id, chosen, search, result, dry_run)
        except Exception as exc:  # one bad file must not stop the run
            reason = f"{type(exc).__name__}: {exc}"
            previous = attempts[chosen["id"]]
            count = (previous.attempts if previous else 0) + 1
            result.errors.append((chosen["rel_path"], f"{reason} (attempt {count} of {MAX_ATTEMPTS})"))
            if not dry_run:
                save_attempt(conn, chosen, Attempt(OUTCOME_ERROR, count, error=reason))
            failed = None
        worked += 1
        if on_entry is not None:
            for entry in result.entries[before:]:
                on_entry(entry)
        if failed is True:
            failures_in_a_row += 1
        elif failed is False:
            failures_in_a_row = 0
        if failures_in_a_row >= CROSSREF_BREAKER_THRESHOLD:
            result.stopped_early = f"Crossref failed {failures_in_a_row} times in a row"
            break
    return result


# --------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------


def _failed_guards(check: TitleHitCheck) -> list[str]:
    """Labels of the guards the hit failed ((a) with its similarity)."""
    failed = []
    for attr, label in _GUARDS:
        if not getattr(check, attr):
            if attr == "title_close":
                label += f": {check.similarity:.3f} < {TITLE_SIMILARITY_MIN:.2f}"
            failed.append(label)
    return failed


def format_entry(entry: RetitleEntry) -> str:
    """Per-file report: outcome, DOI, Crossref title, type, similarity, failed guards."""
    head = {
        OUTCOME_MATCHED: "MATCH" + (" (would apply)" if entry.dry_run else " (applied)"),
        OUTCOME_SUGGESTED: "SUGGESTION"
        + (" (would store as suggested_doi)" if entry.dry_run else " (stored as suggested_doi)"),
        OUTCOME_NOTHING: "nothing found",
        OUTCOME_NO_GUESS: "no title found on page 1, nothing searched",
        OUTCOME_UNREADABLE: "unreadable PDF",
    }.get(entry.outcome, entry.outcome)
    lines = [f"{entry.rel_path}  (item {entry.item_id})", f"  outcome:  {head}"]
    if entry.guesses:
        lines.append("  guesses:  " + " | ".join(repr(g) for g in entry.guesses[:3]))
    best = entry.proposed
    if best is not None:
        meta = best.meta
        lines += [
            f"  DOI:      {best.doi}",
            f"  Crossref: {meta.get('title')}",
            f"  type:     {meta.get('type')}   year: {meta.get('year')}   "
            f"similarity: {best.similarity:.3f}   searched: {best.query!r}",
        ]
        failed = _failed_guards(best)
        lines.append("  guards failed: " + ("; ".join(failed) if failed else "none"))
        for other in entry.decision.checks:
            if other is not best:
                lines.append(
                    f"  also:     {other.doi}  sim {other.similarity:.3f}  "
                    f"{other.meta.get('type')}  {other.meta.get('title')}"
                )
    return "\n".join(lines)


def format_summary(result: RetitleResult) -> str:
    """Short human-readable report of a run, in the style of ``scan``."""
    would = "would be " if result.dry_run else ""
    lines = []
    if result.dry_run:
        lines.append(
            "dry run: no item, file or attempt record was written "
            "(Crossref search responses are cached in api_cache)"
        )
    lines += [
        f"matched:        {len(result.with_outcome(OUTCOME_MATCHED))}"
        f"   ({would}set to matched)",
        f"suggested:      {len(result.with_outcome(OUTCOME_SUGGESTED))}"
        f"   ({would}stored as suggested_doi)",
        f"no hit found:   {len(result.with_outcome(OUTCOME_NOTHING))}",
        f"no title on page 1: {len(result.with_outcome(OUTCOME_NO_GUESS))}",
        f"unreadable:     {len(result.with_outcome(OUTCOME_UNREADABLE))}",
        f"Crossref searches: {result.searches}",
        f"skipped, already tried: {result.skipped_tried}",
        f"cloud-only, left unopened: {len(result.cloud_only)}",
        f"changed since scan, run scan first: {len(result.stale)}",
        f"file not on disk: {len(result.missing)}",
        f"item without a file: {len(result.no_file)}",
        f"lookup failed (will retry): {len(result.failed)}",
        f"errors:         {len(result.errors)}",
    ]
    if result.stopped_early:
        lines.append(f"stopped early: {result.stopped_early}")
    lines.extend(f"  cloud-only: {p}" for p in result.cloud_only)
    lines.extend(f"  changed: {p}" for p in result.stale)
    lines.extend(f"  missing: {p}" for p in result.missing)
    lines.extend(f"  error: {p}: {msg}" for p, msg in result.errors)
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------


def add_retitle_parser(sub: Any) -> None:
    """Register the ``retitle`` sub-command on an argparse sub-parsers object."""
    cmd = sub.add_parser(
        "retitle",
        help="retry needs-review items without a suggestion through Crossref title search",
    )
    cmd.add_argument(
        "--dry-run", action="store_true",
        help="print the proposed match or suggestion per file; change no item or file row",
    )
    cmd.add_argument(
        "--limit", type=int, default=None, metavar="N",
        help="read at most N files in this run (default: all)",
    )
    cmd.add_argument("--config", type=Path, default=None, help="path to config.local.toml")


def cmd_retitle(args: argparse.Namespace) -> int:
    """Run ``retitle``; exit code 0 ok, 1 with errors, 2 usage or config."""
    if args.limit is not None and args.limit < 1:
        print("refdiver: --limit must be at least 1", file=sys.stderr)
        return 2
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        print(f"refdiver: {exc}", file=sys.stderr)
        return 2
    conn = db.open_db(config.db_path)
    try:
        with CrossrefClient(conn, config.mailto) as client:
            result = run_retitle(
                conn,
                config.onedrive_root,
                client,
                limit=args.limit,
                dry_run=args.dry_run,
                on_entry=lambda entry: print(format_entry(entry)),
            )
    finally:
        conn.close()
    print(format_summary(result))
    return 1 if result.errors else 0


__all__ = [
    "Attempt", "RetitleEntry", "RetitleResult", "add_retitle_parser", "cmd_retitle",
    "format_entry", "format_summary", "run_retitle",
]
