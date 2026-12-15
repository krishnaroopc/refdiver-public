"""Needs-review queue: accept a suggested DOI, or enter a DOI / publisher URL by hand.

Pages and routes (all POSTs are covered by ``csrf.OriginCheckMiddleware``):

- ``GET /review``: items with status ``needs_review`` and their files, a
  one-click "accept" for a ``suggested_doi`` and a form taking a DOI or a URL.
- ``POST /review/{id}/lookup``: resolve the typed DOI/URL to a candidate and
  show it for confirmation. Nothing is changed.
- ``POST /review/{id}/confirm``: apply a candidate (looked up again from the
  Crossref / page cache, so no new network call): the item gets the metadata,
  status ``matched`` and no ``suggested_doi``.
- ``POST /review/{id}/accept``: the same for the item's ``suggested_doi``.

A DOI (also as a ``doi.org`` URL) goes to Crossref. Any other http(s) URL is
fetched, its ``citation_doi`` meta tag goes to Crossref, and when the page
carries no DOI (or Crossref does not know it) its ``citation_*`` tags
(title, authors, date, journal, volume, issue, pages) are used instead.

The page fetch is SSRF-safe (``fetch_page``): http/https only, ports 80/443
only, no credentials in the URL, every address the host resolves to must be
public (loopback, private, link-local, reserved and multicast are refused,
also when hidden in IPv4-mapped/NAT64/6to4 IPv6 forms or odd IPv4 spellings
such as ``http://2130706433/``), the connection goes to the address that was
checked (no second DNS lookup), redirects are followed by hand with the same
checks on every hop, and size and time are capped. Environment proxies are
ignored.
"""

from __future__ import annotations

import codecs
import contextlib
import ipaddress
import json
import re
import socket
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import quote, urljoin, urlsplit

import httpx
from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from refdiver import db
from refdiver.crossref import CrossrefClient, CrossrefError, normalize_doi
from refdiver.pipeline import DoiLookup, matched_fields

PACKAGE_DIR = Path(__file__).resolve().parent

MAX_PAGE_BYTES = 2 * 1024 * 1024  # parsed up to here; meta tags sit in <head>
FETCH_TIMEOUT = 10.0  # seconds per network operation
FETCH_DEADLINE = 20.0  # seconds for the whole fetch, redirects included
MAX_REDIRECTS = 5
ALLOWED_PORTS = (80, 443)
MAX_INPUT_CHARS = 2048
QUEUE_LIMIT = 200
PAGE_CACHE_SOURCE = "page_meta"
PAGE_CACHE_TTL = 24 * 3600.0
MAX_META_VALUES = 500  # per meta name (e.g. citation_author on a big collaboration)
USER_AGENT_PRODUCT = "refdiver/0.1"

_SCHEME_RE = re.compile(r"^[a-z][a-z0-9+.\-]*://", re.IGNORECASE)
_NUMERIC_TLD_RE = re.compile(r"(?:^|\.)(?:\d+|0x[0-9a-f]*)\.?$")
_YEAR_RE =re.compile(r"(?<!\d)(1[5-9]\d\d|20\d\d)(?!\d)")
_REDIRECT_STATUSES = (301, 302, 303, 307, 308)
_NAT64 = ipaddress.ip_network("64:ff9b::/96")


class ReviewError(Exception):
    """A problem to show the user; ``status`` is the HTTP status of the page."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


class UnsafeUrlError(ReviewError):
    """The URL points somewhere the app must not fetch from (SSRF guard)."""


# --------------------------------------------------------------------------
# SSRF-safe page fetch
# --------------------------------------------------------------------------

Resolver = Callable[[str, int], list[str]]


@dataclass(frozen=True)
class FetchedPage:
    """A fetched HTML page: the final URL (after redirects) and its text."""

    url: str
    text: str


PageFetcher = Callable[[str], FetchedPage]
LookupFactory = Callable[[sqlite3.Connection], contextlib.AbstractContextManager[DoiLookup]]


def default_resolver(host: str, port: int) -> list[str]:
    """All addresses ``host`` resolves to (literals resolve to themselves)."""
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


def is_public_address(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """True only for a globally routable unicast address.

    IPv6 forms that embed an IPv4 address (IPv4-mapped, NAT64, 6to4, Teredo)
    are judged by the embedded address(es) as well.
    """
    if isinstance(ip, ipaddress.IPv6Address):
        embedded: list[ipaddress.IPv4Address] = []
        if ip.ipv4_mapped is not None:
            return is_public_address(ip.ipv4_mapped)
        if ip in _NAT64:
            embedded.append(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
        if ip.sixtofour is not None:
            embedded.append(ip.sixtofour)
        if ip.teredo is not None:
            embedded.extend(ip.teredo)
        if not all(is_public_address(e) for e in embedded):
            return False
    return ip.is_global and not ip.is_multicast


@dataclass(frozen=True)
class _Target:
    scheme: str
    host: str  # ASCII (IDNA) host name or IP literal, no brackets
    port: int
    path_query: str
    ip: str  # a verified public address of ``host``


def _check_url(url: str, resolver: Resolver) -> _Target:
    """Validate ``url`` and resolve its host; raise ``ReviewError`` if unsafe."""
    if len(url) > MAX_INPUT_CHARS:
        raise UnsafeUrlError("URL is too long")
    if any(ord(c) <= 0x20 or ord(c) == 0x7F for c in url):
        raise UnsafeUrlError("URL must not contain spaces or control characters")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise UnsafeUrlError(f"Not a valid URL: {exc}") from exc
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise UnsafeUrlError("Only http and https URLs are allowed")
    if parts.username is not None or parts.password is not None:
        raise UnsafeUrlError("URLs with a user name or password are not allowed")
    host = (parts.hostname or "").lower()
    if not host:
        raise UnsafeUrlError("URL has no host name")
    port = port or (443 if scheme == "https" else 80)
    if port not in ALLOWED_PORTS:
        raise UnsafeUrlError("Only the standard web ports (80, 443) are allowed")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        # A top-level label is never numeric, so "2130706433", "127.1" and
        # "0x7f.0.0.1" are odd spellings of IPv4 addresses that some resolvers
        # accept: refuse them instead of trusting the resolver's reading.
        if _NUMERIC_TLD_RE.search(host):
            raise UnsafeUrlError("Use a host name or a plain dotted IP address, not a numeric form")
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError as exc:
            raise UnsafeUrlError("Invalid host name") from exc
    try:
        addresses = resolver(host, port)
    except OSError as exc:
        raise ReviewError(f"Could not resolve host {host!r}: {exc}", 502) from exc
    ips: list[str] = []
    for address in addresses:
        try:
            ip = ipaddress.ip_address(address.split("%", 1)[0])  # drop IPv6 zone id
        except ValueError as exc:
            raise UnsafeUrlError(f"Host resolved to an unusable address: {address!r}") from exc
        if not is_public_address(ip):
            raise UnsafeUrlError("Refusing to fetch from a private, local or reserved address")
        ips.append(str(ip))
    if not ips:
        raise ReviewError(f"Could not resolve host {host!r}", 502)
    path_query = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    return _Target(scheme, host, port, path_query, ips[0])


def _decode(body: bytes, content_type: str) -> str:
    """Decode with the charset of the Content-Type header, else UTF-8 (lenient)."""
    match = re.search(r"charset\s*=\s*[\"']?([\w.\-:]+)", content_type, re.IGNORECASE)
    encoding = "utf-8"
    if match:
        try:
            encoding = codecs.lookup(match.group(1)).name
        except LookupError:
            pass
    return body.decode(encoding, errors="replace")


def fetch_page(
    url: str,
    *,
    user_agent: str = USER_AGENT_PRODUCT,
    resolver: Resolver = default_resolver,
    client: httpx.Client | None = None,
    max_bytes: int = MAX_PAGE_BYTES,
    deadline_seconds: float = FETCH_DEADLINE,
    max_redirects: int = MAX_REDIRECTS,
    clock: Callable[[], float] = time.monotonic,
) -> FetchedPage:
    """Fetch an HTML page with the safeguards listed in the module docstring.

    Content beyond ``max_bytes`` is dropped (the page is still parsed).
    ``client`` and ``resolver`` are injectable for tests; a client passed in
    must not follow redirects itself. Raises ``UnsafeUrlError`` (status 400)
    for a URL that is not allowed and ``ReviewError`` (502) for network
    failures, non-200 answers, non-HTML content and a timeout.
    """
    owns_client = client is None
    if client is None:
        client = httpx.Client(
            timeout=FETCH_TIMEOUT, follow_redirects=False, trust_env=False
        )
    deadline = clock() + deadline_seconds
    try:
        for _ in range(max_redirects + 1):
            target = _check_url(url, resolver)
            literal = ":" in target.host or target.host.replace(".", "").isdigit()
            netloc = f"[{target.host}]" if ":" in target.host else target.host
            default_port = 443 if target.scheme == "https" else 80
            headers = {
                "User-Agent": user_agent,
                "Accept": "text/html,application/xhtml+xml",
                "Host": netloc if target.port == default_port else f"{netloc}:{target.port}",
            }
            # Connect to the address that was checked, not to a fresh DNS answer.
            pinned_ip = f"[{target.ip}]" if ":" in target.ip else target.ip
            pinned = f"{target.scheme}://{pinned_ip}:{target.port}{target.path_query}"
            extensions = {} if literal else {"sni_hostname": target.host}
            try:
                with client.stream(
                    "GET", pinned, headers=headers, extensions=extensions
                ) as response:
                    if response.status_code in _REDIRECT_STATUSES:
                        location = response.headers.get("location", "").strip()
                        if not location:
                            raise ReviewError("The page redirected without a target", 502)
                        url = urljoin(url, location)
                        continue
                    if response.status_code != 200:
                        raise ReviewError(
                            f"The page answered with HTTP {response.status_code}", 502
                        )
                    content_type = response.headers.get("content-type", "")
                    kind = content_type.split(";")[0].strip().lower()
                    if kind and kind not in ("text/html", "application/xhtml+xml"):
                        raise ReviewError(f"Not an HTML page (content type {kind})", 502)
                    body = bytearray()
                    for chunk in response.iter_bytes():
                        body.extend(chunk)
                        if len(body) >= max_bytes:
                            del body[max_bytes:]
                            break
                        if clock() > deadline:
                            raise ReviewError("The page took too long to download", 502)
                    return FetchedPage(url=url, text=_decode(bytes(body), content_type))
            except httpx.InvalidURL as exc:
                raise UnsafeUrlError(f"Not a valid URL: {exc}") from exc
            except httpx.HTTPError as exc:
                raise ReviewError(f"Could not fetch the page: {type(exc).__name__}", 502) from exc
        raise ReviewError("Too many redirects", 502)
    finally:
        if owns_client:
            client.close()


# --------------------------------------------------------------------------
# citation_* meta tags
# --------------------------------------------------------------------------


class _MetaCollector(HTMLParser):
    """Collects ``<meta name|property=... content=...>`` values by lower-case name."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.values: dict[str, list[str]] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "meta":
            return
        attributes = {k.lower(): v for k, v in attrs if v is not None}
        name = (attributes.get("name") or attributes.get("property") or "").strip().lower()
        content = " ".join((attributes.get("content") or "").split())
        if name and content:
            bucket = self.values.setdefault(name, [])
            if len(bucket) < MAX_META_VALUES:
                bucket.append(content)


def _parse_author(text: str) -> dict[str, str] | None:
    """``{'family', 'given'}`` from "Family, Given" or "Given Family"."""
    text = text.strip()
    if text.count(",") == 1:
        family, given = (s.strip() for s in text.split(","))
        if family:
            return {"family": family, "given": given}
    if "," in text or not text:
        return {"family": text, "given": ""} if text else None
    given, _, family = text.rpartition(" ")
    return {"family": family, "given": given.strip()} if family else {"family": text, "given": ""}


def _first(values: dict[str, list[str]], *names: str) -> str | None:
    for name in names:
        if values.get(name):
            return values[name][0]
    return None


def page_meta_from_html(html: str, source_url: str) -> dict[str, Any] | None:
    """Metadata from a publisher page's ``citation_*`` (Highwire) meta tags.

    Returns a dict shaped like ``crossref.normalize_work`` (title, authors,
    year, journal, volume, issue, pages, doi, abstract, url, type), or None
    if the page has neither a title nor a DOI in its meta tags.
    """
    collector = _MetaCollector()
    collector.feed(html)
    collector.close()
    values = collector.values

    doi = None
    for name in ("citation_doi", "prism.doi", "dc.identifier.doi", "dc.identifier",
                 "bepress_citation_doi"):
        for raw in values.get(name, []):
            try:
                doi = normalize_doi(raw)
            except ValueError:
                continue
            break
        if doi:
            break

    title = _first(values, "citation_title", "dc.title")
    if not title and not doi:
        return None

    authors = [
        a for a in map(_parse_author, values.get("citation_author", [])) if a is not None
    ] or [
        a for a in map(_parse_author, values.get("dc.creator", [])) if a is not None
    ]
    year = None
    for raw in values.get("citation_publication_date", []) + values.get("citation_date", []) \
            + values.get("citation_online_date", []) + values.get("citation_year", []) \
            + values.get("dc.date", []):
        match = _YEAR_RE.search(raw)
        if match:
            year = int(match.group(1))
            break
    first_page = _first(values, "citation_firstpage")
    last_page = _first(values, "citation_lastpage")
    pages = None
    if first_page:
        pages = f"{first_page}-{last_page}" if last_page and last_page != first_page else first_page
    return {
        "title": title,
        "authors": authors,
        "year": year,
        "journal": _first(values, "citation_journal_title", "citation_conference_title",
                          "prism.publicationname"),
        "volume": _first(values, "citation_volume", "prism.volume"),
        "issue": _first(values, "citation_issue", "prism.number"),
        "pages": pages,
        "doi": doi,
        "abstract": None,
        "url": source_url,
        "type": None,
    }


# --------------------------------------------------------------------------
# Candidates and applying them
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Candidate:
    """Metadata that could be applied to a review item.

    ``kind`` is ``"crossref"`` (DOI known to Crossref) or ``"page"`` (only the
    publisher page's meta tags; ``source_url`` is the URL the user typed).
    """

    kind: str
    meta: dict[str, Any]
    doi: str | None
    source_url: str | None = None


def _cache_age_seconds(fetched_at: str) -> float:
    fetched = datetime.strptime(fetched_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - fetched).total_seconds()


def _cached_page_meta(conn: sqlite3.Connection, url: str) -> dict[str, Any] | None:
    """Parsed meta tags cached for ``url`` within ``PAGE_CACHE_TTL``, else None."""
    row = db.cache_get(conn, PAGE_CACHE_SOURCE, url)
    if row is None or row["http_status"] != 200:
        return None
    try:
        if _cache_age_seconds(row["fetched_at"]) > PAGE_CACHE_TTL:
            return None
        meta = json.loads(row["response"])
    except ValueError:
        return None
    return meta if isinstance(meta, dict) else None


def _crossref_candidate(lookup: DoiLookup, doi: str, *, refresh: bool = False) -> Candidate:
    # ``refresh``: ask Crossref again (``lookup_doi_fresh``) where the lookup offers it.
    fetch = (getattr(lookup, "lookup_doi_fresh", None) if refresh else None) or lookup.lookup_doi
    try:
        meta = fetch(doi)
    except ValueError as exc:
        raise ReviewError(str(exc)) from exc
    except CrossrefError as exc:
        raise ReviewError(f"Crossref could not be reached, try again later: {exc}", 502) from exc
    if meta is None:
        raise ReviewError(f"Crossref does not know the DOI {doi}.", 404)
    return Candidate("crossref", meta, meta.get("doi") or doi)


def find_candidate(
    conn: sqlite3.Connection, text: str, lookup: DoiLookup, fetch: PageFetcher,
    *, refresh: bool = False,
) -> Candidate:
    """Resolve what the user typed (a DOI, a ``doi.org`` URL or a publisher URL).

    ``refresh`` bypasses the cached Crossref record (the panel's re-fetch).

    Raises ``ReviewError`` with a message fit to show (bad input, unsafe
    URL, nothing found, Crossref/network failure).
    """
    text = text.strip()
    if not text:
        raise ReviewError("Enter a DOI or a publisher URL.")
    if len(text) > MAX_INPUT_CHARS:
        raise ReviewError("That input is too long.")
    try:
        doi: str | None = normalize_doi(text)
    except ValueError:
        doi = None
    if doi is not None:
        return _crossref_candidate(lookup, doi, refresh=refresh)
    if not _SCHEME_RE.match(text):
        raise ReviewError(
            f"Not a valid DOI (10.xxxx/...) or http(s) URL: {text[:80]!r}"
        )

    meta = _cached_page_meta(conn, text)
    if meta is None:
        page = fetch(text)
        meta = page_meta_from_html(page.text, page.url)
        if meta is None:
            raise ReviewError(
                "No citation metadata (citation_doi / citation_title meta tags) "
                "found on that page.",
                404,
            )
        with conn:
            db.cache_put(conn, PAGE_CACHE_SOURCE, text, json.dumps(meta), 200)
    if meta.get("doi"):
        try:
            return _crossref_candidate(lookup, meta["doi"], refresh=refresh)
        except ReviewError as exc:
            if exc.status != 404 or not meta.get("title"):
                raise
            # The publisher names a DOI Crossref does not know: use the page.
    return Candidate("page", meta, meta.get("doi"), source_url=text)


def page_candidate(conn: sqlite3.Connection, source_url: str) -> Candidate:
    """The page candidate for a URL looked up earlier (from the cache)."""
    meta = _cached_page_meta(conn, source_url.strip())
    if meta is None:
        raise ReviewError("That page lookup has expired. Look the URL up again.", 409)
    return Candidate("page", meta, meta.get("doi"), source_url=source_url.strip())


def doi_owner(conn: sqlite3.Connection, doi: str | None, exclude_item_id: int) -> int | None:
    """Id of another item that already has this DOI, if any."""
    if not doi:
        return None
    row = conn.execute(
        "SELECT id FROM items WHERE doi = ? AND id <> ? ORDER BY id LIMIT 1",
        (doi, exclude_item_id),
    ).fetchone()
    return None if row is None else int(row[0])


def require_review_item(conn: sqlite3.Connection, item_id: int) -> dict[str, Any]:
    """The item, which must exist (404) and still be ``needs_review`` (409)."""
    item = db.get_item(conn, item_id)
    if item is None:
        raise ReviewError(f"There is no item {item_id}.", 404)
    if item["status"] != "needs_review":
        raise ReviewError(f"Item {item_id} is not waiting for review.", 409)
    return item


# Columns that describe one particular paper (cleared when the DOI changes).
_PAPER_FIELDS = ("year", "journal", "volume", "issue", "pages", "article_number", "url", "abstract")


def apply_to_item(
    conn: sqlite3.Connection, item_id: int, candidate: Candidate, *, overwrite_edited: bool = False
) -> list[str]:
    """Write the candidate's metadata to any item; returns the hand-editable fields written.

    Fields the candidate does not have are left as they are (unless the item
    had another DOI: then they belong to another paper and are cleared); the author list
    is replaced only if the candidate has authors (and ``item_type`` only if
    it has a type). ``status`` becomes
    ``matched`` (and ``suggested_doi`` is cleared) unless the item is a
    ``duplicate``. Fields the user edited by hand (``db.get_edited_fields``)
    are left alone unless ``overwrite_edited`` is set; those that are
    overwritten are no longer recorded as edited.
    """
    item = db.get_item(conn, item_id)
    if item is None:
        raise ReviewError(f"There is no item {item_id}.", 404)
    edited = frozenset() if overwrite_edited else frozenset(item["edited_fields"])
    fields = matched_fields(candidate.meta, candidate.doi or "")
    fields["doi"] = fields["doi"] or None
    if item["status"] == "duplicate":
        del fields["status"]
    if not candidate.meta.get("type"):  # matched_fields' default must not replace a real type
        del fields["item_type"]
    new_doi = fields["doi"]
    fields = {k: v for k, v in fields.items() if v is not None and k not in edited}
    if item["doi"] and new_doi and new_doi.casefold() != item["doi"].casefold():
        # Another paper: what the new record lacks must not stay from the old one.
        for k in _PAPER_FIELDS:
            if k not in fields and k not in edited and item[k] is not None:
                fields[k] = None
    if "status" in fields:
        fields["suggested_doi"] = None
    authors = [(a["family"], a.get("given", "")) for a in candidate.meta.get("authors") or []]
    replace_authors = bool(authors) and "authors" not in edited
    written = [f for f in db.EDITABLE_FIELDS if f in fields]
    if replace_authors:
        written.append("authors")
    with conn:
        db.update_item(conn, item_id, **fields)
        if replace_authors:
            db.set_item_authors(conn, item_id, authors)
        if overwrite_edited and item["edited_fields"]:
            db.clear_edited(conn, item_id, written)
    return written


def apply_candidate(
    conn: sqlite3.Connection, item_id: int, candidate: Candidate, *, overwrite_edited: bool = False
) -> None:
    """Give a review item the candidate's metadata, status ``matched``, no suggestion.

    The item must be ``needs_review``. Fields edited by hand are kept (see
    ``apply_to_item``), so the automatic callers (OCR, ``retitle``) and the
    review page never overwrite an edit.
    """
    require_review_item(conn, item_id)
    apply_to_item(conn, item_id, candidate, overwrite_edited=overwrite_edited)


# --------------------------------------------------------------------------
# Queue and routes
# --------------------------------------------------------------------------


def _author_text(authors: list[dict[str, str]]) -> str:
    return "; ".join(
        f"{a['family']}, {a['given']}" if a.get("given") else a["family"] for a in authors
    )


def _doi_link(doi: str | None) -> str | None:
    doi = (doi or "").strip()
    return f"https://doi.org/{quote(doi, safe='/()')}" if doi else None


def list_queue(
    conn: sqlite3.Connection, limit: int = QUEUE_LIMIT
) -> tuple[list[dict[str, Any]], int]:
    """``(rows, total)``: the first ``limit`` needs-review items and how many exist."""
    total = int(
        conn.execute("SELECT count(*) FROM items WHERE status = 'needs_review'").fetchone()[0]
    )
    ids = [
        r[0]
        for r in conn.execute(
            "SELECT id FROM items WHERE status = 'needs_review' ORDER BY id LIMIT ?", (limit,)
        )
    ]
    rows: list[dict[str, Any]] = []
    for item_id in ids:
        item = db.get_item(conn, item_id)
        if item is None:
            continue
        files = [
            r[0]
            for r in conn.execute(
                "SELECT rel_path FROM files WHERE item_id = ? ORDER BY rel_path", (item_id,)
            )
        ]
        rows.append(
            {
                **item,
                "author_text": _author_text(item["authors"]),
                "files": files,
                "suggested_link": _doi_link(item["suggested_doi"]),
            }
        )
    return rows, total


def _candidate_view(candidate: Candidate) -> dict[str, Any]:
    meta = candidate.meta
    return {
        "kind": candidate.kind,
        "title": meta.get("title"),
        "author_text": _author_text(meta.get("authors") or []),
        "year": meta.get("year"),
        "journal": meta.get("journal"),
        "doi": candidate.doi,
        "doi_link": _doi_link(candidate.doi),
        "source_url": candidate.source_url,
    }


def resolve_lookup_factory(
    mailto: str | None, lookup_factory: LookupFactory | None = None
) -> LookupFactory | None:
    """``lookup_factory``, else a Crossref client per call from ``mailto``, else None."""
    if lookup_factory is None and mailto and "@" in mailto:
        return lambda conn: CrossrefClient(conn, mailto)
    return lookup_factory


def resolve_page_fetcher(mailto: str | None, page_fetcher: PageFetcher | None = None) -> PageFetcher:
    """``page_fetcher``, else ``fetch_page`` with a User-Agent that names ``mailto``."""
    user_agent = f"{USER_AGENT_PRODUCT} (mailto:{mailto})" if mailto else USER_AGENT_PRODUCT
    return page_fetcher or (lambda url: fetch_page(url, user_agent=user_agent))


def make_router(
    db_path: str | Path,
    mailto: str | None = None,
    *,
    lookup_factory: LookupFactory | None = None,
    page_fetcher: PageFetcher | None = None,
) -> APIRouter:
    """Router with ``GET /review`` and ``POST /review/{id}/{lookup,confirm,accept}``.

    Without ``lookup_factory`` a Crossref client is built per request from
    ``mailto``; with neither, the lookup routes answer 503 (the queue page
    still works). ``page_fetcher`` defaults to ``fetch_page``.
    """
    router = APIRouter()
    templates = Jinja2Templates(directory=str(PACKAGE_DIR / "templates"))
    templates.env.autoescape = True

    factory = resolve_lookup_factory(mailto, lookup_factory)
    fetch = resolve_page_fetcher(mailto, page_fetcher)

    def lookup_for(conn: sqlite3.Connection) -> contextlib.AbstractContextManager[DoiLookup]:
        if factory is None:
            raise ReviewError("DOI lookups need a mailto address in the config.", 503)
        return factory(conn)

    def page(request: Request, status: int = 200, **ctx: Any) -> HTMLResponse:
        conn = db.connect(db_path)
        try:
            rows, total = list_queue(conn)
        finally:
            conn.close()
        base = {
            "rows": rows, "total": total, "notice": None, "error": None,
            "error_item": None, "preview": None, "preview_item": None,
            "query": "", "owner": None,
        }
        base.update(ctx)
        return templates.TemplateResponse(request, "review.html", base, status_code=status)

    def preview_page(request: Request, item_id: int, candidate: Candidate,
                     owner: int | None, status: int = 200, error: str | None = None,
                     query: str = "") -> HTMLResponse:
        return page(
            request, status, preview=_candidate_view(candidate), preview_item=item_id,
            owner=owner, error=error, query=query,
        )

    def finish(request: Request, conn: sqlite3.Connection, item_id: int,
               candidate: Candidate, dup_ok: str, query: str = "") -> HTMLResponse:
        owner = doi_owner(conn, candidate.doi, item_id)
        if owner is not None and dup_ok != "yes":
            return preview_page(
                request, item_id, candidate, owner, 409, query=query,
                error=f"Item {owner} already has this DOI. Tick the box to apply it anyway.",
            )
        apply_candidate(conn, item_id, candidate)
        what = f" ({candidate.doi})" if candidate.doi else ""
        also = f" Item {owner} has the same DOI: see the Duplicates page." if owner is not None else ""
        return page(request, notice=f"Item {item_id} is now matched{what}.{also}")

    @router.get("/review", response_class=HTMLResponse)
    def review_queue(request: Request):
        return page(request)

    @router.post("/review/{item_id}/lookup", response_class=HTMLResponse)
    def review_lookup(request: Request, item_id: int, query: str = Form("")):
        conn = db.connect(db_path)
        try:
            require_review_item(conn, item_id)
            with lookup_for(conn) as lookup:
                candidate = find_candidate(conn, query, lookup, fetch)
            return preview_page(
                request, item_id, candidate, doi_owner(conn, candidate.doi, item_id),
                query=query,
            )
        except ReviewError as exc:
            return page(request, exc.status, error=str(exc), error_item=item_id, query=query)
        finally:
            conn.close()

    @router.post("/review/{item_id}/confirm", response_class=HTMLResponse)
    def review_confirm(
        request: Request,
        item_id: int,
        doi: str = Form(""),
        source_url: str = Form(""),
        dup_ok: str = Form(""),
    ):
        conn = db.connect(db_path)
        try:
            require_review_item(conn, item_id)
            if source_url.strip():
                candidate = page_candidate(conn, source_url)
            elif doi.strip():
                try:
                    clean = normalize_doi(doi)
                except ValueError as exc:
                    raise ReviewError(str(exc)) from exc
                with lookup_for(conn) as lookup:
                    candidate = _crossref_candidate(lookup, clean)
            else:
                raise ReviewError("Nothing to confirm: no DOI or URL was sent.")
            return finish(request, conn, item_id, candidate, dup_ok)
        except ReviewError as exc:
            return page(request, exc.status, error=str(exc), error_item=item_id)
        finally:
            conn.close()

    @router.post("/review/{item_id}/accept", response_class=HTMLResponse)
    def review_accept(request: Request, item_id: int):
        conn = db.connect(db_path)
        try:
            item = require_review_item(conn, item_id)
            if not item["suggested_doi"]:
                raise ReviewError(f"Item {item_id} has no suggested DOI.", 409)
            with lookup_for(conn) as lookup:
                candidate = _crossref_candidate(lookup, normalize_doi(item["suggested_doi"]))
            # Accept just matches. Another item with the same DOI is the same paper twice
            # (the Duplicates page finds it); that is no reason to ask again.
            return finish(request, conn, item_id, candidate, "yes")
        except ValueError as exc:  # stored suggestion is not a DOI
            return page(request, 400, error=str(exc), error_item=item_id)
        except ReviewError as exc:
            return page(request, exc.status, error=str(exc), error_item=item_id)
        finally:
            conn.close()

    return router
