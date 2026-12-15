"""Tests for refdiver.titleguess on generated PDFs that mimic real page-1 layouts."""

from __future__ import annotations

from pathlib import Path

import pytest

from refdiver.extract import extract_pdf
from tests.pdfmaker import PageSpec, TextRun, text_width, write_pdf

TITLE = "Segmented Polyurethane Elastomers Based on PTMO and MDI"
BODY = [
    "The structure and properties of the materials were studied by calorimetry,",
    "dynamic mechanical analysis and small-angle scattering over a range of",
    "compositions and temperatures. Results are discussed in terms of phase",
    "separation and the glass transition of the soft segments in the blends.",
]

# One line: (text, font size) or (text, font size, bold); None is a vertical gap.
Line = tuple | None
Page = list[Line]


def make_pdf(
    path: Path,
    pages: list[Page],
    metadata: dict[str, str] | None = None,
    top: float = 60.0,
) -> Path:
    specs = []
    for lines in pages:
        runs = []
        y = top
        for line in lines:
            if line is None:
                y += 24
                continue
            text, size, *rest = line
            y += size * 1.3
            runs.append(TextRun(text, 50, y, size=size, bold=bool(rest and rest[0])))
        specs.append(PageSpec(runs=runs))
    return write_pdf(path, specs, metadata)


def body() -> Page:
    return [(line, 10) for line in BODY]


def article(title_lines: list[str], size: float = 18) -> Page:
    """Title, authors, affiliation, e-mail, abstract body."""
    page: Page = [(line, size, True) for line in title_lines]
    page += [
        None,
        ("Jane A. Smith and Peter B. Jones", 10),
        ("Department of Chemistry, University of Somewhere, Boulder, CO 80309", 9),
        ("jsmith@somewhere.edu", 9),
        None,
    ]
    return page + body()


def guesses(tmp_path: Path, pages: list[Page], metadata: dict[str, str] | None = None):
    return extract_pdf(make_pdf(tmp_path / "p.pdf", pages, metadata)).title_guesses


# --- layouts -----------------------------------------------------------------


def test_plain_article(tmp_path: Path) -> None:
    result = guesses(tmp_path, [article([TITLE])])
    assert result == (TITLE,)


def test_author_affiliation_and_email_lines_are_not_title_lines(tmp_path: Path) -> None:
    page: Page = [(TITLE, 18, True), None, ("Jane A. Smith, Peter B. Jones", 12)]
    page += [("Department of Chemistry, University of Somewhere, Boulder", 12)]
    page += [("jsmith@somewhere.edu", 12), None] + body()
    # A slightly larger author line may rank after the title, never the others.
    assert guesses(tmp_path, [page]) == (TITLE, "Jane A. Smith, Peter B. Jones")


@pytest.mark.parametrize(
    "banner",
    [
        "Macromolecules 1994, 27, 2814-2819",
        "Rheologica Acta Rheol Acta 28:511-519 (1989)",
        "J. Phys. Soc. Jpn. Downloaded from journals.jps.jp by University of St Andrews on 05/12/20",
        "Vol. 12, No. 3, pp. 511-519",
        "Copyright 1994 American Chemical Society. All rights reserved.",
        "from the SAGE Social Science Collections. All Rights Reserved.",
    ],
)
def test_banner_above_title_in_a_larger_font_is_skipped(tmp_path: Path, banner: str) -> None:
    page: Page = [("2814", 20), (banner, 20), None] + article([TITLE], size=16)
    result = guesses(tmp_path, [page])
    assert result == (TITLE,)


def test_big_section_label_is_skipped(tmp_path: Path) -> None:
    page: Page = [("ORIGINAL ARTICLE", 22, True), None] + article([TITLE], size=16)
    assert guesses(tmp_path, [page]) == (TITLE,)


def test_short_or_numeric_lines_in_the_biggest_font_are_skipped(tmp_path: Path) -> None:
    page: Page = [("1", 30), ("Letters", 26)] + article([TITLE], size=16)
    assert guesses(tmp_path, [page]) == (TITLE,)


def test_researchgate_cover_then_article(tmp_path: Path) -> None:
    cover: Page = [
        ("See discussions, stats, and author profiles for this publication at:", 12),
        ("https://www.researchgate.net/publication/12345678", 12),
        None,
        ("The Cover Page Echo Of Another Title Entirely", 22, True),
        ("Citations 12   Reads 340", 10),
    ]
    result = guesses(tmp_path, [cover, article([TITLE])])
    assert result == (TITLE,)


def test_umi_notice_page_then_title_page(tmp_path: Path) -> None:
    notice: Page = [
        ("INFORMATION TO USERS", 18, True),
        None,
        ("This manuscript has been reproduced from the microfilm master.", 10),
    ]
    result = guesses(tmp_path, [notice, article([TITLE])])
    assert result == (TITLE,)


def test_jstor_cover_gives_cover_title_then_article_title(tmp_path: Path) -> None:
    cover: Page = [
        ("LARGE DEFLECTION OF CANTILEVER BEAMS", 16, True),
        ("Author(s): K. E. BISSHOPP and D. C. DRUCKER", 10),
        ("Source: Quarterly of Applied Mathematics, Vol. 3, No. 3 (1945), pp. 272-275", 10),
        ("Published by: Brown University", 10),
    ]
    inner = article(["Large Deflection of Cantilever Beams"])
    result = guesses(tmp_path, [cover, inner])
    assert result[0] == "LARGE DEFLECTION OF CANTILEVER BEAMS"
    assert len(result) == 1  # the article's title is the same text in other case
    assert not any("Author" in g or "Source" in g for g in result)


def test_jstor_cover_title_is_kept_when_the_article_page_has_no_title(tmp_path: Path) -> None:
    cover: Page = [
        ("LARGE DEFLECTION OF CANTILEVER BEAMS", 16, True),
        ("Author(s): K. E. BISSHOPP", 10),
        ("Source: Quarterly of Applied Mathematics, Vol. 3 (1945)", 10),
    ]
    assert guesses(tmp_path, [cover, body()]) == ("LARGE DEFLECTION OF CANTILEVER BEAMS",)


def test_all_caps_title(tmp_path: Path) -> None:
    caps = "LARGE DEFLECTION OF CANTILEVER BEAMS"
    assert guesses(tmp_path, [article([caps])]) == (caps,)


@pytest.mark.parametrize(
    "parts",
    [
        ["Segmented Polyurethane Elastomers", "Based on Poly(tetramethylene oxide)"],
        ["Segmented Polyurethane", "Elastomers Based on", "Poly(tetramethylene oxide)"],
    ],
)
def test_title_wrapped_over_lines_is_joined(tmp_path: Path, parts: list[str]) -> None:
    assert guesses(tmp_path, [article(parts)]) == (" ".join(parts),)


def test_hyphenated_wrap_is_rejoined(tmp_path: Path) -> None:
    result = guesses(tmp_path, [article(["Segmented Poly-", "urethane Elastomers Revisited"])])
    assert result == ("Segmented Polyurethane Elastomers Revisited",)


def test_blank_gap_separates_title_from_a_second_big_block(tmp_path: Path) -> None:
    page: Page = [(TITLE, 18, True), None, None, ("Another Heading in Big Type", 18, True)]
    result = guesses(tmp_path, [page + body()])
    assert result[0] == TITLE and "Another Heading in Big Type" in result


def test_larger_block_ranks_first_then_reading_order(tmp_path: Path) -> None:
    page: Page = [("Smaller Banner Style Heading", 13), None, (TITLE, 16, True)]
    assert guesses(tmp_path, [page + body()]) == (TITLE, "Smaller Banner Style Heading")


def test_bold_same_size_title_when_nothing_is_larger(tmp_path: Path) -> None:
    page: Page = [(TITLE, 10, True), None] + body()
    assert guesses(tmp_path, [page]) == (TITLE,)


# --- no text / no guess ------------------------------------------------------


def test_no_text_layer_gives_no_guess(tmp_path: Path) -> None:
    scan_page = PageSpec(rects=[(50, 50, 300, 300, 0.8)])  # a "scan"
    path = write_pdf(tmp_path / "scan.pdf", [scan_page, PageSpec()])
    result = extract_pdf(path)
    assert result.title_guesses == ()
    assert not result.has_text_layer


def test_body_text_only_gives_no_guess(tmp_path: Path) -> None:
    assert guesses(tmp_path, [body()]) == ()


def test_no_text_layer_still_offers_the_embedded_title(tmp_path: Path) -> None:
    path = write_pdf(tmp_path / "scan.pdf", [PageSpec()], {"title": TITLE})
    assert extract_pdf(path).title_guesses == (TITLE,)


# --- embedded title ----------------------------------------------------------


def test_embedded_title_is_an_extra_candidate(tmp_path: Path) -> None:
    result = guesses(tmp_path, [article([TITLE])], {"title": "A Different Embedded Title Here"})
    assert result == (TITLE, "A Different Embedded Title Here")


def test_junk_embedded_title_is_not_a_candidate(tmp_path: Path) -> None:
    result = guesses(tmp_path, [article([TITLE])], {"title": "Microsoft Word - paper.docx"})
    assert result == (TITLE,)


def test_embedded_title_matching_a_layout_candidate_is_not_duplicated_and_moves_first(
    tmp_path: Path,
) -> None:
    page: Page = [("Smaller Banner Style Heading", 13), None, (TITLE, 16, True)]
    result = guesses(tmp_path, [page + body()], {"title": TITLE.lower()})
    # Same title as the layout one (equal ignoring case): kept once, in front.
    assert result == (TITLE, "Smaller Banner Style Heading")
    page2: Page = [(TITLE, 13), None, ("A Bigger Heading Than The Title", 18, True)]
    result = guesses(tmp_path, [page2 + body()], {"title": TITLE})
    assert result == (TITLE, "A Bigger Heading Than The Title")


def test_existing_fields_are_unchanged(tmp_path: Path) -> None:
    path = make_pdf(
        tmp_path / "p.pdf",
        [article([TITLE]) + [("doi:10.1000/xyz123", 10)]],
        {"title": "Embedded", "author": "Jane Doe"},
    )
    result = extract_pdf(path)
    assert result.title == "Embedded" and result.author == "Jane Doe"
    assert result.doi == "10.1000/xyz123" and result.has_text_layer
    assert len(result.page_texts) == 1


def test_typescript_thesis_title_page_in_caps_and_notice_pages_first(tmp_path: Path) -> None:
    notice: Page = [("INFORMATION TO USERS", 15, True), ("This manuscript has been reproduced", 11)]
    sparse: Page = [("Reproduced with permission of the copyright owner.", 9)]
    caps = ["CONFORMATIONAL AND ORIENTATIONAL DYNAMICS OF SEMI-RIGID", "MACROMOLECULES IN SHEAR FLOW"]
    title_page: Page = [(caps[0], 11), (caps[1], 11), None, ("BY", 11), ("ARAVIND IMMANENI", 11)]
    title_page += [("THESIS", 11), ("Submitted in partial fulfillment of the requirements", 11)]
    result = guesses(tmp_path, [notice, sparse, title_page])
    assert result[0] == " ".join(caps)


def test_title_starting_with_a_number_is_kept(tmp_path: Path) -> None:
    title = "100 Years of Granular Rheology and Beyond"
    assert guesses(tmp_path, [article([title])]) == (title,)


def test_trailing_footnote_marker_is_dropped(tmp_path: Path) -> None:
    title = "Relative Stress-Optical Coefficients of Glasses"
    runs = [
        TextRun(title, 50, 80, size=16),
        TextRun("1", 50 + text_width(title, 16) + 1, 74, size=9),
    ]
    runs += [TextRun(line, 50, 200 + 14 * k) for k, line in enumerate(BODY)]
    path = write_pdf(tmp_path / "p.pdf", [runs])
    assert extract_pdf(path).title_guesses == ("Relative Stress-Optical Coefficients of Glasses",)


def test_spaceless_text_layer_title_is_still_a_candidate(tmp_path: Path) -> None:
    title = "ForceFluctuationsinBeadPacks"
    assert guesses(tmp_path, [article([title])]) == (title,)


def test_embedded_title_with_better_spacing_replaces_the_layout_spelling(tmp_path: Path) -> None:
    spaceless = "HardSegments.2.RheologicalStudyofElastomers"
    result = guesses(tmp_path, [article([spaceless])], {"title": "Hard Segments. 2. Rheological Study of Elastomers"})
    assert result == ("Hard Segments. 2. Rheological Study of Elastomers",)


@pytest.mark.parametrize(
    "line",
    [
        "by Henderiekus G. B. Allersma",
        "1. INTRODUCTION",
        "Fax: x1.850.644.0098",
        "Pittsburg, Kansas 66762, United States",
        "To cite this article: T N Vasudevan and R S Krishnan 1972",
        "Department of Chemistry, University of Somewhere",
        "jsmith@somewhere.edu",
    ],
)
def test_author_and_heading_lines_in_a_big_font_are_not_candidates(tmp_path: Path, line: str) -> None:
    page: Page = [(TITLE, 16, True), None, (line, 13)] + body()
    assert guesses(tmp_path, [page]) == (TITLE,)
