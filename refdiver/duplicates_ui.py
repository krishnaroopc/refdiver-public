"""Web routes for duplicates: side-by-side review, dry run, apply with confirmation, undo of marks.

POST routes are protected by ``csrf.OriginCheckMiddleware`` (set up in
``web.create_app``). As for renaming, apply only runs a plan that was
previewed: the form carries the preview's ``token``, the plan is recomputed
from the same selection and compared, so a library or disk change (or an
edited form) in between gives 409 and a new preview. Apply and undo also
need ``confirm=yes``.

``POST /duplicates/dismiss`` (field ``dismiss``: a cluster id) records that
the items of that group are not duplicates; the group then disappears from
the list. The page lists the dismissed pairs, and ``POST
/duplicates/undismiss`` (fields ``item_a``, ``item_b``: item ids) takes one
pair back. Both change only the database, never a file.

Form fields: ``mode`` (``remove`` or ``mark``), ``keep_<cluster id>`` (file
id to keep), ``remove`` (file ids, repeated) and ``low_ok`` (cluster ids
whose low-confidence match the user confirmed).
"""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool

from refdiver import db, duplicates, rename

PACKAGE_DIR = Path(__file__).resolve().parent
MAX_CLUSTERS_SHOWN = 300
MAX_DISMISSED_SHOWN = 300


async def _form(request: Request) -> dict[str, list[str]]:
    data: dict[str, list[str]] = defaultdict(list)
    for key, value in (await request.form()).multi_items():
        if isinstance(value, str):
            data[key].append(value)
    return dict(data)


def make_router(
    db_path: str | Path,
    onedrive_root: str | Path | None,
) -> APIRouter:
    """Router with ``GET /duplicates`` and
    ``POST /duplicates/{preview,apply,undo,dismiss,undismiss}``.

    Without ``onedrive_root`` the routes answer 503 (files are found through it).
    """
    router = APIRouter()
    templates = Jinja2Templates(directory=str(PACKAGE_DIR / "templates"))
    templates.env.autoescape = True

    def render(request: Request, status: int = 200, **ctx: Any) -> HTMLResponse:
        base: dict[str, Any] = {
            "clusters": None, "total": 0, "plan": None, "result": None, "error": None,
            "batches": [], "form": {}, "mode": "remove", "undo": False,
            "labels": duplicates.TIER_LABELS, "notice": None,
            "dismissed": [], "dismissed_total": 0,
        }
        base.update(ctx)
        conn = db.connect(db_path)
        try:
            base["batches"] = duplicates.list_batches(conn, limit=10)
            base["dismissed"] = duplicates.list_dismissed(conn, limit=MAX_DISMISSED_SHOWN)
            base["dismissed_total"] = duplicates.count_dismissed(conn)
            if base["clusters"] is None and base["plan"] is None:
                clusters = duplicates.find_clusters(conn)
                base["total"] = len(clusters)
                base["clusters"] = clusters[:MAX_CLUSTERS_SHOWN]
        finally:
            conn.close()
        return templates.TemplateResponse(request, "duplicates.html", base, status_code=status)

    def unavailable(request: Request) -> HTMLResponse:
        return render(request, 503, clusters=[],
                      error="Duplicate removal needs the OneDrive root from the config.")

    def make_plan(form: dict[str, list[str]]) -> duplicates.RemovalPlan:
        mode = (form.get("mode") or ["remove"])[-1]
        selections, removes = duplicates.parse_selection(form)
        conn = db.connect(db_path)
        try:
            return duplicates.plan_removal(
                conn, onedrive_root, selections, removes=removes, mode=mode,
            )
        finally:
            conn.close()

    def hidden_fields(form: dict[str, list[str]]) -> list[tuple[str, str]]:
        keep = ("mode", "remove", "low_ok")
        return [
            (k, v) for k, values in sorted(form.items())
            if k in keep or k.startswith("keep_") for v in values
        ]

    @router.get("/duplicates", response_class=HTMLResponse)
    def duplicates_page(request: Request):
        if onedrive_root is None:
            return unavailable(request)
        return render(request)

    @router.post("/duplicates/preview", response_class=HTMLResponse)
    async def duplicates_preview(request: Request):
        if onedrive_root is None:
            return unavailable(request)
        form = await _form(request)
        try:
            plan = await run_in_threadpool(make_plan, form)
        except duplicates.DuplicateError as exc:
            return render(request, exc.status, error=str(exc))
        return render(request, plan=plan, form=hidden_fields(form), mode=plan.mode)

    @router.post("/duplicates/apply", response_class=HTMLResponse)
    async def duplicates_apply(request: Request):
        if onedrive_root is None:
            return unavailable(request)
        form = await _form(request)
        token = (form.get("token") or [""])[-1]
        if (form.get("confirm") or [""])[-1] != "yes":
            return render(request, 400, error="Tick the confirmation box to go ahead.")

        def work() -> tuple[duplicates.RemovalPlan, Any]:
            plan = make_plan(form)
            if plan.token != token:
                return plan, None
            conn = db.connect(db_path)
            try:
                return plan, duplicates.apply_removal(conn, onedrive_root, plan)
            finally:
                conn.close()

        try:
            plan, result = await run_in_threadpool(work)
        except duplicates.DuplicateError as exc:
            return render(request, exc.status, error=str(exc))
        except rename.RenameError as exc:  # the undo log would be inside OneDrive
            return render(request, 400, error=str(exc))
        if result is None:
            return render(
                request, 409, plan=plan, form=hidden_fields(form), mode=plan.mode,
                error="The library or folder changed since the preview. "
                "Check this new preview and confirm again.",
            )
        return render(request, result=result, clusters=[], mode=plan.mode)

    @router.post("/duplicates/dismiss", response_class=HTMLResponse)
    async def duplicates_dismiss(request: Request):
        if onedrive_root is None:
            return unavailable(request)
        form = await _form(request)
        cid = (form.get("dismiss") or [""])[-1].strip()
        if not cid:
            return render(request, 400, error="No duplicate group chosen.")

        def work() -> int:
            conn = db.connect(db_path)
            try:
                return duplicates.dismiss_cluster(conn, cid)
            finally:
                conn.close()

        try:
            await run_in_threadpool(work)
        except duplicates.DuplicateError as exc:
            return render(request, exc.status, error=str(exc))
        return render(request, notice="Marked as not duplicates; that group is no longer listed.")

    @router.post("/duplicates/undismiss", response_class=HTMLResponse)
    async def duplicates_undismiss(request: Request):
        if onedrive_root is None:
            return unavailable(request)
        form = await _form(request)
        try:
            item_a = int((form.get("item_a") or [""])[-1])
            item_b = int((form.get("item_b") or [""])[-1])
        except ValueError:
            return render(request, 400, error="No pair of items chosen.")

        def work() -> int:
            conn = db.connect(db_path)
            try:
                return duplicates.undismiss_pair(conn, item_a, item_b)
            finally:
                conn.close()

        try:
            await run_in_threadpool(work)
        except duplicates.DuplicateError as exc:
            return render(request, exc.status, error=str(exc))
        return render(
            request,
            notice="No longer marked as not duplicates; if they still match, the pair is "
            "listed again.",
        )

    @router.post("/duplicates/undo", response_class=HTMLResponse)
    async def duplicates_undo(request: Request):
        if onedrive_root is None:
            return unavailable(request)
        form = await _form(request)
        if (form.get("confirm") or [""])[-1] != "yes":
            return render(request, 400, error="Tick the confirmation box to undo.")
        text = (form.get("batch_id") or [""])[-1].strip()

        def work() -> Any:
            conn = db.connect(db_path)
            try:
                return duplicates.undo_batch(conn, onedrive_root, int(text) if text else None)
            finally:
                conn.close()

        try:
            result = await run_in_threadpool(work)
        except ValueError:
            return render(request, 400, error="Bad batch id.")
        except duplicates.DuplicateError as exc:
            return render(request, exc.status, error=str(exc))
        except rename.RenameError as exc:
            return render(request, 400, error=str(exc))
        return render(request, result=result, clusters=[], undo=True)

    return router
