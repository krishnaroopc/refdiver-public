"""The ``/watched`` page: add and remove watched folders, run and show scans.

Routes (every POST is behind ``csrf.OriginCheckMiddleware``, set up in
``web.create_app``; answers are small HTML fragments for htmx):

- ``GET  /watched``               the page (list read from the config file on every request)
- ``POST /watched/pick``          the Browse button: open the system's folder window
                                  (``folderdialog``) and put the choice in the folder box;
                                  nothing is added yet
- ``GET  /watched/browse?path=``  sub-DIRECTORIES of a folder inside the root (OneDrive
                                  folders first; profile noise hidden unless ``&hidden=1``);
                                  shown only where no folder window is available
- ``POST /watched/add``           validate (``watchcfg``), save, start a background scan
- ``POST /watched/remove-preview`` what removing a CURRENT list entry would delete
- ``POST /watched/remove``        confirm: config entry first, then the DB removal
- ``GET  /watched/scan``          scan status (polls itself every 2 s while running)
- ``POST /watched/scan``          retry a scan of a CURRENT list entry

No folder from a request reaches the file system unchecked: ``remove`` /
``remove-preview`` / ``scan`` accept only a string equal to an entry that is in
the config file right now; ``add`` and ``pick`` go through ``watchcfg.validate_new_folder``
(root containment, ``..``, junctions, nesting); ``browse`` normalises the path
with ``watchcfg.normalize_folder``, resolves it and refuses anything outside the
root. Error messages come from the modules (written to be safe) or are fixed
texts here; config problems are shown generically and logged.

Order of a removal (the one destructive action): refusals first (nothing
changes), then the watch-list entry is removed from the config file
(``watchcfg.remove_folder``, which keeps ``config.local.toml.bak``), then
``folderremove.apply_remove`` (DB backup + one transaction). If the DB step
fails, the entry is put back with ``watchcfg.add_folder`` and the page says
so. All mutating requests (add, remove, retry) run under one lock together with
the "is a scan running" check, so two clicks cannot interleave.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, Response
from fastapi.templating import Jinja2Templates

from refdiver import db, folderdialog, folderremove, watchcfg
from refdiver.scanjob import ScanManager

logger = logging.getLogger(__name__)

PACKAGE_DIR = Path(__file__).resolve().parent
CONFIRM_WORD = "REMOVE"
MAX_BROWSE_ENTRIES = 500
# Folders of a user profile nobody watches. Hidden by default in the browser, and only
# directly under the root (a "Templates" folder deeper down is a normal folder); a name starting
# with "." is hidden at every level. Typing a path still works: this is about listing only.
NOISE_AT_ROOT = frozenset(
    n.casefold() for n in (
        "AppData", "Application Data", "Local Settings", "NetHood", "PrintHood", "Recent",
        "SendTo", "Start Menu", "Templates", "Cookies",
    )
)

CONFIG_GENERIC = (
    "The config file could not be read or changed (the reason is in the server log). "
    "Nothing was changed."
)
NOT_CONFIGURED = (
    "Editing the watch list needs the config file and the OneDrive root; this server was "
    "started without them."
)
NOT_IN_LIST = "That folder is not in the watch list (the list may have changed; reload the page)."
SCAN_RUNNING = (
    "A scan is running. Adding and removing folders is unavailable until it finishes."
)
PICKER_OPEN = "The folder window is already open (it may be behind another window)."
DB_FAILED = "The library database could not be changed ({kind}). The library was not changed."


@dataclass
class _Ctx:
    """What the routes share: paths, the scan manager and the mutation lock."""

    db_path: str | Path
    root: Path | None
    config_path: Path | None
    scan: ScanManager | None
    lock: threading.Lock

    @property
    def configured(self) -> bool:
        return self.root is not None and self.config_path is not None


def _join(root: Path, stored: str) -> Path:
    return root.joinpath(*[p for p in stored.split("/") if p and p != "."])


def _inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _is_noise(name: str, parent_is_root: bool) -> bool:
    """A folder the browser hides by default: dot-folders anywhere, profile clutter at the root."""
    return name.startswith(".") or (parent_is_root and name.casefold() in NOISE_AT_ROOT)


def _parts_of(stored: str) -> list[str]:
    """Case-folded segments of a stored folder (``"."`` and empty give no segments)."""
    return [p.casefold() for p in stored.replace("\\", "/").split("/") if p and p != "."]


def make_router(
    db_path: str | Path,
    onedrive_root: str | Path | None,
    config_path: str | Path | None,
    scan_manager: ScanManager | None,
    folder_picker: folderdialog.FolderPicker | None = None,
) -> APIRouter:
    """Router for ``/watched``. Without the root or the config path every route answers 503.

    ``folder_picker`` replaces the system's folder window (tests).
    """
    router = APIRouter()
    picker = folder_picker or folderdialog.pick_folder
    picker_open = threading.Lock()  # one folder window at a time
    templates = Jinja2Templates(directory=str(PACKAGE_DIR / "templates"))
    templates.env.autoescape = True
    ctx = _Ctx(
        db_path=db_path,
        root=Path(onedrive_root) if onedrive_root is not None else None,
        config_path=Path(config_path) if config_path is not None else None,
        scan=scan_manager,
        lock=threading.Lock(),
    )

    def render(request: Request, name: str, status: int = 200, **extra: Any) -> HTMLResponse:
        return templates.TemplateResponse(request, name, extra, status_code=status)

    # -- shared context ------------------------------------------------------

    def read_list() -> tuple[list[str], str | None]:
        """The watch list from the config file (every time) and an error text, if any."""
        assert ctx.config_path is not None
        try:
            return watchcfg.read_watch_list(ctx.config_path), None
        except watchcfg.WatchConfigError as exc:
            logger.warning("watched: could not read the config: %s", exc)
            return [], CONFIG_GENERIC

    def entry_rows(entries: list[str]) -> list[dict[str, Any]]:
        """Each entry with its tooltip path and the files / items recorded under it."""
        assert ctx.root is not None
        rows: list[dict[str, Any]] = []
        conn: sqlite3.Connection | None = None
        try:
            conn = db.connect(ctx.db_path)
            for stored in entries:
                row: dict[str, Any] = {
                    "stored": stored,
                    "tooltip": str(_join(ctx.root, stored)),
                    "files": None,
                    "items": None,
                }
                try:
                    row["files"], row["items"] = folderremove.count_under(conn, stored)
                except (ValueError, TypeError):
                    pass  # an entry the library cannot interpret: shown without counts
                rows.append(row)
        except sqlite3.Error:
            logger.exception("watched: could not count files under the watched folders")
            rows = [
                {"stored": s, "tooltip": str(_join(ctx.root, s)), "files": None, "items": None}
                for s in entries
            ]
        finally:
            if conn is not None:
                conn.close()
        return rows

    def list_ctx(message: str | None = None, error: str | None = None) -> dict[str, Any]:
        entries, list_error = read_list()
        return {
            "entries": entry_rows(entries),
            "list_error": list_error,
            "list_message": message,
            "list_problem": error,
            "whole_library_watched": any(e.strip() in (".", "") for e in entries),
            "scan_running": bool(ctx.scan and ctx.scan.is_running()),
        }

    def scan_ctx(error: str | None = None, message: str | None = None) -> dict[str, Any]:
        status = ctx.scan.status() if ctx.scan is not None else None
        current: list[str] = []
        if status is not None and status["state"] == "failed" and ctx.configured:
            listed, _ = read_list()
            current = [f for f in status["folders"] if f in listed]
        return {
            "scan": status, "scan_error": error, "scan_message": message,
            "retry_folders": current, "scan_available": ctx.scan is not None,
        }

    def unconfigured(request: Request, name: str) -> HTMLResponse:
        """503 for a fragment or the page when the config path or root is missing."""
        return render(request, name, 503, error=NOT_CONFIGURED, list_problem=NOT_CONFIGURED,
                      scan_error=NOT_CONFIGURED, entries=[], preview=None, result=None,
                      unavailable=True)

    def list_response(request: Request, status: int, *, message: str | None = None,
                      error: str | None = None, oob_scan: bool = False) -> HTMLResponse:
        extra = scan_ctx() if oob_scan else {}
        return render(request, "_watched_list.html", status, oob_scan=oob_scan, oob=True,
                      **list_ctx(message, error), **extra)

    def scan_response(request: Request, status: int, *, error: str | None = None,
                      message: str | None = None, oob_list: bool = False) -> HTMLResponse:
        extra = list_ctx() if oob_list else {}
        return render(request, "_watched_scan.html", status, oob=False, oob_list=oob_list,
                      **scan_ctx(error, message), **extra)

    def preview_response(
        request: Request, status: int, *, folder: str | None = None,
        preview: folderremove.RemovePreview | None = None, error: str | None = None,
        result: folderremove.RemoveResult | None = None, notes: list[str] | None = None,
        oob_list: bool = False, covered_by: list[str] | None = None,
    ) -> HTMLResponse:
        extra = list_ctx() if oob_list else {}
        if covered_by is None and preview is not None and result is None:
            # every preview shown (also the 409 / 400 re-previews of /watched/remove) warns
            covered_by = covering(preview.folder)
        return render(
            request, "_watched_preview.html", status, folder=folder, preview=preview,
            error=error, result=result, notes=notes or [], oob_list=oob_list,
            confirm_word=CONFIRM_WORD, covered_by=covered_by or [],
            config_backup=(watchcfg.backup_path(ctx.config_path).name if ctx.config_path else ""),
            **extra,
        )

    def covering(folder: str) -> list[str]:
        """The other watch-list entries that still cover ``folder``; [] if unreadable."""
        current, list_error = read_list()
        if list_error is not None or ctx.root is None:
            return []
        return watchcfg.covering_entries(ctx.root, folder, current)

    def fresh_preview(folder: str) -> folderremove.RemovePreview | None:
        conn: sqlite3.Connection | None = None
        try:
            conn = db.connect(ctx.db_path)
            return folderremove.preview_remove(conn, folder)
        except (ValueError, sqlite3.Error):
            return None
        finally:
            if conn is not None:
                conn.close()

    # -- page ----------------------------------------------------------------

    @router.get("/watched", response_class=HTMLResponse)
    def watched_page(request: Request):
        if not ctx.configured:
            return unconfigured(request, "watched.html")
        return render(
            request, "watched.html", 200, preview=None, result=None, oob_list=False,
            oob=False, **list_ctx(), **scan_ctx(),
        )

    @router.post("/watched/pick", response_class=HTMLResponse)
    def pick(request: Request, folder: str = Form("")):
        """Open the folder window and wait for it. ``folder`` is the text now in the box."""

        def field(status: int, value: str, error: str | None = None) -> HTMLResponse:
            return render(request, "_watched_field.html", status, field_value=value,
                          field_error=error, field_focus=error is None)

        if not ctx.configured:
            return field(503, folder, NOT_CONFIGURED)
        assert ctx.root is not None
        if not picker_open.acquire(blocking=False):
            return field(409, folder, PICKER_OPEN)
        try:
            chosen = picker(ctx.root)
        except folderdialog.PickerUnavailable as exc:
            logger.warning("watched: no folder window, showing the folder list: %s", exc)
            response = browse(request)
            response.headers["HX-Retarget"] = "#watched-browse"
            return response
        finally:
            picker_open.release()
        if chosen is None:
            return Response(status_code=204)  # cancelled: htmx leaves the page as it is
        current, list_error = read_list()
        if list_error is not None:
            return field(500, folder, list_error)
        stored, problem = watchcfg.validate_new_folder(ctx.root, chosen, current)
        if stored is None:
            return field(400, folder, f"{chosen}: {problem}")
        return field(200, stored)

    @router.get("/watched/browse", response_class=HTMLResponse)
    def browse(request: Request, path: str = ".", hidden: str = ""):
        if not ctx.configured:
            return render(request, "_watched_browse.html", 503, error=NOT_CONFIGURED, path=None,
                          dirs=[], parent=None, truncated=False)
        assert ctx.root is not None

        def refuse(text: str, status: int = 400) -> HTMLResponse:
            return render(request, "_watched_browse.html", status, error=text, path=None,
                          dirs=[], parent=None, truncated=False)

        try:
            stored = watchcfg.normalize_folder(ctx.root, path.strip() or ".")
        except ValueError as exc:
            return refuse(str(exc))
        try:
            real_root = ctx.root.resolve()
            target = _join(ctx.root, stored)
            real = target.resolve()
        except (OSError, RuntimeError):
            return refuse("The folder could not be resolved.")
        if not _inside(real, real_root):
            return refuse("The folder resolves to a place outside the OneDrive root.")
        try:
            if not target.exists():
                return refuse("The folder does not exist.", 404)
            if not target.is_dir():
                return refuse("That path is a file, not a folder.")
        except OSError:
            return refuse("The folder could not be checked.")

        show_hidden = hidden.strip() == "1"
        # OneDrive folders first; so is any folder that is (or leads to) a watched entry.
        watched_paths = [_parts_of(e) for e in read_list()[0]]
        dirs: list[dict[str, Any]] = []
        hidden_count = 0
        truncated = False
        try:
            with os.scandir(target) as it:
                for entry in it:
                    try:
                        if not entry.is_dir():
                            continue
                        if not _inside(Path(entry.path).resolve(), real_root):
                            continue  # a junction or link that leaves the root
                    except (OSError, RuntimeError):
                        continue
                    if not show_hidden and _is_noise(entry.name, stored == "."):
                        hidden_count += 1
                        continue
                    child = entry.name if stored == "." else f"{stored}/{entry.name}"
                    first = entry.name.casefold().startswith("onedrive") or any(
                        w[:len(_parts_of(child))] == _parts_of(child) for w in watched_paths)
                    dirs.append({"name": entry.name, "path": child, "first": first})
        except OSError:
            return refuse("The folder could not be listed.")
        dirs.sort(key=lambda d: (not d["first"], d["name"].casefold(), d["name"]))
        if len(dirs) > MAX_BROWSE_ENTRIES:
            dirs, truncated = dirs[:MAX_BROWSE_ENTRIES], True
        parent = None
        if stored != ".":
            parent = stored.rsplit("/", 1)[0] if "/" in stored else "."
        return render(request, "_watched_browse.html", 200, error=None, path=stored, dirs=dirs,
                      parent=parent, truncated=truncated, show_hidden=show_hidden,
                      hidden_count=hidden_count)

    # -- add -----------------------------------------------------------------

    @router.post("/watched/add", response_class=HTMLResponse)
    def add(request: Request, folder: str = Form("")):
        if not ctx.configured:
            return unconfigured(request, "_watched_list.html")
        assert ctx.root is not None and ctx.config_path is not None
        with ctx.lock:
            current, list_error = read_list()
            if list_error is not None:
                return list_response(request, 500, error=list_error)
            _, problem = watchcfg.validate_new_folder(ctx.root, folder, current)
            if problem is not None:
                return list_response(request, 400, error=problem)
            if ctx.scan is None:
                return list_response(
                    request, 503, error="Scanning is not available on this server. "
                    "Nothing was changed.")
            if ctx.scan.is_running():
                return list_response(request, 409, error=SCAN_RUNNING, oob_scan=True)
            try:
                stored = watchcfg.add_folder(ctx.config_path, ctx.root, folder)
            except watchcfg.FolderRefusedError as exc:
                return list_response(request, 400, error=str(exc))
            except watchcfg.WatchConfigError as exc:
                logger.warning("watched: add failed: %s", exc)
                return list_response(request, 500, error=CONFIG_GENERIC)
            try:
                started = ctx.scan.start([stored])
            except Exception:
                logger.exception("watched: could not start the scan")
                return list_response(
                    request, 500, oob_scan=True,
                    error=f'"{stored}" was added to the watch list, but the scan could not be '
                          "started. Use Retry scan below, or restart the server.")
            if started != "started":
                return list_response(
                    request, 409, oob_scan=True,
                    error=f'"{stored}" was added to the watch list, but another scan is '
                          "running, so it was not scanned yet. Retry the scan when it finishes.")
            return list_response(
                request, 200, oob_scan=True,
                message=f'Added "{stored}" to the watch list and started scanning it. '
                        "A running `watch` process must be restarted to pick this up.")

    # -- remove --------------------------------------------------------------

    def in_list(folder: str) -> tuple[bool, str | None]:
        current, list_error = read_list()
        return (list_error is None and folder in current), list_error

    @router.post("/watched/remove-preview", response_class=HTMLResponse)
    def remove_preview(request: Request, folder: str = Form("")):
        if not ctx.configured:
            return unconfigured(request, "_watched_preview.html")
        listed, list_error = in_list(folder)
        if list_error is not None:
            return preview_response(request, 500, error=list_error)
        if not listed:
            return preview_response(request, 400, error=NOT_IN_LIST)
        conn: sqlite3.Connection | None = None
        try:
            conn = db.connect(ctx.db_path)
            preview = folderremove.preview_remove(conn, folder)
        except ValueError:
            return preview_response(request, 400, error="That watch-list entry is not a valid "
                                    "folder path, so it cannot be previewed.")
        except sqlite3.Error:
            logger.exception("watched: preview failed")
            return preview_response(request, 500, error=DB_FAILED.format(kind="database error"))
        finally:
            if conn is not None:
                conn.close()
        return preview_response(request, 200, folder=folder, preview=preview)

    @router.post("/watched/remove", response_class=HTMLResponse)
    def remove(request: Request, folder: str = Form(""), token: str = Form(""),
               confirm: str = Form("")):
        if not ctx.configured:
            return unconfigured(request, "_watched_preview.html")
        assert ctx.root is not None and ctx.config_path is not None
        with ctx.lock:
            listed, list_error = in_list(folder)
            if list_error is not None:
                return preview_response(request, 500, error=list_error)
            if not listed:
                return preview_response(request, 400, error=NOT_IN_LIST, oob_list=True)
            if ctx.scan is not None and ctx.scan.is_running():
                return preview_response(
                    request, 409, error=SCAN_RUNNING, folder=folder,
                    preview=fresh_preview(folder))
            preview = fresh_preview(folder)
            if preview is None:
                return preview_response(
                    request, 400, error="That watch-list entry cannot be previewed, so it was "
                    "not removed.")
            if preview.blocked is not None:
                return preview_response(request, 409, folder=folder, preview=preview,
                                        error="The folder was not removed.")
            if token != preview.fingerprint:
                return preview_response(
                    request, 409, folder=folder, preview=preview,
                    error="The library changed since the preview. Check this new preview and "
                          "confirm again. Nothing was removed.")
            if preview.whole_library and confirm.strip() != CONFIRM_WORD:
                return preview_response(
                    request, 400, folder=folder, preview=preview,
                    error=f"Removing the whole library needs the word {CONFIRM_WORD} typed in "
                          "the confirmation box. Nothing was removed.")

            # 1. config entry out (keeps config.local.toml.bak) ...
            try:
                watchcfg.remove_folder(ctx.config_path, folder)
            except watchcfg.FolderRefusedError as exc:
                return preview_response(request, 400, error=str(exc), oob_list=True)
            except watchcfg.WatchConfigError as exc:
                logger.warning("watched: remove (config) failed: %s", exc)
                return preview_response(request, 500, folder=folder, preview=preview,
                                        error=CONFIG_GENERIC)

            # 2. ... then the DB removal; on failure put the entry back.
            conn: sqlite3.Connection | None = None
            try:
                conn = db.connect(ctx.db_path)
                result = folderremove.apply_remove(
                    conn, ctx.db_path, folder, expected_fingerprint=preview.fingerprint)
            except Exception as exc:
                if isinstance(exc, folderremove.FolderRemoveError):
                    status, reason = 409, str(exc)
                else:
                    logger.exception("watched: removal failed")
                    status, reason = 500, DB_FAILED.format(kind=type(exc).__name__)
                restored, text = restore_entry(folder)
                return preview_response(
                    request, status, oob_list=True, error=f"{reason} {text}",
                    folder=folder if restored else None,
                    preview=fresh_preview(folder) if restored else None)
            finally:
                if conn is not None:
                    conn.close()
            notes = []
            if result.prune_errors:
                notes.append("Some old database backups could not be deleted: "
                             + "; ".join(result.prune_errors))
            return preview_response(request, 200, result=result, folder=folder, notes=notes,
                                    oob_list=True)

    def restore_entry(folder: str) -> tuple[bool, str]:
        """Put ``folder`` back in the config after a failed DB step: (done, what to tell the user)."""
        assert ctx.root is not None and ctx.config_path is not None
        try:
            watchcfg.add_folder(ctx.config_path, ctx.root, folder, allow_root=True)
        except watchcfg.WatchConfigError as exc:
            logger.warning("watched: could not restore the watch-list entry: %s", exc)
            bak = watchcfg.backup_path(ctx.config_path).name
            return False, (
                f'WARNING: the folder "{folder}" was taken out of the watch list and could '
                f"not be put back automatically. Add it again on this page, or restore "
                f"the previous config from {bak}.")
        return True, "The watch-list entry was put back (it may now be last in the list)."

    # -- scan ----------------------------------------------------------------

    @router.get("/watched/scan", response_class=HTMLResponse)
    def scan_status(request: Request):
        if ctx.scan is None:
            return scan_response(request, 200)
        running = ctx.scan.is_running()
        # When a poll finds the scan finished, also refresh the list (counts changed).
        return scan_response(request, 200, oob_list=(not running and ctx.configured))

    @router.post("/watched/scan", response_class=HTMLResponse)
    def scan_retry(request: Request, folder: str = Form("")):
        if not ctx.configured or ctx.scan is None:
            return scan_response(request, 503, error="Scanning is not available on this server.")
        with ctx.lock:
            listed, list_error = in_list(folder)
            if list_error is not None:
                return scan_response(request, 500, error=list_error)
            if not listed:
                return scan_response(request, 400, error=NOT_IN_LIST)
            try:
                started = ctx.scan.start([folder])
            except Exception:
                logger.exception("watched: could not start the scan")
                return scan_response(request, 500, error="The scan could not be started.")
            if started != "started":
                return scan_response(request, 409, error="A scan is already running.")
            return scan_response(request, 200)

    return router
