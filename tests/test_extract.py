"""Tests for refdiver.extract using PDFs generated in pytest temp dirs."""

from __future__ import annotations

from pathlib import Path

import pytest

from refdiver.extract import ExtractError, extract_pdf, find_dois, find_pii_dois, normalize_doi
from tests.pdfmaker import PageSpec, write_pdf


def make_pdf(
    path: Path,
    pages: list[list[str]],
    metadata: dict[str, str] | None = None,
) -> Path:
    """Write a PDF; each inner list is the lines of one page (one text line each)."""
    return write_pdf(path, pages, metadata)


def doi_of(tmp_path: Path, line: str) -> str | None:
    return extract_pdf(make_pdf(tmp_path / "p.pdf", [[line]])).doi


# --- DOI formats on a real PDF ----------------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        "doi:10.1000/xyz123",
        "DOI: 10.1000/xyz123",
        "DOI 10.1000/xyz123",
        "https://doi.org/10.1000/xyz123",
        "http://dx.doi.org/10.1000/xyz123",
        "Available at 10.1000/XYZ123 online",
        "https://doi.org/10.1000/xyz123.",
        "doi:10.1000/xyz123,",
        "(doi:10.1000/xyz123)",
        "[https://doi.org/10.1000/xyz123];",
        "<https://doi.org/10.1000/xyz123>",
        '"doi:10.1000/xyz123".',
    ],
)
def test_varied_formats_normalize_to_same_doi(tmp_path: Path, line: str) -> None:
    assert doi_of(tmp_path, line) == "10.1000/xyz123"


def test_line_wrapped_after_slash(tmp_path: Path) -> None:
    pdf = make_pdf(
        tmp_path / "w.pdf", [["See https://doi.org/10.1016/", "j.cell.2020.01.001 for details"]]
    )
    assert extract_pdf(pdf).doi == "10.1016/j.cell.2020.01.001"


def test_line_wrapped_after_hyphen(tmp_path: Path) -> None:
    pdf = make_pdf(tmp_path / "w.pdf", [["doi:10.1038/s41586-020-", "2649-2 (2020)."]])
    assert extract_pdf(pdf).doi == "10.1038/s41586-020-2649-2"


def test_prefix_and_suffix_on_separate_lines(tmp_path: Path) -> None:
    pdf = make_pdf(tmp_path / "w.pdf", [["DOI: 10.1103/", "PhysRevLett.116.061102"]])
    assert extract_pdf(pdf).doi == "10.1103/physrevlett.116.061102"


def test_wrap_does_not_swallow_following_word(tmp_path: Path) -> None:
    pdf = make_pdf(tmp_path / "w.pdf", [["doi:10.1000/xyz123", "Abstract follows here"]])
    assert extract_pdf(pdf).doi == "10.1000/xyz123"


def test_doi_with_balanced_parentheses_is_kept(tmp_path: Path) -> None:
    assert doi_of(tmp_path, "doi:10.1016/S0006-3495(95)80001-2.") == "10.1016/s0006-3495(95)80001-2"


def test_trailing_paren_stripped_but_inner_kept(tmp_path: Path) -> None:
    assert (
        doi_of(tmp_path, "(see 10.1016/S0006-3495(95)80001-2)") == "10.1016/s0006-3495(95)80001-2"
    )


# --- no DOI -----------------------------------------------------------------


def test_no_doi_returns_none(tmp_path: Path) -> None:
    pdf = make_pdf(tmp_path / "n.pdf", [["A paper about nothing.", "Version 10.5 released 2020/01"]])
    result = extract_pdf(pdf)
    assert result.doi is None
    assert result.dois == []
    assert result.has_text_layer is True


def test_no_text_layer_flagged(tmp_path: Path) -> None:
    path = write_pdf(tmp_path / "blank.pdf", [PageSpec()])
    result = extract_pdf(path)
    assert result.doi is None
    assert result.has_text_layer is False
    assert result.page_count == 1


# --- page preference --------------------------------------------------------


def test_first_page_doi_preferred_over_reference_list(tmp_path: Path) -> None:
    pdf = make_pdf(
        tmp_path / "r.pdf",
        [
            ["Own Paper Title", "https://doi.org/10.1000/own.paper"],
            ["References", "1. Smith J. doi:10.2000/ref.one", "2. Lee K. doi:10.3000/ref.two."],
        ],
    )
    result = extract_pdf(pdf)
    assert result.doi == "10.1000/own.paper"
    assert result.dois == ["10.1000/own.paper", "10.2000/ref.one", "10.3000/ref.two"]
    assert [c.page for c in result.candidates] == [1, 2, 2]


def test_only_first_two_pages_scanned(tmp_path: Path) -> None:
    pdf = make_pdf(
        tmp_path / "three.pdf",
        [["intro"], ["doi:10.2000/page.two"], ["doi:10.3000/page.three"]],
    )
    assert extract_pdf(pdf).dois == ["10.2000/page.two"]


def test_labeled_doi_ranks_before_unlabeled_on_same_page(tmp_path: Path) -> None:
    pdf = make_pdf(
        tmp_path / "l.pdf",
        [["Cited work 10.2000/unlabeled", "Published: https://doi.org/10.1000/own"]],
    )
    assert extract_pdf(pdf).dois == ["10.1000/own", "10.2000/unlabeled"]


def test_duplicate_dois_collapsed(tmp_path: Path) -> None:
    pdf = make_pdf(
        tmp_path / "d.pdf",
        [["doi:10.1000/same", "https://doi.org/10.1000/SAME."], ["doi:10.1000/same"]],
    )
    assert extract_pdf(pdf).dois == ["10.1000/same"]


# --- embedded metadata ------------------------------------------------------


def test_embedded_title_and_author(tmp_path: Path) -> None:
    pdf = make_pdf(
        tmp_path / "m.pdf",
        [["body text"]],
        {"title": "  Deep Reference Diving ", "author": "Ada Lovelace; Alan Turing"},
    )
    result = extract_pdf(pdf)
    assert result.title == "Deep Reference Diving"
    assert result.author == "Ada Lovelace; Alan Turing"


def test_missing_metadata_is_none(tmp_path: Path) -> None:
    result = extract_pdf(make_pdf(tmp_path / "m.pdf", [["body"]]))
    assert result.title is None
    assert result.author is None


@pytest.mark.parametrize("junk", ["Microsoft Word - draft.docx", "untitled", "paper.tex", "x.pdf"])
def test_junk_embedded_title_ignored(tmp_path: Path, junk: str) -> None:
    pdf = make_pdf(tmp_path / "m.pdf", [["body"]], {"title": junk, "author": "A. Person"})
    result = extract_pdf(pdf)
    assert result.title is None
    assert result.author == "A. Person"


def test_doi_in_metadata_listed_first(tmp_path: Path) -> None:
    pdf = make_pdf(
        tmp_path / "m.pdf",
        [["doi:10.2000/in.text"]],
        {"subject": "J. Chem. Phys., DOI:10.1000/from.meta"},
    )
    result = extract_pdf(pdf)
    assert result.dois == ["10.1000/from.meta", "10.2000/in.text"]
    assert result.candidates[0].page == 0


# --- errors -----------------------------------------------------------------


def test_not_a_pdf_raises(tmp_path: Path) -> None:
    bad = tmp_path / "bad.pdf"
    bad.write_bytes(b"this is not a pdf")
    with pytest.raises(ExtractError, match="bad.pdf"):
        extract_pdf(bad)


def test_missing_file_raises(tmp_path: Path) -> None:
    with pytest.raises(ExtractError):
        extract_pdf(tmp_path / "nope.pdf")


def test_encrypted_pdf_raises(tmp_path: Path) -> None:
    enc = write_pdf(tmp_path / "enc.pdf", [["doi:10.1000/secret"]], password="user")
    with pytest.raises(ExtractError, match="password"):
        extract_pdf(enc)


# --- pure text helpers ------------------------------------------------------


def test_normalize_doi_rejects_bare_prefix() -> None:
    assert normalize_doi("10.1000/") is None
    assert normalize_doi("10.1000/.") is None


def test_normalize_doi_percent_encoded() -> None:
    assert normalize_doi("10.1000%2Fabc") == "10.1000/abc"


def test_find_dois_ignores_non_dois() -> None:
    assert find_dois("pi is 3.14159, version 10.5/2, ISBN 978-3-16-148410-0") == []


@pytest.mark.parametrize("junk", ["\x04", "\x02", "\x7f", "‚", "„", "‘"])
def test_find_dois_drops_stray_trailing_glyph(junk: str) -> None:
    assert find_dois(f"DOI: 10.1117/1.2240972{junk}") == [("10.1117/1.2240972", True)]


def test_control_character_ends_doi() -> None:
    assert find_dois("10.1115/1.3112739\x02next") == [("10.1115/1.3112739", False)]


# --- Elsevier PIIs ----------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "doi"),
    [
        ("PII: S0142-9612(97)00245-7", "10.1016/s0142-9612(97)00245-7"),
        ("PII S0300-9440(99)00006-5\n", "10.1016/s0300-9440(99)00006-5"),
        ("PII: 0143-8166(91)90047-W", "10.1016/0143-8166(91)90047-w"),
        ("pii: s0377-0257 (99) 00068 - 3", "10.1016/s0377-0257(99)00068-3"),
    ],
)
def test_find_pii_dois(text: str, doi: str) -> None:
    assert find_pii_dois(text) == [doi]


def test_find_pii_dois_ignores_lookalikes() -> None:
    assert find_pii_dois("ISSN 0142-9612, (1997) 12345 pages; X0142-9612(97)00245-7") == []


@pytest.mark.parametrize(
    ("text", "doi"),
    [
        ("PII: B978-0-08-096701-1.00033-1", "10.1016/b978-0-08-096701-1.00033-1"),
        ("PII: B9780080967011000331", "10.1016/b978-0-08-096701-1.00033-1"),
        ("B9780123741059000058", "10.1016/b978-0-12-374105-9.00005-8"),
        ("pii b978-0-444-52000-0.00012-x", "10.1016/b978-0-444-52000-0.00012-x"),
        ("B9780444520000000121", "10.1016/b978-0-444-52000-0.00012-1"),
        ("B978075061234500000X", "10.1016/b978-0-7506-1234-5.00000-x"),
    ],
)
def test_find_pii_dois_book_chapters(text: str, doi: str) -> None:
    assert find_pii_dois(text) == [doi]


def test_find_pii_dois_book_chapter_unknown_publisher_or_lookalike() -> None:
    # Publisher prefix not in the Elsevier table: no guess; too few digits: no match.
    assert find_pii_dois("B9783540000000000011") == []
    assert find_pii_dois("XB9780080967011000331 B97800809670110003") == []


def test_pii_on_page_becomes_last_candidate(tmp_path: Path) -> None:
    pdf = make_pdf(tmp_path / "p.pdf", [["PII: S0045-6535(98)00464-0", "see 10.2000/other"]])
    result = extract_pdf(pdf)
    assert result.dois == ["10.2000/other", "10.1016/s0045-6535(98)00464-0"]
    assert result.candidates[1].page == 1 and not result.candidates[1].labeled


def test_pii_in_embedded_title_is_candidate_not_title(tmp_path: Path) -> None:
    pdf = make_pdf(tmp_path / "m.pdf", [["body"]], {"title": "PII: S0032-3861(99)00497-8"})
    result = extract_pdf(pdf)
    assert result.title is None
    assert result.dois == ["10.1016/s0032-3861(99)00497-8"]
    assert result.candidates[0].page == 0


@pytest.mark.parametrize("junk", ["PII: B9780080967011000331", "PII:S0142961297002457"])
def test_pii_embedded_titles_are_junk(tmp_path: Path, junk: str) -> None:
    pdf = make_pdf(tmp_path / "m.pdf", [["body"]], {"title": junk})
    assert extract_pdf(pdf).title is None


@pytest.mark.parametrize(
    ("text", "doi"),
    [
        ("doi: 10.1000/abc\u200b end", "10.1000/abc"),  # zero-width space
        ("doi: 10.1000/abc– end", "10.1000/abc"),  # en dash
        ("doi: 10.1007/s00000-020-0000-0† end", "10.1007/s00000-020-0000-0"),  # dagger
        ("doi: 10.1000/abc\xad\nxyz", "10.1000/abcxyz"),  # soft-hyphen wrap
        ("doi: 10.1000/abc‐\ndef", "10.1000/abc-def"),  # U+2010 wrap
    ],
)
def test_find_dois_ignores_invisible_and_odd_characters(text: str, doi: str) -> None:
    assert find_dois(text) == [(doi, True)]
