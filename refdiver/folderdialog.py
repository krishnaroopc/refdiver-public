"""The operating system's own "choose a folder" window (the Browse button of ``/watched``).

``pick_folder(start)`` opens the window on the computer the server runs on, waits
for the user and returns the chosen absolute path, or None when it was cancelled.
The server only listens on the loopback address, so that is the user's own screen.
It works the same from the desktop app and from the browser version, and from any
thread (it needs no GUI library):

- Windows: the Explorer folder dialog (COM ``IFileOpenDialog`` through ``ctypes``).
- macOS: ``choose folder`` through ``osascript`` (``macos.choose_folder``).
- elsewhere: ``zenity`` or ``kdialog``, whichever is installed.

``PickerUnavailable`` means no window could be shown (for example Linux without either
program); the page then falls back to its own folder list.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from refdiver import macos

TITLE = "Choose a folder to watch"

FolderPicker = Callable[[Path], "str | None"]
"""Shows a folder window that starts in the given folder; the choice, or None if cancelled."""


class PickerUnavailable(RuntimeError):
    """No folder window could be shown on this system."""


def pick_folder(start: Path) -> str | None:
    """Show the folder window starting in ``start``; the chosen path, or None if cancelled.

    Raises ``PickerUnavailable`` when no window can be shown.
    """
    if sys.platform == "win32":
        return _on_own_thread(lambda: _pick_windows(start))
    if sys.platform == "darwin":
        try:
            return macos.choose_folder(TITLE, start)
        except macos.DialogError as exc:
            raise PickerUnavailable(str(exc)) from exc
    return _pick_linux(start)


# -- Linux -----------------------------------------------------------------------------------


def _pick_linux(start: Path) -> str | None:
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        raise PickerUnavailable("no graphical session")
    commands = [
        ["zenity", "--file-selection", "--directory", f"--title={TITLE}",
         f"--filename={start}/"],
        ["kdialog", "--title", TITLE, "--getexistingdirectory", str(start)],
    ]
    for command in commands:
        if shutil.which(command[0]) is None:
            continue
        try:
            # No timeout: the window waits for the user.
            done = subprocess.run(command, capture_output=True, text=True, check=False,
                                  env=_system_env())
        except OSError:
            continue
        if done.returncode == 0:
            return done.stdout.rstrip("\n") or None
        if done.returncode == 1:  # both programs: cancelled
            return None
    raise PickerUnavailable("zenity or kdialog is needed to show a folder window")


def _system_env() -> dict[str, str]:
    """The environment without the library path a PyInstaller build sets for itself."""
    env = dict(os.environ)
    if getattr(sys, "frozen", False):
        original = env.pop("LD_LIBRARY_PATH_ORIG", None)
        env.pop("LD_LIBRARY_PATH", None)
        if original is not None:
            env["LD_LIBRARY_PATH"] = original
    return env


# -- Windows ---------------------------------------------------------------------------------


def _on_own_thread(show: Callable[[], str | None]) -> str | None:
    """Run ``show`` on a fresh thread: the dialog needs a thread with its own COM apartment."""
    result: list[str | None] = []
    error: list[BaseException] = []

    def run() -> None:
        try:
            result.append(show())
        except BaseException as exc:  # handed to the caller below
            error.append(exc)

    thread = threading.Thread(target=run, name="refdiver-folder-dialog", daemon=True)
    thread.start()
    thread.join()
    if error:
        raise PickerUnavailable(f"the folder window failed: {error[0]}") from error[0]
    return result[0]


_CLSID_FILE_OPEN_DIALOG = "{DC1C5A9C-E88A-4DDE-A5A1-60F82A20AEF7}"
_IID_FILE_OPEN_DIALOG = "{D57C7288-D4AD-4768-BE02-9D969532D960}"
_IID_SHELL_ITEM = "{43826D1E-E718-42EE-BC55-A1E261C37BFE}"
_CANCELLED = 0x800704C7  # HRESULT_FROM_WIN32(ERROR_CANCELLED)
_FOS_NOCHANGEDIR, _FOS_PICKFOLDERS, _FOS_FORCEFILESYSTEM = 0x8, 0x20, 0x40
_SIGDN_FILESYSPATH = 0x80058000


def _pick_windows(start: Path) -> str | None:
    import ctypes
    from ctypes import byref, c_int, c_long, c_void_p, c_wchar_p, wintypes

    # Private library objects: the argument types set here must not leak into ctypes.windll.
    ole32 = ctypes.WinDLL("ole32")  # type: ignore[attr-defined]
    shell32 = ctypes.WinDLL("shell32")  # type: ignore[attr-defined]
    user32 = ctypes.WinDLL("user32")  # type: ignore[attr-defined]
    ole32.CoInitializeEx.argtypes = [c_void_p, wintypes.DWORD]
    ole32.CLSIDFromString.argtypes = [c_wchar_p, c_void_p]
    ole32.CoCreateInstance.argtypes = [
        c_void_p, c_void_p, wintypes.DWORD, c_void_p, c_void_p]
    ole32.CoTaskMemFree.argtypes = [c_void_p]
    ole32.CoTaskMemFree.restype = None
    shell32.SHCreateItemFromParsingName.argtypes = [c_wchar_p, c_void_p, c_void_p, c_void_p]

    def check(hresult: int) -> None:
        if hresult < 0:
            raise OSError(f"HRESULT 0x{hresult & 0xFFFFFFFF:08X}")

    def guid(text: str) -> Any:
        value = (ctypes.c_byte * 16)()
        check(ole32.CLSIDFromString(text, byref(value)))
        return value

    def call(obj: Any, index: int, *args: Any, types: tuple[Any, ...] = ()) -> int:
        """Method number ``index`` of a COM object's interface; its HRESULT."""
        prototype = ctypes.WINFUNCTYPE(c_long, *types)  # type: ignore[attr-defined]
        return prototype(index, "method")(obj, *args)

    def release(obj: Any) -> None:
        if obj:
            call(obj, 2)  # IUnknown::Release

    try:  # sharp text on scaled screens; python.exe itself is not DPI aware
        user32.SetThreadDpiAwarenessContext.argtypes = [c_void_p]
        user32.SetThreadDpiAwarenessContext.restype = c_void_p
        user32.SetThreadDpiAwarenessContext(c_void_p(-4))
    except AttributeError:  # before Windows 10 1607
        pass
    check(ole32.CoInitializeEx(None, 0x2 | 0x4))  # apartment threaded, no OLE1
    dialog, folder, item = c_void_p(), c_void_p(), c_void_p()
    owner, own_window = _dialog_owner(user32)
    try:
        check(ole32.CoCreateInstance(guid(_CLSID_FILE_OPEN_DIALOG), None, 1,
                                     guid(_IID_FILE_OPEN_DIALOG), byref(dialog)))
        options = wintypes.DWORD()
        check(call(dialog, 10, byref(options), types=(c_void_p,)))  # GetOptions
        check(call(dialog, 9, options.value | _FOS_PICKFOLDERS | _FOS_FORCEFILESYSTEM
                   | _FOS_NOCHANGEDIR, types=(wintypes.DWORD,)))  # SetOptions
        check(call(dialog, 17, TITLE, types=(c_wchar_p,)))  # SetTitle
        if shell32.SHCreateItemFromParsingName(
                str(start), None, guid(_IID_SHELL_ITEM), byref(folder)) >= 0:
            call(dialog, 12, folder, types=(c_void_p,))  # SetFolder; not essential
        shown = call(dialog, 3, owner, types=(wintypes.HWND,))  # Show: blocks
        if shown & 0xFFFFFFFF == _CANCELLED:
            return None
        check(shown)
        check(call(dialog, 20, byref(item), types=(c_void_p,)))  # GetResult
        name = c_void_p()
        check(call(item, 5, c_int(_SIGDN_FILESYSPATH - 0x1_0000_0000), byref(name),
                   types=(c_int, c_void_p)))  # IShellItem::GetDisplayName
        try:
            return ctypes.wstring_at(name.value)
        finally:
            ole32.CoTaskMemFree(name)
    finally:
        for obj in (item, folder, dialog):
            release(obj)
        if own_window:
            user32.DestroyWindow(owner)
        ole32.CoUninitialize()


def _dialog_owner(user32: Any) -> tuple[int | None, bool]:
    """The window the dialog belongs to, and whether it was made here.

    The refdiver window itself when it is in front (desktop app). For the browser
    version, an invisible always-on-top window, so the dialog opens in front of the
    browser and not behind it. The browser's own window is never used: another
    program's window would stay disabled if this process ended meanwhile.
    """
    from ctypes import byref, c_void_p, c_wchar_p, wintypes

    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, c_void_p]
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD, c_wchar_p, c_wchar_p, wintypes.DWORD, *([wintypes.INT] * 4),
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, c_void_p]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.DestroyWindow.argtypes = [wintypes.HWND]

    front = user32.GetForegroundWindow()
    if front:
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(front, byref(pid))
        if pid.value == os.getpid():
            return front, False
    x, y = user32.GetSystemMetrics(0) // 2, user32.GetSystemMetrics(1) // 2
    # WS_EX_TOPMOST | WS_EX_TOOLWINDOW (no taskbar button), WS_POPUP
    made = user32.CreateWindowExW(0x8 | 0x80, "Static", TITLE, 0x80000000, x, y, 0, 0,
                                  None, None, None, None)
    if made:
        user32.SetForegroundWindow(made)
    return made, bool(made)
