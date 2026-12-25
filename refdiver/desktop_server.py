"""Desktop shell: run the web app in a background thread on a free loopback port.

``DesktopServer`` is the in-process counterpart of ``web.serve`` for the native
window. It binds ``127.0.0.1:0`` itself and hands the bound socket to
``uvicorn.Server``, so there is no fixed port and no bind race, and it stops
cleanly through ``Server.should_exit``. The startup reconciliation of
``web.serve`` (new-database message, ``duplicates.recover_on_startup``) is
repeated here on purpose: ``web.py`` is not edited by the desktop work.
The host stays loopback-only (``127.0.0.1``), like the HTML version.
"""

from __future__ import annotations

import socket
import threading
import time
from pathlib import Path

import uvicorn

from refdiver import db, duplicates
from refdiver.contact import Contact
from refdiver.web import DEFAULT_HOST, create_app


class DesktopServer:
    """Start / stop the refdiver web app on a free ``127.0.0.1`` port.

    The arguments mirror what ``web.serve`` passes to ``create_app``.
    """

    def __init__(
        self,
        db_path: str | Path,
        onedrive_root: str | Path | None = None,
        mailto: str | Contact | None = None,
        config_path: str | Path | None = None,
    ) -> None:
        self._db_path = db_path
        self._onedrive_root = onedrive_root
        self._mailto = mailto
        self._config_path = config_path
        self._sock: socket.socket | None = None
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None
        self._error: BaseException | None = None
        self.port: int | None = None

    def start(self) -> int:
        """Reconcile, bind a free loopback port, run the server in a daemon
        thread and return the port. Does not wait for readiness (``wait_ready``).
        """
        if self._thread is not None:
            raise RuntimeError("DesktopServer already started")
        self._reconcile()
        app = create_app(
            self._db_path, self._onedrive_root, self._mailto,
            config_path=self._config_path,
        )
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind((DEFAULT_HOST, 0))
            sock.listen(128)
            sock.setblocking(False)
        except BaseException:
            sock.close()
            raise
        self._sock = sock
        self.port = sock.getsockname()[1]
        self._server = uvicorn.Server(uvicorn.Config(app, host=DEFAULT_HOST, port=self.port))
        self._thread = threading.Thread(
            target=self._run, name="refdiver-server", daemon=True)
        self._thread.start()
        return self.port

    def wait_ready(self, timeout: float = 10.0) -> bool:
        """Block until the server accepts requests; False on timeout or when
        the server thread died (see ``error``)."""
        server, thread = self._server, self._thread
        if server is None or thread is None:
            raise RuntimeError("DesktopServer not started")
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if server.started:
                return True
            if not thread.is_alive():
                return False
            time.sleep(0.02)
        return server.started

    def stop(self, timeout: float = 10.0) -> bool:
        """Ask the server to exit, join its thread and close the socket.

        Returns True when the thread has ended (also when never started), False
        when it was still running after ``timeout`` seconds (the socket is then
        left open, since the server may still be using it).
        """
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout)
            if self._thread.is_alive():
                return False
        if self._sock is not None:
            self._sock.close()
            self._sock = None
        return True

    @property
    def error(self) -> BaseException | None:
        """The exception that ended the server thread, if any."""
        return self._error

    def _reconcile(self) -> None:
        # Same steps as web.serve, before the server answers anything.
        db_path = self._db_path
        if str(db_path) != ":memory:" and not Path(db_path).exists():
            print(f"refdiver: no database at {db_path}; starting a new, empty library there "
                  "(check db_path in the config if you expected your library)")
        conn = db.open_db(db_path)
        try:
            duplicates.recover_on_startup(conn, self._onedrive_root)
        finally:
            conn.close()

    def _run(self) -> None:
        assert self._server is not None and self._sock is not None
        try:
            self._server.run(sockets=[self._sock])
        except BaseException as exc:  # reported through ``error`` / wait_ready
            self._error = exc
