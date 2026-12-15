"""Web routes that open an item's PDF, or its folder, with the OS default handler.

``POST /open`` takes only an item id (form field ``item_id``). The file comes
from the database (``files.rel_path`` joined to ``onedrive_root``), never from
the request, and its resolved path must lie inside the root, end in ``.pdf``
(``os.startfile`` would run an ``.exe``/``.bat``/``.lnk``) and be a regular
file. Cloud-only files are opened like any other: OneDrive downloads them;
nothing here reads file contents or changes the
database. The route is protected by ``csrf.OriginCheckMiddleware`` (set up in
``web.create_app``) and answers with a small escaped ``<span>`` fragment.

``POST /open-folder`` opens the file's parent directory (Explorer)
the same way: item id only, the folder is the stored rel_path's parent,
resolved, and must be the root or lie inside it and be a directory. The file
itself is not read or stat'ed, so cloud-only placeholders are not hydrated.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

from fastapi import APIRouter, Form
from fastapi.responses import HTMLResponse
from markupsafe import escape

from refdiver import db

MAX_ID = 2**63 - 1

FileOpener = Callable[[str], None]
"""Opens the given absolute path (the real one is ``startfile_opener``)."""


def startfile_opener(path: str) -> None:
    """Open ``path`` with the platform's default handler.

    Windows: ``os.startfile``. macOS: ``open <path>``. Other platforms:
    ``xdg-open <path>``. The command is started with an argument list (no
    shell), its output is discarded and it is never waited for. A missing
    command raises ``OSError`` (the routes turn that into their normal 502
    message). ``path`` is always an absolute resolved path from the routes.
    """
    if sys.platform == "win32":
        starter = getattr(os, "startfile", None)
        if starter is None:
            raise OSError("Opening files is only supported on Windows.")
        starter(path)
        return
    command = "open" if sys.platform == "darwin" else "xdg-open"
    if path.startswith("-"):  # never let a path be read as an option
        path = os.path.join(".", path)
    try:
        subprocess.Popen(
            [command, path],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except FileNotFoundError:
        raise OSError(f"Cannot open files: '{command}' was not found on this system.") from None


def _inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def make_router(
    db_path: str | Path,
    onedrive_root: str | Path | None,
    file_opener: FileOpener | None = None,
    folder_opener: FileOpener | None = None,
) -> APIRouter:
    """Router: ``POST /open`` and ``POST /open-folder`` (form field ``item_id``).

    Without ``onedrive_root`` both routes answer 503. ``file_opener`` and
    ``folder_opener`` replace ``os.startfile`` (tests); ``os.startfile`` on a
    directory opens it in Explorer. Both routes act on the item's first file
    (lowest file id) only; no path ever comes from the request.
    """
    router = APIRouter()
    opener = file_opener or startfile_opener
    dir_opener = folder_opener or startfile_opener

    def reply(text: str, status: int) -> HTMLResponse:
        return HTMLResponse(f"<span>{escape(text)}</span>", status_code=status)

    def first_file(item_id: str) -> tuple[str, int] | HTMLResponse:
        """``(rel_path, number_of_files)`` of the item's first file, or an error reply."""
        if onedrive_root is None:
            return reply("Opening files needs the OneDrive root from the config.", 503)
        try:
            iid = int(item_id)
        except ValueError:
            iid = 0
        if not 0 < iid <= MAX_ID:  # SQLite integers are 64-bit; ids start at 1
            return reply("Missing or invalid item id.", 400)

        conn = db.connect(db_path)
        try:
            rows = conn.execute(
                "SELECT rel_path FROM files WHERE item_id = ? ORDER BY id", (iid,)
            ).fetchall()
        finally:
            conn.close()
        if not rows:
            return reply("This item has no file recorded.", 404)
        return rows[0]["rel_path"], len(rows)

    @router.post("/open", response_class=HTMLResponse)
    def open_file(item_id: str = Form("")):
        """Open the item's first file (lowest file id); returns a status fragment."""
        found = first_file(item_id)
        if isinstance(found, HTMLResponse):
            return found
        rel, count = found
        try:
            root = Path(onedrive_root).resolve()
            # resolve() follows symlinks/junctions, so a link or a stored
            # ".." that leaves the root is caught by the containment check.
            path = db.from_rel_path(rel, root).resolve()
        except (OSError, ValueError, RuntimeError):
            return reply("The stored file path is not valid.", 403)
        if not _inside(path, root) or path == root:
            return reply("Refused: the file is outside the OneDrive folder.", 403)
        # os.startfile runs programs (.exe, .bat, .lnk, .url ...), so only the
        # resolved file's own suffix counts (a link named .pdf is judged by its target).
        if path.suffix.lower() != ".pdf":
            return reply("Refused: Only PDF files are opened from here.", 403)
        try:
            is_file = path.is_file()
        except OSError:
            is_file = False
        if not is_file:
            return reply(f"File not found: {rel}", 404)

        try:
            opener(str(path))
        except Exception as exc:  # the OS or the default app may refuse for any reason
            return reply(f"Could not open {path.name}: {exc}", 502)
        extra = f" (first of {count} files)" if count > 1 else ""
        return reply(f"Opening {path.name}{extra}", 200)

    @router.post("/open-folder", response_class=HTMLResponse)
    def open_folder(item_id: str = Form("")):
        """Open the folder holding the item's first file in Explorer; returns a status fragment."""
        found = first_file(item_id)
        if isinstance(found, HTMLResponse):
            return found
        rel, count = found
        try:
            root = Path(onedrive_root).resolve()
            # The folder is the file's parent, resolved on its own: the file itself
            # (possibly a cloud-only placeholder) is never touched. A link or a
            # stored ".." that leaves the root is caught by the containment check.
            folder = db.from_rel_path(rel, root).parent.resolve()
        except (OSError, ValueError, RuntimeError):
            return reply("The stored file path is not valid.", 403)
        if folder != root and not _inside(folder, root):
            return reply("Refused: the folder is outside the OneDrive folder.", 403)
        try:
            exists = folder.exists()
            is_dir = folder.is_dir()
        except OSError:
            exists = is_dir = False
        if not exists:
            return reply(f"Folder not found: {folder.name or '(root)'}", 404)
        if not is_dir:
            return reply("Refused: the stored folder is not a directory.", 403)

        name = folder.name if folder != root else "(root)"
        try:
            dir_opener(str(folder))
        except Exception as exc:  # the OS may refuse for any reason
            return reply(f"Could not open folder {name}: {exc}", 502)
        extra = f" (of the first of {count} files)" if count > 1 else ""
        return reply(f"Opening folder {name}{extra}", 200)

    return router
