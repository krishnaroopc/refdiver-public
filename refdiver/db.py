"""SQLite schema and small query helpers for the refdiver library.

Conventions:
- ``connect`` turns foreign keys on; ``init_db`` is idempotent and safe to
  call on every start.
- Helpers do not commit. Wrap writes in ``with conn:`` (commit on success,
  rollback on error).
- File and folder paths are stored relative to the OneDrive root, with
  forward slashes. Use ``to_rel_path`` / ``from_rel_path`` to convert.
- ``items_fts`` (title, authors, abstract, journal) is kept in sync by
  triggers on ``items``, ``item_authors`` and ``authors``. ``rebuild_fts``
  is an explicit full reindex for repair.
- Groups (``user_groups``, linked through ``item_groups``) are labels only,
  independent of folders. Deleting a group or an item removes just the links.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import unicodedata
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

# 2: added user_groups / item_groups
# 3: added items.suggested_doi (unverified Crossref hit for the review queue)
# 4: added files.pending_json (extraction kept between pipeline retries)
# 5: added files.ocr_json (state of the last-resort OCR pass, see ocr.py)
# 6: added items.article_number (Crossref ``article-number``, e.g. ``e0193972``)
# 7: added dup_dismissed ("these items are not duplicates", see duplicates.py)
# 8: added fts_deferred; item_authors FTS triggers skip deferred items, so
#    set_item_authors re-indexes an item once instead of once per author
# 9: added items.edited_fields (JSON list of the fields the user changed by
#    hand; automatic writers leave those alone, see ``mark_edited``)
SCHEMA_VERSION = 9

# Steps that change existing schema objects (``CREATE ... IF NOT EXISTS``
# cannot), run by ``init_db`` before ``SCHEMA_SQL`` for each version newer
# than the database's. They must be idempotent: a crash before the version
# is written runs them again.
_MIGRATIONS: dict[int, str] = {
    8: (
        "DROP TRIGGER IF EXISTS item_authors_fts_ai;\n"
        "DROP TRIGGER IF EXISTS item_authors_fts_ad;\n"
    ),
}

STATUSES = ("new", "matched", "needs_review", "duplicate")

# Columns of ``items`` that ``insert_item`` / ``update_item`` accept.
ITEM_FIELDS = (
    "item_type",
    "title",
    "year",
    "journal",
    "volume",
    "issue",
    "pages",
    "doi",
    "url",
    "abstract",
    "status",
    "suggested_doi",
    "article_number",
    "edited_fields",
)

# Fields the user may change by hand in the details panel. Names are
# item columns, plus ``authors`` (the ``item_authors`` list). Only these can
# be recorded in ``items.edited_fields``.
EDITABLE_FIELDS = (
    "title", "authors", "year", "journal", "volume", "issue", "pages",
    "article_number", "doi", "abstract",
)

# Columns added to existing tables after version 1, as (table, column, SQL
# type/constraints). ``init_db`` adds any that an older database lacks.
_ADDED_COLUMNS = (
    ("items", "suggested_doi", "TEXT COLLATE NOCASE"),
    ("files", "pending_json", "TEXT"),
    ("files", "ocr_json", "TEXT"),
    ("items", "article_number", "TEXT"),
    ("items", "edited_fields", "TEXT"),
)

# Columns of ``files`` that ``update_file`` accepts (rel_path changes go
# through it too, e.g. after a rename).
FILE_FIELDS = (
    "item_id",
    "folder_id",
    "rel_path",
    "size",
    "mtime_ns",
    "content_hash",
    "cloud_only",
    "last_seen_at",
    "pending_json",
    "ocr_json",
)

_NOW = "strftime('%Y-%m-%dT%H:%M:%SZ', 'now')"

# Author text indexed for one item, given the item id expression ``{id}``.
# Order is irrelevant for full-text matching, so no ORDER BY is needed.
_AUTHORS_TEXT = (
    "(SELECT group_concat(trim(a.given || ' ' || a.family), '; ') "
    "FROM item_authors ia JOIN authors a ON a.id = ia.author_id "
    "WHERE ia.item_id = {id})"
)


def _reindex_sql(item_id_expr: str) -> str:
    """SQL that replaces the FTS row(s) for the item(s) matched by the expr.

    ``item_id_expr`` is an SQL condition on ``i.id`` / FTS ``rowid`` such as
    ``= NEW.id``. Selecting from ``items`` means nothing is inserted for an
    item that no longer exists (e.g. during a cascade delete).
    """
    return (
        f"DELETE FROM items_fts WHERE rowid {item_id_expr};\n"
        "    INSERT INTO items_fts(rowid, title, authors, abstract, journal)\n"
        f"    SELECT i.id, i.title, {_AUTHORS_TEXT.format(id='i.id')}, "
        "i.abstract, i.journal\n"
        f"    FROM items i WHERE i.id {item_id_expr};"
    )


SCHEMA_SQL = f"""
CREATE TABLE IF NOT EXISTS folders (
    id          INTEGER PRIMARY KEY,
    -- Relative to the OneDrive root, forward slashes; '' is the root itself.
    rel_path    TEXT NOT NULL UNIQUE COLLATE NOCASE
                CHECK (instr(rel_path, char(92)) = 0
                       AND substr(rel_path, 1, 1) <> '/'
                       AND instr(rel_path, ':') = 0),
    name        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS items (
    id          INTEGER PRIMARY KEY,
    item_type   TEXT NOT NULL DEFAULT 'article',
    title       TEXT,
    year        INTEGER,
    journal     TEXT,
    volume      TEXT,
    issue       TEXT,
    pages       TEXT,
    -- Not unique: duplicates must be representable until resolved.
    doi         TEXT COLLATE NOCASE,
    url         TEXT,
    abstract    TEXT,
    status      TEXT NOT NULL DEFAULT 'new'
                CHECK (status IN ('new', 'matched', 'needs_review', 'duplicate')),
    -- Schema version 3. A Crossref hit that could not be verified against
    -- the PDF (needs_review items only); the user confirms or rejects it.
    suggested_doi TEXT COLLATE NOCASE,
    -- Schema version 6. Crossref ``article-number`` (used by journals that
    -- number articles instead of paging them); NULL if none.
    article_number TEXT,
    -- Schema version 9. JSON array of the field names (``EDITABLE_FIELDS``)
    -- the user changed by hand; NULL if none. Automatic writers (backfills,
    -- review/OCR/retitle matching) skip these fields.
    edited_fields TEXT,
    created_at  TEXT NOT NULL DEFAULT ({_NOW}),
    updated_at  TEXT NOT NULL DEFAULT ({_NOW})
);
CREATE INDEX IF NOT EXISTS items_doi ON items(doi);
CREATE INDEX IF NOT EXISTS items_year ON items(year);
CREATE INDEX IF NOT EXISTS items_status ON items(status);

CREATE TABLE IF NOT EXISTS authors (
    id          INTEGER PRIMARY KEY,
    family      TEXT NOT NULL,
    given       TEXT NOT NULL DEFAULT '',
    UNIQUE (family, given)
);

CREATE TABLE IF NOT EXISTS item_authors (
    item_id     INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    author_id   INTEGER NOT NULL REFERENCES authors(id) ON DELETE RESTRICT,
    position    INTEGER NOT NULL CHECK (position >= 0),
    PRIMARY KEY (item_id, position)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS item_authors_author ON item_authors(author_id);

CREATE TABLE IF NOT EXISTS files (
    id                INTEGER PRIMARY KEY,
    item_id           INTEGER REFERENCES items(id) ON DELETE SET NULL,
    folder_id         INTEGER REFERENCES folders(id) ON DELETE SET NULL,
    -- Relative to the OneDrive root, forward slashes, never absolute.
    rel_path          TEXT NOT NULL UNIQUE COLLATE NOCASE
                      CHECK (rel_path <> ''
                             AND instr(rel_path, char(92)) = 0
                             AND substr(rel_path, 1, 1) <> '/'
                             AND instr(rel_path, ':') = 0),
    original_filename TEXT NOT NULL,
    size              INTEGER NOT NULL CHECK (size >= 0),
    -- os.stat().st_mtime_ns: integer, so unchanged-file checks are exact
    -- (except OneDrive cutting it to whole seconds: see same_mtime).
    mtime_ns          INTEGER NOT NULL,
    -- sha256 hex; NULL until the file has been read once.
    content_hash      TEXT,
    cloud_only        INTEGER NOT NULL DEFAULT 0 CHECK (cloud_only IN (0, 1)),
    -- Schema version 4. JSON the pipeline keeps for a file that has no item
    -- yet (extracted DOIs/title/text, failed-attempt count) so a retry needs
    -- only the network. NULL once the file has an item.
    pending_json      TEXT,
    -- Schema version 5. JSON state of the OCR fallback (attempts, outcome,
    -- recognised page-1 text while a lookup is pending); see ocr.py. Kept
    -- after the file has an item, so reruns skip files already tried.
    ocr_json          TEXT,
    added_at         TEXT NOT NULL DEFAULT ({_NOW}),
    last_seen_at      TEXT NOT NULL DEFAULT ({_NOW})
);
CREATE INDEX IF NOT EXISTS files_item ON files(item_id);
CREATE INDEX IF NOT EXISTS files_folder ON files(folder_id);
CREATE INDEX IF NOT EXISTS files_hash ON files(content_hash);

CREATE TABLE IF NOT EXISTS api_cache (
    source      TEXT NOT NULL,   -- e.g. 'crossref', 'openalex'
    key         TEXT NOT NULL,   -- e.g. normalised DOI or request URL
    http_status INTEGER,
    response    TEXT NOT NULL,   -- raw response body, unmodified
    fetched_at  TEXT NOT NULL DEFAULT ({_NOW}),
    PRIMARY KEY (source, key)
) WITHOUT ROWID;

CREATE VIRTUAL TABLE IF NOT EXISTS items_fts USING fts5(
    title, authors, abstract, journal,
    tokenize = 'unicode61 remove_diacritics 2'
);

-- Schema version 2: user-defined groups (labels), many-to-many with items.
-- (Table is not called ``groups``: GROUPS is an SQL keyword.)
CREATE TABLE IF NOT EXISTS user_groups (
    id          INTEGER PRIMARY KEY,
    -- Trimmed, non-empty, unique ignoring case. ``name_key`` is the Python
    -- casefold of ``name`` so uniqueness also holds for non-ASCII letters.
    name        TEXT NOT NULL UNIQUE COLLATE NOCASE
                CHECK (name <> '' AND name = trim(name, char(32, 9, 10, 11, 12, 13))),
    name_key    TEXT NOT NULL UNIQUE,
    created_at  TEXT NOT NULL DEFAULT ({_NOW})
);

CREATE TABLE IF NOT EXISTS item_groups (
    item_id     INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    group_id    INTEGER NOT NULL REFERENCES user_groups(id) ON DELETE CASCADE,
    PRIMARY KEY (item_id, group_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS item_groups_group ON item_groups(group_id);

-- Schema version 7: pairs of items the user said are not duplicates (the
-- duplicate detection ignores links between them). item_a < item_b.
CREATE TABLE IF NOT EXISTS dup_dismissed (
    item_a      INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    item_b      INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    created_at  TEXT NOT NULL DEFAULT ({_NOW}),
    PRIMARY KEY (item_a, item_b),
    CHECK (item_a < item_b)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS dup_dismissed_b ON dup_dismissed(item_b);

CREATE TRIGGER IF NOT EXISTS items_fts_ai AFTER INSERT ON items BEGIN
    {_reindex_sql("= NEW.id")}
END;
CREATE TRIGGER IF NOT EXISTS items_fts_au
AFTER UPDATE OF id, title, abstract, journal ON items BEGIN
    DELETE FROM items_fts WHERE rowid = OLD.id;
    {_reindex_sql("= NEW.id")}
END;
CREATE TRIGGER IF NOT EXISTS items_fts_ad AFTER DELETE ON items BEGIN
    DELETE FROM items_fts WHERE rowid = OLD.id;
END;

-- Schema version 8: items whose author list is being replaced in bulk
-- (set_item_authors). The item_authors triggers skip them; the item is
-- re-indexed once at the end. Empty outside such a call.
CREATE TABLE IF NOT EXISTS fts_deferred (
    item_id     INTEGER PRIMARY KEY
);

CREATE TRIGGER IF NOT EXISTS item_authors_fts_ai AFTER INSERT ON item_authors
WHEN NOT EXISTS (SELECT 1 FROM fts_deferred WHERE item_id = NEW.item_id) BEGIN
    {_reindex_sql("= NEW.item_id")}
END;
CREATE TRIGGER IF NOT EXISTS item_authors_fts_au AFTER UPDATE ON item_authors BEGIN
    {_reindex_sql("= OLD.item_id")}
    {_reindex_sql("= NEW.item_id")}
END;
CREATE TRIGGER IF NOT EXISTS item_authors_fts_ad AFTER DELETE ON item_authors
WHEN NOT EXISTS (SELECT 1 FROM fts_deferred WHERE item_id = OLD.item_id) BEGIN
    {_reindex_sql("= OLD.item_id")}
END;

CREATE TRIGGER IF NOT EXISTS authors_fts_au
AFTER UPDATE OF family, given ON authors BEGIN
    {_reindex_sql("IN (SELECT item_id FROM item_authors WHERE author_id = NEW.id)")}
END;
"""


# --------------------------------------------------------------------------
# Connection and schema
# --------------------------------------------------------------------------


BUSY_TIMEOUT_MS = 5000


def connect(db_path: str | Path) -> sqlite3.Connection:
    """Open the database with foreign keys on and ``sqlite3.Row`` rows.

    Waits up to ``BUSY_TIMEOUT_MS`` for another writer's lock. In WAL mode
    (set by ``open_db``) ``synchronous=NORMAL`` is used: commits are cheap
    and the database stays consistent after a crash.
    ``db_path`` comes from ``Config.db_path``; ``":memory:"`` works for tests.
    """
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    if conn.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        conn.close()
        raise RuntimeError("SQLite build does not support foreign keys")
    if conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal":
        conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def _add_missing_columns(conn: sqlite3.Connection) -> None:
    """Add columns from ``_ADDED_COLUMNS`` that an older database lacks."""
    for table, column, decl in _ADDED_COLUMNS:
        existing = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        if column not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")


def init_db(conn: sqlite3.Connection) -> None:
    """Create all tables, indexes, FTS table and triggers if missing.

    Idempotent. Raises RuntimeError if the database was created by a newer
    schema version than this code knows. Older databases are migrated: new
    tables come from the ``IF NOT EXISTS`` statements, new columns of
    existing tables from ``_ADDED_COLUMNS`` (``ALTER TABLE ... ADD COLUMN``,
    existing rows get NULL), and changed triggers from the per-version
    ``_MIGRATIONS`` steps. Existing data is untouched.
    """
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version > SCHEMA_VERSION:
        raise RuntimeError(
            f"Database schema version {version} is newer than supported "
            f"version {SCHEMA_VERSION}; update refdiver."
        )
    steps = "".join(sql for v, sql in sorted(_MIGRATIONS.items()) if v > version)
    conn.executescript(steps + SCHEMA_SQL)
    with conn:
        _add_missing_columns(conn)
        if version < SCHEMA_VERSION:
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def open_db(db_path: str | Path) -> sqlite3.Connection:
    """Connect and ensure the schema exists. Creates parent dirs for files.

    A file database is switched to WAL journal mode (persistent), so web
    reads and short writes do not block each other. The database must be on
    a local disk (not in OneDrive or on a network share).
    """
    if str(db_path) != ":memory:":
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = connect(db_path)
    if str(db_path) != ":memory:":
        mode = conn.execute("PRAGMA journal_mode = WAL").fetchone()[0].lower()
        if mode == "wal":
            conn.execute("PRAGMA synchronous = NORMAL")
    init_db(conn)
    return conn


def rebuild_fts(conn: sqlite3.Connection) -> None:
    """Rebuild ``items_fts`` from scratch (repair; triggers keep it in sync)."""
    conn.execute("DELETE FROM fts_deferred")
    conn.execute("DELETE FROM items_fts")
    conn.execute(
        "INSERT INTO items_fts(rowid, title, authors, abstract, journal) "
        f"SELECT i.id, i.title, {_AUTHORS_TEXT.format(id='i.id')}, "
        "i.abstract, i.journal FROM items i"
    )


# --------------------------------------------------------------------------
# Relative paths
# --------------------------------------------------------------------------


def normalize_rel_path(rel_path: str, *, allow_root: bool = False) -> str:
    """Validate a relative path and return it with forward slashes.

    Rejects absolute paths, drive letters, ``..`` components and (unless
    ``allow_root``) the empty path.
    """
    text = str(rel_path).replace("\\", "/")
    parts = [p for p in text.split("/") if p not in ("", ".")]
    if text.startswith("/") or ":" in text:
        raise ValueError(f"Path must be relative to the OneDrive root: {rel_path!r}")
    if ".." in parts:
        raise ValueError(f"Path must not contain '..': {rel_path!r}")
    if not parts and not allow_root:
        raise ValueError("Path must not be empty")
    return "/".join(parts)


def to_rel_path(path: str | Path, root: str | Path, *, allow_root: bool = False) -> str:
    """Convert a path under ``root`` to a stored relative path.

    String-only (no filesystem access, so cloud-only files are not touched).
    A relative ``path`` is taken as already relative to ``root``. Raises
    ValueError if an absolute ``path`` is not inside ``root``.
    """
    p = os.fspath(path)
    if not os.path.isabs(p):
        return normalize_rel_path(p, allow_root=allow_root)
    abs_path = os.path.normpath(os.path.abspath(p))
    abs_root = os.path.normpath(os.path.abspath(os.fspath(root)))
    try:
        common = os.path.commonpath([os.path.normcase(abs_path), os.path.normcase(abs_root)])
    except ValueError:  # different drives
        common = ""
    if common != os.path.normcase(abs_root):
        raise ValueError(f"Path {p!r} is not inside the OneDrive root")
    return normalize_rel_path(os.path.relpath(abs_path, abs_root), allow_root=allow_root)


def from_rel_path(rel_path: str, root: str | Path) -> Path:
    """Return the absolute path for a stored relative path."""
    return Path(root).joinpath(*normalize_rel_path(rel_path, allow_root=True).split("/"))


_NS_PER_SECOND = 1_000_000_000


def same_mtime(recorded_ns: int, current_ns: int) -> bool:
    """True if ``current_ns`` is the mtime ``recorded_ns`` describes.

    Exact match, or ``current_ns`` is ``recorded_ns`` cut to whole seconds:
    about 10 s after a OneDrive placeholder is renamed or moved, OneDrive
    rewrites its mtime from the server copy, which keeps only whole seconds
    (seen on real placeholders). Content is unchanged,
    so the file must still count as the recorded one. Never true the other
    way round (a sub-second ``current_ns`` against a whole-second record).
    """
    if current_ns == recorded_ns:
        return True
    return current_ns % _NS_PER_SECOND == 0 and current_ns == recorded_ns - recorded_ns % _NS_PER_SECOND


# --------------------------------------------------------------------------
# Items and authors
# --------------------------------------------------------------------------

AuthorInput = tuple[str, str] | str


def _check_fields(fields: dict[str, Any], allowed: Sequence[str]) -> None:
    unknown = set(fields) - set(allowed)
    if unknown:
        raise ValueError(f"Unknown field(s): {', '.join(sorted(unknown))}")


def get_or_create_author(conn: sqlite3.Connection, family: str, given: str = "") -> int:
    """Return the id of the author (family, given), inserting if new."""
    family = family.strip()
    given = (given or "").strip()
    if not family:
        raise ValueError("Author family name must not be empty")
    conn.execute(
        "INSERT INTO authors(family, given) VALUES (?, ?) "
        "ON CONFLICT(family, given) DO NOTHING",
        (family, given),
    )
    return conn.execute(
        "SELECT id FROM authors WHERE family = ? AND given = ?", (family, given)
    ).fetchone()[0]


def set_item_authors(
    conn: sqlite3.Connection, item_id: int, authors: Iterable[AuthorInput]
) -> None:
    """Replace the item's author list, keeping the given order.

    Each author is ``(family, given)`` or a single string (stored as the
    family name, e.g. a collaboration). Name parsing is the caller's job.

    The item is marked in ``fts_deferred`` meanwhile, so the per-row FTS
    triggers skip it and it is re-indexed once at the end (also if an
    author is rejected), instead of once per author, which made a
    3,000-author item quadratic. Authors no longer linked
    to any item are deleted.
    """
    old_ids = [r[0] for r in conn.execute(
        "SELECT author_id FROM item_authors WHERE item_id = ?", (item_id,))]
    conn.execute("INSERT OR IGNORE INTO fts_deferred(item_id) VALUES (?)", (item_id,))
    try:
        conn.execute("DELETE FROM item_authors WHERE item_id = ?", (item_id,))
        for position, author in enumerate(authors):
            if isinstance(author, str):
                family, given = author, ""
            else:
                family, given = author
            author_id = get_or_create_author(conn, family, given)
            conn.execute(
                "INSERT INTO item_authors(item_id, author_id, position) VALUES (?, ?, ?)",
                (item_id, author_id, position),
            )
    finally:
        conn.execute("DELETE FROM fts_deferred WHERE item_id = ?", (item_id,))
        _reindex_item(conn, item_id)
    _delete_orphan_authors(conn, old_ids)


def _reindex_item(conn: sqlite3.Connection, item_id: int) -> None:
    """Replace the item's FTS row (none if the item does not exist)."""
    conn.execute("DELETE FROM items_fts WHERE rowid = ?", (item_id,))
    conn.execute(
        "INSERT INTO items_fts(rowid, title, authors, abstract, journal) "
        f"SELECT i.id, i.title, {_AUTHORS_TEXT.format(id='i.id')}, i.abstract, i.journal "
        "FROM items i WHERE i.id = ?",
        (item_id,),
    )


def _delete_orphan_authors(conn: sqlite3.Connection, author_ids: Iterable[int]) -> None:
    """Delete those of ``author_ids`` that no item links to any more."""
    conn.executemany(
        "DELETE FROM authors WHERE id = ? "
        "AND NOT EXISTS (SELECT 1 FROM item_authors WHERE author_id = ?)",
        [(a, a) for a in set(author_ids)],
    )


def insert_item(
    conn: sqlite3.Connection, *, authors: Iterable[AuthorInput] = (), **fields: Any
) -> int:
    """Insert an item (fields from ``ITEM_FIELDS``) with ordered authors."""
    _check_fields(fields, ITEM_FIELDS)
    columns = list(fields)
    if columns:
        sql = (
            f"INSERT INTO items({', '.join(columns)}) "
            f"VALUES ({', '.join('?' for _ in columns)})"
        )
        cur = conn.execute(sql, [fields[c] for c in columns])
    else:
        cur = conn.execute("INSERT INTO items DEFAULT VALUES")
    item_id = int(cur.lastrowid)
    set_item_authors(conn, item_id, authors)
    return item_id


def update_item(conn: sqlite3.Connection, item_id: int, **fields: Any) -> None:
    """Update item fields (from ``ITEM_FIELDS``) and bump ``updated_at``."""
    _check_fields(fields, ITEM_FIELDS)
    if not fields:
        return
    assignments = ", ".join(f"{c} = ?" for c in fields)
    cur = conn.execute(
        f"UPDATE items SET {assignments}, updated_at = {_NOW} WHERE id = ?",
        [*fields.values(), item_id],
    )
    if cur.rowcount != 1:
        raise KeyError(f"No item with id {item_id}")


def delete_item(conn: sqlite3.Connection, item_id: int) -> None:
    """Delete an item; its author links go with it, its files are unlinked.

    Authors that no other item links to are deleted too.
    """
    author_ids = [r[0] for r in conn.execute(
        "SELECT author_id FROM item_authors WHERE item_id = ?", (item_id,))]
    conn.execute("DELETE FROM items WHERE id = ?", (item_id,))
    _delete_orphan_authors(conn, author_ids)


def get_item_authors(conn: sqlite3.Connection, item_id: int) -> list[dict[str, str]]:
    """Return the item's authors in order as ``{'family', 'given'}`` dicts."""
    rows = conn.execute(
        "SELECT a.family, a.given FROM item_authors ia "
        "JOIN authors a ON a.id = ia.author_id "
        "WHERE ia.item_id = ? ORDER BY ia.position",
        (item_id,),
    ).fetchall()
    return [{"family": r["family"], "given": r["given"]} for r in rows]


def get_item(conn: sqlite3.Connection, item_id: int) -> dict[str, Any] | None:
    """Return the item as a dict with an ordered ``authors`` list, or None."""
    row = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
    if row is None:
        return None
    item = dict(row)
    item["authors"] = get_item_authors(conn, item_id)
    item["edited_fields"] = sorted(parse_edited_fields(item["edited_fields"]))
    # Folder of the item's first file (lowest id); None if no file or no folder.
    folder = conn.execute(
        "SELECT fo.rel_path FROM files f JOIN folders fo ON fo.id = f.folder_id "
        "WHERE f.item_id = ? ORDER BY f.id LIMIT 1", (item_id,)
    ).fetchone()
    item["folder_rel"] = None if folder is None else folder[0]
    return item


def parse_edited_fields(raw: str | None) -> frozenset[str]:
    """The field names in a stored ``edited_fields`` value (NULL or unreadable: none).

    Unknown names are dropped, so a value from a newer version cannot make
    the helpers below fail.
    """
    if not raw:
        return frozenset()
    try:
        names = json.loads(raw)
    except ValueError:
        return frozenset()
    if not isinstance(names, list):
        return frozenset()
    return frozenset(n for n in names if n in EDITABLE_FIELDS)


def get_edited_fields(conn: sqlite3.Connection, item_id: int) -> frozenset[str]:
    """The fields of the item changed by hand (empty if none or no such item)."""
    row = conn.execute("SELECT edited_fields FROM items WHERE id = ?", (item_id,)).fetchone()
    return frozenset() if row is None else parse_edited_fields(row[0])


def _dump_edited_fields(names: Iterable[str]) -> str | None:
    names = sorted(set(names))
    return json.dumps(names) if names else None


def mark_edited(conn: sqlite3.Connection, item_id: int, fields: Iterable[str]) -> None:
    """Add ``fields`` to the item's hand-edited fields (ValueError for an unknown name)."""
    fields = set(fields)
    _check_fields(dict.fromkeys(fields), EDITABLE_FIELDS)
    update_item(
        conn, item_id, edited_fields=_dump_edited_fields(get_edited_fields(conn, item_id) | fields)
    )


def clear_edited(
    conn: sqlite3.Connection, item_id: int, fields: Iterable[str] | None = None
) -> None:
    """Remove ``fields`` (default: all) from the item's hand-edited fields."""
    keep = frozenset() if fields is None else get_edited_fields(conn, item_id) - set(fields)
    update_item(conn, item_id, edited_fields=_dump_edited_fields(keep))


def _fts_query(text: str) -> str | None:
    """Quote user text into an FTS5 prefix query, or None if it has no words."""
    words = re.findall(r"\w+", text)
    if not words:
        return None
    return " ".join(f'"{w}"*' for w in words)


def search_items(conn: sqlite3.Connection, text: str, limit: int = 50) -> list[int]:
    """Full-text search over title, authors, abstract and journal.

    Every word in ``text`` must match (as a prefix) somewhere in the item.
    User input is quoted, so FTS operators in it are treated as words.
    Returns item ids, best match first.
    """
    query = _fts_query(text)
    if query is None:
        return []
    rows = conn.execute(
        "SELECT rowid FROM items_fts WHERE items_fts MATCH ? ORDER BY rank LIMIT ?",
        (query, limit),
    ).fetchall()
    return [r[0] for r in rows]


# --------------------------------------------------------------------------
# Groups
# --------------------------------------------------------------------------


MAX_GROUP_NAME = 200


def _clean_group_name(name: str) -> str:
    cleaned = name.strip()
    if not cleaned:
        raise ValueError("Group name must not be empty")
    if len(cleaned) > MAX_GROUP_NAME:
        raise ValueError(f"Group name must be at most {MAX_GROUP_NAME} characters")
    if any(unicodedata.category(c) == "Cc" for c in cleaned):
        raise ValueError("Group name must not contain control characters")
    return cleaned


def create_group(conn: sqlite3.Connection, name: str) -> int:
    """Create a group and return its id.

    The name is trimmed and must be non-empty (ValueError). Names are unique
    ignoring case; a duplicate raises sqlite3.IntegrityError.
    """
    name = _clean_group_name(name)
    cur = conn.execute(
        "INSERT INTO user_groups(name, name_key) VALUES (?, ?)", (name, name.casefold())
    )
    return int(cur.lastrowid)


def rename_group(conn: sqlite3.Connection, group_id: int, name: str) -> None:
    """Rename a group (changing only the case of its name is allowed).

    Same name rules as ``create_group``; KeyError if the group does not exist.
    """
    name = _clean_group_name(name)
    cur = conn.execute(
        "UPDATE user_groups SET name = ?, name_key = ? WHERE id = ?",
        (name, name.casefold(), group_id),
    )
    if cur.rowcount != 1:
        raise KeyError(f"No group with id {group_id}")


def delete_group(conn: sqlite3.Connection, group_id: int) -> bool:
    """Delete a group and its item links; the items themselves are kept.

    Returns False (and changes nothing) if the group does not exist.
    """
    return conn.execute("DELETE FROM user_groups WHERE id = ?", (group_id,)).rowcount == 1


def get_group_by_name(conn: sqlite3.Connection, name: str) -> sqlite3.Row | None:
    """Return the group row (id, name, created_at) for a name, ignoring case."""
    return conn.execute(
        "SELECT id, name, created_at FROM user_groups WHERE name_key = ?",
        (name.strip().casefold(),),
    ).fetchone()


def list_groups(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Return all groups sorted by name as ``{'id', 'name', 'item_count'}``."""
    rows = conn.execute(
        "SELECT g.id, g.name, count(ig.item_id) AS item_count "
        "FROM user_groups g LEFT JOIN item_groups ig ON ig.group_id = g.id "
        "GROUP BY g.id ORDER BY g.name COLLATE NOCASE, g.id"
    ).fetchall()
    return [dict(r) for r in rows]


def assign_to_group(
    conn: sqlite3.Connection, group_id: int, item_ids: Iterable[int]
) -> int:
    """Add the items to the group (bulk-friendly; already-assigned is a no-op).

    Returns how many were newly added. An unknown group or item raises
    sqlite3.IntegrityError.
    """
    before = conn.total_changes
    conn.executemany(
        "INSERT OR IGNORE INTO item_groups(item_id, group_id) VALUES (?, ?)",
        [(item_id, group_id) for item_id in item_ids],
    )
    return conn.total_changes - before


def unassign_from_group(
    conn: sqlite3.Connection, group_id: int, item_ids: Iterable[int]
) -> int:
    """Remove the items from the group (not-assigned is a no-op); returns how many were removed."""
    before = conn.total_changes
    conn.executemany(
        "DELETE FROM item_groups WHERE item_id = ? AND group_id = ?",
        [(item_id, group_id) for item_id in item_ids],
    )
    return conn.total_changes - before


def get_item_groups(conn: sqlite3.Connection, item_id: int) -> list[dict[str, Any]]:
    """Return the item's groups sorted by name as ``{'id', 'name'}`` dicts."""
    rows = conn.execute(
        "SELECT g.id, g.name FROM item_groups ig "
        "JOIN user_groups g ON g.id = ig.group_id WHERE ig.item_id = ? "
        "ORDER BY g.name COLLATE NOCASE, g.id",
        (item_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def list_group_items(
    conn: sqlite3.Connection,
    group_id: int,
    text: str | None = None,
    limit: int | None = None,
) -> list[int]:
    """Return the ids of the items in a group.

    With ``text`` (None or blank means no filter) only items that also match
    the full-text search (same semantics as ``search_items``) are returned,
    best match first; text with no searchable words matches nothing. Without
    it, items are ordered by title then id.
    """
    sql_limit = -1 if limit is None else limit
    if text is None or not text.strip():
        rows = conn.execute(
            "SELECT i.id FROM item_groups ig JOIN items i ON i.id = ig.item_id "
            "WHERE ig.group_id = ? ORDER BY i.title COLLATE NOCASE, i.id LIMIT ?",
            (group_id, sql_limit),
        ).fetchall()
    else:
        query = _fts_query(text)
        if query is None:
            return []
        rows = conn.execute(
            "SELECT ig.item_id FROM items_fts "
            "JOIN item_groups ig ON ig.item_id = items_fts.rowid "
            "WHERE items_fts MATCH ? AND ig.group_id = ? "
            "ORDER BY items_fts.rank, ig.item_id LIMIT ?",
            (query, group_id, sql_limit),
        ).fetchall()
    return [r[0] for r in rows]


# --------------------------------------------------------------------------
# Folders and files
# --------------------------------------------------------------------------


def get_or_create_folder(conn: sqlite3.Connection, rel_path: str) -> int:
    """Return the id of the folder (relative path, '' = root), inserting if new."""
    rel = normalize_rel_path(rel_path, allow_root=True)
    name = rel.rsplit("/", 1)[-1] if rel else ""
    conn.execute(
        "INSERT INTO folders(rel_path, name) VALUES (?, ?) "
        "ON CONFLICT(rel_path) DO NOTHING",
        (rel, name),
    )
    return conn.execute("SELECT id FROM folders WHERE rel_path = ?", (rel,)).fetchone()[0]


def insert_file(
    conn: sqlite3.Connection,
    *,
    rel_path: str,
    size: int,
    mtime_ns: int,
    original_filename: str | None = None,
    content_hash: str | None = None,
    cloud_only: bool = False,
    item_id: int | None = None,
    folder_id: int | None = None,
) -> int:
    """Record a file. ``rel_path`` must be relative (see ``to_rel_path``).

    ``original_filename`` defaults to the file's current name and is never
    changed afterwards. Raises sqlite3.IntegrityError if the path exists.
    """
    rel = normalize_rel_path(rel_path)
    if original_filename is None:
        original_filename = rel.rsplit("/", 1)[-1]
    cur = conn.execute(
        "INSERT INTO files(rel_path, original_filename, size, mtime_ns, "
        "content_hash, cloud_only, item_id, folder_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (rel, original_filename, size, mtime_ns, content_hash, int(cloud_only),
         item_id, folder_id),
    )
    return int(cur.lastrowid)


def update_file(conn: sqlite3.Connection, file_id: int, **fields: Any) -> None:
    """Update file fields (from ``FILE_FIELDS``); ``rel_path`` is validated."""
    _check_fields(fields, FILE_FIELDS)
    if not fields:
        return
    if "rel_path" in fields:
        fields["rel_path"] = normalize_rel_path(fields["rel_path"])
    if "cloud_only" in fields:
        fields["cloud_only"] = int(bool(fields["cloud_only"]))
    assignments = ", ".join(f"{c} = ?" for c in fields)
    cur = conn.execute(
        f"UPDATE files SET {assignments} WHERE id = ?", [*fields.values(), file_id]
    )
    if cur.rowcount != 1:
        raise KeyError(f"No file with id {file_id}")


def get_file_by_path(conn: sqlite3.Connection, rel_path: str) -> sqlite3.Row | None:
    """Return the file row for a relative path (case-insensitive), or None."""
    return conn.execute(
        "SELECT * FROM files WHERE rel_path = ?", (normalize_rel_path(rel_path),)
    ).fetchone()


# --------------------------------------------------------------------------
# API cache
# --------------------------------------------------------------------------


def cache_put(
    conn: sqlite3.Connection,
    source: str,
    key: str,
    response: str,
    http_status: int | None = None,
) -> None:
    """Store (or replace) a raw API response."""
    conn.execute(
        "INSERT INTO api_cache(source, key, http_status, response) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(source, key) DO UPDATE SET http_status = excluded.http_status, "
        f"response = excluded.response, fetched_at = {_NOW}",
        (source, key, http_status, response),
    )


def cache_get(conn: sqlite3.Connection, source: str, key: str) -> sqlite3.Row | None:
    """Return the cached row (http_status, response, fetched_at) or None."""
    return conn.execute(
        "SELECT http_status, response, fetched_at FROM api_cache "
        "WHERE source = ? AND key = ?",
        (source, key),
    ).fetchone()
