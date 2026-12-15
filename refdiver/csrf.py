"""CSRF protection for the localhost UI: same-origin check on unsafe requests.

Every request whose method is not GET/HEAD/OPTIONS must come from a page
of this app: its ``Origin`` header (or, if a browser sent none, its
``Referer``) must be ``http://<the request's own Host>`` and that host must
be one of the allowed loopback names. An ``Origin`` is only
``scheme://host[:port]`` (RFC 6454), so one with a path, query, fragment,
user info or anything else after the port is rejected. A missing or
``null`` origin is rejected. If the browser sends ``Sec-Fetch-Site``, it
must be ``same-origin``. Rejected requests get 403 and never reach a route.

This is a pure ASGI middleware, so it also covers routers added later.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from urllib.parse import urlsplit

from starlette.datastructures import Headers
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

# The whole shape of a serialised origin: scheme "://" host [":" port], and
# nothing else (no "/", "?", "#", "@", backslash or whitespace after it).
_ORIGIN_SHAPE = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*://[^/?#@\\\s]+")


def origin_allowed(headers: Headers, allowed_hosts: Iterable[str]) -> bool:
    """True if an unsafe request with these headers comes from this app."""
    host = (headers.get("host") or "").strip().lower()
    if not host:
        return False
    fetch_site = headers.get("sec-fetch-site")
    if fetch_site is not None and fetch_site.lower() != "same-origin":
        return False
    origin = headers.get("origin")
    if origin is not None and origin.strip().lower() != "null":
        source = origin.strip()
        if not _ORIGIN_SHAPE.fullmatch(source):  # a path or trailing garbage
            return False
    else:
        source = (headers.get("referer") or "").strip()
    # urlsplit silently drops tabs and newlines, so refuse any control
    # character or whitespace instead of letting it be removed.
    if not source or any(c.isspace() or ord(c) < 0x20 or ord(c) == 0x7F for c in source):
        return False
    try:
        parts = urlsplit(source.strip())
        hostname = parts.hostname
    except ValueError:
        return False
    if parts.scheme != "http" or parts.username or parts.password:
        return False
    if hostname not in {h.lower() for h in allowed_hosts}:
        return False
    return parts.netloc.lower() == host


class OriginCheckMiddleware:
    """Reject cross-origin unsafe requests (see module docstring)."""

    def __init__(self, app: ASGIApp, allowed_hosts: Iterable[str]) -> None:
        self.app = app
        self.allowed_hosts = tuple(allowed_hosts)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["method"].upper() not in SAFE_METHODS:
            if not origin_allowed(Headers(scope=scope), self.allowed_hosts):
                response = PlainTextResponse("Cross-origin request rejected", status_code=403)
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)
