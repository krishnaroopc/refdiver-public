"""The desktop shell imports and degrades gracefully off Windows.

``sys.platform`` is faked; no real window, tray or dialog is ever created.
"""

from __future__ import annotations

import ctypes
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from refdiver import desktop
from refdiver.desktop import PywebviewGui

NON_WINDOWS = ["linux", "darwin"]
# macOS dialogs are native alerts (tests/test_macos.py); these window-dialog fallbacks are Linux.
WINDOW_DIALOG_SYSTEMS = ["linux"]


class _Window:
    """A stand-in for a pywebview window with a confirmation dialog."""

    def __init__(self, answer: bool = True, error: Exception | None = None) -> None:
        self.answer, self.error = answer, error
        self.dialogs: list[tuple[str, str]] = []

    def create_confirmation_dialog(self, title: str, message: str) -> bool:
        self.dialogs.append((title, message))
        if self.error is not None:
            raise self.error
        return self.answer


class _Webview:
    def __init__(self, window: _Window | None = None) -> None:
        self.window = window or _Window()
        self.started: list[tuple[Any, dict[str, Any]]] = []

    def create_window(self, title: str, **kwargs: Any) -> Any:
        return _WindowEvents(self.window)

    def start(self, func: Any, **kwargs: Any) -> None:
        self.started.append((func, kwargs))


class _EventList(list):  # type: ignore[type-arg]
    def __iadd__(self, handler: Any) -> _EventList:
        self.append(handler)
        return self


class _WindowEvents:
    """Delegates to ``_Window`` but gives it ``+=``-able events like pywebview's."""

    def __init__(self, window: _Window) -> None:
        self._window = window
        self.events = SimpleNamespace(closing=_EventList(), minimized=_EventList())

    def hide(self) -> None: ...

    def create_confirmation_dialog(self, title: str, message: str) -> bool:
        return self._window.create_confirmation_dialog(title, message)


@pytest.fixture
def no_windll(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail the test if anything reaches for ``ctypes.windll`` (it does not exist off Windows)."""

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("ctypes.windll used off Windows")

    monkeypatch.setattr(desktop, "_message_box", boom)
    monkeypatch.delattr(ctypes, "windll", raising=False)


@pytest.mark.parametrize("platform", NON_WINDOWS)
def test_desktop_imports_without_windll(platform: str) -> None:
    # A clean interpreter, so no module is reloaded in this one.
    code = "; ".join([
        "import sys, ctypes",
        "import refdiver.desktop",  # load every dependency under the real platform first
        "del sys.modules['refdiver.desktop']",
        f"sys.platform = {platform!r}",
        "ctypes.__dict__.pop('windll', None)",
        "import refdiver.desktop as d",  # re-executes only the desktop module
        "assert not hasattr(ctypes, 'windll') and d.PywebviewGui",
        "print('ok')",
    ])
    root = Path(__file__).resolve().parent.parent
    done = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True,
                          text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "ok"


@pytest.mark.parametrize("platform", NON_WINDOWS)
def test_run_omits_gui_off_windows(platform: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(sys, "platform", platform)
    wv = _Webview()
    gui = PywebviewGui(webview_module=wv, pystray_module=object())
    profile = tmp_path / "webview-profile"
    on_started = lambda: None  # noqa: E731
    gui.run(object(), on_started, profile)  # type: ignore[arg-type]
    func, kwargs = wv.started[0]
    assert func is on_started
    assert "gui" not in kwargs
    assert kwargs == {"private_mode": False, "storage_path": str(profile)}
    assert profile.is_dir()


def test_run_names_edgechromium_on_windows(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    wv = _Webview()
    PywebviewGui(webview_module=wv, pystray_module=object()).run(
        object(), lambda: None, tmp_path / "p")  # type: ignore[arg-type]
    assert wv.started[0][1]["gui"] == "edgechromium"


@pytest.mark.parametrize("platform", WINDOW_DIALOG_SYSTEMS)
def test_dialogs_without_a_window_fall_back(
    platform: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], no_windll: None
) -> None:
    monkeypatch.setattr(sys, "platform", platform)
    gui = PywebviewGui(webview_module=_Webview(), pystray_module=object())
    gui.message_box("refdiver", "it broke")  # must not raise
    assert gui.confirm("still working", "keep going?") is True  # "keep waiting"
    err = capsys.readouterr().err
    assert "it broke" in err and "keep going?" in err


@pytest.mark.parametrize("platform", WINDOW_DIALOG_SYSTEMS)
def test_dialogs_use_the_window_dialog_when_there_is_one(
    platform: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], no_windll: None
) -> None:
    monkeypatch.setattr(sys, "platform", platform)
    window = _Window(answer=False)
    gui = PywebviewGui(webview_module=_Webview(window), pystray_module=object())
    gui.create_window("refdiver", "x", lambda: False)
    assert gui.confirm("t", "wait?") is False  # the user's answer is honoured
    gui.message_box("t2", "oops")
    assert window.dialogs == [("t", "wait?"), ("t2", "oops")]
    assert "wait?" in capsys.readouterr().err


@pytest.mark.parametrize("platform", WINDOW_DIALOG_SYSTEMS)
def test_a_failing_window_dialog_does_not_raise(
    platform: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], no_windll: None
) -> None:
    monkeypatch.setattr(sys, "platform", platform)
    window = _Window(error=RuntimeError("window is gone"))
    gui = PywebviewGui(webview_module=_Webview(window), pystray_module=object())
    gui.create_window("refdiver", "x", lambda: False)
    gui.message_box("t", "oops")
    assert gui.confirm("t", "wait?") is True  # falls back to "keep waiting"
    assert "window is gone" in capsys.readouterr().err


def test_windows_still_calls_the_native_box(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    calls: list[int] = []
    answer = {"value": 6}
    monkeypatch.setattr(desktop, "_message_box", lambda t, x, flags: calls.append(flags) or answer["value"])
    gui = PywebviewGui(webview_module=_Webview(), pystray_module=object())
    assert gui.confirm("t", "x") is True
    answer["value"] = 7
    assert gui.confirm("t", "x") is False
    gui.message_box("t", "x")
    assert calls == [0x04 | 0x30 | 0x40000, 0x04 | 0x30 | 0x40000, 0x10]


@pytest.mark.parametrize("platform", NON_WINDOWS)
def test_tray_image_and_minimize_option_work_off_windows(
    platform: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", platform)
    assert desktop._tray_image().size[0] > 0
    tray = PywebviewGui(webview_module=_Webview(), pystray_module=object(), minimize_to_tray=True)
    taskbar = PywebviewGui(webview_module=_Webview(), pystray_module=object(), minimize_to_tray=False)
    shown = tray.create_window("refdiver", "x", lambda: False)
    taskbar.create_window("refdiver", "x", lambda: False)
    assert shown is not None
    assert len(tray._window.events.minimized) == 1
    assert taskbar._window.events.minimized == []
