"""Files moved or renamed outside the app and non-recursive scans.

Temp dirs only. Cloud-only state is simulated by patching ``scan.file_attributes``.
"""

from __future__ import annotations

import builtins
import hashlib
import os
import shutil
import sqlite3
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
    root = tmp_path / "OneDrive"
    (root / "Papers" / "PhD").mkdir(parents=True)
    (root / "Papers" / "a.pdf").write_bytes(b"%PDF-1.4 alpha")
    (root / "Papers" / "PhD" / "b.PDF").write_bytes(b"%PDF-1.4 beta")
    return root


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class OpenGuard:
    """Fails any ``open``/``os.open`` of a forbidden file name."""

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
            raise AssertionError(f"file was opened: {name}")


def _mark_cloud_only(monkeypatch, library: Path, rel: str) -> None:
    """Report RECALL_ON_DATA_ACCESS for the file with this (size, mtime_ns).

    The key survives ``os.rename``, which is what a move does.
    """
    st = (library / rel).stat()
    key = (st.st_size, st.st_mtime_ns)
    real = scan.file_attributes
    monkeypatch.setattr(
        scan,
        "file_attributes",
        lambda s: real(s) | (0x400000 if (s.st_size, s.st_mtime_ns) == key else 0),
    )


def _no_hashing(monkeypatch) -> None:
    monkeypatch.setattr(scan, "hash_file", lambda p: pytest.fail(f"hashed {p}"))


def _count(conn, table: str) -> int:
    return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


# --- moves -------------------------------------------------------------------------


def test_moved_file_keeps_its_row_and_is_not_reopened(conn, library: Path, monkeypatch) -> None:
    scan.scan_folder(conn, library, "Papers")
    old = db.get_file_by_path(conn, "Papers/a.pdf")
    with conn:
        item_id = db.insert_item(conn, title="Kept", status="matched")
        db.update_file(conn, old["id"], item_id=item_id)

    (library / "Papers" / "Moved").mkdir()
    os.rename(library / "Papers" / "a.pdf", library / "Papers" / "Moved" / "a.pdf")
    guard = OpenGuard(monkeypatch, {"a.pdf"})
    _no_hashing(monkeypatch)

    result = scan.scan_folder(conn, library, "Papers")

    assert "a.pdf" not in guard.opened
    assert result.moved == [("Papers/a.pdf", "Papers/Moved/a.pdf")]
    assert result.added == [] and result.missing == []
    assert "Papers/Moved/a.pdf" in result.unchanged
    assert _count(conn, "files") == 2
    row = db.get_file_by_path(conn, "Papers/Moved/a.pdf")
    assert row["id"] == old["id"] and row["item_id"] == item_id
    assert row["content_hash"] == old["content_hash"] == _sha(b"%PDF-1.4 alpha")
    assert row["folder_id"] == db.get_or_create_folder(conn, "Papers/Moved")
    assert db.get_file_by_path(conn, "Papers/a.pdf") is None


def test_moved_cloud_only_file_is_not_hydrated(conn, library: Path, monkeypatch) -> None:
    _mark_cloud_only(monkeypatch, library, "Papers/PhD/b.PDF")
    guard = OpenGuard(monkeypatch, {"b.PDF"})
    scan.scan_folder(conn, library, "Papers")
    before = db.get_file_by_path(conn, "Papers/PhD/b.PDF")
    assert before["cloud_only"] == 1 and before["content_hash"] is None

    (library / "Papers" / "Other").mkdir()
    os.rename(library / "Papers" / "PhD" / "b.PDF", library / "Papers" / "Other" / "b.PDF")
    result = scan.scan_folder(conn, library, "Papers", hydrate=False)

    assert "b.PDF" not in guard.opened
    assert result.moved == [("Papers/PhD/b.PDF", "Papers/Other/b.PDF")]
    assert result.added == [] and result.missing == []
    assert result.cloud_only_skipped == ["Papers/Other/b.PDF"]
    after = db.get_file_by_path(conn, "Papers/Other/b.PDF")
    assert after["id"] == before["id"] and after["cloud_only"] == 1
    assert _count(conn, "files") == 2


def test_hydrate_scan_after_move_reads_the_file_once_as_the_same_row(
    conn, library: Path, monkeypatch
) -> None:
    _mark_cloud_only(monkeypatch, library, "Papers/PhD/b.PDF")
    scan.scan_folder(conn, library, "Papers")
    before = db.get_file_by_path(conn, "Papers/PhD/b.PDF")
    (library / "Papers" / "Other").mkdir()
    os.rename(library / "Papers" / "PhD" / "b.PDF", library / "Papers" / "Other" / "b.PDF")

    result = scan.scan_folder(conn, library, "Papers", hydrate=True)

    assert result.moved == [("Papers/PhD/b.PDF", "Papers/Other/b.PDF")]
    assert result.hashed == ["Papers/Other/b.PDF"]
    assert _count(conn, "files") == 2
    assert db.get_file_by_path(conn, "Papers/Other/b.PDF")["id"] == before["id"]


def test_renamed_folder_moves_all_its_files(conn, library: Path, monkeypatch) -> None:
    (library / "Papers" / "PhD" / "c.pdf").write_bytes(b"%PDF-1.4 gamma gamma")
    scan.scan_folder(conn, library, "Papers")
    ids = {r["rel_path"]: r["id"] for r in conn.execute("SELECT id, rel_path FROM files")}
    os.rename(library / "Papers" / "PhD", library / "Papers" / "Doctorate")
    _no_hashing(monkeypatch)

    result = scan.scan_folder(conn, library, "Papers")

    assert sorted(result.moved) == [
        ("Papers/PhD/b.PDF", "Papers/Doctorate/b.PDF"),
        ("Papers/PhD/c.pdf", "Papers/Doctorate/c.pdf"),
    ]
    assert result.added == [] and result.missing == []
    assert _count(conn, "files") == 3
    assert db.get_file_by_path(conn, "Papers/Doctorate/b.PDF")["id"] == ids["Papers/PhD/b.PDF"]
    assert db.get_file_by_path(conn, "Papers/Doctorate/c.pdf")["id"] == ids["Papers/PhD/c.pdf"]


def test_move_is_found_when_only_the_destination_folder_is_scanned(conn, library: Path) -> None:
    """The watcher scans only the destination; the old path is checked on disk."""
    scan.scan_folder(conn, library, "Papers")
    (library / "Elsewhere").mkdir()
    os.rename(library / "Papers" / "a.pdf", library / "Elsewhere" / "a.pdf")

    result = scan.scan_folder(conn, library, "Elsewhere")

    assert result.moved == [("Papers/a.pdf", "Elsewhere/a.pdf")]
    assert result.added == []
    assert _count(conn, "files") == 2


def test_ambiguous_move_is_treated_as_new(conn, tmp_path: Path) -> None:
    root = tmp_path / "root"
    for folder in ("A", "B"):
        (root / folder).mkdir(parents=True)
        path = root / folder / "x.pdf"
        path.write_bytes(b"%PDF-1.4 same size")
        os.utime(path, ns=(10**18, 10**18))
    scan.scan_folder(conn, root, "")
    (root / "C").mkdir()
    (root / "D").mkdir()
    os.rename(root / "A" / "x.pdf", root / "C" / "x.pdf")
    os.rename(root / "B" / "x.pdf", root / "D" / "x.pdf")

    result = scan.scan_folder(conn, root, "")

    assert result.moved == []
    assert result.added == ["C/x.pdf", "D/x.pdf"]
    assert result.missing == ["A/x.pdf", "B/x.pdf"]
    assert _count(conn, "files") == 4


def test_copy_is_a_new_file_not_a_move(conn, library: Path) -> None:
    scan.scan_folder(conn, library, "Papers")
    (library / "Papers" / "Copy").mkdir()
    shutil.copy2(library / "Papers" / "a.pdf", library / "Papers" / "Copy" / "a.pdf")

    result = scan.scan_folder(conn, library, "Papers")

    assert result.moved == []
    assert result.added == ["Papers/Copy/a.pdf"]
    assert _count(conn, "files") == 3


@pytest.mark.parametrize("change", ["mtime", "size", "name"])
def test_not_a_move_when_mtime_size_or_name_differ(conn, library: Path, change: str) -> None:
    scan.scan_folder(conn, library, "Papers")
    dst = library / "Papers" / "PhD" / ("renamed.pdf" if change == "name" else "a.pdf")
    os.rename(library / "Papers" / "a.pdf", dst)
    if change == "mtime":
        st = dst.stat()
        os.utime(dst, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    if change == "size":
        dst.write_bytes(b"%PDF-1.4 alpha, longer now")

    result = scan.scan_folder(conn, library, "Papers")

    assert result.moved == []
    assert result.added == [dst.relative_to(library).as_posix()]
    assert result.missing == ["Papers/a.pdf"]


def test_move_detection_ignores_case_in_the_file_name(conn, library: Path) -> None:
    scan.scan_folder(conn, library, "Papers")
    os.rename(library / "Papers" / "a.pdf", library / "Papers" / "PhD" / "A.PDF")

    result = scan.scan_folder(conn, library, "Papers")

    assert result.moved == [("Papers/a.pdf", "Papers/PhD/A.PDF")]
    assert _count(conn, "files") == 2


# --- Non-ASCII case-only renames ----------------------------------------------------


def test_non_ascii_case_only_rename_is_the_same_file(conn, tmp_path: Path, monkeypatch) -> None:
    """COLLATE NOCASE folds ASCII only, so this used to create a second row."""
    root = tmp_path / "root"
    root.mkdir()
    (root / "Über.pdf").write_bytes(b"%PDF-1.4 uber")
    scan.scan_folder(conn, root, "")
    first = db.get_file_by_path(conn, "Über.pdf")
    os.rename(root / "Über.pdf", root / "über.pdf")
    _no_hashing(monkeypatch)

    result = scan.scan_folder(conn, root, "")

    assert result.added == [] and result.missing == []
    assert _count(conn, "files") == 1
    row = conn.execute("SELECT * FROM files").fetchone()
    assert row["id"] == first["id"] and row["rel_path"] == "über.pdf"


def test_non_ascii_folder_case_rename_keeps_files(conn, tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "root"
    (root / "Ünï").mkdir(parents=True)
    (root / "Ünï" / "p.pdf").write_bytes(b"%PDF-1.4 p")
    scan.scan_folder(conn, root, "")
    os.rename(root / "Ünï", root / "ünï")
    _no_hashing(monkeypatch)

    result = scan.scan_folder(conn, root, "")

    assert result.added == [] and result.missing == []
    assert _count(conn, "files") == 1
    assert conn.execute("SELECT rel_path FROM files").fetchone()[0] == "ünï/p.pdf"


# --- recursive=False ----------------------------------------------------------------------


def test_non_recursive_scan_sees_only_the_folder_itself(conn, library: Path) -> None:
    scan.scan_folder(conn, library, "Papers")
    (library / "Papers" / "new.pdf").write_bytes(b"%PDF-1.4 new")
    (library / "Papers" / "PhD" / "deep.pdf").write_bytes(b"%PDF-1.4 deep")
    os.remove(library / "Papers" / "PhD" / "b.PDF")
    os.remove(library / "Papers" / "a.pdf")

    result = scan.scan_folder(conn, library, "Papers", recursive=False)

    assert result.folders == ["Papers"]
    assert result.added == ["Papers/new.pdf"]
    assert result.missing == ["Papers/a.pdf"]  # not Papers/PhD/b.PDF: not looked at
    assert db.get_file_by_path(conn, "Papers/PhD/deep.pdf") is None


# --- OneDrive cuts a moved placeholder's mtime to whole seconds ---------------------------

PRECISE_NS = 1792101946417772600
WHOLE_NS = 1792101946000000000


def _set_mtime(path: Path, ns: int) -> None:
    os.utime(path, ns=(ns, ns))


def test_mtime_cut_to_whole_seconds_keeps_the_hash(conn, library: Path, monkeypatch) -> None:
    """Seen on real placeholders: ~10 s after a rename OneDrive rewrites the mtime."""
    path = library / "Papers" / "a.pdf"
    _set_mtime(path, PRECISE_NS)
    scan.scan_folder(conn, library, "Papers")
    before = db.get_file_by_path(conn, "Papers/a.pdf")
    _set_mtime(path, WHOLE_NS)
    _no_hashing(monkeypatch)

    result = scan.scan_folder(conn, library, "Papers", hydrate=True)

    assert "Papers/a.pdf" in result.unchanged and result.changed == []
    assert result.hashed == [] and result.hydrated == []
    after = db.get_file_by_path(conn, "Papers/a.pdf")
    assert after["content_hash"] == before["content_hash"] is not None
    assert after["mtime_ns"] == WHOLE_NS  # the record follows the disk


def test_mtime_rounded_up_is_still_a_change(conn, library: Path) -> None:
    path = library / "Papers" / "a.pdf"
    _set_mtime(path, PRECISE_NS)
    scan.scan_folder(conn, library, "Papers")
    _set_mtime(path, WHOLE_NS + 1_000_000_000)

    result = scan.scan_folder(conn, library, "Papers")

    assert result.changed == ["Papers/a.pdf"] and result.hashed == ["Papers/a.pdf"]


def test_offline_move_of_placeholder_with_cut_mtime_is_a_move(
    conn, library: Path, monkeypatch
) -> None:
    """Moved while refdiver was not running; OneDrive cut the mtime before the scan."""
    path = library / "Papers" / "a.pdf"
    _set_mtime(path, PRECISE_NS)
    scan.scan_folder(conn, library, "Papers")
    old = db.get_file_by_path(conn, "Papers/a.pdf")
    with conn:
        item_id = db.insert_item(conn, title="Kept", status="needs_review")
        db.update_file(conn, old["id"], item_id=item_id)

    (library / "Papers" / "Moved").mkdir()
    moved = library / "Papers" / "Moved" / "a.pdf"
    os.rename(path, moved)
    _set_mtime(moved, WHOLE_NS)
    _mark_cloud_only(monkeypatch, library, "Papers/Moved/a.pdf")
    guard = OpenGuard(monkeypatch, {"a.pdf"})
    _no_hashing(monkeypatch)

    result = scan.scan_folder(conn, library, "Papers", hydrate=True)

    assert "a.pdf" not in guard.opened
    assert result.moved == [("Papers/a.pdf", "Papers/Moved/a.pdf")]
    assert result.added == [] and result.missing == [] and result.hydrated == []
    assert _count(conn, "files") == 2
    row = db.get_file_by_path(conn, "Papers/Moved/a.pdf")
    assert row["id"] == old["id"] and row["item_id"] == item_id
    assert row["content_hash"] == old["content_hash"] and row["mtime_ns"] == WHOLE_NS
    assert row["cloud_only"] == 1
