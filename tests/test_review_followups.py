"""Regression tests for the open items.
Temp dirs and temp databases only; never
the real OneDrive folder or the real database.
"""

from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.datastructures import Headers

from refdiver import __main__ as cli
from refdiver import crossref, db, rename, scan, web
from refdiver.csrf import origin_allowed
from tests.test_pipeline import DOI_A, META_A, TITLE_A, ExtractSpy, FakeLookup, make_pdf
from tests.test_rename import Library
from tests.test_scan import OpenGuard

BASE = "http://127.0.0.1:8765"


@pytest.fixture
def lib(tmp_path: Path):
    library = Library(tmp_path)
    yield library
    library.conn.close()


# =============================================================================
# A concurrent recover_interrupted must leave a running
# batch alone
# =============================================================================


def test_recovery_on_another_connection_leaves_a_running_batch_alone(
    lib: Library, tmp_path: Path, monkeypatch
) -> None:
    """A second request (own connection) recovers while a batch is mid-way."""
    for n in ("a", "b", "c"):
        lib.add(f"{n}.pdf", authors=[(n.upper() + "son", "")])
    plan = rename.plan_renames(lib.conn, lib.root)
    real_run = rename._run_op
    seen: dict[str, Any] = {}

    def run(conn, root, op, listings):
        if op["seq"] == 1 and not seen:  # op 0 done, ops 1 and 2 still pending
            other = db.connect(tmp_path / "lib.sqlite")
            try:
                seen["msgs"] = rename.recover_interrupted(other, lib.root)
                seen["states"] = [r[0] for r in other.execute(
                    "SELECT state FROM rename_ops WHERE batch_id = ? ORDER BY seq",
                    (op["batch_id"],))]
                seen["counts"] = rename.list_batches(other)[0]
            finally:
                other.close()
        return real_run(conn, root, op, listings)

    monkeypatch.setattr(rename, "_run_op", run)
    result = rename.apply_plan(lib.conn, lib.root, plan)

    assert seen["msgs"] == []
    assert seen["states"] == ["done", "pending", "pending"]
    assert seen["counts"]["failed"] == 0 and seen["counts"]["pending"] == 2
    assert len(result.done) == 3 and not result.failed
    assert lib.states(result.batch_id) == ["done", "done", "done"]
    assert lib.names() == {"Ason_2020.pdf", "Bson_2020.pdf", "Cson_2020.pdf"}


def _logged_batch(lib: Library, owner: str | None, heartbeat: str | None) -> int:
    """A rename batch with one pending, not-yet-run op (a.pdf is still on disk)."""
    fid = lib.add("a.pdf")
    with lib.conn:
        cur = lib.conn.execute(
            "INSERT INTO rename_batches(kind, template, owner, heartbeat_at) "
            "VALUES ('rename', 'author_year', ?, ?)",
            (owner, heartbeat),
        )
        lib.conn.execute(
            "INSERT INTO rename_ops(batch_id, seq, file_id, old_rel_path, new_rel_path) "
            "VALUES (?, 0, ?, 'Papers/a.pdf', 'Papers/Smith_2020.pdf')",
            (cur.lastrowid, fid),
        )
    return int(cur.lastrowid)


def _now_sql(conn: sqlite3.Connection, offset: str = "+0 seconds") -> str:
    return conn.execute(
        "SELECT strftime('%Y-%m-%dT%H:%M:%SZ', 'now', ?)", (offset,)
    ).fetchone()[0]


OTHER_PID = "4294967295"  # not a pid of this process


@pytest.mark.parametrize(
    ("owner", "age", "left_alone"),
    [
        (f"{OTHER_PID}:abc", "+0 seconds", True),     # other process, alive
        (f"{OTHER_PID}:abc", "-60 seconds", True),    # still within STALE_AFTER_S
        (f"{OTHER_PID}:abc", "-1 hours", False),      # other process, dead
        ("SELF:dead", "+0 seconds", False),           # this process, run ended
        (None, None, False),                          # logged before owners existed
    ],
)
def test_recovery_skips_only_batches_that_are_still_running(
    lib: Library, owner, age, left_alone: bool
) -> None:
    if owner is not None:
        owner = owner.replace("SELF", str(os.getpid()))
    heartbeat = None if age is None else _now_sql(lib.conn, age)
    batch = _logged_batch(lib, owner, heartbeat)

    msgs = rename.recover_interrupted(lib.conn, lib.root)

    if left_alone:
        assert msgs == [] and lib.states(batch) == ["pending"]
    else:
        assert msgs == ["interrupted rename not done: Papers/a.pdf -> Papers/Smith_2020.pdf"]
        assert lib.states(batch) == ["failed"]
    assert lib.names() == {"a.pdf"}  # recovery never renames
    assert not lib.conn.in_transaction


def test_running_batch_does_not_rerun_an_op_another_connection_finished(
    lib: Library, tmp_path: Path, monkeypatch
) -> None:
    """If an op stopped being pending meanwhile, the batch must not run it again."""
    lib.add("a.pdf")
    lib.add("b.pdf", authors=[("Jones", "")])
    plan = rename.plan_renames(lib.conn, lib.root)
    real_run = rename._run_op

    def run(conn, root, op, listings):
        if op["seq"] == 1:
            other = db.connect(tmp_path / "lib.sqlite")
            try:
                with other:
                    other.execute("UPDATE rename_ops SET state = 'failed', error = 'x' "
                                  "WHERE id = ?", (op["id"],))
            finally:
                other.close()
        return real_run(conn, root, op, listings)

    monkeypatch.setattr(rename, "_run_op", run)
    result = rename.apply_plan(lib.conn, lib.root, plan)
    assert result.done == [("Papers/a.pdf", "Papers/Smith_2020.pdf")]
    assert result.failed[0][:2] == ("Papers/b.pdf", "Papers/Jones_2020.pdf")
    assert "no longer pending" in result.failed[0][2]
    assert lib.names() == {"Smith_2020.pdf", "b.pdf"}
    assert lib.states(result.batch_id) == ["done", "failed"]


def test_batch_records_owner_and_heartbeat_and_unregisters(lib: Library) -> None:
    lib.add("a.pdf")
    result = rename.apply_plan(lib.conn, lib.root, rename.plan_renames(lib.conn, lib.root))
    row = lib.conn.execute(
        "SELECT owner, heartbeat_at FROM rename_batches WHERE id = ?", (result.batch_id,)
    ).fetchone()
    assert row["owner"].startswith(f"{os.getpid()}:") and row["heartbeat_at"]
    assert rename._running_owners == set()
    assert not rename._batch_is_running(lib.conn, result.batch_id)


def test_owner_columns_added_to_an_older_undo_log(tmp_path: Path) -> None:
    conn = db.open_db(tmp_path / "old.sqlite")
    try:
        conn.executescript(
            "CREATE TABLE rename_batches (id INTEGER PRIMARY KEY, kind TEXT NOT NULL, "
            "template TEXT, undoes_batch_id INTEGER, created_at TEXT NOT NULL DEFAULT '');"
            "INSERT INTO rename_batches(kind) VALUES ('rename');"
        )
        rename.ensure_schema(conn)
        rename.ensure_schema(conn)  # idempotent
        cols = {r[1] for r in conn.execute("PRAGMA table_info(rename_batches)")}
        assert {"owner", "heartbeat_at"} <= cols
        assert conn.execute("SELECT count(*) FROM rename_batches").fetchone()[0] == 1
    finally:
        conn.close()


# =============================================================================
# An Origin is scheme://host[:port] only
# =============================================================================


def _allowed(**headers: str) -> bool:
    return origin_allowed(Headers(headers), web.ALLOWED_HOSTS)


@pytest.mark.parametrize(
    "origin",
    [
        BASE + "/",
        BASE + "/rename",
        BASE + "?",
        BASE + "?x=1",
        BASE + "#",
        BASE + " junk",
        BASE + "\\",
        BASE + "/@evil.com",
        "http://127.0.0.1:87\t65",  # urlsplit would silently drop the tab
        "http://127.0.0.1:87\n65",
        "http://127.0.0.1:8765:1",
        BASE + ".",
    ],
)
def test_origin_with_anything_after_the_port_is_rejected(origin: str) -> None:
    assert not _allowed(host="127.0.0.1:8765", origin=origin)
    # A bad Origin is not rescued by a good Referer.
    assert not _allowed(host="127.0.0.1:8765", origin=origin, referer=BASE + "/rename")


@pytest.mark.parametrize(
    "referer", ["http://127.0.0.1:87\t65/rename", "http://127.0.0.1:8765/x\ny"]
)
def test_referer_with_control_characters_is_rejected(referer: str) -> None:
    assert not _allowed(host="127.0.0.1:8765", referer=referer)


@pytest.mark.parametrize(
    "headers",
    [
        {"origin": BASE},
        {"origin": "HTTP://127.0.0.1:8765"},
        {"origin": "null", "referer": BASE + "/rename?x=1"},
        {"referer": BASE + "/"},
        {"referer": BASE},
    ],
)
def test_same_origin_still_accepted(headers: dict[str, str]) -> None:
    assert _allowed(host="127.0.0.1:8765", **headers)


def test_origin_with_path_gets_403_from_the_app(tmp_path: Path) -> None:
    client = TestClient(web.create_app(tmp_path / "x.sqlite"), base_url=BASE)
    resp = client.post("/groups", data={"name": "g"}, headers={"Origin": BASE + "/"})
    assert resp.status_code == 403


# =============================================================================
# --hydrate throttle (budget) and re-free after processing
# =============================================================================


class CloudSim:
    """Reports the given files as cloud-only until they are read (hashed).

    Files are told apart by (size, mtime) because ``DirEntry.stat`` carries
    no inode on Windows. Reading a placeholder hydrates it, so a hashed file
    is local from then on, as with a real OneDrive placeholder.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch, paths: list[Path]) -> None:
        self.keys = {self._key(p.stat()) for p in paths}
        assert len(self.keys) == len(paths), "test files must differ in size or mtime"
        real_attrs, real_hash = scan.file_attributes, scan.hash_file

        def attrs(st) -> int:
            cloud = scan.FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS if self._key(st) in self.keys else 0
            return real_attrs(st) | cloud

        def hash_file(path) -> str:
            digest = real_hash(path)
            self.keys.discard(self._key(os.stat(path)))
            return digest

        monkeypatch.setattr(scan, "file_attributes", attrs)
        monkeypatch.setattr(scan, "hash_file", hash_file)

    @staticmethod
    def _key(st) -> tuple[int, int]:
        return st.st_size, st.st_mtime_ns


@pytest.fixture
def cloud_lib(tmp_path: Path, monkeypatch) -> Path:
    """Three PDFs (10, 20, 30 bytes) in Papers/, all cloud-only to begin with."""
    root = tmp_path / "OneDrive"
    (root / "Papers").mkdir(parents=True)
    paths = []
    for name, size in (("a.pdf", 10), ("b.pdf", 20), ("c.pdf", 30)):
        path = root / "Papers" / name
        path.write_bytes(b"%PDF" + b"x" * (size - 4))
        paths.append(path)
    CloudSim(monkeypatch, paths)
    return root


def test_budget_caps_the_number_of_downloads(cloud_lib: Path, monkeypatch) -> None:
    conn = db.open_db(":memory:")
    guard = OpenGuard(monkeypatch, {"b.pdf", "c.pdf"})
    budget = scan.HydrateBudget(max_files=1)
    result = scan.scan_folder(conn, cloud_lib, "Papers", hydrate=budget)
    assert result.hashed == ["Papers/a.pdf"] and result.hydrated == ["Papers/a.pdf"]
    assert result.cloud_only_skipped == ["Papers/b.pdf", "Papers/c.pdf"]
    assert "b.pdf" not in guard.opened and "c.pdf" not in guard.opened
    assert (budget.files_taken, budget.bytes_taken) == (1, 10) and not budget
    assert db.get_file_by_path(conn, "Papers/b.pdf")["content_hash"] is None


def test_byte_budget_stops_at_the_first_file_that_does_not_fit(
    cloud_lib: Path, monkeypatch
) -> None:
    conn = db.open_db(":memory:")
    guard = OpenGuard(monkeypatch, {"b.pdf", "c.pdf"})
    budget = scan.HydrateBudget(max_bytes=25)  # a (10) fits, b (20) does not
    result = scan.scan_folder(conn, cloud_lib, "Papers", hydrate=budget)
    assert result.hydrated == ["Papers/a.pdf"]
    assert result.cloud_only_skipped == ["Papers/b.pdf", "Papers/c.pdf"]
    assert "b.pdf" not in guard.opened and "c.pdf" not in guard.opened
    assert budget.exhausted and not budget


def test_plain_hydrate_records_what_it_downloaded(cloud_lib: Path) -> None:
    plain = scan.scan_folder(db.open_db(":memory:"), cloud_lib, "Papers", hydrate=False)
    assert plain.hydrated == [] and plain.hashed == []
    conn = db.open_db(":memory:")
    result = scan.scan_folder(conn, cloud_lib, "Papers", hydrate=True)
    assert result.hydrated == ["Papers/a.pdf", "Papers/b.pdf", "Papers/c.pdf"]
    # Now local: hashed again by a fresh library, but nothing is downloaded.
    again = scan.scan_folder(db.open_db(":memory:"), cloud_lib, "Papers", hydrate=True)
    assert again.hydrated == [] and len(again.hashed) == 3


def test_budget_is_honoured_by_the_whole_pipeline(tmp_path: Path, monkeypatch) -> None:
    """The pipeline must not download (extract) what the budget refused."""
    root = tmp_path / "OneDrive"
    a = make_pdf(root / "Papers" / "a.pdf", [TITLE_A, f"doi:{DOI_A}"])
    b = make_pdf(root / "Papers" / "b.pdf", ["no identifier here " * 20, "more text"])
    CloudSim(monkeypatch, [a, b])
    spy = ExtractSpy(monkeypatch)
    conn = db.open_db(":memory:")
    budget = scan.HydrateBudget(max_files=1)

    result = cli.run_pipeline(conn, root, ["Papers"], FakeLookup({DOI_A: META_A}),
                              hydrate=budget)

    assert spy.names == ["a.pdf"]
    assert result.matched == ["Papers/a.pdf"]
    assert result.cloud_only_unprocessed == ["Papers/b.pdf"]
    assert result.scans[0].hydrated == ["Papers/a.pdf"]


def test_hashed_but_unprocessed_cloud_file_is_charged_for_the_pipeline(
    tmp_path: Path, monkeypatch
) -> None:
    """Hashed once, freed again, never processed: the pipeline will read it."""
    root = tmp_path / "OneDrive"
    a = make_pdf(root / "Papers" / "a.pdf", ["text"])
    conn = db.open_db(":memory:")
    scan.scan_folder(conn, root, "Papers")  # local: hashed, but no item yet
    CloudSim(monkeypatch, [a])  # then the user freed its space again
    guard = OpenGuard(monkeypatch, {"a.pdf"})

    budget = scan.HydrateBudget(max_files=1)
    result = scan.scan_folder(conn, root, "Papers", hydrate=budget)
    assert result.hydrated == ["Papers/a.pdf"] and budget.files_taken == 1
    assert "a.pdf" not in guard.opened  # the scan itself does not read it

    used_up = scan.HydrateBudget(max_files=0)
    result = scan.scan_folder(conn, root, "Papers", hydrate=used_up)
    assert result.hydrated == [] and not used_up

    # Plain --hydrate: no budget, but still listed for --refree.
    assert scan.scan_folder(conn, root, "Papers", hydrate=True).hydrated == ["Papers/a.pdf"]
    assert scan.scan_folder(conn, root, "Papers", hydrate=False).hydrated == []
    assert "a.pdf" not in guard.opened


def _cli_config(tmp_path: Path, root: Path) -> Path:
    config = tmp_path / "config.local.toml"
    config.write_text(
        f'onedrive_root = "{root.as_posix()}"\n'
        'mailto = "tester@example.org"\n'
        'watched_folders = ["Papers"]\n'
        f'db_path = "{(tmp_path / "t.sqlite").as_posix()}"\n',
        encoding="utf-8",
    )
    return config


class _FakeClient(FakeLookup):
    def __init__(self, conn, mailto) -> None:
        super().__init__({DOI_A: META_A})

    def __enter__(self):
        return self

    def __exit__(self, *exc_info) -> None:
        return None


def test_cli_limit_and_refree(cloud_lib: Path, tmp_path: Path, monkeypatch, capsys) -> None:
    config = _cli_config(tmp_path, cloud_lib)
    monkeypatch.setattr(cli, "CrossrefClient", _FakeClient)
    seen: dict[str, Any] = {}
    real_run = cli.run_pipeline

    def spy_run(*args, **kwargs):
        seen.update(kwargs)
        return real_run(*args, **kwargs)

    freed: list[Path] = []
    monkeypatch.setattr(cli, "run_pipeline", spy_run)
    monkeypatch.setattr(scan, "refree", lambda p: freed.append(Path(p)))

    code = cli.main(["scan", "--config", str(config), "--hydrate", "--limit", "2", "--refree"])
    out = capsys.readouterr().out
    assert isinstance(seen["hydrate"], scan.HydrateBudget)
    assert seen["hydrate"].max_files == 2
    assert freed == [cloud_lib / "Papers" / "a.pdf", cloud_lib / "Papers" / "b.pdf"]
    assert "downloaded 2 cloud-only file(s)" in out and "re-freed 2 of 2" in out
    assert code in (0, 1)  # the dummy PDFs are not valid PDFs (errors), which is fine

    # --max-mb becomes a byte budget.
    cli.main(["scan", "--config", str(config), "--hydrate", "--max-mb", "0.5"])
    assert seen["hydrate"].max_bytes == 512 * 1024 and seen["hydrate"].max_files is None


@pytest.mark.parametrize(
    "args",
    [["--limit", "3"], ["--max-mb", "10"], ["--refree"], ["--hydrate", "--limit", "-1"]],
)
def test_cli_budget_flags_need_hydrate(tmp_path: Path, args, capsys) -> None:
    config = _cli_config(tmp_path, tmp_path)
    assert cli.main(["scan", "--config", str(config), *args]) == 2
    assert "refdiver:" in capsys.readouterr().err


def test_cli_refree_failure_is_reported(cloud_lib: Path, tmp_path: Path, monkeypatch, capsys):
    config = _cli_config(tmp_path, cloud_lib)
    monkeypatch.setattr(cli, "CrossrefClient", _FakeClient)
    monkeypatch.setattr(scan, "refree", lambda p: "locked")
    code = cli.main(["scan", "--config", str(config), "--hydrate", "--limit", "1", "--refree"])
    captured = capsys.readouterr()
    assert code == 1
    assert "could not re-free Papers/a.pdf: locked" in captured.err
    assert "re-freed 0 of 1" in captured.out


@pytest.mark.skipif(sys.platform != "win32", reason="attrib.exe and file attributes")
def test_refree_marks_the_file_online_only_without_changing_it(tmp_path: Path) -> None:
    import subprocess

    path = tmp_path / "a.pdf"
    path.write_bytes(b"%PDF data")
    exe = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "attrib.exe"
    subprocess.run([str(exe), "+P", str(path)], check=False, capture_output=True)
    before = path.stat()

    assert scan.refree(path) is None

    after = os.lstat(path)
    attrs = scan.file_attributes(after)
    assert attrs & scan.FILE_ATTRIBUTE_UNPINNED and not attrs & scan.FILE_ATTRIBUTE_PINNED
    assert (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns)
    assert path.read_bytes() == b"%PDF data"


@pytest.mark.skipif(sys.platform != "win32", reason="attrib.exe")
def test_refree_of_a_missing_file_is_an_error(tmp_path: Path) -> None:
    assert scan.refree(tmp_path / "missing.pdf") is not None


# =============================================================================
# One FTS re-index per set_item_authors, not one per author
# =============================================================================


def _fts_inserts(conn: sqlite3.Connection, action) -> int:
    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    try:
        action()
    finally:
        conn.set_trace_callback(None)
    return sum("INSERT INTO 'main'.'items_fts_content'" in s for s in statements)


def test_set_item_authors_reindexes_the_item_once() -> None:
    conn = db.open_db(":memory:")
    with conn:
        item = db.insert_item(conn, title="Big collaboration paper")
    authors = [(f"Fam{i}", f"G{i}") for i in range(200)]
    with conn:
        assert _fts_inserts(conn, lambda: db.set_item_authors(conn, item, authors)) == 1
        assert _fts_inserts(conn, lambda: db.set_item_authors(conn, item, authors[::-1])) == 1
    assert db.search_items(conn, "Fam199") == [item]
    assert conn.execute("SELECT count(*) FROM fts_deferred").fetchone()[0] == 0
    # Same FTS content as a full rebuild.
    row = conn.execute("SELECT authors FROM items_fts WHERE rowid = ?", (item,)).fetchone()[0]
    with conn:
        db.rebuild_fts(conn)
    assert conn.execute(
        "SELECT authors FROM items_fts WHERE rowid = ?", (item,)).fetchone()[0] == row


def test_single_author_row_changes_still_reindex() -> None:
    """Writes outside set_item_authors keep using the triggers."""
    conn = db.open_db(":memory:")
    with conn:
        item = db.insert_item(conn, title="T", authors=[("Smith", "A")])
        author = db.get_or_create_author(conn, "Novak", "B")
        conn.execute("INSERT INTO item_authors VALUES (?, ?, 1)", (item, author))
    assert db.search_items(conn, "novak") == [item]
    with conn:
        conn.execute("DELETE FROM item_authors WHERE author_id = ?", (author,))
    assert db.search_items(conn, "novak") == []


def test_rejected_author_leaves_fts_consistent() -> None:
    conn = db.open_db(":memory:")
    with conn:
        item = db.insert_item(conn, title="T", authors=[("Smith", "A")])
    with pytest.raises(ValueError):
        db.set_item_authors(conn, item, [("Jones", "B"), ("", "nobody")])
    # Not rolled back yet: the FTS row matches the partial author list.
    assert conn.execute("SELECT count(*) FROM fts_deferred").fetchone()[0] == 0
    assert db.search_items(conn, "jones") == [item] and db.search_items(conn, "smith") == []
    conn.rollback()
    assert db.search_items(conn, "smith") == [item]


def test_v7_database_gets_the_new_author_triggers(tmp_path: Path) -> None:
    path = tmp_path / "v7.sqlite"
    conn = db.open_db(path)
    with conn:
        item = db.insert_item(conn, title="Legacy", authors=[("Old", "A")])
    # Put the database back to version 7: old-style triggers, no fts_deferred.
    conn.executescript(
        "DROP TRIGGER item_authors_fts_ai; DROP TRIGGER item_authors_fts_ad;"
        "DROP TABLE fts_deferred;"
        "CREATE TRIGGER item_authors_fts_ai AFTER INSERT ON item_authors BEGIN "
        "DELETE FROM items_fts WHERE rowid = NEW.item_id; END;"
        "CREATE TRIGGER item_authors_fts_ad AFTER DELETE ON item_authors BEGIN "
        "DELETE FROM items_fts WHERE rowid = OLD.item_id; END;"
        "PRAGMA user_version = 7;"
    )
    conn.close()

    conn = db.open_db(path)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION >= 8
        sql = dict(conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE name LIKE 'item_authors_fts_a%'"))
        assert "fts_deferred" in sql["item_authors_fts_ai"]
        assert "fts_deferred" in sql["item_authors_fts_ad"]
        with conn:
            db.set_item_authors(conn, item, [("New", "B")])
        assert db.search_items(conn, "new") == [item] and db.search_items(conn, "legacy") == [item]
        assert db.get_item(conn, item)["title"] == "Legacy"
    finally:
        conn.close()


# =============================================================================
# Orphaned authors are deleted
# =============================================================================


def _author_names(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT family FROM authors")}


def test_replacing_authors_deletes_orphans_but_keeps_shared_ones() -> None:
    conn = db.open_db(":memory:")
    with conn:
        a = db.insert_item(conn, title="A", authors=[("Doe", "J"), ("Roe", "R")])
        db.insert_item(conn, title="B", authors=[("Roe", "R")])
        db.set_item_authors(conn, a, [("Poe", "E")])
    assert _author_names(conn) == {"Roe", "Poe"}


def test_deleting_an_item_deletes_its_orphan_authors() -> None:
    conn = db.open_db(":memory:")
    with conn:
        a = db.insert_item(conn, title="A", authors=[("Doe", "J"), ("Roe", "R")])
        b = db.insert_item(conn, title="B", authors=[("Roe", "R")])
        db.delete_item(conn, a)
    assert _author_names(conn) == {"Roe"}
    with conn:
        db.delete_item(conn, b)
    assert _author_names(conn) == set()


# =============================================================================
# Paging, "x of N", blanks last, DOI search, notice
# =============================================================================


@pytest.fixture
def web_db(tmp_path: Path) -> Path:
    path = tmp_path / "w.sqlite"
    conn = db.open_db(path)
    with conn:
        for i, year in enumerate((2020, None, 2018, 2019, None)):
            db.insert_item(conn, title=f"Alpha paper {i}", year=year, doi=f"10.5555/a_{i}",
                           authors=[("Smith", "J")])
        db.insert_item(conn, title="Beta", year=2001, doi="10.5555/abc")
    conn.close()
    return path


def test_table_says_how_many_and_pages(web_db: Path, monkeypatch) -> None:
    monkeypatch.setattr(web, "LIST_LIMIT", 2)
    client = TestClient(web.create_app(web_db), base_url=BASE)
    html = client.get("/items", params={"sort": "year"}).text
    assert "Showing 1&ndash;2 of 6" in html and "page=2" in html and "Previous" not in html
    html = client.get("/", params={"sort": "year", "page": 3}).text
    assert "Showing 5&ndash;6 of 6" in html and "page=2" in html and ">Next<" not in html
    # Search results page too.
    html = client.get("/items", params={"q": "alpha", "page": 2}).text
    assert "Showing 3&ndash;4 of 5" in html
    # Everything fits: no pager.
    monkeypatch.setattr(web, "LIST_LIMIT", 500)
    assert "Showing" not in client.get("/items").text


def test_pages_cover_every_row_once(web_db: Path, monkeypatch) -> None:
    monkeypatch.setattr(web, "LIST_LIMIT", 4)
    conn = db.connect(web_db)
    try:
        for q in ("", "alpha"):
            for desc in (False, True):
                seen = [r["id"] for p in (1, 2) for r in web.list_page(conn, q, "year", desc,
                                                                        None, p)[0]]
                total = web.list_page(conn, q, "year", desc)[1]
                assert len(seen) == len(set(seen)) == total
    finally:
        conn.close()


def _list_rows(conn, query="", sort="title", desc=False, group=None):
    return web.list_page(conn, query, sort, desc, group)[0]


@pytest.mark.parametrize("query", ["", "alpha"])
@pytest.mark.parametrize("desc", [False, True])
def test_blank_years_sort_last_both_ways(web_db: Path, query: str, desc: bool) -> None:
    conn = db.connect(web_db)
    try:
        years = [r["year"] for r in _list_rows(conn, query, "year", desc)]
    finally:
        conn.close()
    known = [y for y in years if y is not None]
    assert years[len(known):] == [None, None]
    assert known == sorted(known, reverse=desc)


def test_group_filter_sorts_blanks_last(web_db: Path) -> None:
    conn = db.connect(web_db)
    try:
        with conn:
            g = db.create_group(conn, "g")
            db.assign_to_group(conn, g, [1, 2, 3])
        years = [r["year"] for r in _list_rows(conn, "", "year", True, g)]
    finally:
        conn.close()
    assert years == [2020, 2018, None]


@pytest.mark.parametrize(
    ("query", "titles"),
    [
        ("10.5555/abc", ["Beta"]),
        ("https://doi.org/10.5555/ABC", ["Beta"]),
        ("doi:10.5555/abc", ["Beta"]),
        ("10.5555/a_1", ["Alpha paper 1"]),
        ("10.5555/a%", []),  # LIKE wildcards in the query are literal
        ("10.5555/a_", sorted(f"Alpha paper {i}" for i in range(5))),  # prefix match
    ],
)
def test_search_finds_items_by_doi(web_db: Path, query: str, titles: list[str]) -> None:
    conn = db.connect(web_db)
    try:
        found = sorted(r["title"] for r in _list_rows(conn, query))
    finally:
        conn.close()
    assert found == titles


def test_doi_search_respects_the_group_filter(web_db: Path) -> None:
    conn = db.connect(web_db)
    try:
        with conn:
            g = db.create_group(conn, "g")
            db.assign_to_group(conn, g, [1])
        assert [r["id"] for r in _list_rows(conn, "10.5555/a_", group=g)] == [1]
        assert _list_rows(conn, "10.5555/abc", group=g) == []
    finally:
        conn.close()


def test_serve_says_when_it_starts_an_empty_database(tmp_path: Path, monkeypatch, capsys):
    import uvicorn

    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: None)
    path = tmp_path / "typo" / "lib.sqlite"
    web.serve(path)
    assert "no database at" in capsys.readouterr().out
    web.serve(path)  # now it exists
    assert "no database at" not in capsys.readouterr().out


@pytest.mark.parametrize(
    ("family", "expected"),
    [
        ("van der waals", "van der Waals"),
        ("VAN DER WAALS", "van der Waals"),
        ("DE LA CRUZ", "de la Cruz"),
        ("da silva", "da Silva"),
        ("VON NEUMANN", "von Neumann"),
        ("VAN", "Van"),               # a lone word is the name itself
        ("LE ROUX", "Le Roux"),       # French particles are usually capitalised
        ("o'brien", "O'Brien"),
        ("van der Waals", "van der Waals"),  # mixed case is left alone
        ("Van Der Berg", "Van Der Berg"),
    ],
)
def test_family_name_particles_stay_lower_case(family: str, expected: str) -> None:
    out = crossref._normalize_authors([{"family": family, "given": "JOHANNES"}])
    assert out == [{"family": expected, "given": "Johannes"}]


def test_given_names_are_not_treated_as_particles() -> None:
    out = crossref._normalize_authors([{"family": "NGUYEN", "given": "VAN THANH"}])
    assert out == [{"family": "Nguyen", "given": "Van Thanh"}]


@pytest.mark.parametrize("bad", ["nan", "inf"])
def test_scan_max_mb_must_be_a_finite_non_negative_number(tmp_path: Path, bad: str, capsys) -> None:
    from refdiver import __main__ as cli

    config = tmp_path / "config.local.toml"
    config.write_text("", encoding="utf-8")
    assert cli.main(["scan", "--config", str(config), "--hydrate", "--max-mb", bad]) == 2
    assert "non-negative" in capsys.readouterr().err
