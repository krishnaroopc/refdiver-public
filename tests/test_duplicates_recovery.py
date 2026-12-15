"""Duplicate-removal recovery leaves a running batch alone (the rename
S6 race), the pipeline no longer hides bugs behind
``except ValueError``, and the web UI can undo "not a
duplicate". Temp dirs and temp databases only; never the real OneDrive folder
or the real database.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from refdiver import crossref, db, duplicates, pipeline, rename
from refdiver.crossref import CrossrefError, InvalidDoiError
from refdiver.duplicates import DuplicateError, Selection
from refdiver.extract import DoiCandidate, ExtractionResult
from refdiver.web import create_app
from tests.test_duplicates import BASE, GOOD, Library, _pair, _three
from tests.test_pipeline import DOI_A, DOI_B, META_A, TITLE_A, FakeLookup, make_pdf

OTHER_PID = "4294967295"  # not a pid of this process


@pytest.fixture
def lib(tmp_path: Path):
    library = Library(tmp_path)
    yield library
    library.conn.close()


def _now_sql(conn: sqlite3.Connection, offset: str = "+0 seconds") -> str:
    return conn.execute(
        "SELECT strftime('%Y-%m-%dT%H:%M:%SZ', 'now', ?)", (offset,)
    ).fetchone()[0]


# =============================================================================
# 1. duplicates.recover_interrupted must leave a running batch alone
# =============================================================================


def _logged_move(lib: Library, owner: str | None, heartbeat: str | None) -> int:
    """A remove batch with one pending, not-yet-run move (b.pdf is still in place)."""
    a, b = _pair(lib)
    row = duplicates._file_row(lib.conn, b)
    with lib.conn:
        cur = lib.conn.execute(
            "INSERT INTO dup_batches(kind, owner, heartbeat_at) VALUES ('remove', ?, ?)",
            (owner, heartbeat),
        )
        lib.conn.execute(
            "INSERT INTO dup_ops(batch_id, seq, kind, file_id, item_id, keep_file_id, "
            "rel_path, file_row) VALUES (?, 0, 'move', ?, ?, ?, 'Papers/b.pdf', ?)",
            (cur.lastrowid, b, row["item_id"], a, json.dumps(row)),
        )
    return int(cur.lastrowid)


@pytest.mark.parametrize(
    ("owner", "age", "left_alone"),
    [
        (f"{OTHER_PID}:abc", "+0 seconds", True),     # other process, alive
        (f"{OTHER_PID}:abc", "-60 seconds", True),    # still within STALE_AFTER_S
        (f"{OTHER_PID}:abc", "-1 hours", False),      # other process, dead
        (f"{OTHER_PID}:abc", None, False),            # owner but never a heartbeat
        ("SELF:dead", "+0 seconds", False),           # this process, run ended
        (None, None, False),                          # logged before owners existed
    ],
)
def test_recovery_skips_only_dup_batches_that_are_still_running(
    lib: Library, owner, age, left_alone: bool
) -> None:
    if owner is not None:
        owner = owner.replace("SELF", str(os.getpid()))
    heartbeat = None if age is None else _now_sql(lib.conn, age)
    batch = _logged_move(lib, owner, heartbeat)

    msgs = duplicates.recover_interrupted(lib.conn, lib.root)

    if left_alone:
        assert msgs == [] and lib.states(batch) == ["pending"]
    else:
        assert msgs == ["interrupted, not done: move Papers/b.pdf"]
        assert lib.states(batch) == ["failed"]
    assert lib.disk() == {"Papers/a.pdf", "Papers/b.pdf"}  # recovery never moves
    assert not lib.conn.in_transaction


def test_batch_registered_in_this_process_is_running(lib: Library) -> None:
    with rename._running_owner() as owner:
        batch = _logged_move(lib, owner, None)  # no heartbeat needed in-process
        assert duplicates.recover_interrupted(lib.conn, lib.root) == []
        assert lib.states(batch) == ["pending"]
    assert rename._running_owners == set()
    # Once the run is over (here: never finished) the op is recovered.
    assert duplicates.recover_interrupted(lib.conn, lib.root) == [
        "interrupted, not done: move Papers/b.pdf"]


def test_concurrent_recovery_in_a_thread_leaves_a_running_undo_alone(
    lib: Library, monkeypatch
) -> None:
    """A second connection in another thread recovers while an undo batch runs."""
    a, b, c, _d = _three(lib)
    removal = duplicates.apply_removal(
        lib.conn, lib.root,
        duplicates.plan_removal(lib.conn, lib.root, [Selection(a, [b, c])], mode="mark"))
    assert len(removal.done) == 2
    real_run = duplicates._run_op
    seen: dict[str, Any] = {}

    def recover_elsewhere() -> None:
        other = db.connect(lib.db_path)
        try:
            seen["msgs"] = duplicates.recover_interrupted(other, lib.root)
            seen["counts"] = duplicates.list_batches(other)[0]
        finally:
            other.close()

    def run(conn, root, op_id, listings):
        if not seen:  # first restore not run yet; the second is pending too
            worker = threading.Thread(target=recover_elsewhere)
            worker.start()
            worker.join()
        return real_run(conn, root, op_id, listings)

    monkeypatch.setattr(duplicates, "_run_op", run)
    undo = duplicates.undo_batch(lib.conn, lib.root, removal.batch_id)

    assert seen["msgs"] == []
    assert seen["counts"]["kind"] == "undo" and seen["counts"]["pending"] == 2
    assert seen["counts"]["failed"] == 0
    assert len(undo.done) == 2 and undo.failed == []
    assert lib.states(undo.batch_id) == ["done", "done"]
    assert lib.rels() == {f"Papers/{n}.pdf" for n in "abcd"}


def test_each_op_refreshes_the_heartbeat_and_owner_is_recorded(
    lib: Library, monkeypatch
) -> None:
    a, b, c, d = _three(lib)
    plan = duplicates.plan_removal(lib.conn, lib.root, [Selection(a, [b, c, d])])
    real_run = duplicates._run_op
    calls: list[int] = []
    old = _now_sql(lib.conn, "-1 hours")

    def run(conn, root, op_id, listings):
        calls.append(op_id)
        if len(calls) == 3:  # make the batch look stale just before its last op
            with conn:
                conn.execute("UPDATE dup_batches SET heartbeat_at = ?", (old,))
        return real_run(conn, root, op_id, listings)

    monkeypatch.setattr(duplicates, "_run_op", run)
    result = duplicates.apply_removal(lib.conn, lib.root, plan)
    row = lib.conn.execute(
        "SELECT owner, heartbeat_at FROM dup_batches WHERE id = ?", (result.batch_id,)
    ).fetchone()
    assert row["owner"].startswith(f"{os.getpid()}:")
    assert row["heartbeat_at"] >= _now_sql(lib.conn, "-60 seconds")  # refreshed by op 3
    assert rename._running_owners == set()
    assert not rename._batch_is_running(lib.conn, result.batch_id, "dup_batches")


def test_owner_columns_added_to_an_older_dup_log(tmp_path: Path) -> None:
    """A database from an earlier version: dup_batches without owner/heartbeat_at."""
    root = tmp_path / "OneDrive"
    (root / "Papers").mkdir(parents=True)
    conn = db.open_db(tmp_path / "old.sqlite")
    try:
        conn.executescript(
            "CREATE TABLE dup_batches (id INTEGER PRIMARY KEY, kind TEXT NOT NULL, "
            "quarantine_dir TEXT, undoes_batch_id INTEGER, created_at TEXT NOT NULL DEFAULT '');"
            "INSERT INTO dup_batches(kind) VALUES ('mark');"
        )
        duplicates.ensure_schema(conn)  # creates dup_ops, adds the columns
        duplicates.ensure_schema(conn)  # idempotent
        cols = {r[1] for r in conn.execute("PRAGMA table_info(dup_batches)")}
        assert {"owner", "heartbeat_at"} <= cols
        assert conn.execute("SELECT count(*) FROM dup_batches").fetchone()[0] == 1
        # A pending op of the old (ownerless) batch is recovered as before.
        item = db.insert_item(conn, title="T", status="matched")
        with conn:
            conn.execute(
                "INSERT INTO dup_ops(batch_id, seq, kind, item_id) VALUES (1, 0, 'mark', ?)",
                (item,))
        assert duplicates.recover_interrupted(conn, root) == [
            f"interrupted, not done: mark {item}"]
        # And a new batch on the upgraded table records its owner.
        result = rename.ApplyResult()
        duplicates._execute(conn, root, "mark", [
            {"kind": "mark", "item_id": item, "keep_file_id": None}], None, result)
        owner = conn.execute(
            "SELECT owner FROM dup_batches WHERE id = ?", (result.batch_id,)).fetchone()[0]
        assert owner.startswith(f"{os.getpid()}:")
    finally:
        conn.close()


def test_batch_table_names_are_checked() -> None:
    conn = db.open_db(":memory:")
    with pytest.raises(ValueError):
        rename._batch_is_running(conn, 1, "items; DROP TABLE items")
    with pytest.raises(ValueError):
        rename._heartbeat(conn, "items", 1)
    with pytest.raises(ValueError):
        rename._add_owner_columns(conn, "files")


def test_duplicates_module_never_deletes_files() -> None:
    """Quarantine is os.rename only: no unlink/remove/rmtree/replace anywhere."""
    source = Path(duplicates.__file__).read_text(encoding="utf-8")
    code = re.sub(r'"""[\s\S]*?"""|#[^\n]*', "", source)
    for call in ("unlink(", "os.remove(", "rmtree(", "os.replace(", "shutil.", "rmdir("):
        assert call not in code, call


# =============================================================================
# 2. pipeline._lookup_candidates catches only InvalidDoiError
# =============================================================================


def _extraction(*dois: str, text: str = TITLE_A) -> ExtractionResult:
    return ExtractionResult(
        title=None, author=None,
        candidates=[DoiCandidate(doi=d, page=1, labeled=True) for d in dois],
        has_text_layer=True, page_count=1, page_texts=(text,),
    )


class StrictLookup(FakeLookup):
    """Like CrossrefClient: rejects malformed DOIs with InvalidDoiError first."""

    def lookup_doi(self, doi: str) -> dict[str, Any] | None:
        crossref.normalize_doi(doi)
        return super().lookup_doi(doi)


class BuggyLookup(FakeLookup):
    """A lookup with an internal bug that raises a plain ValueError."""

    def __init__(self, buggy: set[str], known: dict[str, dict[str, Any]]) -> None:
        super().__init__(known)
        self.buggy = buggy

    def lookup_doi(self, doi: str) -> dict[str, Any] | None:
        if doi in self.buggy:
            self.calls.append(doi)
            raise ValueError("invalid literal for int() with base 10: 'x'")
        return super().lookup_doi(doi)


def test_invalid_doi_error_is_a_value_error() -> None:
    assert issubclass(InvalidDoiError, ValueError)
    with pytest.raises(InvalidDoiError):
        crossref.normalize_doi("not a doi")


def test_invalid_candidate_is_skipped_and_the_next_one_tried() -> None:
    lookup = StrictLookup({DOI_A: META_A})
    verified, first = pipeline._lookup_candidates(
        _extraction("10.junk", DOI_A), lookup, TITLE_A)
    assert verified == (META_A, DOI_A) and first == (META_A, DOI_A)
    assert lookup.calls == [DOI_A]  # the bad one never reached the fake service


def test_a_plain_value_error_is_not_swallowed() -> None:
    lookup = BuggyLookup({DOI_B}, {DOI_A: META_A})
    with pytest.raises(ValueError, match="invalid literal"):
        pipeline._lookup_candidates(_extraction(DOI_B, DOI_A), lookup, TITLE_A)
    assert lookup.calls == [DOI_B]  # later candidates are not tried on a bug


def test_crossref_error_still_stops_at_the_first_failure() -> None:
    lookup = FakeLookup({DOI_A: META_A}, failing={DOI_B})
    with pytest.raises(CrossrefError):
        pipeline._lookup_candidates(_extraction(DOI_B, DOI_A), lookup, TITLE_A)
    assert lookup.calls == [DOI_B]


def test_pipeline_reports_a_lookup_bug_and_counts_an_attempt(tmp_path: Path) -> None:
    """Previously the bug was hidden and the file became a needs_review item."""
    root = tmp_path / "OneDrive"
    make_pdf(root / "Papers" / "a.pdf", [TITLE_A, f"doi:{DOI_A}"])
    conn = db.open_db(":memory:")
    try:
        result = pipeline.run_pipeline(conn, root, ["Papers"],
                                       BuggyLookup({DOI_A}, {DOI_A: META_A}))
        assert result.matched == [] and result.needs_review == []
        assert result.errors == [("Papers/a.pdf",
                                  "ValueError: invalid literal for int() with base 10: 'x'")]
        assert result.crossref_failures_in_a_row == 0 and not result.crossref_unavailable
        row = db.get_file_by_path(conn, "Papers/a.pdf")
        assert row["item_id"] is None  # retried next run, not silently "reviewed"
        assert pipeline._load_pending(row)[1] == 1  # one failed attempt counted

        # Once the bug is gone, the retry matches without re-reading the file.
        result = pipeline.run_pipeline(conn, root, ["Papers"], FakeLookup({DOI_A: META_A}))
        assert result.matched == ["Papers/a.pdf"]
    finally:
        conn.close()


def test_pipeline_invalid_doi_still_falls_through_to_review(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "OneDrive"
    make_pdf(root / "Papers" / "a.pdf", ["Some paper", "doi:10.1000/x.y"])
    monkeypatch.setattr(
        pipeline, "extract_pdf",
        lambda path: _extraction("10.junk", text="Some paper"),
    )
    conn = db.open_db(":memory:")
    try:
        result = pipeline.run_pipeline(conn, root, ["Papers"], StrictLookup({}))
        assert result.needs_review == ["Papers/a.pdf"] and result.errors == []
    finally:
        conn.close()


def test_breaker_still_trips_after_three_crossref_failures(tmp_path: Path) -> None:
    root = tmp_path / "OneDrive"
    for i in range(5):
        make_pdf(root / "Papers" / f"p{i}.pdf", [TITLE_A, f"doi:10.1000/fail.{i}"])
    conn = db.open_db(":memory:")
    try:
        failing = {f"10.1000/fail.{i}" for i in range(5)}
        lookup = FakeLookup({}, failing=failing)
        result = pipeline.run_pipeline(conn, root, ["Papers"], lookup)
        assert result.crossref_unavailable
        assert len(lookup.calls) == pipeline.CROSSREF_BREAKER_THRESHOLD
        assert len(result.deferred) == 5 - pipeline.CROSSREF_BREAKER_THRESHOLD
    finally:
        conn.close()


# =============================================================================
# 3. Web UI: list dismissed pairs and undismiss one
# =============================================================================


@pytest.fixture
def web_client(lib: Library):
    return TestClient(create_app(lib.db_path, lib.root), base_url=BASE), lib


def _dismissed_count(lib: Library) -> int:
    return lib.conn.execute("SELECT count(*) FROM dup_dismissed").fetchone()[0]


def test_list_dismissed_describes_both_items(lib: Library) -> None:
    a, b = _pair(lib)
    assert duplicates.list_dismissed(lib.conn) == []
    duplicates.dismiss_group(lib.conn, [a, b])
    [pair] = duplicates.list_dismissed(lib.conn)
    ia, ib = sorted((lib.item_of(a), lib.item_of(b)))
    assert (pair["a"]["id"], pair["b"]["id"]) == (ia, ib)
    assert pair["a"]["rel_paths"] == ["Papers/a.pdf"] and pair["b"]["file_ids"] == [b]
    assert pair["a"]["doi"] == "10.1000/xyz" and pair["created_at"]
    assert duplicates.count_dismissed(lib.conn) == 1


def test_list_dismissed_on_a_database_without_the_table() -> None:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    assert duplicates.list_dismissed(conn) == [] and duplicates.count_dismissed(conn) == 0


def test_undismiss_pair_takes_back_one_pair_only(lib: Library) -> None:
    a, b, c, _d = _three(lib)
    duplicates.dismiss_cluster(lib.conn, lib.cluster_of(a).cid)
    assert _dismissed_count(lib) == 6
    ia, ib = lib.item_of(a), lib.item_of(b)
    assert duplicates.undismiss_pair(lib.conn, ib, ia) == 1  # either order
    assert _dismissed_count(lib) == 5
    [cluster] = duplicates.find_clusters(lib.conn)
    assert sorted(cluster.file_ids) == sorted([a, b])
    with pytest.raises(DuplicateError) as err:
        duplicates.undismiss_pair(lib.conn, ia, ib)  # already taken back
    assert err.value.status == 409
    with pytest.raises(DuplicateError):
        duplicates.undismiss_pair(lib.conn, ia, ia)


def test_undismiss_pair_without_a_file_changes_nothing(lib: Library) -> None:
    a, b = _pair(lib)
    ia, ib = lib.item_of(a), lib.item_of(b)
    duplicates.dismiss_group(lib.conn, [a, b])
    with lib.conn:
        lib.conn.execute("DELETE FROM files WHERE id = ?", (b,))  # item b keeps no file
    with pytest.raises(DuplicateError) as err:
        duplicates.undismiss_pair(lib.conn, ia, ib)
    assert err.value.status == 409 and _dismissed_count(lib) == 1


def test_page_lists_dismissed_pairs_escaped_with_a_button(web_client) -> None:
    client, lib = web_client
    a = lib.add("a.pdf", title="<script>alert(1)</script> Kagome spins in frustrated lattices",
                doi="10.1000/xyz")
    b = lib.add("b.pdf", doi="10.1000/xyz")
    page = client.get("/duplicates").text
    assert "No dismissed pairs." in page
    duplicates.dismiss_group(lib.conn, [a, b])
    page = client.get("/duplicates").text
    assert "<script>alert(1)" not in page and "&lt;script&gt;alert(1)" in page
    assert 'action="/duplicates/undismiss"' in page
    ia, ib = sorted((lib.item_of(a), lib.item_of(b)))
    assert f'name="item_a" value="{ia}"' in page and f'name="item_b" value="{ib}"' in page
    assert "Papers/a.pdf" in page and "No duplicates found" in page


def test_undismiss_brings_the_group_back_in_the_ui(web_client) -> None:
    client, lib = web_client
    a, b = _pair(lib)
    cid = lib.cluster_of(a).cid
    assert client.post("/duplicates/dismiss", data={"dismiss": cid},
                       headers=GOOD).status_code == 200
    ia, ib = lib.item_of(a), lib.item_of(b)
    resp = client.post("/duplicates/undismiss", data={"item_a": ia, "item_b": ib},
                       headers=GOOD)
    assert resp.status_code == 200 and "No longer marked as not duplicates" in resp.text
    assert _dismissed_count(lib) == 0
    assert f'id="c-{cid}"' in resp.text and "No dismissed pairs." in resp.text
    assert lib.disk() == {"Papers/a.pdf", "Papers/b.pdf"}  # no file touched
    assert lib.rels() == {"Papers/a.pdf", "Papers/b.pdf"}


def test_undismiss_errors(web_client) -> None:
    client, lib = web_client
    a, b = _pair(lib)
    duplicates.dismiss_group(lib.conn, [a, b])
    ia, ib = lib.item_of(a), lib.item_of(b)
    for data in ({}, {"item_a": ia}, {"item_a": "x", "item_b": ib}):
        assert client.post("/duplicates/undismiss", data=data, headers=GOOD).status_code == 400
    resp = client.post("/duplicates/undismiss", data={"item_a": ia, "item_b": 999},
                       headers=GOOD)
    assert resp.status_code == 409
    assert _dismissed_count(lib) == 1


def test_no_button_for_a_pair_whose_item_has_no_file(web_client) -> None:
    client, lib = web_client
    a, b = _pair(lib)
    ia, ib = lib.item_of(a), lib.item_of(b)
    duplicates.dismiss_group(lib.conn, [a, b])
    with lib.conn:
        lib.conn.execute("DELETE FROM files WHERE id = ?", (b,))
    page = client.get("/duplicates").text
    assert "no file in the library" in page
    assert 'action="/duplicates/undismiss"' not in page
    resp = client.post("/duplicates/undismiss",
                       data={"item_a": ia, "item_b": ib}, headers=GOOD)
    assert resp.status_code == 409 and _dismissed_count(lib) == 1


@pytest.mark.parametrize("headers", [{}, {"Origin": "http://attacker.example"},
                                     {"Origin": BASE + "/"},
                                     {"Origin": BASE, "Sec-Fetch-Site": "cross-site"}])
def test_undismiss_needs_same_origin(web_client, headers) -> None:
    client, lib = web_client
    a, b = _pair(lib)
    duplicates.dismiss_group(lib.conn, [a, b])
    resp = client.post("/duplicates/undismiss",
                       data={"item_a": lib.item_of(a), "item_b": lib.item_of(b)},
                       headers=headers)
    assert resp.status_code == 403
    assert _dismissed_count(lib) == 1


def test_undismiss_needs_root(lib: Library) -> None:
    client = TestClient(create_app(lib.db_path), base_url=BASE)
    assert client.post("/duplicates/undismiss", data={"item_a": 1, "item_b": 2},
                       headers=GOOD).status_code == 503
