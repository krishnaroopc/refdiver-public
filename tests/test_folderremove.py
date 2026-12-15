"""Tests for refdiver.folderremove (temp DBs and temp trees under tmp_path only)."""

from __future__ import annotations

import builtins
import hashlib
import json
import os
import shutil
from datetime import datetime
from pathlib import Path

import pytest

from refdiver import db, duplicates, folderremove, rename
from refdiver.folderremove import FolderRemoveError, apply_remove, preview_remove


class Lib:
    """A temp library: file DB (WAL, like the real one) and a tree of fake PDFs."""

    def __init__(self, tmp_path: Path, name: str = "lib.sqlite") -> None:
        self.root = tmp_path / "root"
        self.root.mkdir()
        self.db_path = tmp_path / "dbdir" / name
        self.conn = db.open_db(self.db_path)

    def item(self, title: str, *files: str, authors=(("Smith", "Ann"),), **fields) -> int:
        with self.conn:
            item_id = db.insert_item(self.conn, title=title, authors=list(authors), **fields)
        for rel in files:
            self.file(rel, item_id)
        return item_id

    def file(self, rel: str, item_id: int | None = None) -> int:
        path = db.from_rel_path(rel, self.root)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"%PDF-1.4 " + rel.encode("utf-8"))
        st = path.stat()
        with self.conn:
            folder = db.get_or_create_folder(self.conn, rel.rsplit("/", 1)[0] if "/" in rel else "")
            return db.insert_file(self.conn, rel_path=rel, size=st.st_size,
                                  mtime_ns=st.st_mtime_ns, item_id=item_id, folder_id=folder)

    def folder(self, rel: str) -> int:
        with self.conn:
            return db.get_or_create_folder(self.conn, rel)

    def counts(self) -> dict[str, int]:
        tables = ["items", "files", "folders", "authors", "item_authors", "item_groups",
                  "user_groups", "dup_dismissed", "items_fts"]
        return {t: self.conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in tables}

    def rels(self) -> set[str]:
        return {r[0] for r in self.conn.execute("SELECT rel_path FROM files")}

    def item_ids(self) -> set[int]:
        return {r[0] for r in self.conn.execute("SELECT id FROM items")}

    def pdf_hashes(self) -> dict[str, str]:
        return {
            p.relative_to(self.root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(self.root.rglob("*")) if p.is_file()
        }


@pytest.fixture
def lib(tmp_path: Path) -> Lib:
    library = Lib(tmp_path)
    yield library
    library.conn.close()


def _under(lib: Lib, folder: str) -> set[str]:
    return {r["rel_path"] for r in folderremove.files_under(lib.conn, folder)}


# --- matching ----------------------------------------------------------------


def test_segment_boundary(lib: Lib) -> None:
    lib.item("x", "a/b/x.pdf")
    lib.item("y", "a/b/c/y.pdf")
    lib.item("z", "a/bc/z.pdf")
    lib.item("w", "a/b.pdf")
    lib.item("v", "ab/b/v.pdf")
    assert _under(lib, "a/b") == {"a/b/x.pdf", "a/b/c/y.pdf"}
    assert _under(lib, "a/b/") == {"a/b/x.pdf", "a/b/c/y.pdf"}
    assert _under(lib, "a") == {"a/b/x.pdf", "a/b/c/y.pdf", "a/bc/z.pdf", "a/b.pdf"}
    plan = preview_remove(lib.conn, "a/b")
    assert plan.files == 2 and plan.items_deleted == 2
    result = apply_remove(lib.conn, lib.db_path, "a/b")
    assert result.files_removed == 2
    assert lib.rels() == {"a/bc/z.pdf", "a/b.pdf", "ab/b/v.pdf"}


def test_case_insensitive_and_unicode(lib: Lib) -> None:
    lib.item("x", "Papers/Magnetic/x.pdf")
    lib.item("u", "über/u.pdf")
    lib.item("s", "straße/s.pdf")
    assert _under(lib, "papers/MAGNETIC") == {"Papers/Magnetic/x.pdf"}
    assert _under(lib, "ÜBER") == {"über/u.pdf"}
    # Full case folding would equate these; NTFS does not, so neither do we.
    assert _under(lib, "strasse") == set()
    assert _under(lib, "STRASSE") == set()
    assert _under(lib, "straße") == {"straße/s.pdf"}


def test_wildcard_characters_are_literal(lib: Lib) -> None:
    lib.item("1", "a_c/1.pdf")
    lib.item("2", "abc/2.pdf")
    lib.item("3", "50%/3.pdf")
    lib.item("4", "50x/4.pdf")
    lib.item("5", "500/5.pdf")
    lib.item("6", "[x]/6.pdf")
    lib.item("7", "x/7.pdf")
    assert _under(lib, "a_c") == {"a_c/1.pdf"}
    assert _under(lib, "50%") == {"50%/3.pdf"}
    assert _under(lib, "[x]") == {"[x]/6.pdf"}
    assert _under(lib, "%") == set()
    assert _under(lib, "_") == set()
    assert _under(lib, "*") == set()
    apply_remove(lib.conn, lib.db_path, "a_c")
    apply_remove(lib.conn, lib.db_path, "50%")
    assert lib.rels() == {"abc/2.pdf", "50x/4.pdf", "500/5.pdf", "[x]/6.pdf", "x/7.pdf"}


def test_backslash_is_a_separator_like_stored_paths(lib: Lib) -> None:
    lib.item("1", "a/b/1.pdf")
    lib.item("2", "a/bb/2.pdf")
    assert _under(lib, "a\\b") == {"a/b/1.pdf"}


def test_dot_means_every_file(lib: Lib) -> None:
    lib.item("1", "1.pdf")
    lib.item("2", "a/2.pdf")
    lib.item("3", "a/b/3.pdf")
    plan = preview_remove(lib.conn, ".")
    assert plan.folder_rel == ""
    assert plan.files == 3 and plan.items_deleted == 3 and plan.whole_library
    assert not preview_remove(lib.conn, "a").whole_library


def test_whole_library_when_folder_holds_every_file(lib: Lib) -> None:
    lib.item("1", "only/1.pdf")
    lib.item("2", "only/sub/2.pdf")
    assert preview_remove(lib.conn, "only").whole_library
    lib.item("3", "other/3.pdf")
    assert not preview_remove(lib.conn, "only").whole_library


@pytest.mark.parametrize("bad", ["", "   ", "..", "a/../b", "/abs", "C:/x", "C:\\x"])
def test_bad_folder_refused(lib: Lib, bad: str) -> None:
    lib.item("1", "a/1.pdf")
    with pytest.raises(ValueError):
        preview_remove(lib.conn, bad)
    before = lib.counts()
    with pytest.raises(ValueError):
        apply_remove(lib.conn, lib.db_path, bad)
    assert lib.counts() == before
    assert folderremove.list_backups(lib.db_path) == []


# --- what is deleted and what stays ---------------------------------------------


def test_items_with_files_elsewhere_stay_and_lose_only_that_file(lib: Lib) -> None:
    both = lib.item("Both places", "gone/both.pdf", "keep/both.pdf")
    only = lib.item("Only gone", "gone/only.pdf", "gone/sub/only2.pdf")
    other = lib.item("Only kept", "keep/other.pdf")
    plan = preview_remove(lib.conn, "gone")
    assert plan.keep_item_ids == (both,)
    assert plan.delete_item_ids == (only,)
    assert plan.files == 3
    result = apply_remove(lib.conn, lib.db_path, "gone")
    assert (result.files_removed, result.items_deleted, result.items_kept) == (3, 1, 1)
    assert lib.item_ids() == {both, other}
    assert lib.rels() == {"keep/both.pdf", "keep/other.pdf"}
    assert db.get_item(lib.conn, both)["title"] == "Both places"


def test_unlinked_file_rows_under_folder_are_removed(lib: Lib) -> None:
    lib.file("gone/pending.pdf")  # no item yet (pipeline pending)
    keep = lib.item("k", "keep/k.pdf")
    plan = preview_remove(lib.conn, "gone")
    assert plan.files == 1 and plan.items_deleted == 0
    apply_remove(lib.conn, lib.db_path, "gone")
    assert lib.rels() == {"keep/k.pdf"} and lib.item_ids() == {keep}


def test_items_without_any_file_are_never_touched(lib: Lib) -> None:
    orphan = lib.item("Removed duplicate, no file")  # e.g. after a duplicate removal
    lib.item("1", "a/1.pdf")
    plan = preview_remove(lib.conn, ".")
    assert orphan not in plan.delete_item_ids
    apply_remove(lib.conn, lib.db_path, ".")
    assert lib.item_ids() == {orphan}


def test_grouped_and_edited_items_counted_and_deleted(lib: Lib) -> None:
    edited = lib.item("Edited by hand", "gone/e.pdf")
    grouped = lib.item("In a group", "gone/g.pdf")
    both = lib.item("Edited and grouped", "gone/b.pdf")
    plain = lib.item("Plain", "gone/p.pdf")
    kept_grouped = lib.item("Kept, grouped", "gone/k.pdf", "keep/k.pdf")
    with lib.conn:
        db.mark_edited(lib.conn, edited, ["title"])
        db.mark_edited(lib.conn, both, ["doi", "year"])
        db.mark_edited(lib.conn, kept_grouped, ["title"])
        gid = db.create_group(lib.conn, "phd")
        db.assign_to_group(lib.conn, gid, [grouped, both, kept_grouped])
    plan = preview_remove(lib.conn, "gone")
    assert plan.edited == 2 and plan.grouped == 2
    assert set(plan.delete_item_ids) == {edited, grouped, both, plain}
    apply_remove(lib.conn, lib.db_path, "gone")
    assert lib.item_ids() == {kept_grouped}
    links = lib.conn.execute("SELECT item_id, group_id FROM item_groups").fetchall()
    assert [tuple(r) for r in links] == [(kept_grouped, gid)]
    assert db.list_groups(lib.conn) == [{"id": gid, "name": "phd", "item_count": 1}]


def test_status_counts_and_sample_titles(lib: Lib) -> None:
    lib.item("Matched one", "gone/1.pdf", status="matched")
    lib.item("Review one", "gone/2.pdf", status="needs_review")
    lib.item("dup one", "gone/3.pdf", status="duplicate")
    lib.item(None, "gone/untitled-file.pdf")
    for n in range(25):
        lib.item(f"Bulk {n:02d}", f"gone/bulk{n}.pdf", status="matched")
    plan = preview_remove(lib.conn, "gone")
    assert plan.status_counts == {"new": 1, "matched": 26, "needs_review": 1, "duplicate": 1}
    assert len(plan.sample_titles) == 20
    assert plan.sample_titles[0] == "Bulk 00"
    assert plan.sample_titles == tuple(sorted(plan.sample_titles, key=str.casefold))


def test_untitled_item_sample_uses_its_file_name(lib: Lib) -> None:
    lib.item(None, "gone/untitled-file.pdf")
    lib.item("   ", "gone/blank.pdf")
    assert set(preview_remove(lib.conn, "gone").sample_titles) == {
        "untitled-file.pdf", "blank.pdf"}


def test_dismissed_duplicate_pairs_of_deleted_items_are_gone(lib: Lib) -> None:
    a = lib.item("A", "gone/a.pdf")
    b = lib.item("B", "gone/b.pdf")
    c = lib.item("C", "keep/c.pdf")
    d = lib.item("D", "keep/d.pdf")
    with lib.conn:
        lib.conn.executemany(
            "INSERT INTO dup_dismissed(item_a, item_b) VALUES (?, ?)",
            [(a, b), (a, c), (c, d)],
        )
    apply_remove(lib.conn, lib.db_path, "gone")
    rows = lib.conn.execute("SELECT item_a, item_b FROM dup_dismissed").fetchall()
    assert [tuple(r) for r in rows] == [(c, d)]


def test_fts_has_no_rows_for_deleted_items_and_finds_survivors(lib: Lib) -> None:
    gone = lib.item("Graphene magnetism", "gone/g.pdf", authors=[("Curie", "Marie")])
    kept = lib.item("Graphene transport", "keep/t.pdf", authors=[("Bohr", "Niels")])
    assert set(db.search_items(lib.conn, "graphene")) == {gone, kept}
    apply_remove(lib.conn, lib.db_path, "gone")
    assert db.search_items(lib.conn, "graphene") == [kept]
    assert db.search_items(lib.conn, "Curie") == []
    assert db.search_items(lib.conn, "Bohr") == [kept]
    rowids = {r[0] for r in lib.conn.execute("SELECT rowid FROM items_fts")}
    assert rowids == {kept}
    assert lib.conn.execute("SELECT count(*) FROM fts_deferred").fetchone()[0] == 0


def test_orphan_authors_removed_shared_authors_kept(lib: Lib) -> None:
    lib.item("A", "gone/a.pdf", authors=[("Only", "Gone"), ("Shared", "Sam")])
    lib.item("B", "keep/b.pdf", authors=[("Shared", "Sam")])
    result = apply_remove(lib.conn, lib.db_path, "gone")
    assert result.authors_removed == 1
    names = {(r[0], r[1]) for r in lib.conn.execute("SELECT family, given FROM authors")}
    assert names == {("Shared", "Sam")}


def test_folder_rows_empty_dropped_others_kept(lib: Lib) -> None:
    lib.item("1", "gone/1.pdf")
    lib.item("2", "gone/sub/2.pdf")
    lib.folder("gone/emptysub")          # directory without PDFs, seen by a scan
    lib.item("3", "keep/3.pdf")
    lib.folder("keep/empty")             # empty but outside: kept
    lib.folder("gonebutnot")             # sibling with a shared prefix: kept
    lib.folder("")                       # the root row
    plan = preview_remove(lib.conn, "gone")
    assert plan.folders == 3
    result = apply_remove(lib.conn, lib.db_path, "gone")
    assert result.folders_removed == 3
    folders = {r[0] for r in lib.conn.execute("SELECT rel_path FROM folders")}
    assert folders == {"", "keep", "keep/empty", "gonebutnot"}


def test_folder_row_still_used_by_a_file_outside_is_kept(lib: Lib) -> None:
    lib.item("1", "gone/1.pdf")
    fid = lib.folder("gone")
    stray = lib.file("keep/odd.pdf")
    with lib.conn:
        db.update_file(lib.conn, stray, folder_id=fid)  # inconsistent but possible
    plan = preview_remove(lib.conn, "gone")
    assert fid not in plan.folder_ids
    apply_remove(lib.conn, lib.db_path, "gone")
    assert lib.conn.execute("SELECT 1 FROM folders WHERE id = ?", (fid,)).fetchone()


def test_dot_removes_everything_with_files(lib: Lib) -> None:
    lib.item("1", "1.pdf")
    lib.item("2", "a/2.pdf")
    lib.folder("a/empty")
    with lib.conn:
        gid = db.create_group(lib.conn, "g")
    result = apply_remove(lib.conn, lib.db_path, ".")
    assert result.items_deleted == 2 and result.files_removed == 2
    counts = lib.counts()
    assert counts["user_groups"] == 1  # groups are labels; they stay
    assert {k: v for k, v in counts.items() if k != "user_groups"} == dict.fromkeys(
        [k for k in counts if k != "user_groups"], 0)
    assert db.list_groups(lib.conn)[0]["id"] == gid


def test_preview_counts_equal_what_apply_deletes(lib: Lib) -> None:
    for n in range(7):
        lib.item(f"gone {n}", f"gone/{n}.pdf")
    lib.item("both", "gone/x/both.pdf", "keep/both.pdf")
    lib.item("keep", "keep/k.pdf")
    lib.file("gone/x/nolink.pdf")
    lib.folder("gone/empty")
    before_items = lib.item_ids()
    before_rels = lib.rels()
    plan = preview_remove(lib.conn, "gone")
    under = {r["rel_path"] for r in folderremove.files_under(lib.conn, "gone")}
    result = apply_remove(lib.conn, lib.db_path, "gone",
                          expected_fingerprint=plan.fingerprint)
    assert result.files_removed == plan.files == len(before_rels - lib.rels())
    assert before_rels - lib.rels() == under
    assert result.items_deleted == plan.items_deleted
    assert before_items - lib.item_ids() == set(plan.delete_item_ids)
    assert result.items_kept == plan.items_kept
    assert result.folders_removed == plan.folders
    assert folderremove.count_under(lib.conn, "gone") == (0, 0)


def test_count_under(lib: Lib) -> None:
    lib.item("1", "a/1.pdf", "a/1b.pdf")
    lib.item("2", "a/b/2.pdf")
    lib.file("a/none.pdf")
    lib.item("3", "c/3.pdf")
    assert folderremove.count_under(lib.conn, "a") == (4, 2)
    assert folderremove.count_under(lib.conn, ".") == (5, 3)


# --- backup -----------------------------------------------------------------


def test_backup_exists_opens_and_holds_pre_removal_rows(lib: Lib) -> None:
    a = lib.item("Gone item", "gone/a.pdf")
    lib.item("Kept item", "keep/b.pdf")
    before = lib.counts()
    result = apply_remove(lib.conn, lib.db_path, "gone")
    backup = result.backup_path
    assert backup is not None and backup.is_file()
    assert backup.parent == lib.db_path.parent
    assert folderremove._backup_re("lib").fullmatch(backup.name)
    assert backup.name.startswith("lib.bak-") and backup.suffix == ".sqlite"
    copy = db.connect(backup)
    try:
        assert copy.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        assert copy.execute("SELECT title FROM items WHERE id = ?", (a,)).fetchone()[0] == "Gone item"
        assert {r[0] for r in copy.execute("SELECT rel_path FROM files")} == {
            "gone/a.pdf", "keep/b.pdf"}
        for table, n in before.items():
            assert copy.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == n
    finally:
        copy.close()
    assert lib.counts()["items"] == 1
    # The backup is a plain rollback-journal database: no side files left.
    assert not list(lib.db_path.parent.glob(backup.name + "-*"))


def test_backup_retention_keeps_five_and_only_touches_exact_pattern(lib: Lib) -> None:
    lib.item("1", "gone/1.pdf")
    d = lib.db_path.parent
    old = [d / f"lib.bak-2026010{n}-120000.sqlite" for n in range(1, 8)]
    for p in old:
        p.write_bytes(b"old")
    decoys = [
        d / "lib.bak-20250101-000000.sqlite.txt",
        d / "lib.bak-2025010-000000.sqlite",
        d / "other.bak-20250101-000000.sqlite",
        d / "lib.bak-20250101-000000.SQLITE",
        d / "xlib.bak-20250101-000000.sqlite",
        d / "lib.sqlite.bak",
        d / "lib.bak-20250101-000000-0.sqlite",
    ]
    for p in decoys:
        p.write_bytes(b"decoy")
    (d / "lib.bak-20240101-000000.sqlite").mkdir()  # a directory: never removed
    result = apply_remove(lib.conn, lib.db_path, "gone")
    kept = folderremove.list_backups(lib.db_path)
    assert len(kept) == 5
    assert result.backup_path in kept
    assert kept[1:] == sorted(old, reverse=True)[:4]
    assert set(result.pruned_backups) == set(sorted(old)[:3])
    for p in sorted(old)[:3]:
        assert not p.exists()
    for p in decoys:
        assert p.read_bytes() == b"decoy"
    assert (d / "lib.bak-20240101-000000.sqlite").is_dir()
    assert lib.db_path.is_file()


def test_backups_in_the_same_second_do_not_overwrite(lib: Lib, monkeypatch) -> None:
    lib.item("1", "a/1.pdf")
    lib.item("2", "b/2.pdf")
    monkeypatch.setattr(folderremove, "_now", lambda: datetime(2026, 10, 16, 12, 0, 0))
    first = apply_remove(lib.conn, lib.db_path, "a").backup_path
    second = apply_remove(lib.conn, lib.db_path, "b").backup_path
    assert first.name == "lib.bak-20261016-120000.sqlite"
    assert second.name == "lib.bak-20261016-120000-2.sqlite"
    assert folderremove.list_backups(lib.db_path) == [second, first]
    c1 = db.connect(first)
    c2 = db.connect(second)
    try:
        assert c1.execute("SELECT count(*) FROM items").fetchone()[0] == 2
        assert c2.execute("SELECT count(*) FROM items").fetchone()[0] == 1
    finally:
        c1.close()
        c2.close()


def test_db_in_folder_with_uri_special_characters(tmp_path: Path) -> None:
    base = tmp_path / "we#ird %20 dir&x=1 ü"
    base.mkdir()
    library = Lib(base)
    try:
        library.item("1", "a/1.pdf")
        result = apply_remove(library.conn, library.db_path, "a")
        copy = db.connect(result.backup_path)
        try:
            assert copy.execute("SELECT count(*) FROM items").fetchone()[0] == 1
        finally:
            copy.close()
    finally:
        library.conn.close()


# --- refusals and failures -----------------------------------------------------


def test_failure_mid_transaction_rolls_back(lib: Lib, monkeypatch) -> None:
    for n in range(4):
        lib.item(f"gone {n}", f"gone/{n}.pdf")
    lib.item("both", "gone/both.pdf", "keep/both.pdf")
    lib.folder("gone/empty")
    with lib.conn:
        gid = db.create_group(lib.conn, "g")
        db.assign_to_group(lib.conn, gid, list(lib.item_ids()))
    before = lib.counts()
    rels = lib.rels()
    calls = []
    real = db.delete_item

    def failing(conn, item_id):
        calls.append(item_id)
        if len(calls) == 3:
            raise RuntimeError("injected")
        real(conn, item_id)

    monkeypatch.setattr(db, "delete_item", failing)
    with pytest.raises(RuntimeError, match="injected"):
        apply_remove(lib.conn, lib.db_path, "gone")
    assert len(calls) == 3
    assert not lib.conn.in_transaction
    assert lib.counts() == before
    assert lib.rels() == rels
    backups = folderremove.list_backups(lib.db_path)
    assert len(backups) == 1  # the backup stays
    # The library still works and the removal can be retried.
    monkeypatch.setattr(db, "delete_item", real)
    result = apply_remove(lib.conn, lib.db_path, "gone")
    assert result.items_deleted == 4


def test_failed_verification_rolls_back(lib: Lib, monkeypatch) -> None:
    lib.item("1", "gone/1.pdf")
    before = lib.counts()
    monkeypatch.setattr(db, "delete_item", lambda conn, item_id: None)  # deletes nothing
    with pytest.raises(FolderRemoveError, match="items"):
        apply_remove(lib.conn, lib.db_path, "gone")
    assert lib.counts() == before


def test_backup_failure_changes_nothing(lib: Lib, monkeypatch) -> None:
    lib.item("1", "gone/1.pdf")
    before = lib.counts()

    def broken(path):
        raise OSError("disk full")

    monkeypatch.setattr(folderremove, "_write_backup", broken)
    with pytest.raises(OSError):
        apply_remove(lib.conn, lib.db_path, "gone")
    assert lib.counts() == before


def test_apply_twice_is_a_noop_the_second_time(lib: Lib) -> None:
    lib.item("1", "gone/1.pdf")
    lib.item("2", "keep/2.pdf")
    first = apply_remove(lib.conn, lib.db_path, "gone")
    assert not first.noop
    after = lib.counts()
    second = apply_remove(lib.conn, lib.db_path, "gone")
    assert second.noop and second.backup_path is None
    assert (second.files_removed, second.items_deleted, second.folders_removed) == (0, 0, 0)
    assert lib.counts() == after
    assert folderremove.list_backups(lib.db_path) == [first.backup_path]
    assert preview_remove(lib.conn, "gone").is_noop


def test_fingerprint_mismatch_refused(lib: Lib) -> None:
    lib.item("1", "gone/1.pdf")
    plan = preview_remove(lib.conn, "gone")
    lib.item("2", "gone/2.pdf")  # the library changed after the preview
    before = lib.counts()
    with pytest.raises(FolderRemoveError, match="changed"):
        apply_remove(lib.conn, lib.db_path, "gone", expected_fingerprint=plan.fingerprint)
    assert lib.counts() == before
    assert folderremove.list_backups(lib.db_path) == []
    assert preview_remove(lib.conn, "GONE").fingerprint == preview_remove(lib.conn, "gone").fingerprint


def test_hand_edit_or_group_after_the_preview_changes_the_fingerprint(lib: Lib) -> None:
    """An item edited by hand or grouped after the preview must not be deleted unannounced."""
    a = lib.item("a", "gone/a.pdf")
    b = lib.item("b", "gone/b.pdf")
    for change in ("edit", "group"):
        plan = preview_remove(lib.conn, "gone")
        with lib.conn:
            if change == "edit":
                db.mark_edited(lib.conn, a, ["title"])
            else:
                db.assign_to_group(lib.conn, db.create_group(lib.conn, "later"), [b])
        before = lib.counts()
        with pytest.raises(FolderRemoveError, match="changed"):
            apply_remove(lib.conn, lib.db_path, "gone", expected_fingerprint=plan.fingerprint)
        assert lib.counts() == before
        assert folderremove.list_backups(lib.db_path) == []
    fresh = preview_remove(lib.conn, "gone")
    assert (fresh.edited, fresh.grouped) == (1, 1)
    assert apply_remove(lib.conn, lib.db_path, "gone", expected_fingerprint=fresh.fingerprint).items_deleted == 2


def test_wrong_db_path_or_open_transaction_refused(lib: Lib, tmp_path: Path) -> None:
    lib.item("1", "gone/1.pdf")
    other = db.open_db(tmp_path / "other.sqlite")
    other.close()
    with pytest.raises(FolderRemoveError, match="not the database"):
        apply_remove(lib.conn, tmp_path / "other.sqlite", "gone")
    with pytest.raises(FolderRemoveError, match="not the database"):
        apply_remove(lib.conn, tmp_path / "missing.sqlite", "gone")
    mem = db.open_db(":memory:")
    with pytest.raises(FolderRemoveError, match="memory"):
        apply_remove(mem, ":memory:", "gone")
    mem.close()
    lib.conn.execute("BEGIN")
    with pytest.raises(FolderRemoveError, match="open transaction"):
        apply_remove(lib.conn, lib.db_path, "gone")
    lib.conn.rollback()
    lib.conn.execute("PRAGMA foreign_keys = OFF")
    with pytest.raises(FolderRemoveError, match="Foreign keys"):
        apply_remove(lib.conn, lib.db_path, "gone")
    lib.conn.execute("PRAGMA foreign_keys = ON")
    assert lib.counts()["items"] == 1
    assert not (tmp_path / "missing.sqlite").exists()


def _dup_batch(lib: Lib, kind: str = "remove") -> int:
    duplicates.ensure_schema(lib.conn)
    with lib.conn:
        return int(lib.conn.execute(
            "INSERT INTO dup_batches(kind, quarantine_dir) VALUES (?, ?)", (kind, "q")
        ).lastrowid)


def test_pending_rename_op_blocks(lib: Lib) -> None:
    fid = lib.item("1", "gone/1.pdf")
    rename.ensure_schema(lib.conn)
    with lib.conn:
        bid = lib.conn.execute("INSERT INTO rename_batches(kind) VALUES ('rename')").lastrowid
        lib.conn.execute(
            "INSERT INTO rename_ops(batch_id, seq, file_id, old_rel_path, new_rel_path) "
            "VALUES (?, 1, ?, 'gone/1.pdf', 'gone/2.pdf')", (bid, fid))
    plan = preview_remove(lib.conn, "gone")
    assert plan.blocked and "rename" in plan.blocked
    before = lib.counts()
    with pytest.raises(FolderRemoveError, match="rename"):
        apply_remove(lib.conn, lib.db_path, "gone")
    assert lib.counts() == before
    assert folderremove.list_backups(lib.db_path) == []


def test_done_rename_op_does_not_block_and_loses_its_file_link(lib: Lib) -> None:
    lib.item("1", "gone/1.pdf")
    fid = folderremove.files_under(lib.conn, "gone")[0]["id"]
    rename.ensure_schema(lib.conn)
    with lib.conn:
        bid = lib.conn.execute("INSERT INTO rename_batches(kind) VALUES ('rename')").lastrowid
        lib.conn.execute(
            "INSERT INTO rename_ops(batch_id, seq, file_id, old_rel_path, new_rel_path, state) "
            "VALUES (?, 1, ?, 'gone/0.pdf', 'gone/1.pdf', 'done')", (bid, fid))
    assert preview_remove(lib.conn, "gone").blocked is None
    apply_remove(lib.conn, lib.db_path, "gone")
    # ON DELETE SET NULL; rename undo reports "file is no longer in the library".
    assert lib.conn.execute("SELECT file_id FROM rename_ops").fetchone()[0] is None


def test_done_duplicate_op_referring_to_a_deleted_item_blocks(lib: Lib) -> None:
    item = lib.item("Kept twin", "gone/a.pdf")
    other = lib.item("Unrelated", "keep/b.pdf")
    bid = _dup_batch(lib)
    snapshot = {"id": 999, "item_id": item, "rel_path": "x/moved.pdf"}
    with lib.conn:
        lib.conn.execute(
            "INSERT INTO dup_ops(batch_id, seq, kind, file_id, item_id, rel_path, file_row, "
            "state) VALUES (?, 1, 'move', 999, NULL, 'x/moved.pdf', ?, 'done')",
            (bid, json.dumps(snapshot)))
    plan = preview_remove(lib.conn, "gone")
    assert plan.blocked and "duplicate" in plan.blocked
    before = lib.counts()
    with pytest.raises(FolderRemoveError, match="duplicate"):
        apply_remove(lib.conn, lib.db_path, "gone")
    assert lib.counts() == before
    # The same log row does not block removing a folder of other items.
    assert preview_remove(lib.conn, "keep").blocked is None
    apply_remove(lib.conn, lib.db_path, "keep")
    assert lib.item_ids() == {item}
    assert other not in lib.item_ids()


def test_duplicate_op_item_column_blocks_and_undone_ops_do_not(lib: Lib) -> None:
    item = lib.item("Marked", "gone/a.pdf", status="duplicate")
    bid = _dup_batch(lib, "mark")
    with lib.conn:
        lib.conn.execute(
            "INSERT INTO dup_ops(batch_id, seq, kind, file_id, item_id, state) "
            "VALUES (?, 1, 'mark', 1, ?, 'done')", (bid, item))
    assert preview_remove(lib.conn, "gone").blocked
    with lib.conn:
        lib.conn.execute("UPDATE dup_ops SET state = 'undone'")
    assert preview_remove(lib.conn, "gone").blocked is None
    with lib.conn:
        lib.conn.execute("UPDATE dup_ops SET state = 'pending'")
    assert "running or was interrupted" in preview_remove(lib.conn, "gone").blocked
    with lib.conn:
        lib.conn.execute("UPDATE dup_ops SET state = 'failed', file_row = 'not json'")
    assert preview_remove(lib.conn, "gone").blocked is None
    apply_remove(lib.conn, lib.db_path, "gone")
    assert item not in lib.item_ids()


# --- the file system ------------------------------------------------------------


def test_pdfs_untouched_and_only_old_backups_deleted(lib: Lib, monkeypatch) -> None:
    lib.item("1", "gone/1.pdf")
    lib.item("2", "gone/sub/2.pdf", "keep/2.pdf")
    lib.item("3", "keep/3.pdf")
    d = lib.db_path.parent
    for n in range(1, 7):
        (d / f"lib.bak-2026010{n}-000000.sqlite").write_bytes(b"old")
    hashes = lib.pdf_hashes()
    mtimes = {p: p.stat().st_mtime_ns for p in lib.root.rglob("*.pdf")}
    pattern = folderremove._backup_re("lib")
    removed: list[str] = []
    forbidden: list[tuple[str, tuple]] = []

    def record_remove(real):
        def wrapper(path, *args, **kwargs):
            removed.append(os.fspath(path))
            return real(path, *args, **kwargs)
        return wrapper

    def refuse(name):
        def wrapper(*args, **kwargs):
            forbidden.append((name, args))
            raise AssertionError(f"{name} called")
        return wrapper

    real_open = builtins.open

    def guarded_open(file, *args, **kwargs):
        if isinstance(file, (str, os.PathLike)) and os.fspath(file).lower().endswith(".pdf"):
            forbidden.append(("open", (file,)))
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(os, "remove", record_remove(os.remove))
    monkeypatch.setattr(os, "unlink", record_remove(os.unlink))
    monkeypatch.setattr(Path, "unlink", refuse("Path.unlink"))
    for name in ("rename", "replace", "rmdir", "removedirs"):
        monkeypatch.setattr(os, name, refuse(f"os.{name}"))
    monkeypatch.setattr(shutil, "rmtree", refuse("shutil.rmtree"))
    monkeypatch.setattr(shutil, "move", refuse("shutil.move"))
    monkeypatch.setattr(builtins, "open", guarded_open)

    result = apply_remove(lib.conn, lib.db_path, "gone")
    preview_remove(lib.conn, ".")
    monkeypatch.undo()

    assert forbidden == []
    assert len(removed) == 2
    for path in removed:
        assert Path(path).parent == d and pattern.fullmatch(Path(path).name)
        assert Path(path) != result.backup_path
    assert lib.pdf_hashes() == hashes
    assert {p: p.stat().st_mtime_ns for p in lib.root.rglob("*.pdf")} == mtimes
