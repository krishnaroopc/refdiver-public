"""Tests for refdiver.rename on temp dirs only (never the real OneDrive)."""

from __future__ import annotations

import builtins
import os
import sqlite3
import sys
from pathlib import Path

import pytest

from refdiver import db, rename, scan


# --- helpers ------------------------------------------------------------------


class Library:
    """A temp OneDrive root plus a local DB (outside the root)."""

    def __init__(self, tmp_path: Path) -> None:
        self.root = tmp_path / "OneDrive"
        (self.root / "Papers").mkdir(parents=True)
        self.conn = db.open_db(tmp_path / "lib.sqlite")
        rename.ensure_schema(self.conn)

    def add(
        self,
        name: str,
        *,
        authors=(("Smith", "Jane"),),
        year: int | None = 2020,
        title: str = "Quantum gravity basics",
        status: str = "matched",
        folder: str = "Papers",
        data: bytes | None = None,
        on_disk: bool = True,
    ) -> int:
        """Create the PDF (unless ``on_disk`` is False) and its item/file rows."""
        rel = f"{folder}/{name}" if folder else name
        path = db.from_rel_path(rel, self.root)
        if on_disk:
            path.write_bytes(data if data is not None else f"%PDF {name}".encode())
            st = path.stat()
            size, mtime = st.st_size, st.st_mtime_ns
        else:
            size, mtime = 10, 1
        with self.conn:
            item = db.insert_item(
                self.conn, title=title, year=year, status=status, authors=list(authors)
            )
            fid = db.insert_file(
                self.conn, rel_path=rel, size=size, mtime_ns=mtime, item_id=item,
                folder_id=db.get_or_create_folder(self.conn, folder), content_hash="h",
            )
        return fid

    def rel(self, file_id: int) -> str:
        return self.conn.execute(
            "SELECT rel_path FROM files WHERE id = ?", (file_id,)
        ).fetchone()[0]

    def names(self, folder: str = "Papers") -> set[str]:
        return set(os.listdir(self.root / folder))

    def states(self, batch_id: int) -> list[str]:
        return [r[0] for r in self.conn.execute(
            "SELECT state FROM rename_ops WHERE batch_id = ? ORDER BY seq", (batch_id,))]


@pytest.fixture
def lib(tmp_path: Path):
    library = Library(tmp_path)
    yield library
    library.conn.close()


def _snapshot(lib: Library) -> tuple:
    disk = sorted(
        (str(p.relative_to(lib.root)), p.stat().st_size, p.stat().st_mtime_ns)
        for p in lib.root.rglob("*")
    )
    return disk, list(lib.conn.iterdump())


class OpenGuard:
    """Fails on any Python-level open of a forbidden file name."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, forbidden: set[str]) -> None:
        real_open, real_os_open = builtins.open, os.open

        def check(file) -> None:
            if not isinstance(file, int) and os.path.basename(os.fspath(file)) in forbidden:
                raise AssertionError(f"file was opened: {file}")

        def guarded_open(file, *a, **kw):
            check(file)
            return real_open(file, *a, **kw)

        def guarded_os_open(path, *a, **kw):
            check(path)
            return real_os_open(path, *a, **kw)

        monkeypatch.setattr(builtins, "open", guarded_open)
        monkeypatch.setattr(os, "open", guarded_os_open)


# --- templates and sanitising ---------------------------------------------------


def test_named_and_custom_templates() -> None:
    assert rename.resolve_template("author_year") == "{author}_{year}"
    assert rename.resolve_template("author-year-title") == "{author}-{year}-{title}"
    assert rename.resolve_template("{year} {authors} - {title}") == "{year} {authors} - {title}"
    assert rename.resolve_template("{author}_{year}.pdf") == "{author}_{year}"


@pytest.mark.parametrize(
    "template",
    [
        "{author.__class__}",  # attribute access
        "{author[0]}",  # index access
        "{year:>10}",  # format spec
        "{author!r}",  # conversion
        "{}",  # positional
        "{0}",
        "{evil}",
        "no placeholders",
        "{author}/{year}",  # path separator
        "..\\{author}",
        "{author}:{year}",
        "{author",  # malformed
    ],
)
def test_unsafe_templates_rejected(template: str) -> None:
    with pytest.raises(rename.RenameError):
        rename.resolve_template(template)


@pytest.mark.parametrize(
    "stem, expected",
    [
        ("CON", "CON_"),
        ("nul", "nul_"),
        ("Com1", "Com1_"),
        ("LPT¹", "LPT¹_"),
        ("AUX.backup", "AUX_.backup"),
        ("CONSTANT", "CONSTANT"),
        ("  Smith_2020. . ", "Smith_2020"),
        ("A<b>c:d\"e/f\\g|h?i*j\x01k", "A b c d e f g h i j k"),
        ("...hidden", "hidden"),
    ],
)
def test_finalize_stem(stem: str, expected: str) -> None:
    assert rename.finalize_stem(stem) == expected


def test_placeholder_values() -> None:
    item = {
        "id": 7, "year": 2021, "title": "A/B testing: why?  " + "word " * 40,
        "journal": "J. Chem. Phys.", "doi": "10.1063/5.0001",
        "authors": [{"family": "Smith", "given": "J"}, {"family": "Jones", "given": ""},
                    {"family": "Lee", "given": ""}],
    }
    v = rename.placeholder_values(item)
    assert v["author"] == "Smith" and v["authors"] == "Smith et al"
    assert v["title"].startswith("A B testing why word")
    assert len(v["title"]) <= rename.MAX_TITLE_LEN and not v["title"].endswith(" ")
    assert v["doi"] == "10.1063_5.0001" and v["year"] == "2021" and v["id"] == "7"
    item["authors"] = item["authors"][:2]
    assert rename.placeholder_values(item)["authors"] == "Smith and Jones"


def test_fit_name_limits() -> None:
    long_stem = "x" * 400
    name = rename.fit_name(long_stem, ".pdf", 10)
    assert name.endswith(".pdf") and rename.utf16_len(name) == rename.MAX_NAME_LEN
    # Deep directory: the whole path must stay within MAX_PATH.
    name = rename.fit_name(long_stem, ".pdf", 200, "_2")
    assert 200 + 1 + rename.utf16_len(name) <= rename.MAX_PATH_LEN and name.endswith("_2.pdf")
    assert rename.fit_name(long_stem, ".pdf", 250) is None
    # Astral characters count as two UTF-16 units.
    name = rename.fit_name("\U0001F600" * 200, ".pdf", 10)
    assert rename.utf16_len(name) <= rename.MAX_NAME_LEN


# --- dry run -------------------------------------------------------------------------


def test_dry_run_touches_nothing(lib: Library) -> None:
    lib.add("paper1.pdf")
    lib.add("paper2.pdf", authors=[("Jones", "A")], year=2019)
    lib.add("review.pdf", status="needs_review")
    before = _snapshot(lib)
    plan = rename.plan_renames(lib.conn, lib.root, "author_year")
    assert _snapshot(lib) == before
    assert [(e.old_rel_path, e.new_rel_path) for e in plan.renames] == [
        ("Papers/paper1.pdf", "Papers/Smith_2020.pdf"),
        ("Papers/paper2.pdf", "Papers/Jones_2019.pdf"),
    ]
    # needs_review items are not renamed (and not listed unless selected).
    assert all(e.old_rel_path != "Papers/review.pdf" for e in plan.entries)
    assert "Smith_2020" in rename.format_plan(plan)


def test_status_and_missing_fields_skipped(lib: Library) -> None:
    review = lib.add("review.pdf", status="needs_review")
    no_year = lib.add("noyear.pdf", year=None)
    no_author = lib.add("noauthor.pdf", authors=())
    gone = lib.add("gone.pdf", on_disk=False)
    plan = rename.plan_renames(lib.conn, lib.root, "author_year",
                               file_ids=[review, no_year, no_author, gone])
    reasons = {e.file_id: e.reason for e in plan.skipped}
    assert reasons == {
        review: "item status is needs_review",
        no_year: "item has no year",
        no_author: "item has no author",
        gone: "file not found on disk",
    }
    assert plan.renames == []


def test_already_named_is_same(lib: Library) -> None:
    lib.add("Smith_2020.pdf")
    plan = rename.plan_renames(lib.conn, lib.root)
    assert [e.action for e in plan.entries] == ["same"] and plan.renames == []


def test_author_year_title_and_unicode(lib: Library) -> None:
    lib.add("x.pdf", authors=[("Müller", "Ä")], title="Über α-helices: a «study»?")
    plan = rename.plan_renames(lib.conn, lib.root, "author-year-title")
    assert plan.renames[0].new_rel_path == "Papers/Müller-2020-Über α-helices a «study».pdf"
    result = rename.apply_plan(lib.conn, lib.root, plan)
    assert not result.failed
    assert "Müller-2020-Über α-helices a «study».pdf" in lib.names()


# --- collisions -----------------------------------------------------------------------


def test_collisions_get_suffix(lib: Library) -> None:
    a = lib.add("a.pdf")
    b = lib.add("b.pdf")
    # An unrelated file on disk and a library row whose file is missing both
    # occupy names.
    (lib.root / "Papers" / "Jones_2019.pdf").write_bytes(b"other")
    c = lib.add("c.pdf", authors=[("Jones", "")], year=2019)
    lib.add("Lee_2018.pdf", on_disk=False)
    d = lib.add("d.pdf", authors=[("Lee", "")], year=2018)
    plan = rename.plan_renames(lib.conn, lib.root)
    new = {e.file_id: e.new_rel_path for e in plan.renames}
    assert new == {
        a: "Papers/Smith_2020.pdf",
        b: "Papers/Smith_2020_2.pdf",
        c: "Papers/Jones_2019_2.pdf",
        d: "Papers/Lee_2018_2.pdf",
    }
    assert {e.file_id for e in plan.collisions} == {b, c, d}
    result = rename.apply_plan(lib.conn, lib.root, plan)
    assert len(result.done) == 4 and not result.failed
    assert (lib.root / "Papers" / "Jones_2019.pdf").read_bytes() == b"other"
    # Re-planning is stable: everything is already named.
    assert rename.plan_renames(lib.conn, lib.root).renames == []


def test_current_names_are_never_targets(lib: Library) -> None:
    """A file already called Smith_2020.pdf keeps it; others get suffixes."""
    other = lib.add("zzz.pdf")
    keeper = lib.add("Smith_2020.pdf")
    plan = rename.plan_renames(lib.conn, lib.root)
    new = {e.file_id: (e.action, e.new_rel_path) for e in plan.entries}
    assert new[keeper] == ("same", "Papers/Smith_2020.pdf")
    assert new[other] == ("rename", "Papers/Smith_2020_2.pdf")


def test_case_only_rename_and_undo(lib: Library) -> None:
    fid = lib.add("smith_2020.pdf")
    plan = rename.plan_renames(lib.conn, lib.root)
    (entry,) = plan.renames
    assert entry.case_only and entry.new_rel_path == "Papers/Smith_2020.pdf"
    result = rename.apply_plan(lib.conn, lib.root, plan)
    assert result.done and not result.failed
    assert lib.names() == {"Smith_2020.pdf"} and lib.rel(fid) == "Papers/Smith_2020.pdf"
    rename.undo_batch(lib.conn, lib.root)
    assert lib.names() == {"smith_2020.pdf"} and lib.rel(fid) == "Papers/smith_2020.pdf"


def test_reserved_name_avoided(lib: Library) -> None:
    lib.add("p.pdf", authors=[("Con", "")])
    plan = rename.plan_renames(lib.conn, lib.root, "{author}")
    assert plan.renames[0].new_rel_path == "Papers/Con_.pdf"
    assert not rename.apply_plan(lib.conn, lib.root, plan).failed
    assert "Con_.pdf" in lib.names()


# --- apply and undo --------------------------------------------------------------------


def test_apply_renames_logs_and_keeps_scan_skip(lib: Library, monkeypatch) -> None:
    a = lib.add("paper1.pdf")
    b = lib.add("paper2.pdf", authors=[("Jones", "A")], year=2019)
    scan.scan_folder(lib.conn, lib.root, "Papers")  # record real hashes
    before = {r["id"]: (r["size"], r["mtime_ns"]) for r in lib.conn.execute("SELECT * FROM files")}

    result = rename.apply_plan(lib.conn, lib.root, rename.plan_renames(lib.conn, lib.root))
    assert sorted(result.done) == [
        ("Papers/paper1.pdf", "Papers/Smith_2020.pdf"),
        ("Papers/paper2.pdf", "Papers/Jones_2019.pdf"),
    ]
    assert lib.names() == {"Smith_2020.pdf", "Jones_2019.pdf"}
    assert lib.rel(a) == "Papers/Smith_2020.pdf" and lib.rel(b) == "Papers/Jones_2019.pdf"
    assert lib.states(result.batch_id) == ["done", "done"]
    for fid, (size, mtime) in before.items():
        st = db.from_rel_path(lib.rel(fid), lib.root).stat()
        assert (st.st_size, st.st_mtime_ns) == (size, mtime)

    # The scan sees renamed files as unchanged: nothing hashed, added or missing.
    monkeypatch.setattr(scan, "hash_file", lambda p: pytest.fail(f"hashed {p}"))
    res = scan.scan_folder(lib.conn, lib.root, "Papers")
    assert sorted(res.unchanged) == ["Papers/Jones_2019.pdf", "Papers/Smith_2020.pdf"]
    assert res.added == [] and res.missing == [] and res.hashed == []


def test_undo_restores_and_undo_of_undo(lib: Library) -> None:
    a = lib.add("paper1.pdf")
    b = lib.add("paper2.pdf", authors=[("Jones", "A")], year=2019)
    first = rename.apply_plan(lib.conn, lib.root, rename.plan_renames(lib.conn, lib.root))

    undo = rename.undo_batch(lib.conn, lib.root)
    assert len(undo.done) == 2 and not undo.failed and undo.batch_id != first.batch_id
    assert lib.names() == {"paper1.pdf", "paper2.pdf"}
    assert lib.rel(a) == "Papers/paper1.pdf" and lib.rel(b) == "Papers/paper2.pdf"
    assert lib.states(first.batch_id) == ["undone", "undone"]
    with pytest.raises(rename.RenameError, match="Nothing to undo"):
        rename.undo_batch(lib.conn, lib.root)

    # Undoing the undo batch redoes the renames.
    redo = rename.undo_batch(lib.conn, lib.root, undo.batch_id)
    assert len(redo.done) == 2 and lib.names() == {"Smith_2020.pdf", "Jones_2019.pdf"}
    assert lib.states(undo.batch_id) == ["undone", "undone"]
    kinds = [(b["kind"], b["undoes_batch_id"]) for b in rename.list_batches(lib.conn)]
    assert kinds == [("undo", undo.batch_id), ("undo", first.batch_id), ("rename", None)]


def test_undo_walks_back_through_batches(lib: Library) -> None:
    fid = lib.add("p.pdf")
    rename.apply_plan(lib.conn, lib.root, rename.plan_renames(lib.conn, lib.root, "author_year"))
    rename.apply_plan(
        lib.conn, lib.root, rename.plan_renames(lib.conn, lib.root, "author-year-title")
    )
    assert lib.rel(fid) == "Papers/Smith-2020-Quantum gravity basics.pdf"
    rename.undo_batch(lib.conn, lib.root)
    assert lib.rel(fid) == "Papers/Smith_2020.pdf" and lib.names() == {"Smith_2020.pdf"}
    rename.undo_batch(lib.conn, lib.root)
    assert lib.rel(fid) == "Papers/p.pdf" and lib.names() == {"p.pdf"}


def test_undo_never_overwrites_or_follows_later_changes(lib: Library) -> None:
    a = lib.add("a.pdf")
    b = lib.add("b.pdf", authors=[("Jones", "")])
    batch = rename.apply_plan(lib.conn, lib.root, rename.plan_renames(lib.conn, lib.root))
    # A new file now uses a's old name; b was renamed again by the user.
    (lib.root / "Papers" / "a.pdf").write_bytes(b"new file")
    with lib.conn:
        db.update_file(lib.conn, b, rel_path="Papers/mine.pdf")
    os.rename(lib.root / "Papers" / "Jones_2020.pdf", lib.root / "Papers" / "mine.pdf")

    undo = rename.undo_batch(lib.conn, lib.root, batch.batch_id)
    assert undo.done == [] and undo.batch_id is None
    reasons = dict(undo.skipped)
    assert "taken again" in reasons["Papers/Smith_2020.pdf"]
    assert "renamed again" in reasons["Papers/Jones_2020.pdf"]
    assert (lib.root / "Papers" / "a.pdf").read_bytes() == b"new file"
    assert lib.names() == {"a.pdf", "Smith_2020.pdf", "mine.pdf"}
    assert lib.rel(a) == "Papers/Smith_2020.pdf"
    assert lib.states(batch.batch_id) == ["done", "done"]  # still undoable later


def test_target_created_after_preview_is_not_overwritten(lib: Library) -> None:
    lib.add("a.pdf", data=b"original")
    plan = rename.plan_renames(lib.conn, lib.root)
    (lib.root / "Papers" / "Smith_2020.pdf").write_bytes(b"intruder")
    result = rename.apply_plan(lib.conn, lib.root, plan)
    assert result.done == [] and "not overwriting" in result.failed[0][2]
    assert (lib.root / "Papers" / "Smith_2020.pdf").read_bytes() == b"intruder"
    assert (lib.root / "Papers" / "a.pdf").read_bytes() == b"original"
    assert lib.states(result.batch_id) == ["failed"]


def test_windows_rename_refuses_to_overwrite(lib: Library, monkeypatch) -> None:
    """Even if the pre-check misses a target, os.rename does not replace it."""
    if sys.platform != "win32":
        pytest.skip("os.rename overwrites on POSIX; the pre-check covers that")
    lib.add("a.pdf", data=b"original")
    plan = rename.plan_renames(lib.conn, lib.root)
    (lib.root / "Papers" / "Smith_2020.pdf").write_bytes(b"intruder")
    monkeypatch.setattr(rename, "_target_taken", lambda *a: False)
    result = rename.apply_plan(lib.conn, lib.root, plan)
    assert result.done == [] and "FileExistsError" in result.failed[0][2]
    assert (lib.root / "Papers" / "Smith_2020.pdf").read_bytes() == b"intruder"


def test_source_vanished_after_preview(lib: Library) -> None:
    a = lib.add("a.pdf")
    b = lib.add("b.pdf", authors=[("Jones", "")])
    plan = rename.plan_renames(lib.conn, lib.root)
    (lib.root / "Papers" / "a.pdf").unlink()
    result = rename.apply_plan(lib.conn, lib.root, plan)
    assert result.done == [("Papers/b.pdf", "Papers/Jones_2020.pdf")]
    assert result.failed[0][:2] == ("Papers/a.pdf", "Papers/Smith_2020.pdf")
    assert "not found" in result.failed[0][2]
    assert lib.rel(a) == "Papers/a.pdf" and lib.rel(b) == "Papers/Jones_2020.pdf"


def test_library_changed_after_preview(lib: Library) -> None:
    a = lib.add("a.pdf")
    plan = rename.plan_renames(lib.conn, lib.root)
    with lib.conn:
        db.update_file(lib.conn, a, rel_path="Papers/elsewhere.pdf")
    result = rename.apply_plan(lib.conn, lib.root, plan)
    assert "library path changed" in result.failed[0][2]
    assert lib.names() == {"a.pdf"}


def test_partial_failure_mid_batch(lib: Library, monkeypatch) -> None:
    ids = [lib.add(f"{n}.pdf", authors=[(n.upper(), "")]) for n in ("a", "b", "c")]
    real_rename = os.rename
    calls = []

    def flaky(src, dst):
        calls.append(src)
        if len(calls) == 2:
            raise PermissionError(13, "The process cannot access the file")
        return real_rename(src, dst)

    monkeypatch.setattr(os, "rename", flaky)
    result = rename.apply_plan(lib.conn, lib.root, rename.plan_renames(lib.conn, lib.root))
    monkeypatch.setattr(os, "rename", real_rename)

    assert [d[0] for d in result.done] == ["Papers/a.pdf", "Papers/c.pdf"]
    assert result.failed[0][0] == "Papers/b.pdf" and "PermissionError" in result.failed[0][2]
    assert lib.states(result.batch_id) == ["done", "failed", "done"]
    assert lib.names() == {"A_2020.pdf", "b.pdf", "C_2020.pdf"}
    assert [lib.rel(i) for i in ids] == ["Papers/A_2020.pdf", "Papers/b.pdf", "Papers/C_2020.pdf"]

    undo = rename.undo_batch(lib.conn, lib.root)
    assert len(undo.done) == 2 and not undo.failed
    assert lib.names() == {"a.pdf", "b.pdf", "c.pdf"}
    assert [lib.rel(i) for i in ids] == ["Papers/a.pdf", "Papers/b.pdf", "Papers/c.pdf"]
    assert lib.states(result.batch_id) == ["undone", "failed", "undone"]


def test_crash_mid_batch_is_recovered_and_undoable(lib: Library, monkeypatch) -> None:
    """Crash after the 2nd rename on disk, before its DB update."""
    ids = [lib.add(f"{n}.pdf", authors=[(n.upper(), "")]) for n in ("a", "b", "c")]
    real_finish = rename._finish_op
    calls = []

    def crash(conn, op):
        calls.append(op["id"])
        if len(calls) == 2:
            raise KeyboardInterrupt
        return real_finish(conn, op)

    monkeypatch.setattr(rename, "_finish_op", crash)
    plan = rename.plan_renames(lib.conn, lib.root)
    with pytest.raises(KeyboardInterrupt):
        rename.apply_plan(lib.conn, lib.root, plan)
    monkeypatch.setattr(rename, "_finish_op", real_finish)

    batch_id = rename.list_batches(lib.conn)[0]["id"]
    assert lib.states(batch_id) == ["done", "pending", "pending"]
    # Disk has b renamed, the DB does not yet.
    assert lib.names() == {"A_2020.pdf", "B_2020.pdf", "c.pdf"}
    assert lib.rel(ids[1]) == "Papers/b.pdf"

    undo = rename.undo_batch(lib.conn, lib.root)
    assert any("completed interrupted rename" in m for m in undo.recovered)
    assert any("not done" in m for m in undo.recovered)
    assert lib.states(batch_id) == ["undone", "undone", "failed"]
    assert lib.names() == {"a.pdf", "b.pdf", "c.pdf"}
    assert [lib.rel(i) for i in ids] == ["Papers/a.pdf", "Papers/b.pdf", "Papers/c.pdf"]


def test_recover_ambiguous_leaves_files_alone(lib: Library) -> None:
    lib.add("a.pdf")
    with lib.conn:
        cur = lib.conn.execute("INSERT INTO rename_batches(kind) VALUES ('rename')")
        lib.conn.execute(
            "INSERT INTO rename_ops(batch_id, seq, file_id, old_rel_path, new_rel_path) "
            "VALUES (?, 0, 1, 'Papers/a.pdf', 'Papers/Smith_2020.pdf')", (cur.lastrowid,))
    (lib.root / "Papers" / "Smith_2020.pdf").write_bytes(b"other")
    msgs = rename.recover_interrupted(lib.conn, lib.root)
    assert "both names exist" in msgs[0]
    assert lib.names() == {"a.pdf", "Smith_2020.pdf"} and lib.rel(1) == "Papers/a.pdf"


def test_cloud_only_file_renamed_without_opening(lib: Library, monkeypatch) -> None:
    """A cloud-only placeholder is renamed by name only: never opened."""
    fid = lib.add("cloud.pdf")
    path = lib.root / "Papers" / "cloud.pdf"
    with lib.conn:
        db.update_file(lib.conn, fid, cloud_only=True, content_hash=None)
    mtime = path.stat().st_mtime_ns
    real_offline = False
    if sys.platform == "win32":
        import ctypes

        k32 = ctypes.windll.kernel32
        attrs = k32.GetFileAttributesW(str(path))
        real_offline = bool(k32.SetFileAttributesW(str(path), attrs | scan.FILE_ATTRIBUTE_OFFLINE))
    try:
        OpenGuard(monkeypatch, {"cloud.pdf", "Smith_2020.pdf"})
        monkeypatch.setattr(scan, "hash_file", lambda p: pytest.fail("hashed"))
        plan = rename.plan_renames(lib.conn, lib.root)
        result = rename.apply_plan(lib.conn, lib.root, plan)
        assert result.done == [("Papers/cloud.pdf", "Papers/Smith_2020.pdf")]
        new = lib.root / "Papers" / "Smith_2020.pdf"
        if real_offline:
            assert scan.file_attributes(new.stat()) & scan.FILE_ATTRIBUTE_OFFLINE
        assert new.stat().st_mtime_ns == mtime
        row = db.get_file_by_path(lib.conn, "Papers/Smith_2020.pdf")
        assert row["cloud_only"] == 1 and row["mtime_ns"] == mtime

        rename.undo_batch(lib.conn, lib.root)
        assert lib.names() == {"cloud.pdf"}
    finally:
        if real_offline:
            k32.SetFileAttributesW(str(path), attrs)


def test_undo_log_must_not_live_in_onedrive(tmp_path: Path) -> None:
    root = tmp_path / "OneDrive"
    root.mkdir()
    conn = db.open_db(root / "lib.sqlite")
    try:
        plan = rename.plan_renames(conn, root)
        with pytest.raises(rename.RenameError, match="inside the OneDrive root"):
            rename.apply_plan(conn, root, plan)
    finally:
        conn.close()


def test_ensure_schema_idempotent(lib: Library) -> None:
    rename.ensure_schema(lib.conn)
    rename.ensure_schema(lib.conn)
    with pytest.raises(sqlite3.IntegrityError):
        with lib.conn:
            lib.conn.execute("INSERT INTO rename_batches(kind) VALUES ('delete')")


def test_undo_after_onedrive_cut_mtime_to_whole_seconds(lib: Library) -> None:
    """~10 s after a placeholder is renamed, OneDrive rewrites its mtime in whole seconds."""
    fid = lib.add("paper.pdf")
    precise, whole = 1792101946417772600, 1792101946000000000
    os.utime(lib.root / "Papers" / "paper.pdf", ns=(precise, precise))
    with lib.conn:
        db.update_file(lib.conn, fid, mtime_ns=precise)
    rename.apply_plan(lib.conn, lib.root, rename.plan_renames(lib.conn, lib.root))
    assert lib.rel(fid) == "Papers/Smith_2020.pdf"
    os.utime(lib.root / "Papers" / "Smith_2020.pdf", ns=(whole, whole))

    undo = rename.undo_batch(lib.conn, lib.root)

    assert len(undo.done) == 1 and not undo.skipped and not undo.failed
    assert lib.rel(fid) == "Papers/paper.pdf" and lib.names() == {"paper.pdf"}


def test_file_ext_keeps_pdf_for_a_file_named_just_pdf() -> None:
    assert rename.file_ext("paper.PDF") == ".PDF"
    assert rename.file_ext(".pdf") == ".pdf" and rename.file_ext("..pdf") == ".pdf"
    assert rename.file_ext("README") == ""
