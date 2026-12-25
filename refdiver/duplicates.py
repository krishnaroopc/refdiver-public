"""Duplicate detection, review and bulk removal (to the Recycle Bin).

Detection (``find_clusters``) reads only the database; it opens no file and
computes no hash (the hash tier compares hashes the scan already stored, so
cloud-only files are never hydrated). Five tiers, plus files that
belong to the same library item:

1. ``doi``: the same normalised DOI.
2. ``title_year``: the same normalised title and the same year (titles of
   fewer than ``MIN_TITLE_WORDS`` words / ``MIN_TITLE_CHARS`` characters,
   e.g. "Editorial", are not compared).
3. ``hash``: the same stored sha256 of the file content.
4. ``fuzzy``: ``difflib`` similarity of the normalised titles of at least
   ``FUZZY_THRESHOLD`` (conservative).
5. ``suggested_doi``: an item without a DOI whose *suggested* DOI is the DOI (or
   the suggestion) of another item. A second, not byte-identical copy of a paper
   is stored that way. Always ``low``: the suggestion is unconfirmed. Not used
   between supporting information and an article (it names its article's DOI).

Every link has a confidence. ``high``: identical bytes, the same DOI or the
same title and year. ``medium``: a fuzzy title match with the same year and
no conflicting DOI or first author. ``low``: everything weaker, and any match
where one side looks like supporting information (title or file name) and
the other does not, so an SI file and its main article are never paired with
more than low confidence (except by identical bytes). Files linked by any
tier form a cluster; the cluster's confidence is its weakest necessary link.

Supporting information often carries the same DOI (or the same file name
plus a `` (2)`` suffix) as its article, but is a different document. Any
link except identical bytes (hash tier) between two files whose sizes differ
by more than ``SIZE_RATIO_LIMIT`` times is therefore ``low`` confidence
("file sizes differ a lot").

Removal (the user keeps one file per cluster):
- ``plan_removal`` is the dry run: it validates the selection (the kept file
  and the files to remove must be members of the same current cluster, the
  kept file is never removed, a low-confidence cluster needs an explicit
  acknowledgement) and checks each file with a stat only.
- ``apply_removal`` sends each removed file to the Recycle Bin
  (``recycle.send_to_trash``; a path too long for the shell is shortened
  first), deletes its ``files`` row and marks its item ``duplicate`` once the
  item has no file left. Mode ``mark`` only marks the items ``duplicate`` and
  moves nothing. A recycled file is restored from the Recycle Bin by hand
  (then rescan); there is no undo for it.
- Hard rules, re-checked per file under the database write lock right before
  the file goes: the kept file must still be in the library and on disk with
  its recorded size and mtime (so the last copy is never recycled); the file
  itself must have its recorded size and mtime (otherwise: rescan first).
- Every op is logged in ``dup_batches`` / ``dup_ops`` (local database, never
  inside the OneDrive root) as ``pending`` before the disk changes and becomes
  ``done`` in the same transaction as the database change; that transaction
  holds the write lock across the recycle, as in ``rename``. A crash leaves at
  most one op ``pending``; ``recover_interrupted`` reconciles it with the
  disk (the file gone from its path: it was recycled). A batch records an
  owner and a heartbeat, so recovery started by another request or process
  leaves a batch that is still running alone (as ``rename``
  ). ``undo_batch`` undoes only ``mark`` batches
  (restores the item statuses).

Dismissal: ``dismiss_group`` / ``dismiss_cluster`` record that items are not
duplicates of each other (table ``dup_dismissed``, pairs of item ids). The
detection drops every link between a dismissed pair, so those files are no
longer reported together; ``undismiss_pair`` takes a pair back. Files without a
library item cannot be dismissed (there is nothing to key the choice on).
``list_dismissed`` lists the dismissed pairs and ``undismiss_pair`` takes
back one of them (the web UI's "Undismiss" button).

``add_duplicates_parser`` / ``cmd_duplicates`` are the ``duplicates`` CLI
command (list, ``--dismiss``, and ``--remove`` as a preview whose token
``--token`` must repeat to apply). ``recover_on_startup`` runs
``recover_interrupted`` safely when the server or watcher starts.

(Older versions moved removed files to a ``.refdiver-trash`` quarantine folder
with undo. That is gone; the scan still skips a folder of that name so leftover
files in it are not picked up.)
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
import re
import sqlite3
import sys
import unicodedata
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from refdiver import arxiv, db, recycle, rename, scan
from refdiver.crossref import normalize_doi
from refdiver.rename import ApplyResult

TIER_DOI = "doi"
TIER_TITLE_YEAR = "title_year"
TIER_HASH = "hash"
TIER_FUZZY = "fuzzy"
TIER_SAME_ITEM = "same_item"
TIER_SUGGESTED = "suggested_doi"
TIER_LABELS = {
    TIER_DOI: "same DOI",
    TIER_TITLE_YEAR: "same title and year",
    TIER_HASH: "identical file content",
    TIER_FUZZY: "similar title",
    TIER_SAME_ITEM: "same library item",
    TIER_SUGGESTED: "same suggested DOI",
}

HIGH, MEDIUM, LOW = "high", "medium", "low"
_LEVEL = {HIGH: 3, MEDIUM: 2, LOW: 1}
_BY_LEVEL = {v: k for k, v in _LEVEL.items()}

FUZZY_THRESHOLD = 0.93
# Two files linked by anything but identical bytes whose sizes differ by more
# than this factor are probably not the same document (an article and its
# supporting information share a DOI or a file name such as "paper (2).pdf").
SIZE_RATIO_LIMIT = 3.0
MIN_TITLE_WORDS = 3
MIN_TITLE_CHARS = 15
MIN_FUZZY_CHARS = 20
_PAIRWISE_LIMIT = 30  # larger groups are chained instead of linked pairwise
_BLOCK_POSTING_LIMIT = 150  # tokens in more titles than this do not block
_STOPWORDS = frozenset(
    "the and for with from into onto via using use of in on at to by an a its their this"
    " that are is be as or not new study".split()
)

_TAG_RE = re.compile(r"<[^>]+>")
_DOI_PREFIX_RE = re.compile(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", re.IGNORECASE)
_NON_WORD_RE = re.compile(r"[^\w]+")
_SI_TITLE_RE = re.compile(
    r"\b(?:supporting|supplementary|supplemental)\s+"
    r"(?:information|info|materials?|data|figures?|notes?|methods|text|tables?)\b"
    r"|\belectronic supplementary\b"
)
_SI_NAME_RE = re.compile(
    r"(?:^|[^a-z])(?:si|esi|supp|suppl|supplement|supplementary|supplemental|supporting"
    r"|suppinfo|moesm\d*|esm\d*)(?:[^a-z]|$)"
    r"|(?:^|[-_ ])s\d{1,2}$"
)

MODES = ("remove", "mark")

_NOW = "strftime('%Y-%m-%dT%H:%M:%SZ', 'now')"

DUP_SCHEMA_SQL = f"""
CREATE TABLE IF NOT EXISTS dup_batches (
    id              INTEGER PRIMARY KEY,
    kind            TEXT NOT NULL CHECK (kind IN ('remove', 'mark', 'undo')),
    -- Unused since files go to the Recycle Bin (was the quarantine folder).
    quarantine_dir  TEXT,
    undoes_batch_id INTEGER REFERENCES dup_batches(id),
    created_at      TEXT NOT NULL DEFAULT ({_NOW}),
    -- Who runs the batch ("<pid>:<random>") and when it last made progress;
    -- recover_interrupted leaves a running batch alone (as rename, S6).
    owner           TEXT,
    heartbeat_at    TEXT
);
CREATE TABLE IF NOT EXISTS dup_ops (
    id              INTEGER PRIMARY KEY,
    batch_id        INTEGER NOT NULL REFERENCES dup_batches(id) ON DELETE CASCADE,
    seq             INTEGER NOT NULL,
    -- move: library file -> Recycle Bin; restore: only in old batches (quarantine undo);
    -- mark/unmark: item status only.
    kind            TEXT NOT NULL CHECK (kind IN ('move', 'restore', 'mark', 'unmark')),
    -- No foreign keys: a moved file's row is deleted and restored on undo.
    file_id         INTEGER,
    item_id         INTEGER,
    keep_file_id    INTEGER,
    rel_path        TEXT,
    -- Unused since files go to the Recycle Bin (was the path inside the quarantine).
    quarantine_rel  TEXT,
    -- JSON copy of the files row (taken when logged, refreshed when moved).
    file_row        TEXT,
    status_before   TEXT,
    status_after    TEXT,
    -- JSON list of rename_ops ids whose file_id pointed at the moved file.
    relink_ops      TEXT,
    reverts_op_id   INTEGER REFERENCES dup_ops(id),
    state           TEXT NOT NULL DEFAULT 'pending'
                    CHECK (state IN ('pending', 'done', 'failed', 'undone')),
    error           TEXT,
    updated_at      TEXT NOT NULL DEFAULT ({_NOW}),
    UNIQUE (batch_id, seq)
);
CREATE INDEX IF NOT EXISTS dup_ops_state ON dup_ops(state);
"""


class DuplicateError(Exception):
    """A request that cannot be carried out; ``status`` is the HTTP status to show."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create the duplicate undo-log tables if missing, add later columns (idempotent)."""
    conn.executescript(DUP_SCHEMA_SQL)
    rename._add_owner_columns(conn, "dup_batches")


# --------------------------------------------------------------------------
# Normalisation
# --------------------------------------------------------------------------


def normalize_title(title: str | None) -> str:
    """Lower-case words of a title: markup, accents and punctuation removed."""
    if not title:
        return ""
    text = _TAG_RE.sub(" ", title)
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch)).casefold()
    return " ".join(_NON_WORD_RE.sub(" ", text).replace("_", " ").split())


def doi_key(doi: str | None) -> str | None:
    """Normalised DOI (lower case, no ``doi.org`` prefix), or None if blank."""
    if not doi or not doi.strip():
        return None
    try:
        return arxiv.canonical_doi(normalize_doi(doi))
    except ValueError:  # odd DOI: compare it as text all the same
        text = _DOI_PREFIX_RE.sub("", doi.strip()).strip().lower()
        return text or None


def title_comparable(norm: str) -> bool:
    """True if a normalised title is long enough to identify a paper."""
    return len(norm) >= MIN_TITLE_CHARS and len(norm.split()) >= MIN_TITLE_WORDS


def looks_like_si_title(norm_title: str) -> bool:
    """True if a normalised title names supporting/supplementary information."""
    return bool(_SI_TITLE_RE.search(norm_title))


def looks_like_si_name(rel_path: str) -> bool:
    """True if a file name looks like supporting information (``_si``, ``-s1``, ``ESM``)."""
    stem = os.path.splitext(rel_path.rsplit("/", 1)[-1])[0].casefold()
    return bool(_SI_NAME_RE.search(stem))


# --------------------------------------------------------------------------
# Detection
# --------------------------------------------------------------------------


@dataclass
class Member:
    """One library file in a cluster, with its item's metadata (if any)."""

    file_id: int
    rel_path: str
    size: int
    mtime_ns: int
    content_hash: str | None
    cloud_only: bool
    item_id: int | None
    title: str | None = None
    year: int | None = None
    doi: str | None = None
    suggested_doi: str | None = None
    journal: str | None = None
    status: str | None = None
    authors: list[str] = field(default_factory=list)
    si: bool = False


@dataclass
class Edge:
    """Why two files are thought to be the same paper."""

    a: int  # file ids
    b: int
    tier: str
    confidence: str
    reason: str


@dataclass
class Cluster:
    """Files that are probably copies of one paper.

    ``confidence`` is the weakest link needed to hold the whole cluster
    together; ``confidence_between`` gives it for two members (an SI file
    linked by a low-confidence match does not lower the confidence between
    two identical copies of the main article).
    """

    cid: str
    members: list[Member]
    edges: list[Edge]
    confidence: str
    suggested_keep: int
    # level (3 high, 2 medium) -> file id -> component root at that level
    roots: dict[int, dict[int, int]] = field(default_factory=dict, repr=False)

    def confidence_between(self, a: int, b: int) -> str:
        """Confidence that files ``a`` and ``b`` (members) are the same paper."""
        for level in (3, 2):
            roots = self.roots.get(level, {})
            if a in roots and roots.get(a) == roots.get(b):
                return _BY_LEVEL[level]
        return LOW

    def match_to_keep(self, file_id: int) -> str:
        """Confidence between a member and the suggested file to keep."""
        return self.confidence_between(self.suggested_keep, file_id)

    @property
    def tiers(self) -> list[str]:
        return sorted({e.tier for e in self.edges})

    @property
    def file_ids(self) -> list[int]:
        return [m.file_id for m in self.members]

    def member(self, file_id: int) -> Member | None:
        return next((m for m in self.members if m.file_id == file_id), None)


def cluster_id(file_ids: Iterable[int]) -> str:
    """Stable id of a cluster from its member file ids."""
    text = ",".join(str(i) for i in sorted(file_ids))
    return hashlib.sha1(text.encode("ascii")).hexdigest()[:12]


def _load_members(conn: sqlite3.Connection) -> list[Member]:
    rows = conn.execute(
        "SELECT f.id, f.rel_path, f.size, f.mtime_ns, f.content_hash, f.cloud_only, "
        "f.item_id, i.title, i.year, i.doi, i.suggested_doi, i.journal, i.status "
        "FROM files f LEFT JOIN items i ON i.id = f.item_id ORDER BY f.id"
    ).fetchall()
    return [
        Member(
            file_id=r["id"], rel_path=r["rel_path"], size=r["size"], mtime_ns=r["mtime_ns"],
            content_hash=r["content_hash"], cloud_only=bool(r["cloud_only"]),
            item_id=r["item_id"], title=r["title"], year=r["year"], doi=r["doi"],
            suggested_doi=r["suggested_doi"], journal=r["journal"], status=r["status"],
        )
        for r in rows
    ]


@dataclass
class _Record:
    """One library item (or a file without one) for the item-level tiers."""

    rep: int  # file id standing for the item
    item_id: int
    title: str
    year: int | None
    doi: str | None
    si: bool
    first_author: str | None
    suggested_doi: str | None = None  # only for an item without a DOI


def _first_author(conn: sqlite3.Connection, item_id: int) -> str | None:
    row = conn.execute(
        "SELECT a.family FROM item_authors ia JOIN authors a ON a.id = ia.author_id "
        "WHERE ia.item_id = ? ORDER BY ia.position LIMIT 1",
        (item_id,),
    ).fetchone()
    return normalize_title(row[0]) or None if row else None


def _si_mismatch(a: _Record, b: _Record) -> bool:
    return a.si != b.si


def _pairs(group: list[Any]) -> Iterable[tuple[Any, Any]]:
    if len(group) <= _PAIRWISE_LIMIT:
        for i in range(len(group)):
            for j in range(i + 1, len(group)):
                yield group[i], group[j]
    else:
        yield from zip(group, group[1:])


def _item_edges(records: list[_Record]) -> list[Edge]:
    edges: list[Edge] = []
    si_note = "one looks like supporting information"

    by_doi: dict[str, list[_Record]] = defaultdict(list)
    for r in records:
        if r.doi:
            by_doi[r.doi].append(r)
    for doi, group in by_doi.items():
        for a, b in _pairs(group):
            if _si_mismatch(a, b):
                edges.append(Edge(a.rep, b.rep, TIER_DOI, LOW, f"same DOI {doi}, but {si_note}"))
            else:
                edges.append(Edge(a.rep, b.rep, TIER_DOI, HIGH, f"same DOI {doi}"))

    by_suggestion: dict[str, list[_Record]] = defaultdict(list)
    for r in records:
        if r.suggested_doi:
            by_suggestion[r.suggested_doi].append(r)
    for doi, group in by_suggestion.items():
        for a, b in _pairs(by_doi.get(doi, []) + group):
            if (a.doi and b.doi) or _si_mismatch(a, b):
                continue  # linked by DOI above / an SI file names its article's DOI
            edges.append(Edge(a.rep, b.rep, TIER_SUGGESTED, LOW,
                              f"same DOI {doi}, but only suggested, not confirmed"))

    by_title: dict[tuple[str, int], list[_Record]] = defaultdict(list)
    for r in records:
        if r.year is not None and title_comparable(r.title):
            by_title[(r.title, r.year)].append(r)
    for (_title, year), group in by_title.items():
        for a, b in _pairs(group):
            if a.doi and b.doi and a.doi == b.doi:
                continue  # already linked by DOI
            reason = f"same title and year ({year})"
            if a.doi and b.doi:
                edges.append(Edge(a.rep, b.rep, TIER_TITLE_YEAR, LOW,
                                  f"{reason}, but different DOIs"))
            elif _si_mismatch(a, b):
                edges.append(Edge(a.rep, b.rep, TIER_TITLE_YEAR, LOW, f"{reason}, but {si_note}"))
            else:
                edges.append(Edge(a.rep, b.rep, TIER_TITLE_YEAR, HIGH, reason))

    edges.extend(_fuzzy_edges(records))
    return edges


def _fuzzy_edges(records: list[_Record], threshold: float = FUZZY_THRESHOLD) -> list[Edge]:
    """Similar-title links, found with a token index (no all-pairs comparison)."""
    usable = [r for r in records if len(r.title) >= MIN_FUZZY_CHARS and title_comparable(r.title)]
    tokens = [
        {t for t in r.title.split() if len(t) >= 3 and t not in _STOPWORDS} for r in usable
    ]
    postings: dict[str, list[int]] = defaultdict(list)
    for idx, toks in enumerate(tokens):
        for t in toks:
            postings[t].append(idx)
    shared: dict[tuple[int, int], int] = defaultdict(int)
    for ids in postings.values():
        if len(ids) < 2 or len(ids) > _BLOCK_POSTING_LIMIT:
            continue
        for i in range(len(ids)):
            for j in range(i + 1, len(ids)):
                shared[(ids[i], ids[j])] += 1

    edges = []
    for (i, j), count in shared.items():
        a, b = usable[i], usable[j]
        if count * 2 < min(len(tokens[i]), len(tokens[j])):
            continue
        if a.title == b.title and a.year is not None and a.year == b.year:
            continue  # exact title and year: the title_year tier
        if a.doi and b.doi and a.doi == b.doi:
            continue  # the DOI tier
        matcher = difflib.SequenceMatcher(None, a.title, b.title, autojunk=False)
        if matcher.real_quick_ratio() < threshold or matcher.quick_ratio() < threshold:
            continue
        ratio = matcher.ratio()
        if ratio < threshold:
            continue
        doubts = []
        if a.year is None or b.year is None:
            doubts.append("year unknown")
        elif a.year != b.year:
            doubts.append(f"years differ ({a.year}, {b.year})")
        if a.doi and b.doi:
            doubts.append("different DOIs")
        if a.first_author and b.first_author and a.first_author != b.first_author:
            doubts.append("first authors differ")
        if _si_mismatch(a, b):
            doubts.append("one looks like supporting information")
        reason = f"similar title ({ratio:.0%})"
        if doubts:
            edges.append(Edge(a.rep, b.rep, TIER_FUZZY, LOW, f"{reason}, but {', '.join(doubts)}"))
        else:
            edges.append(Edge(a.rep, b.rep, TIER_FUZZY, MEDIUM, reason))
    return edges


class _UnionFind:
    def __init__(self) -> None:
        self.parent: dict[int, int] = {}

    def find(self, x: int) -> int:
        self.parent.setdefault(x, x)
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[max(ra, rb)] = min(ra, rb)


def _keep_rank(m: Member) -> tuple:
    """Sort key: the file most worth keeping first."""
    return (
        m.item_id is None,
        m.status == "duplicate",
        m.si,
        m.status != "matched",
        m.cloud_only,
        m.content_hash is None,
        m.file_id,
    )


def _dismissed_pairs(conn: sqlite3.Connection) -> set[tuple[int, int]]:
    """Pairs ``(item_a, item_b)`` (a < b) the user said are not duplicates."""
    try:
        return {(r[0], r[1]) for r in conn.execute("SELECT item_a, item_b FROM dup_dismissed")}
    except sqlite3.OperationalError as exc:  # a database from before schema version 7
        if "no such table" in str(exc):
            return set()
        raise


def _is_dismissed(
    by_id: Mapping[int, Member], a: int, b: int, dismissed: set[tuple[int, int]]
) -> bool:
    ia, ib = by_id[a].item_id, by_id[b].item_id
    if ia is None or ib is None or ia == ib:
        return False
    return (min(ia, ib), max(ia, ib)) in dismissed


def _size_note(a: Member, b: Member) -> str | None:
    """"file sizes differ a lot (...)" if the two sizes are far apart, else None."""
    small, large = sorted((a.size, b.size))
    if large <= 0 or (small > 0 and large / small <= SIZE_RATIO_LIMIT):
        return None
    return f"file sizes differ a lot ({_human_size(a.size)} vs {_human_size(b.size)})"


def _human_size(n: int) -> str:
    value = float(n)
    for unit in ("B", "KB", "MB"):
        if value < 1024 or unit == "MB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{n} B"


def _downgrade_by_size(edges: list[Edge], by_id: Mapping[int, Member]) -> list[Edge]:
    """Edges other than identical content between files of very different size become low."""
    out = []
    for e in edges:
        if e.tier != TIER_HASH and e.confidence != LOW:
            note = _size_note(by_id[e.a], by_id[e.b])
            if note is not None:
                e = Edge(e.a, e.b, e.tier, LOW, f"{e.reason}, but {note}")
        out.append(e)
    return out


def find_clusters(conn: sqlite3.Connection) -> list[Cluster]:
    """All duplicate clusters, highest confidence first. Reads the database only.

    Links between items the user dismissed (``dismiss_group``) are ignored.
    """
    members = _load_members(conn)
    by_id = {m.file_id: m for m in members}
    by_item: dict[int, list[Member]] = defaultdict(list)
    for m in members:
        m.si = looks_like_si_name(m.rel_path) or looks_like_si_title(normalize_title(m.title))
        if m.item_id is not None:
            by_item[m.item_id].append(m)

    edges: list[Edge] = []
    records = []
    authors_cache: dict[int, str | None] = {}
    for item_id, files in by_item.items():
        rep = files[0]
        for other in files[1:]:
            edges.append(Edge(rep.file_id, other.file_id, TIER_SAME_ITEM, HIGH,
                              "files of the same library item"))
        if item_id not in authors_cache:
            authors_cache[item_id] = _first_author(conn, item_id)
        records.append(_Record(
            rep=rep.file_id, item_id=item_id, title=normalize_title(rep.title), year=rep.year,
            doi=doi_key(rep.doi), si=any(f.si for f in files),
            first_author=authors_cache[item_id],
            suggested_doi=None if doi_key(rep.doi) else doi_key(rep.suggested_doi),
        ))
    edges.extend(_item_edges(records))

    by_hash: dict[str, list[Member]] = defaultdict(list)
    for m in members:
        if m.content_hash:
            by_hash[m.content_hash].append(m)
    for digest, group in by_hash.items():
        for a, b in _pairs(group):
            if a.item_id is not None and a.item_id == b.item_id:
                continue
            edges.append(Edge(a.file_id, b.file_id, TIER_HASH, HIGH,
                              f"identical content (sha256 {digest[:12]})"))

    edges = _downgrade_by_size(edges, by_id)

    dismissed = _dismissed_pairs(conn)
    if dismissed:
        edges = [e for e in edges if not _is_dismissed(by_id, e.a, e.b, dismissed)]

    level_sets = {}
    for level in (3, 2, 1):
        uf = _UnionFind()
        for e in edges:
            if _LEVEL[e.confidence] >= level:
                uf.union(e.a, e.b)
        level_sets[level] = uf
    final = level_sets[1]
    groups: dict[int, list[int]] = defaultdict(list)
    for fid in {e.a for e in edges} | {e.b for e in edges}:
        groups[final.find(fid)].append(fid)

    clusters = []
    for root, fids in groups.items():
        fids.sort()
        confidence = LOW
        for level in (3, 2):
            uf = level_sets[level]
            if len({uf.find(f) for f in fids}) == 1:
                confidence = _BY_LEVEL[level]
                break
        cluster_members = [by_id[f] for f in fids]
        for m in cluster_members:
            if m.item_id is not None:
                m.authors = [
                    a["family"] for a in db.get_item_authors(conn, m.item_id)
                ]
        fid_set = set(fids)
        cluster_edges = [e for e in edges if e.a in fid_set]
        clusters.append(Cluster(
            cid=cluster_id(fids),
            members=cluster_members,
            edges=cluster_edges,
            confidence=confidence,
            suggested_keep=min(cluster_members, key=_keep_rank).file_id,
            roots={lv: {f: level_sets[lv].find(f) for f in fids} for lv in (3, 2)},
        ))
    clusters.sort(key=lambda c: (-_LEVEL[c.confidence], c.members[0].file_id))
    return clusters


# --------------------------------------------------------------------------
# "Not a duplicate"
# --------------------------------------------------------------------------


def _item_pairs(conn: sqlite3.Connection, file_ids: Iterable[int]) -> list[tuple[int, int]]:
    """All ``(a, b)`` (a < b) pairs of the distinct items of the given files."""
    ids = sorted(set(file_ids))
    if not ids:
        return []
    marks = ",".join("?" for _ in ids)
    rows = conn.execute(
        f"SELECT DISTINCT item_id FROM files WHERE id IN ({marks}) AND item_id IS NOT NULL "
        "ORDER BY item_id",
        ids,
    ).fetchall()
    items = [r[0] for r in rows]
    return [(items[i], items[j]) for i in range(len(items)) for j in range(i + 1, len(items))]


def dismiss_group(conn: sqlite3.Connection, file_ids: Iterable[int]) -> int:
    """Record that the items of ``file_ids`` are not duplicates of each other.

    Every pair of distinct items among the files is dismissed (two files are
    a group of two). Returns the number of newly dismissed pairs (0 if all
    were dismissed already). Changes only ``dup_dismissed``; no file is
    touched. Raises DuplicateError if the files belong to fewer than two
    library items (files without an item cannot be dismissed).
    """
    pairs = _item_pairs(conn, file_ids)
    if not pairs:
        raise DuplicateError("Need files of at least two different library items to dismiss")
    with conn:
        before = conn.total_changes
        conn.executemany(
            "INSERT OR IGNORE INTO dup_dismissed(item_a, item_b) VALUES (?, ?)", pairs
        )
        return conn.total_changes - before


def undismiss_group(conn: sqlite3.Connection, file_ids: Iterable[int]) -> int:
    """Take back ``dismiss_group`` for the same files; returns the pairs removed."""
    pairs = _item_pairs(conn, file_ids)
    with conn:
        before = conn.total_changes
        conn.executemany("DELETE FROM dup_dismissed WHERE item_a = ? AND item_b = ?", pairs)
        return conn.total_changes - before


def _item_summary(conn: sqlite3.Connection, item_id: int) -> dict[str, Any]:
    item = conn.execute(
        "SELECT title, year, doi, status FROM items WHERE id = ?", (item_id,)
    ).fetchone()
    files = conn.execute(
        "SELECT id, rel_path FROM files WHERE item_id = ? ORDER BY id", (item_id,)
    ).fetchall()
    return {
        "id": item_id,
        "title": item["title"] if item else None,
        "year": item["year"] if item else None,
        "doi": item["doi"] if item else None,
        "status": item["status"] if item else None,
        "file_ids": [r["id"] for r in files],
        "rel_paths": [r["rel_path"] for r in files],
    }


def list_dismissed(conn: sqlite3.Connection, limit: int | None = None) -> list[dict[str, Any]]:
    """Dismissed pairs, newest first: ``{"a", "b", "created_at"}``, ``a``/``b`` item summaries.

    Each item summary has ``id``, ``title``, ``year``, ``doi``, ``status``,
    ``file_ids`` and ``rel_paths`` (its library files). Reads the database
    only. Empty for a database from before schema version 7.
    """
    sql = (
        "SELECT item_a, item_b, created_at FROM dup_dismissed "
        "ORDER BY created_at DESC, item_a, item_b"
    )
    params: tuple[int, ...] = ()
    if limit is not None:
        sql += " LIMIT ?"
        params = (limit,)
    try:
        rows = conn.execute(sql, params).fetchall()
    except sqlite3.OperationalError as exc:  # a database from before schema version 7
        if "no such table" in str(exc):
            return []
        raise
    cache: dict[int, dict[str, Any]] = {}

    def summary(item_id: int) -> dict[str, Any]:
        if item_id not in cache:
            cache[item_id] = _item_summary(conn, item_id)
        return cache[item_id]

    return [
        {"a": summary(r["item_a"]), "b": summary(r["item_b"]), "created_at": r["created_at"]}
        for r in rows
    ]


def count_dismissed(conn: sqlite3.Connection) -> int:
    """Number of dismissed pairs (0 for a database from before schema version 7)."""
    try:
        return conn.execute("SELECT count(*) FROM dup_dismissed").fetchone()[0]
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            return 0
        raise


def undismiss_pair(conn: sqlite3.Connection, item_a: int, item_b: int) -> int:
    """Take back the dismissal of one pair of items (``undismiss_group`` on their files).

    Returns the pairs removed (1). Raises DuplicateError 409 if the pair is
    not dismissed (any more), or if an item of it has no library file left
    (``undismiss_group`` works on files; such a pair has no effect on the
    duplicate list until the item has a file again). Changes only
    ``dup_dismissed``; no file is touched.
    """
    a, b = min(item_a, item_b), max(item_a, item_b)
    found = conn.execute(
        "SELECT 1 FROM dup_dismissed WHERE item_a = ? AND item_b = ?", (a, b)
    ).fetchone()
    if a == b or found is None:
        raise DuplicateError(
            "Those items are not marked as 'not duplicates' (any more). Reload the page.", 409
        )
    files_a = _item_summary(conn, a)["file_ids"]
    files_b = _item_summary(conn, b)["file_ids"]
    if not files_a or not files_b:
        raise DuplicateError(
            "An item of that pair has no file in the library, so it cannot be listed as a "
            "duplicate anyway; nothing changed.", 409
        )
    return undismiss_group(conn, [files_a[0], files_b[0]])


def dismiss_cluster(conn: sqlite3.Connection, cid: str) -> int:
    """Dismiss every pair in the current cluster ``cid``; returns the new pairs.

    Raises DuplicateError 409 if no current cluster has that id (it changed
    since it was shown, or was dismissed already).
    """
    cluster = next((c for c in find_clusters(conn) if c.cid == cid), None)
    if cluster is None:
        raise DuplicateError(
            "That duplicate group changed or is gone. Reload the list and try again.", 409
        )
    return dismiss_group(conn, cluster.file_ids)


def _cloud_now(path: Path) -> bool:
    """Cloud-only per the file's attributes (a stat; nothing is opened)."""
    try:
        return scan.is_cloud_only(scan.file_attributes(os.lstat(path)))
    except OSError:
        return False


# --------------------------------------------------------------------------
# Dry run
# --------------------------------------------------------------------------


@dataclass
class Selection:
    """The user's choice for one cluster: keep one file, remove (or mark) others."""

    keep_file_id: int
    remove_file_ids: list[int]
    low_ok: bool = False
    cid: str | None = None  # cluster id the page showed (None: not checked)


@dataclass
class RemovalEntry:
    """One file selected for removal (mode ``remove``) or one item to mark."""

    cid: str
    confidence: str
    file_id: int
    item_id: int | None
    rel_path: str
    keep_file_id: int
    keep_rel_path: str
    action: str  # "trash" (to the Recycle Bin), "mark" or "skip"
    reason: str = ""
    marks_item: bool = False  # the item will be marked duplicate
    cloud_only: bool = False


@dataclass
class RemovalPlan:
    """Result of a dry run. Nothing has been changed."""

    mode: str
    entries: list[RemovalEntry] = field(default_factory=list)

    @property
    def actions(self) -> list[RemovalEntry]:
        return [e for e in self.entries if e.action in ("trash", "mark")]

    @property
    def skipped(self) -> list[RemovalEntry]:
        return [e for e in self.entries if e.action == "skip"]

    @property
    def token(self) -> str:
        """Fingerprint of the plan; the web UI applies only an unchanged plan.

        It does not depend on the order of the entries: the page sends its form
        back in a different field order than the browser first posted it, so the
        apply step lists the same entries in another order than the preview did.
        """
        rows = sorted(
            json.dumps(
                [e.cid, e.file_id, e.item_id, e.rel_path, e.keep_file_id, e.action, e.marks_item]
            )
            for e in self.entries
        )
        data = json.dumps([self.mode, rows])
        return hashlib.sha256(data.encode("utf-8")).hexdigest()[:32]


def parse_selection(form: Mapping[str, list[str]]) -> tuple[list[Selection], list[int]]:
    """``(selections, remove ids)`` from form fields ``keep_<cid>``, ``remove``, ``low_ok``.

    ``form`` maps a field name to all its values. A cluster without a
    ``keep_`` field is not selected. The ``remove`` ids are assigned to their
    clusters by ``plan_removal``. Raises DuplicateError on non-numeric ids.
    """
    def ints(values: Iterable[str]) -> list[int]:
        try:
            return [int(v) for v in values if str(v).strip()]
        except ValueError as exc:
            raise DuplicateError(f"Bad file id: {exc}") from exc

    low_ok = set(form.get("low_ok", []))
    selections = []
    for name, values in form.items():
        if not name.startswith("keep_"):
            continue
        cid = name[len("keep_"):]
        keep = ints(values[-1:])
        if keep:
            selections.append(Selection(keep[0], [], cid in low_ok, cid))
    return selections, ints(form.get("remove", []))


def plan_removal(
    conn: sqlite3.Connection,
    root: str | Path,
    selections: list[Selection],
    *,
    removes: Iterable[int] = (),
    mode: str = "remove",
) -> RemovalPlan:
    """Dry run: check a selection and work out what would happen. Changes nothing.

    Each selection keeps one file of a current cluster and sends to the
    Recycle Bin (mode ``remove``) or marks the items of (mode ``mark``) other members of the
    same cluster. ``removes`` are further file ids to remove, each added to
    the selection of its cluster (form input, see ``parse_selection``); the
    kept file's own id there is ignored.

    Raises DuplicateError (400) if the kept file or a file to remove is not
    in a current cluster or not in the same one, if the kept file is also to
    be removed, if a file is selected twice, if a removed file's cluster has
    no kept file, or if a low-confidence cluster is not acknowledged
    (``low_ok``); 409 if a cluster changed since the page showed it.
    Files that fail a disk check are listed as skipped with the reason.
    """
    if mode not in MODES:
        raise DuplicateError(f"Unknown mode {mode!r}")
    root_path = Path(root)
    clusters = find_clusters(conn)
    cluster_of = {fid: c for c in clusters for fid in c.file_ids}

    changed = DuplicateError(
        "The duplicate list changed since the page was shown. Reload and choose again.", 409
    )
    loose = list(removes)
    chosen: dict[str, Selection] = {}
    # A form sends a keep choice for every cluster on the page; one whose
    # cluster changed (or vanished) only matters if files of it are selected.
    stale_clusters: set[str] = set()
    vanished = False
    for sel in selections:
        cluster = cluster_of.get(sel.keep_file_id)
        if cluster is None or (sel.cid is not None and sel.cid != cluster.cid):
            if sel.remove_file_ids:
                if cluster is None:
                    raise DuplicateError(
                        f"File {sel.keep_file_id} is not in any duplicate cluster")
                raise changed
            if cluster is None:
                vanished = True
            else:
                stale_clusters.add(cluster.cid)
            continue
        if cluster.cid in chosen:
            raise DuplicateError("A cluster was selected twice")
        chosen[cluster.cid] = Selection(
            sel.keep_file_id, list(sel.remove_file_ids), sel.low_ok, cluster.cid
        )
    for fid in loose:
        cluster = cluster_of.get(fid)
        if cluster is None:
            if vanished or stale_clusters:
                raise changed
            raise DuplicateError(f"File {fid} is not in any duplicate cluster")
        if cluster.cid not in chosen:
            if cluster.cid in stale_clusters or vanished:
                raise changed
            raise DuplicateError(
                f"Choose which copy to keep for the cluster of {cluster.member(fid).rel_path}"
            )
        sel = chosen[cluster.cid]
        if fid != sel.keep_file_id:  # the kept file's own box is ignored
            if fid in sel.remove_file_ids:
                raise DuplicateError(f"File {fid} was selected twice")
            sel.remove_file_ids.append(fid)

    seen: set[int] = set()
    plan = RemovalPlan(mode=mode)
    marked_items: set[int] = set()
    for cid, sel in chosen.items():
        cluster = next(c for c in clusters if c.cid == cid)
        keep = cluster.member(sel.keep_file_id)
        removes = sel.remove_file_ids
        if not removes:
            continue
        for fid in removes:
            if fid == sel.keep_file_id:
                raise DuplicateError("The file to keep cannot also be removed")
            if cluster.member(fid) is None:
                raise DuplicateError(
                    f"File {fid} is not in the same cluster as the file to keep"
                )
            if fid in seen:
                raise DuplicateError(f"File {fid} was selected twice")
            seen.add(fid)
        for fid in removes:
            if cluster.confidence_between(keep.file_id, fid) == LOW and not sel.low_ok:
                raise DuplicateError(
                    f"{cluster.member(fid).rel_path} is only a low-confidence match for "
                    f"{keep.rel_path}; tick 'these are the same paper' to act on it"
                )
        keep_problem = _keep_problem(conn, root_path, keep.file_id) if mode == "remove" else None
        removed_set = set(removes)
        for fid in removes:
            m = cluster.member(fid)
            entry = RemovalEntry(
                cid=cid, confidence=cluster.confidence_between(keep.file_id, fid), file_id=fid, item_id=m.item_id,
                rel_path=m.rel_path, keep_file_id=keep.file_id, keep_rel_path=keep.rel_path,
                action="skip", cloud_only=m.cloud_only,
            )
            plan.entries.append(entry)
            if mode == "mark":
                _plan_mark(entry, m, keep, marked_items)
            else:
                _plan_trash(conn, root_path, entry, m, keep, keep_problem, removed_set)
    return plan


def _plan_mark(entry: RemovalEntry, m: Member, keep: Member, marked: set[int]) -> None:
    if m.item_id is None:
        entry.reason = "file has no library item"
    elif m.item_id == keep.item_id:
        entry.reason = "same item as the kept file"
    elif m.item_id in marked:
        entry.reason = "item already in this plan"
    elif m.status == "duplicate":
        entry.reason = "item is already marked duplicate"
    else:
        marked.add(m.item_id)
        entry.action = "mark"
        entry.marks_item = True


def _keep_problem(conn: sqlite3.Connection, root: Path, keep_id: int) -> str | None:
    """Why the kept file cannot be relied on as the remaining copy, or None."""
    row = conn.execute(
        "SELECT rel_path, size, mtime_ns FROM files WHERE id = ?", (keep_id,)
    ).fetchone()
    if row is None:
        return "the kept file is no longer in the library"
    why = rename._same_file(row, db.from_rel_path(row["rel_path"], root))
    if why is not None:
        return f"the kept file {row['rel_path']} {why}; nothing removed from this cluster"
    return None


def _plan_trash(
    conn: sqlite3.Connection,
    root: Path,
    entry: RemovalEntry,
    m: Member,
    keep: Member,
    keep_problem: str | None,
    removed: set[int],
) -> None:
    if keep_problem is not None:
        entry.reason = keep_problem
        return
    src = Path(recycle.long_path(db.from_rel_path(m.rel_path, root)))
    row = {"size": m.size, "mtime_ns": m.mtime_ns}
    why = rename._same_file(row, src)
    if why is not None:
        entry.reason = f"file {why}"
        return
    entry.cloud_only = m.cloud_only or _cloud_now(src)
    entry.action = "trash"
    if m.item_id is not None and m.item_id != keep.item_id:
        others = conn.execute(
            "SELECT id FROM files WHERE item_id = ?", (m.item_id,)
        ).fetchall()
        entry.marks_item = all(r[0] in removed for r in others)


# --------------------------------------------------------------------------
# Apply, recover, undo
# --------------------------------------------------------------------------


class _Listings(rename._Listings):
    """Per-batch directory listings that also follow files leaving a folder."""

    def removed(self, rel: str) -> None:
        d, n = rename._split_rel(rel)
        index = self._index(d)
        if index is not None:
            index.get(rename._name_key(n), set()).discard(n)


def _set_state(conn: sqlite3.Connection, op_id: int, state: str, error: str | None = None) -> None:
    conn.execute(
        f"UPDATE dup_ops SET state = ?, error = ?, updated_at = {_NOW} WHERE id = ?",
        (state, error, op_id),
    )


def _file_row(conn: sqlite3.Connection, file_id: int) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM files WHERE id = ?", (file_id,)).fetchone()
    return dict(row) if row is not None else None


def _rename_ops_for(conn: sqlite3.Connection, file_id: int) -> list[int]:
    try:
        return [r[0] for r in conn.execute(
            "SELECT id FROM rename_ops WHERE file_id = ?", (file_id,))]
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            return []
        raise


def _finish_move(conn: sqlite3.Connection, op: sqlite3.Row) -> None:
    """Record a completed removal: delete the files row, mark the item, op done."""
    row = _file_row(conn, op["file_id"])
    snapshot = row if row is not None else json.loads(op["file_row"])
    relink = _rename_ops_for(conn, op["file_id"])
    conn.execute("DELETE FROM files WHERE id = ?", (op["file_id"],))
    before = after = None
    item_id = snapshot.get("item_id")
    if item_id is not None:
        left = conn.execute(
            "SELECT count(*) FROM files WHERE item_id = ?", (item_id,)
        ).fetchone()[0]
        item = conn.execute("SELECT status FROM items WHERE id = ?", (item_id,)).fetchone()
        if left == 0 and item is not None:
            before, after = item["status"], "duplicate"
            if before != after:
                db.update_item(conn, item_id, status=after)
    conn.execute(
        f"UPDATE dup_ops SET file_row = ?, relink_ops = ?, status_before = ?, "
        f"status_after = ?, item_id = ?, state = 'done', error = NULL, updated_at = {_NOW} "
        "WHERE id = ?",
        (json.dumps(snapshot), json.dumps(relink), before, after, item_id, op["id"]),
    )


def _move_precheck(
    conn: sqlite3.Connection, root: Path, op: sqlite3.Row, listings: _Listings
) -> str | None:
    """Why the file must not be recycled now, or None. A stat and a listing only."""
    planned = json.loads(op["file_row"])
    row = _file_row(conn, op["file_id"])
    if row is None:
        return "file is no longer in the library"
    if row["rel_path"] != op["rel_path"]:
        return f"library path changed to {row['rel_path']}"
    if row["size"] != planned["size"] or not db.same_mtime(planned["mtime_ns"], row["mtime_ns"]):
        return "library record changed since the preview (preview again)"
    keep = _file_row(conn, op["keep_file_id"])
    if keep is None:
        return "the kept file is no longer in the library; not removing the other copy"
    why = rename._same_file(
        keep, Path(recycle.long_path(db.from_rel_path(keep["rel_path"], root))))
    if why is not None:
        return f"the kept file {keep['rel_path']} {why}; not removing the other copy"
    if not listings.exact(op["rel_path"]):
        return "file not found on disk"
    src = Path(recycle.long_path(db.from_rel_path(op["rel_path"], root)))
    why = rename._same_file(row, src)
    if why is not None:
        return f"file {why}"
    return None


def _mark_precheck(conn: sqlite3.Connection, op: sqlite3.Row) -> str | None:
    item = conn.execute("SELECT status FROM items WHERE id = ?", (op["item_id"],)).fetchone()
    if item is None:
        return "item is no longer in the library"
    if op["kind"] == "mark":
        if _file_row(conn, op["keep_file_id"]) is None:
            return "the kept file is no longer in the library"
        if item["status"] == "duplicate":
            return "item is already marked duplicate"
    else:
        reverted = conn.execute(
            "SELECT state FROM dup_ops WHERE id = ?", (op["reverts_op_id"],)
        ).fetchone()
        if reverted is None or reverted["state"] != "done":
            return "already undone"
        if item["status"] != op["status_after"]:
            return f"item status changed since (now {item['status']}); left as is"
    return None


def _finish_mark(conn: sqlite3.Connection, op: sqlite3.Row) -> None:
    if op["kind"] == "mark":
        before = conn.execute(
            "SELECT status FROM items WHERE id = ?", (op["item_id"],)
        ).fetchone()["status"]
        db.update_item(conn, op["item_id"], status="duplicate")
        conn.execute(
            f"UPDATE dup_ops SET status_before = ?, status_after = 'duplicate', "
            f"state = 'done', error = NULL, updated_at = {_NOW} WHERE id = ?",
            (before, op["id"]),
        )
    else:
        db.update_item(conn, op["item_id"], status=op["status_before"])
        _set_state(conn, op["id"], "done")
        _set_state(conn, op["reverts_op_id"], "undone")


def _run_op(
    conn: sqlite3.Connection, root: Path, op_id: int, listings: _Listings
) -> tuple[sqlite3.Row, str | None]:
    """Check, carry out and record one op under the write lock; returns (op, error).

    The lock (``BEGIN IMMEDIATE``) is held from the pre-check until the op is
    recorded, so a concurrent scan cannot see the disk and the library
    disagree, and a concurrent ``recover_interrupted`` cannot handle this op
    halfway: the op is re-read under the lock and skipped if no longer
    ``pending``. Any unexpected exception rolls back and propagates, leaving
    the op ``pending`` for ``recover_interrupted``. Each op refreshes the
    batch's heartbeat, so recovery elsewhere leaves the batch alone.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        op = conn.execute("SELECT * FROM dup_ops WHERE id = ?", (op_id,)).fetchone()
        if op["state"] != "pending":
            conn.rollback()
            return op, f"no longer pending ({op['state']}: {op['error'] or ''})"
        rename._heartbeat(conn, "dup_batches", op["batch_id"])
        error: str | None
        if op["kind"] in ("mark", "unmark"):
            error = _mark_precheck(conn, op)
            if error is None:
                _finish_mark(conn, op)
        elif op["kind"] == "move":
            error = _move_precheck(conn, root, op, listings)
            if error is None:
                src = db.from_rel_path(op["rel_path"], root)
                try:
                    recycle.send_to_trash(src, root)
                except OSError as exc:
                    error = f"{type(exc).__name__}: {exc.strerror or exc}"
                else:
                    listings.removed(op["rel_path"])
                    _finish_move(conn, op)
        else:  # restore: only in a batch an old version logged; never run now
            error = "restoring from the quarantine folder is no longer supported"
        if error is not None:
            _set_state(conn, op["id"], "failed", error)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return op, error


def recover_interrupted(conn: sqlite3.Connection, root: str | Path) -> list[str]:
    """Reconcile ``pending`` ops left by a crash with the disk; returns messages.

    Each op is handled under the write lock. A removal whose file is no longer
    at its library path happened (it was recycled): it is completed in the
    database. A file still there: it did not happen (``failed``). Status-only
    ops are a single transaction, so a pending one did not happen. Never
    touches a file.

    Ops of a batch that is still running (``rename._batch_is_running``:
    another request or process is carrying it out and its heartbeat is
    fresh) are not interrupted and are left alone. Each op is re-read under
    the lock, so one the running batch finished meanwhile is not touched.
    """
    ensure_schema(conn)
    root_path = Path(root)
    listings = _Listings(root_path)
    messages = []
    ids = [r[0] for r in conn.execute(
        "SELECT id FROM dup_ops WHERE state = 'pending' ORDER BY batch_id, seq")]
    for op_id in ids:
        conn.execute("BEGIN IMMEDIATE")
        try:
            op = conn.execute("SELECT * FROM dup_ops WHERE id = ?", (op_id,)).fetchone()
            if (
                op is None
                or op["state"] != "pending"
                or rename._batch_is_running(conn, op["batch_id"], "dup_batches")
            ):
                conn.rollback()
                continue
            msg = _recover_op(conn, op, listings)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        messages.append(msg)
    return messages


def _recover_op(conn: sqlite3.Connection, op: sqlite3.Row, listings: _Listings) -> str:
    label = f"{op['kind']} {op['rel_path'] or op['item_id']}"
    if op["kind"] != "move":
        _set_state(conn, op["id"], "failed", "interrupted before the change")
        return f"interrupted, not done: {label}"
    if listings.exact(op["rel_path"]):
        _set_state(conn, op["id"], "failed", "interrupted before the file was recycled")
        return f"interrupted, not done: {label}"
    _finish_move(conn, op)
    return f"completed interrupted {label} (the file is gone from the library folder)"


def _execute(
    conn: sqlite3.Connection,
    root: Path,
    kind: str,
    ops: list[dict[str, Any]],
    undoes: int | None,
    result: ApplyResult,
) -> None:
    """Log ``ops`` as pending in one transaction, then run them one by one.

    The batch records an owner and a heartbeat, and the owner is registered
    as running in this process until the loop ends, so a concurrent
    ``recover_interrupted`` leaves the not-yet-run ops alone (as ``rename``).
    """
    with rename._running_owner() as owner:
        _log_and_run(conn, root, kind, ops, undoes, result, owner)


def _log_and_run(
    conn: sqlite3.Connection,
    root: Path,
    kind: str,
    ops: list[dict[str, Any]],
    undoes: int | None,
    result: ApplyResult,
    owner: str,
) -> None:
    with conn:
        cur = conn.execute(
            "INSERT INTO dup_batches(kind, undoes_batch_id, owner, "
            f"heartbeat_at) VALUES (?, ?, ?, {_NOW})",
            (kind, undoes, owner),
        )
        batch_id = int(cur.lastrowid)
        cols = ("kind", "file_id", "item_id", "keep_file_id", "rel_path",
                "file_row", "status_before", "status_after", "relink_ops", "reverts_op_id")
        conn.executemany(
            f"INSERT INTO dup_ops(batch_id, seq, {', '.join(cols)}) "
            f"VALUES (?, ?, {', '.join('?' for _ in cols)})",
            [(batch_id, seq, *(op.get(c) for c in cols)) for seq, op in enumerate(ops)],
        )
    result.batch_id = batch_id
    listings = _Listings(root)
    op_ids = [r[0] for r in conn.execute(
        "SELECT id FROM dup_ops WHERE batch_id = ? ORDER BY seq", (batch_id,))]
    for op_id in op_ids:
        op, error = _run_op(conn, root, op_id, listings)
        label = op["rel_path"] or f"item {op['item_id']}"
        if op["kind"] == "move":
            dest = "Recycle Bin"
        else:
            dest = "status " + ("duplicate" if op["kind"] == "mark" else str(op["status_before"]))
        if error is None:
            result.done.append((label, dest))
        else:
            result.failed.append((label, dest, error))


def apply_removal(conn: sqlite3.Connection, root: str | Path, plan: RemovalPlan) -> ApplyResult:
    """Carry out the ``trash``/``mark`` entries of a plan; returns what happened.

    First reconciles any interrupted batch. Each entry is checked again
    right before it runs (see the module docstring); one that fails is
    logged as failed and the rest continue. Creates no batch if there is
    nothing to do.
    """
    root_path = Path(root)
    ensure_schema(conn)
    rename._check_log_location(conn, root_path)
    result = ApplyResult(recovered=recover_interrupted(conn, root_path))
    result.skipped = [(e.rel_path, e.reason) for e in plan.skipped]
    ops: list[dict[str, Any]] = []
    for e in plan.actions:
        row = _file_row(conn, e.file_id)
        if row is None:
            result.failed.append((e.rel_path, "", "file is no longer in the library"))
            continue
        ops.append({
            "kind": "move" if e.action == "trash" else "mark",
            "file_id": e.file_id, "item_id": e.item_id, "keep_file_id": e.keep_file_id,
            "rel_path": e.rel_path, "file_row": json.dumps(row),
        })
    if ops:
        kind = "remove" if plan.mode == "remove" else "mark"
        _execute(conn, root_path, kind, ops, None, result)
    return result


def last_undoable_batch(conn: sqlite3.Connection) -> int | None:
    """Id of the newest ``mark`` batch that still has done ops, or None."""
    ensure_schema(conn)
    row = conn.execute(
        "SELECT max(b.id) FROM dup_batches b JOIN dup_ops o ON o.batch_id = b.id "
        "WHERE b.kind = 'mark' AND o.state = 'done'"
    ).fetchone()
    return row[0]


def undo_batch(
    conn: sqlite3.Connection, root: str | Path, batch_id: int | None = None
) -> ApplyResult:
    """Undo a ``mark`` batch: put the items' statuses back.

    ``batch_id`` None means the newest mark batch with anything left to undo.
    The reversal is its own logged ``undo`` batch (an undo batch itself cannot
    be undone). Files sent to the Recycle Bin cannot be undone here: restore
    them from the Recycle Bin and rescan. Raises DuplicateError if there is
    nothing to undo.
    """
    root_path = Path(root)
    ensure_schema(conn)
    rename._check_log_location(conn, root_path)
    recovered = recover_interrupted(conn, root_path)
    if batch_id is None:
        batch_id = last_undoable_batch(conn)
        if batch_id is None:
            raise DuplicateError("Nothing to undo")
    batch = conn.execute("SELECT * FROM dup_batches WHERE id = ?", (batch_id,)).fetchone()
    if batch is None:
        raise DuplicateError(f"No duplicate batch {batch_id}", 404)
    if batch["kind"] == "undo":
        raise DuplicateError("An undo cannot be undone; preview the removal again instead")
    if batch["kind"] == "remove":
        raise DuplicateError(
            "Removed files went to the Recycle Bin; restore them from there, then rescan"
        )
    done = conn.execute(
        "SELECT * FROM dup_ops WHERE batch_id = ? AND state = 'done' ORDER BY seq DESC",
        (batch_id,),
    ).fetchall()
    if not done:
        raise DuplicateError(f"Batch {batch_id} has nothing left to undo")
    ops = [
        {
            "kind": "unmark",
            "file_id": op["file_id"], "item_id": op["item_id"],
            "keep_file_id": op["keep_file_id"], "rel_path": op["rel_path"],
            "file_row": op["file_row"],
            "status_before": op["status_before"], "status_after": op["status_after"],
            "relink_ops": op["relink_ops"], "reverts_op_id": op["id"],
        }
        for op in done
    ]
    result = ApplyResult(recovered=recovered)
    _execute(conn, root_path, "undo", ops, batch_id, result)
    return result


def list_batches(conn: sqlite3.Connection, limit: int = 20) -> list[dict[str, Any]]:
    """Newest batches first with per-state op counts (for display)."""
    ensure_schema(conn)
    rows = conn.execute(
        "SELECT b.id, b.kind, b.undoes_batch_id, b.created_at, "
        "sum(o.state = 'done') AS done, sum(o.state = 'failed') AS failed, "
        "sum(o.state = 'undone') AS undone, sum(o.state = 'pending') AS pending "
        "FROM dup_batches b LEFT JOIN dup_ops o ON o.batch_id = b.id "
        "GROUP BY b.id ORDER BY b.id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return [dict(r) for r in rows]


# --------------------------------------------------------------------------
# Startup recovery and command line
# --------------------------------------------------------------------------


def recover_on_startup(
    conn: sqlite3.Connection, root: str | Path | None, report: Any = print
) -> list[str]:
    """Run ``recover_interrupted`` when the server or watcher starts.

    A no-op (``[]``) without a OneDrive root or when nothing is pending. It
    only reconciles the log with the disk and never moves a file. Startup
    must not fail because of it: a database or disk error is reported and
    swallowed (the next removal or undo retries the recovery).
    """
    if root is None:
        return []
    try:
        messages = recover_interrupted(conn, root)
    except (sqlite3.Error, OSError, ValueError) as exc:
        report(f"refdiver: could not check for interrupted duplicate removals: {exc}")
        return []
    for message in messages:
        report(f"refdiver: duplicates: {message}")
    return messages


def add_duplicates_parser(sub: Any) -> None:
    """Register the ``duplicates`` sub-command on an argparse sub-parser group."""
    cmd = sub.add_parser(
        "duplicates",
        help="list duplicate groups; --remove previews sending copies to the Recycle Bin",
    )
    cmd.add_argument(
        "--remove", action="store_true",
        help="preview sending the copies of each group (all but the suggested file to keep) "
        "to the Recycle Bin; prints a token",
    )
    cmd.add_argument(
        "--token", default=None, metavar="TOKEN",
        help="with --remove: carry out the preview with this token (only if nothing changed)",
    )
    cmd.add_argument(
        "--cluster", action="append", default=None, metavar="ID",
        help="with --remove: only this group (repeatable)",
    )
    cmd.add_argument(
        "--min-confidence", choices=(HIGH, MEDIUM), default=HIGH,
        help="with --remove: weakest match to the kept file that is acted on (default high)",
    )
    cmd.add_argument(
        "--dismiss", action="append", default=None, metavar="ID",
        help="mark this group's items as not duplicates (repeatable)",
    )
    cmd.add_argument("--config", type=Path, default=None, help="path to config.local.toml")


def format_clusters(clusters: list[Cluster]) -> str:
    """Human-readable list of duplicate groups."""
    if not clusters:
        return "No duplicates found."
    lines = [f"{len(clusters)} duplicate group(s)"]
    for c in clusters:
        why = ", ".join(TIER_LABELS[t] for t in c.tiers)
        lines.append(f"group {c.cid}  {c.confidence} confidence  {why}")
        for m in c.members:
            tag = "keep" if m.file_id == c.suggested_keep else c.match_to_keep(m.file_id)
            detail = ", ".join(str(x) for x in (m.title, m.year) if x)
            lines.append(f"  [{m.file_id}] {m.rel_path}  ({tag}){'  ' + detail if detail else ''}")
    return "\n".join(lines)


def select_for_removal(
    clusters: list[Cluster], cluster_ids: Iterable[str] | None, min_confidence: str
) -> list[Selection]:
    """Keep the suggested file of each group; act on the others that match it well enough.

    Low-confidence matches are never selected (they need the web UI's explicit
    acknowledgement). Raises DuplicateError for an unknown group id.
    """
    wanted = set(cluster_ids) if cluster_ids else None
    if wanted is not None:
        unknown = sorted(wanted - {c.cid for c in clusters})
        if unknown:
            raise DuplicateError(f"No such duplicate group: {', '.join(unknown)}")
    need = _LEVEL[min_confidence]
    selections = []
    for c in clusters:
        if wanted is not None and c.cid not in wanted:
            continue
        removes = [
            m.file_id for m in c.members
            if m.file_id != c.suggested_keep and _LEVEL[c.match_to_keep(m.file_id)] >= need
        ]
        if removes:
            selections.append(Selection(c.suggested_keep, removes, False, c.cid))
    return selections


def format_removal_plan(plan: RemovalPlan) -> str:
    """Human-readable preview of a removal plan."""
    lines = []
    for e in plan.entries:
        if e.action == "trash":
            note = "; item marked duplicate" if e.marks_item else ""
            lines.append(f"  RECYCLE {e.rel_path} (keeps {e.keep_rel_path}){note}")
        elif e.action == "mark":
            lines.append(f"  MARK item of {e.rel_path} as duplicate (keeps {e.keep_rel_path})")
        else:
            lines.append(f"  SKIP {e.rel_path}: {e.reason}")
    lines.append(f"{len(plan.actions)} to act on, {len(plan.skipped)} skipped")
    return "\n".join(lines)


def cmd_duplicates(args: argparse.Namespace) -> int:
    """Run ``duplicates``; returns 0, 1 (a failure or a stale token) or 2 (bad input).

    Without options it lists the groups. ``--remove`` previews and prints a
    token; the same command with ``--token TOKEN`` recomputes the plan and
    applies it only if the token is unchanged. Files only ever go to the
    Recycle Bin, never deleted for good.
    """
    from refdiver.config import ConfigError, load_config

    if args.token is not None and not args.remove:
        print("refdiver: --token needs --remove", file=sys.stderr)
        return 2
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        print(f"refdiver: {exc}", file=sys.stderr)
        return 2
    conn = db.open_db(config.db_path)
    try:
        ensure_schema(conn)
        if args.dismiss:
            for cid in args.dismiss:
                n = dismiss_cluster(conn, cid)
                print(f"group {cid}: {n} pair(s) marked as not duplicates")
            return 0
        clusters = find_clusters(conn)
        if not args.remove:
            print(format_clusters(clusters))
            return 0
        selections = select_for_removal(clusters, args.cluster, args.min_confidence)
        plan = plan_removal(
            conn, config.onedrive_root, selections, mode="remove",
        )
        print(format_removal_plan(plan))
        if args.token is None:
            print("Preview only: nothing was changed. To recycle these files run the same "
                  f"command with --token {plan.token}")
            return 0
        if plan.token != args.token:
            print("refdiver: the library or folders changed since that preview (new token "
                  f"{plan.token}); check the plan above and repeat with the new token",
                  file=sys.stderr)
            return 1
        result = apply_removal(conn, config.onedrive_root, plan)
        print(rename.format_result(result, "recycled"))
        return 1 if result.failed else 0
    except (DuplicateError, rename.RenameError) as exc:
        print(f"refdiver: {exc}", file=sys.stderr)
        return 2
    finally:
        conn.close()
