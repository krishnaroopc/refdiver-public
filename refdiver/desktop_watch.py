"""Desktop shell: run the folder watcher in a thread, pause / resume it, quit safely.

``WatchController`` wraps the existing ``watcher.Watcher`` for the desktop app.
The watcher's behaviour is unchanged: its observer, its debounced
``process_pending`` and its "never hydrate" rule are used as they are. The
controller only owns the thread and the order of things:

- ``start()`` takes the second-writer guard (below), then a worker thread
  opens its OWN database connection and lookup client (SQLite connections
  stay on their thread), starts the observer, runs the full rescan of the
  watched folders, then processes changes until it is stopped.
- ``pause()`` stops the observer; nothing is processed while paused, and the
  folders already queued in the watcher's collector stay queued. ``resume()``
  restarts the observer and then runs a full rescan (``hydrate`` off, like the
  startup rescan), because files added while paused raised no event.
- ``stop(timeout)`` sets the stop event and joins the worker, so a running
  ``process_pending`` or rescan finishes first (nothing is cut off).
- ``busy()`` / ``activity()`` say what in THIS process is in the middle of
  work, and ``quit_when_safe(timeout)`` stops the watcher and waits until
  nothing is; when the timeout passes it reports what was still running and
  kills nothing (Python threads cannot be killed; the work goes on).

What ``busy()`` can see (``web.py`` cannot be edited, so the background-scan
manager that ``create_app`` builds is not reachable as an object):

- this controller's own rescan or ``process_pending``;
- a background library scan of the Watched folders page (``scanjob``), seen
  as a live thread named ``refdiver-scan`` (the name ``ScanManager`` gives its
  only thread; it lives exactly while the scan runs);
- a rename batch or a duplicate-removal batch run in this process, seen in
  the one owner registry that ``rename`` keeps for both, for the
  recovery rule (an owner is registered from before the batch is logged until
  its last op is recorded). These are module-private names; the tests run
  real ``_execute`` calls so a rename of them fails loudly.

It cannot see: work in another process (quitting this one does not cut that
off), and the short single-transaction writes of other routes (atomic anyway).
The batch tables' owner / heartbeat columns only add other processes' batches,
so they are not needed for this process's safe point.

Second writer. Two watchers on one database would scan the same folders
twice. ``start()`` refuses (``SecondWriterError``) when

1. another ``WatchController`` holds the watch lock of the same database: a
   byte lock (``filelock.try_lock``: ``msvcrt.locking`` on Windows,
   ``fcntl.flock`` elsewhere) on ``<db>-watch.lock`` next to the database,
   held until the worker ends. The OS drops it when the process dies, so a
   leftover file is harmless. (The name matches ``*.sqlite-*`` in .gitignore.)
2. (Windows only) another program keeps the database file open, which is
   what a running ``python -m refdiver watch`` does (it holds one connection for its whole
   life). That command has no lock, heartbeat or record of its own, so this is
   checked from outside: the database file is opened for a moment with no
   sharing (``CreateFileW``, share mode 0), which fails with a sharing
   violation while any other handle is open. SQLite retries its own opens on
   a sharing violation, so the brief probe disturbs nobody. Short-lived
   connections (a web request) are filtered out by probing several times over
   ``in_use_window`` seconds and refusing only if every probe found the file
   open. Limits: it cannot tell which program holds the file (a database
   browser or a long scan in ``python -m refdiver serve`` also count). Nothing
   here reads the database contents. Other systems have no share modes, so
   there the probe answers "unknown" and only the watch lock (1) refuses.

   ``python -m refdiver watch`` takes the same watch lock (``acquire_watch_lock``)
   and refuses to start when it is held, so the desktop app and ``watch`` refuse
   each other whichever starts first. The browser server takes no lock.
"""

from __future__ import annotations

import ctypes
import logging
import os
import sqlite3
import sys
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from watchdog.observers import Observer

from refdiver import db, filelock, rename, scan, watchcfg
from refdiver.contact import Contact
from refdiver.pipeline import DoiLookup, PipelineResult, run_pipeline
from refdiver.watcher import (
    DEFAULT_DEBOUNCE,
    DEFAULT_MAX_WAIT,
    DEFAULT_POLL_INTERVAL,
    DEFAULT_RETRY_DELAY,
    Watcher,
)

logger = logging.getLogger(__name__)

THREAD_NAME = "refdiver-watch"
SCAN_THREAD_NAME = "refdiver-scan"  # the name scanjob.ScanManager gives its thread
LOCK_SUFFIX = "-watch.lock"
DEFAULT_IN_USE_WINDOW = 1.0  # seconds over which the "open elsewhere" probe must keep failing
_IN_USE_PROBES = 5

# lookup_factory(conn) -> the DOI lookup used by the pipeline; ``close()`` is
# called on it at the end if it has one.
LookupFactory = Callable[[sqlite3.Connection], DoiLookup]


class SecondWriterError(RuntimeError):
    """Another watcher (or program) already writes to this database."""


@dataclass(frozen=True)
class QuitReport:
    """Outcome of ``quit_when_safe``: ``safe`` when nothing was still running."""

    safe: bool
    still_running: list[str] = field(default_factory=list)
    waited: float = 0.0

    def message(self) -> str:
        """One line for the tray / log."""
        if self.safe:
            return "refdiver: nothing running; safe to quit"
        return (f"refdiver: still running after {self.waited:.1f} s: "
                + "; ".join(self.still_running))


# -- in-process activity -----------------------------------------------------------


def _registered_batches() -> int:
    """Number of batches this process is running, from the shared owner registry.

    ``rename`` and ``duplicates`` both register a batch's owner there before
    logging it and remove it after its last op (``rename._running_owner``);
    read only, under its lock.
    """
    with rename._running_lock:
        return len(rename._running_owners)


def process_activity() -> list[str]:
    """What in this process (outside the watcher) would be cut off by quitting now."""
    found: list[str] = []
    scans = sum(1 for t in threading.enumerate() if t.name == SCAN_THREAD_NAME and t.is_alive())
    if scans:
        found.append("a library scan (Watched folders page)")
    if n := _registered_batches():
        found.append("a rename or duplicate-removal batch" if n == 1
                     else f"{n} rename or duplicate-removal batches")
    return found


# -- second-writer guard -------------------------------------------------------------


class _WatchLock:
    """Byte-0 lock on ``<db>-watch.lock``; ``acquire`` returns None if held elsewhere."""

    def __init__(self, path: Path, fd: int) -> None:
        self.path = path
        self._fd: int | None = fd
        self._lock = threading.Lock()

    @classmethod
    def acquire(cls, db_path: Path) -> _WatchLock | None:
        path = db_path.with_name(db_path.name + LOCK_SUFFIX)
        fd = os.open(path, os.O_RDWR | os.O_CREAT)
        try:
            locked = filelock.try_lock(fd)
        except BaseException:
            os.close(fd)
            raise
        if not locked:
            os.close(fd)
            return None
        return cls(path, fd)

    def release(self) -> None:
        """Drop the lock (safe to call twice, from any thread). The file stays."""
        with self._lock:
            fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            filelock.unlock(fd)  # errors ignored: closing the handle drops the lock anyway
        finally:
            os.close(fd)


def acquire_watch_lock(db_path: str | Path) -> _WatchLock | None:
    """Take the watch lock of ``db_path`` (``<db>-watch.lock``) for the caller's lifetime.

    The same lock ``WatchController.start`` takes. Returns the lock (call its
    ``release()`` when done) or None when another watcher (the desktop app or
    another ``python -m refdiver watch``) holds it. The OS drops the lock when
    the process dies. Creates the database's folder if it is missing.
    """
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    return _WatchLock.acquire(path)


_GENERIC_READ = 0x80000000
_OPEN_EXISTING = 3
_FILE_ATTRIBUTE_NORMAL = 0x80
_ERROR_SHARING_VIOLATION = 32
_INVALID_HANDLE = ctypes.c_void_p(-1).value

_CreateFileW: Any = None  # Windows only: the probe below has no equivalent elsewhere
_CloseHandle: Any = None
if sys.platform == "win32":
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _CreateFileW = _kernel32.CreateFileW
    _CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    _CreateFileW.restype = wintypes.HANDLE
    _CloseHandle = _kernel32.CloseHandle
    _CloseHandle.argtypes = [wintypes.HANDLE]
    _CloseHandle.restype = wintypes.BOOL


def _open_elsewhere_once(path: Path) -> bool | None:
    """True if another handle has ``path`` open, False if not, None if unknown.

    Opens the file for reading with no sharing and closes it at once; reads
    nothing. A cloud-only file is never opened (None): the database should
    not be in OneDrive, but the probe must not hydrate anything. Off Windows
    there are no share modes to probe with, so the answer is always None.
    """
    if _CreateFileW is None:
        return None
    try:
        st = path.stat()
    except FileNotFoundError:
        return False
    except OSError:
        return None
    if scan.is_cloud_only(scan.file_attributes(st)):
        return None
    handle = _CreateFileW(str(path), _GENERIC_READ, 0, None, _OPEN_EXISTING,
                          _FILE_ATTRIBUTE_NORMAL, None)
    if handle is None or handle == _INVALID_HANDLE:
        return True if ctypes.get_last_error() == _ERROR_SHARING_VIOLATION else None
    _CloseHandle(handle)
    return False


def db_open_elsewhere(db_path: str | Path, window: float = DEFAULT_IN_USE_WINDOW) -> bool:
    """True if the database file stayed open in another handle for ``window`` seconds.

    Probes ``_IN_USE_PROBES`` times spread over ``window``; one probe that
    finds the file free (or cannot tell) is enough to say no, so a web
    request's short-lived connection does not count.
    """
    path = Path(db_path)
    for i in range(_IN_USE_PROBES):
        if i:
            time.sleep(window / (_IN_USE_PROBES - 1))
        if _open_elsewhere_once(path) is not True:
            return False
    return True


# -- the controller ----------------------------------------------------------------


class WatchController:
    """Runs one ``Watcher`` on a worker thread; see the module docstring."""

    def __init__(
        self,
        db_path: str | Path,
        root: str | Path,
        folders: Iterable[str | Path],
        *,
        mailto: str | Contact | None = None,
        lookup_factory: LookupFactory | None = None,
        debounce: float = DEFAULT_DEBOUNCE,
        max_wait: float = DEFAULT_MAX_WAIT,
        retry_delay: float = DEFAULT_RETRY_DELAY,
        poll_interval: float = DEFAULT_POLL_INTERVAL,
        observer_factory: Callable[[], Any] = Observer,
        on_result: Callable[[str, PipelineResult], None] | None = None,
        in_use_window: float = DEFAULT_IN_USE_WINDOW,
        config_path: str | Path | None = None,
    ) -> None:
        if str(db_path) == ":memory:":
            raise ValueError("The watcher needs a database file (the worker opens its own connection)")
        if lookup_factory is None:
            if mailto is None:
                raise ValueError("Give mailto (may be empty) or a lookup_factory")
            lookup_factory = _crossref_factory(mailto)
        self.db_path = Path(db_path)
        self.root = Path(root)
        self.folders = [str(f) for f in folders]
        self._lookup_factory = lookup_factory
        self._watcher_args: dict[str, Any] = {
            "debounce": debounce, "max_wait": max_wait, "retry_delay": retry_delay,
            "poll_interval": poll_interval, "observer_factory": observer_factory,
            "on_result": on_result,
        }
        self.poll_interval = poll_interval
        self.in_use_window = in_use_window
        # With a config path the worker follows edits of its ``watched_folders``
        # (the Watched folders page writes them): see ``_follow_watch_list``.
        self._config_path = Path(config_path) if config_path is not None else None
        self._config_sig: tuple[int, int] | None = None
        # _lock guards everything below and every observer start / stop, so
        # pause / resume / stop and the worker never race on the observer.
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._thread: threading.Thread | None = None
        self._watch_lock: _WatchLock | None = None
        self._watcher: Watcher | None = None
        self._paused = False
        self._rescan: str | None = "startup"  # label of the full rescan still to run
        self._working: str | None = None  # what the worker is doing now
        self._started_ok = False  # the worker got as far as running the observer
        self._finished = False  # the worker has stopped its observer for good
        self._error: BaseException | None = None

    # -- lifecycle ---------------------------------------------------------------

    def start(self, timeout: float = 10.0) -> None:
        """Take the second-writer guard and start the worker.

        Returns once the observer runs (the startup rescan continues in the
        background). Raises ``SecondWriterError`` if another watcher or
        program writes to the same database, RuntimeError if already started,
        and re-raises a failure of the worker's set-up (e.g. the database).
        """
        if self._thread is not None:
            raise RuntimeError("WatchController already started")
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        lock = _WatchLock.acquire(self.db_path)
        if lock is None:
            raise SecondWriterError(
                f"Another refdiver watcher is already running on {self.db_path}. Only one "
                "watcher may write to a library; close the other refdiver desktop app, or stop "
                "the running 'watch', first."
            )
        if db_open_elsewhere(self.db_path, self.in_use_window):
            lock.release()
            raise SecondWriterError(
                f"The library database {self.db_path} is open in another program, most likely "
                "'python -m refdiver watch' (or a scan in 'python -m refdiver serve'). "
                "Stop it first (Ctrl-C in its window), then start the desktop app again."
            )
        self._watch_lock = lock
        self._thread = threading.Thread(target=self._run, name=THREAD_NAME, daemon=True)
        try:
            self._thread.start()
        except BaseException:
            lock.release()
            raise
        if not self._ready.wait(timeout):
            self.request_stop()
            raise RuntimeError("The watcher did not start in time")
        if not self._started_ok:
            raise RuntimeError(f"The watcher could not start: {self._error}") from self._error

    def pause(self) -> None:
        """Stop the observer and stop processing; queued folders stay queued."""
        with self._lock:
            if self._paused:
                return
            self._paused = True
            if self._watcher is not None:
                self._watcher.stop_observer()

    def resume(self) -> None:
        """Restart the observer, then (on the worker) rescan for what changed while paused.

        A no-op when not paused or when stopping. If the observer cannot be
        restarted the controller stays paused and the error is raised.
        """
        with self._lock:
            if not self._paused or self._stop.is_set() or self._finished:
                return
            if self._watcher is not None:
                self._watcher.watch_errors.clear()
                try:
                    self._watcher.start_observer()
                except BaseException:
                    self._watcher.stop_observer()
                    raise
            self._paused = False
            if self._rescan is None:
                self._rescan = "resume"

    def request_stop(self) -> None:
        """Ask the worker to end after its current step; returns at once."""
        with self._lock:
            self._stop.set()

    def stop(self, timeout: float = 30.0) -> bool:
        """Stop the watcher and wait for the worker (and its current scan) to end.

        True when the worker has ended (also when never started); False when it
        was still running after ``timeout`` seconds (it ends after its scan).
        """
        self.request_stop()
        thread = self._thread
        if thread is None:
            return True
        if thread is not threading.current_thread():
            thread.join(timeout)
        return not thread.is_alive()

    # -- state -------------------------------------------------------------------

    @property
    def paused(self) -> bool:
        with self._lock:
            return self._paused

    @property
    def running(self) -> bool:
        """True while the worker thread is alive."""
        return self._thread is not None and self._thread.is_alive()

    @property
    def error(self) -> BaseException | None:
        """The exception that ended the worker, if any."""
        return self._error

    @property
    def watch_errors(self) -> list[tuple[str, str]]:
        """Watched folders the observer could not watch: (folder, message)."""
        with self._lock:
            return list(self._watcher.watch_errors) if self._watcher is not None else []

    def pending(self) -> list[str]:
        """Folders queued for a rescan (kept across pause / resume)."""
        with self._lock:
            watcher = self._watcher
        return watcher.collector.pending() if watcher is not None else []

    def activity(self) -> list[str]:
        """What in this process is mid-way and would be cut off by quitting."""
        with self._lock:
            working = self._working
        found = [f"the folder watcher ({working})"] if working else []
        return found + process_activity()

    def busy(self) -> bool:
        """True while a watcher scan, a library scan, a rename or a duplicate batch runs."""
        return bool(self.activity())

    def quit_when_safe(self, timeout: float = 30.0, poll: float = 0.05) -> QuitReport:
        """Stop the watcher and wait until nothing is running, at most ``timeout`` s.

        The watcher starts no new scan; its current one finishes. Batches and
        scans of the web app are waited for, never interrupted. Close the
        window first so no new batch starts while waiting, and stop the server
        right after. On timeout the report lists what still runs; nothing is
        killed and the watcher still ends once its scan is done.
        """
        started = time.monotonic()
        deadline = started + timeout
        self.request_stop()
        while True:
            still = self.activity()
            if not still and self.running:  # between steps: ends (closes its connection) at once
                still = ["the folder watcher (stopping)"]
            remaining = deadline - time.monotonic()
            if not still or remaining <= 0:
                break
            time.sleep(min(poll, remaining))
        return QuitReport(safe=not still, still_running=still,
                          waited=time.monotonic() - started)

    # -- worker ------------------------------------------------------------------

    def _run(self) -> None:
        conn: sqlite3.Connection | None = None
        lookup: Any = None
        watcher: Watcher | None = None
        try:
            conn = db.open_db(self.db_path)  # this thread's own connection
            lookup = self._lookup_factory(conn)
            watcher = Watcher(conn, self.root, self.folders, lookup, **self._watcher_args)
            with self._lock:
                self._watcher = watcher
                if not self._paused and not self._stop.is_set():
                    watcher.start_observer()  # before the rescan, so nothing is missed
            self._started_ok = True
            self._ready.set()
            self._loop(watcher)
        except BaseException as exc:
            self._error = exc
            logger.exception("The folder watcher stopped with an error")
        finally:
            with self._lock:
                self._working = None
                self._finished = True  # resume() must not start an observer nobody stops
                if self._watcher is not None:
                    self._watcher.stop_observer()
                elif watcher is not None:
                    watcher.stop_observer()
            for closer in (getattr(lookup, "close", None), getattr(conn, "close", None)):
                if closer is not None:
                    try:
                        closer()
                    except Exception:
                        logger.exception("Could not close a watcher resource")
            if self._watch_lock is not None:
                self._watch_lock.release()
            self._ready.set()

    def _loop(self, watcher: Watcher) -> None:
        while True:
            watcher = self._follow_watch_list(watcher)
            # Decide the next step under the lock that stop / pause take, so
            # no step starts after a stop request or while paused.
            with self._lock:
                if self._stop.is_set():
                    return
                rescan = None if self._paused else self._rescan
                process = not self._paused and rescan is None
                if rescan is not None:
                    self._rescan = None
                    self._working = f"{rescan} rescan"
                elif process:
                    self._working = "rescan of changed folders"
            try:
                if rescan is not None:
                    self._full_rescan(watcher, rescan)
                elif process:
                    watcher.process_pending()
            finally:
                with self._lock:
                    self._working = None
            if self._stop.wait(self.poll_interval):
                return

    def _follow_watch_list(self, watcher: Watcher) -> Watcher:
        """Swap in a new ``Watcher`` when the config's ``watched_folders`` changed.

        Runs on the worker thread each tick; the file is only read when its
        mtime or size changed. A new ``Watcher`` (not an edit of the old one)
        drops the queued rescans of removed folders, which would otherwise
        re-add their files. It observes the new list (unless paused) and a
        full rescan of it is queued (it runs after Resume when paused). A
        config that cannot be read or holds a bad entry is logged and
        ignored until the file changes again.
        """
        if self._config_path is None:
            return watcher
        try:
            stat = self._config_path.stat()
        except OSError:
            return watcher
        signature = (stat.st_mtime_ns, stat.st_size)
        if signature == self._config_sig:
            return watcher
        self._config_sig = signature
        try:
            entries = watchcfg.read_watch_list(self._config_path)
            fresh = Watcher(watcher.conn, self.root, entries, watcher.lookup,
                            **self._watcher_args)
        except Exception:
            logger.exception("Could not follow the watch list in %s; keeping the old one",
                             self._config_path)
            return watcher
        if fresh.folders == watcher.folders:
            return watcher
        with self._lock:
            if self._stop.is_set() or self._finished:
                return watcher
            watcher.stop_observer()
            self._watcher = fresh
            self.folders = [str(f) for f in entries]
            if not self._paused:
                try:
                    fresh.start_observer()
                except BaseException:
                    fresh.stop_observer()
                    raise
            self._rescan = "watch list changed"
        logger.info("Watch list changed; now watching %s", ", ".join(fresh.folders) or "nothing")
        return fresh

    def _full_rescan(self, watcher: Watcher, label: str) -> None:
        """Rescan every watched folder, never hydrating (as ``Watcher.startup_rescan``
        does, plus its retry-on-failure from ``Watcher.run``), reported as ``label``."""
        try:
            result = run_pipeline(watcher.conn, watcher.root, watcher.folders, watcher.lookup,
                                  hydrate=False)
        except Exception:  # keep watching; the folders are tried again shortly
            logger.exception("Full rescan (%s) failed; will retry", label)
            for folder in watcher.folders:
                watcher.collector.schedule_retry(folder, watcher.retry_delay, recursive=True)
            return
        for rel in result.lookup_failed:
            watcher.collector.schedule_retry(rel.rpartition("/")[0], watcher.retry_delay)
        if watcher.on_result is not None:
            watcher.on_result(label, result)


def _crossref_factory(mailto: str | Contact) -> LookupFactory:
    def make(conn: sqlite3.Connection) -> DoiLookup:
        from refdiver.crossref import CrossrefClient

        return CrossrefClient(conn, mailto)

    return make
