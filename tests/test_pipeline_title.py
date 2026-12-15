"""Title search when no DOI verifies, with wrong-match guards (a)-(f).

``decide_title_match`` is tested on hand-built extractions (each guard
isolated), the pipeline hook on generated PDFs laid out like real first pages.
A fake Crossref only; nothing touches the network or a real folder.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from refdiver import db, pipeline
from refdiver.crossref import CrossrefError
from refdiver.extract import ExtractionResult
from refdiver.matchcheck import family_name_in_text, title_similarity, year_in_text
from refdiver.pipeline import decide_title_match, run_pipeline
from tests.pdfmaker import PageSpec, TextRun, write_pdf

TITLE = "Segmented Polyurethane Elastomers Based on PTMO and MDI"
DOI_T = "10.1021/ma00001a001"
META_T: dict[str, Any] = {
    "title": "Segmented polyurethane elastomers based on PTMO and MDI",
    "authors": [{"family": "Smith", "given": "Jane A."}, {"family": "Jones", "given": "Peter B."}],
    "year": 1991,
    "journal": "Macromolecules",
    "volume": "24",
    "issue": "21",
    "pages": "5670-5675",
    "doi": DOI_T,
    "abstract": None,
    "url": "https://doi.org/10.1021/ma00001a001",
    "type": "journal-article",
    "score": 88.0,
}
BANNER = "Macromolecules 1991, 24, 5670-5675"
AUTHORS = "Jane A. Smith and Peter B. Jones"
AFFILIATION = "Department of Chemistry, University of Somewhere, Boulder, CO 80309"
BODY = [
    "The structure and properties of the materials were studied by calorimetry,",
    "dynamic mechanical analysis and small-angle scattering over a range of",
    "compositions and temperatures. Results are discussed in terms of phase",
    "separation and the glass transition of the soft segments in the blends.",
]
PAGE1 = "\n".join([BANNER, TITLE, AUTHORS, AFFILIATION, *BODY])

REF_DOI = "10.2000/ref.one"
META_REF: dict[str, Any] = {
    **META_T,
    "title": "Some Cited Paper",
    "doi": REF_DOI,
    "authors": [{"family": "Cited", "given": "Carl"}],
    "year": 1980,
}


def hit(**changes: Any) -> dict[str, Any]:
    return {**META_T, **changes}


class FakeCrossref:
    """DOI lookups plus title search. ``hits`` maps a query to its results ("*": any)."""

    def __init__(
        self,
        hits: dict[str, list[dict[str, Any]]] | None = None,
        known: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self.hits = hits or {}
        self.known = known or {}
        self.failing_queries: set[str] = set()  # "*" fails every search
        self.calls: list[str] = []
        self.searches: list[tuple[str, str | None, int]] = []

    def lookup_doi(self, doi: str) -> dict[str, Any] | None:
        self.calls.append(doi)
        return self.known.get(doi)

    def search_title(
        self, title: str, author: str | None = None, rows: int = 5
    ) -> list[dict[str, Any]]:
        self.searches.append((title, author, rows))
        if title in self.failing_queries or "*" in self.failing_queries:
            raise CrossrefError(f"simulated outage for {title!r}")
        return [dict(h) for h in self.hits.get(title, self.hits.get("*", []))]


def extraction(
    page1: str = PAGE1,
    *more_pages: str,
    guesses: tuple[str, ...] = (TITLE,),
    author: str | None = None,
) -> ExtractionResult:
    pages = (page1, *more_pages)
    return ExtractionResult(
        title=None,
        author=author,
        has_text_layer=True,
        page_count=len(pages),
        page_texts=pages,
        title_guesses=guesses,
    )


@pytest.fixture
def conn():
    connection = db.open_db(":memory:")
    yield connection
    connection.close()


def decide(conn, ext: ExtractionResult, search: FakeCrossref, **kw) -> pipeline.TitleDecision:
    return decide_title_match(conn, ext, search, **kw)


def assert_suggestion_only(decision: pipeline.TitleDecision, doi: str = DOI_T) -> None:
    assert decision.matched is None
    assert decision.suggestion is not None and decision.suggestion[1] == doi


# --- helpers in matchcheck ------------------------------------------------------------


def test_title_similarity_ignores_case_spacing_and_punctuation() -> None:
    assert title_similarity(TITLE, META_T["title"]) == 1.0
    assert title_similarity("ViscoelasticRelaxationofPolyurethane", "Viscoelastic relaxation of polyurethane") == 1.0
    assert title_similarity("Poly(ethylene oxide): a review", "Poly(ethylene oxide) - A Review") == 1.0
    assert title_similarity("", TITLE) == 0.0 and title_similarity(TITLE, None) == 0.0


def test_title_similarity_is_the_matched_letter_ratio() -> None:
    # 2*M/T on letters/digits only: a missing subtitle costs its share of the letters.
    short, full = "Segmented Polyurethane Elastomers", TITLE
    n_short, n_full = 31, 48  # letters and digits only
    assert title_similarity(short, full) == pytest.approx(2 * n_short / (n_short + n_full))
    assert title_similarity("Part 1 of the Widget Story", "Part 2 of the Widget Story") < 1.0


def test_family_name_and_year_in_text() -> None:
    assert family_name_in_text("Müller-Plathe", "F. MULLER-PLATHE, University")
    assert family_name_in_text("O'Brien", "J. O’Brien")
    assert not family_name_in_text("Smith", "Smithson et al.")
    assert not family_name_in_text("", "anything") and not family_name_in_text(None, "x")
    assert year_in_text(1991, "Macromolecules 1991, 24")
    assert not year_in_text(1991, "pages 19912-19920") and not year_in_text(None, "1991")


# --- guards (a)-(f): each failing alone gives a suggestion, never a match ------------------


def test_all_guards_hold_matches(conn) -> None:
    search = FakeCrossref({"*": [hit()]})
    decision = decide(conn, extraction(), search)
    assert decision.matched is not None and decision.matched[1] == DOI_T
    assert decision.suggestion is None and decision.searches == 1
    (check,) = decision.checks
    assert check.passes and check.similarity == 1.0


def test_a_title_not_close_to_the_guess_is_only_suggested(conn) -> None:
    """The hit's (longer) title is on the page, but the guess was only its first part."""
    guess = "Segmented Polyurethane Elastomers"
    decision = decide(conn, extraction(guesses=(guess,)), FakeCrossref({"*": [hit()]}))
    assert_suggestion_only(decision)
    (check,) = decision.checks
    assert not check.title_close
    assert check.title_on_page and check.author_or_year and check.doi_free
    assert check.not_si and check.type_ok


def test_b_title_not_in_page_text_is_only_suggested(conn) -> None:
    """The guess came from the embedded title; the page does not show it."""
    page = "\n".join([BANNER, AUTHORS, AFFILIATION, *BODY])
    decision = decide(conn, extraction(page), FakeCrossref({"*": [hit()]}))
    assert_suggestion_only(decision)
    (check,) = decision.checks
    assert check.title_close and not check.title_on_page and check.author_or_year


def test_b_title_only_in_the_references_is_only_suggested(conn) -> None:
    page2 = "\n".join(["Discussion.", "References", f"1. J. Smith, {TITLE}, 1991."])
    page1 = "\n".join(["An Unrelated Heading", "Jane A. Smith", "1991", *BODY])
    decision = decide(conn, extraction(page1, page2), FakeCrossref({"*": [hit()]}))
    assert_suggestion_only(decision)
    assert not decision.checks[0].title_on_page


def test_c_neither_author_nor_year_on_page1_is_only_suggested(conn) -> None:
    page = "\n".join([TITLE, "J. Doe and K. Roe", *BODY])
    decision = decide(conn, extraction(page), FakeCrossref({"*": [hit()]}))
    assert_suggestion_only(decision)
    (check,) = decision.checks
    assert check.title_close and check.title_on_page and not check.author_or_year


def test_c_author_or_year_in_page1_references_does_not_count(conn) -> None:
    page = "\n".join([TITLE, "J. Doe", *BODY, "References", "1. J. Smith, J. Tests 1991, 1, 1."])
    decision = decide(conn, extraction(page), FakeCrossref({"*": [hit()]}))
    assert_suggestion_only(decision)


@pytest.mark.parametrize(
    "page",
    [
        "\n".join([TITLE, AUTHORS, *BODY]),  # author only
        "\n".join([BANNER, TITLE, "J. Doe", *BODY]),  # year only
    ],
    ids=["author-only", "year-only"],
)
def test_c_either_author_or_year_is_enough(conn, page: str) -> None:
    decision = decide(conn, extraction(page), FakeCrossref({"*": [hit()]}))
    assert decision.matched is not None


def test_d_doi_on_another_item_is_only_suggested(conn) -> None:
    other = db.insert_item(conn, title="Copy elsewhere", doi=DOI_T, status="matched")
    decision = decide(conn, extraction(), FakeCrossref({"*": [hit()]}))
    assert_suggestion_only(decision)
    assert not decision.checks[0].doi_free
    # The item being re-checked does not count against itself.
    again = decide(conn, extraction(), FakeCrossref({"*": [hit()]}), exclude_item_id=other)
    assert again.matched is not None


def test_e_supporting_information_page_is_only_suggested(conn) -> None:
    page = "Supporting Information for\n" + PAGE1
    decision = decide(conn, extraction(page), FakeCrossref({"*": [hit()]}))
    assert_suggestion_only(decision)
    (check,) = decision.checks
    assert not check.not_si and check.title_close and check.title_on_page


@pytest.mark.parametrize(
    "work_type",
    ["book", "dissertation", "report", "monograph", "posted-content", "edited-book", None],
)
def test_f_other_crossref_types_are_only_suggested(conn, work_type) -> None:
    decision = decide(conn, extraction(), FakeCrossref({"*": [hit(type=work_type)]}))
    assert_suggestion_only(decision)
    (check,) = decision.checks
    assert not check.type_ok
    assert check.title_close and check.title_on_page and check.author_or_year


@pytest.mark.parametrize("work_type", ["journal-article", "proceedings-article", "book-chapter"])
def test_f_allowed_types_match(conn, work_type: str) -> None:
    decision = decide(conn, extraction(), FakeCrossref({"*": [hit(type=work_type)]}))
    assert decision.matched is not None and decision.matched[0]["type"] == work_type


def test_two_records_passing_every_guard_are_not_matched(conn) -> None:
    twin = hit(doi="10.1021/ma00001a999")
    decision = decide(conn, extraction(), FakeCrossref({"*": [hit(), twin]}))
    assert_suggestion_only(decision)
    assert [c.passes for c in decision.checks] == [True, True]


# Real Papers dry run: two copies of "... 2. Sol-Gel Transition
# Dynamics" with Crossref also returning its sibling "... 1. Glass Transition
# Dynamics" (similarity 0.952, title words 3 of 4 on the page, same authors and year).
SERIES = "Viscoelastic Relaxation of Polyurethane at Different Stages of the Gel Formation."
PART2 = f"{SERIES} 2. Sol-Gel Transition Dynamics"
PART1 = f"{SERIES} 1. Glass Transition Dynamics"
PAGE_PART2 = "\n".join(
    [PART2, "Taco Nicolai, Hery Randrianantoandro, Frederic Prochazka, and Dominique Durand",
     "Received December 6, 1996; Revised Manuscript Received June 12, 1997", *BODY]
)
NICOLAI = [{"family": "Nicolai", "given": "Taco"}, {"family": "Randrianantoandro", "given": "Hery"}]


def test_b1_near_twin_does_not_win_when_the_own_record_is_on_another_item(conn, monkeypatch) -> None:
    """The second copy's own DOI is taken (d), so previously Part 1 was the
    only hit passing every guard and was matched: a wrong match.

    These real titles are 0.942 apart, which TITLE_SIMILARITY_MIN = 0.96 already
    blocks; series parts with longer titles reach about 0.99, so
    the rule is tested at the old 0.90 where this twin passes (a)."""
    monkeypatch.setattr(pipeline, "TITLE_SIMILARITY_MIN", 0.90)
    part2 = hit(title=PART2, doi="10.1021/ma9617936", year=1997, authors=NICOLAI)
    part1 = hit(title=PART1, doi="10.1021/ma961792d", year=1997, authors=NICOLAI[::-1])
    db.insert_item(conn, title=PART2, doi="10.1021/ma9617936", status="matched")  # first copy
    decision = decide(
        conn, extraction(PAGE_PART2, guesses=(PART2,)), FakeCrossref({"*": [part2, part1]})
    )
    by_doi = {c.doi: c for c in decision.checks}
    assert by_doi["10.1021/ma961792d"].passes  # the twin passes every guard on its own
    assert title_similarity(PART2, PART1) >= pipeline.TITLE_SIMILARITY_MIN
    assert decision.matched is None
    # The suggestion is the closer title (the file's own record), not the twin.
    assert decision.suggestion is not None and decision.suggestion[1] == "10.1021/ma9617936"


def test_b1_one_record_with_title_evidence_still_matches(conn) -> None:
    """A twin whose type may not be matched (f) is not a rival: no lost match."""
    own = hit(title=PART2, doi="10.1021/ma9617936", year=1997, authors=NICOLAI)
    si = hit(title=PART2, doi="10.1021/ma9617936.s001", year=1997, authors=NICOLAI, type="component")
    decision = decide(conn, extraction(PAGE_PART2, guesses=(PART2,)), FakeCrossref({"*": [si, own]}))
    assert decision.matched is not None and decision.matched[1] == "10.1021/ma9617936"


def test_b2_record_without_authors_is_only_suggested(conn) -> None:
    """An abstracting-service record (same title and year, no authors; real case:
    Int. J. Rock Mech. Geomech. Abstracts) passed (c) on the year alone."""
    abstract = hit(doi="10.1016/0148-9062(82)91178-0", authors=[], journal="Geomech. Abstracts")
    page = "\n".join([BANNER, TITLE, "J. A. SMITHt and P. B. JONES", *BODY])  # names unreadable
    decision = decide(conn, extraction(page), FakeCrossref({"*": [abstract]}))
    assert_suggestion_only(decision, "10.1016/0148-9062(82)91178-0")
    assert not decision.checks[0].author_or_year


def test_b2_authored_record_matches_beside_an_authorless_copy(conn) -> None:
    abstract = hit(doi="10.1016/0148-9062(82)91178-0", authors=[], journal="Geomech. Abstracts")
    page = "\n".join([BANNER, TITLE, "J. A. SMITHt and P. B. JONES", *BODY])
    decision = decide(conn, extraction(page), FakeCrossref({"*": [abstract, hit()]}))
    assert decision.matched is not None and decision.matched[1] == DOI_T


# --- choosing the suggestion and what is searched ------------------------------------------


def test_suggestion_is_the_most_similar_hit(conn) -> None:
    far = hit(doi="10.9/far", title="A Completely Different Study of Concrete")
    near = hit(doi="10.9/near", type="book")  # same title, but a book
    decision = decide(conn, extraction(), FakeCrossref({"*": [far, near]}))
    assert_suggestion_only(decision, "10.9/near")


def test_no_hits_gives_nothing(conn) -> None:
    decision = decide(conn, extraction(), FakeCrossref({}))
    assert decision.matched is None and decision.suggestion is None
    assert decision.searches == 1


def test_hits_without_doi_are_ignored(conn) -> None:
    decision = decide(conn, extraction(), FakeCrossref({"*": [hit(doi=None)]}))
    assert decision.matched is None and decision.suggestion is None and decision.checks == ()


def test_at_most_max_title_queries_guesses_are_searched(conn) -> None:
    guesses = ("First Wrong Guess Line", "Second Wrong Guess", "Third Guess Here", TITLE)
    search = FakeCrossref({TITLE: [hit()], "*": [hit(doi="10.9/x", title="Unrelated Work On Soil")]})
    decision = decide(conn, extraction(guesses=guesses), search)
    assert pipeline.MAX_TITLE_QUERIES == 2
    assert [q for q, _, _ in search.searches] == list(guesses[:2])
    # The only hit found is unrelated: below TITLE_SUGGESTION_MIN, so not even suggested.
    assert decision.matched is None and decision.suggestion is None
    assert {c.doi for c in decision.checks} == {"10.9/x"}


def test_unrelated_hit_below_suggestion_floor_is_not_suggested(conn) -> None:
    decision = decide(conn, extraction(), FakeCrossref({"*": [hit(doi="10.9/x", title="Unrelated Work On Soil")]}))
    assert decision.checks[0].similarity < pipeline.TITLE_SUGGESTION_MIN
    assert decision.matched is None and decision.suggestion is None


def test_search_stops_after_a_guess_with_a_close_hit(conn) -> None:
    search = FakeCrossref({TITLE: [hit(type="book")], "*": [hit(doi="10.9/x")]})
    decision = decide(conn, extraction(guesses=(TITLE, "Jane A. Smith and Peter B. Jones")), search)
    assert len(search.searches) == 1
    assert_suggestion_only(decision)


def test_second_guess_can_match(conn) -> None:
    search = FakeCrossref({TITLE: [hit()], "*": []})
    decision = decide(conn, extraction(guesses=("Macromolecules Letters Section", TITLE)), search)
    assert len(search.searches) == 2 and decision.matched is not None


def test_embedded_author_is_sent_only_when_page1_prints_it(conn) -> None:
    search = FakeCrossref({"*": [hit()]})
    decide(conn, extraction(author="Jane A. Smith; Peter B. Jones"), search)
    decide(conn, extraction(author="Administrator"), search)
    decide(conn, extraction(), search)
    assert [a for _, a, _ in search.searches] == ["Smith", None, None]
    assert {rows for _, _, rows in search.searches} == {pipeline.TITLE_SEARCH_ROWS}


def test_spaceless_guess_is_queried_with_spaces_and_only_suggested(conn) -> None:
    spaceless = "ViscoelasticRelaxationofPolyurethaneatDifferentStagesoftheGelFormation"
    real = "Viscoelastic relaxation of polyurethane at different stages of the gel formation"
    page = "\n".join([spaceless, AUTHORS, "1991", *BODY])
    search = FakeCrossref({"*": [hit(title=real)]})
    decision = decide(conn, extraction(page, guesses=(spaceless,)), search)
    (query, _, _), = search.searches
    assert query.startswith("Viscoelastic Relaxationof Polyurethaneat Different")
    # Same letters, so (a) holds; the page has no words to find, so (b) fails.
    (check,) = decision.checks
    assert check.title_close and not check.title_on_page
    assert_suggestion_only(decision)


def test_search_error_propagates(conn) -> None:
    search = FakeCrossref({"*": [hit()]})
    search.failing_queries.add("*")
    with pytest.raises(CrossrefError):
        decide(conn, extraction(), search)


# --- pipeline hook on generated PDFs ------------------------------------------------


def make_pdf(
    path: Path,
    pages: list[list[tuple | None]],
    metadata: dict[str, str] | None = None,
) -> Path:
    """Lines are (text, size) or (text, size, bold); None is a vertical gap."""
    specs = []
    for lines in pages:
        runs = []
        y = 60.0
        for line in lines:
            if line is None:
                y += 24
                continue
            text, size, *rest = line
            y += size * 1.3
            runs.append(TextRun(text, 50, y, size=size, bold=bool(rest)))
        specs.append(PageSpec(runs=runs))
    return write_pdf(path, specs, metadata)


def article_page(
    title: str | list[str] = TITLE, *, banner: str = BANNER, authors: str = AUTHORS
) -> list:
    """A 1990s journal first page: citation banner, big bold title (one line per
    list entry), authors, body."""
    title_lines = [title] if isinstance(title, str) else title
    return [
        (banner, 9),
        None,
        *[(line, 18, True) for line in title_lines],
        None,
        (authors, 10),
        (AFFILIATION, 9),
        None,
        *[(line, 10) for line in BODY],
    ]


def item_of(conn, rel: str) -> dict[str, Any]:
    row = db.get_file_by_path(conn, rel)
    assert row is not None and row["item_id"] is not None
    return db.get_item(conn, row["item_id"])


def test_pipeline_matches_by_title_when_no_doi(conn, tmp_path: Path) -> None:
    root = tmp_path / "root"
    make_pdf(root / "a.pdf", [article_page()], {"author": "Jane A. Smith"})
    search = FakeCrossref({"*": [hit()]})
    result = run_pipeline(conn, root, [""], search)

    assert result.matched == ["a.pdf"] and result.needs_review == []
    assert search.calls == [] and search.searches == [(TITLE, "Smith", 5)]
    item = item_of(conn, "a.pdf")
    assert item["status"] == "matched" and item["doi"] == DOI_T
    assert item["item_type"] == "journal-article" and item["year"] == 1991
    assert [a["family"] for a in item["authors"]] == ["Smith", "Jones"]
    assert item["suggested_doi"] is None


def test_pipeline_title_hit_failing_a_guard_is_a_suggestion(conn, tmp_path: Path) -> None:
    root = tmp_path / "root"
    make_pdf(root / "a.pdf", [article_page()], {"title": "Embedded Title Kept"})
    result = run_pipeline(conn, root, [""], FakeCrossref({"*": [hit(type="book")]}))
    assert result.needs_review == ["a.pdf"] and result.matched == []
    item = item_of(conn, "a.pdf")
    assert item["status"] == "needs_review" and item["doi"] is None
    assert item["suggested_doi"] == DOI_T
    assert item["title"] == "Embedded Title Kept" and item["authors"] == []


def test_pipeline_garbled_text_layer_ends_as_a_suggestion(conn, tmp_path: Path) -> None:
    """Old scans with a bad text layer: the right paper is found but not matched."""
    garbled_lines = ["QUANTITIES OF BISPE[ENOL A UEACI~]gD", "FROM PLASTIC WASTE SAMPLES"]
    garbled = " ".join(garbled_lines)
    real = "Quantities of bisphenol A leached from plastic waste samples"
    root = tmp_path / "root"
    make_pdf(
        root / "yamamoto.pdf",
        [article_page(garbled_lines, banner="Chemosphere, Vol. 38, No. 11, pp. 2569-2576, 1999",
                      authors="Takashi Yamamoto and Akio Yasuhara")],
    )
    real_hit = hit(
        title=real, doi="10.1016/s0045-6535(98)00455-2", year=1999,
        authors=[{"family": "Yamamoto", "given": "Takashi"}],
    )
    search = FakeCrossref({"*": [real_hit]})
    result = run_pipeline(conn, root, [""], search)

    assert [q for q, _, _ in search.searches][0] == garbled
    assert result.needs_review == ["yamamoto.pdf"] and result.matched == []
    item = item_of(conn, "yamamoto.pdf")
    assert item["status"] == "needs_review"
    assert item["suggested_doi"] == "10.1016/s0045-6535(98)00455-2"


def test_pipeline_doi_path_unchanged_when_a_doi_verifies(conn, tmp_path: Path) -> None:
    root = tmp_path / "root"
    make_pdf(root / "a.pdf", [article_page() + [(f"doi:{DOI_T}", 9)]])
    search = FakeCrossref({"*": [hit(doi="10.9/other")]}, known={DOI_T: META_T})
    result = run_pipeline(conn, root, [""], search)
    assert result.matched == ["a.pdf"]
    assert search.calls == [DOI_T] and search.searches == []  # no title search
    assert item_of(conn, "a.pdf")["doi"] == DOI_T


def test_pipeline_verified_but_refused_doi_is_not_title_searched(conn, tmp_path: Path) -> None:
    root = tmp_path / "root"
    si_page = [("Supporting Information for", 12), *article_page(), (f"doi:{DOI_T}", 9)]
    make_pdf(root / "a_si.pdf", [si_page])
    search = FakeCrossref({"*": [hit()]}, known={DOI_T: META_T})
    result = run_pipeline(conn, root, [""], search)
    assert result.needs_review == ["a_si.pdf"] and search.searches == []
    assert item_of(conn, "a_si.pdf")["suggested_doi"] == DOI_T


def test_pipeline_doi_suggestion_beats_title_suggestion(conn, tmp_path: Path) -> None:
    """A reference DOI Crossref knows (unverified) stays the suggestion."""
    root = tmp_path / "root"
    refs = ["Discussion.", "References", f"1. C. Cited, Some Cited Paper, 1980. doi:{REF_DOI}"]
    make_pdf(root / "a.pdf", [article_page(), [(line, 10) for line in refs]])
    search = FakeCrossref({"*": [hit(type="dissertation")]}, known={REF_DOI: META_REF})
    result = run_pipeline(conn, root, [""], search)

    assert search.calls == [REF_DOI] and len(search.searches) == 1
    assert result.needs_review == ["a.pdf"]
    assert item_of(conn, "a.pdf")["suggested_doi"] == REF_DOI


def test_pipeline_title_match_beats_an_unverified_doi(conn, tmp_path: Path) -> None:
    """B1 (a)-style file: the only DOI is a cited paper's; the title search finds the paper."""
    root = tmp_path / "root"
    refs = ["Discussion.", "References", f"1. C. Cited, Some Cited Paper, 1980. doi:{REF_DOI}"]
    make_pdf(root / "a.pdf", [article_page(), [(line, 10) for line in refs]])
    search = FakeCrossref({"*": [hit()]}, known={REF_DOI: META_REF})
    result = run_pipeline(conn, root, [""], search)
    assert result.matched == ["a.pdf"]
    item = item_of(conn, "a.pdf")
    assert item["doi"] == DOI_T and item["suggested_doi"] is None


def test_pipeline_title_match_refused_when_doi_on_another_file(conn, tmp_path: Path) -> None:
    """Two copies of one paper in different folders: only the first is matched."""
    root = tmp_path / "root"
    make_pdf(root / "A" / "copy1.pdf", [article_page()])
    make_pdf(root / "B" / "copy2.pdf", [article_page()])
    result = run_pipeline(conn, root, [""], FakeCrossref({"*": [hit()]}))
    assert result.matched == ["A/copy1.pdf"] and result.needs_review == ["B/copy2.pdf"]
    assert item_of(conn, "B/copy2.pdf")["suggested_doi"] == DOI_T
    assert conn.execute("SELECT count(*) FROM items WHERE doi = ?", (DOI_T,)).fetchone()[0] == 1


def test_pipeline_without_search_title_makes_no_title_search(conn, tmp_path: Path) -> None:
    class DoiOnly:
        def lookup_doi(self, doi: str):
            return None

    root = tmp_path / "root"
    make_pdf(root / "a.pdf", [article_page()])
    result = run_pipeline(conn, root, [""], DoiOnly())
    assert result.needs_review == ["a.pdf"]
    assert item_of(conn, "a.pdf")["suggested_doi"] is None
    assert pipeline.title_search_of(DoiOnly()) is None


def test_pipeline_search_error_mid_search_is_retried_not_marked(
    conn, tmp_path: Path, monkeypatch
) -> None:
    """Guess 1 searched fine, guess 2 failed: no item, retried next run without re-reading."""
    root = tmp_path / "root"
    second = "Another Big Heading On The Page"
    page = article_page() + [None, None, (second, 18, True)]
    make_pdf(root / "a.pdf", [page])
    opened: list[str] = []
    real = pipeline.extract_pdf
    monkeypatch.setattr(pipeline, "extract_pdf", lambda p: opened.append(p) or real(p))
    far = hit(doi="10.9/far", title="An Unrelated Paper On Concrete Creep")
    search = FakeCrossref({TITLE: [far], second: [far]})
    search.failing_queries.add(second)

    first = run_pipeline(conn, root, [""], search)
    assert [q for q, _, _ in search.searches] == [TITLE, second]
    assert first.lookup_failed == ["a.pdf"] and first.needs_review == [] and first.matched == []
    assert db.get_file_by_path(conn, "a.pdf")["item_id"] is None
    assert conn.execute("SELECT count(*) FROM items").fetchone()[0] == 0
    assert "will retry" in first.errors[0][1]

    search.failing_queries.clear()
    search.hits[TITLE] = [hit()]
    again = run_pipeline(conn, root, [""], search)
    assert len(opened) == 1  # the stored extraction (with its title guesses) was reused
    assert again.matched == ["a.pdf"] and item_of(conn, "a.pdf")["doi"] == DOI_T


def test_pipeline_search_errors_trip_the_circuit_breaker(conn, tmp_path: Path) -> None:
    root = tmp_path / "root"
    for i in range(5):
        make_pdf(root / f"f{i}.pdf", [article_page(f"Widget Paper Number {i}")])
    search = FakeCrossref({"*": [hit()]})
    search.failing_queries.add("*")
    result = run_pipeline(conn, root, [""], search)
    threshold = pipeline.CROSSREF_BREAKER_THRESHOLD
    assert len(search.searches) == threshold
    assert result.crossref_unavailable
    assert result.deferred == [f"f{i}.pdf" for i in range(threshold, 5)]
    assert conn.execute("SELECT count(*) FROM items").fetchone()[0] == 0


def test_pipeline_completed_title_search_resets_the_breaker(conn, tmp_path: Path) -> None:
    root = tmp_path / "root"
    for i in range(5):
        make_pdf(root / f"f{i}.pdf", [article_page(f"Widget Paper Number {i}")])
    search = FakeCrossref({"*": []})
    good = "Widget Paper Number 2"
    search.failing_queries.update(f"Widget Paper Number {i}" for i in (0, 1, 3, 4))
    result = run_pipeline(conn, root, [""], search)
    assert not result.crossref_unavailable and result.deferred == []
    assert result.needs_review == ["f2.pdf"]
    assert [q for q, _, _ in search.searches][2] == good


def test_pipeline_jstor_cover_layout_matches(conn, tmp_path: Path) -> None:
    """A JSTOR cover page (title in caps, Author(s), Source with the year) then the article."""
    cover = [
        ("LARGE DEFLECTION OF CANTILEVER BEAMS", 16, True),
        ("Author(s): K. E. BISSHOPP and D. C. DRUCKER", 10),
        ("Source: Quarterly of Applied Mathematics, Vol. 3, No. 3 (Oct., 1945), pp. 272-275", 10),
        ("Published by: Brown University", 10),
    ]
    inner = article_page("Large Deflection of Cantilever Beams", banner="272", authors="K. E. Bisshopp")
    root = tmp_path / "root"
    make_pdf(root / "jstor.pdf", [cover, inner])
    work = hit(
        title="Large deflection of cantilever beams", doi="10.1090/qam/13360", year=1945,
        authors=[{"family": "Bisshopp", "given": "K. E."}, {"family": "Drucker", "given": "D. C."}],
    )
    result = run_pipeline(conn, root, [""], FakeCrossref({"*": [work]}))
    assert result.matched == ["jstor.pdf"]
    assert item_of(conn, "jstor.pdf")["doi"] == "10.1090/qam/13360"


def test_pipeline_thesis_is_only_suggested(conn, tmp_path: Path) -> None:
    caps = ["CONFORMATIONAL AND ORIENTATIONAL DYNAMICS OF SEMI-RIGID", "MACROMOLECULES IN SHEAR FLOW"]
    page = [(caps[0], 11), (caps[1], 11), None, ("BY", 11), ("ARAVIND IMMANENI", 11),
            ("THESIS", 11), ("Submitted in partial fulfillment of the requirements, 1998", 11)]
    root = tmp_path / "root"
    make_pdf(root / "thesis.pdf", [page])
    work = hit(
        title="Conformational and orientational dynamics of semi-rigid macromolecules in shear flow",
        doi="10.9999/thesis.1", year=1998, type="dissertation",
        authors=[{"family": "Immaneni", "given": "Aravind"}],
    )
    search = FakeCrossref({"*": [work]})
    result = run_pipeline(conn, root, [""], search)
    assert search.searches[0][0] == " ".join(caps)
    assert result.needs_review == ["thesis.pdf"]
    assert item_of(conn, "thesis.pdf")["suggested_doi"] == "10.9999/thesis.1"
    # Every guard but the type held: as a journal article it would have matched.
    (check,) = decide_title_match(conn, extraction(
        "\n".join(t for t, *_ in (x for x in page if x)), guesses=(" ".join(caps),)), search).checks
    assert check.title_close and check.title_on_page and check.author_or_year and not check.type_ok
