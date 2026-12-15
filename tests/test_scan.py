"""Tests for refdiver.scan. Temp directories only; never the real OneDrive."""

from __future__ import annotations

import builtins
import hashlib
import os
import sqlite3
import sys
from pathlib import Path

import pytest

from refdiver import db, scan


@pytest.fixture
def conn() -> sqlite3.Connection:
    connection = db.open_db(":memory:")
    yield connection
    connection.close()


@pytest.fixture
def library(tmp_path: Path) -> Path:
    """A fake OneDrive root with nested folders and a non-PDF file."""
    root = tmp_path / "OneDrive"
    (root / "Papers" / "PhD").mkdir(parents=True)
    (root / "Papers" / "Empty").mkdir()
    (root / "Papers" / "a.pdf").write_bytes(b"%PDF-1.4 alpha")
    (root / "Papers" / "PhD" / "b.PDF").write_bytes(b"%PDF-1.4 beta")
    (root / "Papers" / "notes.txt").write_text("not a pdf")
    return root


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class OpenGuard:
    """Replaces ``open``/``os.open``; fails on any open of a forbidden name."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, forbidden: set[str]) -> None:
        self.forbidden = forbidden
        self.opened: list[str] = []
        real_open, real_os_open = builtins.open, os.open

        def guarded_open(file, *args, **kwargs):
            self._check(file)
            return real_open(file, *args, **kwargs)

        def guarded_os_open(path, *args, **kwargs):
            self._check(path)
            return real_os_open(path, *args, **kwargs)

        monkeypatch.setattr(builtins, "open", guarded_open)
        monkeypatch.setattr(os, "open", guarded_os_open)

    def _check(self, file) -> None:
        if isinstance(file, int):
            return
        name = os.path.basename(os.fspath(file))
        self.opened.append(name)
        if name in self.forbidden:
            raise AssertionError(f"cloud-only file was opened: {name}")


def _mark(library: Path, rel: str, marked: set[tuple[int, int]]) -> None:
    st = (library / rel).stat()
    marked.add((st.st_size, st.st_mtime_ns))


# --- attribute check (mocked attributes) ------------------------------------


@pytest.mark.parametrize(
    ("attrs", "expected"),
    [
        (0, False),
        (0x20, False),  # ARCHIVE
        (0x80, False),  # NORMAL
        (0x400, False),  # REPARSE_POINT alone (a hydrated OneDrive file)
        (0x80000, False),  # PINNED
        (0x100000, False),  # UNPINNED alone
        (0x1000, True),  # OFFLINE
        (0x40000, True),  # RECALL_ON_OPEN
        (0x400000, True),  # RECALL_ON_DATA_ACCESS
        (0x400000 | 0x400 | 0x100000 | 0x20, True),  # typical OneDrive cloud-only
        (0x400 | 0x80000 | 0x20, False),  # typical "always keep on this device"
    ],
)
def test_is_cloud_only(attrs: int, expected: bool) -> None:
    assert scan.is_cloud_only(attrs) is expected


def test_file_attributes_reads_stat_field() -> None:
    class FakeStat:
        st_file_attributes = 0x401020

    assert scan.file_attributes(FakeStat()) == 0x401020  # type: ignore[arg-type]
    assert scan.file_attributes(object()) == 0  # type: ignore[arg-type]


# --- basic scan ---------------------------------------------------------------


def test_first_scan_records_files_and_folders(conn, library: Path) -> None:
    result = scan.scan_folder(conn, library, "Papers")

    assert result.added == ["Papers/a.pdf", "Papers/PhD/b.PDF"]
    assert result.hashed == result.added
    assert result.errors == []
    assert sorted(result.folders) == ["Papers", "Papers/Empty", "Papers/PhD"]

    a = db.get_file_by_path(conn, "Papers/a.pdf")
    st = (library / "Papers" / "a.pdf").stat()
    assert a["size"] == st.st_size
    assert a["mtime_ns"] == st.st_mtime_ns
    assert a["content_hash"] == _sha(b"%PDF-1.4 alpha")
    assert a["cloud_only"] == 0
    assert a["original_filename"] == "a.pdf"

    folders = {r["rel_path"]: r["id"] for r in conn.execute("SELECT * FROM folders")}
    assert set(folders) == {"Papers", "Papers/Empty", "Papers/PhD"}
    b = db.get_file_by_path(conn, "Papers/PhD/b.pdf")
    assert b["folder_id"] == folders["Papers/PhD"]
    assert a["folder_id"] == folders["Papers"]
    # Non-PDFs are ignored by default.
    assert db.get_file_by_path(conn, "Papers/notes.txt") is None


def test_absolute_folder_and_all_extensions(conn, library: Path) -> None:
    result = scan.scan_folder(conn, library, library / "Papers", extensions=())
    assert "Papers/notes.txt" in result.added


def test_folder_outside_root_rejected(conn, library: Path, tmp_path: Path) -> None:
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    with pytest.raises(ValueError):
        scan.scan_folder(conn, library, outside)


def test_missing_folder_raises(conn, library: Path) -> None:
    with pytest.raises(NotADirectoryError):
        scan.scan_folder(conn, library, "Nope")


# --- unchanged skip -----------------------------------------------------------


def test_rescan_skips_unchanged_without_opening(conn, library: Path, monkeypatch) -> None:
    scan.scan_folder(conn, library, "Papers")
    before = db.get_file_by_path(conn, "Papers/a.pdf")

    # Any open of a PDF during the rescan is a failure.
    guard = OpenGuard(monkeypatch, {"a.pdf", "b.PDF"})
    monkeypatch.setattr(scan, "hash_file", lambda p: pytest.fail(f"hashed {p}"))
    result = scan.scan_folder(conn, library, "Papers")

    assert result.unchanged == ["Papers/a.pdf", "Papers/PhD/b.PDF"]
    assert result.added == result.changed == result.hashed == []
    assert not any(name.lower().endswith(".pdf") for name in guard.opened)
    after = db.get_file_by_path(conn, "Papers/a.pdf")
    assert after["id"] == before["id"]
    assert after["content_hash"] == before["content_hash"]


def test_changed_file_is_rehashed(conn, library: Path) -> None:
    scan.scan_folder(conn, library, "Papers")
    path = library / "Papers" / "a.pdf"
    path.write_bytes(b"%PDF-1.4 alpha, edited")
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))

    result = scan.scan_folder(conn, library, "Papers")

    assert result.changed == ["Papers/a.pdf"]
    assert result.unchanged == ["Papers/PhD/b.PDF"]
    assert result.hashed == ["Papers/a.pdf"]
    row = db.get_file_by_path(conn, "Papers/a.pdf")
    assert row["content_hash"] == _sha(b"%PDF-1.4 alpha, edited")
    assert row["size"] == len(b"%PDF-1.4 alpha, edited")


def test_mtime_only_change_counts_as_changed(conn, library: Path) -> None:
    scan.scan_folder(conn, library, "Papers")
    path = library / "Papers" / "a.pdf"
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    result = scan.scan_folder(conn, library, "Papers")
    assert result.changed == ["Papers/a.pdf"]


def test_missing_files_reported_not_deleted(conn, library: Path) -> None:
    scan.scan_folder(conn, library, "Papers")
    (library / "Papers" / "PhD" / "b.PDF").unlink()
    result = scan.scan_folder(conn, library, "Papers")
    assert result.missing == ["Papers/PhD/b.PDF"]
    assert db.get_file_by_path(conn, "Papers/PhD/b.PDF") is not None


def test_missing_limited_to_scanned_folder(conn, library: Path) -> None:
    (library / "Other").mkdir()
    (library / "Other" / "c.pdf").write_bytes(b"%PDF c")
    scan.scan_folder(conn, library, "Other")
    result = scan.scan_folder(conn, library, "Papers")
    assert result.missing == []


def test_symlinked_dirs_not_followed(conn, library: Path, tmp_path: Path) -> None:
    target = tmp_path / "outside"
    target.mkdir()
    (target / "x.pdf").write_bytes(b"%PDF x")
    try:
        os.symlink(target, library / "Papers" / "link", target_is_directory=True)
    except OSError:
        pytest.skip("symlinks not permitted here")
    result = scan.scan_folder(conn, library, "Papers")
    assert all("link" not in rel for rel in result.added)


# --- cloud-only handling ------------------------------------------------------


def _setup_cloud(monkeypatch, library: Path, rels: list[str], bits: int) -> None:
    """Make ``scan.file_attributes`` add ``bits`` for the given files.

    A stat_result carries no name, so files are matched on (size, mtime_ns);
    the fixture files all differ in size.
    """
    marked: set[tuple[int, int]] = set()
    for rel in rels:
        _mark(library, rel, marked)
    real = scan.file_attributes
    monkeypatch.setattr(
        scan,
        "file_attributes",
        lambda st: real(st) | (bits if (st.st_size, st.st_mtime_ns) in marked else 0),
    )


@pytest.mark.parametrize("bits", [0x400000, 0x1000, 0x40000])
def test_cloud_only_file_never_opened_without_hydrate(
    conn, library: Path, monkeypatch, bits: int
) -> None:
    _setup_cloud(monkeypatch, library, ["Papers/PhD/b.PDF"], bits)
    guard = OpenGuard(monkeypatch, {"b.PDF"})

    result = scan.scan_folder(conn, library, "Papers")

    assert "b.PDF" not in guard.opened
    assert result.added == ["Papers/a.pdf", "Papers/PhD/b.PDF"]
    assert result.hashed == ["Papers/a.pdf"]
    assert result.cloud_only_skipped == ["Papers/PhD/b.PDF"]
    row = db.get_file_by_path(conn, "Papers/PhD/b.PDF")
    assert row["cloud_only"] == 1
    assert row["content_hash"] is None
    st = (library / "Papers" / "PhD" / "b.PDF").stat()
    assert (row["size"], row["mtime_ns"]) == (st.st_size, st.st_mtime_ns)

    # Rescan: still cloud-only, still unhashed, still never opened.
    result = scan.scan_folder(conn, library, "Papers")
    assert "b.PDF" not in guard.opened
    assert result.cloud_only_skipped == ["Papers/PhD/b.PDF"]
    assert result.hashed == []


def test_hydrate_flag_reads_cloud_only_file(conn, library: Path, monkeypatch) -> None:
    _setup_cloud(monkeypatch, library, ["Papers/PhD/b.PDF"], 0x400000)
    result = scan.scan_folder(conn, library, "Papers", hydrate=True)
    assert result.cloud_only_skipped == []
    assert "Papers/PhD/b.PDF" in result.hashed
    row = db.get_file_by_path(conn, "Papers/PhD/b.PDF")
    assert row["content_hash"] == _sha(b"%PDF-1.4 beta")
    assert row["cloud_only"] == 0


def test_unhashed_file_hashed_once_local(conn, library: Path, monkeypatch) -> None:
    """Seen cloud-only first; later made local (unchanged) -> hashed once."""
    with monkeypatch.context() as m:
        _setup_cloud(m, library, ["Papers/a.pdf"], 0x400000)
        scan.scan_folder(conn, library, "Papers")
    assert db.get_file_by_path(conn, "Papers/a.pdf")["content_hash"] is None

    result = scan.scan_folder(conn, library, "Papers")
    assert result.hashed == ["Papers/a.pdf"]
    assert result.unchanged == ["Papers/a.pdf", "Papers/PhD/b.PDF"]
    assert db.get_file_by_path(conn, "Papers/a.pdf")["content_hash"] == _sha(b"%PDF-1.4 alpha")

    result = scan.scan_folder(conn, library, "Papers")
    assert result.hashed == []


def test_file_set_back_to_cloud_only_is_not_reopened(conn, library: Path, monkeypatch) -> None:
    """Hashed once, then user frees space: rescan updates flag, never opens."""
    scan.scan_folder(conn, library, "Papers")
    _setup_cloud(monkeypatch, library, ["Papers/a.pdf"], 0x400000)
    guard = OpenGuard(monkeypatch, {"a.pdf"})

    result = scan.scan_folder(conn, library, "Papers", hydrate=True)

    assert "a.pdf" not in guard.opened
    assert "Papers/a.pdf" in result.unchanged
    row = db.get_file_by_path(conn, "Papers/a.pdf")
    assert row["cloud_only"] == 1
    assert row["content_hash"] == _sha(b"%PDF-1.4 alpha")


def test_changed_cloud_only_file_drops_stale_hash(conn, library: Path, monkeypatch) -> None:
    scan.scan_folder(conn, library, "Papers")
    path = library / "Papers" / "a.pdf"
    path.write_bytes(b"%PDF-1.4 alpha v2 from another machine")
    _setup_cloud(monkeypatch, library, ["Papers/a.pdf"], 0x400000)
    guard = OpenGuard(monkeypatch, {"a.pdf"})

    result = scan.scan_folder(conn, library, "Papers")

    assert "a.pdf" not in guard.opened
    assert result.changed == ["Papers/a.pdf"]
    assert result.cloud_only_skipped == ["Papers/a.pdf"]
    row = db.get_file_by_path(conn, "Papers/a.pdf")
    assert row["content_hash"] is None
    assert row["cloud_only"] == 1


@pytest.mark.skipif(sys.platform != "win32", reason="Windows file attributes")
def test_real_offline_attribute_detected_without_open(conn, library: Path, monkeypatch) -> None:
    """Set FILE_ATTRIBUTE_OFFLINE on a temp file for real; scandir must see it."""
    import ctypes

    path = library / "Papers" / "a.pdf"
    set_attrs = ctypes.windll.kernel32.SetFileAttributesW
    get_attrs = ctypes.windll.kernel32.GetFileAttributesW
    original = get_attrs(str(path))
    if not set_attrs(str(path), original | scan.FILE_ATTRIBUTE_OFFLINE):
        pytest.skip("cannot set OFFLINE attribute on this filesystem")
    try:
        guard = OpenGuard(monkeypatch, {"a.pdf"})
        result = scan.scan_folder(conn, library, "Papers")
        assert "a.pdf" not in guard.opened
        assert result.cloud_only_skipped == ["Papers/a.pdf"]
        assert db.get_file_by_path(conn, "Papers/a.pdf")["cloud_only"] == 1
    finally:
        set_attrs(str(path), original)


def test_unreadable_file_reported_and_retried(conn, library: Path, monkeypatch) -> None:
    def boom(path):
        raise PermissionError("locked")

    with monkeypatch.context() as m:
        m.setattr(scan, "hash_file", boom)
        result = scan.scan_folder(conn, library, "Papers")
    assert [rel for rel, _ in result.errors] == ["Papers/a.pdf", "Papers/PhD/b.PDF"]
    assert db.get_file_by_path(conn, "Papers/a.pdf")["content_hash"] is None

    result = scan.scan_folder(conn, library, "Papers")
    assert result.hashed == ["Papers/a.pdf", "Papers/PhD/b.PDF"]
    assert result.errors == []


# --- No write lock held while hashing (= downloading) ----------------------


def test_open_db_enables_wal_and_busy_timeout(tmp_path: Path) -> None:
    path = tmp_path / "lib.sqlite"
    conn = db.open_db(path)
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1  # NORMAL
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == db.BUSY_TIMEOUT_MS
    finally:
        conn.close()
    # WAL is persistent: a later plain connect (as the web UI uses) sees it.
    other = db.connect(path)
    try:
        assert other.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert other.execute("PRAGMA synchronous").fetchone()[0] == 1
        assert other.execute("PRAGMA busy_timeout").fetchone()[0] == db.BUSY_TIMEOUT_MS
    finally:
        other.close()


def test_no_transaction_open_while_hashing(tmp_path: Path, library: Path, monkeypatch) -> None:
    conn = db.open_db(tmp_path / "lib.sqlite")
    states: list[tuple[str, bool]] = []
    real_hash = scan.hash_file

    def spy(path):
        states.append((Path(path).name, conn.in_transaction))
        return real_hash(path)

    monkeypatch.setattr(scan, "hash_file", spy)
    try:
        # A changed file is hashed on the update path too, not only on insert.
        scan.scan_folder(conn, library, "Papers")
        (library / "Papers" / "a.pdf").write_bytes(b"%PDF-1.4 alpha v2")
        scan.scan_folder(conn, library, "Papers")
    finally:
        conn.close()
    assert states == [("a.pdf", False), ("b.PDF", False), ("a.pdf", False)]


def test_concurrent_writer_not_locked_out_during_hash(
    tmp_path: Path, library: Path, monkeypatch
) -> None:
    """Another connection (watcher, web write) can write while a file is hashed.

    Before the fix the scan held a RESERVED lock across every hash in a
    directory and this write failed with "database is locked".
    """
    db_path = tmp_path / "lib.sqlite"
    conn = db.open_db(db_path)
    writer = db.connect(db_path)
    writer.execute("PRAGMA busy_timeout = 200")  # fail fast if it would block
    reader = db.connect(db_path)
    real_hash = scan.hash_file
    errors: list[str] = []
    written: list[int] = []

    def hash_with_other_writer(path):
        digest = real_hash(path)  # the slow part (a download for cloud files)
        try:
            with writer:
                written.append(db.insert_item(writer, title=f"written during {Path(path).name}"))
            reader.execute("SELECT count(*) FROM items").fetchone()
        except sqlite3.OperationalError as exc:
            errors.append(str(exc))
        return digest

    monkeypatch.setattr(scan, "hash_file", hash_with_other_writer)
    try:
        result = scan.scan_folder(conn, library, "Papers", hydrate=True)
        assert errors == []
        assert len(written) == 2 and len(result.hashed) == 2
        # Both the scan's rows and the other writer's rows are committed.
        assert conn.execute("SELECT count(*) FROM items").fetchone()[0] == 2
        assert conn.execute("SELECT count(*) FROM files").fetchone()[0] == 2
    finally:
        for c in (writer, reader, conn):
            c.close()
