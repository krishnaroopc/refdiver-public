"""The background scan runner (``refdiver.scanjob.ScanManager``).

Temp dirs and temp DBs only; fake runner / fake lookup, no network.
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

import pytest

from refdiver import db
from refdiver.pipeline import PipelineResult
from refdiver.scanjob import DONE, FAILED, IDLE, RUNNING, ScanManager
from tests.pdfmaker import write_pdf

TIMEOUT = 10.0
MAILTO = "tester@example.org"


@pytest.fixture
def paths(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "OneDrive"
    root.mkdir()
    return tmp_path / "lib.sqlite", root


def make_manager(paths: tuple[Path, Path], runner, client_factory=None) -> ScanManager:
    db_path, root = paths
    return ScanManager(
        db_path,
        root,
        MAILTO,
        runner=runner,
        client_factory=client_factory or (lambda conn, mailto: object()),
    )


def sample_result() -> PipelineResult:
    return PipelineResult(
        matched=["a.pdf", "b.pdf"],
        needs_review=["c.pdf"],
        already_done=4,
        errors=[("d.pdf", "boom")],
    )


class BlockingRunner:
    """A runner that waits for ``release`` and records how it was called."""

    def __init__(self, result: PipelineResult | None = None) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()
        self.calls: list[tuple[tuple, dict]] = []
        self.result = result if result is not None else sample_result()

    def __call__(self, *args: Any, **kwargs: Any) -> PipelineResult:
        self.calls.append((args, kwargs))
        self.entered.set()
        assert self.release.wait(TIMEOUT)
        return self.result


def test_idle_before_any_scan(paths) -> None:
    manager = make_manager(paths, BlockingRunner())
    status = manager.status()
    assert status["state"] == IDLE and not manager.is_running()
    assert status["folders"] == [] and status["result"] is None and status["error"] is None


def test_running_then_done_keeps_counts_and_summary(paths) -> None:
    runner = BlockingRunner()
    manager = make_manager(paths, runner)

    assert manager.start(["Papers/a", "Papers/b"]) == "started"
    assert runner.entered.wait(TIMEOUT)
    running = manager.status()
    assert running["state"] == RUNNING and manager.is_running()
    assert running["folders"] == ["Papers/a", "Papers/b"]
    assert running["started"] and running["finished"] is None and running["result"] is None

    runner.release.set()
    assert manager.wait(TIMEOUT)
    done = manager.status()
    assert done["state"] == DONE and not manager.is_running()
    assert done["finished"] and done["error"] is None and done["current_file"] is None
    result = done["result"]
    assert (result["matched"], result["needs_review"], result["already_done"]) == (2, 1, 4)
    assert (result["lookup_failed"], result["cloud_only_unprocessed"], result["errors"]) == (0, 0, 1)
    assert "matched:        2" in result["summary"] and "d.pdf: boom" in result["summary"]
    assert result["error_list"] == [["d.pdf", "boom"]]
    # the last result stays until the next scan
    assert manager.status() == done


def test_second_start_while_running_is_busy_and_starts_no_thread(paths) -> None:
    runner = BlockingRunner()
    manager = make_manager(paths, runner)
    assert manager.start(["x"]) == "started"
    assert runner.entered.wait(TIMEOUT)
    before = [t for t in threading.enumerate() if t.name == "refdiver-scan"]

    assert manager.start(["y"]) == "busy"
    assert manager.start(["x"]) == "busy"

    assert [t for t in threading.enumerate() if t.name == "refdiver-scan"] == before
    assert len(runner.calls) == 1
    assert manager.status()["folders"] == ["x"]  # the running scan is untouched
    runner.release.set()
    assert manager.wait(TIMEOUT)
    assert len(runner.calls) == 1


def test_exception_in_runner_is_recorded_and_a_later_start_works(paths) -> None:
    outcomes: list[Any] = [RuntimeError("disk on fire"), sample_result()]

    def runner(*args: Any, **kwargs: Any) -> PipelineResult:
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    manager = make_manager(paths, runner)
    assert manager.start(["x"]) == "started"
    assert manager.wait(TIMEOUT)
    failed = manager.status()
    assert failed["state"] == FAILED and not manager.is_running()
    assert "RuntimeError" in failed["error"] and "disk on fire" in failed["error"]
    assert failed["result"] is None and failed["finished"]

    assert manager.start(["x"]) == "started"
    assert manager.wait(TIMEOUT)
    ok = manager.status()
    assert ok["state"] == DONE and ok["error"] is None and ok["result"]["matched"] == 2


def test_failures_before_the_runner_are_recorded(paths) -> None:
    def bad_factory(conn, mailto):
        raise ValueError("no client")

    runner = BlockingRunner()
    manager = make_manager(paths, runner, bad_factory)
    assert manager.start(["x"]) == "started"
    assert manager.wait(TIMEOUT)
    status = manager.status()
    assert status["state"] == FAILED and "no client" in status["error"]
    assert runner.calls == []


def test_runner_gets_exact_folders_hydrate_false_and_its_own_connection(paths) -> None:
    db_path, root = paths
    seen: dict[str, Any] = {}
    made: list[Any] = []

    class Client:
        closed = False

        def close(self) -> None:
            self.closed = True

    def factory(conn, mailto):
        seen["factory_conn"] = conn
        seen["mailto"] = mailto
        client = Client()
        made.append(client)
        return client

    def runner(conn, root_arg, folders, client, *, hydrate, on_file):
        seen.update(
            conn=conn, root=root_arg, folders=folders, client=client, hydrate=hydrate,
            on_file=on_file, thread=threading.current_thread().name,
            usable=conn.execute("SELECT COUNT(*) FROM items").fetchone()[0],
            fk=conn.execute("PRAGMA foreign_keys").fetchone()[0],
            busy=conn.execute("PRAGMA busy_timeout").fetchone()[0],
            journal=conn.execute("PRAGMA journal_mode").fetchone()[0],
        )
        return PipelineResult()

    manager = ScanManager(db_path, root, MAILTO, runner=runner, client_factory=factory)
    folders = ["Papers/Alpha", ".", "Beta"]
    assert manager.start(folders) == "started"
    assert manager.wait(TIMEOUT)

    assert manager.status()["state"] == DONE
    assert seen["folders"] == ["Papers/Alpha", ".", "Beta"]
    assert seen["hydrate"] is False and callable(seen["on_file"])
    assert Path(seen["root"]) == root and seen["mailto"] == MAILTO
    assert seen["client"] is made[0] and seen["factory_conn"] is seen["conn"]
    assert seen["thread"] == "refdiver-scan"
    assert (seen["usable"], seen["fk"], seen["busy"]) == (0, 1, db.BUSY_TIMEOUT_MS)
    assert seen["journal"].lower() == "wal"
    # resources are released after the run: the connection is closed, the client closed
    assert made[0].closed
    with pytest.raises(Exception):
        seen["conn"].execute("SELECT 1")


def test_start_copies_the_folder_list_and_validates_it(paths) -> None:
    runner = BlockingRunner()
    manager = make_manager(paths, runner)
    folders = ["a", "b"]
    assert manager.start(folders) == "started"
    folders.append("c")  # a later change by the caller must not leak into the scan
    assert runner.entered.wait(TIMEOUT)
    assert runner.calls[0][0][2] == ["a", "b"]
    runner.release.set()
    assert manager.wait(TIMEOUT)
    with pytest.raises(ValueError):
        manager.start([])
    assert manager.status()["state"] == DONE  # the refused call changed nothing
    with pytest.raises(ValueError):
        ScanManager(":memory:", paths[1], MAILTO)


def test_on_file_updates_current_file_and_count(paths) -> None:
    step = threading.Event()
    reported = threading.Event()

    def runner(conn, root, folders, client, *, hydrate, on_file):
        on_file("Papers/one.pdf")
        on_file("Papers/two.pdf")
        reported.set()
        assert step.wait(TIMEOUT)
        on_file("Papers/three.pdf")
        return PipelineResult()

    manager = make_manager(paths, runner)
    assert manager.status()["files_processed"] == 0
    manager.start(["Papers"])
    assert reported.wait(TIMEOUT)
    mid = manager.status()
    assert (mid["current_file"], mid["files_processed"]) == ("Papers/two.pdf", 2)
    step.set()
    assert manager.wait(TIMEOUT)
    end = manager.status()
    assert end["state"] == DONE and end["files_processed"] == 3 and end["current_file"] is None

    manager.start(["Papers"])  # a new scan starts its count again
    assert manager.wait(TIMEOUT)
    assert manager.status()["files_processed"] == 3


def test_status_returns_a_copy(paths) -> None:
    manager = make_manager(paths, lambda *a, **k: sample_result())
    manager.start(["x"])
    assert manager.wait(TIMEOUT)
    status = manager.status()
    status["state"] = "tampered"
    status["folders"].append("evil")
    status["result"]["matched"] = 99
    status["result"]["error_list"].append(["p", "m"])
    fresh = manager.status()
    assert fresh["state"] == DONE and fresh["folders"] == ["x"]
    assert fresh["result"]["matched"] == 2 and len(fresh["result"]["error_list"]) == 1


def test_concurrent_status_polling_raises_nothing(paths) -> None:
    def runner(conn, root, folders, client, *, hydrate, on_file):
        for i in range(2000):
            on_file(f"Papers/{i}.pdf")
        return sample_result()

    manager = make_manager(paths, runner)
    problems: list[BaseException] = []
    stop = threading.Event()

    def poll() -> None:
        try:
            while not stop.is_set():
                status = manager.status()
                assert status["state"] in (IDLE, RUNNING, DONE, FAILED)
                assert 0 <= status["files_processed"] <= 2000
                manager.is_running()
        except BaseException as exc:
            problems.append(exc)

    pollers = [threading.Thread(target=poll) for _ in range(4)]
    for p in pollers:
        p.start()
    try:
        for _ in range(5):
            assert manager.start(["x"]) in ("started", "busy")
            assert manager.wait(TIMEOUT)
    finally:
        stop.set()
        for p in pollers:
            p.join(TIMEOUT)
    assert problems == []
    assert manager.status()["state"] == DONE


# --- integration: the real run_pipeline on a temp tree, fake lookup, no network ----


DOI = "10.1000/scanjob.a"
TITLE = "A Background Scanned Paper"
META = {
    "title": TITLE,
    "authors": [{"family": "Zed", "given": "Zoe"}],
    "year": 2021,
    "journal": "Journal of Tests",
    "volume": "1",
    "issue": "1",
    "pages": "1-2",
    "doi": DOI,
    "abstract": None,
    "url": None,
    "type": "journal-article",
}


class FakeLookup:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.thread_names: set[str] = set()

    def lookup_doi(self, doi: str) -> dict[str, Any] | None:
        self.calls.append(doi)
        self.thread_names.add(threading.current_thread().name)
        return META if doi == DOI else None


def make_pdf(path: Path, lines: list[str]) -> None:
    write_pdf(path, [lines])


def test_integration_real_pipeline_stores_an_item(paths) -> None:
    db_path, root = paths
    make_pdf(root / "Papers" / "a.pdf", [TITLE, f"doi:{DOI}", "Body text"])
    make_pdf(root / "Other" / "b.pdf", ["Nothing to see"])  # outside the scanned folder
    before = (root / "Papers" / "a.pdf").read_bytes()
    lookup = FakeLookup()
    manager = ScanManager(db_path, root, MAILTO, client_factory=lambda conn, mailto: lookup)

    assert manager.start(["Papers"]) == "started"
    assert manager.wait(30)
    status = manager.status()
    assert status["state"] == DONE, status
    assert status["result"]["matched"] == 1 and status["result"]["errors"] == 0
    assert status["files_processed"] == 1 and "matched:        1" in status["result"]["summary"]
    assert lookup.calls == [DOI] and lookup.thread_names == {"refdiver-scan"}

    conn = db.open_db(db_path)  # the server's side: another connection reads the result
    try:
        rows = conn.execute(
            "SELECT f.rel_path, i.title, i.status, i.doi FROM files f JOIN items i ON i.id = f.item_id"
        ).fetchall()
        assert [tuple(r) for r in rows] == [("Papers/a.pdf", TITLE, "matched", DOI)]
        assert conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 1  # Other/ not scanned
    finally:
        conn.close()
    assert (root / "Papers" / "a.pdf").read_bytes() == before

    # a rescan of the same folder is a no-op that reads nothing
    assert manager.start(["Papers"]) == "started"
    assert manager.wait(30)
    again = manager.status()
    assert again["state"] == DONE and again["result"]["matched"] == 0
    assert again["result"]["already_done"] == 1 and lookup.calls == [DOI]


def test_integration_scan_runs_while_another_connection_writes(paths) -> None:
    """The server's own connection can write while the scan thread works (WAL + busy timeout)."""
    db_path, root = paths
    for i in range(5):
        make_pdf(root / f"p{i}.pdf", [f"Paper {i}", "no identifier"])
    server = db.open_db(db_path)
    manager = ScanManager(db_path, root, MAILTO, client_factory=lambda conn, mailto: FakeLookup())
    try:
        assert manager.start(["."]) == "started"
        for i in range(30):
            with server:
                server.execute(
                    "INSERT INTO api_cache(source, key, http_status, response) VALUES (?,?,?,?)",
                    ("test", f"k{i}", 200, "{}"),
                )
            server.execute("SELECT COUNT(*) FROM files").fetchone()
        assert manager.wait(30)
    finally:
        server.close()
    status = manager.status()
    assert status["state"] == DONE, status
    assert status["result"]["needs_review"] == 5 and status["result"]["errors"] == 0
