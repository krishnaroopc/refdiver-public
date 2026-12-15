"""Tests for refdiver.rootchange (temp DBs and temp trees under tmp_path only)."""

from __future__ import annotations

import builtins
import hashlib
import json
import os
import shutil
import sqlite3
from pathlib import Path

import pytest

from refdiver import db, duplicates, folderremove, rename, rootchange
from refdiver.duplicates import Selection
from refdiver.rootchange import RootChangeError, apply_rebase, plan_rebase, unrebase

PREFIX = "acct/Papers"
REWRITTEN = set(rootchange.REWRITTEN_COLUMNS)


# --- helpers ------------------------------------------------------------------


class Lib:
    """A temp new root containing the old root (``<new>/<prefix>``) and a local DB."""

    def __init__(self, tmp_path: Path, prefix: str = PREFIX) -> None:
        self.tmp = tmp_path
        self.new_root = tmp_path / "new"
        self.old_root = db.from_rel_path(prefix, self.new_root)
        self.old_root.mkdir(parents=True)
        self.db_path = tmp_path / "dbdir" / "lib.sqlite"
        self.conn = db.open_db(self.db_path)
        rename.ensure_schema(self.conn)
        duplicates.ensure_schema(self.conn)

    def item(self, title: str, *rels: str, **fields) -> int:
        fields.setdefault("status", "matched")
        fields.setdefault("year", 2020)
        authors = fields.pop("authors", [("Smith", "Jane")])
        with self.conn:
            item_id = db.insert_item(self.conn, title=title, authors=authors, **fields)
        for rel in rels:
            self.file(rel, item_id)
        return item_id

    def file(self, rel: str, item_id: int | None = None, *, disk: bool = True) -> int:
        size, mtime = 10, 1_700_000_000_000_000_000
        if disk:
            path = db.from_rel_path(rel, self.old_root)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"%PDF-1.4 " + rel.encode("utf-8"))
            st = path.stat()
            size, mtime = st.st_size, st.st_mtime_ns
        parent = rel.rsplit("/", 1)[0] if "/" in rel else ""
        with self.conn:
            folder = db.get_or_create_folder(self.conn, parent)
            return db.insert_file(self.conn, rel_path=rel, size=size, mtime_ns=mtime,
                                  item_id=item_id, folder_id=folder)

    def file_id(self, rel: str) -> int:
        return self.conn.execute("SELECT id FROM files WHERE rel_path = ?", (rel,)).fetchone()[0]

    def rels(self) -> list[str]:
        return [r[0] for r in self.conn.execute("SELECT rel_path FROM files ORDER BY id")]

    def pdf_hashes(self) -> dict[str, str]:
        return {
            p.relative_to(self.new_root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(self.new_root.rglob("*")) if p.is_file()
        }


@pytest.fixture
def lib(tmp_path: Path):
    library = Lib(tmp_path)
    yield library
    library.conn.close()


def tables(conn: sqlite3.Connection) -> list[str]:
    return [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]


def dump(conn: sqlite3.Connection, only: list[str] | None = None) -> dict[str, list[tuple]]:
    """Every row of every table (or of ``only``), in a stable order."""
    return {
        t: sorted((tuple(r) for r in conn.execute(f'SELECT * FROM "{t}"')), key=repr)
        for t in (only if only is not None else tables(conn))
    }


def by_id(conn: sqlite3.Connection, table: str) -> dict[int, dict]:
    return {r["id"]: dict(r) for r in conn.execute(f"SELECT * FROM {table}")}


def backup_bytes(db_path: Path, out: Path) -> bytes:
    """The database as the sqlite3 backup API copies it."""
    src = sqlite3.connect(db_path)
    dst = sqlite3.connect(out)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    data = out.read_bytes()
    out.unlink()
    return data


def populate(lib: Lib) -> dict[str, int]:
    """A library with every kind of path row: files at the root and in folders,
    an empty folder row, a file without item, a grouped and hand-edited item,
    a done rename batch and a done duplicate removal (file in the Recycle Bin)."""
    ids: dict[str, int] = {}
    ids["a"] = lib.item("Magnetic order in frustrated kagome lattices", "a.pdf")
    ids["b"] = lib.item("Granular flows down inclined planes", "sub/dir/b.pdf",
                        authors=[("Jones", "Al")], year=2019)
    ids["c1"] = lib.item("Jamming of frictional spheres in three dimensions", "dups/c1.pdf",
                         doi="10.1000/jam", authors=[("Brown", "C")])
    ids["c2"] = lib.item("Jamming of frictional spheres in three dimensions", "dups/c2.pdf",
                         doi="10.1000/JAM", authors=[("Brown", "C")])
    ids["d"] = lib.item("Hand edited paper title here", "x/d.pdf", "x/y/d-copy.pdf",
                        authors=[("Lee", "D")])
    with lib.conn:
        db.mark_edited(lib.conn, ids["d"], ["title"])
        db.assign_to_group(lib.conn, db.create_group(lib.conn, "Granular"), [ids["b"], ids["d"]])
    lib.file("loose/e.pdf")  # no item yet
    with lib.conn:
        db.get_or_create_folder(lib.conn, "empty/folder")
    # A done rename (a.pdf -> Smith_2020.pdf).
    plan = rename.plan_renames(lib.conn, lib.old_root, file_ids=[lib.file_id("a.pdf")])
    result = rename.apply_plan(lib.conn, lib.old_root, plan)
    assert not result.failed and len(result.done) == 1
    # A done duplicate removal (c2 sent to the Recycle Bin).
    keep, gone = lib.file_id("dups/c1.pdf"), lib.file_id("dups/c2.pdf")
    rplan = duplicates.plan_removal(lib.conn, lib.old_root, [Selection(keep, [gone])])
    dresult = duplicates.apply_removal(lib.conn, lib.old_root, rplan)
    assert not dresult.failed and len(dresult.done) == 1
    return ids


# --- schema scan ----------------------------------------------------------------


def test_schema_scan_finds_exactly_the_known_columns(lib: Lib) -> None:
    found = set(rootchange.find_path_columns(lib.conn))
    assert found == REWRITTEN | {("dup_ops", "quarantine_rel"), ("dup_batches", "quarantine_dir")}
    assert set(rootchange.check_path_columns(lib.conn)) == REWRITTEN
    # Path columns are not in the search index.
    assert not any(t.startswith("items_fts") for t, _ in found)
    assert {c for c in rootchange._columns(lib.conn, "items_fts")} == {
        "title", "authors", "abstract", "journal"}


def test_schema_scan_without_undo_log_tables(tmp_path: Path) -> None:
    conn = db.open_db(tmp_path / "plain.sqlite")
    try:
        assert set(rootchange.check_path_columns(conn)) == {
            ("files", "rel_path"), ("folders", "rel_path")}
    finally:
        conn.close()


@pytest.mark.parametrize("ddl, name", [
    ("ALTER TABLE items ADD COLUMN pdf_path TEXT", "items.pdf_path"),
    ("CREATE TABLE notes (id INTEGER PRIMARY KEY, source_rel_path TEXT)", "notes.source_rel_path"),
    ("ALTER TABLE dup_batches ADD COLUMN backup_dir TEXT", "dup_batches.backup_dir"),
    ("ALTER TABLE files ADD COLUMN folder TEXT", "files.folder"),
    ("ALTER TABLE rename_ops ADD COLUMN target_rel TEXT", "rename_ops.target_rel"),
])
def test_schema_scan_fails_on_a_new_path_column(lib: Lib, ddl: str, name: str) -> None:
    populate(lib)
    lib.conn.execute(ddl)
    lib.conn.commit()
    before = dump(lib.conn)
    with pytest.raises(RootChangeError, match=name.replace(".", r"\.")):
        rootchange.check_path_columns(lib.conn)
    with pytest.raises(RootChangeError, match="does not know"):
        plan_rebase(lib.conn, PREFIX)
    with pytest.raises(RootChangeError, match="does not know"):
        apply_rebase(lib.conn, lib.db_path, PREFIX)
    assert dump(lib.conn) == before
    assert folderremove.list_backups(lib.db_path) == []
    assert not lib.conn.in_transaction


def test_trigger_on_a_rewritten_table_refused(lib: Lib) -> None:
    lib.item("t", "a.pdf")
    lib.conn.execute(
        "CREATE TRIGGER files_au AFTER UPDATE OF rel_path ON files BEGIN "
        "UPDATE items SET title = 'x'; END")
    lib.conn.commit()
    with pytest.raises(RootChangeError, match="files_au"):
        apply_rebase(lib.conn, lib.db_path, PREFIX)
    assert lib.rels() == ["a.pdf"]
    assert folderremove.list_backups(lib.db_path) == []


# --- the rewrite ------------------------------------------------------------------


def test_each_path_column_rewritten_and_nothing_else_changes(lib: Lib) -> None:
    populate(lib)
    before = dump(lib.conn)
    rows_before = {t: by_id(lib.conn, t) for t in ("files", "folders", "rename_ops", "dup_ops")}
    batches_before = by_id(lib.conn, "dup_batches")
    assert rows_before["dup_ops"] and rows_before["rename_ops"]

    result = apply_rebase(lib.conn, lib.db_path, PREFIX)
    counts = {(c.table, c.column): c.rows for c in result.columns}
    assert counts == {
        ("files", "rel_path"): 6,           # a(renamed), b, c1, d, d-copy, e
        ("folders", "rel_path"): len(rows_before["folders"]),
        ("rename_ops", "old_rel_path"): 1,
        ("rename_ops", "new_rel_path"): 1,
        ("dup_ops", "rel_path"): 1,
        ("dup_ops", "file_row"): 1,
    }

    after = dump(lib.conn)
    # Tables without path columns are identical row for row (FTS included).
    for t in before:
        if t not in {"files", "folders", "rename_ops", "dup_ops"}:
            assert after[t] == before[t], t
    assert after["rebase_log"] and "rebase_log" not in before

    for table, old_rows in rows_before.items():
        new_rows = by_id(lib.conn, table)
        assert new_rows.keys() == old_rows.keys()
        for row_id, old in old_rows.items():
            new = new_rows[row_id]
            for col, value in old.items():
                if (table, col) in REWRITTEN:
                    continue
                if (table, col) == ("folders", "name") and old["rel_path"] == "":
                    assert new[col] == "Papers"  # the root row gets its folder name
                    continue
                assert new[col] == value, (table, row_id, col)

    files = by_id(lib.conn, "files")
    for row_id, old in rows_before["files"].items():
        assert files[row_id]["rel_path"] == f"{PREFIX}/{old['rel_path']}"
    folders = by_id(lib.conn, "folders")
    for row_id, old in rows_before["folders"].items():
        expected = PREFIX if old["rel_path"] == "" else f"{PREFIX}/{old['rel_path']}"
        assert folders[row_id]["rel_path"] == expected
    for row_id, old in rows_before["rename_ops"].items():
        op = by_id(lib.conn, "rename_ops")[row_id]
        assert op["old_rel_path"] == f"{PREFIX}/{old['old_rel_path']}" == f"{PREFIX}/a.pdf"
        assert op["new_rel_path"] == f"{PREFIX}/{old['new_rel_path']}"
    for row_id, old in rows_before["dup_ops"].items():
        op = by_id(lib.conn, "dup_ops")[row_id]
        assert op["rel_path"] == f"{PREFIX}/dups/c2.pdf"
        assert op["quarantine_rel"] == old["quarantine_rel"]  # never rewritten
        snap_old, snap_new = json.loads(old["file_row"]), json.loads(op["file_row"])
        assert list(snap_new) == list(snap_old)  # same keys, same order
        assert snap_new["rel_path"] == f"{PREFIX}/{snap_old['rel_path']}"
        assert {k: v for k, v in snap_new.items() if k != "rel_path"} == {
            k: v for k, v in snap_old.items() if k != "rel_path"}
    assert by_id(lib.conn, "dup_batches") == batches_before  # quarantine_dir unchanged
    assert lib.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert lib.conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_root_folder_row(lib: Lib) -> None:
    lib.item("root level", "r.pdf")
    lib.item("nested", "n/r.pdf")
    root_id = lib.conn.execute("SELECT id FROM folders WHERE rel_path = ''").fetchone()[0]
    apply_rebase(lib.conn, lib.db_path, PREFIX)
    row = lib.conn.execute("SELECT rel_path, name FROM folders WHERE id = ?", (root_id,)).fetchone()
    assert tuple(row) == (PREFIX, "Papers")
    assert lib.conn.execute("SELECT name FROM folders WHERE rel_path = ?",
                            (f"{PREFIX}/n",)).fetchone()[0] == "n"
    # A scan of the old root now finds the same folder row, not a new one.
    with lib.conn:
        assert db.get_or_create_folder(lib.conn, PREFIX) == root_id
    unrebase(lib.conn, PREFIX)
    row = lib.conn.execute("SELECT rel_path, name FROM folders WHERE id = ?", (root_id,)).fetchone()
    assert tuple(row) == ("", "")


def test_json_file_row_keeps_other_keys_and_shape(lib: Lib) -> None:
    with lib.conn:
        bid = lib.conn.execute(
            "INSERT INTO dup_batches(kind, quarantine_dir) VALUES ('remove', 'C:/q')").lastrowid
        snap = {"id": 7, "item_id": None, "folder_id": 3, "rel_path": "dir/ü 50%_x.pdf",
                "original_filename": "ü \"q\".pdf", "size": 1, "mtime_ns": 2,
                "content_hash": None, "cloud_only": 0, "pending_json": '{"v": 1}',
                "ocr_json": None, "added_at": "t", "last_seen_at": "t", "extra": [1, {"a": "b"}]}
        rows = [
            (1, "dir/ü 50%_x.pdf", json.dumps(snap)),
            (2, "m.pdf", json.dumps({"id": 8, "rel_path": None})),  # rel_path null: kept
            (3, "n.pdf", json.dumps({"id": 9})),                    # no rel_path key: kept
            (4, None, None),                                        # mark op shape
        ]
        for seq, rel, file_row in rows:
            lib.conn.execute(
                "INSERT INTO dup_ops(batch_id, seq, kind, rel_path, quarantine_rel, file_row, "
                "state) VALUES (?, ?, 'move', ?, ?, ?, 'done')",
                (bid, seq, rel, None if rel is None else f"q/{rel}", file_row))
    before = by_id(lib.conn, "dup_ops")
    result = apply_rebase(lib.conn, lib.db_path, PREFIX)
    counts = {(c.table, c.column): c.rows for c in result.columns}
    assert counts[("dup_ops", "file_row")] == 1
    assert counts[("dup_ops", "rel_path")] == 3
    after = {r["seq"]: r for r in by_id(lib.conn, "dup_ops").values()}
    expected = dict(snap, rel_path=f"{PREFIX}/dir/ü 50%_x.pdf")
    assert after[1]["file_row"] == json.dumps(expected)
    assert list(json.loads(after[1]["file_row"])) == list(snap)
    assert after[2]["file_row"] == json.dumps({"id": 8, "rel_path": None})
    assert after[3]["file_row"] == json.dumps({"id": 9})
    assert after[4]["file_row"] is None and after[4]["rel_path"] is None
    for r in after.values():
        old = next(o for o in before.values() if o["id"] == r["id"])
        assert r["quarantine_rel"] == old["quarantine_rel"]
    unrebase(lib.conn, PREFIX)
    assert by_id(lib.conn, "dup_ops") == before


@pytest.mark.parametrize("file_row", ["not json", "[1, 2]", '{"rel_path": 5}', '{"rel_path": ""}'])
def test_unclear_file_row_refused(lib: Lib, file_row: str) -> None:
    lib.item("t", "a.pdf")
    with lib.conn:
        bid = lib.conn.execute("INSERT INTO dup_batches(kind) VALUES ('remove')").lastrowid
        lib.conn.execute(
            "INSERT INTO dup_ops(batch_id, seq, kind, rel_path, file_row, state) "
            "VALUES (?, 1, 'move', 'a.pdf', ?, 'failed')", (bid, file_row))
    before = dump(lib.conn)
    with pytest.raises(RootChangeError, match="dup_ops.file_row"):
        plan_rebase(lib.conn, PREFIX)
    with pytest.raises(RootChangeError, match="dup_ops.file_row"):
        apply_rebase(lib.conn, lib.db_path, PREFIX)
    assert dump(lib.conn) == before
    assert folderremove.list_backups(lib.db_path) == []


def test_empty_path_in_a_log_column_refused(lib: Lib) -> None:
    lib.item("t", "a.pdf")
    with lib.conn:
        bid = lib.conn.execute("INSERT INTO rename_batches(kind) VALUES ('rename')").lastrowid
        lib.conn.execute(
            "INSERT INTO rename_ops(batch_id, seq, old_rel_path, new_rel_path, state) "
            "VALUES (?, 1, '', 'b.pdf', 'failed')", (bid,))
    with pytest.raises(RootChangeError, match="empty path in rename_ops.old_rel_path"):
        apply_rebase(lib.conn, lib.db_path, PREFIX)
    assert lib.rels() == ["a.pdf"]


def test_hostile_names_survive(tmp_path: Path) -> None:
    prefix = "Acct 100%_x/O'Neil ü..z/sp ace"
    lib = Lib(tmp_path, prefix)
    try:
        names = ["50% off_[1].pdf", "naïve 'quote'.pdf", "a..b/c.pdf", "%/_/x.pdf",
                 "日本語/ファイル.pdf", "trailing..pdf"]
        for n in names:
            lib.item(f"title {n}", n)
        lib.file('dq "quoted" name.pdf', disk=False)  # not a legal Windows name: DB only
        before = lib.rels()
        plan = plan_rebase(lib.conn, prefix, new_root=lib.new_root)
        assert plan.files_total == len(names) + 1
        assert plan.files_resolved == len(names)  # the DB-only row has no file
        assert plan.missing_samples == (f'{prefix}/dq "quoted" name.pdf',)
        apply_rebase(lib.conn, lib.db_path, prefix)
        assert lib.rels() == [f"{prefix}/{r}" for r in before]
        for n in names:
            row = db.get_file_by_path(lib.conn, f"{prefix}/{n}")
            assert row is not None
            assert db.from_rel_path(row["rel_path"], lib.new_root).is_file()
        unrebase(lib.conn, prefix)
        assert lib.rels() == before
    finally:
        lib.conn.close()


def test_every_file_resolves_after_the_rewrite(lib: Lib) -> None:
    populate(lib)
    plan = plan_rebase(lib.conn, PREFIX, new_root=lib.new_root)
    assert plan.files_total == 6 and plan.files_resolved == 6 and plan.files_missing == 0
    assert plan.missing_samples == ()
    apply_rebase(lib.conn, lib.db_path, PREFIX)
    for rel in lib.rels():
        assert db.from_rel_path(rel, lib.new_root).is_file(), rel
    # Against the wrong root nothing resolves, and the plan says so.
    wrong = plan_rebase(lib.conn, "other", new_root=lib.old_root)
    assert wrong.files_resolved == 0 and len(wrong.missing_samples) == 3


def test_on_disk_case_used_verbatim_and_nocase_lookups_match(tmp_path: Path) -> None:
    prefix = "Acct/PAPERS"
    lib = Lib(tmp_path, prefix)
    try:
        fid = lib.file("Sub/X.pdf")
        apply_rebase(lib.conn, lib.db_path, prefix)
        assert lib.rels() == ["Acct/PAPERS/Sub/X.pdf"]  # verbatim
        assert db.get_file_by_path(lib.conn, "acct/papers/sub/x.pdf")["id"] == fid
        folder = lib.conn.execute("SELECT id FROM folders WHERE rel_path = 'Acct/PAPERS/Sub'"
                                  ).fetchone()[0]
        with lib.conn:
            assert db.get_or_create_folder(lib.conn, "acct/papers/sub") == folder
        # The already-applied guard is case-insensitive too.
        with pytest.raises(RootChangeError, match="already"):
            apply_rebase(lib.conn, lib.db_path, "acct/papers")
    finally:
        lib.conn.close()


def test_unique_paths_never_collide_mid_way(lib: Lib) -> None:
    # Prefix "a": x.pdf -> a/x.pdf while a/x.pdf -> a/a/x.pdf (order matters).
    for rel in ("x.pdf", "a/x.pdf", "a/a/x.pdf", "a/a/a/x.pdf"):
        lib.file(rel, disk=False)
    before = dump(lib.conn)
    apply_rebase(lib.conn, lib.db_path, "a")
    assert lib.rels() == ["a/x.pdf", "a/a/x.pdf", "a/a/a/x.pdf", "a/a/a/a/x.pdf"]
    assert {r[0] for r in lib.conn.execute("SELECT rel_path FROM folders")} == {
        "a", "a/a", "a/a/a", "a/a/a/a"}
    unrebase(lib.conn, "a")
    assert dump(lib.conn, list(before)) == before


# --- backup, rollback, idempotence --------------------------------------------------


def test_backup_exists_opens_and_holds_pre_change_rows(lib: Lib) -> None:
    populate(lib)
    before = dump(lib.conn)
    result = apply_rebase(lib.conn, lib.db_path, PREFIX)
    backup = result.backup_path
    assert backup is not None and backup.is_file() and backup.parent == lib.db_path.parent
    assert folderremove._backup_re("lib").fullmatch(backup.name)
    copy = db.connect(backup)
    try:
        assert copy.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        assert dump(copy) == before
    finally:
        copy.close()


def test_backup_retention_keeps_five(lib: Lib) -> None:
    lib.item("t", "a.pdf")
    d = lib.db_path.parent
    old = [d / f"lib.bak-2026010{n}-120000.sqlite" for n in range(1, 8)]
    for p in old:
        p.write_bytes(b"old")
    result = apply_rebase(lib.conn, lib.db_path, PREFIX)
    kept = folderremove.list_backups(lib.db_path)
    assert len(kept) == 5 and kept[0] == result.backup_path
    assert set(result.pruned_backups) == set(sorted(old)[:3])


def test_failure_mid_transaction_rolls_back(lib: Lib, monkeypatch) -> None:
    populate(lib)
    before = dump(lib.conn)
    real = rootchange._write_column
    calls: list[str] = []

    def failing(conn, rw):
        calls.append(f"{rw.table}.{rw.column}")
        if len(calls) == 3:
            raise RuntimeError("injected")
        real(conn, rw)

    monkeypatch.setattr(rootchange, "_write_column", failing)
    with pytest.raises(RuntimeError, match="injected"):
        apply_rebase(lib.conn, lib.db_path, PREFIX)
    assert len(calls) == 3
    assert not lib.conn.in_transaction
    assert dump(lib.conn) == before  # contents and row counts; no rebase_log either
    assert len(folderremove.list_backups(lib.db_path)) == 1  # the backup stays
    monkeypatch.setattr(rootchange, "_write_column", real)
    apply_rebase(lib.conn, lib.db_path, PREFIX)
    assert all(r.startswith(PREFIX + "/") for r in lib.rels())


def test_failed_verification_rolls_back(lib: Lib, monkeypatch) -> None:
    populate(lib)
    before = dump(lib.conn)
    real = rootchange._write_column

    def skip_one(conn, rw):  # "forgets" one column
        if (rw.table, rw.column) != ("rename_ops", "new_rel_path"):
            real(conn, rw)

    monkeypatch.setattr(rootchange, "_write_column", skip_one)
    with pytest.raises(RootChangeError, match="rename_ops.new_rel_path"):
        apply_rebase(lib.conn, lib.db_path, PREFIX)
    assert dump(lib.conn) == before


def test_backup_failure_changes_nothing(lib: Lib, monkeypatch) -> None:
    lib.item("t", "a.pdf")
    before = dump(lib.conn)

    def broken(path):
        raise OSError("disk full")

    monkeypatch.setattr(folderremove, "_write_backup", broken)
    with pytest.raises(OSError):
        apply_rebase(lib.conn, lib.db_path, PREFIX)
    assert dump(lib.conn) == before


def test_running_apply_twice_refuses_and_changes_nothing(lib: Lib) -> None:
    populate(lib)
    first = apply_rebase(lib.conn, lib.db_path, PREFIX)
    after = dump(lib.conn)
    with pytest.raises(RootChangeError, match="already"):
        apply_rebase(lib.conn, lib.db_path, PREFIX)
    assert dump(lib.conn) == after
    assert folderremove.list_backups(lib.db_path) == [first.backup_path]
    assert plan_rebase(lib.conn, PREFIX).blocked is not None


def test_log_refuses_a_second_apply_even_without_files(lib: Lib) -> None:
    with lib.conn:
        db.get_or_create_folder(lib.conn, "")
        db.get_or_create_folder(lib.conn, "sub")
    apply_rebase(lib.conn, lib.db_path, PREFIX)
    after = dump(lib.conn)
    with pytest.raises(RootChangeError, match="already have the prefix"):
        apply_rebase(lib.conn, lib.db_path, PREFIX)
    assert dump(lib.conn) == after
    assert {r[0] for r in lib.conn.execute("SELECT rel_path FROM folders")} == {
        PREFIX, f"{PREFIX}/sub"}


def test_already_prefixed_detected_without_the_log(lib: Lib) -> None:
    lib.item("t", "a.pdf", "b/c.pdf")
    apply_rebase(lib.conn, lib.db_path, PREFIX)
    with lib.conn:
        lib.conn.execute("DROP TABLE rebase_log")  # e.g. a hand-made copy without the log
    after = dump(lib.conn)
    with pytest.raises(RootChangeError, match="already starts with"):
        apply_rebase(lib.conn, lib.db_path, PREFIX)
    assert dump(lib.conn) == after


def test_unrebase_of_apply_gives_every_table_back(lib: Lib) -> None:
    populate(lib)
    before = dump(lib.conn)
    names = list(before)
    result = apply_rebase(lib.conn, lib.db_path, PREFIX)
    assert dump(lib.conn, names) != before
    back = unrebase(lib.conn, PREFIX)
    assert [(c.table, c.column, c.rows) for c in back.columns] == [
        (c.table, c.column, c.rows) for c in result.columns]
    assert dump(lib.conn, names) == before
    assert lib.conn.execute("SELECT count(*) FROM rebase_log").fetchone()[0] == 0
    # Applying again after the reverse is allowed (nothing is prefixed any more).
    apply_rebase(lib.conn, lib.db_path, PREFIX)


def test_chained_rebases_reverse_in_order(lib: Lib) -> None:
    lib.item("t", "a.pdf", "b/c.pdf")
    before = dump(lib.conn)
    apply_rebase(lib.conn, lib.db_path, "inner")
    apply_rebase(lib.conn, lib.db_path, "outer/x")
    assert lib.rels() == ["outer/x/inner/a.pdf", "outer/x/inner/b/c.pdf"]
    with pytest.raises(RootChangeError, match="only the latest"):
        unrebase(lib.conn, "inner")
    unrebase(lib.conn, "outer/x")
    unrebase(lib.conn, "inner")
    assert dump(lib.conn, list(before)) == before


def test_unrebase_refusals_change_nothing(lib: Lib) -> None:
    lib.item("t", "a.pdf")
    with pytest.raises(RootChangeError, match="No rebase"):
        unrebase(lib.conn, PREFIX)
    apply_rebase(lib.conn, lib.db_path, PREFIX)
    with pytest.raises(RootChangeError, match="not 'other'"):
        unrebase(lib.conn, "other")
    lib.file("new-after-rebase.pdf", disk=False)  # a row without the prefix
    after = dump(lib.conn)
    with pytest.raises(RootChangeError, match="does not start with the prefix"):
        unrebase(lib.conn, PREFIX)
    assert dump(lib.conn) == after
    assert not lib.conn.in_transaction


def test_fts_finds_the_same_items_before_and_after(lib: Lib) -> None:
    ids = populate(lib)
    queries = ["kagome", "granular", "jamming spheres", "hand edited", "Smith", "Lee"]
    before = {q: db.search_items(lib.conn, q) for q in queries}
    assert before["kagome"] == [ids["a"]] and before["Lee"] == [ids["d"]]
    fts_before = dump(lib.conn, ["items_fts"])
    apply_rebase(lib.conn, lib.db_path, PREFIX)
    assert {q: db.search_items(lib.conn, q) for q in queries} == before
    assert dump(lib.conn, ["items_fts"]) == fts_before
    assert db.search_items(lib.conn, "acct") == []  # paths are not indexed


# --- refusals -------------------------------------------------------------------------


@pytest.mark.parametrize("bad", [
    "", "/a", "a/", "a\\b", "C:/x", "c:x", "a/../b", "..", "./a", "a//b", "a/./b",
    "x/.refdiver-trash/y", ".REFDIVER-TRASH", "a\x01b", "a\tb",
])
def test_bad_prefix_refused(lib: Lib, bad: str) -> None:
    lib.item("t", "a.pdf")
    before = dump(lib.conn)
    with pytest.raises(RootChangeError):
        rootchange.validate_prefix(bad)
    with pytest.raises(RootChangeError):
        plan_rebase(lib.conn, bad)
    with pytest.raises(RootChangeError):
        apply_rebase(lib.conn, lib.db_path, bad)
    assert dump(lib.conn) == before
    assert folderremove.list_backups(lib.db_path) == []


def test_pending_undo_log_op_blocks(lib: Lib) -> None:
    fid = lib.item("t", "a.pdf")
    with lib.conn:
        bid = lib.conn.execute("INSERT INTO rename_batches(kind) VALUES ('rename')").lastrowid
        lib.conn.execute(
            "INSERT INTO rename_ops(batch_id, seq, file_id, old_rel_path, new_rel_path) "
            "VALUES (?, 1, ?, 'a.pdf', 'b.pdf')", (bid, fid))
    assert "running or was interrupted" in plan_rebase(lib.conn, PREFIX).blocked
    before = dump(lib.conn)
    with pytest.raises(RootChangeError, match="rename batch"):
        apply_rebase(lib.conn, lib.db_path, PREFIX)
    assert dump(lib.conn) == before
    assert folderremove.list_backups(lib.db_path) == []


def test_wrong_db_path_or_connection_state_refused(lib: Lib, tmp_path: Path) -> None:
    lib.item("t", "a.pdf")
    other = db.open_db(tmp_path / "other.sqlite")
    other.close()
    with pytest.raises(RootChangeError, match="not the database"):
        apply_rebase(lib.conn, tmp_path / "other.sqlite", PREFIX)
    lib.conn.execute("BEGIN")
    with pytest.raises(RootChangeError, match="open transaction"):
        apply_rebase(lib.conn, lib.db_path, PREFIX)
    with pytest.raises(RootChangeError, match="open transaction"):
        unrebase(lib.conn, PREFIX)
    lib.conn.rollback()
    lib.conn.execute("PRAGMA foreign_keys = OFF")
    with pytest.raises(RootChangeError, match="Foreign keys"):
        apply_rebase(lib.conn, lib.db_path, PREFIX)
    lib.conn.execute("PRAGMA foreign_keys = ON")
    assert lib.rels() == ["a.pdf"]


# --- plan --------------------------------------------------------------------------------


def test_plan_counts_and_samples(lib: Lib) -> None:
    populate(lib)
    plan = plan_rebase(lib.conn, PREFIX)
    assert plan.blocked is None and plan.root_folder_row
    counts = {(c.table, c.column): c.rows for c in plan.columns}
    result = apply_rebase(lib.conn, lib.db_path, PREFIX)
    assert counts == {(c.table, c.column): c.rows for c in result.columns}
    assert plan.total_rows == result.total_rows
    assert len(plan.samples) == 3
    for old, new in plan.samples:
        assert new == f"{PREFIX}/{old}"
    assert {(t, c) for t, c, _ in plan.not_rewritten} == {
        ("dup_ops", "quarantine_rel"), ("dup_batches", "quarantine_dir")}
    assert plan.files_resolved is None and plan.new_root is None


def test_plan_makes_no_change_and_opens_no_file(lib: Lib, monkeypatch) -> None:
    populate(lib)
    lib.conn.commit()
    scratch = lib.tmp / "dumps"
    scratch.mkdir()
    before_bytes = backup_bytes(lib.db_path, scratch / "before.sqlite")
    before = list(lib.conn.iterdump())
    pdf_names = {p.name for p in lib.new_root.rglob("*.pdf")}
    opened: list[str] = []
    real_open, real_os_open = builtins.open, os.open

    def check(file) -> None:
        if not isinstance(file, int):
            opened.append(os.fspath(file))
            if os.path.basename(os.fspath(file)) in pdf_names:
                raise AssertionError(f"file was opened: {file}")

    def guarded_open(file, *a, **kw):
        check(file)
        return real_open(file, *a, **kw)

    def guarded_os_open(path, *a, **kw):
        check(path)
        return real_os_open(path, *a, **kw)

    monkeypatch.setattr(builtins, "open", guarded_open)
    monkeypatch.setattr(os, "open", guarded_os_open)
    plan = plan_rebase(lib.conn, PREFIX, new_root=lib.new_root)
    monkeypatch.undo()
    assert plan.files_resolved == plan.files_total == 6
    assert opened == []
    assert not lib.conn.in_transaction
    assert list(lib.conn.iterdump()) == before
    assert backup_bytes(lib.db_path, scratch / "after.sqlite") == before_bytes
    assert "rebase_log" not in tables(lib.conn)
    assert folderremove.list_backups(lib.db_path) == []


# --- the file system ----------------------------------------------------------------------


def test_no_file_touched_and_only_old_backups_deleted(lib: Lib, monkeypatch) -> None:
    populate(lib)
    d = lib.db_path.parent
    for n in range(1, 7):
        (d / f"lib.bak-2026010{n}-000000.sqlite").write_bytes(b"old")
    hashes = lib.pdf_hashes()
    mtimes = {p: p.stat().st_mtime_ns for p in lib.new_root.rglob("*.pdf")}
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

    plan_rebase(lib.conn, PREFIX, new_root=lib.new_root)
    apply_rebase(lib.conn, lib.db_path, PREFIX)
    unrebase(lib.conn, PREFIX)
    monkeypatch.undo()

    assert forbidden == []
    assert len(removed) == 2
    for path in removed:
        assert Path(path).parent == d and pattern.fullmatch(Path(path).name)
    assert lib.pdf_hashes() == hashes
    assert {p: p.stat().st_mtime_ns for p in lib.new_root.rglob("*.pdf")} == mtimes


def test_old_rename_batch_undoes_and_duplicate_log_is_prefixed_under_the_new_root(lib: Lib) -> None:
    """The rewritten rename log points at the same file when read against the new root."""
    populate(lib)
    apply_rebase(lib.conn, lib.db_path, PREFIX)
    res = rename.undo_batch(lib.conn, lib.new_root)
    assert not res.failed and len(res.done) == 1
    assert (lib.old_root / "a.pdf").is_file() and not (lib.old_root / "Smith_2020.pdf").exists()
    assert f"{PREFIX}/a.pdf" in lib.rels()
    # The removed duplicate went to the Recycle Bin; its log entry got the prefix too.
    assert lib.conn.execute("SELECT rel_path FROM dup_ops").fetchone()[0] == f"{PREFIX}/dups/c2.pdf"
    for rel in lib.rels():
        assert db.from_rel_path(rel, lib.new_root).is_file(), rel
