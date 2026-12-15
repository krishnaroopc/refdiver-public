"""Unit tests for refdiver.matchcheck (is this Crossref hit the PDF's paper?)."""

from __future__ import annotations

import pytest

from refdiver import matchcheck
from refdiver.matchcheck import (
    looks_like_supporting_info,
    strip_references,
    title_in_text,
    title_tokens,
)


def test_title_tokens_drop_short_words_stopwords_markup_and_numbers() -> None:
    assert title_tokens("The <i>Role</i> of TiO2 in 2020: a \\textit{Review}") == [
        "role", "tio2", "review"
    ]
    assert title_tokens("") == [] and title_tokens("A of 12") == []


@pytest.mark.parametrize(
    "text",
    [
        "Deep learning\nYann LeCun",
        "DEEP LEARNING",
        "Deep\nlearn-\ning",  # hyphenated across a line break
    ],
)
def test_title_found(text: str) -> None:
    assert title_in_text("Deep learning", text)


def test_title_found_despite_layout_noise() -> None:
    title = "Generalized Gradient Approximation Made Simple"
    page = "PHYSICAL REVIEW LETTERS\nGeneralized Gradient Approxi-\nmation Made Simple1\nJohn P. Perdew"
    # "Approxi" + "mation" join to "approximation"; "Simple1" drops its footnote digit.
    assert title_in_text(title, page)


def test_title_with_accents_and_ligatures() -> None:
    assert title_in_text("Schrödinger équation ﬁnite", "Schro¨dinger Equation finite")


def test_title_mostly_missing_is_not_found() -> None:
    title = "Catalytic Oxidation of Methane over Palladium Nanoparticles"
    assert not title_in_text(title, "Some Cited Paper\nAbout Palladium")
    assert not title_in_text(None, "anything")
    assert not title_in_text("", "anything")


def test_title_words_scattered_over_pages_do_not_count() -> None:
    title = "Catalytic Oxidation Methane Palladium Nanoparticles Support"
    filler = " ".join(f"word{i}" for i in range(200))
    text = f"catalytic {filler} oxidation {filler} methane {filler} palladium {filler} nanoparticles support"
    assert not title_in_text(title, text)
    assert title_in_text(title, "catalytic oxidation of methane over palladium nanoparticles on a support")


def test_three_of_four_words_is_enough_two_is_not() -> None:
    title = "Alpha Bravo Charlie Delta"
    assert title_in_text(title, "alpha bravo charlie")
    assert not title_in_text(title, "alpha bravo")


def test_strip_references_cuts_at_heading_only() -> None:
    text = "Title\nWe cite references widely.\nReferences\n1. Some Cited Paper"
    assert strip_references(text) == "Title\nWe cite references widely.\n"
    assert "Cited" not in strip_references("Body\n  5. REFERENCES AND NOTES:\nCited")
    assert strip_references("no heading here") == "no heading here"


@pytest.mark.parametrize(
    "page1",
    [
        "Supporting Information for\nA Matched Paper",
        "Journal of Tests\nSupporting Information\nA Matched Paper",
        "Electronic Supplementary Information (ESI) for Chemical Science",
        "SUPPLEMENTARY MATERIALS\nTitle",
        "Supplemental Information:\nMethods",
    ],
)
def test_si_detected(page1: str) -> None:
    assert looks_like_supporting_info(page1)


@pytest.mark.parametrize(
    "page1",
    [
        "A Matched Paper\nAbstract\nWe test things.",
        # Springer Nature main-article note, on one line.
        "Supplementary Information The online version contains supplementary "
        "material available at https://doi.org/10.1007/x",
        "l1\nl2\nl3\nl4\nl5\nSupporting Information",  # only the first lines count
        "",
    ],
)
def test_si_not_detected(page1: str) -> None:
    assert not looks_like_supporting_info(page1)


@pytest.mark.parametrize(
    "heading",
    ["References", "REFERENCES CITED", "Cited References", "Reference", "Endnotes",
     "References and Notes", "5. References", "Références", "Literatur"],
)
def test_strip_references_knows_common_headings(heading: str) -> None:
    text = f"Body text.\n{heading}\n[1] Cited paper, 10.2000/ref.one"
    assert matchcheck.strip_references(text) == "Body text.\n"
