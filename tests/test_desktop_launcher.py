"""Tests for the desktop launcher.

The window, tray and message boxes are fakes injected through the ``Gui``
seam; nothing here opens a real window or tray icon. Ordering tests use fake
guard / server / watcher objects that append to one shared log; the
integration tests use the real ``DesktopServer``, ``WatchController`` and
single-instance guard on a temp data folder and temp tree. Every test checks
(autouse fixture) that it left no thread behind.
"""

from __future__ import annotations

import _thread
import http.client
import io
import queue
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from refdiver import desktop, single_instance
from refdiver.__main__ import build_parser, main
from refdiver.config import Config, ConfigError
from refdiver.desktop import PywebviewGui, ensure_streams, error_html, run_desktop, splash_html
from refdiver.desktop_watch import QuitReport, SecondWriterError

REPO = Path(__file__).resolve().parents[1]
WAIT = 20.0


def wait_for(cond: Callable[[], bool], timeout: float = WAIT, step: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(step)
    return cond()


@pytest.fixture(autouse=True)
def no_thread_left() -> Iterator[None]:
    before = set(threading.enumerate())
    yield
    extra: list[threading.Thread] = []

    def settled() -> bool:
        extra[:] = [t for t in threading.enumerate() if t not in before and t.is_alive()]
        return not extra

    assert wait_for(settled, timeout=5), f"threads left running: {extra}"


# -- fakes ----------------------------------------------------------------------------------


class FakeGuard:
    def __init__(self, log: list[str]) -> None:
        self.log = log
        self.callback: Callable[[], None] | None = None

    def set_focus_callback(self, callback: Callable[[], None] | None) -> None:
        self.log.append("guard.set_focus_callback")
        self.callback = callback

    def focus(self) -> None:
        """What a second launch does to the listener thread."""
        assert self.callback is not None
        self.callback()

    def release(self) -> None:
        self.log.append("guard.release")


class FakeServer:
    def __init__(self, log: list[str], *, ready: bool = True, error: BaseException | None = None,
                 start_error: BaseException | None = None) -> None:
        self.log, self.ready, self.error, self.start_error = log, ready, error, start_error
        self.port: int | None = None
        self.ready_timeouts: list[float] = []

    def start(self) -> int:
        self.log.append("server.start")
        if self.start_error is not None:
            raise self.start_error
        self.port = 54321
        return self.port

    def wait_ready(self, timeout: float = 10.0) -> bool:
        self.ready_timeouts.append(timeout)
        self.log.append("server.wait_ready")
        return self.ready

    def stop(self, timeout: float = 10.0) -> bool:
        self.log.append("server.stop")
        return True


class FakeWatcher:
    def __init__(self, log: list[str], *, start_error: BaseException | None = None,
                 reports: list[QuitReport] | None = None) -> None:
        self.log, self.start_error = log, start_error
        self.reports = list(reports or [])
        self.paused = False
        self.quit_calls = 0

    def start(self, timeout: float = 10.0) -> None:
        self.log.append("watcher.start")
        if self.start_error is not None:
            raise self.start_error

    def pause(self) -> None:
        self.log.append("watcher.pause")
        self.paused = True

    def resume(self) -> None:
        self.log.append("watcher.resume")
        self.paused = False

    def quit_when_safe(self, timeout: float = 30.0) -> QuitReport:
        self.log.append("watcher.quit_when_safe")
        self.quit_calls += 1
        return self.reports.pop(0) if self.reports else QuitReport(safe=True)

    def stop(self, timeout: float = 30.0) -> bool:
        self.log.append("watcher.stop")
        return True


class FakeWindow:
    def __init__(self, gui: FakeGui) -> None:
        self.gui = gui

    def show(self) -> None:
        self.gui.log.append("window.show")

    def hide(self) -> None:
        self.gui.log.append("window.hide")

    def load_url(self, url: str) -> None:
        self.gui.log.append("window.load_url")
        self.gui.urls.append(url)

    def load_html(self, page: str) -> None:
        self.gui.log.append("window.load_html")
        self.gui.pages.append(page)

    def destroy(self) -> None:
        self.gui.log.append("window.destroy")
        self.gui.destroyed.set()


class FakeTray:
    def __init__(self, gui: FakeGui) -> None:
        self.gui = gui

    def start(self) -> None:
        self.gui.log.append("tray.start")

    def update(self) -> None:
        self.gui.log.append("tray.update")

    def stop(self) -> None:
        self.gui.log.append("tray.stop")


class FakeGui:
    """Stands in for ``PywebviewGui``. ``run`` plays the GUI loop: it calls
    ``on_started`` and then ``script(gui)`` on a worker thread (as the real
    GUI calls its handlers off the main thread) and blocks until the window
    is destroyed."""

    def __init__(self, log: list[str], script: Callable[[FakeGui], None] | None = None,
                 confirm_answers: list[bool] | None = None,
                 run_error: BaseException | None = None) -> None:
        self.log, self.script, self.run_error = log, script, run_error
        self.confirm_answers = list(confirm_answers or [])
        self.destroyed = threading.Event()
        self.pages: list[str] = []
        self.urls: list[str] = []
        self.messages: list[str] = []
        self.confirms: list[str] = []
        self.script_error: BaseException | None = None
        self.storage_path: Path | None = None
        self.on_closing: Callable[[], bool] | None = None
        self.on_started_done = threading.Event()
        self.handlers: dict[str, Callable[[], None]] = {}
        self.paused: Callable[[], bool] | None = None

    def create_window(self, title: str, page: str, on_closing: Callable[[], bool]) -> FakeWindow:
        self.log.append("window.create")
        self.pages.append(page)
        self.on_closing = on_closing
        return FakeWindow(self)

    def create_tray(self, on_open, on_toggle, on_quit, paused) -> FakeTray:
        self.log.append("tray.create")
        self.handlers = {"open": on_open, "toggle": on_toggle, "quit": on_quit}
        self.paused = paused
        return FakeTray(self)

    def run(self, window: FakeWindow, on_started: Callable[[], None], storage_path: Path) -> None:
        self.log.append("gui.run")
        self.storage_path = storage_path
        if self.run_error is not None:
            raise self.run_error

        def drive() -> None:
            try:
                on_started()
                self.on_started_done.set()
                if self.script is not None:
                    self.script(self)
            except BaseException as exc:  # reported by the test, and never hang run()
                self.script_error = exc
                self.destroyed.set()

        worker = threading.Thread(target=drive, name="fake-gui-loop")
        worker.start()
        assert self.destroyed.wait(WAIT), "the window was never destroyed"
        worker.join(WAIT)
        assert not worker.is_alive()
        if self.script_error is not None:
            raise self.script_error

    def message_box(self, title: str, text: str) -> None:
        self.log.append("gui.message_box")
        self.messages.append(text)

    def confirm(self, title: str, text: str) -> bool:
        self.log.append("gui.confirm")
        self.confirms.append(text)
        return self.confirm_answers.pop(0)

    def wait_started(self) -> None:
        assert self.on_started_done.wait(WAIT)


class QueueStdin:
    """A stdin whose ``readline`` blocks until the test sends a line (None = EOF)."""

    def __init__(self) -> None:
        self._q: queue.Queue[str | None] = queue.Queue()

    def send(self, line: str | None) -> None:
        self._q.put(line)

    def readline(self) -> str:
        line = self._q.get(timeout=WAIT)
        return "" if line is None else line


class Fakes:
    """One shared log plus factories to hand to ``run_desktop``."""

    def __init__(self, data_dir: Path, tmp_path: Path) -> None:
        self.log: list[str] = []
        self.data_dir = data_dir
        self.guard = FakeGuard(self.log)
        self.server = FakeServer(self.log)
        self.watcher = FakeWatcher(self.log)
        self.config = Config(onedrive_root=str(tmp_path / "root"), mailto="t@example.org",
                             watched_folders=["Papers"], db_path=data_dir / "lib.sqlite")
        self.acquired: list[Path] = []
        self.config_error: Exception | None = None
        self.factory_args: dict[str, Any] = {}

    def acquire(self, data_dir: Path) -> FakeGuard | None:
        self.log.append("guard.acquire")
        self.acquired.append(data_dir)
        return self.guard

    def load(self, path: Path, *, data_dir: Path) -> Config:
        self.log.append("config.load")
        self.factory_args["config_path"] = path
        if self.config_error is not None:
            raise self.config_error
        return self.config

    def make_server(self, *args: Any) -> FakeServer:
        self.factory_args["server"] = args
        return self.server

    def make_watcher(self, *args: Any, **kwargs: Any) -> FakeWatcher:
        self.factory_args["watcher"] = (args, kwargs)
        return self.watcher

    def kwargs(self, **extra: Any) -> dict[str, Any]:
        base: dict[str, Any] = dict(
            acquire=self.acquire, config_loader=self.load, server_factory=self.make_server,
            watcher_factory=self.make_watcher, ready_timeout=5.0, quit_timeout=1.0,
        )
        base.update(extra)
        return base

    def run(self, gui: FakeGui | None = None, **extra: Any) -> int:
        return run_desktop(self.data_dir, gui=gui, **self.kwargs(**extra))

    def index(self, entry: str, start: int = 0) -> int:
        return self.log.index(entry, start)


@pytest.fixture
def fakes(tmp_path: Path) -> Fakes:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    return Fakes(data_dir, tmp_path)


def assert_in_order(log: list[str], *entries: str) -> None:
    pos = -1
    for entry in entries:
        assert entry in log[pos + 1:], f"{entry!r} missing or out of order in {log}"
        pos = log.index(entry, pos + 1)


QUIT_ORDER = ["watcher.quit_when_safe", "watcher.stop", "server.stop", "guard.release"]


def quit_via_tray(gui: FakeGui) -> None:
    gui.handlers["quit"]()


# -- window mode, fakes ----------------------------------------------------------------------


def test_startup_order_is_guard_config_server_watcher_window(fakes: Fakes) -> None:
    gui = FakeGui(fakes.log, script=quit_via_tray)
    assert fakes.run(gui) == 0
    assert_in_order(fakes.log, "guard.acquire", "config.load", "server.start", "watcher.start",
                    "window.create", "tray.start", "gui.run")
    # the server is waited for only after the window exists (the splash covers the wait)
    assert fakes.index("window.create") < fakes.index("server.wait_ready")
    assert fakes.acquired == [fakes.data_dir]
    assert fakes.factory_args["config_path"] == fakes.data_dir / "config.local.toml"
    contact = fakes.factory_args["server"][2]
    assert contact.address == "t@example.org"
    assert fakes.factory_args["server"] == (
        fakes.config.db_path, fakes.config.onedrive_root, contact,
        fakes.data_dir / "config.local.toml")
    assert fakes.factory_args["watcher"] == (
        (fakes.config.db_path, fakes.config.onedrive_root, ["Papers"]),
        {"mailto": contact, "config_path": fakes.data_dir / "config.local.toml"})
    assert gui.storage_path == fakes.data_dir / "webview-profile"


def test_splash_first_then_the_server_url(fakes: Fakes) -> None:
    gui = FakeGui(fakes.log, script=lambda g: (g.wait_started(), quit_via_tray(g)))
    fakes.run(gui)
    assert gui.pages == [splash_html()]
    assert "Starting refdiver" in gui.pages[0]
    assert gui.urls == ["http://127.0.0.1:54321/"]
    assert "window.load_html" not in fakes.log
    assert fakes.index("window.create") < fakes.index("window.load_url")


def test_pages_are_light_only() -> None:
    for page in (splash_html(), error_html("boom")):
        assert "color-scheme:light" in page
        assert "#ffffff" in page
        assert "prefers-color-scheme" not in page


def test_server_not_ready_shows_error_page_with_reason(
    fakes: Fakes, capsys: pytest.CaptureFixture[str]
) -> None:
    fakes.server = FakeServer(fakes.log, ready=False, error=OSError("port <busy>"))
    gui = FakeGui(fakes.log, script=lambda g: quit_via_tray(g))
    fakes.run(gui)
    assert gui.urls == []
    assert len(gui.pages) == 2 and "could not start" in gui.pages[1]
    assert "port &lt;busy&gt;" in gui.pages[1]  # the reason, escaped
    assert "port <busy>" in capsys.readouterr().err


def test_server_timeout_without_error_says_so(fakes: Fakes) -> None:
    fakes.server = FakeServer(fakes.log, ready=False)
    gui = FakeGui(fakes.log, script=quit_via_tray)
    fakes.run(gui, ready_timeout=3.0)
    assert "did not answer within 3 seconds" in gui.pages[1]
    assert fakes.server.ready_timeouts == [3.0]


def test_quit_order_and_exit_code(fakes: Fakes) -> None:
    gui = FakeGui(fakes.log, script=quit_via_tray)
    assert fakes.run(gui) == 0
    assert_in_order(fakes.log, "window.hide", *QUIT_ORDER, "tray.stop", "window.destroy")
    for entry in QUIT_ORDER:
        assert fakes.log.count(entry) == 1


def test_close_hides_and_keeps_everything_running(fakes: Fakes) -> None:
    seen: dict[str, Any] = {}

    def script(g: FakeGui) -> None:
        assert g.on_closing is not None
        seen["cancel"] = g.on_closing() is False
        seen["log_after_close"] = list(fakes.log)
        g.handlers["open"]()
        seen["log_after_open"] = list(fakes.log)
        quit_via_tray(g)

    assert fakes.run(FakeGui(fakes.log, script=script), close_action="hide") == 0
    assert seen["cancel"] is True
    after_close = seen["log_after_close"]
    assert after_close[-1] == "window.hide"
    for entry in ("server.stop", "watcher.stop", "watcher.quit_when_safe", "guard.release",
                  "window.destroy"):
        assert entry not in after_close
    assert seen["log_after_open"][-1] == "window.show"


class DockGui(FakeGui):
    """A GUI with the macOS Dock hook (``PywebviewGui.on_dock_reopen``)."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.dock_reopen: Callable[[], None] | None = None

    def on_dock_reopen(self, callback: Callable[[], None]) -> None:
        self.log.append("dock.install")
        self.dock_reopen = callback


def test_dock_click_shows_the_hidden_window(fakes: Fakes) -> None:
    seen: dict[str, Any] = {}

    def script(g: FakeGui) -> None:
        assert isinstance(g, DockGui) and g.dock_reopen is not None and g.on_closing is not None
        g.on_closing()  # hidden, still running
        g.dock_reopen()
        seen["log_after_click"] = list(fakes.log)
        quit_via_tray(g)

    assert fakes.run(DockGui(fakes.log, script=script), close_action="hide") == 0
    assert_in_order(fakes.log, "dock.install", "tray.start", "gui.run")
    assert seen["log_after_click"][-2:] == ["window.hide", "window.show"]


def test_dock_click_while_quitting_does_nothing(fakes: Fakes) -> None:
    def script(g: FakeGui) -> None:
        assert isinstance(g, DockGui) and g.dock_reopen is not None
        quit_via_tray(g)
        assert g.destroyed.wait(WAIT)
        g.dock_reopen()

    fakes.run(DockGui(fakes.log, script=script))
    assert "window.show" not in fakes.log


def test_close_action_quit_runs_the_quit_sequence(fakes: Fakes) -> None:
    results: list[bool] = []

    def script(g: FakeGui) -> None:
        assert g.on_closing is not None
        results.append(g.on_closing())  # cancelled; the quit thread then ends the window
        assert g.destroyed.wait(WAIT)

    assert fakes.run(FakeGui(fakes.log, script=script), close_action="quit") == 0
    assert results == [False]
    assert_in_order(fakes.log, "window.hide", *QUIT_ORDER, "window.destroy")


def test_closing_during_quit_is_allowed(fakes: Fakes) -> None:
    allowed: list[bool] = []

    def script(g: FakeGui) -> None:
        assert g.on_closing is not None
        quit_via_tray(g)
        assert g.destroyed.wait(WAIT)
        allowed.append(g.on_closing())

    fakes.run(FakeGui(fakes.log, script=script))
    assert allowed == [True]


def test_open_and_focus_callback_show_the_window(fakes: Fakes) -> None:
    def script(g: FakeGui) -> None:
        g.handlers["open"]()
        fakes.guard.focus()
        quit_via_tray(g)

    fakes.run(FakeGui(fakes.log, script=script))
    assert fakes.log.count("window.show") == 2
    assert fakes.guard.callback is not None
    assert fakes.index("guard.set_focus_callback") < fakes.index("gui.run")


def test_focus_after_quit_began_is_ignored(fakes: Fakes) -> None:
    def script(g: FakeGui) -> None:
        quit_via_tray(g)
        assert g.destroyed.wait(WAIT)
        fakes.guard.focus()

    fakes.run(FakeGui(fakes.log, script=script))
    assert "window.show" not in fakes.log


def test_tray_toggle_pauses_and_resumes_the_watcher(fakes: Fakes) -> None:
    labels: list[bool] = []

    def script(g: FakeGui) -> None:
        assert g.paused is not None
        labels.append(g.paused())
        g.handlers["toggle"]()
        labels.append(g.paused())
        g.handlers["toggle"]()
        labels.append(g.paused())
        quit_via_tray(g)

    fakes.run(FakeGui(fakes.log, script=script))
    assert labels == [False, True, False]
    assert_in_order(fakes.log, "watcher.pause", "tray.update", "watcher.resume", "tray.update")


def test_quit_twice_runs_the_sequence_once(fakes: Fakes) -> None:
    def script(g: FakeGui) -> None:
        g.handlers["quit"]()
        g.handlers["quit"]()
        assert g.destroyed.wait(WAIT)

    fakes.run(FakeGui(fakes.log, script=script))
    for entry in QUIT_ORDER:
        assert fakes.log.count(entry) == 1


def test_window_loop_ending_without_quit_still_shuts_everything_down(fakes: Fakes) -> None:
    gui = FakeGui(fakes.log, script=lambda g: g.destroyed.set())  # window gone, no Quit
    assert fakes.run(gui) == 0
    assert_in_order(fakes.log, *QUIT_ORDER)


def test_gui_failure_exits_1_with_message_and_clean_shutdown(fakes: Fakes) -> None:
    gui = FakeGui(fakes.log, run_error=RuntimeError("WebView2 missing"))
    assert fakes.run(gui) == 1
    assert "WebView2 missing" in gui.messages[0]
    assert_in_order(fakes.log, *QUIT_ORDER)


def test_unsafe_quit_asks_and_keeps_waiting_when_told_to(
    fakes: Fakes, capsys: pytest.CaptureFixture[str]
) -> None:
    busy = QuitReport(safe=False, still_running=["a rename batch"], waited=1.0)
    fakes.watcher = FakeWatcher(fakes.log, reports=[busy, QuitReport(safe=True)])
    gui = FakeGui(fakes.log, script=quit_via_tray, confirm_answers=[True])
    assert fakes.run(gui) == 0
    assert fakes.watcher.quit_calls == 2
    assert "a rename batch" in gui.confirms[0] and "keep waiting" in gui.confirms[0]
    assert "still running" in capsys.readouterr().err
    # nothing was stopped while the user was being asked
    assert fakes.index("gui.confirm") < fakes.index("server.stop")
    assert fakes.index("gui.confirm") < fakes.index("watcher.stop")
    assert fakes.index("gui.confirm") < fakes.index("guard.release")


def test_unsafe_quit_anyway_when_user_says_no(
    fakes: Fakes, capsys: pytest.CaptureFixture[str]
) -> None:
    busy = QuitReport(safe=False, still_running=["a library scan"], waited=1.0)
    fakes.watcher = FakeWatcher(fakes.log, reports=[busy])
    gui = FakeGui(fakes.log, script=quit_via_tray, confirm_answers=[False])
    assert fakes.run(gui) == 0
    assert fakes.watcher.quit_calls == 1
    assert_in_order(fakes.log, "watcher.quit_when_safe", "gui.confirm", "watcher.stop",
                    "server.stop", "guard.release", "window.destroy")
    assert "quitting anyway" in capsys.readouterr().err


def test_failing_step_does_not_stop_the_rest(fakes: Fakes, capsys: pytest.CaptureFixture[str]) -> None:
    def boom(timeout: float = 0.0) -> bool:
        raise OSError("join failed")

    fakes.watcher.stop = boom  # type: ignore[method-assign]
    assert fakes.run(FakeGui(fakes.log, script=quit_via_tray)) == 0
    assert_in_order(fakes.log, "server.stop", "guard.release", "window.destroy")
    assert "could not stop the watcher: join failed" in capsys.readouterr().err


# -- failures at startup -----------------------------------------------------------------------


def test_second_launch_starts_nothing(fakes: Fakes, capsys: pytest.CaptureFixture[str]) -> None:
    fakes.acquire = lambda data_dir: fakes.log.append("guard.acquire") or None  # type: ignore[method-assign,assignment]

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("must not be called by a second launch")

    code = run_desktop(
        fakes.data_dir, gui=FakeGui(fakes.log),
        **fakes.kwargs(config_loader=forbidden, server_factory=forbidden, watcher_factory=forbidden),
    )
    assert code == 0
    assert fakes.log == ["guard.acquire"]
    assert "refdiver is already running; asked it to show its window" in capsys.readouterr().err


def test_second_launch_with_the_real_guard(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    owner = single_instance.acquire(tmp_path)
    assert owner is not None
    focused = threading.Event()
    owner.set_focus_callback(focused.set)

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a second launch must not start a server")

    try:
        code = run_desktop(tmp_path, server_factory=forbidden, watcher_factory=forbidden,
                           config_loader=forbidden, gui=FakeGui([]))
        assert code == 0
        assert focused.wait(WAIT)  # the running instance was asked to show itself
    finally:
        owner.release()
    assert "already running" in capsys.readouterr().err


def test_config_error_exits_2_after_releasing_the_guard(
    fakes: Fakes, capsys: pytest.CaptureFixture[str]
) -> None:
    fakes.config_error = ConfigError("Config file not found: x")
    gui = FakeGui(fakes.log)
    assert fakes.run(gui) == 2
    assert fakes.log == ["guard.acquire", "config.load", "guard.release", "gui.message_box"]
    assert gui.messages == ["Config file not found: x"]
    assert "refdiver: Config file not found: x" in capsys.readouterr().err


def test_config_error_without_window_has_no_message_box(
    fakes: Fakes, capsys: pytest.CaptureFixture[str]
) -> None:
    fakes.config_error = ConfigError("bad")
    assert fakes.run(no_window=True, stdin=io.StringIO()) == 2
    assert fakes.log == ["guard.acquire", "config.load", "guard.release"]
    assert "refdiver: bad" in capsys.readouterr().err


def test_second_writer_stops_server_and_guard(
    fakes: Fakes, capsys: pytest.CaptureFixture[str]
) -> None:
    fakes.watcher = FakeWatcher(fakes.log, start_error=SecondWriterError("another watcher runs"))
    gui = FakeGui(fakes.log)
    assert fakes.run(gui) == 1
    assert fakes.log == ["guard.acquire", "config.load", "server.start", "watcher.start",
                         "watcher.stop", "server.stop", "guard.release", "gui.message_box"]
    assert gui.messages == ["another watcher runs"]
    assert "another watcher runs" in capsys.readouterr().err
    assert "window.create" not in fakes.log


def test_second_writer_without_window_is_stderr_and_exit_1(
    fakes: Fakes, capsys: pytest.CaptureFixture[str]
) -> None:
    fakes.watcher = FakeWatcher(fakes.log, start_error=SecondWriterError("another watcher runs"))
    assert fakes.run(no_window=True, stdin=io.StringIO()) == 1
    assert_in_order(fakes.log, "server.start", "watcher.start", "server.stop", "guard.release")
    assert "gui.message_box" not in fakes.log
    out = capsys.readouterr()
    assert "another watcher runs" in out.err
    assert "serving on" not in out.out


def test_server_start_failure_releases_the_guard(
    fakes: Fakes, capsys: pytest.CaptureFixture[str]
) -> None:
    fakes.server = FakeServer(fakes.log, start_error=OSError("cannot bind"))
    assert fakes.run(FakeGui(fakes.log)) == 1
    assert "watcher.start" not in fakes.log
    assert fakes.log[-2:] == ["guard.release", "gui.message_box"]
    assert "could not start: cannot bind" in capsys.readouterr().err


# -- --no-window (fakes) -----------------------------------------------------------------------


def test_no_window_prints_port_and_quits_on_stdin_line(
    fakes: Fakes, capsys: pytest.CaptureFixture[str]
) -> None:
    stdin = QueueStdin()
    result: list[int] = []
    t = threading.Thread(target=lambda: result.append(fakes.run(no_window=True, stdin=stdin)))
    t.start()
    assert wait_for(lambda: "server.wait_ready" in fakes.log, 10)
    stdin.send("hello\n")
    stdin.send("\n")
    time.sleep(0.6)  # other lines do not quit
    assert t.is_alive()
    assert "server.stop" not in fakes.log
    stdin.send("quit\n")
    t.join(WAIT)
    assert not t.is_alive() and result == [0]
    assert_in_order(fakes.log, "server.start", "watcher.start", "server.wait_ready",
                    *QUIT_ORDER)
    assert "gui.create" not in fakes.log


def test_no_window_output_is_the_serving_line(fakes: Fakes, capsys: pytest.CaptureFixture[str]) -> None:
    stdin = io.StringIO("junk\nquit\n")
    assert fakes.run(no_window=True, stdin=stdin) == 0
    assert capsys.readouterr().out == "refdiver: serving on http://127.0.0.1:54321/\n"


def _ctrl_c_when_serving(fakes: Fakes) -> threading.Timer:
    """Raise KeyboardInterrupt in the main thread once the fake server was waited for."""

    def fire() -> None:
        assert wait_for(lambda: "server.wait_ready" in fakes.log, 10)
        time.sleep(0.6)
        fakes.log.append("test.ctrl_c")
        _thread.interrupt_main()

    timer = threading.Timer(0, fire)
    timer.start()
    return timer


def test_no_window_eof_does_not_quit_but_ctrl_c_does(fakes: Fakes) -> None:
    timer = _ctrl_c_when_serving(fakes)
    try:
        assert fakes.run(no_window=True, stdin=io.StringIO()) == 0  # EOF at once, still serving
    finally:
        timer.join(WAIT)
    assert fakes.index("server.wait_ready") < fakes.index("test.ctrl_c") < fakes.index("server.stop")
    assert_in_order(fakes.log, "test.ctrl_c", *QUIT_ORDER)


def test_no_window_without_stdin_runs_until_ctrl_c(
    fakes: Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "stdin", None)  # a windowed frozen build has no stdin
    timer = _ctrl_c_when_serving(fakes)
    try:
        assert fakes.run(no_window=True) == 0
    finally:
        timer.join(WAIT)
    assert_in_order(fakes.log, "test.ctrl_c", *QUIT_ORDER)


def test_no_window_server_not_ready_exits_1(fakes: Fakes, capsys: pytest.CaptureFixture[str]) -> None:
    fakes.server = FakeServer(fakes.log, ready=False, error=RuntimeError("died"))
    assert fakes.run(no_window=True, stdin=io.StringIO()) == 1
    assert_in_order(fakes.log, "server.start", "watcher.start", "server.wait_ready", *QUIT_ORDER)
    out = capsys.readouterr()
    assert "serving on" not in out.out and "died" in out.err


def test_no_window_focus_signal_does_nothing(fakes: Fakes) -> None:
    stdin = QueueStdin()
    result: list[int] = []
    t = threading.Thread(target=lambda: result.append(fakes.run(no_window=True, stdin=stdin)))
    t.start()
    assert wait_for(lambda: fakes.guard.callback is not None, 10)
    assert wait_for(lambda: "server.wait_ready" in fakes.log, 10)
    fakes.guard.focus()
    time.sleep(0.4)
    assert t.is_alive() and "server.stop" not in fakes.log
    stdin.send("quit\n")
    t.join(WAIT)
    assert result == [0]


def test_no_window_unsafe_quit_keeps_waiting_and_reports(
    fakes: Fakes, capsys: pytest.CaptureFixture[str]
) -> None:
    busy = QuitReport(safe=False, still_running=["the folder watcher (startup rescan)"], waited=1.0)
    fakes.watcher = FakeWatcher(fakes.log, reports=[busy, busy, QuitReport(safe=True)])
    assert fakes.run(no_window=True, stdin=io.StringIO("quit\n")) == 0
    assert fakes.watcher.quit_calls == 3
    assert capsys.readouterr().err.count("still running") == 2
    assert fakes.index("watcher.quit_when_safe") < fakes.index("server.stop")


def test_bad_close_action_is_rejected(fakes: Fakes) -> None:
    with pytest.raises(ValueError):
        fakes.run(FakeGui(fakes.log), close_action="minimise")
    assert fakes.log == []


# -- real server, watcher and guard (temp data folder, no window) ----------------------------------


def write_config(data_dir: Path, tmp_path: Path) -> None:
    root = tmp_path / "OneDrive"
    (root / "Papers").mkdir(parents=True)
    (data_dir / "config.local.toml").write_text(
        f"onedrive_root = '{root}'\nmailto = 'test@example.org'\nwatched_folders = ['Papers']\n",
        encoding="utf-8",
    )


def get(url_port: int, path: str = "/") -> tuple[int, bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", url_port, timeout=10)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()


def port_from(out: str) -> int | None:
    for line in out.splitlines():
        if line.startswith("refdiver: serving on http://127.0.0.1:"):
            return int(line.rsplit(":", 1)[1].rstrip("/"))
    return None


def test_real_no_window_run_serves_and_quits_cleanly(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    write_config(data_dir, tmp_path)
    stdin = QueueStdin()
    result: list[int] = []
    t = threading.Thread(target=lambda: result.append(
        run_desktop(data_dir, no_window=True, stdin=stdin, ready_timeout=20.0, quit_timeout=20.0)))
    t.start()
    seen = ""

    def have_port() -> bool:
        nonlocal seen
        seen += capsys.readouterr().out
        return port_from(seen) is not None

    assert wait_for(have_port, 30), seen
    port = port_from(seen)
    assert port is not None
    status, _body = get(port)
    assert status == 200
    # a second launch while this one runs: exits 0, starts nothing
    assert run_desktop(data_dir, no_window=True, stdin=io.StringIO()) == 0
    stdin.send("quit\n")
    t.join(WAIT)
    assert not t.is_alive() and result == [0]
    with pytest.raises(OSError):
        get(port)  # the server is gone
    again = single_instance.acquire(data_dir)  # the guard was released
    assert again is not None
    again.release()


def test_real_windowed_run_with_fake_gui(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    write_config(data_dir, tmp_path)
    log: list[str] = []
    answers: dict[str, Any] = {}

    def script(g: FakeGui) -> None:
        g.wait_started()
        port = int(g.urls[0].rsplit(":", 1)[1].rstrip("/"))
        answers["port"] = port
        answers["status"] = get(port)[0]
        assert g.on_closing is not None and g.on_closing() is False  # close = hide
        answers["still_up"] = get(port)[0]
        quit_via_tray(g)

    gui = FakeGui(log, script=script)
    assert run_desktop(data_dir, gui=gui, ready_timeout=20.0, quit_timeout=20.0) == 0
    assert gui.urls[0].startswith("http://127.0.0.1:")
    assert answers["status"] == 200 and answers["still_up"] == 200
    with pytest.raises(OSError):
        get(answers["port"])
    again = single_instance.acquire(data_dir)
    assert again is not None
    again.release()


def test_real_second_writer_is_reported_and_cleaned_up(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from refdiver.desktop_watch import WatchController

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    write_config(data_dir, tmp_path)
    other = WatchController(data_dir / "refdiver.sqlite", tmp_path / "OneDrive", ["Papers"],
                            lookup_factory=lambda conn: SimpleNamespace(lookup_doi=lambda doi: None),
                            in_use_window=0.2)
    other.start()
    try:
        log: list[str] = []
        gui = FakeGui(log)
        assert run_desktop(data_dir, gui=gui, ready_timeout=20.0) == 1
        assert "Another refdiver watcher is already running" in gui.messages[0]
        assert "window.create" not in log
    finally:
        assert other.stop(WAIT)
    again = single_instance.acquire(data_dir)  # guard released, server stopped
    assert again is not None
    again.release()


# -- subprocess: the real entry point, no window ------------------------------------------------------


def read_serving_line(proc: subprocess.Popen[str]) -> str:
    """The first ``serving on`` line (a new database prints a notice before it)."""
    assert proc.stdout is not None
    for _ in range(20):
        line = proc.stdout.readline()
        assert line, "the process ended before printing the serving line"
        if line.startswith("refdiver: serving on http://127.0.0.1:"):
            return line
    raise AssertionError("no serving line")


def _python_env() -> dict[str, str]:
    import os

    env = dict(os.environ)
    env.pop("REFDIVER_HOME", None)
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def test_cli_no_window_end_to_end(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    write_config(data_dir, tmp_path)
    cmd = [sys.executable, "-m", "refdiver", "desktop", "--no-window", "--data-dir", str(data_dir)]
    proc = subprocess.Popen(cmd, cwd=REPO, env=_python_env(), stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert proc.stdout is not None and proc.stdin is not None
        line = read_serving_line(proc)
        port = int(line.strip().rsplit(":", 1)[1].rstrip("/"))
        assert get(port)[0] == 200
        second = subprocess.run(cmd, cwd=REPO, env=_python_env(), capture_output=True, text=True,
                                timeout=60, stdin=subprocess.DEVNULL)
        assert second.returncode == 0
        assert "refdiver is already running; asked it to show its window" in second.stderr
        assert proc.poll() is None  # the first one is still serving
        proc.stdin.write("quit\n")
        proc.stdin.flush()
        assert proc.wait(60) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream:
                stream.close()


def test_cli_no_window_closed_stdin_keeps_running_until_killed(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    write_config(data_dir, tmp_path)
    cmd = [sys.executable, "-m", "refdiver", "desktop", "--no-window", "--data-dir", str(data_dir)]
    proc = subprocess.Popen(cmd, cwd=REPO, env=_python_env(), stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        read_serving_line(proc)
        time.sleep(1.0)
        assert proc.poll() is None, "EOF on stdin must not quit"
    finally:
        proc.kill()
        proc.wait()
        for stream in (proc.stdout, proc.stderr):
            if stream:
                stream.close()


def test_cli_config_error_exit_code_2(tmp_path: Path) -> None:
    data_dir = tmp_path / "empty"
    result = subprocess.run(
        [sys.executable, "-m", "refdiver", "desktop", "--no-window", "--data-dir", str(data_dir)],
        cwd=REPO, env=_python_env(), capture_output=True, text=True, timeout=60,
        stdin=subprocess.DEVNULL)
    assert result.returncode == 2
    assert "Config file not found" in result.stderr


def test_webview_and_pystray_are_not_imported_without_a_window() -> None:
    code = (
        "import sys, refdiver.__main__, refdiver.desktop;"
        "bad = [m for m in ('webview', 'pystray') if m in sys.modules];"
        "sys.exit(1 if bad else 0)"
    )
    assert subprocess.run([sys.executable, "-c", code], cwd=REPO).returncode == 0


# -- sys.stdout / sys.stderr in a windowed build ----------------------------------------------------------


def test_ensure_streams_leaves_existing_streams_alone(tmp_path: Path) -> None:
    assert ensure_streams(tmp_path) is None
    assert not (tmp_path / "logs").exists()


def test_ensure_streams_replaces_none_with_a_log_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    stream = ensure_streams(tmp_path)
    try:
        assert stream is not None
        assert sys.stdout is stream and sys.stderr is stream
        sys.stderr.write("first\n")
        sys.stdout.write("second\n")
        assert sys.stderr.isatty() is False  # what uvicorn's formatter asks
    finally:
        monkeypatch.undo()
        if stream is not None:
            stream.close()
    assert (tmp_path / "logs" / "refdiver.log").read_text(encoding="utf-8") == "first\nsecond\n"


def test_ensure_streams_appends_to_an_existing_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "refdiver.log").write_text("old\n", encoding="utf-8")
    monkeypatch.setattr(sys, "stderr", None)
    stream = ensure_streams(tmp_path)
    try:
        assert stream is not None and sys.stderr is stream
        assert sys.stdout is not stream  # only the missing one is replaced
        stream.write("new\n")
    finally:
        monkeypatch.undo()
        if stream is not None:
            stream.close()
    assert (tmp_path / "logs" / "refdiver.log").read_text(encoding="utf-8") == "old\nnew\n"


def test_ensure_streams_falls_back_to_devnull(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "logs").write_text("a file where the folder should be", encoding="utf-8")
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    stream = ensure_streams(tmp_path)
    try:
        assert stream is not None and sys.stdout is stream and sys.stderr is stream
        stream.write("goes nowhere\n")
        assert stream.name == __import__("os").devnull
    finally:
        monkeypatch.undo()
        if stream is not None:
            stream.close()


def test_uvicorn_logging_works_with_the_replaced_streams(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reason for ensure_streams: uvicorn's default formatter calls ``sys.stderr.isatty()``."""
    import logging

    from uvicorn.logging import DefaultFormatter

    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    with pytest.raises(AttributeError):
        DefaultFormatter("%(levelprefix)s %(message)s")
    stream = ensure_streams(tmp_path)
    try:
        formatter = DefaultFormatter("%(levelprefix)s %(message)s")
        record = logging.LogRecord("x", logging.INFO, "f", 1, "hello", None, None)
        assert "hello" in formatter.format(record)
    finally:
        monkeypatch.undo()
        if stream is not None:
            stream.close()


# -- the sub-command -----------------------------------------------------------------------------------------


# Minimising goes to the Dock by default on macOS, to the tray elsewhere.
DEFAULT_MINIMIZE = "taskbar" if sys.platform == "darwin" else "tray"


def test_desktop_parser_defaults_and_options() -> None:
    args = build_parser().parse_args(["desktop"])
    assert (args.command, args.close_action, args.no_window, args.data_dir) == (
        "desktop", "quit", False, None)
    assert args.minimize_action == DEFAULT_MINIMIZE
    assert build_parser().parse_args(["desktop", "--minimize-action", "taskbar"]).minimize_action == "taskbar"
    args = build_parser().parse_args(
        ["desktop", "--data-dir", "D:/x", "--no-window", "--close-action", "hide"])
    assert (args.close_action, args.no_window, args.data_dir) == ("hide", True, Path("D:/x"))
    with pytest.raises(SystemExit):
        build_parser().parse_args(["desktop", "--close-action", "minimise"])


def test_no_window_help_calls_it_a_test_affordance(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        build_parser().parse_args(["desktop", "--help"])
    assert "TEST AFFORDANCE" in capsys.readouterr().out


def test_main_dispatches_desktop(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Any] = []
    monkeypatch.setattr(desktop, "cmd_desktop", lambda args: seen.append(args) or 7)
    assert main(["desktop", "--no-window"]) == 7
    assert seen[0].no_window is True and seen[0].command == "desktop"


def test_cmd_desktop_resolves_data_dir_and_streams(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[Any] = []
    monkeypatch.setattr(desktop, "ensure_streams", lambda d: calls.append(("streams", d)))
    monkeypatch.setattr(desktop, "run_desktop", lambda d, **kw: calls.append((d, kw)) or 0)
    args = build_parser().parse_args(["desktop", "--data-dir", str(tmp_path), "--close-action", "hide"])
    assert desktop.cmd_desktop(args) == 0
    assert calls == [("streams", tmp_path), (tmp_path, {
        "no_window": False, "close_action": "hide", "minimize_action": DEFAULT_MINIMIZE})]


def test_other_subcommands_are_unchanged() -> None:
    parser = build_parser()
    assert parser.parse_args([]).command is None
    serve = parser.parse_args(["serve", "--port", "9000"])
    assert (serve.command, serve.port) == ("serve", 9000)
    assert parser.parse_args(["scan", "--hydrate"]).hydrate is True
    assert not hasattr(parser.parse_args(["serve"]), "no_window")


# -- the real GUI class, with fake webview / pystray modules ---------------------------------------------------


class _Events:
    def __init__(self) -> None:
        self.closing: list[Callable[..., Any]] = _HandlerList()
        self.minimized: list[Callable[..., Any]] = _HandlerList()


class _HandlerList(list):
    def __iadd__(self, other: Callable[..., Any]) -> _HandlerList:  # type: ignore[override]
        self.append(other)
        return self


class _FakePywebviewWindow:
    def __init__(self) -> None:
        self.events = _Events()
        self.calls: list[tuple[str, Any]] = []

    def __getattr__(self, name: str) -> Callable[..., None]:
        return lambda *args: self.calls.append((name, args))


def fake_webview() -> SimpleNamespace:
    ns = SimpleNamespace(created=[], started=[], window=_FakePywebviewWindow())

    def create_window(title: str, **kwargs: Any) -> _FakePywebviewWindow:
        ns.created.append((title, kwargs))
        return ns.window

    ns.create_window = create_window
    ns.start = lambda func, **kwargs: ns.started.append((func, kwargs))
    return ns


def fake_pystray() -> SimpleNamespace:
    class MenuItem:
        def __init__(self, text: Any, action: Callable[..., None], default: bool = False) -> None:
            self.text, self.action, self.default = text, action, default

    class Menu:
        def __init__(self, *items: MenuItem) -> None:
            self.items = items

    class Icon:
        instances: list[Icon] = []

        def __init__(self, name: str, image: Any, title: str, menu: Menu) -> None:
            self.name, self.image, self.title, self.menu = name, image, title, menu
            self.calls: list[str] = []
            Icon.instances.append(self)

        def run_detached(self) -> None:
            self.calls.append("run_detached")

        def update_menu(self) -> None:
            self.calls.append("update_menu")

        def stop(self) -> None:
            self.calls.append("stop")

    return SimpleNamespace(Menu=Menu, MenuItem=MenuItem, Icon=Icon)


def test_pywebview_gui_creates_window_loads_nothing_but_the_splash() -> None:
    wv = fake_webview()
    gui = PywebviewGui(webview_module=wv, pystray_module=fake_pystray())
    closing = lambda: False  # noqa: E731
    window = gui.create_window("refdiver", "<p>splash</p>", closing)
    title, kwargs = wv.created[0]
    assert title == "refdiver" and kwargs["html"] == "<p>splash</p>"
    assert "url" not in kwargs
    assert kwargs["background_color"] == "#FFFFFF"
    assert wv.window.events.closing == [closing]
    window.hide()
    window.load_url("http://127.0.0.1:1/")
    window.show()
    window.destroy()
    assert [c[0] for c in wv.window.calls] == ["hide", "load_url", "show", "restore", "destroy"]


def test_pywebview_gui_run_uses_edgechromium_and_a_persistent_profile(tmp_path: Path) -> None:
    wv = fake_webview()
    gui = PywebviewGui(webview_module=wv, pystray_module=fake_pystray())
    on_started = lambda: None  # noqa: E731
    profile = tmp_path / "webview-profile"
    gui.run(gui.create_window("refdiver", "x", lambda: False), on_started, profile)
    func, kwargs = wv.started[0]
    assert func is on_started
    assert kwargs == {"gui": "edgechromium", "private_mode": False, "storage_path": str(profile)}
    assert profile.is_dir()


def test_pywebview_gui_tray_menu_and_detached_start(monkeypatch: pytest.MonkeyPatch) -> None:
    # The pystray tray of Windows and Linux; the macOS menu-bar icon is in test_macos.py.
    monkeypatch.setattr(sys, "platform", "win32")
    ps = fake_pystray()
    gui = PywebviewGui(webview_module=fake_webview(), pystray_module=ps)
    state = {"paused": False}
    calls: list[str] = []
    tray = gui.create_tray(lambda: calls.append("open"), lambda: calls.append("toggle"),
                           lambda: calls.append("quit"), lambda: state["paused"])
    icon = ps.Icon.instances[-1]
    open_item, toggle_item, quit_item = icon.menu.items
    assert open_item.text == "Open refdiver" and open_item.default is True
    assert quit_item.text == "Quit"
    assert toggle_item.text(toggle_item) == "Pause watcher"
    state["paused"] = True
    assert toggle_item.text(toggle_item) == "Resume watcher"
    for item in icon.menu.items:
        item.action(icon, item)
    assert calls == ["open", "toggle", "quit"]
    tray.start()
    tray.update()
    tray.stop()
    assert icon.calls == ["run_detached", "update_menu", "stop"]
    assert icon.image.size == (64, 64)


def test_pywebview_gui_dialogs_map_the_buttons(monkeypatch: pytest.MonkeyPatch) -> None:
    flags: list[int] = []
    answer = {"value": 6}
    monkeypatch.setattr(desktop, "_message_box", lambda title, text, f: flags.append(f) or answer["value"])
    gui = PywebviewGui(webview_module=fake_webview(), pystray_module=fake_pystray())
    assert gui.confirm("t", "x") is True
    answer["value"] = 7  # IDNO
    assert gui.confirm("t", "x") is False
    gui.message_box("t", "x")
    assert flags[0] & 0x04 and flags[2] == 0x10  # MB_YESNO; MB_OK | MB_ICONERROR


def test_pywebview_gui_imports_lazily() -> None:
    gui = PywebviewGui()
    assert gui._webview_module is None and gui._pystray_module is None


def test_minimise_hides_to_the_tray_by_default_and_not_on_request() -> None:
    wv = fake_webview()
    PywebviewGui(webview_module=wv, pystray_module=fake_pystray()).create_window(
        "refdiver", "x", lambda: False)
    assert len(wv.window.events.minimized) == 1
    wv.window.events.minimized[0]()  # the minimised event hides the window
    assert wv.window.calls == [("hide", ())]
    wv = fake_webview()
    PywebviewGui(webview_module=wv, pystray_module=fake_pystray(), minimize_to_tray=False).create_window(
        "refdiver", "x", lambda: False)
    assert wv.window.events.minimized == []


def test_bad_minimize_action_is_rejected(fakes: Fakes) -> None:
    with pytest.raises(ValueError):
        fakes.run(FakeGui(fakes.log), minimize_action="shrink")


def test_close_quits_by_default(fakes: Fakes) -> None:
    def script(g: FakeGui) -> None:
        assert g.on_closing is not None
        g.on_closing()
        assert g.destroyed.wait(WAIT)

    assert fakes.run(FakeGui(fakes.log, script=script)) == 0  # no close_action given
    assert_in_order(fakes.log, "window.hide", *QUIT_ORDER, "window.destroy")
