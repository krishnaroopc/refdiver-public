"""Web routes for groups: manage page and bulk assign/unassign.

POST routes are protected by ``csrf.OriginCheckMiddleware`` (set up in
``web.create_app``). All output goes through escaping.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from markupsafe import escape

from refdiver import db

PACKAGE_DIR = Path(__file__).resolve().parent


def make_router(db_path: str | Path) -> APIRouter:
    """Router: ``GET /groups``, ``POST /groups/{create,rename,delete,bulk}``."""
    router = APIRouter()
    templates = Jinja2Templates(directory=str(PACKAGE_DIR / "templates"))
    templates.env.autoescape = True

    def page(request: Request, status: int = 200, message: str = "",
             error: str = "") -> HTMLResponse:
        conn = db.connect(db_path)
        try:
            groups = db.list_groups(conn)
        finally:
            conn.close()
        ctx: dict[str, Any] = {"groups": groups, "message": message, "error": error}
        return templates.TemplateResponse(request, "groups.html", ctx, status_code=status)

    def run(request: Request, action: Callable[[sqlite3.Connection], Any],
            ok: str) -> HTMLResponse:
        """Run ``action(conn)`` in a transaction; map known errors to 400/404."""
        conn = db.connect(db_path)
        try:
            with conn:
                action(conn)
        except sqlite3.IntegrityError:
            return page(request, 400, error="That name is already used by another group.")
        except KeyError as exc:
            return page(request, 404, error=str(exc.args[0]) if exc.args else "Not found.")
        except ValueError as exc:
            return page(request, 400, error=str(exc))
        finally:
            conn.close()
        return page(request, message=ok)

    @router.get("/groups", response_class=HTMLResponse)
    def groups_page(request: Request):
        return page(request)

    @router.post("/groups/create", response_class=HTMLResponse)
    def groups_create(request: Request, name: str = Form("")):
        return run(request, lambda c: db.create_group(c, name), "Group created.")

    @router.post("/groups/rename", response_class=HTMLResponse)
    def groups_rename(request: Request, group_id: int = Form(...), name: str = Form("")):
        return run(request, lambda c: db.rename_group(c, group_id, name), "Group renamed.")

    @router.post("/groups/delete", response_class=HTMLResponse)
    def groups_delete(request: Request, group_id: int = Form(...)):
        def delete(conn: sqlite3.Connection) -> None:
            if not db.delete_group(conn, group_id):
                raise KeyError(f"No group with id {group_id}")

        return run(request, delete, "Group deleted (its items were kept).")

    @router.post("/groups/bulk", response_class=HTMLResponse)
    def groups_bulk(
        group_id: str = Form(""),
        action: str = Form(""),
        ids: list[int] = Form(default=[]),
    ):
        """Assign/unassign selected item ids; returns a status fragment."""

        def reply(text: str, status: int) -> HTMLResponse:
            return HTMLResponse(f"<span>{escape(text)}</span>", status_code=status)

        if action not in ("assign", "unassign"):
            return reply("Unknown action.", 400)
        try:
            gid = int(group_id)
        except ValueError:
            return reply("Choose a group.", 400)
        if not ids:
            return reply("Select at least one item.", 400)
        conn = db.connect(db_path)
        try:
            if conn.execute("SELECT 1 FROM user_groups WHERE id = ?", (gid,)).fetchone() is None:
                return reply("No such group.", 404)
            try:
                with conn:
                    if action == "assign":
                        changed = db.assign_to_group(conn, gid, ids)
                    else:
                        changed = db.unassign_from_group(conn, gid, ids)
            except sqlite3.IntegrityError:
                return reply("Some selected items no longer exist.", 400)
        finally:
            conn.close()
        verb, state = ("Added", "already in") if action == "assign" else ("Removed", "not in")
        text = f"{verb} {changed} item(s)."
        unchanged = len(set(ids)) - changed
        if unchanged:
            text += f" {unchanged} {state} the group."
        return reply(text, 200)

    return router
