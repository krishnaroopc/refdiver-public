"""Web routes for the About page: author, copyright, licence and third-party notices.

Read-only (GET only). The author and copyright strings live here so the page, the installer
and the licence file stay in step.
"""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, PlainTextResponse
from fastapi.templating import Jinja2Templates

from refdiver import __version__

PACKAGE_DIR = Path(__file__).resolve().parent
NOTICES_NAME = "THIRD_PARTY_NOTICES.md"

APP_NAME = "refdiver"
AUTHOR_NAME = "Krishnaroop Chaudhuri"
AUTHOR_EMAIL = "krishnaroop.chaudhuri@colorado.edu"
COPYRIGHT = f"Copyright © 2026 {AUTHOR_NAME}"
LICENSE_NAME = "MIT License"
DESCRIPTION = ("A lightweight, local-first reference manager: it scans folders of PDFs, finds each "
               "paper's DOI, fills in the metadata from Crossref, and renames, de-duplicates, "
               "groups, cites and exports them.")


def notices_path() -> Path | None:
    """The bundled third-party notices file (repo root from source, next to ``refdiver/`` when frozen)."""
    path = PACKAGE_DIR.parent / NOTICES_NAME
    return path if path.is_file() else None


def make_router() -> APIRouter:
    """Router: ``GET /about`` and ``GET /about/notices``."""
    router = APIRouter()
    templates = Jinja2Templates(directory=str(PACKAGE_DIR / "templates"))
    templates.env.autoescape = True

    @router.get("/about", response_class=HTMLResponse)
    def about(request: Request):
        ctx = {
            "app_name": APP_NAME, "version": __version__, "description": DESCRIPTION,
            "author_name": AUTHOR_NAME, "author_email": AUTHOR_EMAIL,
            "copyright": COPYRIGHT, "license_name": LICENSE_NAME,
            "has_notices": notices_path() is not None,
        }
        return templates.TemplateResponse(request, "about.html", ctx)

    @router.get("/about/notices", response_class=PlainTextResponse)
    def notices():
        path = notices_path()
        if path is None:
            return PlainTextResponse("Third-party notices are not bundled with this build.",
                                     status_code=404)
        return PlainTextResponse(path.read_text(encoding="utf-8"))

    return router
