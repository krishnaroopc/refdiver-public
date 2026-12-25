"""End-to-end pipeline: scan folders, extract DOIs, look them up, create items.

Per file that has no item yet (``files.item_id IS NULL``):

1. Skip it if it is cloud-only and ``hydrate`` is off. It is reported in
   ``PipelineResult.cloud_only_unprocessed`` and left untouched (not an error);
   it will be picked up by a later run with ``hydrate=True``.
2. ``extract_pdf`` (embedded metadata + DOI candidates + page 1-2 text).
3. Try the DOI candidates in order (at most ``MAX_DOI_CANDIDATES``) through
   the Crossref client. A DOI on the page is not always the paper's own (it
   can be a cited reference, or the main article's DOI inside a Supporting
   Information file), so a hit is only *verified* if most of its title's
   words appear together in the page 1-2 text before any "References"
   heading (``matchcheck.title_in_text``). The first verified hit creates
   an item with status ``matched``, unless page 1 is headed like a
   Supporting/Supplementary Information file or another item already has
   that DOI: then it is ``needs_review`` with the DOI kept in
   ``items.suggested_doi``.
4. No verified DOI hit (no DOI, only DOIs Crossref does not know, or only
   unverified ones): if the lookup also offers ``search_title`` (the real
   ``CrossrefClient`` does; a test fake without it means "no title
   search"), the page-1 title guesses are searched by title
   (``decide_title_match``). A title hit becomes ``matched`` only on strong
   evidence (guards (a)-(f) there); otherwise the best hit is a suggestion.
   A DOI the page printed and Crossref knows keeps priority over a
   title-search suggestion. A DOI hit that verified but was refused (SI,
   DOI on another item) is not searched by title: the paper is known.
5. Still no match: ``needs_review``, keeping any embedded metadata
   title/author and the suggestion (if any) as ``suggested_doi``.
   Unreadable/encrypted PDFs end up here too, as do files without a text
   layer (OCR is a later task).
6. If Crossref fails (``CrossrefError``: network, 429, 5xx), in a DOI
   lookup or a title search, no item is
   created. The file still has no item, so the next run retries it. What the
   PDF yielded (DOI candidates, title, author, page 1-2 text) is kept in
   ``files.pending_json`` together with a failed-attempt counter, so the
   retry needs only the network and never re-reads (re-hydrates) the file,
   cloud-only or not. The record is dropped if the file's size or mtime
   changes, and once the file has an item. After ``MAX_ATTEMPTS`` failed
   attempts (Crossref failures, or unexpected errors while reading) the file
   stops being retried and becomes a ``needs_review`` item, to be resolved
   by hand (see ``review.py``). After ``CROSSREF_BREAKER_THRESHOLD`` failed files in a row Crossref is
   treated as unavailable for the rest of the run: the remaining files are
   deferred (listed in ``lookup_failed`` and ``deferred``) without being
   opened, instead of each paying the full retry backoff.

Resumability: "done" means "the file has an item". Reruns skip those files
without opening them. Each file is committed on its own, so an interrupted
run keeps its progress. An unexpected error for one file is recorded in
``PipelineResult.errors``, leaves that file without an item (retried next
run) and does not stop the run.

``run_pipeline`` never opens a cloud-only file unless ``hydrate=True``.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from refdiver import arxiv, db
from refdiver.crossref import CrossrefError, InvalidDoiError, TitleSearch
from refdiver.extract import DoiCandidate, ExtractError, ExtractionResult, extract_pdf
from refdiver.matchcheck import (
    family_name_in_text,
    looks_like_supporting_info,
    strip_references,
    title_in_text,
    title_letters_in_text,
    title_similarity,
    year_in_text,
)
from refdiver import scan as scan_module
from refdiver.scan import ScanResult, scan_folder
from refdiver.titleguess import MIN_SPACELESS_CHARS

# Pages can list many cited DOIs after the paper's own; do not query them all.
MAX_DOI_CANDIDATES = 5

# Consecutive files whose lookup raised CrossrefError before the rest of the
# run is deferred (each failure already includes the client's retries).
CROSSREF_BREAKER_THRESHOLD = 3

# Failed attempts (Crossref failure or unexpected error) after which a file
# without an item stops being retried and is queued for manual review.
MAX_ATTEMPTS = 5

# Page text kept per page in ``files.pending_json`` (the title is near the
# top of page 1; this bounds the row size).
MAX_STORED_PAGE_CHARS = 30_000
_PENDING_VERSION = 2

# --- title search -----------
# Guard (a): minimum ``matchcheck.title_similarity`` between the queried title
# guess and the Crossref hit's title: difflib's ratio 2*M/T over both titles
# reduced to folded letters and digits (spaces and punctuation dropped). 1.0 is
# identical; one OCR-style slip in a 60-letter title is about 0.98; a title
# whose subtitle is missing on one side is 2*short/(short+long), e.g. 0.85 for
# 22 of 30 letters. 0.96 signed off 2026-10-15 from the real backlog:
# every correct hit scored 1.000, the closest wrong ones
# (sibling parts of a series) 0.942 and 0.952.
TITLE_SIMILARITY_MIN = 0.96
# A title-search hit less similar than this is not even suggested: on the real
# backlog it removed 8 of 9 wrong suggestions and 1 correct one (a book).
TITLE_SUGGESTION_MIN = 0.70
# Guard (f): Crossref types that may be matched by title; any other type (book,
# dissertation, report, monograph, posted-content, ...) is only ever suggested.
TITLE_MATCH_TYPES = frozenset({"journal-article", "proceedings-article", "book-chapter"})
# Title guesses searched per file (each search is one Crossref request). Rank 1
# is right for nearly all real PDFs; lower ranks are often author lines or
# journal names.
MAX_TITLE_QUERIES = 2
TITLE_SEARCH_ROWS = 5

_AUTHOR_SPLIT_RE = re.compile(r"\s*;\s*|\s+and\s+|\s*&\s*", re.IGNORECASE)


class DoiLookup(Protocol):
    """What the pipeline needs from ``CrossrefClient`` (tests pass a fake)."""

    def lookup_doi(self, doi: str) -> dict[str, Any] | None:
        """Return normalised metadata, None if the DOI is unknown.

        May raise CrossrefError (lookup failed, retry later) or
        ``crossref.InvalidDoiError`` (not a DOI; the next candidate is tried).
        """


def title_search_of(lookup: object) -> TitleSearch | None:
    """The lookup itself if it can search by title (``search_title``), else None.

    The real ``CrossrefClient`` can; a test fake without ``search_title``
    means "no title search", so older fakes keep their behaviour.
    """
    if callable(getattr(lookup, "search_title", None)):
        return lookup  # type: ignore[return-value]
    return None


@dataclass
class PipelineResult:
    """What one run did. All paths are relative to the OneDrive root."""

    scans: list[ScanResult] = field(default_factory=list)
    matched: list[str] = field(default_factory=list)
    needs_review: list[str] = field(default_factory=list)
    # Crossref failed: no item created, the file is retried on the next run.
    # Includes the ``deferred`` files.
    lookup_failed: list[str] = field(default_factory=list)
    # Not opened at all because Crossref was unavailable (circuit breaker).
    deferred: list[str] = field(default_factory=list)
    # Files in a row whose lookup raised CrossrefError (reset by a lookup
    # that completed); at CROSSREF_BREAKER_THRESHOLD the rest is deferred.
    crossref_failures_in_a_row: int = 0
    # Cloud-only files left alone because hydrate was off.
    cloud_only_unprocessed: list[str] = field(default_factory=list)
    # Files that already had an item (nothing was read).
    already_done: int = 0
    # (path, message): scan problems and per-file failures.
    errors: list[tuple[str, str]] = field(default_factory=list)

    @property
    def crossref_unavailable(self) -> bool:
        """True once the circuit breaker has tripped for this run."""
        return self.crossref_failures_in_a_row >= CROSSREF_BREAKER_THRESHOLD


def parse_embedded_authors(raw: str | None) -> list[tuple[str, str]]:
    """Best-effort ``(family, given)`` list from an embedded PDF author string.

    Splits on ``;``, ``&`` and ``and``. A part with exactly one comma is read
    as "Family, Given"; a part with no comma as "Given Family"; anything else
    (e.g. "Smith, J., Doe, A.") is ambiguous and kept whole as one family
    name. The item is flagged for review anyway.
    """
    authors: list[tuple[str, str]] = []
    for part in _AUTHOR_SPLIT_RE.split(raw or ""):
        part = part.strip()
        if not part:
            continue
        if part.count(",") == 1:
            family, given = (s.strip() for s in part.split(","))
            if family:
                authors.append((family, given))
                continue
        if "," in part:
            authors.append((part, ""))
            continue
        given, _, family = part.rpartition(" ")
        authors.append((family, given.strip()) if family else (part, ""))
    return authors


def matched_fields(meta: dict[str, Any], doi: str) -> dict[str, Any]:
    """Item columns (status ``matched``) from a normalised Crossref work."""
    return {
        "item_type": meta.get("type") or "article",
        "title": meta.get("title"),
        "year": meta.get("year"),
        "journal": meta.get("journal"),
        "volume": meta.get("volume"),
        "issue": meta.get("issue"),
        "pages": meta.get("pages"),
        "article_number": meta.get("article_number"),
        "doi": meta.get("doi") or doi,
        "url": meta.get("url"),
        "abstract": meta.get("abstract"),
        "status": "matched",
    }


Hit = tuple[dict[str, Any], str]  # (normalised Crossref metadata, candidate DOI)


def _lookup_candidates(
    extraction: ExtractionResult, lookup: DoiLookup, evidence_text: str
) -> tuple[Hit | None, Hit | None]:
    """Return ``(verified, first_known)`` over the DOI candidates.

    ``verified`` is the first hit whose title is found in ``evidence_text``
    (see ``matchcheck.title_in_text``); ``first_known`` is the first hit
    Crossref knew at all (the review suggestion when nothing verifies).
    Stops at the first verified hit.

    Raises CrossrefError at the first failed lookup: later candidates are not
    tried, because skipping a failed (possibly correct) DOI could attach a
    worse match.

    Only ``InvalidDoiError`` (a candidate that is not a DOI) moves on to the
    next candidate. Any other exception, including a plain ValueError from a
    bug, propagates: the caller records it as an error and
    counts a failed attempt instead of quietly queueing the file for review.
    Malformed Crossref JSON is already a CrossrefError (see
    ``CrossrefClient.lookup_doi``).
    """
    first_known: Hit | None = None
    for doi in extraction.dois[:MAX_DOI_CANDIDATES]:
        try:
            meta = lookup.lookup_doi(doi)
        except InvalidDoiError:  # extract found something Crossref rejects as a DOI
            continue
        if meta is None:
            continue
        if first_known is None:
            first_known = (meta, doi)
        title = meta.get("title")
        # Old arXiv PDFs often have a text layer without spaces.
        if title_in_text(title, evidence_text) or (
            arxiv.is_arxiv_doi(doi) and title_letters_in_text(title, evidence_text)
        ):
            return (meta, doi), first_known
    return None, first_known


def _doi_on_other_item(
    conn: sqlite3.Connection, *dois: str | None, exclude_item_id: int | None = None
) -> bool:
    """True if an item (other than ``exclude_item_id``) already carries one of these DOIs."""
    return any(
        conn.execute(
            "SELECT 1 FROM items WHERE doi = ? AND id IS NOT ? LIMIT 1", (d, exclude_item_id)
        ).fetchone()
        for d in dict.fromkeys(d for d in dois if d)
    )


@dataclass(frozen=True)
class MatchDecision:
    """Outcome of ``decide_match``: accept ``matched``, else keep ``suggestion``.

    ``verified`` is True when ``suggestion`` is a hit whose title was found
    on the page but that was refused (SI page, DOI on another item).
    """

    matched: Hit | None
    suggestion: Hit | None
    verified: bool = False


def decide_match(
    conn: sqlite3.Connection,
    extraction: ExtractionResult,
    lookup: DoiLookup,
    *,
    exclude_item_id: int | None = None,
) -> MatchDecision:
    """Apply the wrong-match protections to an extraction.

    ``matched`` is set only for a Crossref hit whose title is found in the
    page 1-2 text, on a page 1 that is not headed like Supporting Information,
    and whose DOI no other item (besides ``exclude_item_id``) has. Otherwise
    ``suggestion`` is the hit to keep as ``suggested_doi`` (the verified one
    that was refused, else the first one Crossref knew), or None.

    Raises CrossrefError if a lookup fails (see ``_lookup_candidates``).
    """
    pages = extraction.page_texts
    evidence = strip_references("\n".join(pages))
    verified, first_known = _lookup_candidates(extraction, lookup, evidence)
    if verified is None:
        return MatchDecision(None, first_known)
    meta, doi = verified
    is_si = looks_like_supporting_info(pages[0] if pages else "")
    if not is_si and not _doi_on_other_item(
        conn, meta.get("doi"), doi, exclude_item_id=exclude_item_id
    ):
        return MatchDecision(verified, None)
    return MatchDecision(None, verified, verified=True)


@dataclass(frozen=True)
class TitleHitCheck:
    """One title-search hit and how it fared against guards (a)-(f)."""

    meta: dict[str, Any]
    query: str  # the title guess that was searched
    similarity: float  # (a) title_similarity(query, hit title)
    title_close: bool  # (a) similarity >= TITLE_SIMILARITY_MIN
    title_on_page: bool  # (b) title_in_text(hit title, page 1-2 before references)
    author_or_year: bool  # (c) first author's family name or year on page 1
    doi_free: bool  # (d) no other item has the DOI
    not_si: bool  # (e) page 1 is not headed like Supporting Information
    type_ok: bool  # (f) Crossref type in TITLE_MATCH_TYPES

    @property
    def doi(self) -> str:
        """The hit's DOI (hits without one are never checked)."""
        return str(self.meta["doi"])

    @property
    def passes(self) -> bool:
        """All guards hold: this hit may be matched."""
        return (
            self.title_close
            and self.title_on_page
            and self.author_or_year
            and self.doi_free
            and self.not_si
            and self.type_ok
        )


@dataclass(frozen=True)
class TitleDecision:
    """Outcome of ``decide_title_match``.

    ``matched`` is set only for a hit passing every guard; otherwise
    ``suggestion`` is the best hit (or None when the searches found nothing).
    ``searches`` counts the Crossref title searches made; ``checks`` lists
    every hit considered, for dry runs and calibration.
    """

    matched: Hit | None
    suggestion: Hit | None
    searches: int = 0
    checks: tuple[TitleHitCheck, ...] = ()


def _search_query(guess: str) -> str:
    """The text sent to Crossref for a title guess.

    A text layer that lost its spaces gives one long token; it is split at
    lower-to-upper case changes ("RelaxationofPolyurethane" -> "Relaxationof
    Polyurethane") so the query has some words Crossref can use. The guess
    itself, not this query, is what a hit's title is compared with.
    """
    if any(len(tok) >= MIN_SPACELESS_CHARS for tok in guess.split()):
        return re.sub(r"(?<=[a-z])(?=[A-Z])", " ", guess)
    return guess


def _search_author(extraction: ExtractionResult, page1: str) -> str | None:
    """First embedded author's family name, if page 1 prints it.

    Embedded author fields are often junk ("Administrator", a login name); one
    that page 1 does not confirm is not sent, so it cannot skew the search.
    """
    authors = parse_embedded_authors(extraction.author)
    if not authors:
        return None
    family = authors[0][0]
    return family if family_name_in_text(family, page1) else None


def decide_title_match(
    conn: sqlite3.Connection,
    extraction: ExtractionResult,
    search: TitleSearch,
    *,
    exclude_item_id: int | None = None,
) -> TitleDecision:
    """Search Crossref by the extraction's title guesses and judge the hits.

    Up to ``MAX_TITLE_QUERIES`` guesses are searched, best first (with the
    first embedded author's family name when page 1 prints it), stopping
    after a guess whose hits include one with a close title (a): the paper is
    then found, and lower-ranked guesses are mostly author or journal lines.

    A hit is ``matched`` only if all hold:
    (a) its title is close to the guess (``TITLE_SIMILARITY_MIN``);
    (b) its title is found in the page 1-2 text before any references
        heading (``matchcheck.title_in_text``);
    (c) it lists at least one author, and its first author's family name or
        its year is printed on page 1 (before any references heading);
    (d) no other item (besides ``exclude_item_id``) has its DOI;
    (e) page 1 is not headed like Supporting Information;
    (f) its Crossref type is in ``TITLE_MATCH_TYPES``.
    If two different DOIs pass (a), (b), (c) and (f), neither is matched
    (ambiguous), even when one of them fails (d). Otherwise the
    suggestion is the most similar of those, else the hit with the most similar
    title (Crossref's order breaks ties), so a garbled text layer ends as a
    suggestion, not a miss; but a hit below ``TITLE_SUGGESTION_MIN`` is not
    suggested at all.

    ``retitle`` can call this for an existing ``needs_review`` item,
    with ``exclude_item_id`` set to that item. Raises CrossrefError if a
    search fails; nothing is decided then, so the caller can retry later.
    """
    pages = extraction.page_texts
    page1 = strip_references(pages[0]) if pages else ""
    evidence = strip_references("\n".join(pages))
    is_si = looks_like_supporting_info(pages[0] if pages else "")
    author = _search_author(extraction, page1)

    checks: list[TitleHitCheck] = []
    searches = 0
    seen: set[str] = set()
    for guess in extraction.title_guesses[:MAX_TITLE_QUERIES]:
        hits = search.search_title(_search_query(guess), author, TITLE_SEARCH_ROWS)
        searches += 1
        found_close = False
        for meta in hits:
            doi = meta.get("doi")
            if not doi or doi in seen:
                continue
            seen.add(doi)
            similarity = title_similarity(guess, meta.get("title"))
            hit_authors = meta.get("authors") or []
            first_author = (hit_authors or [{}])[0].get("family")
            check = TitleHitCheck(
                meta=meta,
                query=guess,
                similarity=similarity,
                title_close=similarity >= TITLE_SIMILARITY_MIN,
                title_on_page=title_in_text(meta.get("title"), evidence),
                # A record without authors (abstracting-service copies such as
                # Geomechanics Abstracts: same title and year) never passes (c).
                author_or_year=bool(hit_authors)
                and (
                    family_name_in_text(first_author, page1)
                    or year_in_text(meta.get("year"), page1)
                ),
                doi_free=not _doi_on_other_item(conn, doi, exclude_item_id=exclude_item_id),
                not_si=not is_si,
                type_ok=meta.get("type") in TITLE_MATCH_TYPES,
            )
            checks.append(check)
            found_close = found_close or check.title_close
        if found_close:
            break

    # Contenders: every hit with the title evidence (a)-(c) of a matchable type
    # (f), whether or not its DOI is free (d). Counting only fully passing hits
    # let a near-twin (Part 1 of a Part 2 paper) win by elimination when the
    # file's own record was already on another item (a second copy).
    contenders = [
        c for c in checks if c.title_close and c.title_on_page and c.author_or_year and c.type_ok
    ]
    if len(contenders) == 1 and contenders[0].passes:
        hit = contenders[0]
        return TitleDecision((hit.meta, hit.doi), None, searches, tuple(checks))
    if contenders:  # refused, or two records: do not guess which one this file is
        best = max(contenders, key=lambda c: c.similarity)  # max keeps the first of equals
    elif checks:
        best = max(checks, key=lambda c: c.similarity)  # max keeps the first of equals
    else:
        return TitleDecision(None, None, searches, ())
    if best.similarity < TITLE_SUGGESTION_MIN:
        return TitleDecision(None, None, searches, tuple(checks))
    return TitleDecision(None, (best.meta, best.doi), searches, tuple(checks))


def _store_item(
    conn: sqlite3.Connection,
    file_id: int,
    fields: dict[str, Any],
    authors: list[Any],
) -> None:
    """Create the item, link the file and drop its pending record in one transaction."""
    with conn:
        item_id = db.insert_item(conn, authors=authors, **fields)
        db.update_file(conn, file_id, item_id=item_id, pending_json=None)


def _load_pending(row: sqlite3.Row) -> tuple[ExtractionResult | None, int]:
    """``(stored extraction, failed attempts)`` kept for a file without an item.

    ``(None, 0)`` if nothing usable is stored: no record, an unreadable or
    older-format one, or one made for a different version of the file (size
    or mtime changed). The extraction is None while attempts > 0 when the
    earlier attempts failed before the PDF could be read.
    """
    raw = row["pending_json"]
    if not raw:
        return None, 0
    try:
        data = json.loads(raw)
        if (
            data["v"] != _PENDING_VERSION
            or data["size"] != row["size"]
            or not db.same_mtime(data["mtime_ns"], row["mtime_ns"])
        ):
            return None, 0
        attempts = int(data["attempts"])
        stored = data["extraction"]
        if stored is None:
            return None, attempts
        extraction = ExtractionResult(
            title=stored["title"],
            author=stored["author"],
            candidates=[
                DoiCandidate(doi=str(doi), page=int(page), labeled=bool(labeled))
                for doi, page, labeled in stored["candidates"]
            ],
            has_text_layer=bool(stored["has_text_layer"]),
            page_count=int(stored["page_count"]),
            page_texts=tuple(str(t) for t in stored["page_texts"]),
            title_guesses=tuple(str(t) for t in stored["title_guesses"]),
        )
    except (ValueError, KeyError, TypeError):
        return None, 0
    return extraction, attempts


def _save_pending(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    extraction: ExtractionResult | None,
    attempts: int,
) -> None:
    """Persist what a retry needs (see ``_load_pending``)."""
    stored = None
    if extraction is not None:
        stored = {
            "title": extraction.title,
            "author": extraction.author,
            "candidates": [[c.doi, c.page, c.labeled] for c in extraction.candidates],
            "has_text_layer": extraction.has_text_layer,
            "page_count": extraction.page_count,
            "page_texts": [t[:MAX_STORED_PAGE_CHARS] for t in extraction.page_texts],
            "title_guesses": list(extraction.title_guesses),
        }
    data = {
        "v": _PENDING_VERSION,
        "size": row["size"],
        "mtime_ns": row["mtime_ns"],
        "attempts": attempts,
        "extraction": stored,
    }
    with conn:
        db.update_file(conn, row["id"], pending_json=json.dumps(data, ensure_ascii=False))


def _store_review_item(
    conn: sqlite3.Connection,
    file_id: int,
    extraction: ExtractionResult | None,
    suggested_doi: str | None = None,
) -> None:
    """Create a ``needs_review`` item from whatever the PDF yielded."""
    fields: dict[str, Any] = {"status": "needs_review"}
    authors: list[tuple[str, str]] = []
    if extraction is not None:
        fields["title"] = extraction.title
        authors = parse_embedded_authors(extraction.author)
    if suggested_doi is not None:
        fields["suggested_doi"] = suggested_doi
    _store_item(conn, file_id, fields, authors)


def _record_failed_attempt(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    extraction: ExtractionResult | None,
    attempts: int,
    result: PipelineResult,
    reason: str,
) -> bool:
    """Count one more failed attempt for a file; True if that was the last one.

    Below ``MAX_ATTEMPTS`` the count (and the extraction, if any) is saved for
    the next run. At the limit the file gets a ``needs_review`` item (with the
    embedded title/author if the PDF was read) and is not retried again.
    """
    attempts += 1
    rel = row["rel_path"]
    if attempts < MAX_ATTEMPTS:
        _save_pending(conn, row, extraction, attempts)
        return False
    _store_review_item(conn, row["id"], extraction)
    result.needs_review.append(rel)
    result.errors.append(
        (rel, f"Gave up after {attempts} failed attempts, queued for manual review: {reason}")
    )
    return True


def _process_file(
    conn: sqlite3.Connection,
    root: Path,
    row: sqlite3.Row,
    lookup: DoiLookup,
    result: PipelineResult,
) -> bool | None:
    """Extract, look up and store one file; record the outcome in ``result``.

    Returns True if Crossref failed for this file, False if its lookups
    completed, None if no lookup was made (no candidates, unreadable PDF).
    """
    rel = row["rel_path"]
    path = db.from_rel_path(rel, root)

    # A retry reuses what an earlier run read (no re-read, no re-hydration).
    extraction, attempts = _load_pending(row)
    if extraction is None:
        try:
            extraction = extract_pdf(path)
        except ExtractError as exc:
            if not os.path.exists(path):  # vanished since the scan: try again later
                result.errors.append((rel, f"File disappeared before it was read: {exc}"))
                return None
            # Corrupt or encrypted: retrying cannot help, so queue it for the user.
            result.errors.append((rel, str(exc)))
            _store_review_item(conn, row["id"], None)
            result.needs_review.append(rel)
            return None
        _save_pending(conn, row, extraction, attempts)

    search = title_search_of(lookup)
    title_decision = TitleDecision(None, None)
    try:
        decision = decide_match(conn, extraction, lookup)
        if (
            decision.matched is None
            and not decision.verified
            and search is not None
            and extraction.title_guesses
        ):
            title_decision = decide_title_match(conn, extraction, search)
    except CrossrefError as exc:
        # An outage is not the file's fault: keep its attempts (the extraction
        # is already saved), or five offline runs would queue good files for review.
        if exc.transient or not _record_failed_attempt(
            conn, row, extraction, attempts, result, f"Crossref lookup failed: {exc}"
        ):
            result.lookup_failed.append(rel)
            result.errors.append((rel, f"Crossref lookup failed (will retry): {exc}"))
        return True

    if decision.matched is not None:
        meta, doi = decision.matched
        authors = [(a["family"], a.get("given", "")) for a in meta.get("authors") or []]
        _store_item(conn, row["id"], matched_fields(meta, doi), authors)
        result.matched.append(rel)
        return False
    if title_decision.matched is not None:
        meta, doi = title_decision.matched
        authors = [(a["family"], a.get("given", "")) for a in meta.get("authors") or []]
        _store_item(conn, row["id"], matched_fields(meta, doi), authors)
        result.matched.append(rel)
        return False
    # A DOI the PDF printed (and Crossref knows) beats a title-search guess.
    suggestion = decision.suggestion or title_decision.suggestion

    suggested_doi = None
    if suggestion is not None:
        meta, doi = suggestion
        suggested_doi = meta.get("doi") or doi
    _store_review_item(conn, row["id"], extraction, suggested_doi)
    result.needs_review.append(rel)
    return False if extraction.dois or title_decision.searches else None


def _cloud_only_now(conn: sqlite3.Connection, root: Path, row: sqlite3.Row) -> bool:
    """Re-read the file's attributes (a stat: opens and hydrates nothing).

    The DB flag was written by an earlier scan; the user may have freed the
    file's space since (the watcher can process a file long after its scan).
    A changed flag is written back. If the file cannot be stat'ed the stored
    flag is kept and extraction reports the problem.
    """
    try:
        st = os.lstat(db.from_rel_path(row["rel_path"], root))
    except OSError:
        return bool(row["cloud_only"])
    cloud_only = scan_module.is_cloud_only(scan_module.file_attributes(st))
    if cloud_only != bool(row["cloud_only"]):
        with conn:
            db.update_file(conn, row["id"], cloud_only=cloud_only)
    return cloud_only


def _count_unexpected_failure(
    conn: sqlite3.Connection, rel: str, result: PipelineResult, reason: str
) -> None:
    """Count an unexpected error (e.g. from the PDF library) against the file's attempts.

    Without a cap such a file would be re-read on every run. The file row is
    re-read because ``_process_file`` may have stored its extraction already.
    """
    try:
        fresh = db.get_file_by_path(conn, rel)
        if fresh is None or fresh["item_id"] is not None:
            return
        extraction, attempts = _load_pending(fresh)
        _record_failed_attempt(conn, fresh, extraction, attempts, result, reason)
    except sqlite3.Error as exc:  # the original error is already in ``result``
        result.errors.append((rel, f"Could not record the failed attempt: {exc}"))


def process_scanned_files(
    conn: sqlite3.Connection,
    root: str | Path,
    rel_paths: Iterable[str],
    lookup: DoiLookup,
    *,
    hydrate: bool = False,
    result: PipelineResult | None = None,
    on_file: Callable[[str], None] | None = None,
) -> PipelineResult:
    """Run extraction and lookup for already-recorded files without an item.

    ``rel_paths`` are relative to ``root``. The file row is re-read from the
    DB for each path, so a file listed twice (overlapping watched folders) is
    processed once.

    Circuit breaker: once ``CROSSREF_BREAKER_THRESHOLD`` files in a row have
    failed their Crossref lookup (the state lives in ``result``, so it spans
    the folders of one ``run_pipeline``), every remaining file that would
    need processing is deferred to the next run without being opened.
    """
    result = result if result is not None else PipelineResult()
    root_path = Path(root)
    for rel in rel_paths:
        row = db.get_file_by_path(conn, rel)
        if row is None:
            continue
        if row["item_id"] is not None:
            result.already_done += 1
            continue
        # Re-check right before reading: the stored flag can be stale. A file
        # whose extraction is already stored is not read again, so it needs no
        # hydration (only the network).
        if (
            not hydrate
            and _load_pending(row)[0] is None
            and _cloud_only_now(conn, root_path, row)
        ):
            if row["rel_path"] not in result.cloud_only_unprocessed:
                result.cloud_only_unprocessed.append(row["rel_path"])
            continue
        if result.crossref_unavailable:
            if row["rel_path"] not in result.deferred:
                result.deferred.append(row["rel_path"])
                result.lookup_failed.append(row["rel_path"])
            continue
        if on_file is not None:
            on_file(row["rel_path"])
        try:
            crossref_failed = _process_file(conn, root_path, row, lookup, result)
        except Exception as exc:  # one bad file must not stop the run
            reason = f"{type(exc).__name__}: {exc}"
            result.errors.append((row["rel_path"], reason))
            _count_unexpected_failure(conn, row["rel_path"], result, reason)
            continue
        if crossref_failed is True:
            result.crossref_failures_in_a_row += 1
        elif crossref_failed is False:
            result.crossref_failures_in_a_row = 0
    return result


def run_pipeline(
    conn: sqlite3.Connection,
    root: str | Path,
    folders: Iterable[str | Path],
    lookup: DoiLookup,
    *,
    hydrate: bool = False,
    on_file: Callable[[str], None] | None = None,
    recursive: bool = True,
) -> PipelineResult:
    """Scan each folder (absolute, or relative to ``root``) and process new files.

    ``recursive=False`` looks only at the files directly in each folder.

    ``hydrate=False`` (the default) never reads cloud-only files. A folder
    that cannot be scanned is recorded in ``errors`` and the rest still run.
    """
    result = PipelineResult()
    for folder in folders:
        try:
            scan = scan_folder(conn, root, folder, hydrate=hydrate, recursive=recursive)
        except (OSError, ValueError) as exc:
            result.errors.append((str(folder), f"Cannot scan folder: {exc}"))
            continue
        result.scans.append(scan)
        result.errors.extend(scan.errors)
        # cloud_only_skipped files also appear in added/changed/unchanged.
        seen = [*scan.added, *scan.changed, *scan.unchanged]
        process_scanned_files(
            conn, root, seen, lookup, hydrate=hydrate, result=result, on_file=on_file
        )
    return result


def format_summary(result: PipelineResult) -> str:
    """Short human-readable report of a run."""
    lines = [
        f"matched:        {len(result.matched)}",
        f"needs review:   {len(result.needs_review)}",
        f"already done:   {result.already_done}",
        f"lookup failed (will retry): {len(result.lookup_failed)}",
        f"cloud-only, left unprocessed: {len(result.cloud_only_unprocessed)}",
        f"errors:         {len(result.errors)}",
    ]
    if result.crossref_unavailable:
        lines.append(
            f"Crossref unavailable ({result.crossref_failures_in_a_row} failed lookups "
            f"in a row): {len(result.deferred)} file(s) deferred unread to the next run"
        )
    lines.extend(f"  cloud-only: {p}" for p in result.cloud_only_unprocessed)
    lines.extend(f"  error: {p}: {msg}" for p, msg in result.errors)
    return "\n".join(lines)
