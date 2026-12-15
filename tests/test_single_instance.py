"""Tests for refdiver.single_instance: temp data dirs, real locks, real sockets.

Windows file locks are per handle, so two guards in one process exclude each
other the same way two processes do; the subprocess tests confirm that a real
second process is excluded too, and that killing the owner frees the lock.
"""

from __future__ import annotations

import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from refdiver import single_instance
from refdiver.single_instance import LOCK_NAME, PORT_NAME, Guard, acquire

REPO_ROOT = Path(__file__).resolve().parent.parent

OWNER_SCRIPT = """
import pathlib, sys
from refdiver.single_instance import acquire

data_dir, marker = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
guard = acquire(data_dir)
if guard is None:
    print("DENIED", flush=True)
    sys.exit(3)
guard.set_focus_callback(lambda: marker.write_text("focused"))
print("READY", flush=True)
sys.stdin.read()  # run until the parent closes stdin or kills us
"""


@pytest.fixture
def guards() -> Iterator[list[Guard]]:
    """Collect guards so a failing test still releases its lock and socket."""
    held: list[Guard] = []
    yield held
    for guard in held:
        guard.release()


@pytest.fixture
def procs() -> Iterator[list[subprocess.Popen[str]]]:
    """Collect subprocesses so none outlives its test."""
    started: list[subprocess.Popen[str]] = []
    yield started
    for proc in started:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()


def _take(guards: list[Guard], data_dir: Path) -> Guard:
    guard = acquire(data_dir)
    assert guard is not None
    guards.append(guard)
    return guard


def _wait_for(condition: Callable[[], bool], timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return condition()


def _start_owner(
    procs: list[subprocess.Popen[str]], data_dir: Path, marker: Path
) -> subprocess.Popen[str]:
    proc = subprocess.Popen(
        [sys.executable, "-c", OWNER_SCRIPT, str(data_dir), str(marker)],
        cwd=REPO_ROOT,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    procs.append(proc)
    return proc


def _send_raw(port: int, payload: bytes) -> bytes:
    """Send raw bytes to the signal port and return whatever comes back."""
    with socket.create_connection(("127.0.0.1", port), timeout=2.0) as conn:
        conn.sendall(payload)
        conn.settimeout(1.0)
        try:
            return conn.recv(64)
        except OSError:  # timeout: the listener chose not to answer
            return b""


def test_second_acquire_returns_none_and_fires_callback(
    tmp_path: Path, guards: list[Guard]
) -> None:
    first = _take(guards, tmp_path)
    fired = threading.Event()
    first.set_focus_callback(fired.set)

    assert acquire(tmp_path) is None
    # The callback runs before the listener acknowledges, so it has fired.
    assert fired.is_set()

    assert acquire(tmp_path) is None
    assert fired.wait(2.0)


def test_acquire_after_release_succeeds(tmp_path: Path, guards: list[Guard]) -> None:
    first = _take(guards, tmp_path)
    assert acquire(tmp_path) is None
    first.release()
    first.release()  # idempotent

    second = _take(guards, tmp_path)
    assert second.port > 0
    assert acquire(tmp_path) is None


def test_release_removes_port_file_and_closes_listener(
    tmp_path: Path, guards: list[Guard]
) -> None:
    guard = _take(guards, tmp_path)
    port = guard.port
    assert (tmp_path / PORT_NAME).read_text(encoding="ascii") == str(port)

    guard.release()

    assert not (tmp_path / PORT_NAME).exists()
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", port), timeout=1.0).close()


def test_context_manager_releases(tmp_path: Path) -> None:
    with acquire(tmp_path) as guard:
        assert guard is not None
        assert acquire(tmp_path) is None
    new = acquire(tmp_path)
    assert new is not None
    new.release()


def test_different_data_dirs_do_not_block_each_other(
    tmp_path: Path, guards: list[Guard]
) -> None:
    a = tmp_path / "a"
    b = tmp_path / "b"
    first = _take(guards, a)
    second = _take(guards, b)
    assert first.port != second.port

    fired_a: list[str] = []
    fired_b: list[str] = []
    first.set_focus_callback(lambda: fired_a.append("a"))
    second.set_focus_callback(lambda: fired_b.append("b"))

    assert acquire(a) is None
    assert fired_a == ["a"]
    assert fired_b == []  # the signal went to the right instance


def test_creates_missing_data_dir(tmp_path: Path, guards: list[Guard]) -> None:
    nested = tmp_path / "deep" / "er"
    _take(guards, nested)
    assert (nested / LOCK_NAME).is_file()


def test_stale_lock_and_port_files_do_not_block(
    tmp_path: Path, guards: list[Guard]
) -> None:
    # What a crashed owner leaves behind: a lock file with content nobody
    # holds, and a port file pointing at a port nothing listens on.
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        dead_port = probe.getsockname()[1]
    (tmp_path / LOCK_NAME).write_text("stale", encoding="ascii")
    (tmp_path / PORT_NAME).write_text(str(dead_port), encoding="ascii")

    guard = _take(guards, tmp_path)

    assert (tmp_path / PORT_NAME).read_text(encoding="ascii") == str(guard.port)
    assert acquire(tmp_path) is None


def test_listener_ignores_anything_but_focus(
    tmp_path: Path, guards: list[Guard]
) -> None:
    guard = _take(guards, tmp_path)
    calls: list[int] = []
    guard.set_focus_callback(lambda: calls.append(1))

    assert _send_raw(guard.port, b"GET / HTTP/1.1\r\nHost: x\r\n\r\n") == b""
    assert _send_raw(guard.port, b"focus please, and a lot more text") == b""
    assert _send_raw(guard.port, b"FOCUS") == b""
    assert _send_raw(guard.port, b"") == b""
    assert _send_raw(guard.port, b"\x00\xff\xfe") == b""
    assert calls == []

    # Silent client that never sends: the listener must move on.
    with socket.create_connection(("127.0.0.1", guard.port), timeout=2.0):
        assert _send_raw(guard.port, b"focus\n") == single_instance.ACK_MESSAGE
    assert calls == [1]


def test_listener_binds_loopback_only(tmp_path: Path, guards: list[Guard]) -> None:
    guard = _take(guards, tmp_path)
    assert guard._listener.getsockname()[0] == "127.0.0.1"


def test_focus_before_callback_is_delivered_when_set(
    tmp_path: Path, guards: list[Guard]
) -> None:
    guard = _take(guards, tmp_path)
    assert acquire(tmp_path) is None  # no callback yet; remembered

    fired = threading.Event()
    guard.set_focus_callback(fired.set)
    assert fired.is_set()

    # Delivered once, not on every later set.
    again = threading.Event()
    guard.set_focus_callback(again.set)
    assert not again.is_set()


def test_failing_callback_does_not_stop_the_listener(
    tmp_path: Path, guards: list[Guard]
) -> None:
    guard = _take(guards, tmp_path)
    calls: list[int] = []

    def flaky() -> None:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")

    guard.set_focus_callback(flaky)
    assert acquire(tmp_path) is None
    assert acquire(tmp_path) is None
    assert calls == [1, 1]


def test_release_leaves_no_listener_thread(tmp_path: Path) -> None:
    guard = acquire(tmp_path)
    assert guard is not None
    thread = guard._thread
    assert thread.is_alive()
    guard.release()
    assert not thread.is_alive()
    assert not any(t.name == "refdiver-single-instance" for t in threading.enumerate())


def test_real_second_process_is_denied_and_owner_callback_fires(
    tmp_path: Path, procs: list[subprocess.Popen[str]]
) -> None:
    marker = tmp_path / "marker.txt"
    owner = _start_owner(procs, tmp_path, marker)
    assert owner.stdout is not None
    assert owner.stdout.readline().strip() == "READY"

    second = subprocess.run(
        [sys.executable, "-c", OWNER_SCRIPT, str(tmp_path), str(tmp_path / "m2.txt")],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert second.returncode == 3, second.stderr
    assert "DENIED" in second.stdout
    assert _wait_for(marker.exists)
    assert marker.read_text() == "focused"
    assert not (tmp_path / "m2.txt").exists()
    # The parent test process cannot take the lock either.
    assert acquire(tmp_path) is None


def test_killing_the_owner_process_frees_the_lock(
    tmp_path: Path, procs: list[subprocess.Popen[str]], guards: list[Guard]
) -> None:
    owner = _start_owner(procs, tmp_path, tmp_path / "marker.txt")
    assert owner.stdout is not None
    assert owner.stdout.readline().strip() == "READY"
    assert acquire(tmp_path) is None

    owner.kill()  # no release(), no cleanup: a crash
    owner.wait(timeout=10)

    # The lock file and the dead owner's port file are still there.
    assert (tmp_path / LOCK_NAME).exists()
    assert (tmp_path / PORT_NAME).exists()
    guard = _take(guards, tmp_path)
    assert (tmp_path / PORT_NAME).read_text(encoding="ascii") == str(guard.port)


def test_parent_guard_blocks_a_real_second_process(
    tmp_path: Path, guards: list[Guard]
) -> None:
    guard = _take(guards, tmp_path)
    fired = threading.Event()
    guard.set_focus_callback(fired.set)

    second = subprocess.run(
        [sys.executable, "-c", OWNER_SCRIPT, str(tmp_path), str(tmp_path / "m.txt")],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert second.returncode == 3, second.stderr
    assert fired.wait(2.0)

    # After a clean release the next process (here: this one) can take over.
    guard.release()
    _take(guards, tmp_path)
