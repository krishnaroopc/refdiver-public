"""Tests for refdiver.crossref. No live network: httpx.MockTransport + fixtures.

Fixtures in tests/fixtures/: ``crossref_10_*.json`` and ``crossref_not_found.txt``
are recorded Crossref responses; ``crossref_synthetic_*.json`` are hand-written.
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from refdiver import crossref, db
from refdiver.contact import Contact
from refdiver.crossref import (
    CrossrefClient,
    CrossrefError,
    normalize_doi,
    normalize_work,
)

FIXTURES = Path(__file__).parent / "fixtures"
LECUN_DOI = "10.1038/nature14539"
LECUN = FIXTURES / "crossref_10_1038_nature14539.json"
PBE = FIXTURES / "crossref_10_1103_PhysRevLett_77_3865.json"
NOT_FOUND = FIXTURES / "crossref_not_found.txt"
MESSY = FIXTURES / "crossref_synthetic_messy.json"
SPARSE = FIXTURES / "crossref_synthetic_sparse.json"
MAILTO = "tester@example.org"


class FakeCrossref:
    """MockTransport handler that replays queued responses and records requests."""

    def __init__(self, *responses: httpx.Response | Exception) -> None:
        self.queue = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if not self.queue:
            raise AssertionError(f"Unexpected extra HTTP call: {request.url}")
        item = self.queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def ok(path: Path) -> httpx.Response:
    return httpx.Response(200, content=path.read_bytes(), headers={"content-type": "application/json"})


def status(code: int, **headers: str) -> httpx.Response:
    return httpx.Response(code, text="x", headers=headers)


class Env:
    def __init__(self, *responses: httpx.Response | Exception, **kwargs) -> None:
        self.conn = db.open_db(":memory:")
        self.fake = FakeCrossref(*responses)
        self.sleeps: list[float] = []
        self.now = 0.0

        def sleep(seconds: float) -> None:
            self.sleeps.append(seconds)
            self.now += seconds

        self.http = httpx.Client(transport=httpx.MockTransport(self.fake))
        kwargs.setdefault("sleep", sleep)
        kwargs.setdefault("clock", lambda: self.now)
        self.crossref = CrossrefClient(self.conn, MAILTO, client=self.http, **kwargs)

    def close(self) -> None:
        self.http.close()
        self.conn.close()


@pytest.fixture
def make_env():
    envs: list[Env] = []

    def factory(*responses: httpx.Response | Exception, **kwargs) -> Env:
        env = Env(*responses, **kwargs)
        envs.append(env)
        return env

    yield factory
    for env in envs:
        env.close()


# --- DOI handling ----------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        "10.1038/NATURE14539",
        " doi:10.1038/nature14539 ",
        "https://doi.org/10.1038/nature14539",
        "http://dx.doi.org/10.1038/nature14539",
    ],
)
def test_normalize_doi(raw: str) -> None:
    assert normalize_doi(raw) == "10.1038/nature14539"


@pytest.mark.parametrize("raw", ["", "nature14539", "11.1234/abc", "10.12/abc", "10.1234/"])
def test_normalize_doi_rejects(raw: str) -> None:
    with pytest.raises(ValueError):
        normalize_doi(raw)


def test_invalid_doi_makes_no_request(make_env) -> None:
    env = make_env()
    with pytest.raises(ValueError):
        env.crossref.lookup_doi("not a doi")
    assert env.fake.requests == []


def anonymous(env: Env, config_path: Path | None = Path("x.toml"), **kwargs) -> Contact:
    """Give ``env`` a client without a contact address; returns its ``Contact``."""
    contact = Contact("", config_path)
    env.crossref = CrossrefClient(env.conn, contact, client=env.http, sleep=env.sleeps.append,
                                  clock=lambda: 0.0, **kwargs)
    return contact


def test_works_without_a_contact_address(make_env) -> None:
    env = make_env(ok(LECUN), status(404))
    contact = anonymous(env)
    assert env.crossref.lookup_doi(LECUN_DOI)["doi"] == LECUN_DOI
    assert env.crossref.lookup_doi("10.1234/none") is None
    assert [r.headers["User-Agent"] for r in env.fake.requests] == ["refdiver/0.1"] * 2
    assert env.sleeps == [0.25] and contact.wanted is False


def test_anonymous_title_searches_are_spaced_a_second_apart(make_env) -> None:
    body = {"message": {"items": []}}
    env = make_env(httpx.Response(200, json=body), httpx.Response(200, json=body))
    anonymous(env)
    env.crossref.search_title("one")
    env.crossref.search_title("two")
    assert env.sleeps == [1.1]


def test_address_is_wanted_only_after_every_retry_was_rate_limited(make_env) -> None:
    env = make_env(status(429), ok(LECUN), status(429), status(429), ok(LECUN))
    contact = anonymous(env, max_retries=1)
    env.crossref.lookup_doi(LECUN_DOI)  # a 429, then an answer: nothing to ask for
    assert contact.wanted is False
    with pytest.raises(CrossrefError, match="mailto") as info:
        env.crossref.lookup_doi_fresh(LECUN_DOI)
    assert info.value.transient and contact.wanted is True
    env.crossref.lookup_doi_fresh(LECUN_DOI)  # Crossref answers again: stop asking
    assert contact.wanted is False


def test_anonymous_block_is_transient_and_wants_an_address(make_env) -> None:
    env = make_env(status(403))
    contact = anonymous(env)
    with pytest.raises(CrossrefError, match="403") as info:
        env.crossref.lookup_doi(LECUN_DOI)
    assert info.value.transient and contact.wanted is True and env.sleeps == []


@pytest.mark.parametrize("answers", [
    [status(500)] * 2, [httpx.ConnectError("down")] * 2, [status(429), status(503)], [status(400)]])
def test_other_failures_never_want_an_address(make_env, answers) -> None:
    env = make_env(*answers)
    contact = anonymous(env, max_retries=1)
    with pytest.raises(CrossrefError) as info:
        env.crossref.lookup_doi(LECUN_DOI)
    assert contact.wanted is False and "mailto" not in str(info.value)


def test_datacite_limits_do_not_want_an_address(make_env) -> None:
    env = make_env(status(429))
    contact = anonymous(env, max_retries=0)
    with pytest.raises(CrossrefError):
        env.crossref.lookup_doi("10.48550/arXiv.1706.03762")
    assert contact.wanted is False


def test_rate_limit_with_an_address_asks_for_nothing(make_env) -> None:
    env = make_env(status(429), max_retries=0)
    with pytest.raises(CrossrefError) as info:
        env.crossref.lookup_doi(LECUN_DOI)
    assert "mailto" not in str(info.value)


def test_saved_address_is_used_by_a_client_that_already_exists(make_env, tmp_path: Path) -> None:
    config = tmp_path / "config.local.toml"
    config.write_text(f"onedrive_root = '{tmp_path}'\nwatched_folders = []\n", encoding="utf-8")
    env = make_env(ok(LECUN), ok(LECUN))
    contact = anonymous(env, config)
    env.crossref.lookup_doi(LECUN_DOI)
    contact.save(MAILTO)
    env.crossref.lookup_doi_fresh(LECUN_DOI)
    assert [r.headers["User-Agent"] for r in env.fake.requests] == [
        "refdiver/0.1", f"refdiver/0.1 (mailto:{MAILTO})"]


# --- successful lookup and normalisation -----------------------------------


def test_lookup_normalises_recorded_response(make_env) -> None:
    env = make_env(ok(LECUN))
    work = env.crossref.lookup_doi("https://doi.org/10.1038/nature14539")
    assert work["title"] == "Deep learning"
    assert [a["family"] for a in work["authors"]] == ["LeCun", "Bengio", "Hinton"]
    assert work["authors"][0] == {"family": "LeCun", "given": "Yann"}
    assert work["year"] == 2015
    assert work["journal"] == "Nature"
    assert work["volume"] == "521"
    assert work["issue"] == "7553"
    assert work["pages"] == "436-444"
    assert work["doi"] == "10.1038/nature14539"
    assert work["url"] == "https://doi.org/10.1038/nature14539"
    assert work["type"] == "journal-article"
    assert set(work) == {
        "title", "authors", "year", "journal", "volume", "issue", "pages",
        "article_number", "doi", "abstract", "url", "type",
    }
    assert work["article_number"] is None  # this journal pages its articles


def test_request_url_and_user_agent(make_env) -> None:
    env = make_env(ok(PBE))
    env.crossref.lookup_doi("10.1103/PhysRevLett.77.3865")
    (request,) = env.fake.requests
    assert request.url.host == "api.crossref.org"
    assert request.url.path == "/works/10.1103/physrevlett.77.3865"
    assert f"mailto:{MAILTO}" in request.headers["user-agent"]
    assert request.headers["user-agent"].startswith("refdiver/")


def test_second_recorded_fixture_year_and_title(make_env) -> None:
    env = make_env(ok(PBE))
    work = env.crossref.lookup_doi("10.1103/PhysRevLett.77.3865")
    assert work["title"] == "Generalized Gradient Approximation Made Simple"
    assert work["authors"][0] == {"family": "Perdew", "given": "John P."}
    assert work["year"] == 1996


def test_messy_record_is_cleaned(make_env) -> None:
    env = make_env(ok(MESSY))
    work = env.crossref.lookup_doi("10.5555/messy.1")
    assert work["title"] == "A study of things"  # whitespace collapsed, ALL CAPS fixed
    assert work["year"] == 2020  # falls past [[None]] issued date
    assert work["abstract"] == "We study & report things."
    assert work["authors"] == [
        {"family": "Smith", "given": "John"},
        {"family": "The Consortium", "given": ""},  # organisation
        {"family": "O'Neil-Lovelace", "given": "Ada"},
    ]  # entries without a family/name are dropped
    assert work["doi"] == "10.5555/messy.1"


def test_missing_title_and_authors(make_env) -> None:
    env = make_env(ok(SPARSE))
    work = env.crossref.lookup_doi("10.5555/sparse.1")
    assert work["title"] is None
    assert work["authors"] == []
    assert work["year"] is None
    assert work["journal"] is None
    assert work["abstract"] is None
    assert work["type"] == "other"


def test_normalize_work_handles_empty_and_odd_values() -> None:
    work = normalize_work({"title": [], "author": "oops", "issued": {"date-parts": []}})
    assert work["title"] is None
    assert work["authors"] == []
    assert work["year"] is None
    assert normalize_work({"title": ["Mixed Case DNA"]})["title"] == "Mixed Case DNA"


def test_sici_doi_keeps_its_angle_brackets() -> None:
    doi = "10.1002/(SICI)1097-4628(19970425)64:4<803::AID-APP20>3.0.CO;2-T"
    assert normalize_work({"DOI": f" {doi} "})["doi"] == doi.lower()


def _dates(**fields: int) -> dict:
    return {f.replace("_", "-"): {"date-parts": [[y]]} for f, y in fields.items()}


@pytest.mark.parametrize(
    ("dates", "year"),
    [
        # Online first in 2019, in an issue in 2020: the print year is used.
        (_dates(issued=2019, published_print=2020, published_online=2019), 2020),
        # Online-only: no print date, so issued.
        (_dates(issued=2019, published_online=2019), 2019),
        (_dates(published_online=2018), 2018),
        (_dates(created=2017), 2017),
    ],
)
def test_year_prefers_the_print_year(dates: dict, year: int) -> None:
    assert normalize_work(dates)["year"] == year


# --- caching ---------------------------------------------------------------


def test_raw_response_is_cached_unmodified(make_env) -> None:
    env = make_env(ok(LECUN))
    env.crossref.lookup_doi("10.1038/nature14539")
    row = db.cache_get(env.conn, "crossref", "10.1038/nature14539")
    assert row["http_status"] == 200
    assert row["response"] == LECUN.read_text(encoding="utf-8")


def test_cache_hit_makes_no_http_call(make_env) -> None:
    env = make_env(ok(LECUN))  # only one response queued
    first = env.crossref.lookup_doi("10.1038/nature14539")
    second = env.crossref.lookup_doi("DOI:10.1038/NATURE14539")  # same key after normalising
    assert second == first
    assert len(env.fake.requests) == 1


def test_cache_survives_new_client(make_env) -> None:
    env = make_env(ok(LECUN))
    env.crossref.lookup_doi("10.1038/nature14539")
    other = CrossrefClient(env.conn, MAILTO, client=env.http, sleep=lambda s: None)
    assert other.lookup_doi("10.1038/nature14539")["title"] == "Deep learning"
    assert len(env.fake.requests) == 1


def test_corrupt_cache_row_is_refetched(make_env) -> None:
    env = make_env(ok(LECUN))
    with env.conn:
        db.cache_put(env.conn, "crossref", "10.1038/nature14539", "<html>oops", 200)
    assert env.crossref.lookup_doi("10.1038/nature14539")["title"] == "Deep learning"
    assert len(env.fake.requests) == 1


# --- 404 -------------------------------------------------------------------


def test_404_returns_none_and_is_cached(make_env) -> None:
    env = make_env(httpx.Response(404, content=NOT_FOUND.read_bytes()))
    assert env.crossref.lookup_doi("10.9999/definitely-not-a-real-doi") is None
    row = db.cache_get(env.conn, "crossref", "10.9999/definitely-not-a-real-doi")
    assert row["http_status"] == 404
    assert row["response"] == NOT_FOUND.read_text(encoding="utf-8")
    # Repeat within the TTL: no further request (queue is empty, so a call would fail).
    assert env.crossref.lookup_doi("10.9999/definitely-not-a-real-doi") is None
    assert len(env.fake.requests) == 1
    assert env.sleeps == []  # 404 is not retried


def test_expired_404_is_requeried(make_env) -> None:
    env = make_env(ok(LECUN), negative_ttl_seconds=60)
    with env.conn:
        db.cache_put(env.conn, "crossref", "10.1038/nature14539", "Resource not found.", 404)
        env.conn.execute("UPDATE api_cache SET fetched_at = '2000-01-01T00:00:00Z'")
    assert env.crossref.lookup_doi("10.1038/nature14539")["title"] == "Deep learning"
    assert len(env.fake.requests) == 1
    assert db.cache_get(env.conn, "crossref", "10.1038/nature14539")["http_status"] == 200


# --- retry / backoff / rate limit ------------------------------------------


def test_429_then_success_backs_off(make_env) -> None:
    env = make_env(status(429), status(503), ok(LECUN), min_interval=0)
    assert env.crossref.lookup_doi("10.1038/nature14539")["title"] == "Deep learning"
    assert len(env.fake.requests) == 3
    assert env.sleeps == [1.0, 2.0]  # exponential: base * 2**attempt


def test_retry_after_header_is_honoured_and_capped(make_env) -> None:
    env = make_env(status(429, **{"Retry-After": "7"}), status(429, **{"Retry-After": "9999"}),
                   ok(LECUN), min_interval=0)
    env.crossref.lookup_doi("10.1038/nature14539")
    assert env.sleeps == [7.0, 60.0]


def test_gives_up_after_retry_limit_and_caches_nothing(make_env) -> None:
    env = make_env(*[status(500)] * 3, max_retries=2, min_interval=0)
    with pytest.raises(CrossrefError, match="3 attempts"):
        env.crossref.lookup_doi("10.1038/nature14539")
    assert len(env.fake.requests) == 3
    assert env.sleeps == [1.0, 2.0]  # no sleep after the final attempt
    assert db.cache_get(env.conn, "crossref", "10.1038/nature14539") is None


def test_transport_error_is_retried(make_env) -> None:
    env = make_env(httpx.ConnectError("boom"), ok(LECUN), min_interval=0)
    assert env.crossref.lookup_doi("10.1038/nature14539") is not None
    assert len(env.fake.requests) == 2


def test_other_4xx_fails_without_retry(make_env) -> None:
    env = make_env(status(400))
    with pytest.raises(CrossrefError, match="HTTP 400"):
        env.crossref.lookup_doi("10.1038/nature14539")
    assert len(env.fake.requests) == 1
    assert db.cache_get(env.conn, "crossref", "10.1038/nature14539") is None


def test_unusable_200_body_is_not_cached(make_env) -> None:
    env = make_env(httpx.Response(200, text="<html>maintenance</html>"))
    with pytest.raises(CrossrefError):
        env.crossref.lookup_doi("10.1038/nature14539")
    assert db.cache_get(env.conn, "crossref", "10.1038/nature14539") is None


def test_requests_are_spaced_by_min_interval(make_env) -> None:
    env = make_env(ok(LECUN), ok(PBE), min_interval=0.5)
    env.crossref.lookup_doi("10.1038/nature14539")
    env.crossref.lookup_doi("10.1103/PhysRevLett.77.3865")
    assert env.sleeps == [0.5]  # nothing before the first request, full gap before the second


def test_cache_hits_do_not_consume_rate_limit(make_env) -> None:
    env = make_env(ok(LECUN), min_interval=0.5)
    env.crossref.lookup_doi("10.1038/nature14539")
    env.crossref.lookup_doi("10.1038/nature14539")
    assert env.sleeps == []


def test_owned_client_is_closed() -> None:
    conn = db.open_db(":memory:")
    with CrossrefClient(conn, MAILTO) as crossref:
        http = crossref._client
        assert not http.is_closed
    assert http.is_closed
    conn.close()


def test_injected_client_is_not_closed(make_env) -> None:
    env = make_env()
    env.crossref.close()
    assert not env.http.is_closed


def test_normalize_work_keeps_article_number() -> None:
    """Crossref ``article-number`` (PLoS, APS, Nat. Commun. ...) is not dropped."""
    work = normalize_work({"title": ["T"], "article-number": " e0193972 ", "volume": "13"})
    assert work["article_number"] == "e0193972"
    assert work["pages"] is None
    assert normalize_work({"title": ["T"]})["article_number"] is None


# --- title search ----------------------------------------------------------


def _search_response(*items: dict) -> httpx.Response:
    import json

    body = {"status": "ok", "message": {"total-results": len(items), "items": list(items)}}
    return httpx.Response(200, text=json.dumps(body), headers={"content-type": "application/json"})


_ITEM_A = {
    "DOI": "10.1038/NATURE14539", "title": ["Deep learning"], "type": "journal-article",
    "score": 98.5, "author": [{"given": "Yann", "family": "LeCun"}],
    "container-title": ["Nature"], "issued": {"date-parts": [[2015, 5]]},
}
_ITEM_B = {"DOI": "10.1/b", "title": ["<i>Other</i> paper"], "type": "posted-content", "score": 40}


def test_search_title_normalises_results(make_env) -> None:
    env = make_env(_search_response(_ITEM_A, _ITEM_B))
    works = env.crossref.search_title("Deep learning")
    assert [w["doi"] for w in works] == ["10.1038/nature14539", "10.1/b"]
    assert works[0]["type"] == "journal-article"
    assert works[0]["score"] == 98.5
    assert works[0]["year"] == 2015
    assert works[0]["authors"] == [{"family": "LeCun", "given": "Yann"}]
    assert works[1]["title"] == "Other paper"
    assert env.fake.requests[0].headers["User-Agent"] == f"refdiver/0.1 (mailto:{MAILTO})"


def test_search_title_empty_result(make_env) -> None:
    env = make_env(_search_response())
    assert env.crossref.search_title("zzz no such paper") == []


def test_search_title_blank_makes_no_request(make_env) -> None:
    env = make_env()
    assert env.crossref.search_title("   ") == []
    assert env.fake.requests == []


def test_search_title_cache_hit_makes_no_http_call(make_env) -> None:
    env = make_env(_search_response(_ITEM_A))
    first = env.crossref.search_title("Deep  Learning", author="LeCun")
    second = env.crossref.search_title("deep learning", author=" lecun ")
    assert first == second
    assert len(env.fake.requests) == 1
    row = db.cache_get(env.conn, "crossref_title", "v1|rows=5|deep learning|lecun")
    assert row is not None and row["http_status"] == 200


def test_search_title_empty_result_is_cached(make_env) -> None:
    env = make_env(_search_response())
    env.crossref.search_title("nothing")
    assert env.crossref.search_title("nothing") == []
    assert len(env.fake.requests) == 1


def test_search_title_cache_key_depends_on_author_and_rows(make_env) -> None:
    env = make_env(_search_response(_ITEM_A), _search_response(_ITEM_B), _search_response(_ITEM_A),
                   min_interval=0)
    env.crossref.search_title("t")
    env.crossref.search_title("t", author="Smith")
    env.crossref.search_title("t", rows=3)
    assert len(env.fake.requests) == 3


def test_search_title_query_params_are_encoded(make_env) -> None:
    env = make_env(_search_response())
    env.crossref.search_title("A & B: x=y? é", author="O'Brien, J.")
    url = env.fake.requests[0].url
    assert url.path == "/works"
    assert url.params["query.bibliographic"] == "A & B: x=y? é"
    assert url.params["query.author"] == "O'Brien, J."
    assert url.params["rows"] == "5"
    select = url.params["select"].split(",")
    for field in ("DOI", "title", "author", "issued", "container-title", "volume", "issue", "page",
                  "article-number", "abstract", "URL", "type", "score"):
        assert field in select
    raw = str(url)
    assert " " not in raw and "&B" not in raw  # the ampersand in the title is percent-encoded


def test_search_title_omits_author_param_when_absent(make_env) -> None:
    env = make_env(_search_response())
    env.crossref.search_title("t")
    assert "query.author" not in env.fake.requests[0].url.params


@pytest.mark.parametrize("asked,sent", [(500, "20"), (0, "1"), (-3, "1"), (7, "7")])
def test_search_title_rows_are_capped(make_env, asked: int, sent: str) -> None:
    env = make_env(_search_response())
    env.crossref.search_title("t", rows=asked)
    assert env.fake.requests[0].url.params["rows"] == sent


def test_search_title_429_5xx_backoff(make_env) -> None:
    env = make_env(status(429), status(503), _search_response(_ITEM_A), min_interval=0)
    assert len(env.crossref.search_title("t")) == 1
    assert env.sleeps == [1.0, 2.0]


def test_search_title_gives_up_and_caches_nothing(make_env) -> None:
    env = make_env(*[status(500)] * 2, max_retries=1, min_interval=0)
    with pytest.raises(CrossrefError, match="2 attempts"):
        env.crossref.search_title("t")
    assert env.conn.execute("SELECT COUNT(*) FROM api_cache").fetchone()[0] == 0


def test_search_title_other_4xx_and_bad_body_raise_uncached(make_env) -> None:
    env = make_env(status(400), httpx.Response(200, text="<html>"), httpx.Response(404, text="x"),
                   min_interval=0)
    for _ in range(3):
        with pytest.raises(CrossrefError):
            env.crossref.search_title("t")
    assert env.conn.execute("SELECT COUNT(*) FROM api_cache").fetchone()[0] == 0


def test_search_title_corrupt_cache_row_is_refetched(make_env) -> None:
    env = make_env(_search_response(_ITEM_A))
    with env.conn:
        db.cache_put(env.conn, "crossref_title", "v1|rows=5|t|", "not json", 200)
    assert len(env.crossref.search_title("t")) == 1
    assert len(env.fake.requests) == 1


def test_search_title_transport_error_is_retried(make_env) -> None:
    env = make_env(httpx.ConnectError("boom"), _search_response(_ITEM_A), min_interval=0)
    assert len(env.crossref.search_title("t")) == 1


def test_normalize_work_has_no_score_key() -> None:
    assert "score" not in normalize_work({"title": ["T"], "score": 5})


@pytest.mark.parametrize(
    ("raw", "clean"),
    [
        ("CO<sub>2</sub> on Mg<sub>2</sub>Si and <i>p</i>-type", "CO2 on Mg2Si and p-type"),
        ("Effect of &lt;i&gt;E. coli&lt;/i&gt;", "Effect of E. coli"),
        ("Is x < y and y > z?", "Is x < y and y > z?"),
        ("<jats:p>One</jats:p><jats:p>Two</jats:p>", "One Two"),
    ],
)
def test_clean_text_drops_inline_tags_without_a_gap(raw: str, clean: str) -> None:
    assert crossref._clean_text(raw) == clean


def test_initials_without_dots_keep_their_case() -> None:
    assert crossref._fix_name_case("JM") == "JM"
    assert crossref._fix_name_case("ANNA") == "Anna"
    assert crossref._fix_name_case("SMITH", family=True) == "Smith"


def test_work_year_ignores_a_date_that_is_not_an_object() -> None:
    assert crossref.work_year({"issued": [2020], "created": {"date-parts": [[2019]]}}) == 2019
    assert crossref.work_year({"issued": 2020}) is None


def test_fresh_lookup_asks_again_and_replaces_the_cached_record(make_env) -> None:
    online_first = {"status": "ok", "message": {
        "DOI": "10.5555/x.1", "title": ["A paper"], "issued": {"date-parts": [[2020]]}}}
    printed = {"status": "ok", "message": {
        **online_first["message"], "volume": "7", "page": "1-9",
        "published-print": {"date-parts": [[2021]]}}}
    env = make_env(httpx.Response(200, json=online_first), httpx.Response(200, json=printed))
    assert env.crossref.lookup_doi("10.5555/x.1")["volume"] is None
    assert env.crossref.lookup_doi("10.5555/x.1")["volume"] is None  # cached: no new request
    assert len(env.fake.requests) == 1
    fresh = env.crossref.lookup_doi_fresh("10.5555/x.1")
    assert (fresh["volume"], fresh["year"]) == ("7", 2021) and len(env.fake.requests) == 2
    assert env.crossref.lookup_doi("10.5555/x.1")["volume"] == "7"  # the cache was refreshed
    assert len(env.fake.requests) == 2


def test_fresh_lookup_that_gets_a_404_keeps_the_cached_record(make_env) -> None:
    good = {"status": "ok", "message": {"DOI": "10.5555/x.2", "title": ["Kept"]}}
    env = make_env(httpx.Response(200, json=good), httpx.Response(404, text="not found"))
    env.crossref.lookup_doi("10.5555/x.2")
    assert env.crossref.lookup_doi_fresh("10.5555/x.2") is None
    assert env.crossref.lookup_doi("10.5555/x.2")["title"] == "Kept"
    assert len(env.fake.requests) == 2
