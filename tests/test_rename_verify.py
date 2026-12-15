"""Adversarial checks of rename/undo on temp dirs only (never the real OneDrive).

Regression tests for the fixes made
plus edge cases that were verified to behave.
"""

from __future__ import annotations

import os
import sqlite3
import threading
import unicodedata
from pathlib import Path

import pytest

from refdiver import db, rename, scan
from tests.test_rename import Library


@pytest.fixture
def lib(tmp_path: Path):
    library = Library(tmp_path)
    yield library
    library.conn.close()


def _rows(lib: Library) -> list[tuple]:
    return [tuple(r) for r in lib.conn.execute(
        "SELECT id, rel_path, item_id FROM files ORDER BY id")]


def _contents(lib: Library, folder: str = "Papers") -> dict[str, bytes]:
    return {n: (lib.root / folder / n).read_bytes() for n in lib.names(folder)}


# --- Concurrent scan between the disk rename and the DB update ----------------


def test_concurrent_scan_waits_and_sees_the_renamed_row(lib: Library, tmp_path, monkeypatch):
    """A scan (other connection, other thread) that lists the folder right after
    the disk rename must not record the new name as a new file."""
    fid = lib.add("a.pdf")
    real_rename = os.rename
    scan_out: dict = {}

    def scan_in_thread() -> None:
        conn = db.connect(tmp_path / "lib.sqlite")
        try:
            scan_out["result"] = scan.scan_folder(conn, lib.root, "Papers")
        except BaseException as exc:
            scan_out["error"] = exc
        finally:
            conn.close()

    threads = []

    def racing_rename(src, dst):
        real_rename(src, dst)
        if not threads:
            t = threading.Thread(target=scan_in_thread)
            threads.append(t)
            t.start()
            t.join(0.5)  # the scan lists the new name, then must wait for the lock
            assert t.is_alive(), "scan was able to write while the rename was unrecorded"

    monkeypatch.setattr(os, "rename", racing_rename)
    result = rename.apply_plan(lib.conn, lib.root, rename.plan_renames(lib.conn, lib.root))
    monkeypatch.setattr(os, "rename", real_rename)
    threads[0].join(10)

    assert "error" not in scan_out, scan_out.get("error")
    assert result.done == [("Papers/a.pdf", "Papers/Smith_2020.pdf")] and not result.failed
    assert _rows(lib) == [(fid, "Papers/Smith_2020.pdf", 1)]  # no phantom row
    assert scan_out["result"].added == [] and scan_out["result"].missing == []
    assert lib.names() == {"Smith_2020.pdf"}
    assert not lib.conn.in_transaction


def _integrity_error_after_rename(monkeypatch, before_raise=None):
    """Make ``_finish_op`` fail like a UNIQUE clash for the first op only."""
    real_finish = rename._finish_op
    calls = []

    def finish(conn, op):
        calls.append(op["id"])
        if len(calls) == 1:
            if before_raise is not None:
                before_raise()
            raise sqlite3.IntegrityError("UNIQUE constraint failed: files.rel_path")
        return real_finish(conn, op)

    monkeypatch.setattr(rename, "_finish_op", finish)


def test_revert_puts_name_back_when_free(lib: Library, monkeypatch) -> None:
    a = lib.add("a.pdf", data=b"A")
    b = lib.add("b.pdf", authors=[("Jones", "")])
    _integrity_error_after_rename(monkeypatch)
    result = rename.apply_plan(lib.conn, lib.root, rename.plan_renames(lib.conn, lib.root))
    assert result.failed[0][:2] == ("Papers/a.pdf", "Papers/Smith_2020.pdf")
    assert "rename reverted" in result.failed[0][2]
    assert result.done == [("Papers/b.pdf", "Papers/Jones_2020.pdf")]  # batch went on
    assert lib.names() == {"a.pdf", "Jones_2020.pdf"}
    assert lib.rel(a) == "Papers/a.pdf" and lib.rel(b) == "Papers/Jones_2020.pdf"
    assert lib.states(result.batch_id) == ["failed", "done"]


def test_revert_never_overwrites_a_file_that_took_the_old_name(lib: Library, monkeypatch):
    lib.add("a.pdf", data=b"original")
    lib.add("b.pdf", authors=[("Jones", "")])

    def intruder() -> None:
        (lib.root / "Papers" / "a.pdf").write_bytes(b"intruder")

    _integrity_error_after_rename(monkeypatch, intruder)
    result = rename.apply_plan(lib.conn, lib.root, rename.plan_renames(lib.conn, lib.root))
    assert "old name is taken; left as is" in result.failed[0][2]
    assert len(result.done) == 1  # no exception: the batch continued
    files = _contents(lib)
    assert files["a.pdf"] == b"intruder" and files["Smith_2020.pdf"] == b"original"
    assert lib.states(result.batch_id) == ["failed", "done"]
    assert not lib.conn.in_transaction


def test_failed_revert_does_not_abort_the_batch(lib: Library, monkeypatch) -> None:
    lib.add("a.pdf")
    lib.add("b.pdf", authors=[("Jones", "")])
    real_rename = os.rename
    calls = []

    def flaky(src, dst):
        calls.append(dst)
        if len(calls) == 2:  # the revert of the first op
            raise PermissionError(13, "locked by the sync client")
        return real_rename(src, dst)

    _integrity_error_after_rename(monkeypatch)
    monkeypatch.setattr(os, "rename", flaky)
    result = rename.apply_plan(lib.conn, lib.root, rename.plan_renames(lib.conn, lib.root))
    monkeypatch.setattr(os, "rename", real_rename)
    assert "renaming back failed (PermissionError" in result.failed[0][2]
    assert result.done == [("Papers/b.pdf", "Papers/Jones_2020.pdf")]
    assert lib.states(result.batch_id) == ["failed", "done"]


def test_unexpected_error_rolls_back_and_releases_the_lock(lib: Library, tmp_path, monkeypatch):
    lib.add("a.pdf")
    monkeypatch.setattr(rename, "_finish_op", lambda conn, op: (_ for _ in ()).throw(KeyError("x")))
    with pytest.raises(KeyError):
        rename.apply_plan(lib.conn, lib.root, rename.plan_renames(lib.conn, lib.root))
    assert not lib.conn.in_transaction
    other = sqlite3.connect(tmp_path / "lib.sqlite", timeout=0)
    try:
        with other:  # the write lock is free again
            other.execute("UPDATE rename_batches SET template = template")
    finally:
        other.close()
    monkeypatch.undo()
    msgs = rename.recover_interrupted(lib.conn, lib.root)
    assert any("completed interrupted rename" in m for m in msgs)
    assert lib.rel(1) == "Papers/Smith_2020.pdf"


# --- edge cases verified to behave ------------------------------------------------


def test_crash_mid_undo_then_recover_and_finish(lib: Library, monkeypatch) -> None:
    ids = [lib.add(f"{n}.pdf", authors=[(n.upper(), "")]) for n in ("a", "b", "c")]
    first = rename.apply_plan(lib.conn, lib.root, rename.plan_renames(lib.conn, lib.root))
    real_finish = rename._finish_op
    calls = []

    def crash(conn, op):
        calls.append(1)
        if len(calls) == 2:
            raise KeyboardInterrupt
        return real_finish(conn, op)

    monkeypatch.setattr(rename, "_finish_op", crash)
    with pytest.raises(KeyboardInterrupt):
        rename.undo_batch(lib.conn, lib.root)
    monkeypatch.setattr(rename, "_finish_op", real_finish)
    assert lib.names() == {"A_2020.pdf", "b.pdf", "c.pdf"}  # b renamed on disk only

    again = rename.undo_batch(lib.conn, lib.root, first.batch_id)
    assert any("completed interrupted rename" in m for m in again.recovered)
    assert lib.names() == {"a.pdf", "b.pdf", "c.pdf"}
    assert [lib.rel(i) for i in ids] == ["Papers/a.pdf", "Papers/b.pdf", "Papers/c.pdf"]
    assert lib.states(first.batch_id) == ["undone", "undone", "undone"]


def test_two_connections_apply_the_same_plan(lib: Library, tmp_path) -> None:
    lib.add("a.pdf")
    other = db.connect(tmp_path / "lib.sqlite")
    try:
        p1 = rename.plan_renames(lib.conn, lib.root)
        p2 = rename.plan_renames(other, lib.root)
        r1 = rename.apply_plan(lib.conn, lib.root, p1)
        r2 = rename.apply_plan(other, lib.root, p2)
    finally:
        other.close()
    assert len(r1.done) == 1 and r2.done == [] and "library path changed" in r2.failed[0][2]
    assert lib.names() == {"Smith_2020.pdf"}


def test_non_ascii_case_only_rename_and_undo(lib: Library) -> None:
    fid = lib.add("müller_2020.pdf", authors=[("Müller", "")])
    plan = rename.plan_renames(lib.conn, lib.root)
    assert plan.renames[0].case_only
    assert not rename.apply_plan(lib.conn, lib.root, plan).failed
    assert lib.names() == {"Müller_2020.pdf"} and lib.rel(fid) == "Papers/Müller_2020.pdf"
    rename.undo_batch(lib.conn, lib.root)
    assert lib.names() == {"müller_2020.pdf"} and lib.rel(fid) == "Papers/müller_2020.pdf"


def test_deep_folder_name_is_cut_to_max_path(lib: Library) -> None:
    rel = "Papers"
    while len(str((lib.root / rel).absolute())) < 225:
        rel += "/dddddddddd"
    (lib.root / rel).mkdir(parents=True)
    lib.add("p.pdf", folder=rel, title="A very long title " * 10)
    plan = rename.plan_renames(lib.conn, lib.root, "author-year-title")
    (entry,) = plan.renames
    new_abs = db.from_rel_path(entry.new_rel_path, lib.root).absolute()
    assert rename.utf16_len(str(new_abs)) <= rename.MAX_PATH_LEN
    assert not rename.apply_plan(lib.conn, lib.root, plan).failed
    assert new_abs.exists()


# --- A scan whose folder listing is stale ---------------------------------------


@pytest.mark.parametrize("cloud_only", [False, True])
def test_scan_listing_before_rename_adds_no_phantom(
    lib: Library, tmp_path, monkeypatch, cloud_only: bool
):
    """The scan lists the folder, then a batch renames the file, then the scan
    reaches the old name: no row for the old name (hashed or cloud-only)."""
    fid = lib.add("a.pdf")
    scan.scan_folder(lib.conn, lib.root, "Papers")
    if cloud_only:
        monkeypatch.setattr(scan, "file_attributes", lambda st: scan.FILE_ATTRIBUTE_OFFLINE)
        # The row must need recording again, so the scan reaches the insert/update path.
        with lib.conn:
            lib.conn.execute("UPDATE files SET content_hash = NULL")
    other = db.connect(tmp_path / "lib.sqlite")
    real_record = scan._record_file
    fired = []

    def record(conn, root, entry, rel, *args, **kw):
        if not fired:  # the folder was listed; now a rename batch runs
            fired.append(1)
            rename.apply_plan(other, lib.root, rename.plan_renames(other, lib.root))
        return real_record(conn, root, entry, rel, *args, **kw)

    monkeypatch.setattr(scan, "_record_file", record)
    try:
        res = scan.scan_folder(lib.conn, lib.root, "Papers")
    finally:
        other.close()
    assert _rows(lib) == [(fid, "Papers/Smith_2020.pdf", 1)]
    assert res.added == [] and res.errors == []
    # The rename is still undoable (the phantom row used to block it).
    monkeypatch.undo()
    undo = rename.undo_batch(lib.conn, lib.root)
    assert len(undo.done) == 1 and lib.names() == {"a.pdf"}


def test_scan_hash_of_a_vanished_file_is_not_an_error_or_a_row(lib: Library, monkeypatch):
    (lib.root / "Papers" / "new.pdf").write_bytes(b"%PDF new")

    def gone(path):
        os.rename(path, lib.root / "Papers" / "renamed.pdf")
        raise FileNotFoundError(2, "No such file", str(path))

    monkeypatch.setattr(scan, "hash_file", gone)
    res = scan.scan_folder(lib.conn, lib.root, "Papers", recursive=False)
    assert res.added == [] and res.errors == [] and _rows(lib) == []


def test_scan_insert_race_updates_the_concurrent_row(lib: Library, tmp_path, monkeypatch):
    """Another connection records the same path between lookup and insert."""
    (lib.root / "Papers" / "new.pdf").write_bytes(b"%PDF new")
    real_hash = scan.hash_file

    def hash_and_race(path):
        digest = real_hash(path)
        other = db.connect(tmp_path / "lib.sqlite")
        try:
            with other:
                db.insert_file(other, rel_path="Papers/new.pdf", size=1, mtime_ns=1)
        finally:
            other.close()
        return digest

    monkeypatch.setattr(scan, "hash_file", hash_and_race)
    res = scan.scan_folder(lib.conn, lib.root, "Papers")
    (row,) = lib.conn.execute("SELECT * FROM files").fetchall()
    st = (lib.root / "Papers" / "new.pdf").stat()
    assert (row["size"], row["mtime_ns"]) == (st.st_size, st.st_mtime_ns)
    assert row["content_hash"] == real_hash(lib.root / "Papers" / "new.pdf")
    assert res.changed == ["Papers/new.pdf"] and res.errors == []


def test_stale_listing_does_not_undo_a_case_only_rename_in_the_db(
    lib: Library, tmp_path, monkeypatch
):
    fid = lib.add("smith_2020.pdf")
    other = db.connect(tmp_path / "lib.sqlite")
    real_record = scan._record_file
    fired = []

    def record(conn, root, entry, rel, *args, **kw):
        if not fired:
            fired.append(1)
            rename.apply_plan(other, lib.root, rename.plan_renames(other, lib.root))
        return real_record(conn, root, entry, rel, *args, **kw)

    monkeypatch.setattr(scan, "_record_file", record)
    try:
        scan.scan_folder(lib.conn, lib.root, "Papers")
    finally:
        other.close()
    assert lib.names() == {"Smith_2020.pdf"} and lib.rel(fid) == "Papers/Smith_2020.pdf"


# --- Crash between the disk rename and the commit, then a scan ------------------


def _crash_after_disk_rename(lib: Library, monkeypatch) -> int:
    real_finish = rename._finish_op
    monkeypatch.setattr(
        rename, "_finish_op", lambda conn, op: (_ for _ in ()).throw(KeyboardInterrupt())
    )
    with pytest.raises(KeyboardInterrupt):
        rename.apply_plan(lib.conn, lib.root, rename.plan_renames(lib.conn, lib.root))
    monkeypatch.setattr(rename, "_finish_op", real_finish)
    return rename.list_batches(lib.conn)[0]["id"]


def test_scan_after_crash_treats_pending_rename_as_move(lib: Library, monkeypatch) -> None:
    fid = lib.add("a.pdf")
    batch = _crash_after_disk_rename(lib, monkeypatch)
    assert lib.names() == {"Smith_2020.pdf"} and lib.rel(fid) == "Papers/a.pdf"

    monkeypatch.setattr(scan, "hash_file", lambda p: pytest.fail(f"hashed {p}"))
    res = scan.scan_folder(lib.conn, lib.root, "Papers")
    assert res.added == [] and res.missing == []
    assert res.moved == [("Papers/a.pdf", "Papers/Smith_2020.pdf")]
    assert _rows(lib) == [(fid, "Papers/Smith_2020.pdf", 1)]

    msgs = rename.recover_interrupted(lib.conn, lib.root)
    assert any("completed interrupted rename" in m for m in msgs)
    assert lib.states(batch) == ["done"]
    undo = rename.undo_batch(lib.conn, lib.root)
    assert len(undo.done) == 1 and lib.names() == {"a.pdf"} and lib.rel(fid) == "Papers/a.pdf"


def test_scan_after_crash_does_not_claim_a_different_file(lib: Library, monkeypatch) -> None:
    """A pending op only makes the file at its new name a move if size/mtime match."""
    lib.add("a.pdf")
    real_rename = os.rename

    def swap(src, dst):  # the "renamed" file is replaced by a different one
        real_rename(src, dst)
        Path(dst).write_bytes(b"something else entirely")

    monkeypatch.setattr(os, "rename", swap)
    batch = _crash_after_disk_rename(lib, monkeypatch)
    monkeypatch.setattr(os, "rename", real_rename)
    res = scan.scan_folder(lib.conn, lib.root, "Papers")
    assert res.added == ["Papers/Smith_2020.pdf"] and res.moved == []
    msgs = rename.recover_interrupted(lib.conn, lib.root)
    assert lib.states(batch) == ["failed"] and msgs


# --- Files are identified by row + size/mtime, not by name only ----------------


def test_undo_leaves_an_unrelated_file_at_the_new_name_alone(lib: Library) -> None:
    lib.add("a.pdf", data=b"paper A")
    batch = rename.apply_plan(lib.conn, lib.root, rename.plan_renames(lib.conn, lib.root))
    os.rename(lib.root / "Papers" / "Smith_2020.pdf", lib.root / "Papers" / "mine.pdf")
    (lib.root / "Papers" / "Smith_2020.pdf").write_bytes(b"unrelated, different size")
    undo = rename.undo_batch(lib.conn, lib.root)
    assert _contents(lib)["Smith_2020.pdf"] == b"unrelated, different size"
    assert undo.done == [] and "not the file the library recorded" in undo.skipped[0][1]
    assert lib.states(batch.batch_id) == ["done"]  # still undoable after a rescan


def test_apply_refuses_a_different_file_at_the_planned_source(lib: Library) -> None:
    lib.add("a.pdf", data=b"paper A")
    plan = rename.plan_renames(lib.conn, lib.root)
    os.rename(lib.root / "Papers" / "a.pdf", lib.root / "Papers" / "mine.pdf")
    (lib.root / "Papers" / "a.pdf").write_bytes(b"unrelated, different size")
    result = rename.apply_plan(lib.conn, lib.root, plan)
    assert result.done == [] and "not the file the library recorded" in result.failed[0][2]
    assert lib.names() == {"a.pdf", "mine.pdf"}


def test_recover_refuses_a_different_file_at_the_new_name(lib: Library) -> None:
    lib.add("a.pdf", data=b"paper A")
    with lib.conn:
        cur = lib.conn.execute("INSERT INTO rename_batches(kind) VALUES ('rename')")
        lib.conn.execute(
            "INSERT INTO rename_ops(batch_id, seq, file_id, old_rel_path, new_rel_path) "
            "VALUES (?, 0, 1, 'Papers/a.pdf', 'Papers/Smith_2020.pdf')", (cur.lastrowid,))
    (lib.root / "Papers" / "a.pdf").unlink()  # source vanished...
    (lib.root / "Papers" / "Smith_2020.pdf").write_bytes(b"some other file")  # ...another came
    msgs = rename.recover_interrupted(lib.conn, lib.root)
    assert "not the file the library recorded" in msgs[0]
    assert lib.rel(1) == "Papers/a.pdf" and lib.states(cur.lastrowid) == ["failed"]


# --- Plain undo after a redo -----------------------------------------------------


def test_plain_undo_after_redo_undoes_the_redo(lib: Library) -> None:
    lib.add("a.pdf")
    rename.apply_plan(lib.conn, lib.root, rename.plan_renames(lib.conn, lib.root))
    lib.add("b.pdf", authors=[("Jones", "")])
    rename.apply_plan(lib.conn, lib.root, rename.plan_renames(lib.conn, lib.root))
    undo = rename.undo_batch(lib.conn, lib.root)
    rename.undo_batch(lib.conn, lib.root, undo.batch_id)  # redo
    rename.undo_batch(lib.conn, lib.root)
    assert lib.names() == {"Smith_2020.pdf", "b.pdf"}
    # Further plain undos keep walking back, never redoing.
    rename.undo_batch(lib.conn, lib.root)
    assert lib.names() == {"a.pdf", "b.pdf"}
    with pytest.raises(rename.RenameError, match="Nothing to undo"):
        rename.undo_batch(lib.conn, lib.root)


# --- Each directory is listed once per batch ------------------------------------


def test_each_directory_is_listed_once_per_batch(lib: Library, monkeypatch) -> None:
    for n in range(30):
        lib.add(f"p{n}.pdf", authors=[(f"Author{n}", "")])
    plan = rename.plan_renames(lib.conn, lib.root)
    real_scandir = os.scandir
    calls = []

    def counting(path=None):
        calls.append(path)
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", counting)
    result = rename.apply_plan(lib.conn, lib.root, plan)
    assert len(result.done) == 30 and len(calls) == 1
    calls.clear()
    undo = rename.undo_batch(lib.conn, lib.root)
    assert len(undo.done) == 30 and len(calls) == 1
    assert lib.names() == {f"p{n}.pdf" for n in range(30)}


def test_batch_cache_tracks_its_own_renames(lib: Library, monkeypatch) -> None:
    """The cached listing follows the batch's renames, so a later op cannot take a
    look-alike of a name an earlier op created (even with the fresh stat disabled)."""
    (lib.root / "Papers" / "a.pdf").write_bytes(b"A")
    listings = rename._Listings(lib.root)
    assert listings.exact("Papers/a.pdf") and not listings.exact("Papers/A.pdf")
    listings.moved("Papers/a.pdf", "Papers/Smith_2020.pdf")
    assert not listings.exact("Papers/a.pdf") and listings.exact("Papers/Smith_2020.pdf")
    assert listings.alike("Papers/SMITH_2020.pdf")
    assert not listings.alike("Papers/Smith_2020.pdf", besides="Smith_2020.pdf")
    monkeypatch.setattr(os.path, "lexists", lambda p: False)
    assert rename._target_taken(listings, lib.root, "Papers/b.pdf", "Papers/smith_2020.pdf")
    assert not rename._target_taken(listings, lib.root, "Papers/b.pdf", "Papers/new.pdf")


# --- NITs -----------------------------------------------------------------------------


def test_nfd_spelling_counts_as_taken(lib: Library) -> None:
    (lib.root / "Papers" / unicodedata.normalize("NFD", "Müller_2020.pdf")).write_bytes(b"x")
    lib.add("x.pdf", authors=[("Müller", "")])
    plan = rename.plan_renames(lib.conn, lib.root)
    assert plan.renames[0].new_rel_path == "Papers/Müller_2020_2.pdf"


def test_nfd_file_can_be_renamed_to_its_nfc_spelling(lib: Library) -> None:
    fid = lib.add(unicodedata.normalize("NFD", "Müller_2020.pdf"), authors=[("Müller", "")])
    plan = rename.plan_renames(lib.conn, lib.root)
    assert plan.renames[0].new_rel_path == "Papers/Müller_2020.pdf"
    assert not rename.apply_plan(lib.conn, lib.root, plan).failed
    assert lib.names() == {"Müller_2020.pdf"} and lib.rel(fid) == "Papers/Müller_2020.pdf"


def test_non_ascii_case_variant_row_blocks_the_target(lib: Library) -> None:
    lib.add("x.pdf", authors=[("Müller", "")])
    plan = rename.plan_renames(lib.conn, lib.root)
    lib.add("MÜLLER_2020.pdf", on_disk=False)  # recorded after the preview
    result = rename.apply_plan(lib.conn, lib.root, plan)
    assert result.done == [] and "used by another library file" in result.failed[0][2]
    assert lib.names() == {"x.pdf"}


def test_reserved_name_cut_stays_within_max_name_len() -> None:
    name = rename.fit_name("CON." + "x" * 300, ".pdf", 10)
    assert name is not None and rename.utf16_len(name) <= rename.MAX_NAME_LEN
    assert name.startswith("CON_.")
