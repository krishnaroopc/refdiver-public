"""Template-based renaming of library PDFs, with dry run and undo log.

Safety rules:
- ``plan_renames`` is the dry run. It reads only the database and directory
  listings (``os.scandir`` names); it changes nothing on disk or in the DB.
- ``apply_plan`` renames with ``os.rename`` only. No file is ever opened,
  so cloud-only OneDrive placeholders are not hydrated. Renaming keeps size
  and mtime, and ``files.rel_path`` is updated, so the scan's unchanged-file
  skip still holds afterwards.
- Files stay in their directory. A rename never overwrites: an existing
  target is checked first, and on Windows ``os.rename`` refuses to replace
  an existing file anyway.
- Every rename is logged in the local SQLite database (``rename_batches`` /
  ``rename_ops``; the database must not be inside a library folder). Ops
  are written as ``pending`` before anything on disk changes and become
  ``done`` in the same transaction that updates ``files.rel_path``; that
  transaction takes the write lock before the disk rename, so a concurrent
  scan cannot record the new name in between. An interrupted batch is
  reconciled with the disk by ``recover_interrupted``; a batch that is
  still running (in this process, or in another one that refreshed the
  batch's heartbeat recently) is left alone.
- ``undo_batch`` renames the done ops of a batch back, as a new ``undo``
  batch that is itself logged (so an undo can be undone).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import string
import sys
import threading
import unicodedata
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from refdiver import db

# Named templates; any other string is a user-defined template.
TEMPLATES = {
    "author_year": "{author}_{year}",
    "author-year-title": "{author}-{year}-{title}",
}
DEFAULT_TEMPLATE = "author_year"

MAX_TITLE_LEN = 80

# Placeholders a template may use (plain names only: no attribute or index
# access, no format spec or conversion).
PLACEHOLDERS = {
    "author": "first author's family name",
    "authors": "Smith / Smith and Jones / Smith et al",
    "year": "publication year",
    "title": f"title (cut to {MAX_TITLE_LEN} characters at a word boundary)",
    "journal": "journal name",
    "doi": "DOI with '/' replaced by '_'",
    "id": "item id",
}

# Windows limits, counted in UTF-16 code units as Windows counts them.
MAX_NAME_LEN = 150  # whole file name including the extension
MAX_PATH_LEN = 259  # absolute path (MAX_PATH 260 minus the terminating NUL)
MAX_NAME_BYTES = 255  # NAME_MAX of ext4 / APFS, in UTF-8 bytes (not checked on Windows)
MIN_STEM_LEN = 8  # shorter than this after cutting to fit: skip instead
MAX_SUFFIX = 999

_ILLEGAL_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')
_RESERVED_NAMES = frozenset(
    ["CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"]
    + [f"{dev}{n}" for dev in ("COM", "LPT") for n in "123456789¹²³"]
)
_TRIM_CHARS = " .-_"

DEFAULT_STATUSES = ("matched",)

_NOW = "strftime('%Y-%m-%dT%H:%M:%SZ', 'now')"

RENAME_SCHEMA_SQL = f"""
CREATE TABLE IF NOT EXISTS rename_batches (
    id              INTEGER PRIMARY KEY,
    kind            TEXT NOT NULL CHECK (kind IN ('rename', 'undo')),
    template        TEXT,
    undoes_batch_id INTEGER REFERENCES rename_batches(id),
    created_at      TEXT NOT NULL DEFAULT ({_NOW}),
    -- Who runs the batch ("<pid>:<random>") and when it last made progress;
    -- recover_interrupted leaves a running batch alone (S6).
    owner           TEXT,
    heartbeat_at    TEXT
);
CREATE TABLE IF NOT EXISTS rename_ops (
    id             INTEGER PRIMARY KEY,
    batch_id       INTEGER NOT NULL REFERENCES rename_batches(id) ON DELETE CASCADE,
    seq            INTEGER NOT NULL,
    file_id        INTEGER REFERENCES files(id) ON DELETE SET NULL,
    old_rel_path   TEXT NOT NULL,
    new_rel_path   TEXT NOT NULL,
    -- For ops of an undo batch: the op whose rename this reverses.
    reverts_op_id  INTEGER REFERENCES rename_ops(id),
    -- pending: logged, the disk may or may not have changed yet;
    -- done: renamed on disk and in files.rel_path; failed: nothing changed;
    -- undone: reversed by a done op of a later undo batch.
    state          TEXT NOT NULL DEFAULT 'pending'
                   CHECK (state IN ('pending', 'done', 'failed', 'undone')),
    error          TEXT,
    updated_at     TEXT NOT NULL DEFAULT ({_NOW}),
    UNIQUE (batch_id, seq)
);
CREATE INDEX IF NOT EXISTS rename_ops_state ON rename_ops(state);
"""


class RenameError(Exception):
    """A rename request that cannot be carried out (bad template, bad setup)."""


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create the undo-log tables if missing, add later columns (idempotent)."""
    conn.executescript(RENAME_SCHEMA_SQL)
    _add_owner_columns(conn, "rename_batches")


# Batch tables that carry an owner and a heartbeat: this module's and
# the duplicate-removal log's (``duplicates.dup_batches``).
_OWNED_BATCH_TABLES = frozenset({"rename_batches", "dup_batches"})
_OWNER_COLUMNS = ("owner", "heartbeat_at")


def _add_owner_columns(conn: sqlite3.Connection, table: str) -> None:
    """Add the ``owner`` / ``heartbeat_at`` columns to an older batch table (idempotent)."""
    if table not in _OWNED_BATCH_TABLES:
        raise ValueError(f"not a batch table: {table!r}")
    existing = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    missing = [c for c in _OWNER_COLUMNS if c not in existing]
    if missing:
        with conn:
            for column in missing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")


# A batch whose owner (another process) has not refreshed its heartbeat for
# this long is taken to be dead, so its pending ops are recovered. Each op
# refreshes it; one op takes at most a lock wait (``db.BUSY_TIMEOUT_MS``)
# plus one metadata-only rename.
STALE_AFTER_S = 120

# Owners of the batches that this process is running right now.
_running_owners: set[str] = set()
_running_lock = threading.Lock()


@contextmanager
def _running_owner() -> Iterator[str]:
    """A new batch owner (``"<pid>:<random>"``), registered as running while in use.

    ``_batch_is_running`` treats a batch with this owner as running until the
    ``with`` block ends, however it ends.
    """
    owner = f"{os.getpid()}:{uuid.uuid4().hex}"
    with _running_lock:
        _running_owners.add(owner)
    try:
        yield owner
    finally:
        with _running_lock:
            _running_owners.discard(owner)


def _heartbeat(conn: sqlite3.Connection, table: str, batch_id: int) -> None:
    """Record that the owner of a batch is still making progress."""
    if table not in _OWNED_BATCH_TABLES:
        raise ValueError(f"not a batch table: {table!r}")
    conn.execute(f"UPDATE {table} SET heartbeat_at = {_NOW} WHERE id = ?", (batch_id,))


def _batch_is_running(
    conn: sqlite3.Connection, batch_id: int, table: str = "rename_batches"
) -> bool:
    """True if a live batch run (not a crashed one) still owns ``batch_id``.

    Running in this process: its owner is registered here. Owned by this
    process but not registered: its run ended with an exception, so it is
    not running. Owned by another process: running while the heartbeat is
    younger than ``STALE_AFTER_S``. Batches logged before owners existed
    count as not running. ``table`` is the batch table (``rename_batches``
    or ``dup_batches``).
    """
    if table not in _OWNED_BATCH_TABLES:
        raise ValueError(f"not a batch table: {table!r}")
    row = conn.execute(
        "SELECT owner, heartbeat_at >= strftime('%Y-%m-%dT%H:%M:%SZ', 'now', ?) AS fresh "
        f"FROM {table} WHERE id = ?",
        (f"-{int(STALE_AFTER_S)} seconds", batch_id),
    ).fetchone()
    if row is None or row["owner"] is None:
        return False
    with _running_lock:
        if row["owner"] in _running_owners:
            return True
    if row["owner"].split(":", 1)[0] == str(os.getpid()):
        return False
    return bool(row["fresh"])


# --------------------------------------------------------------------------
# Templates and file name sanitising
# --------------------------------------------------------------------------


def resolve_template(template: str) -> str:
    """Return the pattern for a template name or a user-defined pattern.

    A user pattern may only use ``PLACEHOLDERS`` as ``{name}``, must use at
    least one, and its literal text may not contain characters that are
    illegal in Windows file names (so no path separators). A trailing
    ``.pdf`` is dropped (the file's own extension is always kept).
    Raises RenameError for anything else.
    """
    pattern = TEMPLATES.get(template, template)
    if pattern.casefold().endswith(".pdf"):
        pattern = pattern[:-4]
    try:
        parts = list(string.Formatter().parse(pattern))
    except ValueError as exc:
        raise RenameError(f"Bad template {template!r}: {exc}") from exc
    used = 0
    for literal, name, spec, conversion in parts:
        if _ILLEGAL_CHARS.search(literal):
            raise RenameError(
                f"Template {template!r} contains a character not allowed in file names"
            )
        if name is None:
            continue
        if name not in PLACEHOLDERS or spec or conversion:
            allowed = ", ".join("{" + p + "}" for p in PLACEHOLDERS)
            raise RenameError(
                f"Template {template!r}: unknown placeholder {{{name}}}; allowed: {allowed}"
            )
        used += 1
    if not used:
        raise RenameError(f"Template {template!r} uses no placeholder")
    return pattern


def utf16_len(text: str) -> int:
    """Length in UTF-16 code units (how Windows measures names and paths)."""
    return len(text.encode("utf-16-le")) // 2


def _bytes_fit(name: str) -> bool:
    """True if ``name`` fits the name limit of Linux and macOS file systems.

    Those count ``NAME_MAX`` (255) in bytes of UTF-8, not UTF-16 units, so a
    long name in a non-Latin script can fit ``MAX_NAME_LEN`` and still be
    refused there (``ENAMETOOLONG`` when the rename runs). Always True on
    Windows, whose limit ``MAX_NAME_LEN`` already covers.
    """
    return sys.platform == "win32" or len(name.encode("utf-8", "surrogatepass")) <= MAX_NAME_BYTES


def _cut_utf16(text: str, limit: int) -> str:
    """Cut ``text`` to at most ``limit`` UTF-16 code units."""
    while utf16_len(text) > limit:
        text = text[:-1]
    return text


def clean_value(text: str) -> str:
    """Make one placeholder value safe inside a Windows file name.

    NFC-normalises, replaces illegal and control characters with spaces and
    collapses whitespace.
    """
    text = unicodedata.normalize("NFC", text)
    text = _ILLEGAL_CHARS.sub(" ", text)
    return " ".join(text.split())


def _cut_title(title: str) -> str:
    if len(title) <= MAX_TITLE_LEN:
        return title
    cut = title[: MAX_TITLE_LEN + 1]
    space = cut.rfind(" ")
    return (cut[:space] if space > MAX_TITLE_LEN // 2 else cut[:MAX_TITLE_LEN]).rstrip()


def placeholder_values(item: dict[str, Any]) -> dict[str, str]:
    """Cleaned placeholder values for an item (from ``db.get_item``); '' if unknown."""
    families = [clean_value(a["family"]) for a in item.get("authors", [])]
    families = [f for f in families if f]
    if not families:
        authors = ""
    elif len(families) == 1:
        authors = families[0]
    elif len(families) == 2:
        authors = f"{families[0]} and {families[1]}"
    else:
        authors = f"{families[0]} et al"
    doi = (item.get("doi") or "").replace("/", "_")
    return {
        "author": families[0] if families else "",
        "authors": authors,
        "year": str(item["year"]) if item.get("year") is not None else "",
        "title": _cut_title(clean_value(item.get("title") or "")),
        "journal": clean_value(item.get("journal") or ""),
        "doi": clean_value(doi),
        "id": str(item["id"]),
    }


def render_stem(pattern: str, values: dict[str, str]) -> str:
    """Fill a validated pattern. Raises KeyError naming an empty placeholder."""
    out = []
    for literal, name, _spec, _conv in string.Formatter().parse(pattern):
        out.append(literal)
        if name is not None:
            if not values.get(name):
                raise KeyError(name)
            out.append(values[name])
    return "".join(out)


def finalize_stem(stem: str) -> str:
    """Final clean-up of a file name stem.

    Collapses whitespace, strips leading/trailing spaces, dots, hyphens and
    underscores (Windows drops trailing dots and spaces), and appends ``_``
    to a reserved device name such as ``CON`` or ``LPT1`` (also when
    followed by a dot, e.g. ``NUL.x``).
    """
    stem = " ".join(clean_value(stem).split()).strip(_TRIM_CHARS)
    base, dot, rest = stem.partition(".")
    if base.rstrip(" ").upper() in _RESERVED_NAMES:
        stem = f"{base}_{dot}{rest}"
    return stem


def fit_name(stem: str, ext: str, dir_abs_len: int, suffix: str = "") -> str | None:
    """Return ``stem + suffix + ext`` cut to the name and path limits.

    ``dir_abs_len`` is the UTF-16 length of the absolute directory. Returns
    None if fewer than ``MIN_STEM_LEN`` characters of the stem would remain.
    """
    budget = min(MAX_NAME_LEN, MAX_PATH_LEN - dir_abs_len - 1)
    budget -= utf16_len(suffix) + utf16_len(ext)
    if budget < MIN_STEM_LEN and utf16_len(stem) > budget:
        return None
    if utf16_len(stem) > budget or not _bytes_fit(f"{stem}{suffix}{ext}"):
        # finalize_stem may append "_" to a reserved name after the cut, so
        # cut shorter until the finalised stem fits.
        limit = min(budget, utf16_len(stem))
        while True:
            if limit < 0:  # only an extension too long for the byte limit gets here
                return None
            cut = finalize_stem(_cut_utf16(stem, limit))
            if utf16_len(cut) <= budget and _bytes_fit(f"{cut}{suffix}{ext}"):
                break
            limit -= 1
        stem = cut
        if utf16_len(stem) < MIN_STEM_LEN:
            return None
    return f"{stem}{suffix}{ext}"


# --------------------------------------------------------------------------
# Dry run
# --------------------------------------------------------------------------


@dataclass
class PlanEntry:
    """One file in a rename plan. Paths are relative to the OneDrive root."""

    file_id: int
    item_id: int | None
    old_rel_path: str
    new_rel_path: str | None
    # "rename" (will be renamed), "same" (already named so), "skip" (cannot).
    action: str
    reason: str = ""  # why skipped, or a note such as a collision suffix
    case_only: bool = False
    collision: bool = False


@dataclass
class RenamePlan:
    """Result of a dry run. Nothing has been changed."""

    template: str
    pattern: str
    entries: list[PlanEntry] = field(default_factory=list)

    @property
    def renames(self) -> list[PlanEntry]:
        return [e for e in self.entries if e.action == "rename"]

    @property
    def skipped(self) -> list[PlanEntry]:
        return [e for e in self.entries if e.action == "skip"]

    @property
    def collisions(self) -> list[PlanEntry]:
        """Renames whose target was taken, so a numeric suffix was added."""
        return [e for e in self.entries if e.collision]

    @property
    def token(self) -> str:
        """Fingerprint of the plan; the web UI applies only an unchanged plan."""
        data = [self.pattern] + [
            [e.file_id, e.old_rel_path, e.new_rel_path, e.action] for e in self.entries
        ]
        return hashlib.sha256(json.dumps(data).encode("utf-8")).hexdigest()[:32]


def _split_rel(rel: str) -> tuple[str, str]:
    """('dir/sub', 'name.pdf') for a stored relative path ('' = root dir)."""
    head, _, name = rel.rpartition("/")
    return head, name


def _join_rel(dir_rel: str, name: str) -> str:
    return f"{dir_rel}/{name}" if dir_rel else name


def file_ext(name: str) -> str:
    """The extension with its dot; a name that is only ``.pdf`` (or ``..pdf``) still has one."""
    ext = os.path.splitext(name)[1]
    return ext or (name[-4:] if name.lower().endswith(".pdf") else "")


def _name_key(name: str) -> str:
    """Key under which two names look the same: NFC-normalised, then casefolded.

    NTFS treats an NFD and an NFC spelling as different names, but the user
    (and OneDrive) see them as one, so they count as the same name.
    """
    return unicodedata.normalize("NFC", name).casefold()


def _list_names(path: Path) -> list[str] | None:
    """Names in a directory (from the listing only; nothing is opened)."""
    try:
        with os.scandir(path) as it:
            return [e.name for e in it]
    except OSError:
        return None


def _select_files(
    conn: sqlite3.Connection, item_ids: list[int] | None, file_ids: list[int] | None
) -> list[sqlite3.Row]:
    sql = (
        "SELECT f.id AS file_id, f.rel_path, f.item_id, i.status "
        "FROM files f JOIN items i ON i.id = f.item_id"
    )
    where, params = [], []
    if item_ids is not None:
        where.append(f"f.item_id IN ({', '.join('?' for _ in item_ids)})")
        params.extend(item_ids)
    if file_ids is not None:
        where.append(f"f.id IN ({', '.join('?' for _ in file_ids)})")
        params.extend(file_ids)
    if where:
        sql += " WHERE " + " AND ".join(where)
    return conn.execute(sql + " ORDER BY f.id", params).fetchall()


def plan_renames(
    conn: sqlite3.Connection,
    root: str | Path,
    template: str = DEFAULT_TEMPLATE,
    *,
    item_ids: list[int] | None = None,
    file_ids: list[int] | None = None,
    statuses: tuple[str, ...] = DEFAULT_STATUSES,
) -> RenamePlan:
    """Dry run: work out the new name of each selected file. Changes nothing.

    Selection: files linked to an item, optionally limited to ``item_ids``
    and/or ``file_ids``. Only items whose status is in ``statuses`` are
    renamed (default: ``matched`` only, so unverified metadata never names a
    file); explicitly selected items with another status are listed as
    skipped. Names already on disk or in the library in the same directory
    count as taken, as do names earlier entries of the plan will use; a
    taken target gets a ``_2``, ``_3``, ... suffix. Since current names are
    always taken, no entry ever targets another entry's current name, so the
    order in which renames are applied does not matter.
    """
    pattern = resolve_template(template)
    root_path = Path(root)
    explicit = item_ids is not None or file_ids is not None
    rows = _select_files(conn, item_ids, file_ids)

    # Names the library already uses, per directory (as _name_key).
    library_names: dict[str, set[str]] = {}
    for (rel,) in conn.execute("SELECT rel_path FROM files"):
        d, n = _split_rel(rel)
        library_names.setdefault(d.casefold(), set()).add(_name_key(n))
    listings: dict[str, set[str] | None] = {}  # dir key -> exact names on disk
    taken: dict[str, set[str]] = {}  # dir key -> _name_key of names in use

    def dir_state(dir_rel: str) -> tuple[set[str] | None, set[str]]:
        key = dir_rel.casefold()
        if key not in listings:
            names = _list_names(db.from_rel_path(dir_rel, root_path))
            listings[key] = None if names is None else set(names)
            taken[key] = {_name_key(n) for n in names or ()} | library_names.get(key, set())
        return listings[key], taken[key]

    plan = RenamePlan(template=template, pattern=pattern)
    for row in rows:
        old = row["rel_path"]
        entry = PlanEntry(row["file_id"], row["item_id"], old, None, "skip")
        plan.entries.append(entry)
        if row["status"] not in statuses:
            if explicit:
                entry.reason = f"item status is {row['status']}"
            else:
                plan.entries.pop()
            continue
        dir_rel, old_name = _split_rel(old)
        names, used = dir_state(dir_rel)
        if names is None:
            entry.reason = "folder not found on disk"
            continue
        if old_name not in names:
            key = old_name.casefold()
            entry.reason = (
                "name on disk differs in case from the library (rescan first)"
                if any(n.casefold() == key for n in names)
                else "file not found on disk"
            )
            continue

        item = db.get_item(conn, row["item_id"])
        try:
            stem = finalize_stem(render_stem(pattern, placeholder_values(item)))
        except KeyError as exc:
            entry.reason = f"item has no {exc.args[0]}"
            continue
        if not stem:
            entry.reason = "template gives an empty name"
            continue

        ext = file_ext(old_name)
        dir_len = utf16_len(str(db.from_rel_path(dir_rel, root_path).absolute()))
        own = _name_key(old_name)
        new_name = None
        for n in range(1, MAX_SUFFIX + 1):
            candidate = fit_name(stem, ext, dir_len, "" if n == 1 else f"_{n}")
            if candidate is None:
                entry.reason = "path would be too long"
                break
            key = _name_key(candidate)
            if key == own or key not in used:
                new_name = candidate
                entry.collision = n > 1
                break
        else:
            entry.reason = "no free name (too many collisions)"
        if new_name is None:
            continue

        used.add(_name_key(new_name))
        entry.new_rel_path = _join_rel(dir_rel, new_name)
        if new_name == old_name:
            entry.action = "same"
        else:
            entry.action = "rename"
            entry.case_only = new_name.casefold() == old_name.casefold()
            if entry.collision:
                entry.reason = "name taken; suffix added"
    return plan


# --------------------------------------------------------------------------
# Apply, recover, undo
# --------------------------------------------------------------------------


@dataclass
class ApplyResult:
    """Outcome of ``apply_plan`` / ``undo_batch``."""

    batch_id: int | None = None
    done: list[tuple[str, str]] = field(default_factory=list)  # (old, new)
    failed: list[tuple[str, str, str]] = field(default_factory=list)  # (old, new, error)
    skipped: list[tuple[str, str]] = field(default_factory=list)  # (path, reason)
    recovered: list[str] = field(default_factory=list)  # messages


def _check_log_location(conn: sqlite3.Connection, root: Path) -> None:
    """The undo log (this database) must be local: not inside a library folder.

    A library folder is any ``folders`` row (a directory a scan recorded;
    ``''`` is the root itself); while the library has none, the whole root
    counts. Previously the root was always a OneDrive folder, so "inside the
    root" was the rule. Since the root may be the user profile (after
    ``rebase-root``), a database in a repo under the profile is fine as long
    as it is not inside a folder the library is built from.
    """
    for row in conn.execute("PRAGMA database_list"):
        path = row[2]
        if not path:
            continue
        try:
            rel = db.to_rel_path(path, root).casefold()
        except ValueError:
            continue
        try:
            areas = [r[0].casefold() for r in conn.execute("SELECT rel_path FROM folders")]
        except sqlite3.Error:
            areas = []
        if not areas or any(a == "" or rel.startswith(a + "/") for a in areas):
            raise RenameError(
                f"The database {path} is inside the OneDrive root (in a library folder); "
                "the undo log must be local."
            )


class _Listings:
    """Directory listings taken once per batch and kept current for our own renames.

    Listing a folder for every op made a big batch quadratic. Each
    directory is listed once (names only, ``os.scandir``: nothing is opened);
    ``moved`` updates the copy after each rename this batch makes. The copy
    only answers name questions (exact case, look-alike names). Whether the
    source is still the recorded file and whether the target is free on disk
    are checked fresh per op (``_same_file``, ``os.path.lexists``), so changes
    made by others during the batch are still seen.
    """

    def __init__(self, root: Path) -> None:
        self.root = root
        # dir key -> {_name_key(name): {exact names}}, or None if unlistable
        self._dirs: dict[str, dict[str, set[str]] | None] = {}

    def _index(self, dir_rel: str) -> dict[str, set[str]] | None:
        key = dir_rel.casefold()
        if key not in self._dirs:
            names = _list_names(db.from_rel_path(dir_rel, self.root))
            index: dict[str, set[str]] | None = None
            if names is not None:
                index = {}
                for n in names:
                    index.setdefault(_name_key(n), set()).add(n)
            self._dirs[key] = index
        return self._dirs[key]

    def exact(self, rel: str) -> bool:
        """True if an entry with exactly this name (case included) was listed."""
        d, n = _split_rel(rel)
        index = self._index(d)
        return index is not None and n in index.get(_name_key(n), ())

    def alike(self, rel: str, besides: str | None = None) -> bool:
        """True if an entry other than ``besides`` has a look-alike name (case, NFC)."""
        d, n = _split_rel(rel)
        index = self._index(d)
        return index is not None and bool(index.get(_name_key(n), set()) - {besides})

    def moved(self, old_rel: str, new_rel: str) -> None:
        """Record a rename this batch made (files stay in their directory)."""
        d, old = _split_rel(old_rel)
        new = _split_rel(new_rel)[1]
        index = self._index(d)
        if index is None:
            return
        index.get(_name_key(old), set()).discard(old)
        index.setdefault(_name_key(new), set()).add(new)


def _same_file(row: sqlite3.Row, path: Path) -> str | None:
    """Why the file at ``path`` is not the one ``row`` records, or None.

    A file is identified by its library row plus the size and mtime recorded
    for it (a rename keeps both, but OneDrive later cuts a placeholder's mtime
    to whole seconds: ``db.same_mtime``). Uses a stat only: nothing is
    opened, so cloud-only files are not hydrated (as ``scan`` does with
    ``lexists``).
    """
    try:
        st = os.lstat(path)
    except OSError:
        return "not found on disk"
    if st.st_size != row["size"] or not db.same_mtime(row["mtime_ns"], st.st_mtime_ns):
        return "is not the file the library recorded (size or time differs; rescan first)"
    return None


def _target_taken(listings: _Listings, root: Path, old: str, new: str) -> bool:
    """True if renaming ``old`` to ``new`` could overwrite or shadow another entry.

    For a case-only rename only an entry with exactly the new name counts
    (on NTFS the source itself has the new name ignoring case). Otherwise
    the new path must not exist now (``lexists``: a fresh stat, ignoring case
    on NTFS) and no other listed entry may have a look-alike name.
    """
    if old.casefold() == new.casefold():
        return listings.exact(new)
    if os.path.lexists(db.from_rel_path(new, root)) and not _alias_of_source(
        listings, root, old, new
    ):
        return True
    return listings.alike(new, besides=_split_rel(old)[1])


def _alias_of_source(listings: _Listings, root: Path, old: str, new: str) -> bool:
    """True if ``new`` "exists" only as another spelling of the source ``old`` itself.

    A normalisation-insensitive file system (APFS on macOS) finds the NFD name
    ``Müller.pdf`` under its NFC spelling too, so renaming one spelling to the
    other would look like a taken target. It is the source itself when the
    listing has no entry with exactly the new name and a stat of both names
    gives the same file (a second hard link is a listed entry, so it still
    counts as taken). Stats only; nothing is opened. NTFS and ext4 keep the
    two spellings apart, so there the new name is never found this way.
    """
    if listings.exact(new):
        return False
    try:
        a = os.lstat(db.from_rel_path(old, root))
        b = os.lstat(db.from_rel_path(new, root))
    except OSError:
        return False
    return (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino)


def _other_row_alike(conn: sqlite3.Connection, rel: str, file_id: int | None) -> bool:
    """True if another library row has a look-alike non-ASCII path.

    ``files.rel_path`` is ``COLLATE NOCASE``, which folds ASCII only, so
    ``MÜLLER.pdf`` and ``Müller.pdf`` are not equal in SQL.
    """
    if rel.isascii():
        return False
    key = _name_key(rel)
    return any(
        row[0] != file_id and _name_key(row[1]) == key
        for row in conn.execute("SELECT id, rel_path FROM files WHERE rel_path GLOB '*[^ -~]*'")
    )


def _set_state(conn: sqlite3.Connection, op_id: int, state: str, error: str | None = None) -> None:
    conn.execute(
        f"UPDATE rename_ops SET state = ?, error = ?, updated_at = {_NOW} WHERE id = ?",
        (state, error, op_id),
    )


def _finish_op(conn: sqlite3.Connection, op: sqlite3.Row) -> None:
    """Record a completed rename: files.rel_path, op done, reverted op undone."""
    if op["file_id"] is not None:
        row = conn.execute(
            "SELECT rel_path FROM files WHERE id = ?", (op["file_id"],)
        ).fetchone()
        if row is not None and row["rel_path"].casefold() == op["old_rel_path"].casefold():
            db.update_file(conn, op["file_id"], rel_path=op["new_rel_path"])
    _set_state(conn, op["id"], "done")
    if op["reverts_op_id"] is not None:
        _set_state(conn, op["reverts_op_id"], "undone")


def recover_interrupted(conn: sqlite3.Connection, root: str | Path) -> list[str]:
    """Reconcile ``pending`` ops left by a crash with what is on disk.

    For each pending op: if only the new name exists the rename happened, so
    the op is completed (``files.rel_path`` updated, op ``done``); if only
    the old name exists it did not, so the op is ``failed``. If both or
    neither exist nothing is touched and the op is ``failed`` with a note.
    A file at the new name whose size or mtime differ from the library row
    is not the renamed file, so that op is ``failed`` too. A row that a
    scan already moved to the new name (``scan`` treats a pending op as a
    move) is accepted. Returns one message per op handled. Never renames
    anything. Each directory is listed once.

    Ops of a batch that is still running (``_batch_is_running``: another
    request or process is carrying it out) are not interrupted and are left
    alone. Each op is handled under the write lock and re-read first,
    so an op the running batch finished meanwhile is not touched.
    """
    ensure_schema(conn)
    root_path = Path(root)
    messages = []
    listings = _Listings(root_path)
    op_ids = [r[0] for r in conn.execute(
        "SELECT id FROM rename_ops WHERE state = 'pending' ORDER BY batch_id, seq"
    )]
    for op_id in op_ids:
        conn.execute("BEGIN IMMEDIATE")
        try:
            op = conn.execute("SELECT * FROM rename_ops WHERE id = ?", (op_id,)).fetchone()
            if op is None or op["state"] != "pending" or _batch_is_running(conn, op["batch_id"]):
                conn.rollback()
                continue
            message = _recover_op(conn, root_path, op, listings)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        messages.append(message)
    return messages


def _recover_op(
    conn: sqlite3.Connection, root: Path, op: sqlite3.Row, listings: _Listings
) -> str:
    """Reconcile one pending op of a dead batch (caller holds the write lock)."""
    old, new = op["old_rel_path"], op["new_rel_path"]
    # A case-only rename needs the exact name; otherwise NTFS rules apply.
    present = listings.exact if old.casefold() == new.casefold() else listings.alike
    old_there, new_there = present(old), present(new)
    label = f"{old} -> {new}"
    if new_there and not old_there and op["file_id"] is not None:
        row = conn.execute(
            "SELECT rel_path, size, mtime_ns FROM files WHERE id = ?", (op["file_id"],)
        ).fetchone()
        if row is not None and row["rel_path"].casefold() in (old.casefold(), new.casefold()):
            why = _same_file(row, db.from_rel_path(new, root))
            if why is not None:
                _set_state(conn, op["id"], "failed",
                           f"interrupted; the file at the new name {why}")
                return f"file at the new name {why}, left alone: {label}"
    if new_there and not old_there:
        try:
            # The failing statement is the first write, so nothing is left half-done.
            _finish_op(conn, op)
        except sqlite3.IntegrityError:
            _set_state(conn, op["id"], "failed",
                       "renamed on disk, but another library file has the new path")
            return f"renamed on disk but library not updated (rescan): {label}"
        return f"completed interrupted rename {label}"
    if old_there and not new_there:
        _set_state(conn, op["id"], "failed", "interrupted before the rename")
        return f"interrupted rename not done: {label}"
    note = "interrupted; both names exist" if old_there else "interrupted; neither name exists"
    _set_state(conn, op["id"], "failed", note)
    return f"{note}, left alone: {label}"


def _execute(
    conn: sqlite3.Connection,
    root: Path,
    ops: list[tuple[int | None, str, str, int | None]],
    kind: str,
    template: str | None,
    undoes: int | None,
    result: ApplyResult,
    listings: _Listings | None = None,
) -> None:
    """Log ``ops`` (file_id, old, new, reverts_op_id) as pending, then run them.

    A failure of one op (OSError, target taken, library changed) is recorded
    and the batch continues. Any other exception propagates and leaves the
    current op ``pending`` for ``recover_interrupted``. ``listings`` is the
    batch's directory cache (a new one if None).

    The batch records an owner and a heartbeat, and the owner is registered
    as running in this process until the loop ends, so a concurrent
    ``recover_interrupted`` leaves the not-yet-run ops alone.
    """
    if listings is None:
        listings = _Listings(root)
    with _running_owner() as owner:
        with conn:
            cur = conn.execute(
                "INSERT INTO rename_batches(kind, template, undoes_batch_id, owner, "
                f"heartbeat_at) VALUES (?, ?, ?, ?, {_NOW})",
                (kind, template, undoes, owner),
            )
            batch_id = int(cur.lastrowid)
            conn.executemany(
                "INSERT INTO rename_ops(batch_id, seq, file_id, old_rel_path, new_rel_path, "
                "reverts_op_id) VALUES (?, ?, ?, ?, ?, ?)",
                [(batch_id, seq, fid, old, new, rev)
                 for seq, (fid, old, new, rev) in enumerate(ops)],
            )
        result.batch_id = batch_id

        for op in conn.execute(
            "SELECT * FROM rename_ops WHERE batch_id = ? ORDER BY seq", (batch_id,)
        ).fetchall():
            old, new = op["old_rel_path"], op["new_rel_path"]
            error = _run_op(conn, root, op, listings)
            if error is not None:
                result.failed.append((old, new, error))
                continue
            result.done.append((old, new))


def _run_op(
    conn: sqlite3.Connection, root: Path, op: sqlite3.Row, listings: _Listings
) -> str | None:
    """Check, rename on disk and record one op; returns the error or None.

    The database write lock (``BEGIN IMMEDIATE``) is held from the pre-check
    until the op is recorded, so no other connection (a concurrent scan or
    watcher) can insert a row for the new path between the disk rename and
    the ``files.rel_path`` update, and the update cannot fail on a busy
    database after the disk has changed. The lock is held only for two stats
    and one ``os.rename`` (metadata only); directories are listed once per
    batch (``listings``).
    Any exception other than the handled ones rolls back and propagates,
    leaving the op ``pending`` for ``recover_interrupted``.
    The op is re-read under the lock: one that is no longer ``pending``
    (another connection's recovery took it) is not run again. Each op
    refreshes the batch's heartbeat.
    """
    old, new = op["old_rel_path"], op["new_rel_path"]
    conn.execute("BEGIN IMMEDIATE")
    try:
        now = conn.execute(
            "SELECT state, error FROM rename_ops WHERE id = ?", (op["id"],)
        ).fetchone()
        if now is None or now["state"] != "pending":
            conn.rollback()
            state = "gone" if now is None else f"{now['state']}: {now['error'] or ''}"
            return f"no longer pending ({state}); not run"
        _heartbeat(conn, "rename_batches", op["batch_id"])
        error = _precheck(conn, root, op, listings)
        if error is None:
            try:
                os.rename(db.from_rel_path(old, root), db.from_rel_path(new, root))
            except OSError as exc:
                error = f"{type(exc).__name__}: {exc.strerror or exc}"
            else:
                listings.moved(old, new)
        if error is None:
            try:
                _finish_op(conn, op)
            except sqlite3.IntegrityError:
                # Should not happen under the lock; if it does, put the name
                # back so disk and library agree, but never over another file.
                error = _revert_rename(root, old, new, listings)
        if error is not None:
            _set_state(conn, op["id"], "failed", error)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return error


def _revert_rename(root: Path, old: str, new: str, listings: _Listings) -> str:
    """Rename ``new`` back to ``old`` if that overwrites nothing; returns the op error."""
    old_abs, new_abs = db.from_rel_path(old, root), db.from_rel_path(new, root)
    if _target_taken(listings, root, new, old):
        return (
            "renamed on disk, but another library file has the new path and the old "
            "name is taken; left as is (rescan)"
        )
    try:
        os.rename(new_abs, old_abs)
    except OSError as exc:
        return (
            "renamed on disk, but another library file has the new path and renaming "
            f"back failed ({type(exc).__name__}: {exc.strerror or exc}); left as is (rescan)"
        )
    listings.moved(new, old)
    return "another library file took the new path; rename reverted"


def _precheck(
    conn: sqlite3.Connection, root: Path, op: sqlite3.Row, listings: _Listings
) -> str | None:
    """Return why ``op`` must not run now, or None. Opens no file.

    The source must still be the file the library recorded: same row, same
    exact name, and the same size and mtime on disk. The target must be
    free on disk and in the library.
    """
    old, new = op["old_rel_path"], op["new_rel_path"]
    row = None
    if op["file_id"] is not None:
        row = conn.execute(
            "SELECT rel_path, size, mtime_ns FROM files WHERE id = ?", (op["file_id"],)
        ).fetchone()
        if row is None:
            return "file is no longer in the library"
        if row["rel_path"] != old:
            return f"library path changed to {row['rel_path']}"
    other = conn.execute(
        "SELECT id FROM files WHERE rel_path = ? AND id IS NOT ?", (new, op["file_id"])
    ).fetchone()
    if other is not None or _other_row_alike(conn, new, op["file_id"]):
        return "target name is used by another library file"
    if not listings.exact(old):
        return "source file not found on disk"
    if row is not None:
        why = _same_file(row, db.from_rel_path(old, root))
        if why is not None:
            return f"source file {why}"
    if _target_taken(listings, root, old, new):
        return "target exists on disk; not overwriting"
    return None


def apply_plan(conn: sqlite3.Connection, root: str | Path, plan: RenamePlan) -> ApplyResult:
    """Carry out the ``rename`` entries of a plan; returns what happened.

    First reconciles any interrupted earlier batch (``recover_interrupted``).
    Each entry is re-checked right before its rename (source still at the
    planned path in the library and on disk, target still free); entries
    that fail are logged as failed and the rest continue. Creates no batch
    if there is nothing to rename.
    """
    root_path = Path(root)
    ensure_schema(conn)
    _check_log_location(conn, root_path)
    result = ApplyResult(recovered=recover_interrupted(conn, root_path))
    result.skipped = [(e.old_rel_path, e.reason) for e in plan.skipped]
    ops = [(e.file_id, e.old_rel_path, e.new_rel_path, None) for e in plan.renames]
    if ops:
        _execute(conn, root_path, ops, "rename", plan.template, None, result)
    return result


def last_undoable_batch(conn: sqlite3.Connection) -> int | None:
    """Id of the newest forward batch that still has done ops, or None.

    A ``rename`` batch goes forward; an ``undo`` batch goes the opposite way
    of the batch it undoes, so a redo (an undo of an undo) goes forward
    again. Plain undo therefore reverts the latest rename or redo, and
    repeated plain undos walk back through history without redoing.
    """
    ensure_schema(conn)
    forward: dict[int, bool] = {}
    for batch_id, kind, undoes in conn.execute(
        "SELECT id, kind, undoes_batch_id FROM rename_batches ORDER BY id"
    ):
        forward[batch_id] = kind == "rename" or not forward.get(undoes, True)
    with_done = {
        r[0] for r in conn.execute("SELECT DISTINCT batch_id FROM rename_ops WHERE state = 'done'")
    }
    candidates = [b for b, fwd in forward.items() if fwd and b in with_done]
    return max(candidates) if candidates else None


def undo_batch(
    conn: sqlite3.Connection, root: str | Path, batch_id: int | None = None
) -> ApplyResult:
    """Rename the done ops of a batch back to their old names.

    ``batch_id`` None means the newest rename (or redo) batch with anything
    left to undo (``last_undoable_batch``; repeated undos walk back through
    history); an ``undo`` batch id can be given to redo. The reversal is its
    own logged batch. An op is skipped (reported, nothing touched) if the
    file's library path or disk name changed since, if the file at the new
    name is not the one the library recorded (size/mtime), or if its old
    name is taken again. Raises RenameError if there is nothing to undo.
    """
    root_path = Path(root)
    ensure_schema(conn)
    _check_log_location(conn, root_path)
    recovered = recover_interrupted(conn, root_path)
    if batch_id is None:
        batch_id = last_undoable_batch(conn)
        if batch_id is None:
            raise RenameError("Nothing to undo")
    batch = conn.execute("SELECT * FROM rename_batches WHERE id = ?", (batch_id,)).fetchone()
    if batch is None:
        raise RenameError(f"No rename batch {batch_id}")
    done = conn.execute(
        "SELECT * FROM rename_ops WHERE batch_id = ? AND state = 'done' ORDER BY seq DESC",
        (batch_id,),
    ).fetchall()
    if not done:
        raise RenameError(f"Batch {batch_id} has nothing left to undo")

    result = ApplyResult(recovered=recovered)
    listings = _Listings(root_path)
    ops = []
    for op in done:
        reason = _undo_blocker(conn, root_path, op, listings)
        if reason is not None:
            result.skipped.append((op["new_rel_path"], reason))
            continue
        ops.append((op["file_id"], op["new_rel_path"], op["old_rel_path"], op["id"]))
    if ops:
        _execute(conn, root_path, ops, "undo", None, batch_id, result, listings)
    return result


def _undo_blocker(
    conn: sqlite3.Connection, root: Path, op: sqlite3.Row, listings: _Listings
) -> str | None:
    """Why a done op cannot be reversed safely, or None."""
    if op["file_id"] is None:
        return "file is no longer in the library"
    row = conn.execute(
        "SELECT rel_path, size, mtime_ns FROM files WHERE id = ?", (op["file_id"],)
    ).fetchone()
    if row is None:
        return "file is no longer in the library"
    old, new = op["old_rel_path"], op["new_rel_path"]
    if row["rel_path"] != new:
        return f"renamed again since (now {row['rel_path']})"
    if not listings.exact(new):
        return "renamed file not found on disk"
    why = _same_file(row, db.from_rel_path(new, root))
    if why is not None:
        return f"the file at the new name {why}; not renaming it"
    if _target_taken(listings, root, new, old):
        return "original name is taken again; not overwriting"
    return None


def list_batches(conn: sqlite3.Connection, limit: int = 20) -> list[dict[str, Any]]:
    """Newest batches first with per-state op counts (for display)."""
    ensure_schema(conn)
    rows = conn.execute(
        "SELECT b.id, b.kind, b.template, b.undoes_batch_id, b.created_at, "
        "sum(o.state = 'done') AS done, sum(o.state = 'failed') AS failed, "
        "sum(o.state = 'undone') AS undone, sum(o.state = 'pending') AS pending "
        "FROM rename_batches b LEFT JOIN rename_ops o ON o.batch_id = b.id "
        "GROUP BY b.id ORDER BY b.id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return [dict(r) for r in rows]


# --------------------------------------------------------------------------
# Text output and CLI
# --------------------------------------------------------------------------


def format_plan(plan: RenamePlan) -> str:
    """Human-readable dry-run listing."""
    lines = [f"Template: {plan.template} ({plan.pattern})"]
    for e in plan.entries:
        if e.action == "rename":
            note = " [case only]" if e.case_only else ""
            note += f" [{e.reason}]" if e.reason else ""
            lines.append(f"  {e.old_rel_path}\n    -> {e.new_rel_path}{note}")
        elif e.action == "skip":
            lines.append(f"  SKIP {e.old_rel_path}: {e.reason}")
    same = sum(e.action == "same" for e in plan.entries)
    lines.append(
        f"{len(plan.renames)} to rename, {same} already named, "
        f"{len(plan.skipped)} skipped, {len(plan.collisions)} with a suffix"
    )
    return "\n".join(lines)


def format_result(result: ApplyResult, verb: str = "renamed") -> str:
    """Human-readable outcome of an apply or undo."""
    lines = list(result.recovered)
    lines += [f"  {old} -> {new}" for old, new in result.done]
    lines += [f"  FAILED {old} -> {new}: {err}" for old, new, err in result.failed]
    lines += [f"  SKIPPED {path}: {reason}" for path, reason in result.skipped]
    batch = f" (batch {result.batch_id})" if result.batch_id is not None else ""
    lines.append(
        f"{len(result.done)} {verb}, {len(result.failed)} failed, "
        f"{len(result.skipped)} skipped{batch}"
    )
    return "\n".join(lines)


def add_rename_parser(sub: Any) -> None:
    """Register the ``rename`` sub-command on an argparse sub-parser group."""
    cmd = sub.add_parser(
        "rename", help="rename PDFs from their metadata (dry run unless --apply)"
    )
    mode = cmd.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="show the plan only (default)")
    mode.add_argument("--apply", action="store_true", help="rename the files and log it")
    mode.add_argument(
        "--undo", nargs="?", type=int, const=0, default=None, metavar="BATCH",
        help="undo the last rename batch (or batch BATCH)",
    )
    cmd.add_argument(
        "--template", default=DEFAULT_TEMPLATE,
        help=f"{' | '.join(TEMPLATES)} | pattern with "
        + " ".join("{" + p + "}" for p in PLACEHOLDERS),
    )
    cmd.add_argument("--ids", default=None, help="comma-separated item ids (default: all)")
    cmd.add_argument("--config", type=Path, default=None, help="path to config.local.toml")


def cmd_rename(args: argparse.Namespace) -> int:
    """Run ``rename``; returns 0, 1 if any rename failed or was skipped, 2 for bad input.

    A skipped op (``--apply`` or ``--undo``) was refused by a safety check
    (file changed on disk, target taken, ...), so it was not done either.
    """
    from refdiver.config import ConfigError, load_config

    try:
        config = load_config(args.config)
        ids = [int(p) for p in args.ids.split(",") if p.strip()] if args.ids else None
    except (ConfigError, ValueError) as exc:
        print(f"refdiver: {exc}", file=sys.stderr)
        return 2
    conn = db.open_db(config.db_path)
    try:
        ensure_schema(conn)
        if args.undo is not None:
            result = undo_batch(conn, config.onedrive_root, args.undo or None)
            print(format_result(result, "restored"))
            return 1 if result.failed or result.skipped else 0
        plan = plan_renames(conn, config.onedrive_root, args.template, item_ids=ids)
        print(format_plan(plan))
        if not args.apply:
            print("Dry run: nothing was changed. Use --apply to rename.")
            return 0
        result = apply_plan(conn, config.onedrive_root, plan)
        print(format_result(result))
        return 1 if result.failed or result.skipped else 0
    except RenameError as exc:
        print(f"refdiver: {exc}", file=sys.stderr)
        return 2
    finally:
        conn.close()
