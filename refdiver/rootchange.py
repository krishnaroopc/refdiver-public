"""Move the library root up a level: prefix every stored path. No CLI code.

Stored paths are relative to ``onedrive_root``. When the root becomes a folder
that contains the old root, every stored path must get the old root's path
relative to the new root (``prefix``) in front of it. ``plan_rebase`` is the
dry run, ``apply_rebase`` carries it out, ``unrebase`` strips the prefix again.

Which columns hold paths is DISCOVERED, not assumed: ``check_path_columns``
scans every table in ``sqlite_master`` for path-like column names
(``_PATH_LIKE``) and refuses unless each one is either rewritten
(``REWRITTEN_COLUMNS``) or deliberately left alone (``NOT_REWRITTEN``):

- ``files.rel_path``, ``rename_ops.old_rel_path`` / ``new_rel_path`` and
  ``dup_ops.rel_path`` become ``prefix + "/" + value``.
- ``folders.rel_path``: the root folder row ``""`` becomes ``prefix``, every
  other row ``prefix + "/" + value``. The root row's ``name`` (``""``, shown as
  "(root)") becomes the prefix's last segment, which is what
  ``db.get_or_create_folder`` gives a folder with that path; ``rebase_log``
  records the row so ``unrebase`` can put ``""`` back.
- ``dup_ops.file_row`` (JSON copy of a ``files`` row): only its ``rel_path``
  key is rewritten; every other key and the key order stay as they were.
- Not rewritten: ``dup_ops.quarantine_rel`` and ``dup_batches.quarantine_dir``,
  which only old versions (quarantine folder, since replaced by the Recycle
  Bin) filled in; the folder they name does not move.

Idempotence: each applied prefix is recorded in a small ``rebase_log`` table
(created on first apply, like the rename / duplicate logs create their own
tables, so ``db.SCHEMA_VERSION`` is unchanged). ``apply_rebase`` refuses if the
latest recorded rebase has the same prefix, or if every ``files`` row already
starts with it; ``unrebase`` only strips the prefix of the latest recorded
rebase and removes that record. Running apply twice never double-prefixes.

Safety: the prefix is validated before anything is touched (schema CHECKs:
no ``:``, no backslash, no leading ``/``; also no ``..`` / ``.`` segment, no
control character, no ``.refdiver-trash`` segment, which the scan skips).
``apply_rebase`` takes the write lock, writes a checked backup with the
``folderremove`` helper (``<stem>.bak-YYYYMMDD-HHMMSS.sqlite``, newest
``KEEP_BACKUPS`` kept), then rewrites everything in ONE transaction and
verifies it (every rewritten value, every table's row count); any error rolls
back and the backup stays. Path columns are not in ``items_fts`` and no
trigger may exist on a rewritten table (checked), so the search index is not
touched. The module never opens, moves or deletes a file; the plan only asks
``os.path.exists`` (no read, so no OneDrive hydration); the only files deleted
are older backups (``folderremove.prune_backups``).

``run_rebase`` (at the end of the module) is what ``python -m refdiver
rebase-root`` calls: it works out the prefix from the config's root and the new
root, then carries out the DB rewrite and the config edit in a safe order.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from refdiver import db, folderremove, watchcfg
from refdiver.config import DEFAULT_CONFIG_PATH, ConfigError, load_config
from refdiver.scan import QUARANTINE_DIR_NAME

KEEP_BACKUPS = folderremove.KEEP_BACKUPS
MAX_SAMPLES = 3

# (table, column) pairs whose values are prefixed.
REWRITTEN_COLUMNS: tuple[tuple[str, str], ...] = (
    ("files", "rel_path"),
    ("folders", "rel_path"),
    ("rename_ops", "old_rel_path"),
    ("rename_ops", "new_rel_path"),
    ("dup_ops", "rel_path"),
    ("dup_ops", "file_row"),
)

# Path-like columns that are deliberately left alone, with the reason.
NOT_REWRITTEN: dict[tuple[str, str], str] = {
    ("dup_ops", "quarantine_rel"): "relative to the batch's quarantine folder, which does not move",
    ("dup_batches", "quarantine_dir"): "absolute quarantine folder; a root change does not move it",
    ("rebase_log", "prefix"): "this module's own record of applied prefixes",
}

# Column names that may hold a path. Deliberately broad: a match that is in
# neither list above makes ``check_path_columns`` refuse.
_PATH_LIKE = re.compile(
    r"path|(?:^|_)rel(?:$|_)|(?:^|_)dir(?:$|_)|folder(?!_id$)|file_row|prefix",
    re.IGNORECASE,
)

_JSON_COLUMNS = frozenset({("dup_ops", "file_row")})
_ROOT_ALLOWED = frozenset({("folders", "rel_path")})
# Columns with a UNIQUE constraint: rows are updated one by one in an order
# that never collides (see ``_ordered``).
_UNIQUE_COLUMNS = frozenset({("files", "rel_path"), ("folders", "rel_path")})

_NOW = "strftime('%Y-%m-%dT%H:%M:%SZ', 'now')"

REBASE_LOG_SQL = f"""
CREATE TABLE IF NOT EXISTS rebase_log (
    id              INTEGER PRIMARY KEY,
    -- The prefix added to every stored path (old root relative to new root).
    prefix          TEXT NOT NULL,
    -- The folders row that was the root ('') and got the prefix's last
    -- segment as its name; NULL if there was none.
    root_folder_id  INTEGER,
    applied_at      TEXT NOT NULL DEFAULT ({_NOW})
)
"""


class RootChangeError(Exception):
    """The rebase was refused or failed; nothing in the library changed."""


@dataclass(frozen=True)
class ColumnCount:
    """How many values of one column are (or would be) rewritten."""

    table: str
    column: str
    rows: int


@dataclass(frozen=True)
class RebasePlan:
    """What ``apply_rebase`` would do. Nothing has been changed."""

    prefix: str
    columns: tuple[ColumnCount, ...]
    samples: tuple[tuple[str, str], ...]          # (before, after), up to MAX_SAMPLES
    not_rewritten: tuple[tuple[str, str, str], ...]  # (table, column, why) present in the DB
    root_folder_row: bool                          # a folders row '' exists (becomes prefix)
    files_total: int
    blocked: str | None = None                     # why apply_rebase would refuse, or None
    new_root: str | None = None
    files_resolved: int | None = None              # files rows existing under new_root
    missing_samples: tuple[str, ...] = ()          # rewritten paths not found under new_root

    @property
    def total_rows(self) -> int:
        return sum(c.rows for c in self.columns)

    @property
    def files_missing(self) -> int | None:
        if self.files_resolved is None:
            return None
        return self.files_total - self.files_resolved


@dataclass(frozen=True)
class RebaseResult:
    """What ``apply_rebase`` or ``unrebase`` did."""

    prefix: str
    columns: tuple[ColumnCount, ...]
    backup_path: Path | None                       # None for unrebase
    pruned_backups: tuple[Path, ...] = ()
    prune_errors: tuple[str, ...] = ()

    @property
    def total_rows(self) -> int:
        return sum(c.rows for c in self.columns)


# --------------------------------------------------------------------------
# Prefix and schema checks
# --------------------------------------------------------------------------


def validate_prefix(prefix: str) -> str:
    """Return ``prefix`` if it can be put in front of every stored path.

    It must already be in stored form (``db.normalize_rel_path`` gives it back
    unchanged: forward slashes, no leading or trailing slash, no empty, ``.``
    or ``..`` segment, no drive letter or ``:``), contain no control
    character and no ``.refdiver-trash`` segment (the scan never enters such
    a folder, so every file would look gone). Raises RootChangeError.
    """
    if not isinstance(prefix, str):
        raise RootChangeError("The prefix must be a string")
    try:
        normal = db.normalize_rel_path(prefix)
    except ValueError as exc:
        raise RootChangeError(f"Bad prefix: {exc}") from None
    if normal != prefix:
        raise RootChangeError(
            f"Bad prefix {prefix!r}: use forward slashes, no leading or trailing slash "
            "and no empty or '.' segment"
        )
    if any(ord(c) < 32 or ord(c) == 127 for c in prefix):
        raise RootChangeError("Bad prefix: it contains a control character")
    if any(part.casefold() == QUARANTINE_DIR_NAME for part in prefix.split("/")):
        raise RootChangeError(
            f"Bad prefix: a {QUARANTINE_DIR_NAME} folder is never scanned, so the library "
            "cannot live inside one"
        )
    return prefix


def _tables(conn: sqlite3.Connection) -> list[str]:
    return [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    quoted = '"' + table.replace('"', '""') + '"'
    return [r[1] for r in conn.execute(f"PRAGMA table_info({quoted})")]


def find_path_columns(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    """Every (table, column) in the database whose name looks like it holds a path."""
    return [
        (table, column)
        for table in _tables(conn)
        for column in _columns(conn, table)
        if _PATH_LIKE.search(column)
    ]


def check_path_columns(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    """The rewritten columns present in this database, after checking the schema.

    Raises RootChangeError if a path-like column is neither rewritten nor
    known to be left alone (a new path column this module does not handle),
    or if a trigger exists on a table whose paths are rewritten (its effect
    on the rewrite would be unknown).
    """
    found = find_path_columns(conn)
    unknown = [tc for tc in found if tc not in REWRITTEN_COLUMNS and tc not in NOT_REWRITTEN]
    if unknown:
        names = ", ".join(f"{t}.{c}" for t, c in unknown)
        raise RootChangeError(
            f"The database has path column(s) this version does not know how to move: {names}"
        )
    present = [tc for tc in REWRITTEN_COLUMNS if tc in found]
    tables = sorted({t for t, _ in present})
    if tables:
        marks = ", ".join("?" for _ in tables)
        triggers = [r[0] for r in conn.execute(
            f"SELECT name FROM sqlite_master WHERE type = 'trigger' AND tbl_name IN ({marks})",
            tables,
        )]
        if triggers:
            raise RootChangeError(
                "Unexpected trigger(s) on a table whose paths would be rewritten: "
                + ", ".join(sorted(triggers))
            )
    return present


# --------------------------------------------------------------------------
# Value mapping
# --------------------------------------------------------------------------


def _fold(text: str) -> str:
    return folderremove._fold(text)


def _has_prefix(value: str, prefix: str) -> bool:
    """True if ``value`` is under ``prefix`` (case-insensitive like the schema)."""
    n = len(prefix)
    return len(value) > n and value[n] == "/" and _fold(value[:n]) == _fold(prefix)


def _add(value: str, prefix: str, where: str, *, allow_root: bool) -> str:
    if value == "":
        if not allow_root:
            raise RootChangeError(f"Unexpected empty path in {where}; not guessing what it means")
        return prefix
    return f"{prefix}/{value}"


def _strip(value: str, prefix: str, where: str, *, allow_root: bool) -> str:
    if allow_root and _fold(value) == _fold(prefix):
        return ""
    if not _has_prefix(value, prefix):
        raise RootChangeError(
            f"{where} does not start with the prefix {prefix!r}; cannot strip it"
        )
    return value[len(prefix) + 1:]


def _map_json(raw: str, prefix: str, where: str, forward: bool) -> str | None:
    """New JSON text with only ``rel_path`` mapped, or None if there is none."""
    try:
        data = json.loads(raw)
    except ValueError:
        raise RootChangeError(f"{where} is not valid JSON; not guessing what it holds") from None
    if not isinstance(data, dict):
        raise RootChangeError(f"{where} is not a JSON object; not guessing what it holds")
    rel = data.get("rel_path")
    if rel is None:
        return None
    if not isinstance(rel, str):
        raise RootChangeError(f"{where} has a rel_path that is not text")
    fn = _add if forward else _strip
    data["rel_path"] = fn(rel, prefix, where + " rel_path", allow_root=False)
    # Same serialisation as duplicates.py writes it (json.dumps defaults);
    # dict order is kept, so only the rel_path value changes.
    return json.dumps(data)


@dataclass
class _Rewrite:
    table: str
    column: str
    updates: list[tuple[int, Any, Any]]   # (id, old, new), in the order to apply
    expected: dict[int, Any]              # id -> value after the rewrite (every row)


def _ordered(updates: list[tuple[int, Any, Any]], forward: bool) -> list[tuple[int, Any, Any]]:
    """Order that never makes a UNIQUE column collide mid-way.

    Forward (``r -> P/r``, longer): longest first. A target ``P/r`` could only
    equal a value not yet rewritten if that value were longer than ``r``,
    and those were all rewritten already. Backward (shorter): shortest first,
    by the mirror argument. NOCASE folds ASCII only, so equal-ignoring-case
    values have equal lengths.
    """
    return sorted(updates, key=lambda u: (len(u[1]), u[0]), reverse=forward)


def _plan_rewrites(
    conn: sqlite3.Connection, prefix: str, columns: list[tuple[str, str]], forward: bool
) -> list[_Rewrite]:
    """Every value change of a rebase (or its reverse). Reads only; may raise."""
    rewrites = []
    for table, column in columns:
        updates: list[tuple[int, Any, Any]] = []
        expected: dict[int, Any] = {}
        for row_id, value in conn.execute(f"SELECT id, {column} FROM {table} ORDER BY id"):
            expected[row_id] = value
            if value is None:
                continue
            where = f"{table}.{column} (id {row_id})"
            if not isinstance(value, str):
                raise RootChangeError(f"{where} is not text; not guessing what it holds")
            if (table, column) in _JSON_COLUMNS:
                new = _map_json(value, prefix, where, forward)
                if new is None:
                    continue
            else:
                fn = _add if forward else _strip
                new = fn(value, prefix, where, allow_root=(table, column) in _ROOT_ALLOWED)
            updates.append((row_id, value, new))
            expected[row_id] = new
        if (table, column) in _UNIQUE_COLUMNS:
            updates = _ordered(updates, forward)
        rewrites.append(_Rewrite(table, column, updates, expected))
    return rewrites


# --------------------------------------------------------------------------
# Guards
# --------------------------------------------------------------------------


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone() is not None


def _latest_rebase(conn: sqlite3.Connection) -> tuple[int, str, int | None, str] | None:
    """(id, prefix, root_folder_id, applied_at) of the newest recorded rebase, or None."""
    if not _table_exists(conn, "rebase_log"):
        return None
    row = conn.execute(
        "SELECT id, prefix, root_folder_id, applied_at FROM rebase_log ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return None if row is None else (row[0], row[1], row[2], row[3])


def _pending_ops(conn: sqlite3.Connection) -> str | None:
    for table, what in (("rename_ops", "rename"), ("dup_ops", "duplicate removal")):
        if _table_exists(conn, table):
            n = conn.execute(f"SELECT count(*) FROM {table} WHERE state = 'pending'").fetchone()[0]
            if n:
                return (
                    f"A {what} batch is running or was interrupted ({n} pending step(s)). "
                    "Let it finish, or start and stop the server once so it is recovered, "
                    "then try again."
                )
    return None


def _apply_blocker(conn: sqlite3.Connection, prefix: str) -> str | None:
    """Why ``apply_rebase`` must refuse now, or None."""
    pending = _pending_ops(conn)
    if pending:
        return pending
    latest = _latest_rebase(conn)
    if latest is not None and _fold(latest[1]) == _fold(prefix):
        return (
            f"The library paths already have the prefix {latest[1]!r} (applied {latest[3]}); "
            "running the rebase again would add it twice"
        )
    rels = [r[0] for r in conn.execute("SELECT rel_path FROM files")]
    if rels and all(_has_prefix(r, prefix) for r in rels):
        return (
            f"Every library file path already starts with {prefix!r}; it looks like the "
            "rebase was already applied, so it is not applied again"
        )
    return None


def _counts(rewrites: list[_Rewrite]) -> tuple[ColumnCount, ...]:
    return tuple(ColumnCount(r.table, r.column, len(r.updates)) for r in rewrites)


def _root_folder(conn: sqlite3.Connection) -> tuple[int, str] | None:
    row = conn.execute("SELECT id, name FROM folders WHERE rel_path = ''").fetchone()
    return None if row is None else (row[0], row[1])


# --------------------------------------------------------------------------
# Plan
# --------------------------------------------------------------------------


def plan_rebase(
    conn: sqlite3.Connection, prefix: str, *, new_root: str | Path | None = None
) -> RebasePlan:
    """Dry run: what prefixing every stored path with ``prefix`` would change.

    Reads only the database (it creates nothing, not even ``rebase_log``).
    With ``new_root``, also counts how many ``files`` rows would resolve to an
    existing path under it (``os.path.exists`` only: no file is opened or
    read, so cloud-only files are not downloaded). Raises RootChangeError for
    a bad prefix, an unknown path column or a value whose meaning is unclear;
    ``blocked`` says why ``apply_rebase`` would refuse right now.
    """
    validate_prefix(prefix)
    columns = check_path_columns(conn)
    blocked = _apply_blocker(conn, prefix)
    rewrites = _plan_rewrites(conn, prefix, columns, forward=True)
    by_col = {(r.table, r.column): r for r in rewrites}

    samples: list[tuple[str, str]] = []
    for key in (("files", "rel_path"), ("folders", "rel_path"), ("rename_ops", "old_rel_path"),
                ("dup_ops", "rel_path")):
        rw = by_col.get(key)
        if rw is None:
            continue
        for _, old, new in sorted(rw.updates):
            if len(samples) >= MAX_SAMPLES:
                break
            samples.append((old, new))

    files = by_col.get(("files", "rel_path"))
    files_total = len(files.expected) if files else 0
    resolved: int | None = None
    missing: list[str] = []
    if new_root is not None:
        resolved = 0
        for _, _, new in sorted(files.updates) if files else []:
            if os.path.exists(db.from_rel_path(new, new_root)):
                resolved += 1
            elif len(missing) < MAX_SAMPLES:
                missing.append(new)

    present = set(find_path_columns(conn))
    return RebasePlan(
        prefix=prefix,
        columns=_counts(rewrites),
        samples=tuple(samples),
        not_rewritten=tuple(
            (t, c, why) for (t, c), why in NOT_REWRITTEN.items() if (t, c) in present
        ),
        root_folder_row=("folders", "rel_path") in by_col and _root_folder(conn) is not None,
        files_total=files_total,
        blocked=blocked,
        new_root=None if new_root is None else os.fspath(new_root),
        files_resolved=resolved,
        missing_samples=tuple(missing),
    )


# --------------------------------------------------------------------------
# Apply and reverse
# --------------------------------------------------------------------------


def _row_counts(conn: sqlite3.Connection) -> dict[str, int]:
    return {
        t: conn.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0]
        for t in _tables(conn) if t != "rebase_log"
    }


def _write_column(conn: sqlite3.Connection, rw: _Rewrite) -> None:
    conn.executemany(
        f"UPDATE {rw.table} SET {rw.column} = ? WHERE id = ?",
        [(new, row_id) for row_id, _, new in rw.updates],
    )


def _verify(conn: sqlite3.Connection, rewrites: list[_Rewrite], counts: dict[str, int]) -> None:
    """Check the rewrite inside the transaction; RootChangeError makes it roll back."""
    for rw in rewrites:
        now = dict(conn.execute(f"SELECT id, {rw.column} FROM {rw.table}").fetchall())
        if now != rw.expected:
            raise RootChangeError(f"{rw.table}.{rw.column} does not hold the expected values")
    if _row_counts(conn) != counts:
        raise RootChangeError("a table's row count changed during the rebase")


def _check_conn(conn: sqlite3.Connection) -> None:
    if conn.in_transaction:
        raise RootChangeError("The connection has an open transaction")
    if conn.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        raise RootChangeError("Foreign keys are off on this connection")


def apply_rebase(
    conn: sqlite3.Connection,
    db_path: str | Path,
    prefix: str,
    *,
    keep_backups: int = KEEP_BACKUPS,
) -> RebaseResult:
    """Back up the database, then prefix every stored path in one transaction.

    Order, under the write lock (``BEGIN IMMEDIATE``): the prefix and the
    schema are checked and the plan recomputed; refused (RootChangeError,
    nothing written, no backup) if ``plan_rebase`` would be blocked; then a
    checked backup ``<stem>.bak-YYYYMMDD-HHMMSS.sqlite`` is written next to
    the database, every path column is rewritten, the result verified and
    the prefix recorded in ``rebase_log``. Any error rolls the whole
    transaction back; the backup stays. After the commit, backups beyond the
    ``keep_backups`` newest are deleted. ``conn`` must have no open
    transaction and foreign keys on (``db.connect``).
    """
    try:
        path = folderremove._check_db_path(conn, db_path)
    except folderremove.FolderRemoveError as exc:
        raise RootChangeError(str(exc)) from None
    _check_conn(conn)
    validate_prefix(prefix)

    conn.execute("BEGIN IMMEDIATE")
    try:
        columns = check_path_columns(conn)
        blocked = _apply_blocker(conn, prefix)
        if blocked is not None:
            raise RootChangeError(blocked)
        rewrites = _plan_rewrites(conn, prefix, columns, forward=True)
        root_row = _root_folder(conn) if ("folders", "rel_path") in columns else None
        counts = _row_counts(conn)
        try:
            backup = folderremove._write_backup(path)
        except folderremove.FolderRemoveError as exc:
            raise RootChangeError(str(exc)) from None
        for rw in rewrites:
            _write_column(conn, rw)
        renamed_root: int | None = None
        if root_row is not None and root_row[1] == "":
            conn.execute(
                "UPDATE folders SET name = ? WHERE id = ?",
                (prefix.rsplit("/", 1)[-1], root_row[0]),
            )
            renamed_root = root_row[0]
        _verify(conn, rewrites, counts)
        conn.execute(REBASE_LOG_SQL)
        conn.execute(
            "INSERT INTO rebase_log(prefix, root_folder_id) VALUES (?, ?)", (prefix, renamed_root)
        )
        conn.commit()
    except BaseException:
        conn.rollback()
        raise

    pruned, errors = folderremove.prune_backups(path, keep_backups, protect=[backup])
    return RebaseResult(
        prefix=prefix,
        columns=_counts(rewrites),
        backup_path=backup,
        pruned_backups=tuple(pruned),
        prune_errors=tuple(errors),
    )


def unrebase(conn: sqlite3.Connection, prefix: str) -> RebaseResult:
    """Strip ``prefix`` from every stored path again (the reverse of ``apply_rebase``).

    Only the latest recorded rebase can be reversed, and only if every
    rewritten value still starts with its prefix (case-insensitive); the
    rebase record is removed, so ``unrebase(apply_rebase(x))`` gives ``x``
    back. One transaction, verified like the apply; no backup of its own (the
    apply's backup holds the state before). Raises RootChangeError and
    changes nothing if any of this does not hold.
    """
    _check_conn(conn)
    validate_prefix(prefix)
    conn.execute("BEGIN IMMEDIATE")
    try:
        columns = check_path_columns(conn)
        latest = _latest_rebase(conn)
        if latest is None:
            raise RootChangeError("No rebase is recorded in this database; nothing to reverse")
        if latest[1] != prefix:
            raise RootChangeError(
                f"The latest recorded rebase used the prefix {latest[1]!r}, not {prefix!r}; "
                "only the latest rebase can be reversed"
            )
        pending = _pending_ops(conn)
        if pending:
            raise RootChangeError(pending)
        rewrites = _plan_rewrites(conn, prefix, columns, forward=False)
        counts = _row_counts(conn)
        for rw in rewrites:
            _write_column(conn, rw)
        if latest[2] is not None:
            conn.execute(
                "UPDATE folders SET name = '' WHERE id = ? AND rel_path = ''", (latest[2],)
            )
        _verify(conn, rewrites, counts)
        conn.execute("DELETE FROM rebase_log WHERE id = ?", (latest[0],))
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return RebaseResult(prefix=prefix, columns=_counts(rewrites), backup_path=None)


# --------------------------------------------------------------------------
# Orchestration: the rebase-root command
# --------------------------------------------------------------------------

BUSY_TIMEOUT_MS = 500
_BUSY_MESSAGE = (
    "The database is busy (another process holds a write lock). "
    "Stop the server and `watch` first, then try again."
)


@dataclass(frozen=True)
class RebaseRun:
    """What ``run_rebase`` did (or, for a dry run, would do). ``lines`` is the report to print."""

    prefix: str
    dry_run: bool
    lines: tuple[str, ...]
    plan: RebasePlan
    watched_folders: tuple[str, ...]
    blocked: str | None = None                     # dry run only: why the apply would refuse
    backup_path: Path | None = None                # apply only


def compute_prefix(old_root: str | Path, new_root: str | Path) -> str:
    """The old root's folder relative to ``new_root``: forward slashes, on-disk case.

    Both roots are resolved (links and 8.3 short names followed, which also
    gives the real upper / lower case) and compared case-insensitively. Raises
    RootChangeError if ``new_root`` is not an absolute existing folder, is the
    old root itself, or does not contain it (another drive, or a sibling).
    """
    text = os.fspath(new_root)
    if not text.strip() or not Path(text).is_absolute():
        raise RootChangeError("The new root must be an absolute path.")
    try:
        new_real = Path(text).resolve(strict=True)
        old_real = Path(old_root).resolve(strict=True)
        is_dir = new_real.is_dir()
    except (OSError, RuntimeError):
        raise RootChangeError(
            "The new root and the current root must both be existing folders."
        ) from None
    if not is_dir:
        raise RootChangeError("The new root must be an existing folder, not a file.")
    new_parts = [_fold(p) for p in new_real.parts]
    old_parts = [_fold(p) for p in old_real.parts]
    if old_parts == new_parts:
        raise RootChangeError(
            "The new root is the current root: nothing to do (already rebased?)."
        )
    if old_parts[:len(new_parts)] != new_parts or not _is_that_folder(
        new_real, old_real.parents[len(old_real.parts) - len(new_parts) - 1]
    ):
        raise RootChangeError(
            "The new root must contain the current root (same drive, a parent folder of it); "
            "it does not."
        )
    return validate_prefix("/".join(old_real.parts[len(new_parts):]))


def _is_that_folder(new_real: Path, ancestor: Path) -> bool:
    """True if ``new_real`` is the folder ``ancestor`` (of the old root), not a case twin.

    The comparison above ignores case, which is right on NTFS (and on a
    case-insensitive macOS volume, where ``resolve`` keeps the typed case).
    On a case-sensitive file system ``/home/you`` and ``/home/you`` can be two
    folders, so off Windows the two must also be the same directory (a stat
    of each). Windows is left as it was.
    """
    if sys.platform == "win32":
        return True
    try:
        return os.path.samefile(new_real, ancestor)
    except OSError:
        return False


def _is_locked(exc: sqlite3.Error) -> bool:
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def _database_busy(conn: sqlite3.Connection) -> bool:
    """True if another connection holds a write lock (takes and releases ours; writes nothing)."""
    try:
        conn.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as exc:
        if _is_locked(exc):
            return True
        raise
    conn.rollback()
    return False


def _check_config_text(new_text: str, new_root: str, watched: list[str]) -> None:
    """Load the rebased config text with the real ``load_config`` on a temp copy."""
    with tempfile.TemporaryDirectory(prefix="refdiver-rebase-") as tmp:
        probe = Path(tmp) / "config.local.toml"
        probe.write_bytes(new_text.encode("utf-8"))
        try:
            loaded = load_config(probe)
        except ConfigError:
            raise RootChangeError(
                "The rebased config would not load (is the new root an existing folder?); "
                "nothing was changed."
            ) from None
    if loaded.onedrive_root != new_root or loaded.watched_folders != watched:
        raise RootChangeError(
            "The rebased config would not hold the expected values; nothing was changed."
        )


def _ps_quote(text: str | Path) -> str:
    return "'" + str(text).replace("'", "''") + "'"


def _undo_lines(db_path: Path, config_path: Path, backup: Path | None) -> list[str]:
    src = _ps_quote(backup) if backup is not None else "'<the backup file the apply prints>'"
    return [
        "To undo (stop the server and `watch` first; PowerShell):",
        f"  Remove-Item -LiteralPath {_ps_quote(str(db_path) + '-wal')}, "
        f"{_ps_quote(str(db_path) + '-shm')} -ErrorAction SilentlyContinue",
        f"  Copy-Item -LiteralPath {src} -Destination {_ps_quote(db_path)} -Force",
        f"  Copy-Item -LiteralPath {_ps_quote(str(config_path) + '.bak')} "
        f"-Destination {_ps_quote(config_path)} -Force",
        "  (anything the library recorded after the rebase is lost by that restore)",
        f"  ({watchcfg.backup_path(config_path).name} and that database backup are the right ones "
        "only until the next config edit or folder removal on /watched; after that, use the "
        "copies you made yourself before the rebase)",
    ]


def _plan_lines(plan: RebasePlan) -> list[str]:
    lines = [f"Database: {plan.files_total} file row(s), {plan.total_rows} path value(s) to rewrite"]
    for c in plan.columns:
        lines.append(f"  {c.table}.{c.column}: {c.rows}")
    for table, column, why in plan.not_rewritten:
        lines.append(f"  left alone: {table}.{column} ({why})")
    if plan.samples:
        lines.append("Sample paths (before -> after):")
        lines.extend(f"  {old or '(root)'} -> {new}" for old, new in plan.samples)
    if plan.files_resolved is not None:
        lines.append(
            f"File rows that exist under the new root afterwards: "
            f"{plan.files_resolved} of {plan.files_total}"
        )
        if plan.files_missing:
            lines.append(
                f"  WARNING: {plan.files_missing} file row(s) do not resolve "
                "(missing or offline); they are rewritten like the rest. Examples:"
            )
            lines.extend(f"    {rel}" for rel in plan.missing_samples)
    return lines


def _config_lines(new_text: str) -> tuple[list[str], list[str]]:
    """(report lines, new watched_folders) from the would-be config text; never ``mailto``."""
    data = tomllib.loads(new_text)
    watched = list(data[watchcfg.KEY])
    lines = [
        "Config after the change (only these lines change; everything else is kept):",
        f"  {watchcfg.ROOT_KEY} = {watchcfg.quote_entry(data[watchcfg.ROOT_KEY], literal=True)}",
        f"  {watchcfg.KEY} = [" + ", ".join(watchcfg.quote_entry(w) for w in watched) + "]",
    ]
    return lines, watched


def run_rebase(
    config_path: str | Path | None,
    new_root: str | Path,
    *,
    dry_run: bool = False,
) -> RebaseRun:
    """Make ``new_root`` the library root: rewrite the DB paths, then the config.

    Checks first (nothing is written): the config loads; ``new_root`` is an
    absolute existing folder that contains the current root (see
    ``compute_prefix``); the database file exists and no other process holds
    a write lock; the config rewrite is valid (``plan_config_rebase`` plus a
    ``load_config`` of the result on a temp copy); the DB plan is not blocked.
    ``dry_run`` stops there and reports. Otherwise: (1) ``apply_rebase``
    (backup, one transaction); (2) ``watchcfg.rebase_config``. If (2) fails
    the DB paths are put back with ``unrebase`` and the config stays as it
    was; if even that fails the error names the backup file. If (1) fails the
    config was never touched. Reads no PDF,
    scans nothing, uses no network, never prints ``mailto``. Raises
    RootChangeError for every refusal or failure.
    """
    cfg_path = Path(config_path) if config_path is not None else DEFAULT_CONFIG_PATH
    try:
        cfg = load_config(cfg_path)
    except ConfigError as exc:
        raise RootChangeError(str(exc)) from None
    prefix = compute_prefix(cfg.onedrive_root, new_root)
    new_root_s = os.fspath(Path(new_root))
    db_path = Path(cfg.db_path)
    if not db_path.is_file():
        raise RootChangeError(f"The database file does not exist: {db_path}")

    try:
        new_text = watchcfg.plan_config_rebase(
            cfg_path, old_root=cfg.onedrive_root, new_root=new_root_s, prefix=prefix)
    except watchcfg.WatchConfigError as exc:
        raise RootChangeError(str(exc)) from None
    config_lines, watched = _config_lines(new_text)
    _check_config_text(new_text, new_root_s, watched)

    try:
        conn = db.connect(db_path)
    except sqlite3.Error as exc:
        raise RootChangeError(f"The database could not be opened: {exc}") from None
    try:
        conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        try:
            busy = _database_busy(conn)
            plan = plan_rebase(conn, prefix, new_root=new_root_s)
        except sqlite3.Error as exc:
            raise RootChangeError(f"The database could not be read: {exc}") from None
        blocked = _BUSY_MESSAGE if busy else plan.blocked
        head = [
            f"Current root:  {cfg.onedrive_root}",
            f"New root:      {new_root_s}",
            f"Prefix added to every stored path: {prefix}",
            *_plan_lines(plan),
        ]
        if dry_run:
            lines = [
                "Dry run: nothing was changed.", *head, *config_lines,
                "Apply writes a database backup next to the database "
                "(<name>.bak-<timestamp>.sqlite) and keeps the old config as "
                f"{watchcfg.backup_path(cfg_path).name}.",
                *_undo_lines(db_path, cfg_path, None),
            ]
            if blocked is not None:
                lines.append(f"WOULD REFUSE: {blocked}")
            return RebaseRun(prefix, True, tuple(lines), plan, tuple(watched), blocked)
        if blocked is not None:
            raise RootChangeError(blocked)
        return _apply(conn, cfg, cfg_path, db_path, new_root_s, prefix, plan,
                      head, config_lines)
    finally:
        conn.close()


def _apply(
    conn: sqlite3.Connection, cfg: Any, cfg_path: Path, db_path: Path, new_root: str, prefix: str,
    plan: RebasePlan, head: list[str], config_lines: list[str],
) -> RebaseRun:
    """Step 1 database, then step 2 config; the DB is put back if step 2 fails."""
    try:
        result = apply_rebase(conn, db_path, prefix)
    except RootChangeError:
        raise
    except sqlite3.Error as exc:
        if _is_locked(exc):
            raise RootChangeError(_BUSY_MESSAGE) from None
        raise RootChangeError(
            f"The database step failed ({exc}); the config was not touched."
        ) from None
    except OSError as exc:
        raise RootChangeError(
            f"The database step failed ({exc}); the config was not touched."
        ) from None

    try:
        watched = watchcfg.rebase_config(
            cfg_path, old_root=cfg.onedrive_root, new_root=new_root, prefix=prefix)
    except BaseException as exc:
        try:
            unrebase(conn, prefix)
        except Exception as undo_exc:
            raise RootChangeError(
                f"DATABASE AND CONFIG ARE OUT OF STEP: the config update failed ({exc}) and the "
                f"database paths could not be put back ({undo_exc}). The config still names the "
                f"old root. Restore the database from the backup {result.backup_path} (copy it "
                f"over {db_path} with the server and `watch` stopped; delete {db_path}-wal and "
                f"{db_path}-shm first)."
            ) from exc
        if not isinstance(exc, Exception):
            raise
        raise RootChangeError(
            f"The config update failed ({exc}); the database paths were put back and the config "
            f"is unchanged. Nothing changed (the backup {result.backup_path} was kept)."
        ) from exc

    lines = [
        *head,
        f"Database backup: {result.backup_path}",
        f"Rewrote {result.total_rows} path value(s) in the database.",
        f"Config updated (previous config kept as {watchcfg.backup_path(cfg_path)}).",
        *config_lines,
        *_undo_lines(db_path, cfg_path, result.backup_path),
        "Done. Start the server (and `watch`) again; the library now uses the new root.",
    ]
    return RebaseRun(prefix, False, tuple(lines), plan, tuple(watched),
                     backup_path=result.backup_path)
