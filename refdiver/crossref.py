"""Crossref lookup: DOI -> normalised metadata dict.

Behaviour:
- A contact address is optional. With one, every Crossref request sends
  ``User-Agent: refdiver/<ver> (mailto:<address>)`` and gets the higher limits of its
  polite pool. Without one the requests are anonymous and spaced further apart; if
  Crossref turns those down, ``Contact.anonymous_refused`` is told, and the web page
  then asks for an address.
- Raw response bodies are cached in ``api_cache`` (source ``crossref``, key =
  normalised DOI). A cached hit makes no HTTP call, and a cached record never
  expires (scans and backfills depend on that); ``lookup_doi_fresh`` is the
  explicit re-fetch that asks Crossref again and refreshes the cache.
- 404 is a *negative result*: ``lookup_doi`` returns ``None`` and the 404 is
  cached for ``negative_ttl_seconds`` (default 7 days) so unknown DOIs are not
  re-queried on every scan, yet a DOI registered later is eventually found.
- 429, 5xx and transport errors are retried with exponential backoff (honouring
  ``Retry-After``) up to ``max_retries`` times, then ``CrossrefError`` is
  raised. Such failures are never cached, so a resumable queue can retry later.
- 403 means Crossref blocked us: raised at once, and like an outage it is not the
  file's fault (``transient``).
- Requests are spaced at least ``min_interval`` seconds apart.
- arXiv DOIs (``10.48550/arXiv...``) are registered with DataCite and unknown to
  Crossref, so ``lookup_doi`` asks DataCite for them, with the same caching (source
  ``datacite``) and retries. The contact address is sent to Crossref only.

The HTTP client, clock and sleep function are injectable for tests.
"""

from __future__ import annotations

import html
import json
import re
import sqlite3
import time
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from typing import Any, Protocol
from urllib.parse import quote

import httpx

from refdiver import arxiv, db
from refdiver.contact import Contact, as_contact

SOURCE = "crossref"
# Title searches are cached under their own source key (no schema change).
# Cache key: ``v1|rows=<n>|<title>|<author>`` (title/author lower-cased with
# whitespace collapsed; author empty when not given).
SEARCH_SOURCE = "crossref_title"
MAX_SEARCH_ROWS = 20
# Every field normalize_work reads, plus the relevance ``score``.
SEARCH_SELECT = ",".join([
    "DOI", "title", "author", "issued", "published-print", "published-online",
    "published", "created", "container-title", "volume", "issue", "page",
    "article-number", "abstract", "URL", "type", "score",
])
API_BASE = "https://api.crossref.org"
DATACITE_SOURCE = "datacite"
DATACITE_API_BASE = "https://api.datacite.org"
USER_AGENT_PRODUCT = "refdiver/0.1"

DEFAULT_MIN_INTERVAL = 0.2  # seconds between requests (well under the polite limit)
# Without a contact address Crossref allows 5 DOI lookups and 1 search per second.
ANONYMOUS_LOOKUP_INTERVAL = 0.25
ANONYMOUS_SEARCH_INTERVAL = 1.1
DEFAULT_MAX_RETRIES = 4  # retries after the first attempt
DEFAULT_BACKOFF_BASE = 1.0  # seconds; doubles each retry
ANONYMOUS_HINT = "; a contact address (mailto in config.local.toml) raises Crossref's limits"
MAX_BACKOFF = 60.0  # cap for both computed backoff and Retry-After
DEFAULT_NEGATIVE_TTL = 7 * 24 * 3600.0
DEFAULT_TIMEOUT = 30.0

_DOI_PREFIX_RE = re.compile(
    r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", re.IGNORECASE
)
_DOI_RE = re.compile(r"^10\.\d{4,9}/\S+$")
# A real tag starts with a letter or "/"; a lone "<" in "x < y" is text.
_TAG_RE = re.compile(r"</?[A-Za-z][^>]*>")
# Tags that end a run of text (a paragraph, a heading); inline ones (sub, sup,
# i, b, ...) are dropped without a gap, so "CO<sub>2</sub>" reads "CO2".
_BLOCK_TAG_RE = re.compile(
    r"</?(?:p|br|div|title|sec|li|ul|ol|jats:(?:p|title|sec|list|list-item))\b[^>]*>",
    re.IGNORECASE,
)
_SPACE_RE = re.compile(r"\s+")


class CrossrefError(Exception):
    """A lookup failed for a reason other than 'DOI not found' (retryable later).

    ``transient`` is set when Crossref or the network was unreachable (429,
    5xx, transport errors after every retry) or Crossref blocked us (403): that says nothing about the
    file, so the pipeline does not count it as one of the file's attempts.
    """

    def __init__(self, *args: object, transient: bool = False) -> None:
        super().__init__(*args)
        self.transient = transient


class InvalidDoiError(ValueError):
    """The text does not look like a DOI (a ValueError, so older callers still work)."""


class InvalidDoiError(ValueError):
    """The text does not look like a DOI (raised by ``normalize_doi``)."""


def normalize_doi(doi: str) -> str:
    """Return the bare lower-case DOI; raises InvalidDoiError (a ValueError) if it is not one."""
    text = _DOI_PREFIX_RE.sub("", doi.strip()).strip()
    if not _DOI_RE.match(text):
        raise InvalidDoiError(f"Not a valid DOI: {doi!r}")
    return text.lower()


# --------------------------------------------------------------------------
# Normalisation of Crossref's message
# --------------------------------------------------------------------------


def _clean_text(value: Any) -> str | None:
    """Strip markup/entities, collapse whitespace; None if nothing is left."""
    if not isinstance(value, str):
        return None
    text = html.unescape(value)  # first: "&lt;i&gt;" is a tag Crossref escaped
    text = _TAG_RE.sub("", _BLOCK_TAG_RE.sub(" ", text))
    text = _SPACE_RE.sub(" ", text).strip()
    return text or None


def _first(value: Any) -> Any:
    """Crossref wraps title/container-title in lists; return the first item."""
    if isinstance(value, list):
        return value[0] if value else None
    return value


def _is_shouting(text: str) -> bool:
    letters = [c for c in text if c.isalpha()]
    return len(letters) >= 4 and all(c.isupper() for c in letters)


def _fix_title_case(title: str) -> str:
    """Turn an ALL-CAPS title into sentence case; leave anything else alone."""
    if not _is_shouting(title):
        return title
    lowered = title.lower()
    for i, ch in enumerate(lowered):
        if ch.isalpha():
            return lowered[:i] + ch.upper() + lowered[i + 1:]
    return lowered


# Family-name particles kept lower case when fixing an ALL-CAPS or
# all-lowercase family name ("van der waals" -> "van der Waals", not
# "Van Der Waals"), except as the last word (a family name never ends in a
# particle, so "VAN" alone stays "Van"). Particles that are usually
# capitalised (French "Le"/"La", Italian "Di") are left out on purpose.
_NAME_PARTICLES = frozenset("van von der den ten ter zu de da das dos del della".split())
# Lower case only right after another particle ("de la Cruz", "van le Roux").
_AFTER_PARTICLE = frozenset("la las los le".split())


def _fix_name_case(name: str, *, family: bool = False) -> str:
    """Title-case an ALL-CAPS or all-lowercase name; leave mixed case alone.

    For a ``family`` name, particles such as ``van``, ``der``, ``de``,
    ``von`` stay lower case unless they are the last word.
    Given names are not touched that way ("VAN THANH" is a Vietnamese given
    name, not a particle).
    """
    letters = [c for c in name if c.isalpha()]
    if not letters or not (all(c.isupper() for c in letters) or all(c.islower() for c in letters)):
        return name
    if not family and len(name) <= 3 and name.isupper() and not set(name) & set("AEIOUY"):
        return name  # initials without dots ("JM", "JR"), not a shouted name
    words = name.split(" ")
    last = max((i for i, w in enumerate(words) if w), default=-1)
    out: list[str] = []
    after_particle = False
    for i, word in enumerate(words):
        low = word.lower()
        if family and i != last and (
            low in _NAME_PARTICLES or (after_particle and low in _AFTER_PARTICLE)
        ):
            out.append(low)
            after_particle = True
        else:
            after_particle = False
            out.append(re.sub(
                r"[^\W\d_]+", lambda m: m.group(0)[0].upper() + m.group(0)[1:].lower(), word
            ))
    return " ".join(out)


def _normalize_authors(raw: Any) -> list[dict[str, str]]:
    """Authors in the order given as ``{'family', 'given'}``.

    Organisations (``name`` only) become a family name with empty given name.
    Entries with no usable name are dropped.
    """
    authors: list[dict[str, str]] = []
    if not isinstance(raw, list):
        return authors
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        family = _clean_text(entry.get("family"))
        given = _clean_text(entry.get("given")) or ""
        if not family:
            family = _clean_text(entry.get("name"))
            given = ""
        if not family:
            continue
        authors.append(
            {"family": _fix_name_case(family, family=True), "given": _fix_name_case(given)}
        )
    return authors


# Print year first: it is the year citations and filenames use. ``issued`` is
# the earliest of print and online, so an online-first article would get the
# year before. Online-only works have no ``published-print`` and fall back.
YEAR_FIELDS = ("published-print", "issued", "published-online", "published", "created")


def work_year(message: dict[str, Any], fields: Sequence[str] = YEAR_FIELDS) -> int | None:
    """Year from the first date field in ``fields`` that has one (print year preferred)."""
    for field in fields:
        date = message.get(field)
        parts = date.get("date-parts") if isinstance(date, dict) else None
        try:
            year = parts[0][0]
        except (TypeError, IndexError, KeyError):
            continue
        if isinstance(year, int) and not isinstance(year, bool):
            return year
    return None


def normalize_work(message: dict[str, Any]) -> dict[str, Any]:
    """Convert a Crossref ``message`` object to the plain dict refdiver uses.

    Keys: title, authors, year, journal, volume, issue, pages, article_number,
    doi, abstract, url, type. Missing values are ``None`` (``authors`` is an empty list).
    """
    title = _clean_text(_first(message.get("title")))
    # Not _clean_text: old SICI DOIs contain "<...>", which is not markup.
    raw_doi = message.get("DOI")
    doi = raw_doi.strip() if isinstance(raw_doi, str) else None
    return {
        "title": _fix_title_case(title) if title else None,
        "authors": _normalize_authors(message.get("author")),
        "year": work_year(message),
        "journal": _clean_text(_first(message.get("container-title"))),
        "volume": _clean_text(message.get("volume")),
        "issue": _clean_text(message.get("issue")),
        "pages": _clean_text(message.get("page")),
        "article_number": _clean_text(message.get("article-number")),
        "doi": doi.lower() if doi else None,
        "abstract": _clean_text(message.get("abstract")),
        "url": _clean_text(message.get("URL")),
        "type": _clean_text(message.get("type")),
    }


def _datacite_author(creator: dict[str, Any]) -> dict[str, Any]:
    """A DataCite creator in Crossref's author shape (see ``_normalize_authors``)."""
    if creator.get("familyName"):
        return {"family": creator["familyName"], "given": creator.get("givenName")}
    name = creator.get("name")
    if creator.get("nameType") != "Organizational" and isinstance(name, str) and "," in name:
        family, _, given = name.partition(",")
        return {"family": family, "given": given}
    return {"name": name}


def normalize_datacite(attributes: dict[str, Any]) -> dict[str, Any]:
    """Convert the ``attributes`` of a DataCite arXiv record to ``normalize_work``'s dict."""

    def dicts(key: str) -> list[dict[str, Any]]:
        value = attributes.get(key)
        return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []

    titles = dicts("titles")  # a title with a type is a subtitle or a translation
    title = next((t for t in titles if not t.get("titleType")), titles[0] if titles else {})
    abstract = next(
        (d for d in dicts("descriptions") if d.get("descriptionType") == "Abstract"), {}
    )
    try:
        year = int(attributes.get("publicationYear") or 0) or None
    except (TypeError, ValueError):
        year = None
    return normalize_work({
        "title": [title.get("title")],
        "author": [_datacite_author(c) for c in dicts("creators")],
        "issued": {"date-parts": [[year]]},
        "container-title": ["arXiv"],
        "DOI": attributes.get("doi"),
        "abstract": abstract.get("description"),
        "URL": attributes.get("url"),
        "type": "posted-content",  # Crossref's type for a preprint
    })


# --------------------------------------------------------------------------
# Client
# --------------------------------------------------------------------------


def _age_seconds(fetched_at: str) -> float:
    """Seconds since an ``api_cache.fetched_at`` timestamp (UTC, ISO 8601 Z)."""
    fetched = datetime.strptime(fetched_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - fetched).total_seconds()


def _normalize_hit(message: dict[str, Any]) -> dict[str, Any]:
    """``normalize_work`` plus Crossref's search relevance ``score`` (None if absent)."""
    work = normalize_work(message)
    score = message.get("score")
    ok = isinstance(score, (int, float)) and not isinstance(score, bool)
    work["score"] = float(score) if ok else None
    return work


class TitleSearch(Protocol):
    """Sibling of the pipeline's ``DoiLookup``: what test fakes implement to offer title search."""

    def search_title(
        self, title: str, author: str | None = None, rows: int = 5
    ) -> list[dict[str, Any]]: ...


def _squash(text: str | None) -> str:
    return _SPACE_RE.sub(" ", text or "").strip().lower()


class CrossrefClient:
    """Cached, rate-limited Crossref DOI lookups.

    ``conn`` is an open refdiver database (see ``refdiver.db.open_db``).
    ``mailto`` is the optional contact address, as text or as a shared ``Contact``.
    ``client`` may be any ``httpx.Client`` (tests pass one built on
    ``httpx.MockTransport``); if omitted one is created and closed by
    ``close()``. ``sleep`` and ``clock`` are injectable so tests do not wait.
    """

    def __init__(
        self,
        conn: sqlite3.Connection,
        mailto: str | Contact = "",
        *,
        client: httpx.Client | None = None,
        min_interval: float = DEFAULT_MIN_INTERVAL,
        max_retries: int = DEFAULT_MAX_RETRIES,
        backoff_base: float = DEFAULT_BACKOFF_BASE,
        negative_ttl_seconds: float = DEFAULT_NEGATIVE_TTL,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._conn = conn
        self._contact = as_contact(mailto)
        self._owns_client = client is None
        self._client = client if client is not None else httpx.Client(timeout=DEFAULT_TIMEOUT)
        self._min_interval = min_interval
        self._max_retries = max_retries
        self._backoff_base = backoff_base
        self._negative_ttl = negative_ttl_seconds
        self._sleep = sleep
        self._clock = clock
        self._last_request: float | None = None

    def close(self) -> None:
        """Close the HTTP client if this object created it."""
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> CrossrefClient:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # -- public ------------------------------------------------------------

    def lookup_doi(self, doi: str) -> dict[str, Any] | None:
        """Return normalised metadata for ``doi``, or None if there is no such DOI.

        Asks Crossref, or DataCite for an arXiv DOI (any version suffix is dropped).

        Raises InvalidDoiError (a ValueError) for a malformed DOI and
        CrossrefError when the service keeps failing (429/5xx/network) or
        returns unusable data (malformed JSON included).
        """
        return self._lookup(doi, fresh=False)

    def lookup_doi_fresh(self, doi: str) -> dict[str, Any] | None:
        """Like ``lookup_doi`` but ignores the cache and asks Crossref again.

        For an explicit re-fetch: a record cached while Crossref only had the
        online-first version would otherwise be returned forever. A 200
        replaces the cached record; a 404 leaves the cache alone (a DOI that
        stops resolving must not erase the record other features read).
        """
        return self._lookup(doi, fresh=True)

    def _lookup(self, doi: str, *, fresh: bool) -> dict[str, Any] | None:
        key = arxiv.canonical_doi(normalize_doi(doi))
        if arxiv.is_arxiv_doi(key):
            source, service = DATACITE_SOURCE, "DataCite"
            url = f"{DATACITE_API_BASE}/dois/{quote(key, safe='')}"
            parse, normalize = self._parse_datacite, normalize_datacite
        else:
            source, service = SOURCE, "Crossref"
            url = f"{API_BASE}/works/{quote(key, safe='/')}"
            parse, normalize = self._parse_message, normalize_work

        cached = None if fresh else db.cache_get(self._conn, source, key)
        if cached is not None:
            if cached["http_status"] == 404:
                if _age_seconds(cached["fetched_at"]) < self._negative_ttl:
                    return None
            elif cached["http_status"] == 200:
                message = parse(cached["response"])
                if message is not None:
                    return normalize(message)
                # Corrupt cache row: fall through and refetch.

        response = self._request(url, f"DOI {key}", service=service)
        message = None
        if response.status_code == 200:
            message = parse(response.text)
            if message is None:  # do not cache garbage
                raise CrossrefError(f"{service} returned an unusable body for DOI {key}")
        if not (fresh and response.status_code != 200):
            with self._conn:
                db.cache_put(self._conn, source, key, response.text, response.status_code)
        return normalize(message) if message is not None else None

    def search_title(
        self, title: str, author: str | None = None, rows: int = 5
    ) -> list[dict[str, Any]]:
        """Return normalised candidate works for a bibliographic title query.

        Uses ``/works?query.bibliographic=<title>`` (plus ``query.author`` when
        given). ``rows`` is clamped to 1..MAX_SEARCH_ROWS. Results keep Crossref's
        relevance order and carry ``type`` and an extra ``score`` key. An empty title returns
        [] without a request. Errors are the same as ``lookup_doi``: CrossrefError
        on repeated 429/5xx/network failure, other non-200 status or an unusable body.
        """
        clean_title = _SPACE_RE.sub(" ", title or "").strip()
        if not clean_title:
            return []
        clean_author = _SPACE_RE.sub(" ", author or "").strip()
        rows = max(1, min(int(rows), MAX_SEARCH_ROWS))
        key = f"v1|rows={rows}|{_squash(clean_title)}|{_squash(clean_author)}"

        cached = db.cache_get(self._conn, SEARCH_SOURCE, key)
        if cached is not None and cached["http_status"] == 200:
            items = self._parse_items(cached["response"])
            if items is not None:
                return [_normalize_hit(m) for m in items]
            # Corrupt cache row: refetch.

        params = {"query.bibliographic": clean_title, "rows": str(rows), "select": SEARCH_SELECT}
        if clean_author:
            params["query.author"] = clean_author
        response = self._request(
            f"{API_BASE}/works", f"title search {clean_title[:60]!r}", params=params
        )
        items = self._parse_items(response.text) if response.status_code == 200 else None
        if items is None:  # a 404 here is not a "not found" result; do not cache garbage
            raise CrossrefError(
                f"Crossref returned an unusable response (HTTP {response.status_code}) "
                f"for title search {clean_title[:60]!r}"
            )
        with self._conn:
            db.cache_put(self._conn, SEARCH_SOURCE, key, response.text, 200)
        return [_normalize_hit(m) for m in items]

    # -- internals ---------------------------------------------------------

    @staticmethod
    def _parse_items(body: str) -> list[dict[str, Any]] | None:
        message = CrossrefClient._parse_message(body)
        items = message.get("items") if message is not None else None
        if not isinstance(items, list):
            return None
        return [m for m in items if isinstance(m, dict)]

    @staticmethod
    def _parse_message(body: str) -> dict[str, Any] | None:
        try:
            data = json.loads(body)
        except ValueError:
            return None
        message = data.get("message") if isinstance(data, dict) else None
        return message if isinstance(message, dict) else None

    @staticmethod
    def _parse_datacite(body: str) -> dict[str, Any] | None:
        try:
            data = json.loads(body)
        except ValueError:
            return None
        record = data.get("data") if isinstance(data, dict) else None
        attributes = record.get("attributes") if isinstance(record, dict) else None
        return attributes if isinstance(attributes, dict) else None

    def _throttle(self, interval: float) -> None:
        if self._last_request is not None:
            wait = interval - (self._clock() - self._last_request)
            if wait > 0:
                self._sleep(wait)
        self._last_request = self._clock()

    def _backoff_delay(self, attempt: int, response: httpx.Response | None) -> float:
        delay = self._backoff_base * (2**attempt)
        if response is not None:
            retry_after = response.headers.get("Retry-After", "").strip()
            if retry_after.isdigit():
                delay = max(delay, float(retry_after))
        return min(delay, MAX_BACKOFF)

    def _request(
        self, url: str, what: str, params: dict[str, str] | None = None,
        service: str = "Crossref",
    ) -> httpx.Response:
        """GET ``url``, retrying 429/5xx/transport errors. Returns a 200 or 404."""
        last_problem = ""
        hint = ""
        for attempt in range(self._max_retries + 1):
            # The contact address is for Crossref's polite pool; no other service gets it.
            # Read for each attempt: it may be saved while a scan is running.
            address = self._contact.address if service == "Crossref" else ""
            anonymous = service == "Crossref" and not address
            agent = f"{USER_AGENT_PRODUCT} (mailto:{address})" if address else USER_AGENT_PRODUCT
            headers = {"User-Agent": agent, "Accept": "application/json"}
            interval = self._min_interval
            if anonymous:
                interval = max(interval, ANONYMOUS_LOOKUP_INTERVAL if params is None
                               else ANONYMOUS_SEARCH_INTERVAL)
            self._throttle(interval)
            response: httpx.Response | None = None
            try:
                response = self._client.get(url, headers=headers, params=params)
            except httpx.TransportError as exc:
                last_problem = f"{type(exc).__name__}"
                hint = ""
            else:
                status = response.status_code
                if status in (200, 404):
                    if anonymous:
                        self._contact.anonymous_worked()
                    return response
                hint = ANONYMOUS_HINT if anonymous and status in (403, 429) else ""
                if status == 403 and anonymous:
                    self._contact.anonymous_refused()
                if status != 429 and status < 500:
                    raise CrossrefError(f"{service} returned HTTP {status} for {what}{hint}",
                                        transient=status == 403)
                last_problem = f"HTTP {status}"
            if attempt < self._max_retries:
                self._sleep(self._backoff_delay(attempt, response))
        if hint:  # the last answer was 429 and the request carried no address
            self._contact.anonymous_refused()
        raise CrossrefError(
            f"{service} lookup for {what} failed after "
            f"{self._max_retries + 1} attempts (last: {last_problem}){hint}",
            transient=True,
        )
