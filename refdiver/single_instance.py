"""Single-instance guard for the desktop app.

Two desktop processes on one data directory would be two writers on one
SQLite database, so the first process takes an exclusive lock and later ones
exit after asking it to show its window.

- **Lock**: ``<data_dir>/refdiver.lock`` is opened and byte 0 is locked
  without blocking (``filelock.try_lock``: ``msvcrt.locking`` on Windows,
  ``fcntl.flock`` elsewhere). The lock is tied to the open handle, so it also
  blocks a second handle in the same process, and the OS drops it when the
  owner exits or is killed. A lock file left behind by a dead process
  is therefore harmless: nobody holds the lock, the next ``acquire`` wins.
  The file is never deleted (deleting a lock file races with a new owner).
- **Signal channel**: a tiny TCP listener on ``127.0.0.1`` with an ephemeral
  port, separate from the FastAPI app (no route, no middleware, no Origin
  rules involved). The port is written to ``<data_dir>/refdiver.port``, a
  different file from the lock because a locked byte range cannot be read by
  other processes. A TCP socket was chosen over a named pipe because the
  standard library supports it on every platform without ``ctypes`` or
  ``pywin32``; only the loopback interface is bound, so it is local-only.
- **Protocol**: the listener reads at most a few bytes and acts only on the
  exact message ``focus`` (optionally followed by a newline). It answers
  ``ok`` after calling the focus callback; any other input is dropped without
  an answer. Connections are served one at a time with a short timeout, so a
  stalled or hostile local client can neither pile up threads nor hold the
  listener for long.

The launcher sets the callback that brings the window forward::

    guard = acquire(data_dir)
    if guard is None:
        sys.exit(0)            # the running instance was told to show itself
    guard.set_focus_callback(show_window)
"""

from __future__ import annotations

import logging
import os
import socket
import threading
import time
from collections.abc import Callable
from pathlib import Path
from types import TracebackType

from refdiver import filelock

LOCK_NAME = "refdiver.lock"
PORT_NAME = "refdiver.port"
FOCUS_MESSAGE = b"focus"
ACK_MESSAGE = b"ok\n"

_LOOPBACK = "127.0.0.1"
_CLIENT_TIMEOUT = 1.0  # seconds, per signalling attempt
_CLIENT_RETRY_WINDOW = 1.5  # how long to wait for a still-starting owner
_CONN_TIMEOUT = 0.5  # listener: max time to wait for a client's bytes
_ACCEPT_POLL = 0.2  # listener: how often it checks for release
_MAX_MESSAGE = 16  # bytes read from a client; anything longer is not "focus"

log = logging.getLogger(__name__)


class Guard:
    """Holds the single-instance lock and serves focus signals until released."""

    def __init__(
        self, data_dir: Path, fd: int, listener: socket.socket
    ) -> None:
        self.data_dir = data_dir
        self._fd: int | None = fd
        self._listener = listener
        self._cb_lock = threading.Lock()
        self._callback: Callable[[], None] | None = None
        self._pending = False  # a focus arrived before a callback was set
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._serve, name="refdiver-single-instance", daemon=True
        )

    @property
    def port(self) -> int:
        """The loopback port of the signal listener."""
        return int(self._listener.getsockname()[1])

    def set_focus_callback(self, callback: Callable[[], None] | None) -> None:
        """Set what to run when a second launch asks for focus.

        The callback runs on the listener thread, so it must be quick and must
        marshal to the GUI thread itself if it needs to. A focus request that
        arrived before any callback was set fires as soon as one is set.
        """
        with self._cb_lock:
            self._callback = callback
            fire = callback is not None and self._pending
            if fire:
                self._pending = False
        if fire and callback is not None:
            self._run_callback(callback)

    def release(self) -> None:
        """Stop the listener and drop the lock. Safe to call more than once."""
        if self._fd is None:
            return
        self._stop.set()
        try:
            self._listener.close()
        except OSError:
            pass
        if self._thread.is_alive() and self._thread is not threading.current_thread():
            self._thread.join(timeout=2.0)
        fd, self._fd = self._fd, None
        try:
            _unlock(fd)
        finally:
            os.close(fd)
        # Only the owner removes the port record, and only after it is no
        # longer listening; the lock file itself stays (see module docstring).
        try:
            (self.data_dir / PORT_NAME).unlink()
        except OSError:
            pass

    def __enter__(self) -> Guard:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.release()

    def _run_callback(self, callback: Callable[[], None]) -> None:
        try:
            callback()
        except Exception:  # a broken callback must not kill the listener
            log.exception("focus callback failed")

    def _handle_focus(self) -> None:
        with self._cb_lock:
            callback = self._callback
            if callback is None:
                self._pending = True
        if callback is not None:
            self._run_callback(callback)

    def _serve(self) -> None:
        self._listener.settimeout(_ACCEPT_POLL)
        while not self._stop.is_set():
            try:
                conn, _addr = self._listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return  # listener closed by release()
            with conn:
                try:
                    conn.settimeout(_CONN_TIMEOUT)
                    data = conn.recv(_MAX_MESSAGE)
                    if data.strip() != FOCUS_MESSAGE:
                        continue
                    self._handle_focus()
                    conn.sendall(ACK_MESSAGE)
                except OSError:
                    continue


def acquire(data_dir: Path | str) -> Guard | None:
    """Become the single instance for ``data_dir``, or signal the one that is.

    Returns a ``Guard`` when this process is first. Returns None when another
    process (or another guard in this process) holds the lock; in that case a
    ``focus`` message has been sent to it on a best-effort basis and the
    caller should exit.
    """
    directory = Path(data_dir)
    directory.mkdir(parents=True, exist_ok=True)
    fd = os.open(directory / LOCK_NAME, os.O_RDWR | os.O_CREAT)
    try:
        locked = filelock.try_lock(fd)
    except BaseException:
        os.close(fd)
        raise
    if not locked:
        os.close(fd)
        _signal_focus(directory)
        return None
    try:
        # Remove a port left by a dead owner before anyone can read it.
        try:
            (directory / PORT_NAME).unlink()
        except FileNotFoundError:
            pass
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            listener.bind((_LOOPBACK, 0))
            listener.listen(4)
            guard = Guard(directory, fd, listener)
            (directory / PORT_NAME).write_text(str(guard.port), encoding="ascii")
        except BaseException:
            listener.close()
            raise
    except BaseException:
        _unlock(fd)
        os.close(fd)
        raise
    guard._thread.start()
    return guard


def _unlock(fd: int) -> None:
    """Release the byte-0 lock taken by ``acquire``."""
    filelock.unlock(fd)  # errors ignored: closing the handle drops the lock anyway


def _read_port(directory: Path) -> int | None:
    try:
        port = int((directory / PORT_NAME).read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return None
    return port if 0 < port < 65536 else None


def _signal_focus(directory: Path) -> bool:
    """Ask the running instance to show itself; True if it acknowledged.

    The owner may have taken the lock a moment ago and not yet published its
    port, so a missing or refused port is retried for a short while.
    """
    deadline = time.monotonic() + _CLIENT_RETRY_WINDOW
    while True:
        port = _read_port(directory)
        if port is not None:
            try:
                with socket.create_connection(
                    (_LOOPBACK, port), timeout=_CLIENT_TIMEOUT
                ) as conn:
                    conn.sendall(FOCUS_MESSAGE + b"\n")
                    return conn.recv(len(ACK_MESSAGE)) == ACK_MESSAGE
            except OSError:
                pass
        if time.monotonic() >= deadline:
            log.warning("could not signal the running instance in %s", directory)
            return False
        time.sleep(0.05)
