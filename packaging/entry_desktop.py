"""PyInstaller entry point for the packaged app (``refdiver.exe``).

The frozen exe has no ``-m`` switch, and ``python -m refdiver`` with no
arguments starts the browser server, so this script makes the desktop app the
default: with no sub-command (no arguments, or only options such as
``--no-window`` / ``--data-dir PATH``) it runs ``refdiver desktop <options>``.
A first argument that does not start with ``-`` is a sub-command and is passed
through untouched (``refdiver-console.exe ocr --config PATH`` and so on).
Application code is not changed; this file only chooses the arguments.
"""

from __future__ import annotations

import multiprocessing
import sys


def _arguments(argv: list[str]) -> list[str]:
    """``argv`` (without the program name) with ``desktop`` added when no sub-command is given.

    On macOS, Finder may pass a process serial number (``-psn_0_12345``) to an app
    it starts; that is not an option of refdiver and is dropped.
    """
    if sys.platform == "darwin":
        argv = [arg for arg in argv if not arg.startswith("-psn_")]
    if argv and not argv[0].startswith("-"):
        return argv
    return ["desktop", *argv]


if __name__ == "__main__":
    multiprocessing.freeze_support()
    from refdiver.__main__ import main

    sys.exit(main(_arguments(sys.argv[1:])))
