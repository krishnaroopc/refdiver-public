"""Needs-review UI, manual DOI/URL entry, SSRF-safe page fetch, citation_* parsing.

Fixtures and fakes only: no live network (the page fetcher, resolver and
Crossref lookup are injected; HTTP goes through ``httpx.MockTransport``).
"""

from __future__ import annotations

import contextlib
import ipaddress
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from refdiver import db, review
from refdiver.crossref import CrossrefError, normalize_work
from refdiver.review import (
    FetchedPage,
    ReviewError,
    UnsafeUrlError,
    fetch_page,
    find_candidate,
    is_public_address,
    page_meta_from_html,
)
from refdiver.web import create_app

FIXTURES = Path(__file__).parent / "fixtures"
LECUN = normalize_work(
    json.loads((FIXTURES / "crossref_10_1038_nature14539.json").read_text(encoding="utf-8"))[
        "message"
    ]
)
PBE = normalize_work(
    json.loads((FIXTURES / "crossref_10_1103_PhysRevLett_77_3865.json").read_text(encoding="utf-8"))[
        "message"
    ]
)
BASE = "http://127.0.0.1:8765"
GOOD = {"Origin": BASE}
LECUN_DOI = LECUN["doi"]
PBE_DOI = PBE["doi"]


class FakeLookup:
    """Crossref stand-in: known DOIs, and DOIs that fail."""

    def __init__(self, known: dict[str, dict[str, Any]], failing: set[str] | None = None) -> None:
        self.known = known
        self.failing = failing or set()
        self.calls: list[str] = []

    def lookup_doi(self, doi: str) -> dict[str, Any] | None:
        self.calls.append(doi)
        if doi in self.failing:
            raise CrossrefError("simulated outage")
        return self.known.get(doi)


class FakeFetcher:
    """Page fetcher returning canned HTML per URL; records calls."""

    def __init__(self, pages: dict[str, str]) -> None:
        self.pages = pages
        self.calls: list[str] = []

    def __call__(self, url: str) -> FetchedPage:
        self.calls.append(url)
        if url not in self.pages:
            raise ReviewError("The page answered with HTTP 404", 502)
        return FetchedPage(url=url, text=self.pages[url])


def meta_page(**tags: str | list[str]) -> str:
    """A minimal article page with the given meta tags."""
    lines = []
    for name, value in tags.items():
        for v in value if isinstance(value, list) else [value]:
            lines.append(f'<meta name="{name}" content="{v}">')
    return "<html><head><title>x</title>" + "".join(lines) + "</head><body>hi</body></html>"


# --------------------------------------------------------------------------
# is_public_address / page_meta_from_html
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1", "127.1.2.3", "10.0.0.1", "172.16.5.4", "192.168.0.10", "169.254.169.254",
        "0.0.0.0", "100.64.0.1", "224.0.0.1", "255.255.255.255", "::1", "::", "fe80::1",
        "fc00::1", "fd12:3456::1", "ff02::1", "::ffff:127.0.0.1", "::ffff:10.1.2.3",
        "64:ff9b::7f00:1", "64:ff9b::a00:1", "2002:7f00:1::1", "2002:c0a8:1::1",
    ],
)
def test_non_public_addresses_refused(address: str) -> None:
    assert not is_public_address(ipaddress.ip_address(address))


@pytest.mark.parametrize(
    "address", ["8.8.8.8", "93.184.216.34", "2606:4700:4700::1111", "::ffff:8.8.8.8"]
)
def test_public_addresses_allowed(address: str) -> None:
    assert is_public_address(ipaddress.ip_address(address))


def test_page_meta_full_highwire_page() -> None:
    html = meta_page(
        citation_title="A &amp; B: Things",
        citation_author=["Doe, Jane", "John Q. Smith", "Collaboration"],
        citation_publication_date="2019/03/04",
        citation_journal_title="Journal of Things",
        citation_volume="12",
        citation_issue="3",
        citation_firstpage="100",
        citation_lastpage="110",
        citation_doi="https://doi.org/10.1000/ABC.1",
    )
    meta = page_meta_from_html(html, "https://pub.example/x")
    assert meta == {
        "title": "A & B: Things",
        "authors": [
            {"family": "Doe", "given": "Jane"},
            {"family": "Smith", "given": "John Q."},
            {"family": "Collaboration", "given": ""},
        ],
        "year": 2019,
        "journal": "Journal of Things",
        "volume": "12",
        "issue": "3",
        "pages": "100-110",
        "doi": "10.1000/abc.1",
        "abstract": None,
        "url": "https://pub.example/x",
        "type": None,
    }


def test_page_meta_alternative_doi_tags_and_property_attribute() -> None:
    html = '<meta property="og:x" content="y"><meta name="DC.Identifier" content="doi:10.5555/q">'
    meta = page_meta_from_html(html, "https://p.example/")
    assert meta is not None and meta["doi"] == "10.5555/q" and meta["title"] is None


def test_page_meta_ignores_non_doi_identifier_and_returns_none_without_data() -> None:
    assert page_meta_from_html(meta_page(**{"dc.identifier": "ISSN 1234-5678"}), "u") is None
    assert page_meta_from_html("<html><body>nothing</body></html>", "u") is None
    assert page_meta_from_html("", "u") is None


def test_page_meta_single_page_and_bad_dates() -> None:
    meta = page_meta_from_html(
        meta_page(citation_title="T", citation_firstpage="e123", citation_date="n/a"), "u"
    )
    assert meta["pages"] == "e123" and meta["year"] is None


# --------------------------------------------------------------------------
# fetch_page: SSRF guard
# --------------------------------------------------------------------------


class Net:
    """Fake DNS plus a MockTransport that records every request."""

    def __init__(self, dns: dict[str, list[str]], handler=None) -> None:
        self.dns = dns
        self.requests: list[httpx.Request] = []
        self._handler = handler or (lambda req: httpx.Response(
            200, headers={"content-type": "text/html"}, text="<html></html>"))
        self.client = httpx.Client(
            transport=httpx.MockTransport(self._handle), follow_redirects=False
        )

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self._handler(request)

    def resolve(self, host: str, port: int) -> list[str]:
        if host in self.dns:
            return self.dns[host]
        try:
            ipaddress.ip_address(host)
        except ValueError:
            raise OSError(f"no such host {host}") from None
        return [host]

    def fetch(self, url: str, **kw: Any) -> FetchedPage:
        return fetch_page(url, resolver=self.resolve, client=self.client, **kw)


PUBLIC = {"example.test": ["93.184.216.34"]}


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "ftp://example.test/x",
        "gopher://example.test/",
        "data:text/html,hi",
        "http://user:pw@example.test/",
        "http://user@example.test/",
        "http://example.test:8080/",
        "http://example.test:22/",
        "https://example.test:6379/",
        "http://127.0.0.1/",
        "http://127.0.0.1:80/admin",
        "http://localhost/",
        "http://[::1]/",
        "http://[::ffff:127.0.0.1]/",
        "http://[::ffff:7f00:1]/",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5/",
        "http://192.168.1.1/",
        "http://172.16.0.1/",
        "http://0.0.0.0/",
        "http://100.64.0.1/",
        "http://2130706433/",  # 127.0.0.1 as one integer
        "http://0x7f.0.0.1/",
        "http://017700000001/",
        "http://127.1/",
        "http://internal.test/",  # resolves to a private address
        "http://mixed.test/",  # one public, one private answer
        "http:///nohost",
        "http://example.test/a b",
        "http://example.test/\r\nHost: evil",
        "https://",
        "http://[::1",
    ],
)
def test_unsafe_urls_rejected_without_any_request(url: str) -> None:
    net = Net({**PUBLIC, "localhost": ["127.0.0.1", "::1"], "internal.test": ["10.1.2.3"],
               "mixed.test": ["93.184.216.34", "10.0.0.1"],
               "2130706433": ["127.0.0.1"], "0x7f.0.0.1": ["127.0.0.1"],
               "017700000001": ["127.0.0.1"], "127.1": ["127.0.0.1"]})
    with pytest.raises(ReviewError) as info:
        net.fetch(url)
    assert info.value.status in (400, 502)
    assert net.requests == []


def test_unsafe_url_errors_are_unsafe_url_errors() -> None:
    net = Net(PUBLIC)
    with pytest.raises(UnsafeUrlError):
        net.fetch("http://10.0.0.1/")
    with pytest.raises(UnsafeUrlError):
        net.fetch("ftp://example.test/")


def test_real_resolver_refuses_loopback_literals_offline() -> None:
    """Literals resolve without DNS, so the default resolver is safe to exercise."""
    for url in ("http://127.0.0.1/", "http://[::1]/", "http://2130706433/",
                "http://169.254.169.254/", "http://localhost/"):
        with pytest.raises(ReviewError):
            fetch_page(url, client=httpx.Client(transport=httpx.MockTransport(
                lambda r: pytest.fail("must not connect"))))


def test_fetch_connects_to_the_checked_address_and_sets_host_and_sni() -> None:
    net = Net(PUBLIC)
    page = net.fetch("https://example.test/paper?id=7", user_agent="refdiver-test")
    assert page.url == "https://example.test/paper?id=7"
    (req,) = net.requests
    assert req.url.host == "93.184.216.34" and req.url.scheme == "https"
    assert req.url.port in (None, 443)  # httpx drops a default port
    assert req.url.raw_path == b"/paper?id=7"
    assert req.headers["host"] == "example.test"
    assert req.headers["user-agent"] == "refdiver-test"
    assert req.extensions["sni_hostname"] == "example.test"


def test_fetch_ipv6_literal_public_host_is_bracketed() -> None:
    net = Net({})
    net.fetch("http://[2606:4700:4700::1111]/")
    (req,) = net.requests
    assert req.url.host == "2606:4700:4700::1111"
    assert req.headers["host"] == "[2606:4700:4700::1111]"


def test_redirect_to_private_address_is_blocked_before_connecting() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "http://127.0.0.1:80/admin"})

    net = Net(PUBLIC, handler)
    with pytest.raises(UnsafeUrlError):
        net.fetch("http://example.test/start")
    assert [r.url.host for r in net.requests] == ["93.184.216.34"]  # never the loopback


def test_redirect_to_non_http_scheme_and_internal_name_blocked() -> None:
    for location in ("file:///etc/passwd", "http://internal.test/x", "ftp://example.test/"):
        net = Net({**PUBLIC, "internal.test": ["10.0.0.9"]},
                  lambda req, loc=location: httpx.Response(301, headers={"location": loc}))
        with pytest.raises(UnsafeUrlError):
            net.fetch("http://example.test/")
        assert len(net.requests) == 1


def test_relative_redirects_are_followed_and_re_resolved() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.headers["host"] == "example.test" and req.url.path == "/a":
            return httpx.Response(302, headers={"location": "https://other.test/b"})
        return httpx.Response(200, headers={"content-type": "text/html; charset=utf-8"}, text="ok")

    net = Net({**PUBLIC, "other.test": ["151.101.1.1"]}, handler)
    page = net.fetch("http://example.test/a")
    assert page.url == "https://other.test/b" and page.text == "ok"
    assert [r.url.host for r in net.requests] == ["93.184.216.34", "151.101.1.1"]


def test_redirect_loop_and_missing_location() -> None:
    net = Net(PUBLIC, lambda req: httpx.Response(302, headers={"location": "/again"}))
    with pytest.raises(ReviewError, match="Too many redirects"):
        net.fetch("http://example.test/", max_redirects=3)
    assert len(net.requests) == 4
    net = Net(PUBLIC, lambda req: httpx.Response(302))
    with pytest.raises(ReviewError, match="without a target"):
        net.fetch("http://example.test/")


def test_http_error_and_non_html_content_rejected() -> None:
    net = Net(PUBLIC, lambda req: httpx.Response(404, text="nope"))
    with pytest.raises(ReviewError, match="HTTP 404"):
        net.fetch("http://example.test/")
    net = Net(PUBLIC, lambda req: httpx.Response(
        200, headers={"content-type": "application/pdf"}, content=b"%PDF"))
    with pytest.raises(ReviewError, match="Not an HTML page"):
        net.fetch("http://example.test/x.pdf")


def test_transport_error_becomes_review_error() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("slow", request=req)

    net = Net(PUBLIC, handler)
    with pytest.raises(ReviewError) as info:
        net.fetch("http://example.test/")
    assert info.value.status == 502 and "ConnectTimeout" in str(info.value)


def test_unresolvable_host_is_a_clear_error() -> None:
    net = Net({})
    with pytest.raises(ReviewError, match="Could not resolve"):
        net.fetch("http://nonexistent.test/")


def test_oversized_page_is_truncated_not_read_whole() -> None:
    head = b'<html><head><meta name="citation_title" content="Big One"></head><body>'
    body = head + b"x" * 5_000_000

    net = Net(PUBLIC, lambda req: httpx.Response(
        200, headers={"content-type": "text/html"}, content=body))
    page = net.fetch("http://example.test/", max_bytes=100_000)
    assert len(page.text) == 100_000
    assert page_meta_from_html(page.text, page.url)["title"] == "Big One"


def test_slow_download_hits_the_deadline() -> None:
    ticks = iter(range(0, 1000))

    def chunks():
        for _ in range(50):
            yield b"<p>x</p>"

    net = Net(PUBLIC, lambda req: httpx.Response(
        200, headers={"content-type": "text/html"}, content=chunks()))
    with pytest.raises(ReviewError, match="too long"):
        net.fetch("http://example.test/", deadline_seconds=5, clock=lambda: float(next(ticks)))


def test_charset_from_header_is_used() -> None:
    body = "<p>caf\xe9</p>".encode("latin-1")
    net = Net(PUBLIC, lambda req: httpx.Response(
        200, headers={"content-type": "text/html; charset=ISO-8859-1"}, content=body))
    assert net.fetch("http://example.test/").text == "<p>caf\xe9</p>"
    net = Net(PUBLIC, lambda req: httpx.Response(
        200, headers={"content-type": "text/html; charset=bogus-enc"}, content=b"<p>ok</p>"))
    assert net.fetch("http://example.test/").text == "<p>ok</p>"


# --------------------------------------------------------------------------
# find_candidate
# --------------------------------------------------------------------------


@pytest.fixture
def conn():
    connection = db.open_db(":memory:")
    yield connection
    connection.close()


def test_find_candidate_from_doi_forms(conn) -> None:
    lookup = FakeLookup({LECUN_DOI: LECUN})
    for text in (LECUN_DOI, f"https://doi.org/{LECUN_DOI}", f"doi:{LECUN_DOI.upper()}",
                 f"  {LECUN_DOI}  "):
        cand = find_candidate(conn, text, lookup, FakeFetcher({}))
        assert cand.kind == "crossref" and cand.doi == LECUN_DOI and cand.meta is LECUN


@pytest.mark.parametrize(
    "text,message",
    [
        ("", "Enter a DOI"),
        ("   ", "Enter a DOI"),
        ("hello world", "Not a valid DOI"),
        ("10.12/x", "Not a valid DOI"),  # registrant too short
        ("javascript:alert(1)", "Not a valid DOI"),
        ("x" * 3000, "too long"),
    ],
)
def test_find_candidate_bad_input(conn, text: str, message: str) -> None:
    fetcher = FakeFetcher({})
    with pytest.raises(ReviewError, match=message) as info:
        find_candidate(conn, text, FakeLookup({}), fetcher)
    assert info.value.status == 400 and fetcher.calls == []


def test_find_candidate_unknown_doi_and_outage(conn) -> None:
    with pytest.raises(ReviewError, match="does not know") as info:
        find_candidate(conn, "10.1000/unknown", FakeLookup({}), FakeFetcher({}))
    assert info.value.status == 404
    with pytest.raises(ReviewError, match="could not be reached") as info:
        find_candidate(conn, "10.1000/x", FakeLookup({}, failing={"10.1000/x"}), FakeFetcher({}))
    assert info.value.status == 502


def test_find_candidate_url_uses_citation_doi_then_crossref(conn) -> None:
    url = "https://pub.example/article/1"
    fetcher = FakeFetcher({url: meta_page(citation_doi=LECUN_DOI, citation_title="Ignored")})
    lookup = FakeLookup({LECUN_DOI: LECUN})
    cand = find_candidate(conn, url, lookup, fetcher)
    assert cand.kind == "crossref" and cand.meta is LECUN and lookup.calls == [LECUN_DOI]


def test_find_candidate_url_falls_back_to_page_meta(conn) -> None:
    url = "https://pub.example/no-doi"
    fetcher = FakeFetcher({url: meta_page(
        citation_title="Only The Page", citation_author="Doe, Jane", citation_year="2021")})
    cand = find_candidate(conn, url, FakeLookup({}), fetcher)
    assert cand.kind == "page" and cand.doi is None and cand.source_url == url
    assert cand.meta["title"] == "Only The Page" and cand.meta["year"] == 2021

    # A DOI Crossref does not know: the page's own metadata is used, DOI kept.
    url2 = "https://pub.example/unknown-doi"
    fetcher = FakeFetcher({url2: meta_page(citation_doi="10.9999/nope", citation_title="T")})
    cand = find_candidate(conn, url2, FakeLookup({}), fetcher)
    assert cand.kind == "page" and cand.doi == "10.9999/nope"

    # ... but with no title either there is nothing to offer.
    url3 = "https://pub.example/doi-only"
    fetcher = FakeFetcher({url3: meta_page(citation_doi="10.9999/nope")})
    with pytest.raises(ReviewError, match="does not know"):
        find_candidate(conn, url3, FakeLookup({}), fetcher)


def test_find_candidate_url_errors(conn) -> None:
    url = "https://pub.example/plain"
    with pytest.raises(ReviewError, match="No citation metadata") as info:
        find_candidate(conn, url, FakeLookup({}), FakeFetcher({url: "<html>nothing</html>"}))
    assert info.value.status == 404
    with pytest.raises(ReviewError, match="HTTP 404"):
        find_candidate(conn, "https://pub.example/gone", FakeLookup({}), FakeFetcher({}))


def test_page_lookup_is_cached(conn) -> None:
    url = "https://pub.example/cached"
    fetcher = FakeFetcher({url: meta_page(citation_title="Cached Page")})
    find_candidate(conn, url, FakeLookup({}), fetcher)
    find_candidate(conn, url, FakeLookup({}), fetcher)
    assert fetcher.calls == [url]
    assert review.page_candidate(conn, url).meta["title"] == "Cached Page"
    with pytest.raises(ReviewError, match="expired") as info:
        review.page_candidate(conn, "https://pub.example/never-seen")
    assert info.value.status == 409


# --------------------------------------------------------------------------
# Routes
# --------------------------------------------------------------------------


@pytest.fixture
def env(tmp_path: Path):
    """App with two needs-review items, a matched one, fake Crossref and fetcher."""
    db_path = tmp_path / "lib.sqlite"
    conn = db.open_db(db_path)
    with conn:
        folder = db.get_or_create_folder(conn, "Papers")
        ids = {}
        for key, title, suggested, status in (
            ("a", "Embedded junk title", LECUN_DOI, "needs_review"),
            ("b", "<script>alert(1)</script> Title", None, "needs_review"),
            ("c", "Already fine", None, "matched"),
        ):
            item = db.insert_item(conn, title=title, status=status, suggested_doi=suggested,
                                  authors=[("Embedded", "Author")])
            db.insert_file(conn, rel_path=f"Papers/{key}.pdf", size=1, mtime_ns=1,
                           item_id=item, folder_id=folder)
            ids[key] = item
    conn.close()
    lookup = FakeLookup({LECUN_DOI: LECUN, PBE_DOI: PBE})
    page_url = "https://pub.example/paper"
    fetcher = FakeFetcher({
        page_url: meta_page(citation_title="Page Only Title", citation_author="Roe, Rae",
                            citation_publication_date="2018", citation_journal_title="J. Pages"),
        "https://pub.example/with-doi": meta_page(citation_doi=PBE_DOI),
    })
    app = create_app(
        db_path, mailto="me@example.com",
        lookup_factory=lambda conn: contextlib.nullcontext(lookup), page_fetcher=fetcher,
    )
    client = TestClient(app, base_url=BASE)
    return client, db_path, ids, lookup, fetcher


def item_of(db_path: Path, item_id: int) -> dict[str, Any]:
    conn = db.connect(db_path)
    try:
        return db.get_item(conn, item_id)
    finally:
        conn.close()


def test_review_page_lists_only_needs_review_items_and_escapes(env) -> None:
    client, db_path, ids, *_ = env
    html = client.get("/review").text
    assert "Embedded junk title" in html and "Already fine" not in html
    assert "<script>alert(1)</script>" not in html and "&lt;script&gt;" in html
    assert f"/review/{ids['a']}/accept" in html and f"/review/{ids['b']}/accept" not in html
    assert "Papers/a.pdf" in html and f"https://doi.org/{LECUN_DOI}" in html
    assert "2 item(s) waiting" in html


def test_empty_queue(tmp_path: Path) -> None:
    db_path = tmp_path / "empty.sqlite"
    client = TestClient(create_app(db_path), base_url=BASE)
    assert "Nothing to review." in client.get("/review").text


def test_accept_suggestion_sets_matched_and_clears_suggestion(env) -> None:
    client, db_path, ids, lookup, _ = env
    r = client.post(f"/review/{ids['a']}/accept", headers=GOOD)
    assert r.status_code == 200 and "is now matched" in r.text
    item = item_of(db_path, ids["a"])
    assert item["status"] == "matched" and item["suggested_doi"] is None
    assert item["doi"] == LECUN_DOI and item["title"] == LECUN["title"]
    assert item["year"] == LECUN["year"] and item["journal"] == LECUN["journal"]
    assert [a["family"] for a in item["authors"]] == [a["family"] for a in LECUN["authors"]]
    # Left the queue; the other review item is untouched.
    assert "Embedded junk title" not in client.get("/review").text
    assert item_of(db_path, ids["b"])["status"] == "needs_review"
    # Search index follows the new metadata.
    conn = db.connect(db_path)
    try:
        assert ids["a"] in db.search_items(conn, "Deep learning")
        assert ids["a"] not in db.search_items(conn, "junk")
    finally:
        conn.close()


def test_apply_candidate_stores_article_number(tmp_path: Path) -> None:
    conn = db.open_db(tmp_path / "t.sqlite")
    try:
        with conn:
            item_id = db.insert_item(conn, title="junk", status="needs_review")
        meta = dict(LECUN, pages=None, article_number="e0193972")
        review.apply_candidate(conn, item_id, review.Candidate("crossref", meta, meta["doi"]))
        item = db.get_item(conn, item_id)
        assert item["status"] == "matched" and item["article_number"] == "e0193972"
        assert item["pages"] is None
    finally:
        conn.close()


def test_accept_without_suggestion_or_on_matched_item_or_missing(env) -> None:
    client, db_path, ids, *_ = env
    r = client.post(f"/review/{ids['b']}/accept", headers=GOOD)
    assert r.status_code == 409 and "no suggested DOI" in r.text
    r = client.post(f"/review/{ids['c']}/accept", headers=GOOD)
    assert r.status_code == 409 and "not waiting for review" in r.text
    assert client.post("/review/9999/accept", headers=GOOD).status_code == 404
    assert client.post("/review/abc/accept", headers=GOOD).status_code == 422
    assert item_of(db_path, ids["b"])["status"] == "needs_review"
    assert item_of(db_path, ids["c"])["title"] == "Already fine"


def test_lookup_previews_without_changing_anything(env) -> None:
    client, db_path, ids, *_ = env
    before = item_of(db_path, ids["b"])
    r = client.post(f"/review/{ids['b']}/lookup", data={"query": PBE_DOI}, headers=GOOD)
    assert r.status_code == 200
    assert PBE["title"] in r.text and f'name="doi" value="{PBE_DOI}"' in r.text
    assert "Use this (mark matched)" in r.text
    assert item_of(db_path, ids["b"]) == before


def test_confirm_doi_marks_matched_and_replaces_authors(env) -> None:
    client, db_path, ids, *_ = env
    r = client.post(f"/review/{ids['b']}/confirm", data={"doi": PBE_DOI}, headers=GOOD)
    assert r.status_code == 200 and "is now matched" in r.text
    item = item_of(db_path, ids["b"])
    assert item["status"] == "matched" and item["doi"] == PBE_DOI
    assert item["suggested_doi"] is None and item["title"] == PBE["title"]
    assert item["authors"][0]["family"] == PBE["authors"][0]["family"]


def test_lookup_by_publisher_url_with_citation_doi_then_confirm(env) -> None:
    client, db_path, ids, lookup, fetcher = env
    r = client.post(f"/review/{ids['b']}/lookup",
                    data={"query": "https://pub.example/with-doi"}, headers=GOOD)
    assert r.status_code == 200 and PBE["title"] in r.text and "Crossref" in r.text
    r = client.post(f"/review/{ids['b']}/confirm", data={"doi": PBE_DOI}, headers=GOOD)
    assert r.status_code == 200 and item_of(db_path, ids["b"])["doi"] == PBE_DOI


def test_page_meta_fallback_flow_uses_cached_page(env) -> None:
    client, db_path, ids, lookup, fetcher = env
    url = "https://pub.example/paper"
    r = client.post(f"/review/{ids['b']}/lookup", data={"query": url}, headers=GOOD)
    assert r.status_code == 200
    assert "Page Only Title" in r.text and "no DOI on the page" in r.text
    assert f'name="source_url" value="{url}"' in r.text
    r = client.post(f"/review/{ids['b']}/confirm", data={"source_url": url}, headers=GOOD)
    assert r.status_code == 200
    item = item_of(db_path, ids["b"])
    assert item["status"] == "matched" and item["doi"] is None
    assert item["title"] == "Page Only Title" and item["year"] == 2018
    assert item["journal"] == "J. Pages" and item["url"] == url
    assert item["authors"] == [{"family": "Roe", "given": "Rae"}]
    assert fetcher.calls == [url]  # confirm did not fetch again


def test_confirm_page_meta_not_looked_up_is_refused(env) -> None:
    client, db_path, ids, *_ = env
    r = client.post(f"/review/{ids['b']}/confirm",
                    data={"source_url": "https://pub.example/never"}, headers=GOOD)
    assert r.status_code == 409 and "expired" in r.text
    assert item_of(db_path, ids["b"])["status"] == "needs_review"


def test_confirm_needs_doi_or_url(env) -> None:
    client, _, ids, *_ = env
    r = client.post(f"/review/{ids['b']}/confirm", data={}, headers=GOOD)
    assert r.status_code == 400 and "Nothing to confirm" in r.text


@pytest.mark.parametrize(
    "query,status,message",
    [
        ("not a doi", 400, "Not a valid DOI"),
        ("", 400, "Enter a DOI"),
        ("10.5555/unknown", 404, "does not know the DOI"),
        ("10.7777/outage", 502, "could not be reached"),
        ("https://pub.example/gone", 502, "HTTP 404"),
        ("https://pub.example/plain", 404, "No citation metadata"),
    ],
)
def test_bad_input_errors_are_shown_and_nothing_changes(
    env, query: str, status: int, message: str
) -> None:
    client, db_path, ids, lookup, fetcher = env
    lookup.failing.add("10.7777/outage")
    fetcher.pages["https://pub.example/plain"] = "<html>no meta</html>"
    before = item_of(db_path, ids["b"])
    r = client.post(f"/review/{ids['b']}/lookup", data={"query": query}, headers=GOOD)
    assert r.status_code == status
    assert message in r.text
    assert item_of(db_path, ids["b"]) == before
    assert "<script>alert(1)</script>" not in r.text


def test_ssrf_urls_never_reach_the_real_fetcher_network(tmp_path: Path, monkeypatch) -> None:
    """With the default fetcher, unsafe targets fail before any connection."""
    db_path = tmp_path / "lib.sqlite"
    conn = db.open_db(db_path)
    with conn:
        item = db.insert_item(conn, title="T", status="needs_review")
    conn.close()

    def boom(*args, **kwargs):
        raise AssertionError("network access attempted")

    monkeypatch.setattr(httpx.Client, "stream", boom)  # what fetch_page uses
    client = TestClient(
        create_app(db_path, mailto="me@example.com",
                   lookup_factory=lambda c: contextlib.nullcontext(FakeLookup({}))),
        base_url=BASE,
    )
    cases = {
        "http://127.0.0.1/": "private, local or reserved",
        "http://127.0.0.1:8765/review": "standard web ports",
        "http://127.0.0.1:80/review": "private, local or reserved",
        "http://[::1]/": "private, local or reserved",
        "http://10.0.0.1/": "private, local or reserved",
        "http://localhost/": "private, local or reserved",
        "http://169.254.169.254/latest/meta-data/": "private, local or reserved",
        "http://[::ffff:7f00:1]/": "private, local or reserved",
        "http://2130706433/": "numeric form",
        "http://127.1/": "numeric form",
        "ftp://pub.example/x": "Only http and https",
        "file:///C:/Windows/win.ini": "Only http and https",
        "http://user:pw@pub.example/": "user name or password",
    }
    for url, message in cases.items():
        r = client.post(f"/review/{item}/lookup", data={"query": url}, headers=GOOD)
        assert r.status_code == 400, url
        assert message in r.text, url


def test_accept_matches_even_when_another_item_has_the_doi(env) -> None:
    """Accept never asks again; it says which item has the same DOI."""
    client, db_path, ids, *_ = env
    conn = db.connect(db_path)
    with conn:
        other = db.insert_item(conn, title="Same paper", doi=LECUN_DOI, status="matched")
    conn.close()
    r = client.post(f"/review/{ids['a']}/accept", headers=GOOD)
    assert r.status_code == 200 and 'name="dup_ok"' not in r.text
    assert f"Item {other} has the same DOI" in r.text
    assert item_of(db_path, ids["a"])["status"] == "matched"


def test_lookup_confirm_still_asks_before_a_duplicate_doi(env) -> None:
    client, db_path, ids, *_ = env
    conn = db.connect(db_path)
    with conn:
        other = db.insert_item(conn, title="Same paper", doi=LECUN_DOI, status="matched")
    conn.close()
    r = client.post(f"/review/{ids['a']}/confirm", data={"doi": LECUN_DOI}, headers=GOOD)
    assert r.status_code == 409 and f"Item {other} already has this DOI" in r.text
    assert item_of(db_path, ids["a"])["status"] == "needs_review"
    r = client.post(f"/review/{ids['a']}/confirm", data={"doi": LECUN_DOI, "dup_ok": "yes"}, headers=GOOD)
    assert r.status_code == 200 and item_of(db_path, ids["a"])["status"] == "matched"


def test_crossref_outage_on_accept_changes_nothing(env) -> None:
    client, db_path, ids, lookup, _ = env
    lookup.failing.add(LECUN_DOI)
    r = client.post(f"/review/{ids['a']}/accept", headers=GOOD)
    assert r.status_code == 502 and "could not be reached" in r.text
    item = item_of(db_path, ids["a"])
    assert item["status"] == "needs_review" and item["suggested_doi"] == LECUN_DOI


def test_lookup_routes_503_without_lookups(tmp_path: Path) -> None:
    db_path = tmp_path / "lib.sqlite"
    conn = db.open_db(db_path)
    with conn:
        item = db.insert_item(conn, title="T", status="needs_review")
    conn.close()
    client = TestClient(create_app(db_path), base_url=BASE)
    assert client.get("/review").status_code == 200
    r = client.post(f"/review/{item}/lookup", data={"query": "10.1000/x"}, headers=GOOD)
    assert r.status_code == 503 and "not available" in r.text


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Origin": "null"},
        {"Origin": "http://attacker.example"},
        {"Origin": "http://127.0.0.1:9999"},
        {"Origin": BASE, "Sec-Fetch-Site": "cross-site"},
    ],
)
def test_review_posts_rejected_without_valid_origin(env, headers) -> None:
    client, db_path, ids, lookup, fetcher = env
    before = item_of(db_path, ids["a"])
    for path, data in (
        (f"/review/{ids['a']}/accept", {}),
        (f"/review/{ids['a']}/lookup", {"query": PBE_DOI}),
        (f"/review/{ids['a']}/confirm", {"doi": PBE_DOI}),
    ):
        assert client.post(path, data=data, headers=headers).status_code == 403
    assert item_of(db_path, ids["a"]) == before
    assert lookup.calls == [] and fetcher.calls == []


def test_review_page_rejects_foreign_host(env) -> None:
    client, *_ = env
    assert client.get("/review", headers={"Host": "attacker.example"}).status_code == 400


def test_new_doi_clears_fields_the_new_record_lacks(tmp_path) -> None:
    conn = db.open_db(":memory:")
    try:
        with conn:
            item = db.insert_item(
                conn, title="Old", year=2001, journal="Old J", volume="1", issue="2",
                pages="3-4", article_number="e5", doi="10.1000/old", abstract="Old abstract.",
                status="matched",
            )
        bare = review.Candidate("crossref", meta={**LECUN, "volume": None, "issue": None, "pages": None,
                               "article_number": None, "abstract": None}, doi=LECUN_DOI)
        review.apply_to_item(conn, item, bare)
        got = db.get_item(conn, item)
        assert got["doi"] == LECUN_DOI and got["title"] == LECUN["title"]
        assert [got[k] for k in ("volume", "issue", "pages", "article_number", "abstract")] == [None] * 5

        # Same DOI again: what the record lacks stays as it is.
        with conn:
            db.update_item(conn, item, abstract="Kept.")
        review.apply_to_item(conn, item, bare)
        assert db.get_item(conn, item)["abstract"] == "Kept."
    finally:
        conn.close()
