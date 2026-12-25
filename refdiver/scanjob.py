"""Run one library scan at a time in a background thread (for the web UI).

``ScanManager.start(folders)`` runs the normal pipeline
(``pipeline.run_pipeline``, the same code as the ``scan`` command) for the
given folders on a daemon thread and returns at once. The web page polls
``status()``.

Thread rules (checked against ``db``, ``pipeline`` and ``crossref``):

- A SQLite connection belongs to the thread that made it (the default
  ``check_same_thread=True`` is kept). The scan thread therefore opens its OWN
  connection with ``db.open_db`` and its own ``CrossrefClient`` on that
  connection; it shares nothing with the server's per-request connections.
- The database is in WAL mode with a busy timeout (``db.connect``), the
  pipeline commits each file on its own and holds no write transaction while
  it reads a PDF, so the server's short reads and writes are not blocked.
- ``run_pipeline`` and ``CrossrefClient`` keep their state on the instance
  or in the passed connection; there is no module-level mutable state.

Cloud-only files are never hydrated here (``hydrate`` is always False).
No file is read, moved or deleted by this module itself.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from collections.abc import Callable, Iterable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from refdiver import db
from refdiver.contact import Contact
from refdiver.crossref import CrossrefClient
from refdiver.pipeline import PipelineResult, format_summary, run_pipeline

logger = logging.getLogger(__name__)

IDLE = "idle"
RUNNING = "running"
DONE = "done"
FAILED = "failed"

MAX_ERROR_CHARS = 500

# runner(conn, root, folders, client, *, hydrate, on_file) -> PipelineResult
Runner = Callable[..., PipelineResult]
# client_factory(conn, mailto) -> a lookup object; ``close()`` is called if it has one
ClientFactory = Callable[[sqlite3.Connection, "str | Contact"], Any]


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _default_client_factory(conn: sqlite3.Connection, mailto: str | Contact) -> CrossrefClient:
    return CrossrefClient(conn, mailto)


def _result_numbers(result: PipelineResult) -> dict[str, Any]:
    """The numbers ``format_summary`` shows, plus its text and the error list."""
    return {
        "matched": len(result.matched),
        "needs_review": len(result.needs_review),
        "already_done": result.already_done,
        "lookup_failed": len(result.lookup_failed),
        "cloud_only_unprocessed": len(result.cloud_only_unprocessed),
        "errors": len(result.errors),
        "crossref_unavailable": result.crossref_unavailable,
        "deferred": len(result.deferred),
        "error_list": [[path, message] for path, message in result.errors],
        "summary": format_summary(result),
    }


class ScanManager:
    """Owns the single background scan of a library.

    ``runner`` (default ``pipeline.run_pipeline``) and ``client_factory``
    (default ``CrossrefClient(conn, mailto)``) are injectable so tests never
    reach Crossref. All state is behind one lock; ``status()`` returns a copy.
    """

    def __init__(
        self,
        db_path: str | Path,
        root: str | Path,
        mailto: str | Contact,
        *,
        runner: Runner | None = None,
        client_factory: ClientFactory | None = None,
    ) -> None:
        if str(db_path) == ":memory:":
            raise ValueError("A background scan needs a database file (it opens its own connection)")
        self.db_path = db_path
        self.root = Path(root)
        self._mailto = mailto
        self._runner: Runner = runner if runner is not None else run_pipeline
        self._client_factory: ClientFactory = (
            client_factory if client_factory is not None else _default_client_factory
        )
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._state: dict[str, Any] = self._idle_state()

    @staticmethod
    def _idle_state() -> dict[str, Any]:
        return {
            "state": IDLE,
            "folders": [],
            "started": None,
            "finished": None,
            "current_file": None,
            "files_processed": 0,
            "result": None,
            "error": None,
        }

    # -- public --------------------------------------------------------------

    def start(self, folders: Iterable[str]) -> str:
        """Start a scan of ``folders`` (stored relative paths); ``"started"`` or ``"busy"``.

        ``"busy"`` means a scan is running: nothing is changed and no thread
        is started. The previous result is replaced only by a started scan.
        """
        folder_list = [str(f) for f in folders]
        if not folder_list:
            raise ValueError("start() needs at least one folder")
        with self._lock:
            if self._state["state"] == RUNNING:
                return "busy"
            self._state = {
                **self._idle_state(),
                "state": RUNNING,
                "folders": list(folder_list),
                "started": _now(),
            }
            thread = threading.Thread(
                target=self._run, args=(folder_list,), name="refdiver-scan", daemon=True
            )
            self._thread = thread
            try:
                thread.start()
            except BaseException:  # e.g. cannot start a new thread: do not stay "running"
                self._thread = None
                self._state["state"] = FAILED
                self._state["finished"] = _now()
                self._state["error"] = "Could not start the scan thread"
                raise
        return "started"

    def status(self) -> dict[str, Any]:
        """A copy of the current state (safe to read and modify)."""
        with self._lock:
            return self._copy_state()

    def is_running(self) -> bool:
        with self._lock:
            return self._state["state"] == RUNNING

    def wait(self, timeout: float | None = None) -> bool:
        """Block until the scan thread ends; True if no scan is running afterwards."""
        with self._lock:
            thread = self._thread
        if thread is not None:
            thread.join(timeout)
        return not self.is_running()

    # -- thread --------------------------------------------------------------

    def _copy_state(self) -> dict[str, Any]:
        copy = dict(self._state)
        copy["folders"] = list(self._state["folders"])
        if self._state["result"] is not None:
            result = dict(self._state["result"])
            result["error_list"] = [list(e) for e in result["error_list"]]
            copy["result"] = result
        return copy

    def _on_file(self, rel: str) -> None:
        """Pipeline progress callback: ``rel`` is the file now being processed."""
        with self._lock:
            self._state["current_file"] = rel
            self._state["files_processed"] += 1

    def _finish(self, state: str, *, result: PipelineResult | None, error: str | None) -> None:
        numbers = _result_numbers(result) if result is not None else None  # may raise: before the lock
        with self._lock:
            self._state["state"] = state
            self._state["finished"] = _now()
            self._state["current_file"] = None
            self._state["result"] = numbers
            self._state["error"] = error

    def _run(self, folders: list[str]) -> None:
        """Thread body. Never raises: any failure is recorded as ``failed``."""
        conn: sqlite3.Connection | None = None
        client: Any = None
        result: PipelineResult | None = None
        error: str | None = None
        try:
            conn = db.open_db(self.db_path)  # this thread's own connection
            client = self._client_factory(conn, self._mailto)
            result = self._runner(
                conn, self.root, folders, client, hydrate=False, on_file=self._on_file
            )
        except Exception as exc:
            logger.exception("Background scan failed")
            error = f"{type(exc).__name__}: {exc}"[:MAX_ERROR_CHARS]
        except BaseException as exc:  # not expected in a worker thread; still never stay "running"
            error = f"{type(exc).__name__}: {exc}"[:MAX_ERROR_CHARS]
        finally:
            for closer in (getattr(client, "close", None), getattr(conn, "close", None)):
                if closer is not None:
                    try:
                        closer()
                    except Exception:
                        logger.exception("Could not close a scan resource")
        if error is None and result is not None:
            try:
                self._finish(DONE, result=result, error=None)
                return
            except Exception as exc:  # e.g. a runner that returned something odd
                error = f"{type(exc).__name__}: {exc}"[:MAX_ERROR_CHARS]
        self._finish(FAILED, result=None, error=error or "The scan returned no result")
