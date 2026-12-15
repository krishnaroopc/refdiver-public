"""Tests for refdiver.filelock: one non-blocking byte lock for Windows and POSIX.

``filelock`` is shared by the single-instance guard and the watch lock (the
desktop app's ``WatchController`` and ``python -m refdiver watch``), so the
rule "two writers on one SQLite database stay impossible" rests on it.

- Importing every ``refdiver`` module is checked in a child process with
  ``msvcrt`` (and Windows-only ``ctypes`` names) blocked and ``sys.platform``
  set to ``linux``.
- The POSIX path runs against a fake ``fcntl`` module that models ``flock``
  (one holder per file, per open descriptor, dropped on unlock or close).
- The real platform's lock (``msvcrt`` here on Windows, ``fcntl.flock`` on a
  POSIX machine) is checked with real subprocesses, plus a child that uses the
  raw OS call, so the helper is known to take the genuine lock.

Every path is inside the pytest temp dir and every config has an ABSOLUTE
``db_path`` there; nothing here opens the real library or its watch lock.
"""

from __future__ import annotations

import ast
import errno
import json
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

from refdiver import db, desktop_watch, filelock, single_instance, watcher
from refdiver.config import load_config
from refdiver.desktop_watch import (
    LOCK_SUFFIX,
    SecondWriterError,
    WatchController,
    acquire_watch_lock,
)

REPO = Path(__file__).resolve().parents[1]
PACKAGE = REPO / "refdiver"
HAS_FCNTL = sys.platform != "win32"  # fcntl exists on every POSIX Python, never on Windows
CHILD_TIMEOUT = 60.0  # a child process: Python start-up plus imports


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


def _wait_for(condition: Callable[[], bool], timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return condition()


def _child_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k != "REFDIVER_HOME"}
    env["PYTHONPATH"] = str(REPO)
    return env


# --- every module imports without msvcrt, on a faked Linux ------------------------------------------

IMPORT_SCRIPT = r"""
import ast, ctypes, importlib, json, pathlib, pkgutil, sys

package = pathlib.Path(sys.argv[1])
probe_dir = sys.argv[2]
names = sorted("refdiver." + m.name for m in pkgutil.iter_modules([str(package)]))

# Third-party and standard modules are imported first, on the real platform:
# on a real Linux machine they pick their own Linux backends, which do not
# exist here. Only refdiver's own code then runs under the fake platform.
external = set()
for path in package.glob("*.py"):
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            external.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            external.add(node.module)
external = {n for n in external if n.split(".")[0] not in {"refdiver", "msvcrt", "fcntl"}}
for name in sorted(external):
    try:
        importlib.import_module(name)
    except Exception:
        pass  # optional dependency; refdiver's own import decides below

# Block what does not exist on Linux.
sys.modules["msvcrt"] = None
sys.modules["ctypes.wintypes"] = None
for attr in ("WinDLL", "windll", "OleDLL", "oledll", "WINFUNCTYPE", "wintypes"):
    if hasattr(ctypes, attr):
        delattr(ctypes, attr)
sys.platform = "linux"

checks = {}
try:
    import msvcrt  # noqa: F401
    checks["msvcrt_blocked"] = False
except ImportError:
    checks["msvcrt_blocked"] = True
sys.path.insert(0, probe_dir)
try:
    import probe_needs_msvcrt  # noqa: F401
    checks["probe_refused"] = False
except ImportError:
    checks["probe_refused"] = True

failed = {}
for name in names:
    try:
        importlib.import_module(name)
    except BaseException as exc:
        failed[name] = f"{type(exc).__name__}: {exc}"

from refdiver import desktop_watch
checks["probe_off_windows"] = desktop_watch._CreateFileW is None
checks["platform"] = sys.platform
print(json.dumps({"names": names, "failed": failed, "checks": checks}))
"""


def test_every_module_imports_with_msvcrt_blocked_on_a_faked_linux(tmp_path: Path) -> None:
    probe_dir = tmp_path / "probe"
    probe_dir.mkdir()
    (probe_dir / "probe_needs_msvcrt.py").write_text("import msvcrt\n", encoding="utf-8")
    done = subprocess.run(
        [sys.executable, "-c", IMPORT_SCRIPT, str(PACKAGE), str(probe_dir)],
        cwd=tmp_path, env=_child_env(), capture_output=True, text=True, timeout=180,
    )
    assert done.returncode == 0, done.stderr
    result = json.loads(done.stdout.strip().splitlines()[-1])
    # The harness really blocks: a module that imports msvcrt fails to import.
    assert result["checks"]["msvcrt_blocked"] is True
    assert result["checks"]["probe_refused"] is True
    assert result["checks"]["platform"] == "linux"
    assert len(result["names"]) >= 30, result["names"]  # it saw the whole package
    for name in ("refdiver.filelock", "refdiver.single_instance", "refdiver.desktop_watch",
                 "refdiver.watcher", "refdiver.__main__"):
        assert name in result["names"]
    assert result["failed"] == {}, result["failed"]
    # Off Windows the share-mode probe is not set up (no kernel32).
    assert result["checks"]["probe_off_windows"] is True


def _module_level_imports(path: Path) -> set[str]:
    """Top-level names imported by statements that run when the module is imported."""
    found: set[str] = set()
    tree = ast.parse(path.read_text(encoding="utf-8"))
    pending: list[ast.stmt] = list(tree.body)
    while pending:
        node = pending.pop()
        if isinstance(node, ast.Import):
            found.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            found.add(node.module.split(".")[0])
        elif isinstance(node, ast.Try):
            pending.extend(node.body)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.If)):
            continue  # function bodies run later; `if sys.platform` blocks are gated
    return found


def test_no_module_imports_msvcrt_or_fcntl_at_module_level() -> None:
    offenders = {
        path.name: sorted(_module_level_imports(path) & {"msvcrt", "fcntl"})
        for path in PACKAGE.glob("*.py")
    }
    assert {k: v for k, v in offenders.items() if v} == {}


# --- the POSIX path, with a fake fcntl ----------------------------------------------------------------


class FakeFcntl:
    """Models ``fcntl.flock``: one exclusive holder per file, per open descriptor.

    A lock is dropped by ``LOCK_UN`` or by closing the holding descriptor (the
    test patches ``os.close`` to tell the fake, as the kernel would know).
    """

    LOCK_SH, LOCK_EX, LOCK_NB, LOCK_UN = 1, 2, 4, 8

    def __init__(self) -> None:
        self.holders: dict[tuple[int, int], int] = {}
        self.calls: list[tuple[int, int]] = []
        self.error: OSError | None = None  # raised by the next lock attempt

    @staticmethod
    def _key(fd: int) -> tuple[int, int]:
        st = os.fstat(fd)
        return (st.st_dev, st.st_ino)

    def flock(self, fd: int, operation: int) -> None:
        self.calls.append((fd, operation))
        key = self._key(fd)
        if operation & self.LOCK_UN:
            if self.holders.get(key) == fd:
                del self.holders[key]
            return
        assert operation & self.LOCK_EX, "only exclusive locks are expected"
        if self.error is not None:
            error, self.error = self.error, None
            raise error
        holder = self.holders.get(key)
        if holder is not None and holder != fd:
            assert operation & self.LOCK_NB, "a blocking flock would hang the caller"
            raise BlockingIOError(errno.EWOULDBLOCK, "Resource temporarily unavailable")
        self.holders[key] = fd

    def closed(self, fd: int) -> None:
        for key, holder in list(self.holders.items()):
            if holder == fd:
                del self.holders[key]

    def held(self, path: Path) -> bool:
        st = os.stat(path)
        return (st.st_dev, st.st_ino) in self.holders


@pytest.fixture
def posix(monkeypatch: pytest.MonkeyPatch) -> FakeFcntl:
    """Pretend to be Linux: a fake ``fcntl``, and ``msvcrt`` unavailable."""
    fake = FakeFcntl()
    monkeypatch.setitem(sys.modules, "fcntl", fake)
    monkeypatch.setitem(sys.modules, "msvcrt", None)  # any use of it now raises ImportError
    real_close = os.close

    def close(fd: int) -> None:
        fake.closed(fd)
        real_close(fd)

    monkeypatch.setattr(os, "close", close)
    monkeypatch.setattr(sys, "platform", "linux")
    return fake


def _open(path: Path) -> int:
    return os.open(path, os.O_RDWR | os.O_CREAT)


def _is_open(fd: int) -> bool:
    try:
        os.fstat(fd)
    except OSError:
        return False
    return True


def test_posix_lock_granted_with_exclusive_non_blocking_flock(tmp_path: Path, posix: FakeFcntl) -> None:
    path = tmp_path / "a.lock"
    fd = _open(path)
    try:
        assert filelock.try_lock(fd) is True
        assert posix.calls == [(fd, FakeFcntl.LOCK_EX | FakeFcntl.LOCK_NB)]
        assert posix.held(path)
    finally:
        os.close(fd)


def test_posix_lock_refused_to_a_second_descriptor(tmp_path: Path, posix: FakeFcntl) -> None:
    path = tmp_path / "a.lock"
    first, second = _open(path), _open(path)
    try:
        assert filelock.try_lock(first) is True
        assert filelock.try_lock(second) is False
        assert posix.holders == {FakeFcntl._key(first): first}  # the owner keeps it
    finally:
        os.close(first)
        os.close(second)


def test_posix_unlock_releases(tmp_path: Path, posix: FakeFcntl) -> None:
    path = tmp_path / "a.lock"
    first, second = _open(path), _open(path)
    try:
        assert filelock.try_lock(first) is True
        filelock.unlock(first)
        assert (first, FakeFcntl.LOCK_UN) in posix.calls
        assert not posix.held(path)
        assert filelock.try_lock(second) is True
    finally:
        os.close(first)
        os.close(second)


def test_posix_close_releases(tmp_path: Path, posix: FakeFcntl) -> None:
    path = tmp_path / "a.lock"
    first = _open(path)
    assert filelock.try_lock(first) is True
    os.close(first)
    second = _open(path)
    try:
        assert filelock.try_lock(second) is True
    finally:
        os.close(second)


@pytest.mark.parametrize("code", [errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES])
def test_posix_held_errnos_mean_refused(tmp_path: Path, posix: FakeFcntl, code: int) -> None:
    fd = _open(tmp_path / "a.lock")
    try:
        posix.error = OSError(code, "held")
        assert filelock.try_lock(fd) is False
    finally:
        os.close(fd)


def test_posix_other_errors_are_raised_never_reported_as_success(
    tmp_path: Path, posix: FakeFcntl
) -> None:
    fd = _open(tmp_path / "a.lock")
    try:
        posix.error = OSError(errno.ENOLCK, "No locks available")
        with pytest.raises(OSError) as info:
            filelock.try_lock(fd)
        assert info.value.errno == errno.ENOLCK
    finally:
        os.close(fd)


def test_posix_unlock_ignores_errors(tmp_path: Path, posix: FakeFcntl, monkeypatch) -> None:
    def broken(fd: int, operation: int) -> None:
        raise OSError(errno.EBADF, "bad")

    monkeypatch.setattr(posix, "flock", broken)
    filelock.unlock(5)  # no error: closing the descriptor drops the lock anyway


def test_posix_watch_lock_granted_refused_released(tmp_path: Path, posix: FakeFcntl) -> None:
    db_path = tmp_path / "lib" / "lib.sqlite"
    first = acquire_watch_lock(db_path)
    assert first is not None
    lock_path = db_path.with_name(db_path.name + LOCK_SUFFIX)
    assert first.path == lock_path and posix.held(lock_path)
    assert acquire_watch_lock(db_path) is None
    fd = first._fd
    first.release()
    first.release()  # twice is fine
    assert fd is not None and not _is_open(fd)  # the descriptor is closed
    assert not posix.held(lock_path)
    assert (fd, FakeFcntl.LOCK_UN) in posix.calls
    again = acquire_watch_lock(db_path)
    assert again is not None
    again.release()


def test_posix_watch_lock_closes_the_descriptor_when_locking_fails(
    tmp_path: Path, posix: FakeFcntl, monkeypatch
) -> None:
    opened: list[int] = []
    real_open = os.open

    def spy_open(*args: Any, **kwargs: Any) -> int:
        fd = real_open(*args, **kwargs)
        opened.append(fd)
        return fd

    monkeypatch.setattr(os, "open", spy_open)
    posix.error = OSError(errno.ENOLCK, "No locks available")
    with pytest.raises(OSError):
        acquire_watch_lock(tmp_path / "lib.sqlite")
    posix.error = OSError(errno.ENOLCK, "No locks available")
    with pytest.raises(OSError):
        single_instance.acquire(tmp_path / "data")
    assert len(opened) == 2 and not any(_is_open(fd) for fd in opened)


def test_posix_single_instance_refuses_and_signals_focus(tmp_path: Path, posix: FakeFcntl) -> None:
    data_dir = tmp_path / "data"
    focused = threading.Event()
    guard = single_instance.acquire(data_dir)
    assert guard is not None
    try:
        guard.set_focus_callback(focused.set)
        assert posix.held(data_dir / single_instance.LOCK_NAME)
        assert single_instance.acquire(data_dir) is None
        assert focused.wait(5), "the running instance was not asked for focus"
    finally:
        fd = guard._fd
        guard.release()
    assert fd is not None and not _is_open(fd)  # the descriptor is closed
    assert (fd, FakeFcntl.LOCK_UN) in posix.calls
    assert not posix.held(data_dir / single_instance.LOCK_NAME)
    again = single_instance.acquire(data_dir)
    assert again is not None
    _release_guard(again)


def _release_guard(guard: single_instance.Guard) -> None:
    """Release once the listener thread is serving.

    ``Guard._serve`` calls ``settimeout`` before its loop, so a release in
    the instant after ``acquire`` can close the socket first and the thread
    logs an unhandled OSError (harmless, but noise in the test run).
    """
    assert single_instance._signal_focus(guard.data_dir), "the guard's listener did not answer"
    guard.release()


# --- the users' refusals: messages and exit codes unchanged -------------------------------------------


@pytest.fixture(params=["real", "posix"])
def platform_mode(request: pytest.FixtureRequest) -> str:
    """Run a test on the real platform and again on the fake POSIX lock."""
    if request.param == "posix":
        request.getfixturevalue("posix")
    return str(request.param)


@pytest.fixture
def watch_config(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "OneDrive"
    (root / "Papers").mkdir(parents=True)
    db_path = tmp_path / "lib" / "lib.sqlite"
    cfg = tmp_path / "watch.toml"
    cfg.write_text(
        f'onedrive_root = "{root.as_posix()}"\nmailto = "test@example.invalid"\n'
        f'watched_folders = ["Papers"]\ndb_path = "{db_path.as_posix()}"\n',
        encoding="utf-8",
    )
    config = load_config(cfg)
    assert config.db_path.is_absolute() and under(config.db_path, tmp_path), config.db_path
    return cfg, Path(config.db_path)


def test_cmd_watch_refusal_message_and_exit_code(
    platform_mode: str, watch_config: tuple[Path, Path], capsys, monkeypatch
) -> None:
    cfg, db_path = watch_config

    def no_run(self: Any, stop: Any = None) -> None:
        raise AssertionError("the watcher started although the lock is held")

    monkeypatch.setattr(watcher.Watcher, "run", no_run)
    holder = acquire_watch_lock(db_path)
    assert holder is not None
    try:
        code = watcher.cmd_watch(SimpleNamespace(config=cfg, debounce=0.2))
        out, err = capsys.readouterr()
    finally:
        holder.release()
    assert code == 2
    assert out == ""
    assert err == (
        f"refdiver: the watch lock {db_path}{LOCK_SUFFIX} is held: the desktop app or "
        f"another 'watch' is already running on this library ({db_path}). "
        "Stop it first; only one watcher may write a library.\n"
    )
    assert not db_path.exists(), "a refused start created the database"


def test_controller_refusal_message(platform_mode: str, tmp_path: Path) -> None:
    db_path = tmp_path / "lib" / "lib.sqlite"
    holder = acquire_watch_lock(db_path)
    assert holder is not None
    try:
        ctl = WatchController(db_path, tmp_path, [], lookup_factory=lambda conn: None)  # type: ignore[arg-type,return-value]
        with pytest.raises(SecondWriterError) as info:
            ctl.start()
    finally:
        holder.release()
    assert str(info.value) == (
        f"Another refdiver watcher is already running on {db_path}. Only one "
        "watcher may write to a library; close the other refdiver desktop app, or stop "
        "the running 'watch', first."
    )


def test_protocol_and_file_names_unchanged() -> None:
    assert single_instance.LOCK_NAME == "refdiver.lock"
    assert single_instance.PORT_NAME == "refdiver.port"
    assert single_instance.FOCUS_MESSAGE == b"focus"
    assert single_instance.ACK_MESSAGE == b"ok\n"
    assert LOCK_SUFFIX == "-watch.lock"


def test_probe_without_share_modes_answers_unknown(tmp_path: Path, monkeypatch) -> None:
    """Off Windows the "open elsewhere" probe cannot tell, so it never refuses."""
    path = tmp_path / "lib.sqlite"
    path.write_bytes(b"")
    monkeypatch.setattr(desktop_watch, "_CreateFileW", None)
    assert desktop_watch._open_elsewhere_once(path) is None
    assert desktop_watch.db_open_elsewhere(path, window=0.0) is False


# --- the real platform's lock, across real processes ----------------------------------------------

HOLDER_SCRIPT = r"""
import os, sys
from refdiver import filelock

fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT)
if not filelock.try_lock(fd):
    print("REFUSED", flush=True)
    sys.exit(3)
print("LOCKED", flush=True)
if sys.argv[2] == "hold":
    sys.stdin.read()  # until the parent closes stdin or kills us
"""

RAW_SCRIPT = r"""
import os, sys
fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT)
try:
    if sys.platform == "win32":
        import msvcrt
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
except OSError:
    print("REFUSED", flush=True)
    sys.exit(3)
print("LOCKED", flush=True)
"""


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


def _start_holder(procs: list[subprocess.Popen[str]], path: Path) -> subprocess.Popen[str]:
    proc = subprocess.Popen(
        [sys.executable, "-c", HOLDER_SCRIPT, str(path), "hold"],
        cwd=path.parent, env=_child_env(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True,
    )
    procs.append(proc)
    assert proc.stdout is not None
    line = proc.stdout.readline().strip()
    assert line == "LOCKED", (line, proc.stderr.read() if proc.poll() is not None else "")
    return proc


def _try_in_child(script: str, path: Path) -> str:
    done = subprocess.run(
        [sys.executable, "-c", script, str(path), "once"],
        cwd=path.parent, env=_child_env(), capture_output=True, text=True, timeout=CHILD_TIMEOUT,
    )
    out = done.stdout.strip()
    assert out in {"LOCKED", "REFUSED"}, (done.returncode, done.stdout, done.stderr)
    assert done.returncode == (0 if out == "LOCKED" else 3)
    return out


def _try_here(path: Path) -> bool:
    fd = _open(path)
    try:
        return filelock.try_lock(fd)
    finally:
        os.close(fd)  # drops the lock if it was taken


def test_real_lock_two_handles_in_one_process(tmp_path: Path) -> None:
    path = tmp_path / "a.lock"
    first, second = _open(path), _open(path)
    try:
        assert filelock.try_lock(first) is True
        assert filelock.try_lock(second) is False
        filelock.unlock(first)
        assert filelock.try_lock(second) is True
        assert filelock.try_lock(first) is False
    finally:
        os.close(first)
        os.close(second)


def test_real_users_close_their_descriptor_on_release(tmp_path: Path) -> None:
    guard = single_instance.acquire(tmp_path / "data")
    assert guard is not None
    guard_fd = guard._fd
    _release_guard(guard)
    lock = acquire_watch_lock(tmp_path / "lib.sqlite")
    assert lock is not None
    lock_fd = lock._fd
    lock.release()
    assert guard_fd is not None and lock_fd is not None
    assert not _is_open(guard_fd) and not _is_open(lock_fd)


def test_real_lock_close_without_unlock_releases(tmp_path: Path) -> None:
    path = tmp_path / "a.lock"
    first = _open(path)
    assert filelock.try_lock(first) is True
    os.close(first)
    assert _try_here(path) is True


def test_real_second_process_refused_then_free_after_kill(
    tmp_path: Path, procs: list[subprocess.Popen[str]]
) -> None:
    path = tmp_path / "a.lock"
    holder = _start_holder(procs, path)
    assert _try_in_child(HOLDER_SCRIPT, path) == "REFUSED"
    assert _try_here(path) is False
    holder.kill()
    holder.wait(timeout=10)
    assert _wait_for(lambda: _try_here(path)), "the lock outlived its killed owner"
    assert _try_in_child(HOLDER_SCRIPT, path) == "LOCKED"


def test_real_lock_free_after_clean_exit(tmp_path: Path, procs: list[subprocess.Popen[str]]) -> None:
    path = tmp_path / "a.lock"
    holder = _start_holder(procs, path)
    assert holder.stdin is not None
    holder.stdin.close()  # the holder exits without unlocking
    assert holder.wait(timeout=CHILD_TIMEOUT) == 0
    assert _wait_for(lambda: _try_here(path))


def test_helper_takes_the_genuine_os_lock(tmp_path: Path) -> None:
    """A child using the raw OS call (msvcrt / flock) is refused while the helper holds it."""
    path = tmp_path / "a.lock"
    fd = _open(path)
    try:
        assert filelock.try_lock(fd) is True
        assert _try_in_child(RAW_SCRIPT, path) == "REFUSED"
    finally:
        filelock.unlock(fd)
        os.close(fd)
    assert _try_in_child(RAW_SCRIPT, path) == "LOCKED"


@pytest.mark.skipif(not HAS_FCNTL, reason="fcntl does not exist on Windows; the CI POSIX runners run this")
def test_real_flock_two_processes_on_posix(tmp_path: Path, procs: list[subprocess.Popen[str]]) -> None:
    import fcntl  # the real module on this machine

    path = tmp_path / "a.lock"
    _start_holder(procs, path)
    fd = _open(path)
    try:
        with pytest.raises(BlockingIOError):
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(fd)


@pytest.mark.skipif(sys.platform != "win32", reason="msvcrt exists only on Windows")
def test_real_msvcrt_two_processes_on_windows(tmp_path: Path, procs: list[subprocess.Popen[str]]) -> None:
    import msvcrt

    path = tmp_path / "a.lock"
    _start_holder(procs, path)
    fd = _open(path)
    try:
        with pytest.raises(OSError):
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    finally:
        os.close(fd)
