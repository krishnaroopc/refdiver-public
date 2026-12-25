"""Desktop launcher: ``python -m refdiver desktop``.

Wires the finished desktop pieces together:

1. ``single_instance.acquire`` (a second launch signals the first and exits 0),
2. ``load_config`` (a ``ConfigError`` exits 2 and releases the guard),
3. ``DesktopServer`` (uvicorn in a thread on a free ``127.0.0.1`` port),
4. ``WatchController`` (folder watcher; ``SecondWriterError`` exits 1),
5. the window (pywebview / WebView2) and the tray icon (pystray).

Thread layout (from the spike): the tray runs detached in its own
thread (``Icon.run_detached``), uvicorn in the server's thread, and
``webview.start`` owns the main thread. The window first shows an inline
"starting" page and navigates to ``http://127.0.0.1:<port>/`` once the server
answers (an error page with the reason if it does not).

Close = quit (``--close-action quit``, the default) or hide to the tray
(``--close-action hide``). Minimise = hide to the tray (``--minimize-action tray``,
the default on Windows and Linux; ``taskbar`` leaves the window on the taskbar,
or in the Dock, the default on macOS). The tray icon's "Open refdiver" brings
the window back.

macOS: the tray icon is a menu-bar icon in pywebview's Cocoa loop
(``_MacMenuBarIcon``), dialogs are native alerts (``refdiver.macos``), Cmd+Q
goes through the same safe Quit (pywebview asks the window's ``closing``
handler), a click on the Dock icon shows the hidden window
(``PywebviewGui.on_dock_reopen``), and a first start without a config
writes one (``PywebviewGui.prepare_config``).
Quit (tray menu, or the close button by default): hide the window,
``WatchController.quit_when_safe``, stop the watcher, stop the server (waiting
until it has answered every request in flight, so a batch whose request was
still planning is not cut off), release the guard, exit 0. Nothing is killed
when either wait times out: what is still running is logged to stderr and the
user is asked (native message box) whether to keep waiting or quit anyway.

``--no-window`` is a TEST AFFORDANCE (the frozen smoke test and the unit tests
use it): server and watcher run with no window and no tray, one line
``refdiver: serving on http://127.0.0.1:<port>/`` is printed, and the process
quits on a stdin line ``quit`` or on Ctrl+C. EOF on stdin does not quit, and
the single-instance focus signal does nothing in this mode.

``webview`` and ``pystray`` are imported only inside ``PywebviewGui`` methods,
so the other sub-commands and ``--no-window`` never load them; tests inject a
fake ``Gui`` instead.
"""

from __future__ import annotations

import html
import os
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol, TextIO

from refdiver import macos, single_instance
from refdiver.config import ConfigError, default_config_path, load_config, resolve_data_dir
from refdiver.contact import Contact
from refdiver.desktop_server import DesktopServer
from refdiver.desktop_watch import QuitReport, SecondWriterError, WatchController
from refdiver.web import DEFAULT_HOST

WINDOW_TITLE = "refdiver"
LOG_DIR_NAME = "logs"
LOG_NAME = "refdiver.log"
PROFILE_DIR_NAME = "webview-profile"
READY_TIMEOUT = 30.0  # seconds the splash waits for the server (frozen starts are slow)
QUIT_TIMEOUT = 30.0  # seconds quit_when_safe waits before asking what to do
STOP_TIMEOUT = 10.0  # seconds to wait for the watcher / server threads to end
QUIT_LINE = "quit"
ALREADY_RUNNING = "refdiver is already running; asked it to show its window"

CLOSE_HIDE = "hide"
CLOSE_QUIT = "quit"
CLOSE_ACTIONS = (CLOSE_HIDE, CLOSE_QUIT)

MINIMIZE_TRAY = "tray"
MINIMIZE_TASKBAR = "taskbar"
MINIMIZE_ACTIONS = (MINIMIZE_TRAY, MINIMIZE_TASKBAR)


# -- pages shown in the window ------------------------------------------------------

_PAGE = (
    "<!doctype html><html><head><meta charset=\"utf-8\"><title>refdiver</title>"
    "<meta name=\"color-scheme\" content=\"light\">"
    "<style>:root{{color-scheme:light}}"
    "html,body{{height:100%;margin:0;background:#ffffff;color:#1f2933;"
    "font-family:Segoe UI,Arial,sans-serif}}"
    "body{{display:flex;align-items:center;justify-content:center}}"
    "main{{max-width:34em;padding:1.5em;text-align:center}}"
    "h1{{font-size:1.4em;margin:0 0 .5em;color:{accent}}}"
    "p{{margin:.3em 0;color:#52606d;white-space:pre-wrap}}</style></head>"
    "<body><main><h1>{heading}</h1><p>{text}</p></main></body></html>"
)


def splash_html() -> str:
    """The "starting" page (light theme, no scripts)."""
    return _PAGE.format(accent="#1f2933", heading="Starting refdiver…",
                        text="Opening your library.")


def error_html(reason: str) -> str:
    """The page shown when the server did not come up; ``reason`` is escaped."""
    return _PAGE.format(accent="#b42318", heading="refdiver could not start",
                        text=html.escape(reason))


# -- the GUI seam (real implementation below, fakes in the tests) -------------------


class Window(Protocol):
    """The part of a pywebview window the launcher uses."""

    def show(self) -> None: ...
    def hide(self) -> None: ...
    def load_url(self, url: str) -> None: ...
    def load_html(self, page: str) -> None: ...
    def destroy(self) -> None: ...


class Tray(Protocol):
    """The tray icon: start does not block; update re-reads the pause label."""

    def start(self) -> None: ...
    def update(self) -> None: ...
    def stop(self) -> None: ...


class Gui(Protocol):
    """Everything the launcher needs from the GUI libraries."""

    def create_window(self, title: str, page: str, on_closing: Callable[[], bool]) -> Window:
        """A shown window with ``page`` as HTML. ``on_closing`` returns False to cancel a close."""
        ...

    def create_tray(
        self,
        on_open: Callable[[], None],
        on_toggle: Callable[[], None],
        on_quit: Callable[[], None],
        paused: Callable[[], bool],
    ) -> Tray: ...

    def run(self, window: Window, on_started: Callable[[], None], storage_path: Path) -> None:
        """Run the GUI loop on this (the main) thread until the window is destroyed."""
        ...

    def message_box(self, title: str, text: str) -> None: ...

    def confirm(self, title: str, text: str) -> bool:
        """Yes / No box; True for Yes."""
        ...


class _PywebviewWindow:
    def __init__(self, window: Any) -> None:
        self._window = window

    def show(self) -> None:
        self._window.show()
        self._window.restore()  # a minimized window stays minimized after show()

    def hide(self) -> None:
        self._window.hide()

    def load_url(self, url: str) -> None:
        self._window.load_url(url)

    def load_html(self, page: str) -> None:
        self._window.load_html(page)

    def destroy(self) -> None:
        self._window.destroy()


class _PystrayTray:
    def __init__(self, icon: Any) -> None:
        self._icon = icon

    def start(self) -> None:
        self._icon.run_detached()

    def update(self) -> None:
        self._icon.update_menu()

    def stop(self) -> None:
        self._icon.stop()


class _MacMenuBarIcon(_PystrayTray):
    """macOS: the menu-bar icon lives in pywebview's Cocoa run loop.

    pystray's own ``run_detached`` shows the icon from a helper thread, and its
    ``stop`` stops the shared ``NSApplication`` (pywebview's loop) from the
    calling thread; AppKit objects must only be touched on the main thread. So
    the icon is shown here on the main thread (``start`` runs before
    ``webview.start``), and ``stop`` only hides it on the main thread; the loop
    ends when the window is destroyed.
    """

    def start(self) -> None:
        self._icon.run_detached(lambda icon: None)  # no helper-thread show
        self._icon.visible = True

    def stop(self) -> None:
        try:
            from PyObjCTools import AppHelper

            AppHelper.callAfter(setattr, self._icon, "visible", False)
        except Exception as exc:  # the process is ending; the icon goes with it
            _say(f"refdiver: could not hide the menu-bar icon: {exc}")


def _tray_image() -> Any:
    """The tray icon: ``static/icon.png`` (made by ``packaging/make_icon.py``), else a plain generated one."""
    from PIL import Image, ImageDraw

    try:
        return Image.open(Path(__file__).resolve().parent / "static" / "icon.png").convert("RGBA")
    except OSError:
        pass
    image = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((2, 2, 61, 61), radius=12, fill=(31, 78, 121, 255))
    draw.text((22, 20), "R", fill=(255, 255, 255, 255))
    return image


class PywebviewGui:
    """The real GUI: pywebview (WebView2) window and pystray tray icon.

    The modules are imported on first use; pass ``webview_module`` /
    ``pystray_module`` only to substitute them.
    """

    def __init__(
        self, webview_module: Any = None, pystray_module: Any = None, *,
        minimize_to_tray: bool = True,
    ) -> None:
        self._minimize_to_tray = minimize_to_tray
        self._webview_module = webview_module
        self._pystray_module = pystray_module
        self._window: Any = None  # the raw pywebview window, for dialogs off Windows

    def _webview(self) -> Any:
        if self._webview_module is None:
            import webview

            self._webview_module = webview
        return self._webview_module

    def _pystray(self) -> Any:
        if self._pystray_module is None:
            import pystray

            self._pystray_module = pystray
        return self._pystray_module

    def create_window(self, title: str, page: str, on_closing: Callable[[], bool]) -> Window:
        window = self._webview().create_window(
            title, html=page, width=1200, height=800, min_size=(640, 400),
            background_color="#FFFFFF",
        )
        self._window = window
        window.events.closing += on_closing
        if self._minimize_to_tray:
            # Minimise = hide to the tray; show() restores it from there.
            window.events.minimized += window.hide
        return _PywebviewWindow(window)

    def create_tray(
        self,
        on_open: Callable[[], None],
        on_toggle: Callable[[], None],
        on_quit: Callable[[], None],
        paused: Callable[[], bool],
    ) -> Tray:
        pystray = self._pystray()
        menu = pystray.Menu(
            pystray.MenuItem("Open refdiver", lambda icon, item: on_open(), default=True),
            pystray.MenuItem(
                lambda item: "Resume watcher" if paused() else "Pause watcher",
                lambda icon, item: on_toggle(),
            ),
            pystray.MenuItem("Quit", lambda icon, item: on_quit()),
        )
        icon = pystray.Icon("refdiver", _tray_image(), WINDOW_TITLE, menu)
        return _MacMenuBarIcon(icon) if _is_macos() else _PystrayTray(icon)

    def run(self, window: Window, on_started: Callable[[], None], storage_path: Path) -> None:
        storage_path.mkdir(parents=True, exist_ok=True)
        # private_mode=False + storage_path keep localStorage (the font-size buttons)
        # across restarts.
        options: dict[str, Any] = {"private_mode": False, "storage_path": str(storage_path)}
        if _is_windows():
            # edgechromium is named so a missing WebView2 fails loudly instead of
            # falling back to the old MSHTML engine. Elsewhere pywebview picks its own
            # backend (GTK / Qt / Cocoa); a real window there is experimental.
            options["gui"] = "edgechromium"
        self._webview().start(on_started, **options)

    def message_box(self, title: str, text: str) -> None:
        if _is_macos() and self._mac_dialog(lambda: macos.alert(title, text), title, text):
            return
        if not _is_windows():
            self._dialog(title, text)
            return
        _message_box(title, text, 0x10)  # MB_OK | MB_ICONERROR

    def confirm(self, title: str, text: str) -> bool:
        if _is_macos():
            answer: list[bool] = []
            if self._mac_dialog(lambda: answer.append(macos.ask_yes_no(title, text)), title, text):
                return answer[0]
        if not _is_windows():
            return self._dialog(title, text, default=True)
        # MB_YESNO | MB_ICONWARNING | MB_TOPMOST; 6 == IDYES
        return _message_box(title, text, 0x04 | 0x30 | 0x40000) == 6

    def prepare_config(self, config_path: Path) -> None:
        """macOS first start: write the config if it is missing.

        Elsewhere nothing happens (the Windows installer writes the config).
        A failure is logged and the missing config is reported as before.
        """
        if not _is_macos():
            return
        try:
            if macos.first_start(config_path):
                _say(f"refdiver: wrote {config_path}")
        except (OSError, ValueError) as exc:
            _say(f"refdiver: could not set up {config_path}: {exc}")

    def on_dock_reopen(self, callback: Callable[[], None]) -> None:
        """macOS: a click on the Dock icon while the window is hidden or minimised calls ``callback``.

        Elsewhere nothing happens (there is no Dock). Must run before ``run``. If the
        handler cannot be installed, that is logged and the app runs on without it (the
        menu-bar icon still opens the window).
        """
        if not _is_macos():
            return
        try:
            macos.install_dock_reopen(callback)
        except Exception as exc:
            _say(f"refdiver: the Dock icon will not reopen the window: {exc}")

    def _mac_dialog(self, show: Callable[[], None], title: str, text: str) -> bool:
        """Run a native macOS dialog; False (after logging) if it could not be shown."""
        _say(f"{title}: {text}")
        try:
            show()
        except macos.DialogError as exc:
            _say(f"refdiver: could not show the dialog: {exc}")
            return False
        return True

    def _dialog(self, title: str, text: str, default: bool = True) -> bool:
        """Off Windows: stderr, plus the window's confirmation dialog when there is one.

        Returns the dialog's answer, or ``default`` (True = "keep waiting") when no
        window exists or the dialog fails. Never raises.
        """
        _say(f"{title}: {text}")
        if self._window is None:
            return default
        try:
            return bool(self._window.create_confirmation_dialog(title, text))
        except Exception as exc:  # the window may be hidden, destroyed or not yet shown
            _say(f"refdiver: could not show the dialog: {exc}")
            return default


def _is_windows() -> bool:
    return sys.platform == "win32"


def _is_macos() -> bool:
    return sys.platform == "darwin"


def _message_box(title: str, text: str, flags: int) -> int:
    """Native Windows message box (callable from any thread, needs no GUI library)."""
    import ctypes

    return int(ctypes.windll.user32.MessageBoxW(None, text, title, flags))  # type: ignore[attr-defined]


# -- stdout / stderr in a windowed frozen build ---------------------------------------


def ensure_streams(data_dir: Path) -> TextIO | None:
    """Give ``sys.stdout`` / ``sys.stderr`` a target when they are None.

    A windowed (no console) frozen build starts with both set to None, which
    crashes uvicorn's log formatter; a macOS app started from Finder or the Dock
    has both on ``/dev/null``, which loses every message. Such streams are
    replaced by one append-mode file
    ``<data_dir>/logs/refdiver.log`` (``os.devnull`` if it cannot be opened).
    Returns the opened file, or None when both streams already had a real target.
    """
    out_lost, err_lost = _goes_nowhere(sys.stdout), _goes_nowhere(sys.stderr)
    if not out_lost and not err_lost:
        return None
    try:
        folder = data_dir / LOG_DIR_NAME
        folder.mkdir(parents=True, exist_ok=True)
        stream = open(folder / LOG_NAME, "a", encoding="utf-8", errors="replace", buffering=1)
    except OSError:
        stream = open(os.devnull, "w", encoding="utf-8")
    if out_lost:
        sys.stdout = stream
    if err_lost:
        sys.stderr = stream
    return stream


def _goes_nowhere(stream: Any) -> bool:
    """None (a windowed Windows build), or on macOS ``/dev/null`` (an app started from Finder)."""
    return stream is None or (_is_macos() and macos.stream_goes_nowhere(stream))


# -- shutdown (shared by both modes) -----------------------------------------------------


def _say(text: str) -> None:
    print(text, file=sys.stderr, flush=True)


class _Session:
    """What is running, and the one quit sequence. ``shutdown`` is idempotent.

    ``hide`` runs first (window mode), ``finish`` last (tray stop, window
    destroy). ``ask_keep_waiting(report)`` is asked when ``quit_when_safe``
    times out and returns True to wait again.
    """

    def __init__(
        self,
        guard: Any,
        server: Any,
        watcher: Any,
        *,
        quit_timeout: float,
        ask_keep_waiting: Callable[[QuitReport], bool],
        hide: Callable[[], None] | None = None,
        finish: Callable[[], None] | None = None,
    ) -> None:
        self.guard, self.server, self.watcher = guard, server, watcher
        self.quit_timeout = quit_timeout
        self._ask_keep_waiting = ask_keep_waiting
        self._hide, self._finish = hide, finish
        self.quitting = threading.Event()  # set as soon as a quit starts
        self._lock = threading.Lock()
        self._done = False

    def request_quit(self) -> None:
        """Start the quit sequence on its own thread (called from GUI / tray threads)."""
        if self.quitting.is_set():
            return
        self.quitting.set()
        threading.Thread(target=self.shutdown, name="refdiver-quit", daemon=True).start()

    def shutdown(self) -> None:
        """Hide, wait for a safe point, stop watcher, server, guard, then finish."""
        self.quitting.set()
        with self._lock:
            if self._done:
                return
            self._done = True
            self._step("hide the window", self._hide)
            self._step("wait for running work", self._wait_until_safe)
            self._step("stop the watcher", lambda: self.watcher.stop(STOP_TIMEOUT))
            self._step("stop the server", self._stop_server)
            self._step("release the single-instance lock", self.guard.release)
            self._step("close the window", self._finish)

    def _step(self, what: str, action: Callable[[], Any] | None) -> None:
        if action is None:
            return
        try:
            action()
        except Exception as exc:  # later steps must still run
            _say(f"refdiver: could not {what}: {exc}")

    def _wait_until_safe(self) -> None:
        try:
            report = self.watcher.quit_when_safe(self.quit_timeout)
            while not report.safe:
                _say(report.message())
                if not self._ask_keep_waiting(report):
                    _say("refdiver: quitting anyway; unfinished work is reconciled later "
                         "(duplicate moves at a later start, renames at the next rename or undo)")
                    return
                report = self.watcher.quit_when_safe(self.quit_timeout)
        except KeyboardInterrupt:
            _say("refdiver: interrupted; quitting anyway")

    def _stop_server(self) -> None:
        """Stop the server, waiting (or asking) while it still answers a request.

        ``quit_when_safe`` cannot see a rename or duplicate batch whose request
        is still planning (its owner is registered only when the batch starts),
        and the requests run on worker threads that die with the process, so
        the server must have finished them before the quit goes on.
        """
        waited = 0.0
        while not self.server.stop(STOP_TIMEOUT):
            waited += STOP_TIMEOUT
            report = QuitReport(
                safe=False, waited=waited,
                still_running=["a request to the web server (for example a rename or "
                               "duplicate batch that was just started)"])
            _say(report.message())
            if not self._ask_keep_waiting(report):
                _say("refdiver: the web server did not stop in time; quitting anyway")
                return


def _teardown_after_failed_start(guard: Any, server: Any, watcher: Any) -> None:
    """Stop whatever was started, then release the guard (never raises)."""
    for what, action in (
        ("watcher", lambda: watcher and watcher.stop(STOP_TIMEOUT)),
        ("server", lambda: server and server.stop(STOP_TIMEOUT)),
        ("guard", guard.release),
    ):
        try:
            action()
        except Exception as exc:
            _say(f"refdiver: could not stop the {what}: {exc}")


# -- window mode -----------------------------------------------------------------------------


class _WindowedApp:
    """The window / tray side of one run."""

    def __init__(
        self,
        gui: Gui,
        data_dir: Path,
        guard: Any,
        server: Any,
        watcher: Any,
        close_action: str,
        quit_timeout: float,
        ready_timeout: float,
    ) -> None:
        self.gui, self.data_dir = gui, data_dir
        self.guard, self.server, self.watcher = guard, server, watcher
        self.close_action = close_action
        self.ready_timeout = ready_timeout
        self.window: Window | None = None
        self.tray: Tray | None = None
        self.session = _Session(
            guard, server, watcher, quit_timeout=quit_timeout,
            ask_keep_waiting=self._ask_keep_waiting,
            hide=self._hide, finish=self._finish,
        )

    def run(self) -> int:
        self.window = self.gui.create_window(WINDOW_TITLE, splash_html(), self.on_closing)
        self.tray = self.gui.create_tray(
            self.show, self.toggle_watcher, self.session.request_quit,
            lambda: self.watcher.paused,
        )
        # Runs on the guard's listener thread; show() marshals to the GUI itself.
        self.guard.set_focus_callback(self.show)
        on_dock_reopen = getattr(self.gui, "on_dock_reopen", None)  # macOS Dock icon (real GUI only)
        if on_dock_reopen is not None:
            on_dock_reopen(self.show)
        self.tray.start()
        try:
            self.gui.run(self.window, self.load_app, self.data_dir / PROFILE_DIR_NAME)
        except Exception as exc:
            self.session.shutdown()
            _say(f"refdiver: the window failed: {exc}")
            self.gui.message_box(
                "refdiver", f"The refdiver window could not be opened:\n\n{exc}")
            return 1
        self.session.shutdown()  # the loop ended without Quit (window destroyed some other way)
        return 0

    def show(self) -> None:
        if self.window is not None and not self.session.quitting.is_set():
            self.window.show()

    def on_closing(self) -> bool:
        """The ``closing`` event: True lets the close through (only while quitting)."""
        if self.session.quitting.is_set():
            return True
        if self.close_action == CLOSE_QUIT:
            self.session.request_quit()
        elif self.window is not None:
            try:
                self.window.hide()
            except Exception as exc:  # still cancel: closing would end the app
                _say(f"refdiver: could not hide the window: {exc}")
        return False

    def toggle_watcher(self) -> None:
        try:
            if self.watcher.paused:
                self.watcher.resume()
            else:
                self.watcher.pause()
        except Exception as exc:
            _say(f"refdiver: could not pause or resume the watcher: {exc}")
        if self.tray is not None:
            self.tray.update()

    def load_app(self) -> None:
        """Runs on the GUI's start thread: splash until the server answers, then the app."""
        window = self.window
        assert window is not None
        ready = self.server.wait_ready(self.ready_timeout)
        if self.session.quitting.is_set():
            return
        if ready:
            window.load_url(f"http://{DEFAULT_HOST}:{self.server.port}/")
            return
        err = self.server.error
        reason = (f"The web server stopped while starting: {err!r}" if err is not None
                  else f"The web server did not answer within {self.ready_timeout:.0f} seconds.")
        _say(f"refdiver: {reason}")
        window.load_html(error_html(reason))

    def _hide(self) -> None:
        if self.window is not None:
            self.window.hide()

    def _finish(self) -> None:
        # The quitting flag is set, so closing now passes through.
        try:
            if self.tray is not None:
                self.tray.stop()
        finally:
            if self.window is not None:
                self.window.destroy()

    def _ask_keep_waiting(self, report: QuitReport) -> bool:
        items = "\n".join(f"  - {item}" for item in report.still_running)
        return self.gui.confirm(
            "refdiver is still working",
            f"Still running after {report.waited:.0f} seconds:\n{items}\n\n"
            "Yes: keep waiting for it to finish.\n"
            "No: quit anyway (this work is interrupted; refdiver reconciles it later: "
            "duplicate moves at a later start, renames at the next rename or undo).",
        )


# -- no-window mode (test affordance) -------------------------------------------------------


def _start_stdin_reader(stdin: TextIO | None, quit_event: threading.Event) -> None:
    """Set ``quit_event`` on a stdin line equal to ``quit``; EOF and other lines are ignored."""
    if stdin is None:
        return

    def read() -> None:
        try:
            for line in iter(stdin.readline, ""):
                if line.strip() == QUIT_LINE:
                    quit_event.set()
                    return
        except (OSError, ValueError):  # closed or unreadable stdin
            return

    threading.Thread(target=read, name="refdiver-stdin", daemon=True).start()


def _run_headless(
    guard: Any, server: Any, watcher: Any, stdin: TextIO | None,
    quit_timeout: float, ready_timeout: float,
) -> int:
    session = _Session(guard, server, watcher, quit_timeout=quit_timeout,
                       ask_keep_waiting=lambda report: True)
    guard.set_focus_callback(lambda: None)  # a second launch changes nothing here
    if not server.wait_ready(ready_timeout):
        session.shutdown()
        _say(f"refdiver: the web server did not start: {server.error!r}")
        return 1
    quit_event = threading.Event()
    _start_stdin_reader(stdin, quit_event)
    print(f"refdiver: serving on http://{DEFAULT_HOST}:{server.port}/", flush=True)
    try:
        while not quit_event.wait(0.2):
            pass
    except KeyboardInterrupt:
        pass
    session.shutdown()
    return 0


# -- entry points ------------------------------------------------------------------------------


def run_desktop(
    data_dir: Path,
    *,
    no_window: bool = False,
    close_action: str = CLOSE_QUIT,
    minimize_action: str = MINIMIZE_TRAY,
    gui: Gui | None = None,
    stdin: TextIO | None = None,
    acquire: Callable[[Path], Any] = single_instance.acquire,
    config_loader: Callable[..., Any] = load_config,
    server_factory: Callable[..., Any] = DesktopServer,
    watcher_factory: Callable[..., Any] = WatchController,
    ready_timeout: float = READY_TIMEOUT,
    quit_timeout: float = QUIT_TIMEOUT,
) -> int:
    """Run the desktop app on ``data_dir`` until it quits; returns the exit code.

    0 = clean quit (or a second launch), 1 = could not start (second writer,
    server or watcher failure, window failure), 2 = bad config. The keyword
    arguments are seams for the tests.
    """
    if close_action not in CLOSE_ACTIONS:
        raise ValueError(f"close_action must be one of {CLOSE_ACTIONS}, got {close_action!r}")
    if minimize_action not in MINIMIZE_ACTIONS:
        raise ValueError(f"minimize_action must be one of {MINIMIZE_ACTIONS}, got {minimize_action!r}")
    if gui is None and not no_window:
        gui = PywebviewGui(minimize_to_tray=minimize_action == MINIMIZE_TRAY)
    if no_window and stdin is None:
        stdin = sys.stdin

    def fail(code: int, text: str) -> int:
        _say(f"refdiver: {text}")
        if gui is not None and not no_window:
            try:
                gui.message_box("refdiver", text)
            except Exception as exc:
                _say(f"refdiver: could not show the message: {exc}")
        return code

    guard = acquire(data_dir)
    if guard is None:
        print(ALREADY_RUNNING, file=sys.stderr, flush=True)
        return 0

    config_path = default_config_path(data_dir)
    prepare_config = getattr(gui, "prepare_config", None)  # macOS first start (real GUI only)
    if prepare_config is not None and not no_window:
        prepare_config(config_path)
    try:
        config = config_loader(config_path, data_dir=data_dir)
    except ConfigError as exc:
        guard.release()
        return fail(2, str(exc))
    except BaseException:
        guard.release()
        raise

    server = watcher = None
    try:
        # One object for both, so an address saved in the window reaches the watcher too.
        contact = Contact(config.mailto, config_path)
        server = server_factory(config.db_path, config.onedrive_root, contact,
                                config_path)
        server.start()
        watcher = watcher_factory(config.db_path, config.onedrive_root, config.watched_folders,
                                  mailto=contact, config_path=config_path)
        watcher.start()
    except SecondWriterError as exc:
        _teardown_after_failed_start(guard, server, watcher)
        return fail(1, str(exc))
    except Exception as exc:
        _teardown_after_failed_start(guard, server, watcher)
        return fail(1, f"could not start: {exc}")
    except BaseException:
        _teardown_after_failed_start(guard, server, watcher)
        raise

    if no_window:
        return _run_headless(guard, server, watcher, stdin, quit_timeout, ready_timeout)
    assert gui is not None
    app = _WindowedApp(gui, data_dir, guard, server, watcher, close_action,
                       quit_timeout, ready_timeout)
    try:
        return app.run()
    except BaseException:
        app.session.shutdown()
        raise


def cmd_desktop(args: Any) -> int:
    """The ``desktop`` sub-command (``args`` from ``__main__.build_parser``)."""
    data_dir = resolve_data_dir(args.data_dir)
    ensure_streams(data_dir)
    return run_desktop(data_dir, no_window=args.no_window, close_action=args.close_action,
                       minimize_action=args.minimize_action)
