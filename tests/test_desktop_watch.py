"""Tests for the desktop watcher controller: temp tree, temp DB, no network.

The real watchdog observer runs on a temp folder; lookups are fakes. Every
test checks (autouse fixture) that no thread it started is left running.
"""

from __future__ import annotations

import builtins
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from refdiver import db, duplicates, rename, scan
from refdiver.desktop_watch import (
    SCAN_THREAD_NAME,
    THREAD_NAME,
    SecondWriterError,
    WatchController,
)
from refdiver.scanjob import ScanManager
from tests.test_watcher import DOI_A, META_A, TITLE_A, ExtractSpy, FakeLookup, make_pdf, mark_cloud_only

REPO = Path(__file__).resolve().parents[1]
WAIT = 20.0  # generous upper bound for anything the real observer has to see


def wait_for(cond: Callable[[], bool], timeout: float = WAIT, step: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(step)
    return cond()


def in_library(db_path: Path, rel: str) -> bool:
    """True when the file is recorded and linked to an item (short-lived connection)."""
    conn = db.connect(db_path)
    try:
        row = db.get_file_by_path(conn, rel)
        return row is not None and row["item_id"] is not None
    finally:
        conn.close()


class Results:
    """``on_result`` sink: labels seen, one event per label (called on the worker)."""

    def __init__(self) -> None:
        self.labels: list[str] = []
        self._events: dict[str, threading.Event] = {}
        self._lock = threading.Lock()

    def _event(self, label: str) -> threading.Event:
        with self._lock:
            return self._events.setdefault(label, threading.Event())

    def __call__(self, label: str, result: Any) -> None:
        self.labels.append(label)
        self._event(label).set()

    def wait(self, label: str, timeout: float = WAIT) -> bool:
        return self._event(label).wait(timeout)


class OpenRecorder:
    """Records (and refuses) any ``open`` of the named files, from any thread."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, names: set[str]) -> None:
        self.opened: list[str] = []
        real_open, real_os_open = builtins.open, os.open

        def check(file: Any) -> None:
            if not isinstance(file, int) and os.path.basename(os.fspath(file)) in names:
                self.opened.append(os.fspath(file))
                raise PermissionError(f"test: {file} must not be opened")

        def guarded_open(file, *args, **kwargs):
            check(file)
            return real_open(file, *args, **kwargs)

        def guarded_os_open(path, *args, **kwargs):
            check(path)
            return real_os_open(path, *args, **kwargs)

        monkeypatch.setattr(builtins, "open", guarded_open)
        monkeypatch.setattr(os, "open", guarded_os_open)


class BlockingLookup(FakeLookup):
    """Blocks inside ``lookup_doi`` until released (a slow Crossref call)."""

    def __init__(self) -> None:
        super().__init__({DOI_A: META_A})
        self.entered = threading.Event()
        self.release = threading.Event()

    def lookup_doi(self, doi: str) -> dict[str, Any] | None:
        self.entered.set()
        assert self.release.wait(WAIT), "test never released the lookup"
        return super().lookup_doi(doi)


@pytest.fixture(autouse=True)
def no_thread_left() -> Iterator[None]:
    before = set(threading.enumerate())
    yield
    extra: list[threading.Thread] = []

    def settled() -> bool:
        extra[:] = [t for t in threading.enumerate() if t not in before and t.is_alive()]
        return not extra

    assert wait_for(settled, timeout=5), f"threads left running: {extra}"


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    root = tmp_path / "OneDrive"
    (root / "Papers").mkdir(parents=True)
    return root


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "data" / "lib.sqlite"


@pytest.fixture
def make_controller(db_path: Path, tree: Path) -> Iterator[Callable[..., WatchController]]:
    """Build (not start) controllers on the temp DB / tree; all stopped at teardown."""
    made: list[WatchController] = []

    def make(lookup: Any = None, path: Path | str | None = None, **kwargs: Any) -> WatchController:
        lk = lookup if lookup is not None else FakeLookup({DOI_A: META_A})
        kwargs.setdefault("debounce", 0.2)
        kwargs.setdefault("poll_interval", 0.05)
        kwargs.setdefault("in_use_window", 0.2)
        ctl = WatchController(path or db_path, tree, ["Papers"], lookup_factory=lambda conn: lk,
                              **kwargs)
        made.append(ctl)
        return ctl

    yield make
    for ctl in made:
        assert ctl.stop(timeout=15), "controller did not stop"


def started(make: Callable[..., WatchController], **kwargs: Any) -> tuple[WatchController, Results]:
    results = Results()
    ctl = make(on_result=results, **kwargs)
    ctl.start()
    assert results.wait("startup"), "startup rescan did not finish"
    return ctl, results


# --- following the watch list --------------------------------------------


def write_watch_list(path: Path, *folders: str) -> None:
    items = ", ".join(f'"{f}"' for f in folders)
    path.write_text(f"watched_folders = [{items}]\n", encoding="utf-8")


@pytest.fixture
def config_file(tmp_path: Path, tree: Path) -> Path:
    (tree / "Other").mkdir()
    path = tmp_path / "config.local.toml"
    write_watch_list(path, "Papers")
    return path


def test_added_watch_folder_is_scanned_and_observed(
    make_controller, tree, db_path, config_file
) -> None:
    make_pdf(tree / "Other" / "already_there.pdf", [TITLE_A, f"doi:{DOI_A}"])
    ctl, results = started(make_controller, config_path=config_file)
    assert not in_library(db_path, "Other/already_there.pdf")  # not watched yet

    write_watch_list(config_file, "Papers", "Other")

    assert results.wait("watch list changed"), "the new list was not rescanned"
    assert in_library(db_path, "Other/already_there.pdf")
    assert ctl.folders == ["Papers", "Other"] and ctl.watch_errors == []
    make_pdf(tree / "Other" / "later.pdf", [TITLE_A, f"doi:{DOI_A}"])
    assert wait_for(lambda: in_library(db_path, "Other/later.pdf")), "new folder not observed"
    assert ctl.stop(10)


def test_removed_watch_folder_is_no_longer_watched(
    make_controller, tree, db_path, config_file
) -> None:
    ctl, results = started(make_controller, config_path=config_file)

    write_watch_list(config_file, "Other")
    assert results.wait("watch list changed")
    make_pdf(tree / "Papers" / "ignored.pdf", [TITLE_A, f"doi:{DOI_A}"])
    make_pdf(tree / "Other" / "seen.pdf", [TITLE_A, f"doi:{DOI_A}"])

    assert wait_for(lambda: in_library(db_path, "Other/seen.pdf"))
    time.sleep(1.0)  # five debounce periods: the removed folder would have been scanned by now
    assert not in_library(db_path, "Papers/ignored.pdf")
    assert ctl.stop(10)


def test_watch_list_edit_while_paused_applies_on_resume(
    make_controller, tree, db_path, config_file
) -> None:
    ctl, results = started(make_controller, config_path=config_file)
    ctl.pause()
    make_pdf(tree / "Other" / "o.pdf", [TITLE_A, f"doi:{DOI_A}"])

    write_watch_list(config_file, "Papers", "Other")
    assert wait_for(lambda: ctl.folders == ["Papers", "Other"])
    time.sleep(0.5)
    assert not in_library(db_path, "Other/o.pdf")  # paused: nothing is processed

    ctl.resume()

    assert wait_for(lambda: in_library(db_path, "Other/o.pdf")), "resume did not rescan the new list"
    assert ctl.stop(10)


def test_unreadable_watch_list_is_ignored_until_the_file_changes_again(
    make_controller, tree, db_path, config_file
) -> None:
    ctl, results = started(make_controller, config_path=config_file)

    config_file.write_text("watched_folders = [\n", encoding="utf-8")  # half-saved
    time.sleep(0.5)
    assert ctl.running and ctl.folders == ["Papers"]
    make_pdf(tree / "Papers" / "still.pdf", [TITLE_A, f"doi:{DOI_A}"])
    assert wait_for(lambda: in_library(db_path, "Papers/still.pdf")), "old watch list stopped working"

    write_watch_list(config_file, "Other")
    assert wait_for(lambda: ctl.folders == ["Other"])
    assert ctl.stop(10)


def test_unchanged_watch_list_does_not_restart_the_watcher(
    make_controller, tree, config_file
) -> None:
    ctl, results = started(make_controller, config_path=config_file)
    watcher = ctl._watcher

    write_watch_list(config_file, "Papers")  # same folders, new mtime
    time.sleep(0.5)

    assert ctl._watcher is watcher and "watch list changed" not in results.labels
    assert ctl.stop(10)


def test_without_a_config_path_the_list_is_fixed_at_start(
    make_controller, tree, db_path, config_file
) -> None:
    ctl, results = started(make_controller)
    write_watch_list(config_file, "Other")
    time.sleep(0.5)
    assert ctl.folders == ["Papers"] and "watch list changed" not in results.labels
    assert ctl.stop(10)


# --- live events, pause / resume ------------------------------------------------------------


def test_pdf_added_after_start_is_added_to_the_library(make_controller, tree, db_path) -> None:
    ctl, results = started(make_controller)
    assert ctl.running and not ctl.paused and ctl.watch_errors == []

    make_pdf(tree / "Papers" / "new.pdf", [TITLE_A, f"doi:{DOI_A}"])

    assert wait_for(lambda: in_library(db_path, "Papers/new.pdf")), "watcher did not add the file"
    assert results.labels[0] == "startup"
    assert ctl.stop(10) and not ctl.running


def test_pause_then_add_then_resume_picks_it_up(make_controller, tree, db_path) -> None:
    ctl, results = started(make_controller)
    ctl.pause()
    assert ctl.paused

    make_pdf(tree / "Papers" / "while_paused.pdf", [TITLE_A, f"doi:{DOI_A}"])
    time.sleep(1.0)  # five debounce periods: nothing is observed or processed while paused
    assert not in_library(db_path, "Papers/while_paused.pdf")
    assert ctl.pending() == []  # the observer was stopped: no event at all

    ctl.resume()
    assert not ctl.paused
    assert results.wait("resume"), "no rescan after resume"
    assert in_library(db_path, "Papers/while_paused.pdf")

    # The observer runs again after resume: a later file is picked up live.
    make_pdf(tree / "Papers" / "after_resume.pdf", [TITLE_A + " 2", f"doi:{DOI_A}"])
    assert wait_for(lambda: in_library(db_path, "Papers/after_resume.pdf"))


def test_pause_keeps_queued_paths(make_controller, tree, db_path) -> None:
    ctl, results = started(make_controller, debounce=1.5)
    make_pdf(tree / "Papers" / "queued.pdf", [TITLE_A, f"doi:{DOI_A}"])
    assert wait_for(lambda: ctl.pending() == ["Papers"]), "event never queued"

    ctl.pause()
    assert ctl.pending() == ["Papers"]  # still queued after pause
    time.sleep(2.0)  # past the debounce: paused, so it is not processed
    assert ctl.pending() == ["Papers"]
    assert not in_library(db_path, "Papers/queued.pdf")

    ctl.resume()
    assert wait_for(lambda: in_library(db_path, "Papers/queued.pdf"))
    assert wait_for(lambda: ctl.pending() == [])


def test_pause_and_resume_are_idempotent_and_resume_after_stop_is_a_noop(
    make_controller,
) -> None:
    ctl, _ = started(make_controller)
    ctl.pause()
    ctl.pause()
    ctl.resume()
    ctl.resume()
    assert not ctl.paused
    ctl.pause()
    assert ctl.stop(10)
    ctl.resume()  # stopping: must not start an observer nobody stops
    assert ctl.paused and not ctl.running


# --- stop ------------------------------------------------------------------------------------


def test_stop_during_process_pending_waits_for_it(make_controller, tree, db_path) -> None:
    lookup = BlockingLookup()
    ctl, _ = started(make_controller, lookup=lookup)
    make_pdf(tree / "Papers" / "slow.pdf", [TITLE_A, f"doi:{DOI_A}"])
    assert lookup.entered.wait(WAIT), "process_pending never reached the lookup"
    assert ctl.busy()
    assert any("folder watcher" in a for a in ctl.activity())

    outcome: list[bool] = []
    stopper = threading.Thread(target=lambda: outcome.append(ctl.stop(10)))
    stopper.start()
    time.sleep(0.5)
    assert stopper.is_alive(), "stop() returned while process_pending was still running"
    assert ctl.running

    lookup.release.set()
    stopper.join(15)
    assert outcome == [True]
    assert not ctl.running
    assert in_library(db_path, "Papers/slow.pdf")  # the scan was finished, not cut off


def test_no_thread_left_after_stop(make_controller, tree) -> None:
    before = set(threading.enumerate())
    ctl, _ = started(make_controller)
    ctl.pause()
    ctl.resume()  # a second observer instance
    assert any(t.name == THREAD_NAME for t in threading.enumerate())
    assert ctl.stop(10)
    left = [t for t in threading.enumerate() if t not in before and t.is_alive()]
    assert left == []


def test_stop_without_start_and_start_twice(make_controller) -> None:
    ctl = make_controller()
    assert ctl.stop() is True
    ctl.start()
    with pytest.raises(RuntimeError):
        ctl.start()


def test_memory_database_is_refused(tree) -> None:
    with pytest.raises(ValueError):
        WatchController(":memory:", tree, ["Papers"], lookup_factory=lambda c: FakeLookup({}))


# --- busy / quit_when_safe ------------------------------------------------------------------


class RenameBatch:
    """A real ``rename._execute`` batch whose op waits for ``release`` before renaming."""

    def __init__(self, monkeypatch, db_path: Path, root: Path) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()
        self.result = rename.ApplyResult()
        self.errors: list[BaseException] = []
        real = rename._run_op

        def slow_op(*args: Any, **kwargs: Any) -> Any:
            self.entered.set()
            self.release.wait(WAIT)
            return real(*args, **kwargs)

        monkeypatch.setattr(rename, "_run_op", slow_op)
        self.thread = threading.Thread(target=self._run, args=(db_path, root))

    def _run(self, db_path: Path, root: Path) -> None:
        conn = db.open_db(db_path)
        try:
            rename.ensure_schema(conn)
            fid = db.get_file_by_path(conn, "Papers/a.pdf")["id"]
            rename._execute(conn, root, [(fid, "Papers/a.pdf", "Papers/renamed.pdf", None)],
                            "rename", "test", None, self.result)
        except BaseException as exc:
            self.errors.append(exc)
        finally:
            conn.close()

    def start(self) -> None:
        self.thread.start()
        assert self.entered.wait(WAIT), "rename batch did not start"


def release_later(event: threading.Event, delay: float) -> threading.Thread:
    timer = threading.Thread(target=lambda: (time.sleep(delay), event.set()))
    timer.start()
    return timer


def test_busy_during_rename_batch_and_quit_when_safe_waits(
    make_controller, tree, db_path, monkeypatch
) -> None:
    make_pdf(tree / "Papers" / "a.pdf", [TITLE_A, f"doi:{DOI_A}"])
    ctl, _ = started(make_controller)
    assert not ctl.busy()
    batch = RenameBatch(monkeypatch, db_path, tree)
    batch.start()
    assert ctl.busy()
    assert "a rename or duplicate-removal batch" in ctl.activity()

    timer = release_later(batch.release, 0.6)
    t0 = time.monotonic()
    report = ctl.quit_when_safe(15)
    elapsed = time.monotonic() - t0
    timer.join()
    batch.thread.join(10)

    assert report.safe and report.still_running == [], report
    assert elapsed >= 0.5, "quit_when_safe returned before the batch ended"
    assert not ctl.running  # the watcher was stopped too
    assert batch.errors == [] and batch.result.done == [("Papers/a.pdf", "Papers/renamed.pdf")]
    assert (tree / "Papers" / "renamed.pdf").exists() and not (tree / "Papers" / "a.pdf").exists()
    assert not ctl.busy()


def test_quit_when_safe_timeout_reports_and_does_not_kill(
    make_controller, tree, db_path, monkeypatch
) -> None:
    make_pdf(tree / "Papers" / "a.pdf", [TITLE_A, f"doi:{DOI_A}"])
    ctl, _ = started(make_controller)
    batch = RenameBatch(monkeypatch, db_path, tree)
    batch.start()

    report = ctl.quit_when_safe(0.3)

    assert not report.safe
    assert report.still_running == ["a rename or duplicate-removal batch"]
    assert "still running" in report.message() and "rename or duplicate-removal batch" in report.message()
    assert batch.thread.is_alive()  # not killed
    assert ctl.busy()

    batch.release.set()
    batch.thread.join(10)
    # The batch carried on to its normal end: renamed on disk and in the library.
    assert batch.errors == [] and batch.result.done == [("Papers/a.pdf", "Papers/renamed.pdf")]
    assert (tree / "Papers" / "renamed.pdf").exists()
    assert in_library(db_path, "Papers/renamed.pdf")
    assert ctl.quit_when_safe(5).safe


def test_busy_during_duplicate_batch(make_controller, monkeypatch) -> None:
    ctl, _ = started(make_controller)
    entered, release = threading.Event(), threading.Event()

    def slow_log_and_run(*args: Any, **kwargs: Any) -> None:  # a fake long batch
        entered.set()
        release.wait(WAIT)

    monkeypatch.setattr(duplicates, "_log_and_run", slow_log_and_run)
    batch = threading.Thread(target=duplicates._execute,
                             args=(None, Path("."), "mark", [], None, rename.ApplyResult()))
    batch.start()
    assert entered.wait(WAIT)
    assert ctl.busy()
    assert ctl.activity() == ["a rename or duplicate-removal batch"]

    timer = release_later(release, 0.5)
    t0 = time.monotonic()
    report = ctl.quit_when_safe(15)
    assert report.safe and time.monotonic() - t0 >= 0.4
    timer.join()
    batch.join(5)
    assert not ctl.busy()


def test_busy_during_background_library_scan(make_controller, tree, db_path) -> None:
    ctl, _ = started(make_controller)
    entered, release = threading.Event(), threading.Event()

    def slow_runner(conn, root, folders, client, *, hydrate, on_file):
        assert hydrate is False
        entered.set()
        release.wait(WAIT)
        return scan_result()

    manager = ScanManager(db_path, tree, "a@b.c", runner=slow_runner,
                          client_factory=lambda conn, mailto: None)
    assert manager.start(["Papers"]) == "started"
    assert entered.wait(WAIT)
    assert any(t.name == SCAN_THREAD_NAME for t in threading.enumerate())
    assert ctl.busy() and ctl.activity() == ["a library scan (Watched folders page)"]

    timer = release_later(release, 0.5)
    report = ctl.quit_when_safe(15)
    timer.join()
    assert report.safe
    assert manager.wait(5) and manager.status()["state"] == "done"
    assert not ctl.busy()


def scan_result():
    from refdiver.pipeline import PipelineResult

    return PipelineResult()


# --- second writer ---------------------------------------------------------------------------


def test_second_controller_on_the_same_db_refuses(make_controller, tree, db_path) -> None:
    first, _ = started(make_controller)
    # Same file, spelled differently (Windows paths are case-insensitive).
    second = make_controller(path=str(db_path).upper())
    with pytest.raises(SecondWriterError, match="already running"):
        second.start()
    assert not second.running
    assert first.running and not first.paused  # the first one is untouched

    assert first.stop(10)
    second.start()  # the lock went with the first worker
    assert second.running


def test_db_held_open_by_another_connection_refuses(make_controller, db_path) -> None:
    holder = db.open_db(db_path)
    try:
        ctl = make_controller()
        with pytest.raises(SecondWriterError, match="open in another program"):
            ctl.start()
        assert not ctl.running
    finally:
        holder.close()
    again = make_controller()
    again.start()  # the refusal released the watch lock; nothing holds the DB now
    assert again.running


def test_short_lived_connection_does_not_count_as_a_second_writer(make_controller, db_path) -> None:
    db.open_db(db_path).close()
    holder = db.connect(db_path)  # closed below, in this thread (sqlite3 thread rule)
    ctl = make_controller(in_use_window=1.0)
    starter_out: list[BaseException | None] = []

    def start() -> None:
        try:
            ctl.start()
            starter_out.append(None)
        except BaseException as exc:  # reported in the test thread
            starter_out.append(exc)

    starter = threading.Thread(target=start)
    starter.start()
    time.sleep(0.3)  # the probe saw the file open during this time
    holder.close()
    starter.join(15)
    assert starter_out == [None]
    assert ctl.running


def test_cli_watch_running_on_the_same_db_is_refused(make_controller, tree, db_path,
                                                     tmp_path) -> None:
    db.open_db(db_path).close()
    cfg = tmp_path / "watch.toml"
    cfg.write_text(
        f'onedrive_root = "{tree.as_posix()}"\nmailto = "test@example.invalid"\n'
        f'watched_folders = ["Papers"]\ndb_path = "{db_path.as_posix()}"\n',
        encoding="utf-8",
    )
    env = {k: v for k, v in os.environ.items() if k != "REFDIVER_HOME"}
    proc = subprocess.Popen(
        [sys.executable, "-m", "refdiver", "watch", "--config", str(cfg)],
        cwd=REPO, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    lines: list[str] = []
    watching = threading.Event()

    def read() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            lines.append(line)
            if "watching" in line:
                watching.set()

    reader = threading.Thread(target=read)
    reader.start()
    try:
        assert watching.wait(60), f"'refdiver watch' did not start: {lines}"
        ctl = make_controller()
        with pytest.raises(SecondWriterError, match="refdiver watch"):
            ctl.start()
        assert not ctl.running
    finally:
        proc.terminate()
        proc.wait(15)
        reader.join(15)
    assert not reader.is_alive()

    again = make_controller()
    again.start()  # the CLI watcher is gone
    assert again.running


# --- OneDrive: never hydrate ----------------------------------------------------------------


def test_cloud_only_file_is_never_opened(make_controller, tree, db_path, monkeypatch) -> None:
    cloud = make_pdf(tree / "Papers" / "cloud.pdf", [TITLE_A, f"doi:{DOI_A}"])
    mark_cloud_only(monkeypatch, cloud)
    opened = OpenRecorder(monkeypatch, {"cloud.pdf"})
    hashed: list[str] = []
    real_hash = scan.hash_file
    monkeypatch.setattr(scan, "hash_file", lambda p: (hashed.append(Path(p).name), real_hash(p))[1])
    spy = ExtractSpy(monkeypatch)

    ctl, results = started(make_controller)  # startup rescan
    ctl.pause()
    ctl.resume()
    assert results.wait("resume")  # rescan after resume
    # A live event: the folder (cloud.pdf included) is rescanned by process_pending.
    make_pdf(tree / "Papers" / "local.pdf", [TITLE_A + " local", f"doi:{DOI_A}"])
    assert wait_for(lambda: in_library(db_path, "Papers/local.pdf"))
    assert ctl.stop(10)

    assert "cloud.pdf" not in spy.names and "cloud.pdf" not in hashed
    assert opened.opened == []
    conn = db.connect(db_path)
    try:
        row = db.get_file_by_path(conn, "Papers/cloud.pdf")
    finally:
        conn.close()
    assert row is not None and row["item_id"] is None
    assert row["cloud_only"] == 1 and row["content_hash"] is None
