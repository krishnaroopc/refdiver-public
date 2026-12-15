"""Tests for refdiver.watcher: temp dirs, fake observers, fake clock, no network."""

from __future__ import annotations

import builtins
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from watchdog.events import (
    DirCreatedEvent,
    DirModifiedEvent,
    DirMovedEvent,
    FileClosedEvent,
    FileCreatedEvent,
    FileDeletedEvent,
    FileModifiedEvent,
    FileMovedEvent,
)

from refdiver import __main__ as cli
from refdiver import db, pipeline, scan, watcher
from refdiver.crossref import CrossrefError
from refdiver.watcher import ChangeCollector, ScanTarget, Watcher, is_watched_pdf
from tests.pdfmaker import write_pdf

DOI_A = "10.1000/watch.a"
TITLE_A = "A Watched Paper"
META_A: dict[str, Any] = {
    "title": TITLE_A,
    "authors": [{"family": "Zed", "given": "Zoe"}],
    "year": 2021,
    "journal": "Journal of Tests",
    "doi": DOI_A,
    "type": "journal-article",
}


def make_pdf(path: Path, lines: list[str]) -> Path:
    return write_pdf(path, [lines])


class FakeLookup:
    def __init__(self, known: dict[str, dict[str, Any]], failing: bool = False) -> None:
        self.known = known
        self.failing = failing
        self.calls: list[str] = []

    def lookup_doi(self, doi: str) -> dict[str, Any] | None:
        self.calls.append(doi)
        if self.failing:
            raise CrossrefError("simulated outage")
        return self.known.get(doi)


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeObserver:
    """Records schedule/start/stop; events are injected through the handler."""

    def __init__(self) -> None:
        self.scheduled: list[tuple[Any, str, bool]] = []
        self.started = False
        self.stopped = False
        self.fail_for: set[str] = set()

    def schedule(self, handler, path: str, *, recursive: bool = False) -> None:
        if path in self.fail_for:
            raise FileNotFoundError(path)
        self.scheduled.append((handler, path, recursive))

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.stopped = True

    def join(self, timeout: float | None = None) -> None:
        pass


class ExtractSpy:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.names: list[str] = []
        real = pipeline.extract_pdf

        def spy(path):
            self.names.append(Path(path).name)
            return real(path)

        monkeypatch.setattr(pipeline, "extract_pdf", spy)


class OpenGuard:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, forbidden: set[str]) -> None:
        self.forbidden = forbidden
        real_open, real_os_open = builtins.open, os.open

        def check(file) -> None:
            if not isinstance(file, int) and os.path.basename(os.fspath(file)) in forbidden:
                raise AssertionError(f"file was opened: {file}")

        def guarded_open(file, *args, **kwargs):
            check(file)
            return real_open(file, *args, **kwargs)

        def guarded_os_open(path, *args, **kwargs):
            check(path)
            return real_os_open(path, *args, **kwargs)

        monkeypatch.setattr(builtins, "open", guarded_open)
        monkeypatch.setattr(os, "open", guarded_os_open)


def mark_cloud_only(monkeypatch, path: Path) -> None:
    """Report RECALL_ON_DATA_ACCESS for the file with this (size, mtime_ns)."""
    st = path.stat()
    key = (st.st_size, st.st_mtime_ns)
    real = scan.file_attributes
    monkeypatch.setattr(
        scan,
        "file_attributes",
        lambda s: real(s) | (0x400000 if (s.st_size, s.st_mtime_ns) == key else 0),
    )


@pytest.fixture
def conn():
    connection = db.open_db(":memory:")
    yield connection
    connection.close()


@pytest.fixture
def root(tmp_path: Path) -> Path:
    path = tmp_path / "OneDrive"
    (path / "Papers" / "Sub").mkdir(parents=True)
    return path


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


def make_watcher(conn, root, clock, lookup=None, observer=None, **kwargs) -> Watcher:
    return Watcher(
        conn,
        root,
        ["Papers"],
        lookup if lookup is not None else FakeLookup({DOI_A: META_A}),
        debounce=2.0,
        observer_factory=lambda: observer if observer is not None else FakeObserver(),
        clock=clock,
        **kwargs,
    )


def n_items(conn) -> int:
    return conn.execute("SELECT count(*) FROM items").fetchone()[0]


def n_files(conn) -> int:
    return conn.execute("SELECT count(*) FROM files").fetchone()[0]


# --- file name filter -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("paper.pdf", True),
        ("Paper.PDF", True),
        (r"C:\x\y\paper.pdf", True),
        ("paper.pdf.tmp", False),
        ("paper.pdf~RF1a2b3c.TMP", False),
        ("paper.crdownload", False),
        ("paper.pdf.part", False),
        ("~$paper.pdf", False),
        ("~WRL0001.pdf", False),
        (".hidden.pdf", False),
        ("notes.txt", False),
        ("pdf", False),
        ("", False),
    ],
)
def test_is_watched_pdf(name: str, expected: bool) -> None:
    assert is_watched_pdf(name) is expected


# --- collector: debounce ---------------------------------------------------------------


def test_collector_waits_for_quiet_period(root, clock) -> None:
    col = ChangeCollector(root, debounce=2.0, clock=clock)
    col.note(root / "Papers" / "a.pdf", is_directory=False)
    assert col.pop_ready() == []
    clock.advance(1.9)
    assert col.pop_ready() == []
    clock.advance(0.2)
    assert col.pop_ready() == [ScanTarget("Papers", False)]
    assert col.pop_ready() == []  # popped once


def test_collector_burst_coalesces_into_one_target(root, clock) -> None:
    col = ChangeCollector(root, debounce=2.0, clock=clock)
    for i in range(50):
        col.note(root / "Papers" / f"p{i}.pdf", is_directory=False)
        clock.advance(0.5)  # events keep arriving inside the debounce window
        assert col.pop_ready() == []
    assert col.pending() == ["Papers"]
    clock.advance(2.0)
    assert col.pop_ready() == [ScanTarget("Papers", False)]


def test_collector_max_wait_prevents_starvation(root, clock) -> None:
    col = ChangeCollector(root, debounce=2.0, max_wait=10.0, clock=clock)
    ready: list[ScanTarget] = []
    for _ in range(40):  # an event every second, never quiet for 2 s
        col.note(root / "Papers" / "a.pdf", is_directory=False)
        clock.advance(1.0)
        ready += col.pop_ready()
    assert ready, "a continuously busy folder must still be scanned"
    assert ready[0] == ScanTarget("Papers", False)


def test_collector_dir_event_is_recursive_and_covers_children(root, clock) -> None:
    col = ChangeCollector(root, debounce=1.0, clock=clock)
    col.note(root / "Papers" / "Sub" / "a.pdf", is_directory=False)
    col.note(root / "Papers" / "b.pdf", is_directory=False)
    col.note(root / "Papers", is_directory=True)
    col.note(root / "Other" / "c.pdf", is_directory=False)
    clock.advance(1.5)
    assert col.pop_ready() == [ScanTarget("Other", False), ScanTarget("Papers", True)]


def test_collector_root_level_event_and_recursive_root(root, clock) -> None:
    col = ChangeCollector(root, debounce=1.0, clock=clock)
    col.note(root / "x.pdf", is_directory=False)
    clock.advance(2)
    assert col.pop_ready() == [ScanTarget("", False)]
    col.note(root, is_directory=True)
    col.note(root / "Papers" / "a.pdf", is_directory=False)
    clock.advance(2)
    assert col.pop_ready() == [ScanTarget("", True)]


def test_collector_ignores_paths_outside_the_root(root, clock, tmp_path) -> None:
    col = ChangeCollector(root, debounce=1.0, clock=clock)
    assert col.note(tmp_path / "elsewhere" / "a.pdf", is_directory=False) is False
    assert col.pending() == []


def test_collector_retry_does_not_postpone_a_pending_folder(root, clock) -> None:
    col = ChangeCollector(root, debounce=1.0, clock=clock)
    col.note(root / "Papers" / "a.pdf", is_directory=False)
    col.schedule_retry("Papers", 300.0)
    clock.advance(1.5)
    assert col.pop_ready() == [ScanTarget("Papers", False)]
    col.schedule_retry("Papers", 300.0)
    clock.advance(299)
    assert col.pop_ready() == []
    clock.advance(2)
    assert col.pop_ready() == [ScanTarget("Papers", False)]


# --- handler: event filtering (event injection) ------------------------------------------


def _handler(root, clock):
    col = ChangeCollector(root, debounce=1.0, clock=clock)
    return col, watcher.PdfEventHandler(col)


def test_handler_accepts_pdf_events_and_uses_the_destination_of_moves(root, clock) -> None:
    col, h = _handler(root, clock)
    h.dispatch(FileCreatedEvent(str(root / "Papers" / "a.pdf")))
    assert col.pending() == ["Papers"]
    clock.advance(2)
    col.pop_ready()

    h.dispatch(FileMovedEvent(str(root / "Papers" / "a.pdf"), str(root / "Papers" / "Sub" / "a.pdf")))
    assert col.pending() == ["Papers/Sub"]
    clock.advance(2)
    col.pop_ready()

    h.dispatch(FileModifiedEvent(str(root / "Papers" / "a.pdf")))
    h.dispatch(FileClosedEvent(str(root / "Papers" / "b.pdf")))
    assert col.pending() == ["Papers"]


def test_handler_ignores_non_pdfs_temp_files_deletes_and_dir_modifications(root, clock) -> None:
    col, h = _handler(root, clock)
    for name in ("a.txt", "a.pdf.tmp", "~$a.pdf", ".a.pdf", "a.crdownload", "a.pdf~RF12.TMP"):
        h.dispatch(FileCreatedEvent(str(root / "Papers" / name)))
    h.dispatch(FileDeletedEvent(str(root / "Papers" / "gone.pdf")))
    h.dispatch(DirModifiedEvent(str(root / "Papers")))
    h.dispatch(FileMovedEvent(str(root / "Papers" / "a.pdf"), str(root / "Papers" / "a.pdf.bak")))
    assert col.pending() == []


def test_handler_partial_download_renamed_to_pdf_counts(root, clock) -> None:
    col, h = _handler(root, clock)
    h.dispatch(FileCreatedEvent(str(root / "Papers" / "a.pdf.tmp")))
    assert col.pending() == []
    h.dispatch(FileMovedEvent(str(root / "Papers" / "a.pdf.tmp"), str(root / "Papers" / "a.pdf")))
    assert col.pending() == ["Papers"]


def test_handler_directory_created_or_moved_is_recursive(root, clock) -> None:
    col, h = _handler(root, clock)
    h.dispatch(DirCreatedEvent(str(root / "Papers" / "New")))
    h.dispatch(DirMovedEvent(str(root / "Papers" / "Sub"), str(root / "Papers" / "Renamed")))
    clock.advance(2)
    assert col.pop_ready() == [ScanTarget("Papers/New", True), ScanTarget("Papers/Renamed", True)]


def test_handler_never_raises(root, clock, caplog) -> None:
    col, h = _handler(root, clock)

    def boom(*a, **k):
        raise RuntimeError("boom")

    col.note = boom  # type: ignore[method-assign]
    h.dispatch(FileCreatedEvent(str(root / "Papers" / "a.pdf")))  # must not raise
    assert "could not be handled" in caplog.text


# --- watcher with a fake observer ---------------------------------------------------------


def test_start_observer_schedules_each_watched_folder_recursively(conn, root, clock) -> None:
    obs = FakeObserver()
    w = Watcher(conn, root, ["Papers", "Sub2"], FakeLookup({}), observer_factory=lambda: obs, clock=clock)
    (root / "Sub2").mkdir()
    w.start_observer()
    assert obs.started
    assert [(Path(p), rec) for _, p, rec in obs.scheduled] == [
        (root / "Papers", True),
        (root / "Sub2", True),
    ]
    assert all(h is w.handler for h, _, _ in obs.scheduled)
    w.stop_observer()
    assert obs.stopped
    w.stop_observer()  # idempotent


def test_unwatchable_folder_is_recorded_and_others_still_watched(conn, root, clock) -> None:
    obs = FakeObserver()
    obs.fail_for = {str(root / "Missing")}
    w = Watcher(conn, root, ["Missing", "Papers"], FakeLookup({}), observer_factory=lambda: obs, clock=clock)
    w.start_observer()
    assert [Path(p) for _, p, _ in obs.scheduled] == [root / "Papers"]
    assert [f for f, _ in w.watch_errors] == ["Missing"]
    assert obs.started


def test_startup_rescan_adds_existing_files_and_skips_known_ones(
    conn, root, clock, monkeypatch
) -> None:
    make_pdf(root / "Papers" / "a.pdf", [TITLE_A, f"doi:{DOI_A}"])
    make_pdf(root / "Papers" / "Sub" / "b.pdf", ["No identifier here."])
    lookup = FakeLookup({DOI_A: META_A})
    w = make_watcher(conn, root, clock, lookup)

    first = w.startup_rescan()
    assert sorted(first.matched + first.needs_review) == ["Papers/Sub/b.pdf", "Papers/a.pdf"]
    assert n_items(conn) == 2

    # A second start with nothing changed neither opens nor looks up anything.
    spy = ExtractSpy(monkeypatch)
    monkeypatch.setattr(scan, "hash_file", lambda p: pytest.fail(f"hashed {p}"))
    again = w.startup_rescan()
    assert again.already_done == 2 and again.matched == []
    assert spy.names == [] and lookup.calls == [DOI_A]
    assert n_items(conn) == 2


def test_startup_rescan_picks_up_files_added_while_not_watching(conn, root, clock) -> None:
    w = make_watcher(conn, root, clock)
    w.startup_rescan()
    make_pdf(root / "Papers" / "late.pdf", [TITLE_A, f"doi:{DOI_A}"])
    result = w.startup_rescan()
    assert result.matched == ["Papers/late.pdf"]


def test_new_pdf_event_is_processed_only_after_the_debounce(conn, root, clock) -> None:
    w = make_watcher(conn, root, clock)
    w.startup_rescan()
    make_pdf(root / "Papers" / "new.pdf", [TITLE_A, f"doi:{DOI_A}"])
    w.handler.dispatch(FileCreatedEvent(str(root / "Papers" / "new.pdf")))

    assert w.process_pending() == []
    assert n_items(conn) == 0
    clock.advance(2.5)
    done = w.process_pending()

    assert [t for t, _ in done] == [ScanTarget("Papers", False)]
    assert done[0][1].matched == ["Papers/new.pdf"]
    assert n_items(conn) == 1


def test_burst_of_events_causes_a_single_rescan(conn, root, clock, monkeypatch) -> None:
    w = make_watcher(conn, root, clock)
    w.startup_rescan()
    calls: list[tuple[list[str], bool]] = []
    real = watcher.run_pipeline

    def spy(c, r, folders, lookup, **kw):
        calls.append((list(folders), kw["recursive"]))
        return real(c, r, folders, lookup, **kw)

    monkeypatch.setattr(watcher, "run_pipeline", spy)
    for i in range(30):
        make_pdf(root / "Papers" / f"burst{i}.pdf", [f"No identifier {i}."])
        w.handler.dispatch(FileCreatedEvent(str(root / "Papers" / f"burst{i}.pdf")))
        w.handler.dispatch(FileModifiedEvent(str(root / "Papers" / f"burst{i}.pdf")))
        clock.advance(0.1)
        assert w.process_pending() == []
    clock.advance(2.5)
    done = w.process_pending()

    assert calls == [(["Papers"], False)]
    assert len(done[0][1].needs_review) == 30
    assert n_items(conn) == 30


def test_ignored_files_never_cause_a_rescan(conn, root, clock, monkeypatch) -> None:
    w = make_watcher(conn, root, clock)
    spy = ExtractSpy(monkeypatch)
    for name in ("x.pdf.tmp", "~$x.pdf", "x.crdownload"):
        (root / "Papers" / name).write_bytes(b"partial")
        w.handler.dispatch(FileCreatedEvent(str(root / "Papers" / name)))
    clock.advance(10)
    assert w.process_pending() == []
    assert spy.names == [] and n_files(conn) == 0


def test_folder_that_vanished_is_skipped_quietly(conn, root, clock) -> None:
    w = make_watcher(conn, root, clock)
    w.handler.dispatch(DirCreatedEvent(str(root / "Papers" / "Temp")))
    clock.advance(3)
    assert w.process_pending() == []  # no such dir: nothing to do, no error


# --- cloud-only: recorded, never read --------------------------------------------------------


def test_cloud_only_new_file_is_recorded_but_not_read(conn, root, clock, monkeypatch) -> None:
    path = make_pdf(root / "Papers" / "cloud.pdf", [TITLE_A, f"doi:{DOI_A}"])
    mark_cloud_only(monkeypatch, path)
    guard = OpenGuard(monkeypatch, {"cloud.pdf"})
    spy = ExtractSpy(monkeypatch)
    lookup = FakeLookup({DOI_A: META_A})
    w = make_watcher(conn, root, clock, lookup)
    w.start_observer()

    w.startup_rescan()
    w.handler.dispatch(FileCreatedEvent(str(path)))
    w.handler.dispatch(FileModifiedEvent(str(path)))
    clock.advance(3)
    done = w.process_pending()

    assert guard.forbidden == {"cloud.pdf"}  # (any open would have raised)
    assert spy.names == [] and lookup.calls == []
    assert done[0][1].cloud_only_unprocessed == ["Papers/cloud.pdf"]
    row = db.get_file_by_path(conn, "Papers/cloud.pdf")
    assert row is not None and row["cloud_only"] == 1 and row["content_hash"] is None
    assert row["item_id"] is None and n_items(conn) == 0


def test_cloud_only_flag_is_rechecked_right_before_extraction(conn, root, monkeypatch) -> None:
    """A file local at scan time that the user freed afterwards must not be read."""
    path = make_pdf(root / "Papers" / "late.pdf", [TITLE_A, f"doi:{DOI_A}"])
    scan.scan_folder(conn, root, "Papers")
    assert db.get_file_by_path(conn, "Papers/late.pdf")["cloud_only"] == 0
    mark_cloud_only(monkeypatch, path)  # freed after the scan
    guard = OpenGuard(monkeypatch, {"late.pdf"})
    spy = ExtractSpy(monkeypatch)

    result = pipeline.process_scanned_files(conn, root, ["Papers/late.pdf"], FakeLookup({}))

    assert guard.forbidden and spy.names == []
    assert result.cloud_only_unprocessed == ["Papers/late.pdf"]
    assert db.get_file_by_path(conn, "Papers/late.pdf")["cloud_only"] == 1  # flag refreshed


def test_recheck_lets_a_file_that_became_local_be_processed(conn, root, monkeypatch) -> None:
    path = make_pdf(root / "Papers" / "now_local.pdf", [TITLE_A, f"doi:{DOI_A}"])
    with monkeypatch.context() as m:
        mark_cloud_only(m, path)
        scan.scan_folder(conn, root, "Papers")
    assert db.get_file_by_path(conn, "Papers/now_local.pdf")["cloud_only"] == 1

    result = pipeline.process_scanned_files(
        conn, root, ["Papers/now_local.pdf"], FakeLookup({DOI_A: META_A})
    )

    assert result.matched == ["Papers/now_local.pdf"]
    assert db.get_file_by_path(conn, "Papers/now_local.pdf")["cloud_only"] == 0


# --- moved or renamed outside the app ------------------------------------------------------------


def test_file_moved_outside_the_app_creates_no_new_item_and_is_not_read(
    conn, root, clock, monkeypatch
) -> None:
    make_pdf(root / "Papers" / "a.pdf", [TITLE_A, f"doi:{DOI_A}"])
    lookup = FakeLookup({DOI_A: META_A})
    w = make_watcher(conn, root, clock, lookup)
    w.startup_rescan()
    old = db.get_file_by_path(conn, "Papers/a.pdf")
    assert old["item_id"] is not None and n_items(conn) == 1

    spy = ExtractSpy(monkeypatch)
    monkeypatch.setattr(scan, "hash_file", lambda p: pytest.fail(f"hashed {p}"))
    os.rename(root / "Papers" / "a.pdf", root / "Papers" / "Sub" / "a.pdf")
    w.handler.dispatch(
        FileMovedEvent(str(root / "Papers" / "a.pdf"), str(root / "Papers" / "Sub" / "a.pdf"))
    )
    clock.advance(3)
    done = w.process_pending()

    assert done[0][0] == ScanTarget("Papers/Sub", False)
    assert spy.names == [] and lookup.calls == [DOI_A]  # no re-extract, no new lookup
    assert n_items(conn) == 1 and n_files(conn) == 1
    moved = db.get_file_by_path(conn, "Papers/Sub/a.pdf")
    assert moved["id"] == old["id"] and moved["item_id"] == old["item_id"]
    assert done[0][1].scans[0].moved == [("Papers/a.pdf", "Papers/Sub/a.pdf")]


def test_cloud_only_file_moved_outside_the_app_is_not_hydrated(
    conn, root, clock, monkeypatch
) -> None:
    path = make_pdf(root / "Papers" / "c.pdf", [TITLE_A, f"doi:{DOI_A}"])
    mark_cloud_only(monkeypatch, path)
    guard = OpenGuard(monkeypatch, {"c.pdf"})
    w = make_watcher(conn, root, clock)
    w.startup_rescan()
    before = db.get_file_by_path(conn, "Papers/c.pdf")

    os.rename(root / "Papers" / "c.pdf", root / "Papers" / "Sub" / "c.pdf")
    w.handler.dispatch(DirMovedEvent(str(root / "Papers" / "x"), str(root / "Papers" / "Sub")))
    clock.advance(3)
    w.process_pending()

    assert guard.forbidden
    assert n_files(conn) == 1
    after = db.get_file_by_path(conn, "Papers/Sub/c.pdf")
    assert after["id"] == before["id"] and after["cloud_only"] == 1


def test_renamed_folder_is_rescanned_recursively_without_new_items(conn, root, clock) -> None:
    make_pdf(root / "Papers" / "Sub" / "a.pdf", [TITLE_A, f"doi:{DOI_A}"])
    make_pdf(root / "Papers" / "Sub" / "b.pdf", ["Nothing."])
    w = make_watcher(conn, root, clock)
    w.startup_rescan()
    assert n_items(conn) == 2

    os.rename(root / "Papers" / "Sub", root / "Papers" / "Renamed")
    w.handler.dispatch(DirMovedEvent(str(root / "Papers" / "Sub"), str(root / "Papers" / "Renamed")))
    clock.advance(3)
    done = w.process_pending()

    assert done[0][0] == ScanTarget("Papers/Renamed", True)
    assert n_items(conn) == 2 and n_files(conn) == 2
    paths = sorted(r[0] for r in conn.execute("SELECT rel_path FROM files"))
    assert paths == ["Papers/Renamed/a.pdf", "Papers/Renamed/b.pdf"]


# --- Crossref outage -----------------------------------------------------------------------------


def test_failed_lookup_is_retried_after_the_retry_delay(conn, root, clock) -> None:
    make_pdf(root / "Papers" / "a.pdf", [TITLE_A, f"doi:{DOI_A}"])
    lookup = FakeLookup({DOI_A: META_A}, failing=True)
    w = make_watcher(conn, root, clock, lookup, retry_delay=60.0)

    first = w.startup_rescan()
    assert first.lookup_failed == ["Papers/a.pdf"] and n_items(conn) == 0

    lookup.failing = False
    clock.advance(30)
    assert w.process_pending() == []  # not yet
    clock.advance(31)
    done = w.process_pending()
    assert done[0][1].matched == ["Papers/a.pdf"] and n_items(conn) == 1


# --- run() and a real observer ---------------------------------------------------------------------


def test_run_with_fake_observer_stops_cleanly(conn, root, clock) -> None:
    obs = FakeObserver()
    w = make_watcher(conn, root, clock, observer=obs, poll_interval=0.01)
    make_pdf(root / "Papers" / "a.pdf", [TITLE_A, f"doi:{DOI_A}"])
    stop = threading.Event()
    seen: list[str] = []
    w.on_result = lambda label, res: (seen.append(label), stop.set())

    w.run(stop)

    assert obs.started and obs.stopped
    assert seen == ["startup"] and n_items(conn) == 1


def test_real_observer_picks_up_a_new_pdf(tmp_path: Path) -> None:
    """Smoke test with the real watchdog observer on a temp dir."""
    root = tmp_path / "OneDrive"
    (root / "Papers").mkdir(parents=True)
    db_path = tmp_path / "smoke.sqlite"
    ready = threading.Event()
    stop = threading.Event()
    errors: list[BaseException] = []

    def work() -> None:
        connection = db.open_db(db_path)  # SQLite connections stay on their thread
        try:
            w = Watcher(
                connection,
                root,
                ["Papers"],
                FakeLookup({DOI_A: META_A}),
                debounce=0.3,
                poll_interval=0.05,
                on_result=lambda label, res: ready.set() if label == "startup" else None,
            )
            w.run(stop)
        except BaseException as exc:  # surfaced in the main thread
            errors.append(exc)
            ready.set()
        finally:
            connection.close()

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    try:
        assert ready.wait(20), "startup rescan did not finish"
        time.sleep(0.3)  # let the observer settle
        make_pdf(root / "Papers" / "smoke.pdf", [TITLE_A, f"doi:{DOI_A}"])
        (root / "Papers" / "ignored.pdf.tmp").write_bytes(b"partial")

        reader = db.connect(db_path)
        try:
            deadline = time.monotonic() + 20
            row = None
            while time.monotonic() < deadline and not errors:
                row = db.get_file_by_path(reader, "Papers/smoke.pdf")
                if row is not None and row["item_id"] is not None:
                    break
                time.sleep(0.1)
            assert not errors, errors
            assert row is not None and row["item_id"] is not None, "watcher did not add the file"
            item = db.get_item(reader, row["item_id"])
            assert item["status"] == "matched" and item["doi"] == DOI_A
            assert reader.execute("SELECT count(*) FROM files").fetchone()[0] == 1
        finally:
            reader.close()
    finally:
        stop.set()
        thread.join(15)
    assert not thread.is_alive()
    assert not errors, errors


# --- CLI ---------------------------------------------------------------------------------------------


def test_cli_watch_parser_and_missing_config(tmp_path: Path, capsys) -> None:
    args = cli.build_parser().parse_args(["watch", "--debounce", "1.5"])
    assert args.command == "watch" and args.debounce == 1.5
    assert cli.main(["watch", "--config", str(tmp_path / "nope.toml")]) == 2
    assert "Config file not found" in capsys.readouterr().err


def test_cli_watch_without_folders_is_an_error(tmp_path: Path, capsys) -> None:
    cfg = tmp_path / "c.toml"
    cfg.write_text(
        f'onedrive_root = "{tmp_path.as_posix()}"\nmailto = "a@b.c"\nwatched_folders = []\n'
        f'db_path = "{(tmp_path / "d.sqlite").as_posix()}"\n'
    )
    assert cli.main(["watch", "--config", str(cfg)]) == 2
    assert "nothing to watch" in capsys.readouterr().err


def test_cli_watch_runs_watcher_and_stops_on_ctrl_c(tmp_path: Path, monkeypatch, capsys) -> None:
    root = tmp_path / "root"
    (root / "Papers").mkdir(parents=True)
    cfg = tmp_path / "c.toml"
    cfg.write_text(
        f'onedrive_root = "{root.as_posix()}"\nmailto = "a@b.c"\nwatched_folders = ["Papers"]\n'
        f'db_path = "{(tmp_path / "d.sqlite").as_posix()}"\n'
    )
    created: list[Watcher] = []

    def fake_run(self: Watcher, stop=None) -> None:
        created.append(self)
        raise KeyboardInterrupt

    monkeypatch.setattr(Watcher, "run", fake_run)
    assert cli.main(["watch", "--config", str(cfg), "--debounce", "1"]) == 0
    assert created and created[0].folders == ["Papers"]
    assert created[0].collector.debounce == 1.0
    out = capsys.readouterr().out
    assert "watching Papers" in out and "stopped" in out


def test_watcher_rejects_folder_outside_root(conn, root, tmp_path) -> None:
    with pytest.raises(ValueError):
        Watcher(conn, root, [tmp_path / "elsewhere"], FakeLookup({}))


def test_real_observer_with_a_missing_folder_does_not_crash_start(conn, root, clock) -> None:
    """watchdog only fails in start() for a folder that is gone: skip it, watch the rest."""
    w = Watcher(conn, root, ["Missing", "Papers"], FakeLookup({}), clock=clock)
    w.start_observer()
    try:
        assert [f for f, _ in w.watch_errors] == ["Missing"]
    finally:
        w.stop_observer()


def test_a_failing_rescan_is_retried_not_fatal(conn, root, clock, monkeypatch) -> None:
    w = make_watcher(conn, root, clock, retry_delay=5.0)
    w.collector.note(root / "Papers" / "a.pdf", is_directory=False)
    clock.advance(2.1)
    monkeypatch.setattr(
        watcher, "run_pipeline",
        lambda *a, **k: (_ for _ in ()).throw(sqlite3.OperationalError("database is locked")),
    )
    assert w.process_pending() == []  # no exception
    assert w.process_pending() == []  # nothing ready yet: the retry waits for retry_delay
    monkeypatch.undo()
    clock.advance(5.1)
    [(target, _)] = w.process_pending()
    assert target.folder == "Papers"
