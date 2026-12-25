"""The macOS pieces of the desktop app: native dialogs, first start, menu-bar icon, Trash.

``sys.platform``, ``osascript``, pystray and Foundation are faked, so these run on every
system and never show a dialog or touch the real Trash (except the one opt-in test at the
end, which the macOS workflow enables on its runner).
"""

from __future__ import annotations

import io
import os
import subprocess
import sys
import tomllib
import types
from pathlib import Path
from typing import Any

import pytest

from refdiver import desktop, macos, recycle, scan
from refdiver.config import ConfigError, load_config
from refdiver.desktop import PywebviewGui, ensure_streams, run_desktop


class FakeOsascript:
    """Records osascript calls and answers them from a list of (returncode, stdout, stderr)."""

    def __init__(self, *answers: tuple[int, str, str]) -> None:
        self.answers = list(answers)
        self.calls: list[list[str]] = []

    def __call__(self, argv: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(argv))
        code, out, err = self.answers.pop(0) if self.answers else (0, "", "")
        return subprocess.CompletedProcess(list(argv), code, out, err)


CANCEL = (1, "", "execution error: User canceled. (-128)\n")


@pytest.fixture
def osa(monkeypatch: pytest.MonkeyPatch) -> FakeOsascript:
    fake = FakeOsascript()
    monkeypatch.setattr(macos, "_run", fake)
    return fake


# -- dialogs ----------------------------------------------------------------------------------


def test_texts_are_argv_items_never_part_of_the_script(osa: FakeOsascript) -> None:
    nasty = 'say "hi" & do shell script "rm -rf ~" \\ end run'
    macos.alert("t\"itle", nasty)
    [argv] = osa.calls
    assert argv[:2] == [macos.OSASCRIPT, "-e"]
    assert argv[3:] == ["t\"itle", nasty]
    assert nasty not in argv[2] and "on run argv" in argv[2] and "as critical" in argv[2]


@pytest.mark.parametrize(("stdout", "expected"), [("Yes\n", True), ("No\n", False)])
def test_yes_no_reads_the_button(osa: FakeOsascript, stdout: str, expected: bool) -> None:
    osa.answers = [(0, stdout, "")]
    assert macos.ask_yes_no("t", "x") is expected
    assert '{"No", "Yes"} default button "Yes"' in osa.calls[0][2]


def test_cancel_is_none_and_other_failures_raise(osa: FakeOsascript) -> None:
    osa.answers = [CANCEL, (1, "", "syntax error")]
    assert macos.choose_folder("t", Path("/x")) is None
    with pytest.raises(macos.DialogError, match="syntax error"):
        macos.alert("t", "x")


def test_missing_osascript_is_a_dialog_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(argv: Any) -> Any:
        raise FileNotFoundError("no osascript")

    monkeypatch.setattr(macos, "_run", boom)
    with pytest.raises(macos.DialogError, match="no osascript"):
        macos.ask_yes_no("t", "x")


# -- first start ------------------------------------------------------------------------------


def test_first_start_asks_nothing_and_writes_the_installer_keys(
        tmp_path: Path, osa: FakeOsascript) -> None:
    home = tmp_path / "home"
    home.mkdir()
    config = tmp_path / "Application Support" / "refdiver" / "config.local.toml"
    assert macos.first_start(config, home) is True
    assert osa.calls == []
    assert tomllib.loads(config.read_text(encoding="utf-8")) == {
        "onedrive_root": str(home), "watched_folders": []}
    loaded = load_config(config, data_dir=config.parent)
    assert (loaded.onedrive_root, loaded.mailto, loaded.watched_folders) == (str(home), "", [])


def test_first_start_never_touches_an_existing_config(tmp_path: Path, osa: FakeOsascript) -> None:
    config = tmp_path / "config.local.toml"
    config.write_text("keep me", encoding="utf-8")
    assert macos.first_start(config, tmp_path) is False
    assert osa.calls == [] and config.read_text(encoding="utf-8") == "keep me"


def test_config_text_survives_awkward_paths(tmp_path: Path) -> None:
    home = Path("/Users/o'brien \"x\"/Dokumente\\ü")
    assert tomllib.loads(macos.config_text(home))["onedrive_root"] == str(home)


# -- the desktop shell on macOS ----------------------------------------------------------------


class _Webview:
    def __init__(self) -> None:
        self.dialogs: list[tuple[str, str]] = []

    def create_window(self, title: str, **kwargs: Any) -> Any:
        window = types.SimpleNamespace(
            events=types.SimpleNamespace(closing=_Handlers(), minimized=_Handlers()),
            hide=lambda: None,
            create_confirmation_dialog=lambda t, m: self.dialogs.append((t, m)) or False,
        )
        return window


class _Handlers(list):  # type: ignore[type-arg]
    def __iadd__(self, handler: Any) -> _Handlers:
        self.append(handler)
        return self


@pytest.fixture
def mac(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")

    def no_windll(*args: Any) -> Any:
        raise AssertionError("Windows message box used on macOS")

    monkeypatch.setattr(desktop, "_message_box", no_windll)


def test_mac_dialogs_are_native_alerts(mac: None, osa: FakeOsascript,
                                       capsys: pytest.CaptureFixture[str]) -> None:
    webview = _Webview()
    gui = PywebviewGui(webview_module=webview, pystray_module=object())
    gui.create_window("refdiver", "x", lambda: False)
    osa.answers = [(0, "", ""), (0, "No\n", ""), (0, "Yes\n", "")]
    gui.message_box("refdiver", "it broke")
    assert gui.confirm("still working", "keep waiting?") is False
    assert gui.confirm("still working", "keep waiting?") is True
    assert [c[3:] for c in osa.calls] == [["refdiver", "it broke"],
                                         ["still working", "keep waiting?"],
                                         ["still working", "keep waiting?"]]
    assert webview.dialogs == []  # pywebview's OK / Cancel dialog is not used
    assert "it broke" in capsys.readouterr().err  # and the log still has it


def test_mac_dialog_failure_falls_back_to_the_window(mac: None, osa: FakeOsascript) -> None:
    webview = _Webview()
    gui = PywebviewGui(webview_module=webview, pystray_module=object())
    osa.answers = [(1, "", "boom"), (1, "", "boom")]
    assert gui.confirm("t", "wait?") is True  # no window yet: "keep waiting"
    gui.create_window("refdiver", "x", lambda: False)
    osa.answers = [(1, "", "boom")]
    assert gui.confirm("t", "wait?") is False  # the window's dialog answered
    assert webview.dialogs == [("t", "wait?")]


@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_prepare_config_does_nothing_off_macos(platform: str, monkeypatch: pytest.MonkeyPatch,
                                               tmp_path: Path, osa: FakeOsascript) -> None:
    monkeypatch.setattr(sys, "platform", platform)
    PywebviewGui(webview_module=object(), pystray_module=object()).prepare_config(
        tmp_path / "config.local.toml")
    assert osa.calls == [] and not (tmp_path / "config.local.toml").exists()


def test_prepare_config_on_macos(mac: None, tmp_path: Path, osa: FakeOsascript,
                                 monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    config = tmp_path / "data" / "config.local.toml"
    PywebviewGui(webview_module=object(), pystray_module=object()).prepare_config(config)
    assert tomllib.loads(config.read_text(encoding="utf-8"))["onedrive_root"] == str(tmp_path)


def test_prepare_config_failure_is_logged(mac: None, tmp_path: Path,
                                         capsys: pytest.CaptureFixture[str]) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x", encoding="utf-8")
    PywebviewGui(webview_module=object(), pystray_module=object()).prepare_config(
        blocker / "config.local.toml")
    assert "could not set up" in capsys.readouterr().err


class _SetupGui:
    """Just enough GUI for ``run_desktop`` to reach the config check."""

    def __init__(self, log: list[str]) -> None:
        self.log = log

    def prepare_config(self, path: Path) -> None:
        self.log.append(f"prepare {path.name}")

    def message_box(self, title: str, text: str) -> None:
        self.log.append("message")


@pytest.mark.parametrize("no_window", [False, True])
def test_run_desktop_prepares_the_config_before_loading_it(tmp_path: Path, no_window: bool) -> None:
    log: list[str] = []
    guard = types.SimpleNamespace(release=lambda: log.append("release"))

    def loader(path: Path, *, data_dir: Path) -> Any:
        log.append("load")
        raise ConfigError("Config file not found")

    code = run_desktop(tmp_path, no_window=no_window, gui=_SetupGui(log),  # type: ignore[arg-type]
                       stdin=io.StringIO(), acquire=lambda d: guard, config_loader=loader)
    assert code == 2
    expected = ["load", "release"] if no_window else [
        "prepare config.local.toml", "load", "release", "message"]
    assert log == expected


class _FakeIcon:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.visible = False

    def run_detached(self, setup: Any = None) -> None:
        self.calls.append("run_detached")
        self.setup = setup

    def stop(self) -> None:
        self.calls.append("stop")  # would stop pywebview's NSApplication on macOS

    def update_menu(self) -> None:
        self.calls.append("update_menu")


class _FakePystray:
    def __init__(self) -> None:
        self.icon = _FakeIcon()

    def Menu(self, *items: Any) -> tuple[Any, ...]:  # noqa: N802 - pystray's names
        return items

    def MenuItem(self, *args: Any, **kwargs: Any) -> Any:  # noqa: N802
        return args

    def Icon(self, *args: Any) -> _FakeIcon:  # noqa: N802
        return self.icon


@pytest.mark.parametrize(("platform", "kind"), [
    ("darwin", desktop._MacMenuBarIcon), ("win32", desktop._PystrayTray),
    ("linux", desktop._PystrayTray)])
def test_tray_kind_follows_the_platform(monkeypatch: pytest.MonkeyPatch, platform: str,
                                        kind: type) -> None:
    monkeypatch.setattr(sys, "platform", platform)
    gui = PywebviewGui(webview_module=object(), pystray_module=_FakePystray())
    tray = gui.create_tray(lambda: None, lambda: None, lambda: None, lambda: False)
    assert type(tray) is kind


def test_menu_bar_icon_never_stops_the_shared_loop(monkeypatch: pytest.MonkeyPatch,
                                                   capsys: pytest.CaptureFixture[str]) -> None:
    icon = _FakeIcon()
    tray = desktop._MacMenuBarIcon(icon)
    tray.start()
    assert icon.calls == ["run_detached"] and icon.visible is True
    assert callable(icon.setup)  # pystray then does not show it from its helper thread
    tray.update()
    after: list[tuple[Any, ...]] = []
    helper = types.ModuleType("PyObjCTools.AppHelper")
    helper.callAfter = lambda *args: after.append(args)  # type: ignore[attr-defined]
    package = types.ModuleType("PyObjCTools")
    package.AppHelper = helper  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "PyObjCTools", package)
    monkeypatch.setitem(sys.modules, "PyObjCTools.AppHelper", helper)
    tray.stop()
    assert "stop" not in icon.calls
    assert after == [(setattr, icon, "visible", False)]


def test_menu_bar_icon_stop_without_pyobjc_does_not_raise(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setitem(sys.modules, "PyObjCTools", None)
    desktop._MacMenuBarIcon(_FakeIcon()).stop()
    assert "menu-bar icon" in capsys.readouterr().err


# -- the Dock icon ----------------------------------------------------------------------------


@pytest.fixture
def no_reopen_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(macos, "_reopen_callback", None)
    monkeypatch.setattr(macos, "_reopen_delegate_class", None)


class _FakeBrowserView:
    """pywebview's Cocoa ``BrowserView`` as far as the Dock handler uses it."""

    class AppDelegate:
        def applicationShouldTerminate_(self, app: Any) -> bool:
            return True

    _shared_app_delegate: Any = None


def _fake_objc(monkeypatch: pytest.MonkeyPatch) -> list[bytes]:
    signatures: list[bytes] = []

    def typed_selector(signature: bytes) -> Any:
        signatures.append(signature)
        return lambda function: function

    module = types.ModuleType("objc")
    module.typedSelector = typed_selector  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "objc", module)
    return signatures


def test_dock_click_with_a_visible_window_keeps_the_default(no_reopen_state: None) -> None:
    macos._reopen_callback = lambda: None
    started: list[Any] = []
    assert macos.handle_reopen(True, start=started.append) is True
    assert started == []


def test_dock_click_with_the_window_hidden_shows_it(no_reopen_state: None) -> None:
    def show() -> None: ...
    macos._reopen_callback = show
    started: list[Any] = []
    assert macos.handle_reopen(False, start=started.append) is False
    assert started == [show]


def test_dock_click_before_install_keeps_the_default(no_reopen_state: None) -> None:
    started: list[Any] = []
    assert macos.handle_reopen(False, start=started.append) is True
    assert started == []


def test_dock_click_shows_off_the_main_thread_and_survives_errors(
        capsys: pytest.CaptureFixture[str]) -> None:
    import threading

    ran = threading.Event()
    names: list[str] = []

    def failing_show() -> None:
        names.append(threading.current_thread().name)
        ran.set()
        raise RuntimeError("window gone")

    before = set(threading.enumerate())
    macos._start_thread(failing_show)
    assert ran.wait(5)
    for thread in set(threading.enumerate()) - before:
        thread.join(5)
    assert names == ["refdiver-dock-reopen"]
    assert "could not reopen the window: window gone" in capsys.readouterr().err


def test_install_dock_reopen_swaps_in_a_delegate_subclass(
        monkeypatch: pytest.MonkeyPatch, no_reopen_state: None) -> None:
    signatures = _fake_objc(monkeypatch)
    view = type("BrowserView", (_FakeBrowserView,), {})
    original = view.AppDelegate
    calls: list[str] = []
    macos.install_dock_reopen(lambda: calls.append("show"), browser_view=view)

    delegate_class = view.AppDelegate
    assert delegate_class is not original and issubclass(delegate_class, original)
    assert signatures == [b"Z@:@Z"]  # BOOL return, id app, BOOL flag
    delegate = delegate_class()
    assert delegate.applicationShouldTerminate_(None) is True  # pywebview's Cmd+Q path kept
    monkeypatch.setattr(macos, "_start_thread", lambda callback: callback())
    assert delegate.applicationShouldHandleReopen_hasVisibleWindows_(None, 0) is False
    assert calls == ["show"]
    assert delegate.applicationShouldHandleReopen_hasVisibleWindows_(None, 1) is True
    assert calls == ["show"]

    macos.install_dock_reopen(lambda: None, browser_view=view)  # again: no new class
    assert view.AppDelegate is delegate_class and signatures == [b"Z@:@Z"]


def test_install_dock_reopen_after_the_delegate_exists_raises(
        monkeypatch: pytest.MonkeyPatch, no_reopen_state: None) -> None:
    _fake_objc(monkeypatch)
    view = type("BrowserView", (_FakeBrowserView,), {"_shared_app_delegate": object()})
    original = view.AppDelegate
    with pytest.raises(RuntimeError, match="already created"):
        macos.install_dock_reopen(lambda: None, browser_view=view)
    assert view.AppDelegate is original and macos._reopen_callback is None


@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_on_dock_reopen_does_nothing_off_macos(platform: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", platform)

    def boom(*args: Any) -> None:
        raise AssertionError("Dock handler installed off macOS")

    monkeypatch.setattr(macos, "install_dock_reopen", boom)
    PywebviewGui(webview_module=object(), pystray_module=object()).on_dock_reopen(lambda: None)


def test_on_dock_reopen_on_macos(mac: None, monkeypatch: pytest.MonkeyPatch) -> None:
    installed: list[Any] = []
    monkeypatch.setattr(macos, "install_dock_reopen", installed.append)

    def show() -> None: ...
    PywebviewGui(webview_module=object(), pystray_module=object()).on_dock_reopen(show)
    assert installed == [show]


def test_on_dock_reopen_failure_is_logged(mac: None, monkeypatch: pytest.MonkeyPatch,
                                          capsys: pytest.CaptureFixture[str]) -> None:
    def broken(callback: Any) -> None:
        raise AttributeError("type object 'BrowserView' has no attribute 'AppDelegate'")

    monkeypatch.setattr(macos, "install_dock_reopen", broken)
    PywebviewGui(webview_module=object(), pystray_module=object()).on_dock_reopen(lambda: None)
    assert "Dock icon will not reopen the window" in capsys.readouterr().err


# -- streams, options, arguments --------------------------------------------------------------


@pytest.mark.skipif(sys.platform == "win32", reason="/dev/null identity is a POSIX matter")
def test_dev_null_is_recognised(tmp_path: Path) -> None:
    with open(os.devnull, "w") as null, open(tmp_path / "f", "w") as real:
        assert macos.stream_goes_nowhere(null) is True
        assert macos.stream_goes_nowhere(real) is False
    assert macos.stream_goes_nowhere(io.StringIO()) is False
    assert macos.stream_goes_nowhere(object()) is False


@pytest.mark.parametrize(("platform", "redirected"), [("darwin", True), ("win32", False),
                                                      ("linux", False)])
def test_output_to_nowhere_goes_to_the_log_only_on_macos(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path, platform: str, redirected: bool) -> None:
    stdout, stderr = io.StringIO(), io.StringIO()
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(macos, "stream_goes_nowhere", lambda stream: stream is stdout)
    stream = ensure_streams(tmp_path)
    try:
        if redirected:
            assert stream is not None and sys.stdout is stream and sys.stderr is stderr
            assert (tmp_path / "logs" / "refdiver.log").is_file()
        else:
            assert stream is None and sys.stdout is stdout
    finally:
        if stream is not None:
            stream.close()


@pytest.mark.parametrize(("platform", "default"), [("darwin", "taskbar"), ("win32", "tray"),
                                                   ("linux", "tray")])
def test_minimize_default_follows_the_platform(monkeypatch: pytest.MonkeyPatch, platform: str,
                                               default: str) -> None:
    from refdiver.__main__ import build_parser

    monkeypatch.setattr(sys, "platform", platform)
    args = build_parser().parse_args(["desktop"])
    assert args.minimize_action == default
    assert build_parser().parse_args(["desktop", "--minimize-action", "tray"]).minimize_action == "tray"


def _entry_arguments() -> Any:
    root = Path(__file__).resolve().parent.parent
    spec = __import__("importlib.util").util.spec_from_file_location(
        "entry_desktop_under_test", root / "packaging" / "entry_desktop.py")
    module = __import__("importlib.util").util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module._arguments


@pytest.mark.parametrize(("platform", "expected"), [
    ("darwin", ["desktop"]), ("win32", ["desktop", "-psn_0_12345"])])
def test_finder_process_number_is_dropped_on_macos(monkeypatch: pytest.MonkeyPatch, platform: str,
                                                   expected: list[str]) -> None:
    arguments = _entry_arguments()
    monkeypatch.setattr(sys, "platform", platform)
    assert arguments(["-psn_0_12345"]) == expected
    assert arguments(["ocr", "--config", "x"]) == ["ocr", "--config", "x"]
    assert arguments(["--no-window"]) == ["desktop", "--no-window"]


# -- the app bundle -----------------------------------------------------------------------------


def test_bundle_metadata(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from tests.test_packaging_platform import run_spec

    plist = run_spec(monkeypatch, tmp_path, "darwin")["app"].kwargs
    info = plist["info_plist"]
    assert plist["bundle_identifier"] == "org.refdiver.desktop"
    assert info["NSAppTransportSecurity"] == {"NSAllowsLocalNetworking": True}
    assert info["NSHighResolutionCapable"] is True and info["LSMinimumSystemVersion"]
    assert info["CFBundleShortVersionString"] == plist["version"] == "0.0.0"  # scratch tree


def test_icns_icon_is_committed() -> None:
    icns = Path(__file__).resolve().parent.parent / "packaging" / "refdiver.icns"
    if not icns.is_file():
        pytest.skip("icon files are not part of this tree")
    assert icns.read_bytes()[:4] == b"icns"


# -- moving files to the Trash -----------------------------------------------------------------


class _NSError:
    def localizedDescription(self) -> str:  # noqa: N802 - Cocoa's name
        return "permission denied"


def _fake_foundation(monkeypatch: pytest.MonkeyPatch, ok: bool) -> list[str]:
    trashed: list[str] = []

    class NSURL:
        @staticmethod
        def fileURLWithPath_(path: str) -> str:  # noqa: N802
            return f"file://{path}"

    class _Manager:
        def trashItemAtURL_resultingItemURL_error_(self, url: str, out: Any, err: Any) -> Any:  # noqa: N802
            trashed.append(url)
            return (True, "trash-url", None) if ok else (False, None, _NSError())

    class NSFileManager:
        @staticmethod
        def defaultManager() -> _Manager:  # noqa: N802
            return _Manager()

    module = types.ModuleType("Foundation")
    module.NSURL, module.NSFileManager = NSURL, NSFileManager  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "Foundation", module)
    return trashed


def test_trash_uses_the_file_manager(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    trashed = _fake_foundation(monkeypatch, ok=True)
    monkeypatch.setattr(recycle, "_recycle_macos_finder", lambda p: pytest.fail("Finder used"))
    recycle._recycle_macos(str(tmp_path / "a.pdf"))
    assert trashed == [f"file://{os.path.abspath(tmp_path / 'a.pdf')}"]


def test_trash_refusal_is_a_trash_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _fake_foundation(monkeypatch, ok=False)
    with pytest.raises(recycle.TrashError, match="permission denied"):
        recycle._recycle_macos(str(tmp_path / "a.pdf"))


def test_trash_without_pyobjc_asks_finder(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setitem(sys.modules, "Foundation", None)
    asked: list[str] = []
    monkeypatch.setattr(recycle, "_recycle_macos_finder", asked.append)
    recycle._recycle_macos("x.pdf")
    assert asked == ["x.pdf"]


@pytest.mark.skipif(sys.platform != "darwin" or os.environ.get("REFDIVER_REAL_TRASH_TEST") != "1",
                    reason="moves a file to the real Trash: macOS with REFDIVER_REAL_TRASH_TEST=1 only")
def test_real_trash_on_macos(tmp_path: Path) -> None:
    victim = tmp_path / "refdiver-trash-test.pdf"
    victim.write_bytes(b"%PDF-1.4\n")
    recycle._recycle_macos(str(victim))
    assert not victim.exists()


# -- scanning ---------------------------------------------------------------------------------


def test_a_file_gone_before_its_stat_is_skipped_not_an_error(tmp_path: Path) -> None:
    """Linux and macOS stat again after the listing; a file renamed meanwhile is just gone."""

    class GoneEntry:
        path = str(tmp_path / "gone.pdf")
        name = "gone.pdf"

        def stat(self, follow_symlinks: bool = True) -> Any:
            raise FileNotFoundError(2, "No such file or directory", self.path)

    result = scan.ScanResult()
    scan._record_file(None, tmp_path, GoneEntry(), "Papers/gone.pdf", 1,  # type: ignore[arg-type]
                      False, "now", result)
    assert result.errors == [] and result.added == []
