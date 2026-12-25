"""arXiv papers: stamp and identifier parsing, DataCite lookup, matching, duplicates (no network)."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from refdiver import arxiv, db, duplicates, review
from refdiver.crossref import CrossrefClient, CrossrefError, normalize_datacite
from refdiver.extract import extract_pdf
from refdiver.matchcheck import title_letters_in_text
from refdiver.pipeline import run_pipeline
from tests.pdfmaker import lines_page, write_pdf

DOI = "10.48550/arxiv.1706.03762"
TITLE = "Attention Is All You Need"
STAMP = "arXiv:1706.03762v7 [cs.CL] 2 Aug 2023"
ATTRIBUTES = {
    "doi": DOI,
    "creators": [
        {"name": "Vaswani, Ashish", "nameType": "Personal", "givenName": "Ashish",
         "familyName": "Vaswani"},
        {"name": "Shazeer, Noam"},
        {"name": "Some Collaboration", "nameType": "Organizational"},
    ],
    "titles": [{"title": "Ein Titel", "titleType": "TranslatedTitle"}, {"title": TITLE}],
    "publicationYear": 2017,
    "descriptions": [{"description": "10 pages", "descriptionType": "Other"},
                     {"description": "The dominant\n models.", "descriptionType": "Abstract"}],
    "url": "https://arxiv.org/abs/1706.03762",
}


class Server:
    """Crossref knows nothing; DataCite knows ``DOI`` (or answers ``status``)."""

    def __init__(self, status: int = 200) -> None:
        self.status = status
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host == "api.datacite.org":
            if self.status == 200:
                return httpx.Response(200, json={"data": {"attributes": ATTRIBUTES}})
            return httpx.Response(self.status, text="{}")
        if request.url.path == "/works":  # title search
            return httpx.Response(200, json={"message": {"items": []}})
        return httpx.Response(404, text="Resource not found.")

    def client(self, conn) -> CrossrefClient:
        http = httpx.Client(transport=httpx.MockTransport(self))
        return CrossrefClient(conn, "tester@example.org", client=http, sleep=lambda _s: None)


@pytest.fixture
def conn():
    connection = db.open_db(":memory:")
    yield connection
    connection.close()


@pytest.mark.parametrize("text, expected", [
    (STAMP, [DOI]),
    ("arXiv:hep-th/9711200v3  22 Jan 1998", ["10.48550/arxiv.hep-th/9711200"]),
    ("arXiv:math.GT/0309136v1  [math.GT]  8 Sep 2003", ["10.48550/arxiv.math/0309136"]),
    ("arXiv:0704.0001v2 [hep-ph] 24 Jul 2007", ["10.48550/arxiv.0704.0001"]),
    ("arXiv:2301.00001v1 [cond-mat.mtrl-sci] 21 Dec 2022", ["10.48550/arxiv.2301.00001"]),
    # References to other papers, not stamps:
    ("[3] A. Author. arXiv:1512.03385, 2015.", []),
    ("[3] A. Author. arXiv: 1512.03385 [cs.CV].", []),
    ("arXiv preprint arXiv:1512.03385v1 (2015)", []),
])
def test_stamp_dois(text: str, expected: list[str]) -> None:
    assert arxiv.find_stamp_dois(text) == expected


@pytest.mark.parametrize("text, expected", [
    ("1706.03762", DOI),
    ("arXiv:1706.03762v7", DOI),
    (" https://arxiv.org/abs/1706.03762v5 ", DOI),
    ("arxiv.org/pdf/1706.03762v5.pdf", DOI),
    ("https://arxiv.org/abs/hep-th/9711200", "10.48550/arxiv.hep-th/9711200"),
    ("https://example.org/abs/1706.03762", None),
    ("10.1000/xyz", None),
    ("hello", None),
])
def test_typed_reference(text: str, expected: str | None) -> None:
    assert arxiv.parse_reference(text) == expected


def test_canonical_doi_drops_only_an_arxiv_version() -> None:
    assert arxiv.canonical_doi("10.48550/arXiv.1706.03762v2") == DOI
    assert arxiv.canonical_doi("10.1000/abc.v2") == "10.1000/abc.v2"


def test_normalize_datacite() -> None:
    work = normalize_datacite(ATTRIBUTES)
    assert work["title"] == TITLE and work["year"] == 2017 and work["doi"] == DOI
    assert work["authors"] == [
        {"family": "Vaswani", "given": "Ashish"},
        {"family": "Shazeer", "given": "Noam"},
        {"family": "Some Collaboration", "given": ""},
    ]
    assert work["journal"] == "arXiv" and work["type"] == "posted-content"
    assert work["abstract"] == "The dominant models."
    empty = normalize_datacite({})
    assert empty["title"] is None and empty["year"] is None and empty["authors"] == []


def test_lookup_asks_datacite_once_without_the_contact_address(conn) -> None:
    server = Server()
    client = server.client(conn)
    for doi in ("10.48550/arXiv.1706.03762", "https://doi.org/10.48550/arXiv.1706.03762v3"):
        assert client.lookup_doi(doi)["title"] == TITLE
    assert [r.url.host for r in server.requests] == ["api.datacite.org"]
    assert "tester@example.org" not in str(server.requests[0].headers)


def test_old_crossref_404_does_not_hide_the_paper(conn) -> None:
    db.cache_put(conn, "crossref", DOI, "Resource not found.", 404)  # cached by an older version
    conn.commit()
    assert Server().client(conn).lookup_doi(DOI)["title"] == TITLE


def test_datacite_not_found_and_failure(conn) -> None:
    missing = Server(404)
    client = missing.client(conn)
    assert client.lookup_doi(DOI) is None and client.lookup_doi(DOI) is None
    assert len(missing.requests) == 1  # the 404 is cached
    with pytest.raises(CrossrefError, match="DataCite") as failed:
        Server(503).client(conn).lookup_doi("10.48550/arXiv.2301.00001")
    assert failed.value.transient


def _pdf(path: Path, *body: str, metadata: dict[str, str] | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    write_pdf(path, [lines_page(body)], metadata=metadata)
    return path


def test_extract_uses_the_stamp_after_a_labeled_doi(tmp_path: Path) -> None:
    pdf = _pdf(tmp_path / "a.pdf", TITLE, "see 10.1000/cited", STAMP, "doi:10.1000/published",
               metadata={"title": STAMP})
    result = extract_pdf(pdf)
    assert result.dois == ["10.1000/published", DOI, "10.1000/cited"]
    assert result.title is None
    assert not any("arxiv" in guess.lower() for guess in result.title_guesses)


def test_spaceless_title_run() -> None:
    title = "The Large N Limit of Superconformal Field Theories"
    assert title_letters_in_text(title, "x TheLargeNLimitofSuperconformalfield theories y")
    assert not title_letters_in_text(title, "TheLargeNLimitofOtherfield theories")
    assert not title_letters_in_text("Editorial", "Editorial")


def test_two_versions_match_and_are_listed_as_duplicates(conn, tmp_path: Path) -> None:
    _pdf(tmp_path / "P" / "v5.pdf", TITLE, "Ashish Vaswani", "arXiv:1706.03762v5 [cs.CL] 6 Dec 2017")
    _pdf(tmp_path / "P" / "v7.pdf", TITLE, "Ashish Vaswani", "Revised.", STAMP)
    result = run_pipeline(conn, tmp_path, ["P"], Server().client(conn))
    assert result.matched == ["P/v5.pdf"] and result.needs_review == ["P/v7.pdf"]
    (cluster,) = duplicates.find_clusters(conn)
    assert len(cluster.members) == 2
    assert cluster.tiers == ["suggested_doi"] and cluster.confidence == "low"


def _file(conn, name: str, **fields) -> int:
    with conn:
        item = db.insert_item(conn, authors=[], **fields)
        return db.insert_file(conn, rel_path=name, size=1000, mtime_ns=1, item_id=item,
                              folder_id=db.get_or_create_folder(conn, ""))


def test_suggested_doi_duplicates(conn) -> None:
    a = _file(conn, "a.pdf", doi="10.1000/x", status="matched")
    b = _file(conn, "b.pdf", suggested_doi="10.1000/X", status="needs_review")
    c = _file(conn, "c.pdf", suggested_doi="10.1000/y", status="needs_review")
    d = _file(conn, "d.pdf", suggested_doi="10.1000/y", status="needs_review")
    _file(conn, "a_si.pdf", suggested_doi="10.1000/x", status="needs_review")  # names its article
    _file(conn, "e.pdf", doi="10.1000/z", suggested_doi="10.1000/x", status="matched")
    clusters = duplicates.find_clusters(conn)
    assert sorted(cl.file_ids for cl in clusters) == [[a, b], [c, d]]
    assert {cl.confidence for cl in clusters} == {"low"}  # nothing is pre-ticked for removal


def test_review_accepts_an_arxiv_url_and_names_the_service(conn) -> None:
    def no_fetch(url: str):
        raise AssertionError("the page must not be fetched")

    url = "https://arxiv.org/abs/1706.03762v7"
    candidate = review.find_candidate(conn, url, Server().client(conn), no_fetch)
    assert candidate.kind == "crossref" and candidate.doi == DOI
    json.dumps(candidate.meta)
    with pytest.raises(review.ReviewError, match="DataCite does not know"):
        review.find_candidate(conn, "arXiv:2301.00001", Server(404).client(conn), no_fetch)
