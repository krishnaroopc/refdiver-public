"""The request for a Crossref contact address (``contact.Contact`` decides when it shows).

- ``GET  /contact``          the notice: empty unless Crossref turns down anonymous lookups
- ``POST /contact``          save the address (``watchcfg.set_mailto``)
- ``POST /contact/dismiss``  hide the notice until refdiver is restarted

The library, review and watched-folders pages load the notice into ``#contact`` and
look again every few minutes. The form is swapped in without that trigger, so typing
is never interrupted. A refused address answers 200 with the message in the form:
htmx does not swap error responses on those pages.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from refdiver.contact import Contact
from refdiver.watchcfg import WatchConfigError

logger = logging.getLogger(__name__)
PACKAGE_DIR = Path(__file__).resolve().parent

NOT_SAVED = "The address could not be saved in the config file. Nothing was changed."


def make_router(contact: Contact | None) -> APIRouter:
    """Router for ``/contact``; without a ``contact`` the notice never shows."""
    router = APIRouter()
    templates = Jinja2Templates(directory=str(PACKAGE_DIR / "templates"))
    templates.env.autoescape = True

    def notice(request: Request, state: str, **extra: Any) -> HTMLResponse:
        return templates.TemplateResponse(request, "_contact.html", {"state": state, **extra})

    @router.get("/contact", response_class=HTMLResponse)
    def show(request: Request):
        return notice(request, "ask" if contact is not None and contact.wanted else "idle")

    @router.post("/contact", response_class=HTMLResponse)
    def save(request: Request, address: str = Form("")):
        if contact is None:
            return notice(request, "idle")
        try:
            contact.save(address)
        except ValueError as exc:
            return notice(request, "ask", error=str(exc), typed=address)
        except WatchConfigError as exc:
            logger.warning("contact: could not save the address: %s", exc)
            return notice(request, "ask", error=NOT_SAVED, typed=address)
        return notice(request, "saved")

    @router.post("/contact/dismiss", response_class=HTMLResponse)
    def dismiss(request: Request):
        if contact is not None:
            contact.dismiss()
        return notice(request, "idle")

    return router
