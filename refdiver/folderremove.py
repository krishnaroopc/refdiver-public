"""Remove a watched folder's records from the library. No web code.

``preview_remove`` is the dry run; ``apply_remove`` carries it out. What is
"under" a folder (``files_under``):

- Path-segment aware: ``a/b`` covers ``a/b/x.pdf`` and ``a/b/c/x.pdf`` but
  not ``a/bc/x.pdf``. The comparison is done in Python, so ``%``, ``_`` and
  other characters are literal (no SQL ``LIKE``).
- Case-insensitive per character, using the one-to-one upper-case mapping
  (``_fold``), which is what ``rel_path COLLATE NOCASE`` does for ASCII and
  what NTFS does for other letters. Full case folding is avoided on purpose:
  it would make ``strasse`` cover ``straße/x.pdf``, a different folder on
  NTFS.
- ``"."`` (stored form of the OneDrive root) covers every file. An empty
  string is refused, so a bug elsewhere cannot mean "everything".

Removal deletes the ``files`` rows under the folder, then every item that had
a file there and has no other file (``db.delete_item``: its author links,
orphaned authors, group memberships, dismissed-duplicate pairs and FTS row go
with it through cascades and triggers), then the ``folders`` rows under the
folder that no file refers to any more. Items that also have a file outside
the folder stay and lose only the removed file rows. Items that had no file
at all before are not touched.

Dependent rows outside ``db.py`` (``rename.py`` / ``duplicates.py`` undo
logs): ``rename_ops.file_id`` is ``ON DELETE SET NULL`` and both rename
recovery and undo treat a NULL file as "no longer in the library", so done
rename ops need nothing. ``dup_ops`` has no foreign keys and stores item ids
(column and inside the ``file_row`` JSON); integer ids of deleted items are
reused by later inserts, so a later duplicates undo could relink a restored
file to an unrelated new item. How to clean that log is a decision for the
user, so the removal is refused (``blocked``) while a done remove/mark op
still refers to an item that would be deleted, or while any rename or
duplicate op is pending (a batch is running or was interrupted).

The module touches the file system only for the database backup: no PDF is
opened, moved or deleted; the only files it deletes are older backups whose
name matches the backup pattern exactly (``prune_backups``).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import urllib.parse
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from refdiver import db

KEEP_BACKUPS = 5
MAX_SAMPLE_TITLES = 20

_BACKUP_INFIX = ".bak-"
_BACKUP_SUFFIX = ".sqlite"


class FolderRemoveError(Exception):
    """The removal was refused or failed; nothing in the library changed."""


@dataclass(frozen=True)
class RemovePreview:
    """What removing ``folder`` would do (counts, ids and sample titles)."""

    folder: str                         # as given (the stored watch-list entry)
    folder_rel: str                     # normalised; '' is the OneDrive root
    file_ids: tuple[int, ...]           # files rows under the folder
    delete_item_ids: tuple[int, ...]    # items left with no file afterwards
    keep_item_ids: tuple[int, ...]      # items that also have a file elsewhere
    folder_ids: tuple[int, ...]         # folders rows that would be dropped
    edited: int                         # deleted items with hand edits
    grouped: int                        # deleted items in at least one group
    status_counts: dict[str, int] = field(default_factory=dict)  # of deleted items
    sample_titles: tuple[str, ...] = ()
    whole_library: bool = False
    blocked: str | None = None          # why apply_remove would refuse, or None
    edited_ids: tuple[int, ...] = ()    # deleted items with hand edits (in the fingerprint)
    grouped_ids: tuple[int, ...] = ()   # deleted items in a group (in the fingerprint)

    @property
    def files(self) -> int:
        return len(self.file_ids)

    @property
    def items_deleted(self) -> int:
        return len(self.delete_item_ids)

    @property
    def items_kept(self) -> int:
        return len(self.keep_item_ids)

    @property
    def folders(self) -> int:
        return len(self.folder_ids)

    @property
    def is_noop(self) -> bool:
        """True if there is nothing to remove (no file and no folder row)."""
        return not self.file_ids and not self.folder_ids

    @property
    def fingerprint(self) -> str:
        """Hash of the folder and every affected id: changes if the plan changes.

        Also covers which deleted items are hand-edited or grouped, so an edit
        or a group change made after the preview (which warned about them)
        refuses the removal instead of deleting that work unannounced.
        """
        payload = json.dumps(
            [self.folder_rel.casefold(), self.file_ids, self.delete_item_ids,
             self.keep_item_ids, self.folder_ids, self.edited_ids, self.grouped_ids],
            separators=(",", ":"),
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class RemoveResult:
    """What ``apply_remove`` did."""

    folder_rel: str
    files_removed: int
    items_deleted: int
    items_kept: int
    folders_removed: int
    authors_removed: int
    backup_path: Path | None            # None only for a no-op (nothing to remove)
    pruned_backups: tuple[Path, ...] = ()
    prune_errors: tuple[str, ...] = ()

    @property
    def noop(self) -> bool:
        return self.backup_path is None


# --------------------------------------------------------------------------
# Matching
# --------------------------------------------------------------------------


def _fold(text: str) -> str:
    """Upper-case each character whose upper case is a single character."""
    return "".join(u if len(u := c.upper()) == 1 else c for c in text)


def normalize_folder(folder_stored: str) -> str:
    """The folder as a stored relative path ('' for the root ``"."``).

    ValueError for an empty string, an absolute path, a drive letter or ``..``.
    """
    if not isinstance(folder_stored, str):
        raise TypeError("folder must be a string")
    if not folder_stored.strip():
        raise ValueError('Folder must not be empty (use "." for the whole library)')
    return db.normalize_rel_path(folder_stored, allow_root=True)


def _segments(rel: str) -> list[str]:
    return [_fold(p) for p in rel.split("/")] if rel else []


def _is_under(rel_path: str, folder_segs: list[str], *, include_self: bool) -> bool:
    segs = _segments(rel_path)
    n = len(folder_segs)
    if len(segs) < n or (len(segs) == n and not include_self):
        return False
    return segs[:n] == folder_segs


def files_under(conn: sqlite3.Connection, folder_stored: str) -> list[sqlite3.Row]:
    """The ``files`` rows (id, rel_path, item_id, folder_id) under the folder, by id."""
    segs = _segments(normalize_folder(folder_stored))
    rows = conn.execute(
        "SELECT id, rel_path, item_id, folder_id FROM files ORDER BY id"
    ).fetchall()
    return [r for r in rows if _is_under(r["rel_path"], segs, include_self=False)]


def count_under(conn: sqlite3.Connection, folder_stored: str) -> tuple[int, int]:
    """(files, distinct items) currently recorded under the folder."""
    rows = files_under(conn, folder_stored)
    return len(rows), len({r["item_id"] for r in rows if r["item_id"] is not None})


# --------------------------------------------------------------------------
# Preview
# --------------------------------------------------------------------------


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone() is not None


def _blocker(conn: sqlite3.Connection, delete_item_ids: set[int]) -> str | None:
    """Why the undo logs make the removal unsafe now, or None (see module doc)."""
    for table, what in (("rename_ops", "rename"), ("dup_ops", "duplicate removal")):
        if _table_exists(conn, table):
            pending = conn.execute(
                f"SELECT count(*) FROM {table} WHERE state = 'pending'"
            ).fetchone()[0]
            if pending:
                return (
                    f"A {what} batch is running or was interrupted ({pending} pending "
                    "step(s)). Let it finish, or restart the server so it is recovered, "
                    "then try again."
                )
    if not delete_item_ids or not _table_exists(conn, "dup_ops"):
        return None
    refs: set[int] = set()
    for row in conn.execute(
        "SELECT o.item_id, o.file_row FROM dup_ops o JOIN dup_batches b ON b.id = o.batch_id "
        "WHERE o.state = 'done' AND b.kind IN ('remove', 'mark')"
    ):
        ids = [row["item_id"]]
        try:
            snapshot = json.loads(row["file_row"]) if row["file_row"] else None
        except ValueError:
            snapshot = None
        if isinstance(snapshot, dict):
            ids.append(snapshot.get("item_id"))
        refs.update(i for i in ids if isinstance(i, int) and i in delete_item_ids)
    if refs:
        return (
            f"{len(refs)} item(s) that would be deleted are recorded in an undoable "
            "duplicate removal on the Duplicates page. Removing them could make that "
            "undo attach a restored file to the wrong item, so the folder is not removed. "
            "Undo that duplicate batch first, or ask for the undo log to be cleaned."
        )
    return None


def _plan(conn: sqlite3.Connection, folder_stored: str) -> RemovePreview:
    folder_rel = normalize_folder(folder_stored)
    segs = _segments(folder_rel)
    all_files = conn.execute("SELECT id, rel_path, item_id FROM files ORDER BY id").fetchall()
    under_ids: list[int] = []
    items_under: set[int] = set()
    items_outside: set[int] = set()
    for r in all_files:
        if _is_under(r["rel_path"], segs, include_self=False):
            under_ids.append(r["id"])
            if r["item_id"] is not None:
                items_under.add(r["item_id"])
        elif r["item_id"] is not None:
            items_outside.add(r["item_id"])
    delete_ids = items_under - items_outside
    keep_ids = items_under & items_outside

    # Folder ids still used by a file that stays.
    under_set = set(under_ids)
    referenced = {
        r["folder_id"]
        for r in conn.execute("SELECT id, folder_id FROM files WHERE folder_id IS NOT NULL")
        if r["id"] not in under_set
    }
    folder_ids = tuple(
        r["id"] for r in conn.execute("SELECT id, rel_path FROM folders ORDER BY id")
        if _is_under(r["rel_path"], segs, include_self=True) and r["id"] not in referenced
    )

    status_counts = {s: 0 for s in db.STATUSES}
    edited_ids: list[int] = []
    grouped_list: list[int] = []
    samples: list[tuple[str, int, str]] = []
    grouped_ids = {r[0] for r in conn.execute("SELECT DISTINCT item_id FROM item_groups")}
    first_file: dict[int, str] = {}
    for r in all_files:
        if r["item_id"] in delete_ids and r["item_id"] not in first_file:
            first_file[r["item_id"]] = r["rel_path"].rsplit("/", 1)[-1]
    for r in conn.execute("SELECT id, title, status, edited_fields FROM items ORDER BY id"):
        if r["id"] not in delete_ids:
            continue
        status_counts[r["status"]] = status_counts.get(r["status"], 0) + 1
        if db.parse_edited_fields(r["edited_fields"]):
            edited_ids.append(r["id"])
        if r["id"] in grouped_ids:
            grouped_list.append(r["id"])
        title = (r["title"] or "").strip() or first_file.get(r["id"], f"item {r['id']}")
        samples.append((title.casefold(), r["id"], title))
    samples.sort()

    whole = folder_rel == "" or (bool(all_files) and len(under_ids) == len(all_files))
    return RemovePreview(
        folder=folder_stored,
        folder_rel=folder_rel,
        file_ids=tuple(under_ids),
        delete_item_ids=tuple(sorted(delete_ids)),
        keep_item_ids=tuple(sorted(keep_ids)),
        folder_ids=folder_ids,
        edited=len(edited_ids),
        grouped=len(grouped_list),
        status_counts=status_counts,
        sample_titles=tuple(t for _, _, t in samples[:MAX_SAMPLE_TITLES]),
        whole_library=whole,
        blocked=_blocker(conn, delete_ids),
        edited_ids=tuple(edited_ids),
        grouped_ids=tuple(grouped_list),
    )


def preview_remove(conn: sqlite3.Connection, folder_stored: str) -> RemovePreview:
    """What removing ``folder_stored`` (a stored watch-list entry) would do.

    Reads only the database. ``blocked`` says why ``apply_remove`` would
    refuse right now (None if it would go ahead).
    """
    return _plan(conn, folder_stored)


# --------------------------------------------------------------------------
# Backup
# --------------------------------------------------------------------------


def _backup_re(stem: str) -> re.Pattern[str]:
    return re.compile(
        re.escape(stem) + re.escape(_BACKUP_INFIX)
        + r"(\d{8})-(\d{6})(?:-([1-9]\d{0,3}))?" + re.escape(_BACKUP_SUFFIX)
    )


def _now() -> datetime:
    return datetime.now()


def _main_db_file(conn: sqlite3.Connection) -> str:
    for row in conn.execute("PRAGMA database_list"):
        if row[1] == "main":
            return row[2] or ""
    return ""


def _check_db_path(conn: sqlite3.Connection, db_path: str | Path) -> Path:
    """``db_path`` as a Path, after checking it is the file ``conn`` uses."""
    if str(db_path) == ":memory:":
        raise FolderRemoveError("An in-memory database cannot be backed up to a file")
    path = Path(db_path)
    main = _main_db_file(conn)
    try:
        same = bool(main) and os.path.samefile(main, path)
    except OSError:
        same = False
    if not same:
        raise FolderRemoveError("db_path is not the database file of this connection")
    return path


def _backup_target(db_path: Path) -> Path:
    stamp = _now().strftime("%Y%m%d-%H%M%S")
    stem = db_path.stem
    for n in range(1, 1000):
        name = f"{stem}{_BACKUP_INFIX}{stamp}{'' if n == 1 else f'-{n}'}{_BACKUP_SUFFIX}"
        target = db_path.with_name(name)
        if not os.path.lexists(target):
            return target
    raise FolderRemoveError("Too many database backups with the same time stamp")


def _write_backup(db_path: Path) -> Path:
    """Copy the database (last committed state) with the sqlite3 backup API.

    Reads through a separate read-only connection: the caller holds the
    write lock without having written yet, so this is exactly the state the
    removal starts from. The copy is checked (``quick_check``, item count).
    """
    target = _backup_target(db_path)
    uri = "file:" + urllib.parse.quote(db_path.resolve().as_posix(), safe="/:") + "?mode=ro"
    src = sqlite3.connect(uri, uri=True)
    try:
        dst = sqlite3.connect(str(target))
        try:
            src.backup(dst)
            dst.execute("PRAGMA journal_mode = DELETE")
            check = dst.execute("PRAGMA quick_check").fetchone()[0]
            copied = dst.execute("SELECT count(*) FROM items").fetchone()[0]
        finally:
            dst.close()
        original = src.execute("SELECT count(*) FROM items").fetchone()[0]
    finally:
        src.close()
    if check != "ok" or copied != original:
        raise FolderRemoveError(f"Database backup {target.name} failed its check")
    return target


def list_backups(db_path: str | Path) -> list[Path]:
    """Existing backups of ``db_path`` (exact name pattern only), newest first."""
    path = Path(db_path)
    pattern = _backup_re(path.stem)
    found = []
    try:
        entries = list(os.scandir(path.parent))
    except OSError:
        return []
    for entry in entries:
        m = pattern.fullmatch(entry.name)
        if m is None:
            continue
        try:
            if not entry.is_file(follow_symlinks=False):
                continue
        except OSError:
            continue
        found.append(((m.group(1), m.group(2), int(m.group(3) or 1)), Path(entry.path)))
    found.sort(reverse=True)
    return [p for _, p in found]


def prune_backups(
    db_path: str | Path, keep: int = KEEP_BACKUPS, protect: Iterable[Path] = ()
) -> tuple[list[Path], list[str]]:
    """Delete all but the ``keep`` newest backups; returns (deleted, errors).

    Only regular files whose name matches the backup pattern exactly are
    considered; ``protect`` paths are never deleted.
    """
    protected = {os.path.normcase(os.path.abspath(p)) for p in protect}
    deleted: list[Path] = []
    errors: list[str] = []
    for old in list_backups(db_path)[max(keep, 1):]:
        if os.path.normcase(os.path.abspath(old)) in protected:
            continue
        try:
            os.remove(old)
        except OSError as exc:
            errors.append(f"{old.name}: {type(exc).__name__}")
        else:
            deleted.append(old)
    return deleted, errors


# --------------------------------------------------------------------------
# Apply
# --------------------------------------------------------------------------


def _chunks(ids: tuple[int, ...] | list[int], size: int = 500) -> Iterable[list[int]]:
    for i in range(0, len(ids), size):
        yield list(ids[i:i + size])


def _verify(conn: sqlite3.Connection, plan: RemovePreview) -> None:
    """Check the deletion inside the transaction; FolderRemoveError makes it roll back."""
    left = files_under(conn, plan.folder)
    if left:
        raise FolderRemoveError("files are still recorded under the folder")
    for chunk in _chunks(plan.delete_item_ids):
        marks = ", ".join("?" for _ in chunk)
        for table, column in (
            ("items", "id"), ("item_authors", "item_id"), ("item_groups", "item_id"),
            ("dup_dismissed", "item_a"), ("dup_dismissed", "item_b"), ("files", "item_id"),
            ("fts_deferred", "item_id"),
        ):
            if conn.execute(
                f"SELECT 1 FROM {table} WHERE {column} IN ({marks}) LIMIT 1", chunk
            ).fetchone():
                raise FolderRemoveError(f"rows for deleted items remain in {table}")
        if conn.execute(
            f"SELECT 1 FROM items_fts WHERE rowid IN ({marks}) LIMIT 1", chunk
        ).fetchone():
            raise FolderRemoveError("search index rows for deleted items remain")
    for chunk in _chunks(plan.keep_item_ids):
        marks = ", ".join("?" for _ in chunk)
        kept = conn.execute(
            f"SELECT count(*) FROM items WHERE id IN ({marks})", chunk
        ).fetchone()[0]
        if kept != len(chunk):
            raise FolderRemoveError("an item with a file elsewhere was deleted")


def apply_remove(
    conn: sqlite3.Connection,
    db_path: str | Path,
    folder_stored: str,
    *,
    expected_fingerprint: str | None = None,
    keep_backups: int = KEEP_BACKUPS,
) -> RemoveResult:
    """Back up the database, then remove the folder's records in one transaction.

    Order, all under the database write lock (``BEGIN IMMEDIATE``): the plan
    is recomputed; refused (FolderRemoveError, nothing written, no backup) if
    ``expected_fingerprint`` (``RemovePreview.fingerprint`` from the preview
    the user confirmed) no longer matches; nothing to do returns a no-op
    result without a backup (so repeated calls do not push older backups
    out); refused if ``blocked``; otherwise a checked backup
    ``<stem>.bak-YYYYMMDD-HHMMSS.sqlite`` is written next to the database,
    then files, items and folders rows are deleted and the result verified.
    Any error rolls the whole transaction back; the backup file stays.
    After the commit, backups beyond the ``keep_backups`` newest are deleted.
    ``conn`` must have no open transaction and foreign keys on (``db.connect``).
    """
    path = _check_db_path(conn, db_path)
    if conn.in_transaction:
        raise FolderRemoveError("The connection has an open transaction")
    if conn.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        raise FolderRemoveError("Foreign keys are off on this connection")
    normalize_folder(folder_stored)  # ValueError before taking the lock

    conn.execute("BEGIN IMMEDIATE")
    try:
        plan = _plan(conn, folder_stored)
        if expected_fingerprint is not None and expected_fingerprint != plan.fingerprint:
            raise FolderRemoveError(
                "The library changed since the preview; preview the removal again"
            )
        if plan.is_noop:
            conn.rollback()
            return RemoveResult(plan.folder_rel, 0, 0, 0, 0, 0, None)
        if plan.blocked is not None:
            raise FolderRemoveError(plan.blocked)
        backup = _write_backup(path)
        authors_before = conn.execute("SELECT count(*) FROM authors").fetchone()[0]
        conn.executemany("DELETE FROM files WHERE id = ?", [(i,) for i in plan.file_ids])
        for item_id in plan.delete_item_ids:
            db.delete_item(conn, item_id)
            conn.execute("DELETE FROM fts_deferred WHERE item_id = ?", (item_id,))
        conn.executemany(
            "DELETE FROM folders WHERE id = ? "
            "AND NOT EXISTS (SELECT 1 FROM files WHERE folder_id = ?)",
            [(i, i) for i in plan.folder_ids],
        )
        folders_left = 0
        for chunk in _chunks(plan.folder_ids):
            folders_left += conn.execute(
                f"SELECT count(*) FROM folders WHERE id IN ({', '.join('?' for _ in chunk)})",
                chunk,
            ).fetchone()[0]
        folders_removed = len(plan.folder_ids) - folders_left
        authors_removed = authors_before - conn.execute(
            "SELECT count(*) FROM authors").fetchone()[0]
        _verify(conn, plan)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise

    pruned, errors = prune_backups(path, keep_backups, protect=[backup])
    return RemoveResult(
        folder_rel=plan.folder_rel,
        files_removed=len(plan.file_ids),
        items_deleted=len(plan.delete_item_ids),
        items_kept=len(plan.keep_item_ids),
        folders_removed=folders_removed,
        authors_removed=authors_removed,
        backup_path=backup,
        pruned_backups=tuple(pruned),
        prune_errors=tuple(errors),
    )
