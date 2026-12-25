"""Send one file to the system Recycle Bin / Trash (nothing is ever deleted for good).

``send_to_trash(path, scratch_dir)`` is how duplicate removal gets rid of a
copy. No third-party package: Windows calls ``SHFileOperationW`` (with
``FOF_ALLOWUNDO``) through ctypes, macOS asks Finder, other systems use
``gio trash`` or ``trash-put`` when installed.

Long paths (Windows): the shell's recycle call refuses a path of
``MAX_PATH`` (260) characters or more. Such a file is first renamed
(``os.rename`` with a ``\\\\?\\`` path, which has no such limit and never
copies, so a cloud-only placeholder is not downloaded) to a short name: the
start of its own name plus a short hash, in the same folder if that folder is
short enough, otherwise directly in ``scratch_dir`` (the OneDrive root). Then
it is recycled; the Recycle Bin shows the shortened name. If recycling fails
the file gets its original name back.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

# The shell takes at most MAX_PATH - 1 characters (the NUL is the 260th).
SHELL_PATH_LIMIT = 259
_MIN_NAME = 16  # shortest shortened file name worth trying (hash + extension + a few chars)


class TrashError(OSError):
    """The file could not be sent to the Recycle Bin (it is left where it was)."""


def _extended(path: str) -> str:
    """``path`` as an extended-length (``\\\\?\\``) path; Windows only."""
    path = os.path.abspath(path)
    if path.startswith("\\\\?\\"):
        return path
    if path.startswith("\\\\"):
        return "\\\\?\\UNC\\" + path[2:]
    return "\\\\?\\" + path


def _utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def long_path(path: str | os.PathLike[str]) -> str:
    """``path`` usable for ``os`` calls even when it is longer than ``MAX_PATH``.

    Windows: an extended-length path if it is too long for the shell, else the
    path unchanged (so it still works on a system without long-path support
    for ordinary paths). Elsewhere the path itself.
    """
    text = os.fspath(path)
    if sys.platform == "win32" and _utf16_len(os.path.abspath(text)) > SHELL_PATH_LIMIT:
        return _extended(text)
    return text


def _short_name(name: str, room: int, digest: str) -> str | None:
    """``name`` cut to at most ``room`` characters (hash kept, extension kept), or None."""
    stem, ext = os.path.splitext(name)
    if len(ext) > 12:  # an absurd "extension": treat it as part of the stem
        stem, ext = name, ""
    tail = f"~{digest}{ext}"
    keep = room - len(tail)
    if keep < 1:
        return None
    return stem[:keep] + tail


def _shorten(path: str, scratch_dir: str | None) -> str:
    """Rename a too-long file to a short path (Windows) and return that path."""
    absolute = os.path.abspath(path)
    folder, name = os.path.split(absolute)
    digest = hashlib.sha1(absolute.encode("utf-16-le", "surrogatepass")).hexdigest()[:6]
    candidates = [folder]
    if scratch_dir:
        candidates.append(os.path.abspath(scratch_dir))
    for target_dir in candidates:
        room = SHELL_PATH_LIMIT - _utf16_len(target_dir) - 1  # the separator
        if room < _MIN_NAME:
            continue
        short = _short_name(name, room, digest)
        if short is None:
            continue
        target = os.path.join(target_dir, short)
        if os.path.lexists(_extended(target)):
            continue
        try:
            os.rename(_extended(absolute), _extended(target))
        except OSError:
            continue
        return target
    raise TrashError(
        f"path too long for the Recycle Bin and could not be shortened: {absolute}"
    )


def _recycle_windows(path: str) -> None:
    import ctypes
    from ctypes import wintypes

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _pack_ = 1 if ctypes.sizeof(ctypes.c_void_p) == 4 else 8
        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("wFunc", wintypes.UINT),
            ("pFrom", wintypes.LPCWSTR),
            ("pTo", wintypes.LPCWSTR),
            ("fFlags", ctypes.c_ushort),
            ("fAnyOperationsAborted", wintypes.BOOL),
            ("hNameMappings", ctypes.c_void_p),
            ("lpszProgressTitle", wintypes.LPCWSTR),
        ]

    FO_DELETE = 0x3
    FOF_SILENT = 0x4
    FOF_NOCONFIRMATION = 0x10
    FOF_ALLOWUNDO = 0x40
    FOF_NOERRORUI = 0x400

    op = SHFILEOPSTRUCTW()
    op.hwnd = None
    op.wFunc = FO_DELETE
    op.pFrom = os.path.abspath(path) + "\0"  # the list ends with a second NUL
    op.pTo = None
    op.fFlags = FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_NOERRORUI | FOF_SILENT
    code = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))  # type: ignore[attr-defined]
    if code != 0:
        raise TrashError(f"the Recycle Bin refused the file (shell error 0x{code:X})")
    if op.fAnyOperationsAborted:
        raise TrashError("moving the file to the Recycle Bin was cancelled")


def _recycle_macos(path: str) -> None:
    """Move to the Trash with ``NSFileManager`` (pyobjc, installed with pywebview on macOS).

    It needs no permission; asking Finder (the fallback when pyobjc is missing) is an
    Apple Event, which a packaged app may only send after the user allows it.
    """
    try:
        from Foundation import NSURL, NSFileManager  # type: ignore[import-not-found]
    except ImportError:
        _recycle_macos_finder(path)
        return
    url = NSURL.fileURLWithPath_(os.path.abspath(path))
    ok, _, error = NSFileManager.defaultManager().trashItemAtURL_resultingItemURL_error_(
        url, None, None)
    if not ok:
        reason = error.localizedDescription() if error is not None else "no reason given"
        raise TrashError(f"macOS could not move the file to the Trash: {reason}")


def _recycle_macos_finder(path: str) -> None:
    script = (
        'on run argv\n'
        'tell application "Finder" to delete (POSIX file (item 1 of argv) as alias)\n'
        'end run'
    )
    proc = subprocess.run(
        ["osascript", "-e", script, os.path.abspath(path)],
        capture_output=True, text=True, timeout=60,
    )
    if proc.returncode != 0:
        raise TrashError(f"Finder could not trash the file: {proc.stderr.strip()}")


def _recycle_unix(path: str) -> None:
    for argv in (["gio", "trash"], ["trash-put"]):
        if shutil.which(argv[0]):
            proc = subprocess.run(
                [*argv, "--", os.path.abspath(path)],
                capture_output=True, text=True, timeout=60,
            )
            if proc.returncode == 0:
                return
            raise TrashError(f"{argv[0]} could not trash the file: {proc.stderr.strip()}")
    raise TrashError("no trash command found (install gio or trash-cli)")


def _recycle(path: str) -> None:
    if sys.platform == "win32":
        _recycle_windows(path)
    elif sys.platform == "darwin":
        _recycle_macos(path)
    else:
        _recycle_unix(path)


def send_to_trash(path: str | os.PathLike[str], scratch_dir: str | os.PathLike[str] | None = None) -> None:
    """Move the file at ``path`` to the Recycle Bin / Trash.

    ``scratch_dir`` is a short folder on the same drive (the OneDrive root)
    where a file whose own folder is too long is renamed to first (Windows).
    Raises ``TrashError`` (an ``OSError``) if the file is missing or cannot be
    recycled; the file then keeps (or gets back) its path.
    """
    original = os.path.abspath(os.fspath(path))
    probe = _extended(original) if sys.platform == "win32" else original
    if not os.path.lexists(probe):
        raise TrashError(f"file not found: {original}")
    current = original
    renamed = False
    if sys.platform == "win32" and _utf16_len(original) > SHELL_PATH_LIMIT:
        current = _shorten(original, os.fspath(scratch_dir) if scratch_dir else None)
        renamed = True
    try:
        _recycle(current)
        gone = not os.path.lexists(_extended(current) if sys.platform == "win32" else current)
        if not gone:
            raise TrashError("the file is still in place after the Recycle Bin call")
    except BaseException:
        if renamed and os.path.lexists(_extended(current)):
            try:
                os.rename(_extended(current), _extended(original))
            except OSError:
                pass  # left under the short name; the caller reports the failure
        raise
