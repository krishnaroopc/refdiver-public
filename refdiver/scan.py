"""Walk a folder under the OneDrive root and record its files in the DB.

OneDrive policy:
- Cloud-only state comes from file attributes reported by the directory
  listing (``os.scandir``). On Windows ``DirEntry.stat()`` is served from
  the FindFirstFile/FindNextFile data, so no file handle is opened and
  nothing is hydrated.
- A file is opened (to hash it) only when it is local, or when the caller
  passes ``hydrate=True`` (or a ``HydrateBudget`` that still allows it).
  ``hash_file`` is the only function here that opens a file.
- Hydration can be throttled with a ``HydrateBudget`` (at most N files
  and/or N bytes downloaded per run), and the cloud-only files a run
  downloaded are listed in ``ScanResult.hydrated`` so they can be made
  online-only again afterwards (``refree``: ``attrib +U -P``, which keeps
  size and mtime, so the unchanged-file skip still holds).
- A recorded file whose size and mtime are unchanged and whose hash is
  known is skipped without being opened. A recorded file without a hash
  (first seen while cloud-only, or unreadable) is retried when reading is
  allowed.
- Every directory walked becomes a ``folders`` row (a collection); each
  file is linked to the folder that directly contains it.
- Folders named ``QUARANTINE_DIR_NAME`` (left by older versions, which moved removed duplicates there) are never
  scanned, also when given as the folder to scan.
- Nothing is deleted. Files recorded under the scanned folder but no longer
  on disk are only reported in ``ScanResult.missing``.
- A file moved or renamed outside the app (e.g. dragged to another folder, or
  its folder renamed) is recognised without opening it: a recorded file that
  is no longer on disk and has the same size, mtime and file name as the new
  one is *moved* (its row, item and hash are kept) instead of becoming a
  second row. If more than one recorded file fits, the new file is treated as
  new (ambiguous).
- A rename batch (``rename.py``) may run while a scan is under way. A file
  renamed after its folder was listed is not recorded under its old name
  (existence is re-checked under the write lock before a row is inserted or
  moved), and a file left at its new name by an interrupted batch (op still
  ``pending``) is treated as a move of its row, not as a new file.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import subprocess
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from refdiver import db

# Windows file attribute bits (winnt.h) that mark a OneDrive / Cloud Files
# placeholder whose data is not on disk.
FILE_ATTRIBUTE_OFFLINE = 0x1000
FILE_ATTRIBUTE_RECALL_ON_OPEN = 0x40000
FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS = 0x400000
CLOUD_ONLY_MASK = (
    FILE_ATTRIBUTE_OFFLINE
    | FILE_ATTRIBUTE_RECALL_ON_OPEN
    | FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS
)
# "Always keep on this device" / "Free up space" (what ``attrib +P`` / ``+U`` set).
FILE_ATTRIBUTE_PINNED = 0x80000
FILE_ATTRIBUTE_UNPINNED = 0x100000
# macOS <sys/stat.h>: ``st_flags`` bit of a dataless (cloud-only) file.
SF_DATALESS = 0x40000000

DEFAULT_EXTENSIONS = (".pdf",)
# Folder (inside the OneDrive root) where duplicates.py moves removed copies.
# The scan never enters a folder of this name, so files an older version moved there are not
# added to the library again.
QUARANTINE_DIR_NAME = ".refdiver-trash"
_HASH_CHUNK = 1 << 20


@dataclass
class ScanResult:
    """What one scan saw and did. All paths are relative to the OneDrive root."""

    folders: list[str] = field(default_factory=list)
    added: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    # Files that were opened and hashed during this scan.
    hashed: list[str] = field(default_factory=list)
    # Files that needed reading but were cloud-only and hydrate was off (or
    # the hydrate budget was used up).
    cloud_only_skipped: list[str] = field(default_factory=list)
    # Cloud-only files this run downloads: read here to hash them (also in
    # ``hashed``), or, under a ``HydrateBudget``, charged for the pipeline to
    # read. Candidates for ``refree`` once the pipeline is done.
    hydrated: list[str] = field(default_factory=list)
    # Recorded under the scanned folder but not found on disk (not deleted).
    missing: list[str] = field(default_factory=list)
    # (old, new) for recorded files found at a new path; the file also appears
    # in ``changed``/``unchanged`` under its new path, never in ``added``.
    moved: list[tuple[str, str]] = field(default_factory=list)
    # (path, message) for directories or files that could not be processed.
    errors: list[tuple[str, str]] = field(default_factory=list)


def is_cloud_only(attributes: int) -> bool:
    """True if Windows file attributes mark the file's data as not local.

    Checks RECALL_ON_DATA_ACCESS, RECALL_ON_OPEN and OFFLINE.
    """
    return bool(attributes & CLOUD_ONLY_MASK)


def file_attributes(st: os.stat_result) -> int:
    """Return ``st_file_attributes`` (Windows), or the equivalent bit elsewhere.

    On macOS a cloud-only file (OneDrive / iCloud through File Provider) is a
    "dataless" file: ``st_flags`` has ``SF_DATALESS`` and reading it downloads
    it. That is reported as ``FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS`` so every
    ``is_cloud_only`` check holds there too. Other platforms: 0.
    """
    attributes = getattr(st, "st_file_attributes", None)
    if attributes is not None:
        return int(attributes)
    if sys.platform == "darwin" and int(getattr(st, "st_flags", 0) or 0) & SF_DATALESS:
        return FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS
    return 0


def unsupported_name(name: str) -> str | None:
    """Why a file or folder name cannot be recorded, or None.

    Stored paths use ``/`` as the only separator and may not hold ``\\`` or
    ``:`` (the schema's CHECK; on Windows neither can be in a name). On
    Linux and macOS both are ordinary characters, so such a name is reported
    and left out instead of aborting the scan (``:``) or being recorded as a
    different path (``\\``).
    """
    if "\\" in name or ":" in name:
        return "name contains '\\' or ':', which the library cannot store; not recorded"
    return None


def _db_keys(name: str) -> list[tuple[str, str]]:
    """Keys under which the library sees two names in one folder as the same row.

    ``rel_path`` is ``COLLATE NOCASE`` (ASCII letters folded only), and a
    non-ASCII name is also matched by ``casefold`` against other non-ASCII
    names (``_casefold_row``); the two kinds of key never match each other.
    Only a case-sensitive file system can list two different names with an
    equal key (NTFS refuses the second one).
    """
    keys = [("nocase", "".join(c.lower() if "A" <= c <= "Z" else c for c in name))]
    if not name.isascii():
        keys.append(("casefold", name.casefold()))
    return keys


@dataclass
class HydrateBudget:
    """Limits on how much one hydrating run may download.

    Pass it as ``hydrate`` instead of ``True``. Each cloud-only file the
    scan would read is first charged here (``take``); ``None`` means no
    limit. The budget is over as soon as one file does not fit: from then
    on it is falsy, so ``scan_folder`` reads no further cloud-only file and
    the pipeline (which only tests ``hydrate`` for truth) leaves the
    remaining cloud-only files unread too. They are picked up by a later run.
    """

    max_files: int | None = None
    max_bytes: int | None = None
    files_taken: int = 0
    bytes_taken: int = 0
    exhausted: bool = False

    def take(self, size: int) -> bool:
        """Charge one download of ``size`` bytes; False (and over) if it does not fit."""
        if self.exhausted or (
            (self.max_files is not None and self.files_taken + 1 > self.max_files)
            or (self.max_bytes is not None and self.bytes_taken + size > self.max_bytes)
        ):
            self.exhausted = True
            return False
        self.files_taken += 1
        self.bytes_taken += size
        return True

    def __bool__(self) -> bool:
        if self.exhausted:
            return False
        if self.max_files is not None and self.files_taken >= self.max_files:
            return False
        return self.max_bytes is None or self.bytes_taken < self.max_bytes


def _may_hydrate(hydrate: bool | HydrateBudget, size: int) -> bool:
    """True if a cloud-only file of ``size`` bytes may be read (downloaded) now."""
    if isinstance(hydrate, HydrateBudget):
        return hydrate.take(size)
    return bool(hydrate)


def refree(path: str | Path) -> str | None:
    """Make a downloaded OneDrive file online-only again; None on success.

    Runs ``attrib +U -P``,
    which marks the file "free up space"; OneDrive then drops the
    local copy. Size and mtime do not change, so the scan's unchanged-file
    skip still holds and the file is not read again. The file is never
    opened. ``attrib`` exits 0 even when it fails, so the attributes are
    checked afterwards with a stat. Returns the reason on failure.
    """
    if sys.platform != "win32":
        return "re-freeing space needs Windows"
    exe = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "attrib.exe"
    try:
        proc = subprocess.run(
            [str(exe), "+U", "-P", str(path)],
            capture_output=True, text=True, timeout=60, check=False,
        )
        attrs = file_attributes(os.lstat(path))
    except (OSError, subprocess.SubprocessError) as exc:
        return f"{type(exc).__name__}: {exc}"
    if attrs & FILE_ATTRIBUTE_UNPINNED and not attrs & FILE_ATTRIBUTE_PINNED:
        return None
    output = " ".join((proc.stdout + proc.stderr).split())
    return f"attrib +U -P did not take effect{': ' + output if output else ''}"


def hash_file(path: str | Path) -> str:
    """Return the sha256 hex digest of the file. Reads (and so hydrates) it."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while chunk := handle.read(_HASH_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def _now() -> str:
    """UTC timestamp in the same format as the schema defaults."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _is_link(entry: os.DirEntry) -> bool:
    """Symlinks and junctions are not followed (cloud reparse points are)."""
    return entry.is_symlink() or entry.is_junction()


def scan_folder(
    conn: sqlite3.Connection,
    root: str | Path,
    folder: str | Path = "",
    *,
    hydrate: bool | HydrateBudget = False,
    extensions: Iterable[str] = DEFAULT_EXTENSIONS,
    on_file: Callable[[str], None] | None = None,
    recursive: bool = True,
) -> ScanResult:
    """Recursively scan ``folder`` (absolute, or relative to ``root``).

    Records each matching file's size, mtime, cloud-only flag and (when it
    may be read) sha256 hash. ``hydrate=True`` allows reading cloud-only
    files, which downloads them; a ``HydrateBudget`` allows it within its
    limits (the files read are in ``hydrated``). ``extensions`` are matched
    case-insensitively; an empty iterable means all files. ``on_file`` is
    called with each file's relative path (e.g. for progress).
    ``recursive=False`` looks only at the files directly in ``folder`` (and
    reports only those as missing).

    No write transaction is open while a file is hashed (hashing a
    cloud-only file downloads it, which can take minutes), so other writers
    are not locked out. Each file is committed on its own right after it is
    read, so an interrupted scan keeps its progress. Symlinks and junctions
    are skipped.
    """
    exts = tuple(e.lower() for e in extensions)
    root_path = Path(root)
    folder_rel = db.to_rel_path(folder, root_path, allow_root=True)
    start = db.from_rel_path(folder_rel, root_path)
    if not start.is_dir():
        raise NotADirectoryError(f"Not a directory: {start}")

    result = ScanResult()
    if any(part.casefold() == QUARANTINE_DIR_NAME for part in folder_rel.split("/")):
        return result  # removed duplicates live here; never record them again
    seen: set[str] = set()
    now = _now()
    pending = [start]
    while pending:
        current = pending.pop()
        dir_rel = db.to_rel_path(current, root_path, allow_root=True)
        try:
            with os.scandir(current) as it:
                # Exact name breaks ties, so case variants (case-sensitive file
                # systems only) come in the same order on every run.
                entries = sorted(it, key=lambda e: (e.name.casefold(), e.name))
        except OSError as exc:
            result.errors.append((dir_rel, str(exc)))
            continue

        files: list[os.DirEntry] = []
        dirs: list[os.DirEntry] = []
        for entry in entries:
            entry_rel = _join(dir_rel, entry.name)
            try:
                if _is_link(entry):
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if entry.name.casefold() != QUARANTINE_DIR_NAME and _name_ok(
                        entry.name, entry_rel, result
                    ):
                        dirs.append(entry)
                elif entry.is_file(follow_symlinks=False) and (
                    not exts or entry.name.lower().endswith(exts)
                ) and _name_ok(entry.name, entry_rel, result):
                    files.append(entry)
            except OSError as exc:
                result.errors.append((entry_rel, str(exc)))
        subdirs = [Path(e.path) for e in _drop_case_clashes(conn, "folders", dir_rel, dirs, result)]
        files = _drop_case_clashes(conn, "files", dir_rel, files, result)

        with conn:
            folder_id = db.get_or_create_folder(conn, dir_rel)
        result.folders.append(dir_rel)
        for entry in files:
            rel = db.to_rel_path(entry.path, root_path)
            seen.add(rel.casefold())
            if on_file is not None:
                on_file(rel)
            _record_file(conn, root_path, entry, rel, folder_id, hydrate, now, result)

        if recursive:
            # Reverse so the stack pops subdirectories in name order.
            pending.extend(reversed(subdirs))

    _find_missing(conn, folder_rel, seen, exts, result, recursive)
    return result


def _join(dir_rel: str, name: str) -> str:
    return f"{dir_rel}/{name}" if dir_rel else name


def _name_ok(name: str, rel: str, result: ScanResult) -> bool:
    """False (reported in ``result.errors``) for a name stored paths cannot hold."""
    why = unsupported_name(name)
    if why is not None:
        result.errors.append((rel, why))
        return False
    return True


def _drop_case_clashes(
    conn: sqlite3.Connection,
    table: str,
    dir_rel: str,
    entries: list[os.DirEntry],
    result: ScanResult,
) -> list[os.DirEntry]:
    """``entries`` without the names that would share a library row with another one.

    Only a case-sensitive file system (Linux, a case-sensitive macOS volume or
    Windows folder) can list ``Paper.pdf`` and ``paper.pdf`` side by side. The
    library ignores case in paths (``COLLATE NOCASE``), so both would map to
    one ``table`` row (``files`` or ``folders``), which would then flip
    between the two on every scan. Per clash group the entry whose path is
    recorded with exactly that spelling is kept (else the first listed); the
    others are reported in ``result.errors`` and not recorded. Reads only.
    """
    groups: list[list[os.DirEntry]] = []
    by_key: dict[tuple[str, str], int] = {}
    for entry in entries:
        keys = _db_keys(entry.name)
        index = next((by_key[k] for k in keys if k in by_key), None)
        if index is None:
            index = len(groups)
            groups.append([])
        groups[index].append(entry)
        for key in keys:
            by_key.setdefault(key, index)
    if all(len(g) == 1 for g in groups):
        return entries
    keep: set[int] = set()
    for group in groups:
        chosen = group[0]
        if len(group) > 1:
            recorded = {
                row[0]
                for e in group
                for row in conn.execute(
                    f"SELECT rel_path FROM {table} WHERE rel_path = ?", (_join(dir_rel, e.name),)
                )
            }
            chosen = next((e for e in group if _join(dir_rel, e.name) in recorded), group[0])
            for e in group:
                if e is not chosen:
                    result.errors.append((
                        _join(dir_rel, e.name),
                        f"differs only in case from {chosen.name!r} in the same folder; the "
                        "library ignores case in paths, so only that one is recorded",
                    ))
        keep.add(id(chosen))
    return [e for e in entries if id(e) in keep]


def _casefold_row(conn: sqlite3.Connection, rel: str) -> sqlite3.Row | None:
    """Row whose path equals ``rel`` ignoring case, for non-ASCII names.

    The ``rel_path`` column is ``COLLATE NOCASE``, which folds ASCII only, so
    ``Über.pdf`` and ``über.pdf`` would look like two files. Only rows with
    a non-ASCII character are examined, and only for a non-ASCII ``rel``.
    """
    if rel.isascii():
        return None
    key = rel.casefold()
    for row in conn.execute("SELECT * FROM files WHERE rel_path GLOB '*[^ -~]*'"):
        if row["rel_path"].casefold() == key:
            return row
    return None


def _find_moved(
    conn: sqlite3.Connection, root: Path, rel: str, st: os.stat_result
) -> sqlite3.Row | None:
    """The recorded file that was moved to ``rel`` outside the app, if one.

    Candidates have the same size, mtime (``db.same_mtime``: OneDrive cuts a
    moved placeholder's mtime to whole seconds) and file name and are no
    longer on disk (``lexists`` is a stat: it opens and hydrates nothing).
    Exactly one candidate is a move; none or several (ambiguous) mean a new
    file.
    """
    name = rel.rsplit("/", 1)[-1].casefold()
    candidates = [
        row
        for row in conn.execute("SELECT * FROM files WHERE size = ?", (st.st_size,))
        if db.same_mtime(row["mtime_ns"], st.st_mtime_ns)
        and row["rel_path"].rsplit("/", 1)[-1].casefold() == name
        and not os.path.lexists(db.from_rel_path(row["rel_path"], root))
    ]
    return candidates[0] if len(candidates) == 1 else None


def _pending_rename_row(
    conn: sqlite3.Connection, root: Path, rel: str, st: os.stat_result
) -> sqlite3.Row | None:
    """The row of a file that an unfinished rename moved to ``rel``, if any.

    A rename batch logs each op as ``pending`` before the disk rename and
    marks it ``done`` together with the ``files.rel_path`` update. A crash in
    between leaves the file at the new name while its row has the old one.
    Such a file is that row's file, moved, not a new file, if the row's size
    and mtime match and the old name is gone (``lexists``: a stat, nothing is
    opened). The op stays ``pending``; ``rename.recover_interrupted`` later
    completes it and finds the row already at the new path.
    """
    try:
        ops = conn.execute(
            "SELECT file_id, old_rel_path, new_rel_path FROM rename_ops "
            "WHERE state = 'pending' AND file_id IS NOT NULL"
        ).fetchall()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):  # renaming never used on this database
            return None
        raise
    key = rel.casefold()
    for op in ops:
        if op["new_rel_path"].casefold() != key:
            continue
        row = conn.execute("SELECT * FROM files WHERE id = ?", (op["file_id"],)).fetchone()
        if (
            row is not None
            and row["rel_path"].casefold() == op["old_rel_path"].casefold()
            and row["size"] == st.st_size
            and db.same_mtime(row["mtime_ns"], st.st_mtime_ns)
            and not os.path.lexists(db.from_rel_path(row["rel_path"], root))
        ):
            return row
    return None


def _present(path: str, exact: bool) -> bool:
    """True if ``path`` exists now (a stat or a listing: nothing is opened).

    ``exact`` also requires the name's case to match (NTFS ignores case, so
    after a case-only rename the old spelling still "exists" for a stat).
    """
    if not os.path.lexists(path):
        return False
    if not exact:
        return True
    parent, name = os.path.split(path)
    try:
        return name in os.listdir(parent)
    except OSError:
        return False


def _write_if_present(
    conn: sqlite3.Connection, path: str, write: Callable[[], None], exact: bool = False
) -> bool:
    """Run ``write`` in one transaction, but only if ``path`` is still on disk.

    The folder was listed some time ago; a rename batch may have renamed the
    file since. The batch holds the write lock from its disk rename until it
    has recorded the op, so checking existence while holding the lock
    (``BEGIN IMMEDIATE``) sees either the old name or the new name together
    with the updated row, never a mix. Returns False, writing nothing, if
    the file is gone.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        if not _present(path, exact):
            conn.rollback()
            return False
        write()
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return True


def _record_file(
    conn: sqlite3.Connection,
    root: Path,
    entry: os.DirEntry,
    rel: str,
    folder_id: int,
    hydrate: bool | HydrateBudget,
    now: str,
    result: ScanResult,
) -> None:
    """Insert or update one file row; open the file only if allowed.

    Reads (stat, row lookup, hashing) happen outside any transaction; the
    write is one short transaction at the end. The folder listing may be
    stale by then (a rename batch can run meanwhile): a file that is gone
    by the time it is hashed or recorded is skipped, not recorded under its
    old name, and a row inserted concurrently for the same path is updated
    instead of raising.
    """
    try:
        # Served from the directory listing on Windows: no open, no hydration.
        st = entry.stat(follow_symlinks=False)
    except FileNotFoundError:
        # Linux and macOS stat the file again here (Windows answers from the listing),
        # so a file renamed since the folder was listed is gone: not a new file.
        return
    except OSError as exc:
        result.errors.append((rel, str(exc)))
        return
    cloud_only = is_cloud_only(file_attributes(st))
    row = db.get_file_by_path(conn, rel) or _casefold_row(conn, rel)
    moved_from: str | None = None
    if row is None:
        row = _pending_rename_row(conn, root, rel, st) or _find_moved(conn, root, rel, st)
        moved_from = None if row is None else row["rel_path"]

    unchanged = (
        row is not None
        and row["size"] == st.st_size
        and db.same_mtime(row["mtime_ns"], st.st_mtime_ns)
    )
    if unchanged and row["content_hash"] is not None:
        fields = {"cloud_only": cloud_only, "folder_id": folder_id, "last_seen_at": now}
        if row["rel_path"] != rel:  # moved, or case-only rename on disk
            fields["rel_path"] = rel
        if row["mtime_ns"] != st.st_mtime_ns:  # OneDrive cut it to whole seconds
            fields["mtime_ns"] = st.st_mtime_ns
        if not _update_row(conn, entry.path, row, fields, result, rel):
            return
        if moved_from is not None:
            result.moved.append((moved_from, rel))
        result.unchanged.append(rel)
        if cloud_only and hydrate and row["item_id"] is None and row["pending_json"] is None:
            # Hashed earlier, freed again, still unprocessed: the pipeline will
            # download it to extract it, so it is charged to a budget here (if
            # it does not fit, the budget is over and the pipeline skips it)
            # and listed for re-freeing.
            if not isinstance(hydrate, HydrateBudget) or hydrate.take(st.st_size):
                result.hydrated.append(rel)
        return

    content_hash: str | None = None
    if cloud_only and not _may_hydrate(hydrate, st.st_size):
        result.cloud_only_skipped.append(rel)
    else:
        if conn.in_transaction:  # would lock out other writers during a download
            raise RuntimeError("scan must not hold a transaction while hashing")
        try:
            content_hash = hash_file(entry.path)
        except FileNotFoundError:
            return  # gone since the folder was listed (e.g. renamed): not a new file
        except OSError as exc:
            result.errors.append((rel, str(exc)))
        else:
            result.hashed.append(rel)
            if cloud_only:
                result.hydrated.append(rel)
            cloud_only = False  # reading it brought the data local

    if row is None:
        def insert() -> None:
            db.insert_file(
                conn,
                rel_path=rel,
                size=st.st_size,
                mtime_ns=st.st_mtime_ns,
                content_hash=content_hash,
                cloud_only=cloud_only,
                folder_id=folder_id,
            )

        try:
            if _write_if_present(conn, entry.path, insert):
                result.added.append(rel)
            return
        except sqlite3.IntegrityError:
            # Another connection recorded this path since the lookup: update
            # that row instead of adding a second one.
            row = db.get_file_by_path(conn, rel)
            if row is None:
                raise
            unchanged = row["size"] == st.st_size and db.same_mtime(row["mtime_ns"], st.st_mtime_ns)
            if unchanged and content_hash is None:
                content_hash = row["content_hash"]

    # Changed, or unchanged but never hashed: a stale hash must not survive
    # a content change, so it is replaced (possibly by NULL).
    fields = {
        "size": st.st_size,
        "mtime_ns": st.st_mtime_ns,
        "content_hash": content_hash,
        "cloud_only": cloud_only,
        "folder_id": folder_id,
        "last_seen_at": now,
    }
    if row["rel_path"] != rel:
        fields["rel_path"] = rel
    if not _update_row(conn, entry.path, row, fields, result, rel):
        return
    if moved_from is not None:
        result.moved.append((moved_from, rel))
    (result.unchanged if unchanged else result.changed).append(rel)


def _update_row(
    conn: sqlite3.Connection,
    path: str,
    row: sqlite3.Row,
    fields: dict,
    result: ScanResult,
    rel: str,
) -> bool:
    """Update ``row`` with ``fields``; False if nothing was written.

    A write that moves the row to a new path is made only if the file is
    still there under that name (``_write_if_present``; for a case-only
    change the exact case is checked), so a stale listing cannot point a row
    back at a name a rename batch just left. A path clash with another row
    is reported in ``errors``.
    """
    try:
        if "rel_path" not in fields:
            with conn:
                db.update_file(conn, row["id"], **fields)
            return True
        case_only = row["rel_path"].casefold() == fields["rel_path"].casefold()
        return _write_if_present(
            conn, path, lambda: db.update_file(conn, row["id"], **fields), exact=case_only
        )
    except sqlite3.IntegrityError as exc:
        result.errors.append((rel, f"not recorded: {exc}"))
        return False
    except KeyError:  # the row was removed meanwhile (duplicate or folder removal)
        return False


def _find_missing(
    conn: sqlite3.Connection,
    folder_rel: str,
    seen: set[str],
    exts: tuple[str, ...],
    result: ScanResult,
    recursive: bool = True,
) -> None:
    """Report recorded files under ``folder_rel`` that the walk did not see.

    Non-recursive scans only consider files directly in ``folder_rel``.
    """
    prefix = (folder_rel + "/").casefold() if folder_rel else ""
    for (rel,) in conn.execute("SELECT rel_path FROM files ORDER BY rel_path"):
        key = rel.casefold()
        if not key.startswith(prefix) or key in seen:
            continue
        if not recursive and "/" in key[len(prefix):]:
            continue
        if exts and not key.endswith(exts):
            continue
        result.missing.append(rel)
