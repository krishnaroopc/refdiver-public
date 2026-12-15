"""Tests: ``python -m refdiver watch`` takes the watch lock.

``cmd_watch`` takes the same ``<db>-watch.lock`` byte lock the desktop app's
``WatchController`` takes, before it opens the database, and refuses to start
(exit 2, a message on stderr) when it is held.

Every config here has an ABSOLUTE ``db_path`` inside the pytest temp dir, and
``make_config`` asserts it before anything runs; an autouse fixture also makes
``db.open_db`` fail for any path outside the temp dir. No real library, no
network (the watched folder is empty, and ``Watcher.run`` is replaced in the
in-process tests).
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from refdiver import db, watcher
from refdiver.config import load_config
from refdiver.desktop_watch import LOCK_SUFFIX, WatchController, acquire_watch_lock
from tests.test_watcher import DOI_A, META_A, FakeLookup

REPO = Path(__file__).resolve().parents[1]
START_TIMEOUT = 90.0  # a real `watch` process: Python start-up plus imports
FAST = {"debounce": 0.2, "poll_interval": 0.05, "in_use_window": 0.2}


def under(path: Path, parent: Path) -> bool:
    return Path(os.path.abspath(path)).is_relative_to(Path(os.path.abspath(parent)))


@pytest.fixture(autouse=True)
def only_temp_databases(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Safety net: opening a database outside the temp dir fails loudly."""
    real = db.open_db

    def guarded(db_path: str | Path) -> Any:
        assert under(Path(db_path), tmp_path), f"refusing to open a database outside tmp: {db_path}"
        return real(db_path)

    monkeypatch.setattr(db, "open_db", guarded)


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    root = tmp_path / "OneDrive"
    (root / "Papers").mkdir(parents=True)
    return root


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "lib" / "lib.sqlite"


@pytest.fixture
def config_path(tmp_path: Path, tree: Path, db_path: Path) -> Path:
    cfg = tmp_path / "watch.toml"
    cfg.write_text(
        f'onedrive_root = "{tree.as_posix()}"\nmailto = "test@example.invalid"\n'
        f'watched_folders = ["Papers"]\ndb_path = "{db_path.as_posix()}"\n',
        encoding="utf-8",
    )
    # The hard rule: never start anything on a database outside the temp dir.
    config = load_config(cfg)
    assert config.db_path.is_absolute() and under(config.db_path, tmp_path), config.db_path
    assert Path(config.db_path) == db_path
    return cfg


def lock_file(db_path: Path) -> Path:
    return db_path.with_name(db_path.name + LOCK_SUFFIX)


def args_for(cfg: Path) -> SimpleNamespace:
    return SimpleNamespace(config=cfg, debounce=0.2)


class RunSpy:
    """Stands in for ``Watcher.run``: records the call and ends it like Ctrl-C."""

    def __init__(self, db_path: Path, error: BaseException | None = None) -> None:
        self.db_path = db_path
        self.error = error
        self.calls = 0
        self.lock_held_during_run: bool | None = None

    def as_method(self) -> Callable[..., None]:
        """A plain function to patch in as ``Watcher.run`` (an instance would not bind ``self``)."""
        return lambda watcher_obj, stop=None: self.run(stop)

    def run(self, stop: Any = None) -> None:
        self.calls += 1
        probe = acquire_watch_lock(self.db_path)
        self.lock_held_during_run = probe is None
        if probe is not None:
            probe.release()
        if self.error is not None:
            raise self.error
        raise KeyboardInterrupt


@pytest.fixture
def run_spy(db_path: Path, monkeypatch: pytest.MonkeyPatch) -> RunSpy:
    spy = RunSpy(db_path)
    monkeypatch.setattr(watcher.Watcher, "run", spy.as_method())
    return spy


class OpenSpy:
    """Counts ``db.open_db`` calls (wraps the guarded one)."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls = 0
        inner = db.open_db

        def spy(db_path: str | Path) -> Any:
            self.calls += 1
            return inner(db_path)

        monkeypatch.setattr(db, "open_db", spy)


def assert_lock_free(db_path: Path) -> None:
    lock = acquire_watch_lock(db_path)
    assert lock is not None, "the watch lock is still held"
    lock.release()


# --- the helper ---------------------------------------------------------------------------------


def test_helper_lock_is_exclusive_and_can_be_retaken(db_path: Path) -> None:
    first = acquire_watch_lock(db_path)
    assert first is not None
    assert first.path == lock_file(db_path)  # a missing folder is created
    assert acquire_watch_lock(db_path) is None
    assert acquire_watch_lock(str(db_path).upper()) is None  # same file, other spelling
    first.release()
    first.release()  # twice is fine
    again = acquire_watch_lock(db_path)
    assert again is not None
    again.release()


# --- cmd_watch in this process ---------------------------------------------------------------------


def test_cmd_watch_refuses_while_the_lock_is_held(
    config_path: Path, db_path: Path, run_spy: RunSpy, capsys, monkeypatch
) -> None:
    opened = OpenSpy(monkeypatch)
    holder = acquire_watch_lock(db_path)
    assert holder is not None
    try:
        code = watcher.cmd_watch(args_for(config_path))
        out, err = capsys.readouterr()
        assert code == 2
        assert str(lock_file(db_path)) in err  # names the lock
        assert "desktop app" in err and "another 'watch'" in err
        assert "watching" not in out
        assert run_spy.calls == 0, "the watcher was started although the lock is held"
        assert opened.calls == 0, "the database was opened before the lock was checked"
        assert not db_path.exists(), "a refused start created the database"
        assert acquire_watch_lock(db_path) is None  # the refusal did not drop the owner's lock
    finally:
        holder.release()


def test_cmd_watch_refuses_while_a_desktop_controller_runs(
    config_path: Path, tree: Path, db_path: Path, run_spy: RunSpy, capsys
) -> None:
    ctl = WatchController(db_path, tree, ["Papers"],
                          lookup_factory=lambda conn: FakeLookup({DOI_A: META_A}), **FAST)
    ctl.start()
    try:
        assert watcher.cmd_watch(args_for(config_path)) == 2
        assert "watch lock" in capsys.readouterr().err
        assert run_spy.calls == 0
        assert ctl.running and not ctl.paused  # the controller is untouched
    finally:
        assert ctl.stop(15)
    # The controller's worker released the lock, so `watch` may start now.
    assert watcher.cmd_watch(args_for(config_path)) == 0
    assert run_spy.calls == 1


def test_cmd_watch_runs_normally_when_nothing_holds_the_lock(
    config_path: Path, db_path: Path, run_spy: RunSpy, capsys, monkeypatch
) -> None:
    opened = OpenSpy(monkeypatch)
    assert watcher.cmd_watch(args_for(config_path)) == 0
    out, err = capsys.readouterr()
    assert "watching" in out and "refdiver: stopped" in out
    assert err == ""
    assert run_spy.calls == 1 and opened.calls == 1
    assert run_spy.lock_held_during_run is True  # held for the lifetime of the command
    assert db_path.exists()
    assert_lock_free(db_path)  # and free after a clean exit


def test_lock_is_released_when_the_watcher_fails(
    config_path: Path, db_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(
        watcher.Watcher, "run", RunSpy(db_path, error=RuntimeError("boom")).as_method()
    )
    with pytest.raises(RuntimeError, match="boom"):
        watcher.cmd_watch(args_for(config_path))
    assert_lock_free(db_path)


def test_lock_is_released_when_the_database_cannot_be_opened(
    config_path: Path, db_path: Path, run_spy: RunSpy, monkeypatch
) -> None:
    def broken(path: str | Path) -> Any:
        raise OSError("disk says no")

    monkeypatch.setattr(db, "open_db", broken)
    with pytest.raises(OSError, match="disk says no"):
        watcher.cmd_watch(args_for(config_path))
    assert run_spy.calls == 0
    assert_lock_free(db_path)


def test_config_errors_still_exit_2_without_taking_the_lock(
    tmp_path: Path, capsys
) -> None:
    missing = tmp_path / "nope.toml"
    assert watcher.cmd_watch(args_for(missing)) == 2
    assert capsys.readouterr().err.startswith("refdiver:")


# --- real `python -m refdiver watch` processes ---------------------------------------------------------


class WatchProcess:
    """A real ``python -m refdiver watch --config <cfg>`` with its output collected."""

    def __init__(self, cfg: Path) -> None:
        env = {k: v for k, v in os.environ.items() if k != "REFDIVER_HOME"}
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "refdiver", "watch", "--config", str(cfg)],
            cwd=REPO, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        self.lines: list[str] = []
        self.watching = threading.Event()
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            self.lines.append(line)
            if "watching" in line:
                self.watching.set()

    def wait_started(self) -> None:
        deadline = time.monotonic() + START_TIMEOUT
        while time.monotonic() < deadline:
            if self.watching.wait(0.2):
                return
            assert self.proc.poll() is None, f"watch exited early ({self.proc.returncode}): {self.lines}"
        raise AssertionError(f"'refdiver watch' did not start: {self.lines}")

    def kill(self) -> None:
        self.proc.kill()  # a hard kill: no finally block runs
        self.proc.wait(30)
        self.reader.join(30)

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait(30)
        self.reader.join(30)


@pytest.fixture
def start_watch(config_path: Path) -> Iterator[Callable[[], WatchProcess]]:
    started: list[WatchProcess] = []

    def start() -> WatchProcess:
        p = WatchProcess(config_path)
        started.append(p)
        return p

    yield start
    for p in started:
        p.stop()  # only processes this test started


def run_refused(cfg: Path) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if k != "REFDIVER_HOME"}
    return subprocess.run(
        [sys.executable, "-m", "refdiver", "watch", "--config", str(cfg)],
        cwd=REPO, env=env, capture_output=True, text=True, timeout=START_TIMEOUT,
    )


def test_subprocess_refuses_while_a_desktop_controller_runs(
    config_path: Path, tree: Path, db_path: Path
) -> None:
    ctl = WatchController(db_path, tree, ["Papers"],
                          lookup_factory=lambda conn: FakeLookup({DOI_A: META_A}), **FAST)
    ctl.start()
    try:
        done = run_refused(config_path)
        assert done.returncode == 2, (done.stdout, done.stderr)
        assert str(lock_file(db_path)) in done.stderr
        assert "desktop app" in done.stderr and "another 'watch'" in done.stderr
        assert "watching" not in done.stdout
        assert ctl.running
    finally:
        assert ctl.stop(15)


def test_subprocess_refuses_on_a_held_lock_and_touches_nothing(
    config_path: Path, db_path: Path
) -> None:
    holder = acquire_watch_lock(db_path)
    assert holder is not None
    try:
        done = run_refused(config_path)
        assert done.returncode == 2, (done.stdout, done.stderr)
        assert "watch lock" in done.stderr
        assert "watching" not in done.stdout
        assert not db_path.exists(), "a refused watch created / opened the database"
    finally:
        holder.release()


def test_second_watch_process_refuses_the_first_keeps_running(
    config_path: Path, db_path: Path, start_watch
) -> None:
    first = start_watch()
    first.wait_started()
    done = run_refused(config_path)
    assert done.returncode == 2, (done.stdout, done.stderr)
    assert str(lock_file(db_path)) in done.stderr
    assert "watching" not in done.stdout
    assert first.proc.poll() is None  # undisturbed
    assert acquire_watch_lock(db_path) is None  # and still holding the lock


def test_lock_is_free_after_the_owner_is_killed_and_a_new_watch_starts(
    config_path: Path, db_path: Path, start_watch
) -> None:
    first = start_watch()
    first.wait_started()
    assert acquire_watch_lock(db_path) is None
    first.kill()
    assert_lock_free(db_path)  # Windows dropped the lock with the process; the file may remain
    second = start_watch()
    second.wait_started()  # a new watch starts
    assert second.proc.poll() is None
    assert acquire_watch_lock(db_path) is None
    second.kill()
    assert_lock_free(db_path)
