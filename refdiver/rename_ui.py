"""Web routes for renaming: preview (dry run), apply with confirmation, undo.

POST routes are protected by ``csrf.OriginCheckMiddleware`` (set up in
``web.create_app``). Apply only runs a plan that was previewed: the form
carries the preview's ``token`` and the plan is recomputed and compared, so a
library or disk change in between makes the user preview again (409). Apply
and undo also need ``confirm=yes`` (a checkbox in the preview form).

``/rename/selected/{preview,apply,undo}`` do the same for the rows ticked in
the library table. They answer with an HTML fragment for the
library's ``#panel`` (``_panel_rename.html``) and call the same ``run_*``
functions as the ``/rename`` routes, so the two cannot drift apart: only the
rendering differs. The selected ids arrive as repeated ``ids`` form fields.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from refdiver import db, rename

PACKAGE_DIR = Path(__file__).resolve().parent


def _parse_ids(text: str) -> list[int] | None:
    """Comma-separated item ids; blank means all. ValueError if malformed."""
    parts = [p.strip() for p in text.split(",") if p.strip()]
    try:
        return [int(p) for p in parts] if parts else None
    except ValueError:
        raise ValueError("Item ids must be whole numbers separated by commas.") from None


@dataclass
class Outcome:
    """What a preview / apply / undo step produced; ``status`` is the HTTP status."""

    status: int = 200
    plan: rename.RenamePlan | None = None
    result: rename.ApplyResult | None = None
    error: str | None = None


def _chosen(template: str, pattern: str) -> str:
    """The template to plan with: the typed pattern if "custom" was chosen."""
    return pattern.strip() if template == "custom" else template


def run_preview(
    conn: sqlite3.Connection, root: str | Path, template: str, pattern: str,
    ids: list[int] | None,
) -> Outcome:
    """Dry run (``rename.plan_renames``); changes nothing."""
    try:
        plan = rename.plan_renames(conn, root, _chosen(template, pattern), item_ids=ids)
    except (rename.RenameError, ValueError) as exc:
        return Outcome(400, error=str(exc))
    return Outcome(plan=plan)


def run_apply(
    conn: sqlite3.Connection, root: str | Path, template: str, pattern: str,
    ids: list[int] | None, token: str, confirm: str,
) -> Outcome:
    """Apply a previewed plan: needs ``confirm=yes`` and an unchanged plan.

    The plan is recomputed and its token compared with the previewed one;
    a mismatch (409) returns the fresh plan and renames nothing.
    """
    if confirm != "yes":
        return Outcome(400, error="Tick the confirmation box to rename.")
    try:
        plan = rename.plan_renames(conn, root, _chosen(template, pattern), item_ids=ids)
        if plan.token != token:
            return Outcome(
                409, plan=plan,
                error="The library or folder changed since the preview. "
                "Check this new preview and confirm again.",
            )
        return Outcome(result=rename.apply_plan(conn, root, plan))
    except (rename.RenameError, ValueError) as exc:
        return Outcome(400, error=str(exc))


def run_undo(
    conn: sqlite3.Connection, root: str | Path, batch_id: int | None, confirm: str
) -> Outcome:
    """Undo a batch (None = the newest undoable one); needs ``confirm=yes``."""
    if confirm != "yes":
        return Outcome(400, error="Tick the confirmation box to undo.")
    try:
        return Outcome(result=rename.undo_batch(conn, root, batch_id))
    except rename.RenameError as exc:
        return Outcome(400, error=str(exc))


def make_router(db_path: str | Path, onedrive_root: str | Path | None) -> APIRouter:
    """Router with ``GET /rename``, ``POST /rename/{preview,apply,undo}`` and the
    ``POST /rename/selected/{preview,apply,undo}`` panel fragments.

    Without ``onedrive_root`` the routes answer 503 (renaming needs the root).
    """
    router = APIRouter()
    templates = Jinja2Templates(directory=str(PACKAGE_DIR / "templates"))
    templates.env.autoescape = True

    def page(request: Request, status: int = 200, **ctx: Any) -> HTMLResponse:
        base = {
            "templates": rename.TEMPLATES,
            "placeholders": rename.PLACEHOLDERS,
            "template": rename.DEFAULT_TEMPLATE,
            "pattern": "",
            "ids": "",
            "plan": None,
            "result": None,
            "error": None,
            "batches": [],
        }
        base.update(ctx)
        if not base["batches"]:
            conn = db.connect(db_path)
            try:
                base["batches"] = rename.list_batches(conn, limit=10)
            finally:
                conn.close()
        return templates.TemplateResponse(request, "rename.html", base, status_code=status)

    def unavailable(request: Request) -> HTMLResponse:
        return page(request, 503, error="Renaming needs the OneDrive root from the config.")

    @router.get("/rename", response_class=HTMLResponse)
    def rename_form(request: Request):
        if onedrive_root is None:
            return unavailable(request)
        return page(request)

    @router.post("/rename/preview", response_class=HTMLResponse)
    def rename_preview(
        request: Request,
        template: str = Form(rename.DEFAULT_TEMPLATE),
        pattern: str = Form(""),
        ids: str = Form(""),
    ):
        if onedrive_root is None:
            return unavailable(request)
        form = {"template": template, "pattern": pattern, "ids": ids}
        try:
            wanted = _parse_ids(ids)
        except ValueError as exc:
            return page(request, 400, error=str(exc), **form)
        conn = db.connect(db_path)
        try:
            out = run_preview(conn, onedrive_root, template, pattern, wanted)
        finally:
            conn.close()
        return page(request, out.status, plan=out.plan, error=out.error, **form)

    @router.post("/rename/apply", response_class=HTMLResponse)
    def rename_apply(
        request: Request,
        template: str = Form(...),
        pattern: str = Form(""),
        ids: str = Form(""),
        token: str = Form(...),
        confirm: str = Form(""),
    ):
        if onedrive_root is None:
            return unavailable(request)
        form = {"template": template, "pattern": pattern, "ids": ids}
        try:
            wanted = _parse_ids(ids)
        except ValueError as exc:
            return page(request, 400, error=str(exc), **form)
        conn = db.connect(db_path)
        try:
            out = run_apply(conn, onedrive_root, template, pattern, wanted, token, confirm)
        finally:
            conn.close()
        return page(request, out.status, plan=out.plan, result=out.result,
                    error=out.error, **form)

    @router.post("/rename/undo", response_class=HTMLResponse)
    def rename_undo(request: Request, batch_id: str = Form(""), confirm: str = Form("")):
        if onedrive_root is None:
            return unavailable(request)
        try:
            batch = int(batch_id) if batch_id.strip() else None
        except ValueError:
            return page(request, 400, error="The batch id must be a whole number.")
        conn = db.connect(db_path)
        try:
            out = run_undo(conn, onedrive_root, batch, confirm)
        finally:
            conn.close()
        return page(request, out.status, result=out.result, error=out.error,
                    undo=out.result is not None)

    # --- rename the rows selected in the library table (fragments for #panel) ---

    def fragment(request: Request, status: int = 200, **ctx: Any) -> HTMLResponse:
        base = {
            "rsel": True,
            "templates": rename.TEMPLATES,
            "placeholders": rename.PLACEHOLDERS,
            "template": rename.DEFAULT_TEMPLATE,
            "pattern": "",
            "ids": [],
            "plan": None,
            "result": None,
            "undo": False,
            "error": None,
        }
        base.update(ctx)
        return templates.TemplateResponse(request, "_panel_rename.html", base, status_code=status)

    def selection(raw: list[str]) -> list[int]:
        """Distinct ids in the order given; ValueError if any is not an integer."""
        return list(dict.fromkeys(int(r) for r in raw if r.strip()))

    def unavailable_fragment(request: Request) -> HTMLResponse:
        return fragment(request, 503, error="Renaming needs the OneDrive root from the config.")

    def bad_selection(request: Request, raw: list[str]) -> tuple[list[int], HTMLResponse | None]:
        """``(ids, None)``, or ``([], error fragment)`` if the selection is unusable."""
        try:
            wanted = selection(raw)
        except ValueError:
            return [], fragment(request, 400, error="The selection is not a list of item ids.")
        if not wanted:
            return [], fragment(
                request, 400, error="Nothing selected. Tick the rows to rename first."
            )
        return wanted, None

    @router.post("/rename/selected/preview", response_class=HTMLResponse)
    def selected_preview(
        request: Request,
        ids: list[str] = Form([]),
        template: str = Form(rename.DEFAULT_TEMPLATE),
        pattern: str = Form(""),
    ):
        if onedrive_root is None:
            return unavailable_fragment(request)
        wanted, problem = bad_selection(request, ids)
        if problem is not None:
            return problem
        conn = db.connect(db_path)
        try:
            out = run_preview(conn, onedrive_root, template, pattern, wanted)
        finally:
            conn.close()
        return fragment(request, out.status, plan=out.plan, error=out.error,
                        ids=wanted, template=template, pattern=pattern)

    @router.post("/rename/selected/apply", response_class=HTMLResponse)
    def selected_apply(
        request: Request,
        ids: list[str] = Form([]),
        template: str = Form(rename.DEFAULT_TEMPLATE),
        pattern: str = Form(""),
        token: str = Form(""),
        confirm: str = Form(""),
    ):
        if onedrive_root is None:
            return unavailable_fragment(request)
        wanted, problem = bad_selection(request, ids)
        if problem is not None:
            return problem
        conn = db.connect(db_path)
        try:
            out = run_apply(conn, onedrive_root, template, pattern, wanted, token, confirm)
            if confirm != "yes":
                # Keep the preview on screen so the box can be ticked.
                out.plan = run_preview(conn, onedrive_root, template, pattern, wanted).plan
        finally:
            conn.close()
        return fragment(request, out.status, plan=out.plan, result=out.result, error=out.error,
                        ids=wanted, template=template, pattern=pattern)

    @router.post("/rename/selected/undo", response_class=HTMLResponse)
    def selected_undo(request: Request, batch_id: str = Form(""), confirm: str = Form("")):
        if onedrive_root is None:
            return unavailable_fragment(request)
        try:
            batch = int(batch_id)
        except ValueError:
            return fragment(request, 400, error="No rename batch given to undo.")
        conn = db.connect(db_path)
        try:
            out = run_undo(conn, onedrive_root, batch, confirm)
        finally:
            conn.close()
        return fragment(request, out.status, result=out.result, error=out.error,
                        undo=out.result is not None,
                        retry_undo=batch if confirm != "yes" else None)

    return router
