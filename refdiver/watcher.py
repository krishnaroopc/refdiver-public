"""Watch the OneDrive folders for new PDFs and keep the library up to date.

How it works:

- ``watchdog`` reports file system events on its own threads. The handler
  only filters them and notes which folder is affected (``ChangeCollector``);
  it never touches the database (SQLite connections belong to one thread).
- A folder is rescanned only after it has been quiet for ``debounce``
  seconds (bursts, e.g. OneDrive syncing a batch, collapse into one scan),
  or after ``max_wait`` seconds of continuous events so it cannot starve.
- Only PDFs count. Temp and partial files (``~$x.pdf``, ``.hidden.pdf``,
  ``x.pdf.tmp``, ``x.crdownload``, ``x.pdf~RF1234.TMP`` ...) are ignored; a
  partial file that is renamed to ``x.pdf`` when complete raises a *moved*
  event for the final name, which counts. A created or moved directory is
  rescanned recursively (a renamed folder moves all its files).
- A rescan is ``run_pipeline`` for that folder: ``scan_folder`` (which
  recognises files moved outside the app without opening them) and the
  extraction/lookup pipeline. The watcher never hydrates: cloud-only files
  are recorded and left unread (``hydrate`` is always off here), and the
  pipeline re-checks the file attributes right before reading a file.
- At start a full rescan of every watched folder runs, after the observer
  is already running, so nothing that changes during the rescan is missed.
- Files whose Crossref lookup failed are rescanned after ``retry_delay``.
- Deleting a file in the folder does nothing (the app never deletes).
"""

from __future__ import annotations

import logging
import os
import sqlite3
import sys
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from watchdog.events import (
    EVENT_TYPE_CLOSED,
    EVENT_TYPE_CREATED,
    EVENT_TYPE_MODIFIED,
    EVENT_TYPE_MOVED,
    FileSystemEvent,
    FileSystemEventHandler,
)
from watchdog.observers import Observer

from refdiver import db
from refdiver.pipeline import DoiLookup, PipelineResult, run_pipeline

logger = logging.getLogger(__name__)

DEFAULT_DEBOUNCE = 5.0
DEFAULT_MAX_WAIT = 60.0
DEFAULT_RETRY_DELAY = 300.0
DEFAULT_POLL_INTERVAL = 0.25

_FILE_EVENTS = {EVENT_TYPE_CREATED, EVENT_TYPE_MODIFIED, EVENT_TYPE_MOVED, EVENT_TYPE_CLOSED}
# Modified events on a directory fire whenever its contents change; only
# creating or moving a directory can bring in files the watcher has not seen.
_DIR_EVENTS = {EVENT_TYPE_CREATED, EVENT_TYPE_MOVED}


def is_watched_pdf(path: str | os.PathLike[str]) -> bool:
    """True for a final PDF name: ``.pdf`` suffix, not a temp/hidden/lock file.

    Names starting with ``~`` (Office/OneDrive lock and temp files) or ``.``
    are ignored. Partial downloads and OneDrive temp files end in another
    suffix (``.tmp``, ``.crdownload``, ``.part`` ...) and fail the suffix test.
    """
    name = os.path.basename(os.fspath(path))
    return name.lower().endswith(".pdf") and not name.startswith(("~", "."))


@dataclass(frozen=True)
class ScanTarget:
    """A folder to rescan: relative to the OneDrive root ('' is the root)."""

    folder: str
    recursive: bool


class ChangeCollector:
    """Thread-safe, debounced set of folders that need a rescan.

    ``clock`` is injectable so tests do not sleep.
    """

    def __init__(
        self,
        root: str | Path,
        *,
        debounce: float = DEFAULT_DEBOUNCE,
        max_wait: float = DEFAULT_MAX_WAIT,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.root = Path(root)
        self.debounce = debounce
        self.max_wait = max_wait
        self._clock = clock
        self._lock = threading.Lock()
        # folder -> [recursive, ready_at, force_at]
        self._pending: dict[str, list[Any]] = {}

    def note(self, path: str | os.PathLike[str], *, is_directory: bool) -> bool:
        """Record an event for ``path``; True if it made a folder pending.

        A file event marks its parent folder (non-recursive); a directory
        event marks the directory itself (recursive). Paths outside the
        root are ignored.
        """
        p = os.fspath(path)
        folder_path = p if is_directory else os.path.dirname(p)
        try:
            folder = db.to_rel_path(folder_path, self.root, allow_root=True)
        except ValueError:
            folder = self._rel_from_real_path(folder_path)
            if folder is None:
                return False
        self._add(folder, recursive=is_directory, delay=self.debounce, reset=True)
        return True

    def _rel_from_real_path(self, folder_path: str) -> str | None:
        """The root-relative folder of an event path given in its real form, or None.

        macOS FSEvents reports real paths: links resolved (``/var`` is
        ``/private/var``, ``~/OneDrive`` may link into ``~/Library/CloudStorage``)
        and, on a case-insensitive volume, the on-disk case. Such a path is
        matched against the root's real path, ignoring case on macOS. Windows
        and Linux report paths as watched, so nothing changes there (None).
        """
        if sys.platform == "win32":
            return None
        try:
            real_root = os.path.realpath(self.root)
        except (OSError, ValueError):
            return None
        try:
            return db.to_rel_path(folder_path, real_root, allow_root=True)
        except ValueError:
            pass
        if sys.platform != "darwin":
            return None
        path_parts = Path(os.path.normpath(folder_path)).parts
        for base in (os.fspath(self.root), real_root):
            root_parts = Path(os.path.normpath(os.path.abspath(base))).parts
            if len(path_parts) >= len(root_parts) and all(
                a.casefold() == b.casefold() for a, b in zip(path_parts, root_parts)
            ):
                try:
                    return db.normalize_rel_path(
                        "/".join(path_parts[len(root_parts):]), allow_root=True
                    )
                except ValueError:
                    return None
        return None

    def schedule_retry(self, folder: str, delay: float, *, recursive: bool = False) -> None:
        """Make ``folder`` pending in ``delay`` seconds (no-op if already pending)."""
        self._add(folder, recursive=recursive, delay=delay, reset=False)

    def _add(self, folder: str, *, recursive: bool, delay: float, reset: bool) -> None:
        now = self._clock()
        with self._lock:
            entry = self._pending.get(folder)
            if entry is None:
                self._pending[folder] = [recursive, now + delay, now + max(delay, self.max_wait)]
                return
            entry[0] = entry[0] or recursive
            if reset:
                entry[1] = now + delay

    def pop_ready(self) -> list[ScanTarget]:
        """Remove and return the folders that have been quiet long enough.

        A recursive target covers any ready target below it, which is dropped.
        """
        now = self._clock()
        with self._lock:
            ready = {
                folder: entry[0]
                for folder, entry in self._pending.items()
                if entry[1] <= now or entry[2] <= now
            }
            for folder in ready:
                del self._pending[folder]
        recursive_roots = [f for f, rec in ready.items() if rec]
        targets = [
            ScanTarget(folder, rec)
            for folder, rec in ready.items()
            if not any(_is_below(folder, top) for top in recursive_roots)
        ]
        return sorted(targets, key=lambda t: t.folder.casefold())

    def pending(self) -> list[str]:
        """Folders currently waiting (for tests and status output)."""
        with self._lock:
            return sorted(self._pending)


def _is_below(folder: str, ancestor: str) -> bool:
    """True if ``folder`` is strictly inside ``ancestor`` ('' is the root)."""
    if folder == ancestor:
        return False
    return ancestor == "" or folder.casefold().startswith(ancestor.casefold() + "/")


class PdfEventHandler(FileSystemEventHandler):
    """Turns watchdog events into ``ChangeCollector`` notes. Never raises."""

    def __init__(self, collector: ChangeCollector) -> None:
        super().__init__()
        self.collector = collector

    def on_any_event(self, event: FileSystemEvent) -> None:
        try:
            self._handle(event)
        except Exception:  # an exception would end the observer thread
            logger.exception("Ignoring a file system event that could not be handled")

    def _handle(self, event: FileSystemEvent) -> None:
        # A move is about where the file ended up (dest_path).
        path = os.fsdecode(event.dest_path or event.src_path)
        if event.is_directory:
            if event.event_type in _DIR_EVENTS:
                self.collector.note(path, is_directory=True)
        elif event.event_type in _FILE_EVENTS and is_watched_pdf(path):
            self.collector.note(path, is_directory=False)


class Watcher:
    """Startup rescan plus debounced rescans of the folders that change.

    ``observer_factory`` is injectable (tests pass a fake). All database work
    happens on the thread that calls ``startup_rescan`` / ``process_pending``
    / ``run``.
    """

    def __init__(
        self,
        conn: sqlite3.Connection,
        root: str | Path,
        folders: Iterable[str | Path],
        lookup: DoiLookup,
        *,
        debounce: float = DEFAULT_DEBOUNCE,
        max_wait: float = DEFAULT_MAX_WAIT,
        retry_delay: float = DEFAULT_RETRY_DELAY,
        poll_interval: float = DEFAULT_POLL_INTERVAL,
        observer_factory: Callable[[], Any] = Observer,
        clock: Callable[[], float] = time.monotonic,
        on_result: Callable[[str, PipelineResult], None] | None = None,
    ) -> None:
        self.conn = conn
        self.root = Path(root)
        self.folders = [db.to_rel_path(f, self.root, allow_root=True) for f in folders]
        self.lookup = lookup
        self.retry_delay = retry_delay
        self.poll_interval = poll_interval
        self.on_result = on_result
        self.collector = ChangeCollector(
            self.root, debounce=debounce, max_wait=max_wait, clock=clock
        )
        self.handler = PdfEventHandler(self.collector)
        self._observer_factory = observer_factory
        self._observer: Any = None
        # Watched folders that could not be observed: (folder, message).
        self.watch_errors: list[tuple[str, str]] = []

    # -- observer ------------------------------------------------------------

    def start_observer(self) -> None:
        """Start observing every watched folder (recursively)."""
        observer = self._observer_factory()
        for folder in self.folders:
            path = db.from_rel_path(folder, self.root)
            if not path.is_dir():  # the real observer only fails later, in start()
                logger.warning("Cannot watch %s: not a folder", folder)
                self.watch_errors.append((folder, "not a folder"))
                continue
            try:
                observer.schedule(self.handler, str(path), recursive=True)
            except OSError as exc:
                logger.warning("Cannot watch %s: %s", folder, exc)
                self.watch_errors.append((folder, str(exc)))
        observer.start()
        self._observer = observer

    def stop_observer(self) -> None:
        """Stop and join the observer (safe to call twice)."""
        observer, self._observer = self._observer, None
        if observer is not None:
            observer.stop()
            observer.join(timeout=10)

    # -- scanning ------------------------------------------------------------

    def startup_rescan(self) -> PipelineResult:
        """Full rescan of every watched folder. Never hydrates."""
        result = run_pipeline(self.conn, self.root, self.folders, self.lookup, hydrate=False)
        self._schedule_retries(result)
        self._report("startup", result)
        return result

    def process_pending(self) -> list[tuple[ScanTarget, PipelineResult]]:
        """Rescan the folders whose debounce has expired; returns what ran."""
        done: list[tuple[ScanTarget, PipelineResult]] = []
        for target in self.collector.pop_ready():
            if not db.from_rel_path(target.folder, self.root).is_dir():
                continue  # moved or deleted since the event
            try:
                result = run_pipeline(
                    self.conn,
                    self.root,
                    [target.folder],
                    self.lookup,
                    hydrate=False,
                    recursive=target.recursive,
                )
            except Exception:  # e.g. the database stayed locked: keep watching, try again
                logger.exception("Rescan of %s failed; will retry", target.folder or ".")
                self.collector.schedule_retry(
                    target.folder, self.retry_delay, recursive=target.recursive
                )
                continue
            self._schedule_retries(result)
            self._report(target.folder or ".", result)
            done.append((target, result))
        return done

    def _schedule_retries(self, result: PipelineResult) -> None:
        for rel in result.lookup_failed:
            self.collector.schedule_retry(rel.rpartition("/")[0], self.retry_delay)

    def _report(self, label: str, result: PipelineResult) -> None:
        if self.on_result is not None:
            self.on_result(label, result)

    # -- main loop -----------------------------------------------------------

    def run(self, stop: threading.Event | None = None) -> None:
        """Observe, rescan once, then process changes until ``stop`` is set.

        Without ``stop`` it runs until interrupted (Ctrl-C raises
        KeyboardInterrupt out of this call, after the observer is stopped).
        """
        stop = stop if stop is not None else threading.Event()
        self.start_observer()
        try:
            try:
                self.startup_rescan()
            except Exception:  # keep watching; the folders are tried again shortly
                logger.exception("Startup rescan failed; will retry")
                for folder in self.folders:
                    self.collector.schedule_retry(folder, self.retry_delay, recursive=True)
            while not stop.wait(self.poll_interval):
                self.process_pending()
        finally:
            self.stop_observer()


# -- CLI -----------------------------------------------------------------------


def add_watch_parser(sub: Any) -> None:
    """Register the ``watch`` sub-command on an argparse sub-parsers object."""
    cmd = sub.add_parser(
        "watch",
        help="watch the folders: full rescan now, then add new PDFs as they appear "
        "(never reads cloud-only files)",
    )
    cmd.add_argument("--config", type=Path, default=None, help="path to config.local.toml")
    cmd.add_argument(
        "--debounce",
        type=float,
        default=DEFAULT_DEBOUNCE,
        help=f"seconds a folder must be quiet before it is rescanned (default {DEFAULT_DEBOUNCE:g})",
    )


def cmd_watch(args: Any) -> int:
    """Run the watcher until Ctrl-C; returns the exit code."""
    from refdiver.config import ConfigError, load_config
    from refdiver.crossref import CrossrefClient
    from refdiver.pipeline import format_summary

    try:
        config = load_config(args.config)
    except ConfigError as exc:
        print(f"refdiver: {exc}", file=sys.stderr)
        return 2
    if not config.watched_folders:
        print("refdiver: no watched_folders configured; nothing to watch", file=sys.stderr)
        return 2

    def report(label: str, result: PipelineResult) -> None:
        busy = (
            result.matched
            or result.needs_review
            or result.lookup_failed
            or result.cloud_only_unprocessed
            or result.errors
        )
        if busy:
            print(f"[{label}]\n{format_summary(result)}", flush=True)

    from refdiver import duplicates
    from refdiver.desktop_watch import LOCK_SUFFIX, acquire_watch_lock

    # One watcher per library: the same lock the desktop app takes. Taken before
    # the database is opened, so a refused start touches nothing.
    lock = acquire_watch_lock(config.db_path)
    if lock is None:
        print(
            f"refdiver: the watch lock {config.db_path}{LOCK_SUFFIX} is held: the desktop app or "
            f"another 'watch' is already running on this library ({config.db_path}). "
            "Stop it first; only one watcher may write a library.",
            file=sys.stderr,
        )
        return 2

    conn: sqlite3.Connection | None = None
    try:
        conn = db.open_db(config.db_path)
        duplicates.recover_on_startup(conn, config.onedrive_root)
        with CrossrefClient(conn, config.mailto) as client:
            watcher = Watcher(
                conn,
                config.onedrive_root,
                config.watched_folders,
                client,
                debounce=args.debounce,
                on_result=report,
            )
            print(f"refdiver: watching {', '.join(watcher.folders)} (Ctrl-C to stop)", flush=True)
            try:
                watcher.run()
            except KeyboardInterrupt:
                print("refdiver: stopped", flush=True)
            for folder, message in watcher.watch_errors:
                print(f"refdiver: could not watch {folder}: {message}", file=sys.stderr)
    finally:
        if conn is not None:
            conn.close()
        lock.release()
    return 0
