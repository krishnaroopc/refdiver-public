"""macOS helpers for the desktop app: native dialogs and the first-start setup.

Dialogs go through ``/usr/bin/osascript`` (part of every macOS), so they work
from any thread and before or after the window exists; pywebview's own
confirmation dialog needs the Cocoa run loop, shows only OK / Cancel and
ignores the title. Every text reaches the script as an ``argv`` item, never
spliced into the script, so quotes or backslashes in a message cannot change
what runs.

First start: a packaged macOS app is copied from a disk image, so there is no
installer to write ``config.local.toml`` (the Windows installer does that). On
the first start without a config the app writes the same two keys the Windows
installer writes: the home folder as ``onedrive_root`` and no watched folders
(they are added on the Watched folders page). It asks nothing.

Dock icon: a click on it shows the hidden window (``install_dock_reopen``).

Nothing here runs on Windows (the desktop module imports it everywhere).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import tomllib
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

OSASCRIPT = "/usr/bin/osascript"

# AppleScript user-cancel error; osascript exits 1 and prints it on stderr.
USER_CANCELED = "-128"

_ALERT = """on run argv
activate
display alert (item 1 of argv) message (item 2 of argv) as critical buttons {"OK"} default button "OK"
end run"""

_YES_NO = """on run argv
activate
set answer to display alert (item 1 of argv) message (item 2 of argv) as warning buttons {"No", "Yes"} default button "Yes"
return button returned of answer
end run"""

_CHOOSE_FOLDER = """on run argv
activate
set chosen to choose folder with prompt (item 1 of argv) default location (POSIX file (item 2 of argv))
return POSIX path of chosen
end run"""

Runner = Callable[[Sequence[str]], "subprocess.CompletedProcess[str]"]


class DialogError(RuntimeError):
    """osascript is missing or failed for a reason other than the user pressing Quit."""


def _run(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
    # No timeout: a dialog waits for the user.
    return subprocess.run(list(argv), capture_output=True, text=True, check=False)


def _script(script: str, args: Sequence[str], runner: Runner | None = None) -> str | None:
    """Run ``script`` with ``args`` as its ``argv``; its output, or None when the user cancelled."""
    try:
        done = (runner or _run)([OSASCRIPT, "-e", script, *args])
    except OSError as exc:
        raise DialogError(f"could not run {OSASCRIPT}: {exc}") from exc
    if done.returncode == 0:
        return done.stdout.rstrip("\n")
    if USER_CANCELED in done.stderr:
        return None
    raise DialogError(f"osascript failed ({done.returncode}): {done.stderr.strip()}")


def alert(title: str, text: str, runner: Runner | None = None) -> None:
    """A modal error alert with one OK button. Raises ``DialogError`` if it cannot be shown."""
    _script(_ALERT, [title, text], runner)


def ask_yes_no(title: str, text: str, runner: Runner | None = None) -> bool:
    """A Yes / No alert (Yes is the default button). Raises ``DialogError`` if it cannot be shown."""
    return _script(_YES_NO, [title, text], runner) == "Yes"


def choose_folder(prompt: str, start: Path, runner: Runner | None = None) -> str | None:
    """The Finder's folder window, starting in ``start``; the path, or None when cancelled."""
    chosen = _script(_CHOOSE_FOLDER, [prompt, str(start)], runner)
    if not chosen:
        return None
    return chosen.rstrip("/") or "/"  # AppleScript ends a folder's path with "/"


# -- first start ---------------------------------------------------------------------------


def _toml_string(text: str) -> str:
    # A JSON string is a valid TOML basic string (same escapes, \\uXXXX included).
    return json.dumps(text, ensure_ascii=False)


def config_text(onedrive_root: Path) -> str:
    """The first-start config: the same keys and values as the Windows installer writes."""
    text = f"onedrive_root = {_toml_string(str(onedrive_root))}\nwatched_folders = []\n"
    tomllib.loads(text)  # never write a file the loader would reject
    return text


def first_start(config_path: Path, home: Path | None = None) -> bool:
    """Write ``config_path`` if it does not exist; True if it was written.

    Asks nothing and never overwrites a file.
    """
    if config_path.exists():
        return False
    text = config_text(home if home is not None else Path.home())
    config_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(config_path, "x", encoding="utf-8") as handle:  # "x": never overwrite
            handle.write(text)
    except FileExistsError:
        return False
    return True


# -- Dock icon: reopen the window ------------------------------------------------------------
#
# Clicking the Dock icon of a running app sends it a "reopen" event, which AppKit hands to the
# application delegate's applicationShouldHandleReopen:hasVisibleWindows:. pywebview's Cocoa
# delegate has no such method, so a click did nothing while the window was hidden (closed to
# the menu bar). install_dock_reopen() swaps in a subclass of that delegate that adds it; the
# class must be in place before webview.start(), which creates the delegate.

_reopen_callback: Callable[[], None] | None = None
_reopen_delegate_class: Any = None


def handle_reopen(has_visible_windows: bool,
                  start: Callable[[Callable[[], None]], None] | None = None) -> bool:
    """The delegate's answer to a Dock click; False when this handled it.

    With a visible window AppKit's default (bring the app forward) is right. Otherwise the
    callback shows the window. It runs on a short thread: the click arrives on the main thread,
    and pywebview's show() waits for the window's ``shown`` event, which the main thread sets.
    """
    callback = _reopen_callback
    if has_visible_windows or callback is None:
        return True
    (start or _start_thread)(callback)
    return False


def _start_thread(callback: Callable[[], None]) -> None:
    def run() -> None:
        try:
            callback()
        except Exception as exc:  # a failed show must not take the app down
            print(f"refdiver: could not reopen the window: {exc}", file=sys.stderr)

    threading.Thread(target=run, name="refdiver-dock-reopen", daemon=True).start()


def install_dock_reopen(callback: Callable[[], None], browser_view: Any = None) -> None:
    """Make a Dock click show the window by calling ``callback``; macOS only, before webview.start().

    ``browser_view`` is pywebview's Cocoa ``BrowserView`` (passed only by tests). Raises if
    pywebview's Cocoa backend no longer looks as expected; the caller logs it and the app runs
    on without the handler.
    """
    global _reopen_callback, _reopen_delegate_class
    if browser_view is None:
        from webview.platforms.cocoa import BrowserView as browser_view
    base = browser_view.AppDelegate
    if getattr(browser_view, "_shared_app_delegate", None) is not None:
        raise RuntimeError("pywebview already created its application delegate")
    if _reopen_delegate_class is None or not issubclass(_reopen_delegate_class, base):
        _reopen_delegate_class = _make_reopen_delegate(base)
    _reopen_callback = callback
    browser_view.AppDelegate = _reopen_delegate_class


def _make_reopen_delegate(base: Any) -> Any:
    import objc

    class RefdiverAppDelegate(base):  # type: ignore[misc, valid-type]
        @objc.typedSelector(b"Z@:@Z")  # - (BOOL)applicationShouldHandleReopen:(NSApplication *)app hasVisibleWindows:(BOOL)flag
        def applicationShouldHandleReopen_hasVisibleWindows_(self, app: Any, flag: bool) -> bool:
            return handle_reopen(bool(flag))

    return RefdiverAppDelegate


def stream_goes_nowhere(stream: object) -> bool:
    """True when ``stream`` writes to ``/dev/null`` (a macOS app started from Finder or the Dock)."""
    try:
        fileno = stream.fileno()  # type: ignore[attr-defined]
        st, null = os.fstat(fileno), os.stat(os.devnull)
    except (AttributeError, OSError, ValueError):
        return False
    return (st.st_dev, st.st_ino) == (null.st_dev, null.st_ino)
