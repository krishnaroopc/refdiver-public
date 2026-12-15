"""Tests for CSL citation formatting using temp databases only.

The expected strings were checked by hand against each style's published
rules (author initials, quotes, punctuation, volume/issue/page layout), not
copied blindly from the processor output.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from refdiver import __main__ as cli
from refdiver import citations, db
from refdiver.web import create_app

D = "\u2013"  # en dash
DOI = "10.1103/physrevb.101.044401"

ARTICLE = {
    "id": 1, "item_type": "journal-article", "title": "Spin torques in magnetic heterostructures",
    "year": 2020, "journal": "Physical Review B", "volume": "101", "issue": "4",
    "pages": "044401-044410", "doi": "10.1103/physrevb.101.044401", "url": None,
    "abstract": None,
    "authors": [{"family": "Smith", "given": "Jane A."}, {"family": "M\u00fcller", "given": "Karl"}],
}

EXPECTED = {
    "apa": (
        f"Smith, J. A., & M\u00fcller, K. (2020). Spin torques in magnetic heterostructures. "
        f"Physical Review B, 101(4), 044401{D}044410. https://doi.org/{DOI}"
    ),
    "ieee": (
        f"[1] J. A. Smith and K. M\u00fcller, \u201cSpin torques in magnetic heterostructures,\u201d "
        f"Physical Review B, vol. 101, no. 4, pp. 044401{D}044410, 2020, doi: {DOI}."
    ),
    "nature": (
        f"1. Smith, J. A. & M\u00fcller, K. Spin torques in magnetic heterostructures. "
        f"Physical Review B 101, 044401{D}044410 (2020)."
    ),
    "acs": (
        f"(1) Smith, J. A.; M\u00fcller, K. Spin Torques in Magnetic Heterostructures. "
        f"Physical Review B 2020, 101 (4), 044401{D}044410. https://doi.org/{DOI}"
    ),
    "vancouver": (
        f"1. Smith JA, M\u00fcller K. Spin torques in magnetic heterostructures. "
        f"Physical Review B. 2020;101(4):044401{D}10. doi:{DOI}"
    ),
    "chicago": (
        # Chicago gives full given names (CMOS 18 guide: "Dittmar, Emily L., and Douglas W. Schemske.")
        f"Smith, Jane A., and Karl M\u00fcller. 2020. \u201cSpin Torques in Magnetic Heterostructures.\u201d "
        f"Physical Review B 101 (4): 044401{D}10. https://doi.org/{DOI}."
    ),
}

SECOND = {
    "id": 2, "item_type": "article", "title": "Another study of things", "year": 2018,
    "journal": "Nature", "volume": "555", "issue": "", "pages": "10-20", "doi": "10.1038/x",
    "url": None, "abstract": None,
    "authors": [{"family": "Adams", "given": "Zoe"}, {"family": "Brown", "given": "Bob"}],
}


@pytest.fixture(autouse=True)
def no_default_custom_dir(tmp_path: Path, monkeypatch) -> None:
    """Keep tests independent of any real <repo>/csl or REFDIVER_CSL_DIR."""
    monkeypatch.setenv(citations.CSL_DIR_ENV, str(tmp_path / "no-such-dir"))


# ---- CSL-JSON conversion --------------------------------------------------


def test_item_to_csl_full() -> None:
    assert citations.item_to_csl(ARTICLE) == {
        "id": "1", "type": "article-journal",
        "author": [{"family": "Smith", "given": "Jane A."},
                   {"family": "M\u00fcller", "given": "Karl"}],
        "issued": {"date-parts": [[2020]]},
        "title": "Spin torques in magnetic heterostructures",
        "container-title": "Physical Review B", "volume": "101", "issue": "4",
        "page": "044401-044410", "DOI": "10.1103/physrevb.101.044401",
    }


def test_item_to_csl_omits_empty_and_uses_literal_names() -> None:
    item = {"id": 7, "item_type": "article", "title": "  ", "year": None, "journal": None,
            "volume": "", "issue": None, "pages": None, "doi": None, "url": None,
            "abstract": None,
            "authors": [{"family": "ATLAS Collaboration", "given": ""},
                        {"family": "", "given": "Nobody"}]}
    assert citations.item_to_csl(item) == {
        "id": "7", "type": "document", "author": [{"literal": "ATLAS Collaboration"}],
    }


@pytest.mark.parametrize(("item_type", "container", "expected"), [
    ("article", True, "article-journal"),
    ("journal-article", True, "article-journal"),
    ("article", False, "document"),  # no journal: same fallback as the BibTeX export
    ("proceedings-article", True, "paper-conference"),
    ("book", False, "book"),
    ("book-chapter", True, "chapter"),
    ("report", False, "report"),
    ("dissertation", False, "thesis"),
    ("posted-content", True, "article"),
    ("dataset", False, "dataset"),
    ("weird-new-type", True, "document"),
    (None, True, "document"),  # unset type: same as BibTeX (misc)
])
def test_csl_type(item_type, container, expected) -> None:
    assert citations.csl_type(item_type, container) == expected


# ---- one hand-checked journal article per style ---------------------------


@pytest.mark.parametrize("style", sorted(EXPECTED))
def test_journal_article_each_bundled_style(style: str) -> None:
    csl = [citations.item_to_csl(ARTICLE)]
    assert citations.format_bibliography(csl, style) == [EXPECTED[style]]


def test_html_format_has_markup_and_escapes() -> None:
    csl = [citations.item_to_csl(ARTICLE)]
    (apa,) = citations.format_bibliography(csl, "apa", fmt="html")
    assert apa == (
        f"Smith, J. A., &amp; M\u00fcller, K. (2020). Spin torques in magnetic heterostructures. "
        f"<i>Physical Review B</i>, <i>101</i>(4), 044401{D}044410. https://doi.org/{DOI}"
    )
    (nature,) = citations.format_bibliography(csl, "nature", fmt="html")
    assert "<i>Physical Review B</i> <b>101</b>" in nature


def test_title_ending_in_question_mark_in_quotes() -> None:
    item = dict(ARTICLE, title="Why do spins flip?", authors=ARTICLE["authors"][:1])
    csl = [citations.item_to_csl(item)]
    assert citations.format_bibliography(csl, "ieee") == [
        f"[1] J. A. Smith, \u201cWhy do spins flip?,\u201d Physical Review B, vol. 101, "
        f"no. 4, pp. 044401{D}044410, 2020, doi: {DOI}."
    ]
    assert citations.format_bibliography(csl, "chicago")[0].startswith(
        "Smith, Jane A. 2020. \u201cWhy Do Spins Flip?\u201d Physical Review B"
    )


def test_numbered_styles_keep_given_order_and_author_date_sorts() -> None:
    csl = [citations.item_to_csl(ARTICLE), citations.item_to_csl(SECOND)]
    ieee = citations.format_bibliography(csl, "ieee")
    assert [e[:11] for e in ieee] == ["[1] J. A. S", "[2] Z. Adam"]
    apa = citations.format_bibliography(csl, "apa")
    assert [e.split(",")[0] for e in apa] == ["Adams", "Smith"]  # alphabetical
    assert apa[0].startswith("Adams, Z., & Brown, B. (2018). Another study of things.")


# ---- published style-guide examples --------------------------------
# Expected strings are the guides' own examples (text format, so no italics/bold).
# Deliberate, documented deviations: en dash instead of the NLM hyphen in page
# ranges, and en dash where Nature's web page shows a hyphen.

def _art(title, year, journal, volume, issue, pages, authors, doi=None, **kw):
    return dict({"id": 1, "item_type": "journal-article", "title": title, "year": year,
                 "journal": journal, "volume": volume, "issue": issue, "pages": pages,
                 "doi": doi, "url": None, "abstract": None,
                 "authors": [{"family": f, "given": g} for f, g in authors]}, **kw)


DITTMAR = _art("Temporal variation in selection influences microgeographic local adaptation", 2023,
               "American Naturalist", "202", "4", "471-485",
               [("Dittmar", "Emily L."), ("Schemske", "Douglas W.")], doi="10.1086/725865")
HALPERN = _art("Solid-organ transplantation in HIV-infected patients", 2002, "N Engl J Med", "347",
               "4", "284-287", [("Halpern", "Scott D."), ("Ubel", "Peter A."), ("Caplan", "Arthur L.")])
ROSE = _art("Regulation of interstitial excitatory amino acid concentrations after cortical "
            "contusion injury", 2002, "Brain Res", "935", "1-2", "40-46",
            [("Rose", "M. E."), ("Huerbin", "M. B."), ("Melick", "J."), ("Marion", "D. W."),
             ("Palmer", "A. M."), ("Schiding", "J. K."), ("Kochanek", "P. M."), ("Graham", "S. H.")])
GRADY = _art("Emotions in storybooks: A comparison of storybooks that represent ethnic and racial "
             "groups in the United States", 2019, "Psychology of Popular Media Culture", "8", "3",
             "207-217", [("Grady", "J. S."), ("Her", "M."), ("Moreno", "G."), ("Perez", "C."),
                         ("Yelinek", "J.")], doi="10.1037/ppm0000185")
SCHOTT = _art("Secretory vesicle transport velocity in living cells depends on the myosin V lever "
              "arm length", 2002, "J. Cell Biol.", "156", "1", "35-39",
              [("Schott", "D. H."), ("Collins", "R. N."), ("Bretscher", "A.")])
TAN = _art("Photochemical single-step synthesis of β-amino acid derivatives from alkenes and "
           "(hetero)arenes", 2022, "Nature Chemistry", "14", "10", "1174-1184",
           [("Tan", "G. Y."), ("Das", "M."), ("Keum", "H."), ("Bellotti", "P."),
            ("Daniliuc", "C."), ("Glorius", "F.")], doi="10.1038/s41557-022-01008-w")


@pytest.mark.parametrize(("item", "style", "expected"), [
    # https://www.chicagomanualofstyle.org/tools_citationguide/citation-guide-2.html
    (DITTMAR, "chicago",
     "Dittmar, Emily L., and Douglas W. Schemske. 2023. “Temporal Variation in Selection "
     "Influences Microgeographic Local Adaptation.” American Naturalist 202 (4): 471–85. "
     "https://doi.org/10.1086/725865."),
    # https://www.nlm.nih.gov/bsd/uniform_requirements.html (items 1 and "more than six authors")
    (HALPERN, "vancouver",
     f"1. Halpern SD, Ubel PA, Caplan AL. Solid-organ transplantation in HIV-infected patients. "
     f"N Engl J Med. 2002;347(4):284{D}7."),
    (ROSE, "vancouver",
     f"1. Rose ME, Huerbin MB, Melick J, Marion DW, Palmer AM, Schiding JK, et al. Regulation of "
     f"interstitial excitatory amino acid concentrations after cortical contusion injury. "
     f"Brain Res. 2002;935(1-2):40{D}6."),
    # https://apastyle.apa.org/style-grammar-guidelines/references/examples/journal-article-references
    (GRADY, "apa",
     f"Grady, J. S., Her, M., Moreno, G., Perez, C., & Yelinek, J. (2019). Emotions in storybooks: "
     f"A comparison of storybooks that represent ethnic and racial groups in the United States. "
     f"Psychology of Popular Media Culture, 8(3), 207{D}217. https://doi.org/10.1037/ppm0000185"),
    # https://www.nature.com/srep/author-instructions/submission-guidelines (Nature style)
    (SCHOTT, "nature",
     f"1. Schott, D. H., Collins, R. N. & Bretscher, A. Secretory vesicle transport velocity in "
     f"living cells depends on the myosin V lever arm length. J. Cell Biol. 156, 35{D}39 (2002)."),
])
def test_published_guide_examples(item, style, expected) -> None:
    assert citations.format_bibliography([citations.item_to_csl(item)], style) == [expected]


def test_more_than_six_authors_rules() -> None:
    csl = [citations.item_to_csl(ROSE)]
    # IEEE Reference Guide: more than six names -> first author et al.
    assert citations.format_bibliography(csl, "ieee")[0].startswith("[1] M. E. Rose et al., “")
    # Nature: more than five -> first author et al.
    assert citations.format_bibliography(csl, "nature")[0].startswith("1. Rose, M. E. et al. Reg")
    # CMOS 18 (Snyder et al. 2025 example): more than six -> first three, et al.
    assert citations.format_bibliography(csl, "chicago")[0].startswith(
        "Rose, M. E., M. B. Huerbin, J. Melick, et al. 2002.")
    # APA 7: up to 20 authors are all listed.
    assert ", Kochanek, P. M., & Graham, S. H. (2002)." in citations.format_bibliography(csl, "apa")[0]


# ---- citeproc-py bugs patched in citations._patch_citeproc ------------------


@pytest.mark.parametrize(("style", "pages", "expected"), [
    # citeproc-py printed 1–2, 2–5, 12–, 101–100 and S1–2 for these.
    ("vancouver", "1-12", f":1{D}12."),
    ("vancouver", "2-25", f":2{D}25."),
    ("vancouver", "12-12", f":12{D}12."),
    ("vancouver", "101-1100", f":101{D}1100."),
    ("vancouver", "S1-S12", f":S1{D}S12."),
    ("vancouver", "321-328", f":321{D}8."),  # minimal still applies to equal-length ranges
    ("vancouver", "1174-1184", f":1174{D}84."),
    ("chicago", "101-1100", f": 101{D}1100."),
    ("chicago", "1-12", f": 1{D}12."),
    ("chicago", "321-328", f": 321{D}28."),
    ("chicago", "225-251", f": 225{D}51."),
    ("apa", "1-12", f", 1{D}12."),
])
def test_abbreviated_page_ranges_keep_the_right_pages(style, pages, expected) -> None:
    item = dict(ARTICLE, pages=pages, doi=None)
    (entry,) = citations.format_bibliography([citations.item_to_csl(item)], style)
    assert expected in entry


def test_chicago_keeps_given_names_and_normalises_initials() -> None:
    item = dict(ARTICLE, doi=None, authors=[{"family": "Smith", "given": "J.A."},
                                            {"family": "Chen", "given": "Yu-Ting"},
                                            {"family": "Lee", "given": "Ann B"}])
    (entry,) = citations.format_bibliography([citations.item_to_csl(item)], "chicago")
    assert entry.startswith("Smith, J. A., Yu-Ting Chen, and Ann B. Lee. 2020.")
    # Styles that do initialise are unchanged.
    (apa,) = citations.format_bibliography([citations.item_to_csl(item)], "apa")
    assert apa.startswith("Smith, J. A., Chen, Y.-T., & Lee, A. B. (2020).")


@pytest.mark.parametrize("style", ["acs", "chicago"])  # the title-case styles
def test_title_case_leaves_greek_letters_lower_case(style) -> None:
    (entry,) = citations.format_bibliography([citations.item_to_csl(TAN)], style)
    assert "β-amino" in entry and "Β" not in entry  # β kept, no capital Beta


# ---- Article numbers, redundant ?., authorless items, preprints ---

PLOS = {
    "id": 5, "item_type": "journal-article", "title": "Burnout in medical students",
    "year": 2018, "journal": "PLoS ONE", "volume": "13", "issue": "3", "pages": None,
    "article_number": "e0193972", "doi": None, "url": None, "abstract": None,
    "authors": [{"family": "Jerrentrup", "given": "Anne"}],
}


def test_item_to_csl_article_number_only_without_pages() -> None:
    csl = citations.item_to_csl(PLOS)
    assert csl["number"] == "e0193972" and csl["page"] == "e0193972"
    # Real pages win: the article number is not used, so pages print everywhere.
    paged = citations.item_to_csl(dict(PLOS, pages="10-20"))
    assert paged["page"] == "10-20" and "number" not in paged
    assert "number" not in citations.item_to_csl(dict(PLOS, article_number=None))
    assert "number" not in citations.item_to_csl({k: v for k, v in PLOS.items()
                                                  if k != "article_number"})


@pytest.mark.parametrize(("style", "expected"), [
    ("apa", "PLoS ONE, 13(3), Article e0193972."),  # APA guide: "Article e0193972"
    ("ieee", "vol. 13, no. 3, Art. no. e0193972, 2018."),  # IEEE guide: "Art. no."
    ("nature", "PLoS ONE 13, e0193972 (2018)."),
    ("acs", "PLoS ONE 2018, 13 (3), e0193972."),
    ("vancouver", "PLoS ONE. 2018;13(3):e0193972."),
    ("chicago", "PLoS ONE 13 (3): e0193972."),
])
def test_article_number_printed_in_every_style(style, expected) -> None:
    (entry,) = citations.format_bibliography([citations.item_to_csl(PLOS)], style)
    assert expected in entry
    assert "p. e0193972" not in entry  # not read as a page number


QUESTION = dict(ARTICLE, id=6, doi=None, title="Is the goal intrinsic or extrinsic?",
                journal="Canadian Journal", pages="3-4")


@pytest.mark.parametrize("style", ["apa", "nature", "acs", "vancouver"])
@pytest.mark.parametrize("fmt", ["text", "html"])
def test_no_period_after_question_mark_title(style, fmt) -> None:
    (entry,) = citations.format_bibliography([citations.item_to_csl(QUESTION)], style, fmt=fmt)
    assert "?." not in entry
    assert "?" in entry and "Canadian Journal" in entry


def test_redundant_period_only_removed_before_space_tag_or_end() -> None:
    sub = citations._REDUNDANT_PERIOD_RE.sub
    assert sub(r"\1", "Why? Because.") == "Why? Because."
    assert sub(r"\1", "Why?. Next") == "Why? Next"
    assert sub(r"\1", "Wow!.") == "Wow!"
    assert sub(r"\1", "<i>Why?.</i> Next") == "<i>Why?</i> Next"
    url = "https://example.org/a?.b and https://example.org/c?.d"
    assert sub(r"\1", url) == url


ANONYMOUS = {
    "id": 8, "item_type": "journal-article", "title": "Anonymous work", "year": 2001,
    "journal": "J", "volume": "2", "issue": None, "pages": "3-4", "doi": None, "url": None,
    "abstract": None, "authors": [],
}


@pytest.mark.parametrize("style", ["apa", "chicago"])
@pytest.mark.parametrize("fmt", ["text", "html"])
def test_authorless_item_prints_title_once(style, fmt) -> None:
    (entry,) = citations.format_bibliography([citations.item_to_csl(ANONYMOUS)], style, fmt=fmt)
    assert entry.lower().count("anonymous work") == 1
    assert "2001" in entry and "J" in entry


def test_substituted_title_is_suppressed_only_for_its_own_entry() -> None:
    entries = citations.format_bibliography(
        [citations.item_to_csl(ANONYMOUS), citations.item_to_csl(dict(ARTICLE, doi=None))], "apa")
    anon = next(e for e in entries if "Anonymous" in e)
    smith = next(e for e in entries if e.startswith("Smith"))
    assert anon.count("Anonymous work") == 1
    assert "Spin torques in magnetic heterostructures" in smith  # titled entry unaffected


PREPRINT = {
    "id": 9, "item_type": "posted-content", "title": "Moral hypocrisy in action",
    "year": 2019, "journal": "PsyArXiv", "volume": None, "issue": None, "pages": None,
    "doi": "10.31234/osf.io/abc", "url": None, "abstract": None,
    "authors": [{"family": "Inbar", "given": "Yoel"}, {"family": "Evers", "given": "Ellen"}],
}


def test_preprint_server_is_publisher_not_container() -> None:
    csl = citations.item_to_csl(PREPRINT)
    assert csl["publisher"] == "PsyArXiv" and "container-title" not in csl
    # A journal article keeps the container.
    assert citations.item_to_csl(ARTICLE)["container-title"] == "Physical Review B"
    assert "publisher" not in citations.item_to_csl(ARTICLE)
    assert citations.item_to_csl(dict(PREPRINT, item_type="preprint"))["publisher"] == "PsyArXiv"


@pytest.mark.parametrize(("style", "expected"), [
    # APA guide (preprint example): "Title. PsyArXiv. https://doi.org/..."
    ("apa", "Moral hypocrisy in action. PsyArXiv. https://doi.org/10.31234/osf.io/abc"),
    ("ieee", "2019, PsyArXiv. doi: 10.31234/osf.io/abc."),
    ("chicago", "Preprint, PsyArXiv."),
])
def test_preprint_rendering(style, expected) -> None:
    (entry,) = citations.format_bibliography([citations.item_to_csl(PREPRINT)], style)
    assert expected in entry
    assert "In PsyArXiv" not in entry


# ---- Year suffixes, hyphenated title case, accent sort, pages vs article number


def _same_author(item_id, title, year, given="Jane A.", **kw):
    return citations.item_to_csl(dict(ARTICLE, id=item_id, title=title, year=year, doi=None,
                                      authors=[{"family": "Smith", "given": given}], **kw))


def test_year_suffix_for_same_author_same_year_apa() -> None:
    # APA 7 (9.47): same author(s), same year -> a, b in title order.
    # Given in the "wrong" order and with the given name written two ways.
    csl = [_same_author(1, "Zeta effects", 2020), _same_author(2, "Alpha effects", 2020, "J. A."),
           _same_author(3, "Later work", 2021)]
    entries = citations.format_bibliography(csl, "apa")
    assert [e[:22] for e in entries] == [
        "Smith, J. A. (2020a). ", "Smith, J. A. (2020b). ", "Smith, J. A. (2021). L",
    ]
    assert "Alpha effects" in entries[0] and "Zeta effects" in entries[1]


def test_year_suffix_chicago_and_no_date() -> None:
    csl = [_same_author(1, "Second", 2020), _same_author(2, "First", 2020),
           _same_author(3, "Undated b", None), _same_author(4, "Undated a", None)]
    entries = citations.format_bibliography(csl, "chicago")
    starts = [e.split("“")[0] for e in entries]
    assert "Smith, Jane A. 2020a. " in starts and "Smith, Jane A. 2020b. " in starts
    assert "Smith, Jane A. n.d.-a. " in starts and "Smith, Jane A. n.d.-b. " in starts
    assert entries.index(next(e for e in entries if "2020a" in e)) < entries.index(
        next(e for e in entries if "2020b" in e))
    assert "“First.”" in next(e for e in entries if "2020a" in e)
    # APA prints the no-date suffix the same way (APA 9.47: "n.d.-a").
    apa = citations.format_bibliography(csl[2:], "apa")
    assert [e[:20] for e in apa] == ["Smith, J. A. (n.d.-a", "Smith, J. A. (n.d.-b"]


def test_no_year_suffix_when_not_ambiguous_or_numbered() -> None:
    other = citations.item_to_csl(dict(ARTICLE, id=2, title="Other", doi=None,
                                       authors=[{"family": "Smith", "given": "Jane A."},
                                                {"family": "Lee", "given": "B."}]))
    csl = [_same_author(1, "Solo", 2020), other, _same_author(3, "Next year", 2021)]
    for entry in citations.format_bibliography(csl, "apa"):
        assert "2020a" not in entry and "2020b" not in entry and "2021a" not in entry
    # Two different people with the same family name are not "the same author".
    csl = [_same_author(1, "One", 2020), _same_author(2, "Two", 2020, "Karl")]
    assert all("2020a" not in e for e in citations.format_bibliography(csl, "apa"))
    # Numbered styles never use year suffixes.
    csl = [_same_author(1, "One", 2020), _same_author(2, "Two", 2020)]
    for style in ("ieee", "nature", "acs", "vancouver"):
        assert all("2020a" not in e for e in citations.format_bibliography(csl, style))


def test_year_suffix_letters() -> None:
    assert [citations.year_suffix(n) for n in (0, 1, 25, 26, 27, 51, 52)] == [
        "a", "b", "z", "aa", "ab", "az", "ba"]


@pytest.mark.parametrize("style", ["acs", "chicago"])  # the title-case styles
def test_title_case_hyphenated_words(style) -> None:
    item = dict(HALPERN, title="Solid-organ transplantation in HIV-infected patients: "
                "state-of-the-art, anti-inflammatory X-ray and built-in p-type follow-up")
    (entry,) = citations.format_bibliography([citations.item_to_csl(item)], style)
    # CMOS 8.161 / pandoc: later elements capitalised, except stop words inside
    # the compound, the element after a bound prefix and after a single capital
    # letter. A single lower-case letter is a locant/symbol: it stays lower-case
    # and the next element is capitalised (ACS "p-Xylene"; pandoc "p-Type").
    assert ("Solid-Organ Transplantation in HIV-Infected Patients: State-of-the-Art, "
            "Anti-inflammatory X-ray and Built-In p-Type Follow-Up") in entry
    # Sentence-case styles are untouched.
    (vancouver,) = citations.format_bibliography([citations.item_to_csl(item)], "vancouver")
    assert "Solid-organ transplantation in HIV-infected patients: state-of-the-art" in vancouver


@pytest.mark.parametrize("style", ["apa", "chicago"])
def test_accented_names_sort_with_their_base_letter(style) -> None:
    def by(item_id, family):
        return citations.item_to_csl(dict(ARTICLE, id=item_id, doi=None,
                                          authors=[{"family": family, "given": "A."}]))
    csl = [by(1, "Zhou"), by(2, "Åberg"), by(3, "Østergaard"), by(4, "Brown"), by(5, "Adams")]
    families = [e.split(",")[0] for e in citations.format_bibliography(csl, style)]
    # Å sorts as A (Aberg < Adams), Ø as O; code-point order put both after Zhou.
    assert families == ["Åberg", "Adams", "Brown", "Østergaard", "Zhou"]


def test_sort_fold() -> None:
    assert citations.sort_fold("Åberg Ørsted Schütt Łukasz Straße") == "Aberg Orsted Schutt Lukasz Strasse"


# ---- Checked against pandoc --citeproc 3.9 with the bundled styles


@pytest.mark.parametrize("style", ["acs", "chicago"])  # the title-case styles
def test_title_case_keeps_lower_case_locants(style) -> None:
    item = dict(HALPERN, title="On the o-, m- and p-isomers of n-butyl and tert-butyl "
                "alcohol in a-Si films after X-ray and T-cell assays")
    (entry,) = citations.format_bibliography([citations.item_to_csl(item)], style)
    # Was "O-, M- and P-isomers of N-butyl": upper-casing a locant changes the
    # chemistry (P = phosphorus). pandoc and the ACS guide keep it lower-case.
    assert ("On the o-, m- and p-Isomers of n-Butyl and Tert-Butyl Alcohol in a-Si Films "
            "After X-ray and T-cell Assays") in entry
    # At the start of the title too (ACS: "p-Xylene").
    (first,) = citations.format_bibliography(
        [citations.item_to_csl(dict(HALPERN, title="p-xylene oxidation"))], style)
    assert "p-Xylene Oxidation" in first
    # The rule is uniform (as in pandoc): a lower-case "x-ray" in the data
    # becomes "x-Ray" (pandoc: "x-Ray"); Crossref normally has "X-ray".
    (lower,) = citations.format_bibliography(
        [citations.item_to_csl(dict(HALPERN, title="Soft x-ray scattering"))], style)
    assert "Soft x-Ray Scattering" in lower


def test_sentence_case_styles_leave_locants_alone() -> None:
    item = dict(HALPERN, title="p-xylene and n-butyl oxidation")
    for style in ("apa", "vancouver", "ieee", "nature"):
        (entry,) = citations.format_bibliography([citations.item_to_csl(item)], style)
        assert "p-xylene and n-butyl oxidation" in entry, style


def _untitled(item_id, title, year=2001, authors=()):
    return citations.item_to_csl(dict(ARTICLE, id=item_id, title=title, year=year, doi=None,
                                      authors=[{"family": f, "given": g} for f, g in authors]))


def test_chicago_sorts_authorless_items_by_title_not_after_every_author() -> None:
    csl = [_untitled(1, "Zebra notice"), _untitled(2, "Undated work", None, [("Brown", "Bob")]),
           _untitled(3, "Anonymous work"), _untitled(4, "Abbott study", 2001, [("Abbott", "Ann")])]
    entries = citations.format_bibliography(csl, "chicago")
    # pandoc 3.9 order; previously the quoted titles (key “Anonymous Work”) came last.
    assert [e[:12] for e in entries] == [
        "Abbott, Ann.", "“Anonymous W", "Brown, Bob. ", "“Zebra Notic"]


@pytest.mark.parametrize("style", ["apa", "chicago"])
def test_title_starting_with_a_quote_sorts_by_its_first_letter(style) -> None:
    csl = [_untitled(1, "Zebra notice"), _untitled(2, "“Quoted” title first"),
           _untitled(3, "Brown study", 2001, [("Brown", "Bob")])]
    entries = citations.format_bibliography(csl, style)
    assert "Brown" in entries[0] and "Quoted" in entries[1] and "Zebra" in entries[2]


def test_sort_text() -> None:
    assert citations.sort_text("“Åberg Work”") == "Aberg Work”"
    assert citations.sort_text("(Smith)") == "Smith)" and citations.sort_text("2001") == "2001"
    assert citations.sort_text("") == ""


@pytest.mark.parametrize("style", sorted(citations.BUNDLED_ALIASES))
def test_pages_win_over_article_number_in_every_style(style) -> None:
    # Pages are primary: with both, every style prints the pages, not the number.
    (entry,) = citations.format_bibliography(
        [citations.item_to_csl(dict(PLOS, pages="1-12"))], style)
    assert "e0193972" not in entry and "Art" not in entry
    assert f"1{D}12" in entry


def test_empty_selection_and_missing_fields() -> None:
    assert citations.format_bibliography([], "apa") == []
    bare = citations.item_to_csl({"id": 3, "item_type": "article", "title": "Only a title",
                                  "authors": []})
    (apa,) = citations.format_bibliography([bare], "apa")
    assert "Only a title" in apa and "None" not in apa


# ---- styles: lookup, custom directory -------------------------------------


def test_bundled_styles_are_real_csl_files() -> None:
    styles = citations.available_styles()
    for alias in citations.BUNDLED_ALIASES:
        path = styles[alias]
        assert path.is_file() and path.parent == citations.BUNDLED_DIR
        assert "<style" in path.read_text(encoding="utf-8")


def test_style_lookup_is_forgiving_and_strict() -> None:
    assert citations.resolve_style(" APA.csl ") == citations.resolve_style("apa")
    assert citations.resolve_style("american-chemical-society") == citations.resolve_style("acs")
    for bad in ("nope", "../apa", "C:/Windows/win.ini", ""):
        with pytest.raises(citations.CiteError, match="Unknown style"):
            citations.resolve_style(bad)


MINI_STYLE = """<?xml version="1.0" encoding="utf-8"?>
<style xmlns="http://purl.org/net/xbiblio/csl" class="in-text" version="1.0">
  <info>
    <title>Mini</title><id>http://example.com/mini</id><updated>2020-01-01T00:00:00+00:00</updated>
  </info>
  <citation><layout><text variable="title"/></layout></citation>
  <bibliography><layout>
    <names variable="author"><name form="short"/></names>
    <text value=" | "/><text variable="title"/>
  </layout></bibliography>
</style>
"""


def test_custom_csl_dir(tmp_path: Path) -> None:
    folder = tmp_path / "mycsl"
    folder.mkdir()
    (folder / "Mini.csl").write_text(MINI_STYLE, encoding="utf-8")
    csl = [citations.item_to_csl(ARTICLE)]
    assert "mini" in citations.available_styles(folder)
    assert citations.format_bibliography(csl, "mini", folder) == [
        "Smith, M\u00fcller | Spin torques in magnetic heterostructures"
    ]
    # Bundled styles are still there, and a custom file of the same name wins.
    assert citations.format_bibliography(csl, "apa", folder) == [EXPECTED["apa"]]
    (folder / "apa.csl").write_text(MINI_STYLE, encoding="utf-8")
    assert citations.format_bibliography(csl, "apa", folder)[0].endswith("| Spin torques in magnetic heterostructures")


def test_custom_csl_dir_from_environment(tmp_path: Path, monkeypatch) -> None:
    folder = tmp_path / "envcsl"
    folder.mkdir()
    (folder / "mini.csl").write_text(MINI_STYLE, encoding="utf-8")
    monkeypatch.setenv(citations.CSL_DIR_ENV, str(folder))
    assert "mini" in citations.available_styles()


def test_invalid_custom_style_is_a_clear_error(tmp_path: Path) -> None:
    (tmp_path / "broken.csl").write_text("<style>not csl at all", encoding="utf-8")
    (tmp_path / "wrong.csl").write_text("<root/>", encoding="utf-8")
    csl = [citations.item_to_csl(ARTICLE)]
    for name in ("broken", "wrong"):
        with pytest.raises(citations.CiteError, match=f"Cannot load style {name}.csl"):
            citations.format_bibliography(csl, name, tmp_path)


def test_edited_custom_style_is_reloaded(tmp_path: Path) -> None:
    path = tmp_path / "mini.csl"
    path.write_text(MINI_STYLE, encoding="utf-8")
    csl = [citations.item_to_csl(ARTICLE)]
    assert "|" in citations.format_bibliography(csl, "mini", tmp_path)[0]
    path.write_text(MINI_STYLE.replace('" | "', '" / "') + "\n<!-- edited -->\n", encoding="utf-8")
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 10_000_000))
    assert "/" in citations.format_bibliography(csl, "mini", tmp_path)[0]


def test_unknown_format() -> None:
    with pytest.raises(citations.CiteError, match="Unknown format"):
        citations.format_bibliography([citations.item_to_csl(ARTICLE)], "apa", fmt="rtf")


# ---- database access ------------------------------------------------------


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "c.sqlite"
    c = db.open_db(path)
    with c:
        db.insert_item(
            c, title=ARTICLE["title"], year=2020, journal="Physical Review B", volume="101",
            issue="4", pages="044401-044410", doi=ARTICLE["doi"], item_type="journal-article",
            authors=[("Smith", "Jane A."), ("M\u00fcller", "Karl")],
        )
        db.insert_item(c, title="Another study of things", year=2018, journal="Nature",
                       volume="555", pages="10-20", authors=[("Adams", "Zoe")])
    c.close()
    return path


def test_cite_items_from_db(db_path: Path) -> None:
    conn = db.open_db(db_path)
    try:
        assert citations.cite_items(conn, [1], "ieee") == [EXPECTED["ieee"]]
        two = citations.cite_items(conn, [2, 1, 2], "nature")  # duplicate cited once
        assert [e[:6] for e in two] == ["1. Ada", "2. Smi"]
        with pytest.raises(citations.UnknownItemError, match="Unknown item id.*9"):
            citations.cite_items(conn, [1, 9], "apa")
        before = conn.total_changes
        citations.cite_items(conn, [1], "apa")
        assert conn.total_changes == before
    finally:
        conn.close()


# ---- web route ------------------------------------------------------------


@pytest.fixture
def client(db_path: Path) -> TestClient:
    return TestClient(create_app(db_path), base_url="http://127.0.0.1:8765")


def test_route_text(client: TestClient) -> None:
    resp = client.get("/cite", params={"ids": "1", "style": "vancouver"})
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "text/plain; charset=utf-8"
    assert resp.text == EXPECTED["vancouver"] + "\n"


def test_route_default_style_is_apa_and_html(client: TestClient) -> None:
    assert client.get("/cite", params={"ids": "1"}).text == EXPECTED["apa"] + "\n"
    resp = client.get("/cite", params={"ids": "1", "style": "apa", "format": "html"})
    assert resp.headers["content-type"] == "text/html; charset=utf-8"
    assert resp.text.startswith('<div class="csl-entry">Smith, J. A., &amp; M')
    assert resp.text.endswith("</div>\n")


@pytest.mark.parametrize(("params", "status"), [
    ({}, 422),  # ids is required
    ({"ids": "a"}, 400),
    ({"ids": ","}, 400),
    ({"ids": "1", "style": "nope"}, 400),
    ({"ids": "1", "format": "rtf"}, 400),
    ({"ids": "1,99"}, 404),
])
def test_route_errors(client: TestClient, params, status) -> None:
    assert client.get("/cite", params=params).status_code == status


def test_route_is_get_only_and_host_checked(client: TestClient) -> None:
    assert client.post("/cite", headers={"Origin": "http://127.0.0.1:8765"}).status_code == 405
    assert client.get("/cite", params={"ids": "1"}, headers={"Host": "evil.example"}
                      ).status_code == 400


# ---- CLI ------------------------------------------------------------------


@pytest.fixture
def config_file(tmp_path: Path, db_path: Path) -> Path:
    root = tmp_path / "root"
    root.mkdir()
    cfg = tmp_path / "config.local.toml"
    cfg.write_text(
        f'onedrive_root = "{root.as_posix()}"\nmailto = "t@example.com"\n'
        f'db_path = "{db_path.as_posix()}"\nwatched_folders = []\n',
        encoding="utf-8",
    )
    return cfg


def run_cite(config_file: Path, *extra: str) -> int:
    return cli.main(["cite", "--config", str(config_file), *extra])


def test_cli_prints_citation(config_file: Path, capsysbinary) -> None:
    assert run_cite(config_file, "--style", "chicago", "--ids", "1") == 0
    assert capsysbinary.readouterr().out.decode("utf-8") == EXPECTED["chicago"] + "\n"


def test_cli_html_and_custom_dir(config_file: Path, tmp_path: Path, capsysbinary) -> None:
    folder = tmp_path / "mycsl"
    folder.mkdir()
    (folder / "mini.csl").write_text(MINI_STYLE, encoding="utf-8")
    assert run_cite(config_file, "--style", "mini", "--ids", "1,2", "--csl-dir", str(folder),
                    "--format", "html") == 0
    out = capsysbinary.readouterr().out.decode("utf-8")
    assert out == (
        '<div class="csl-entry">Smith, M\u00fcller | Spin torques in magnetic '
        'heterostructures</div>\n'
        '<div class="csl-entry">Adams | Another study of things</div>\n'
    )


def test_cli_errors_exit_2(config_file: Path, capsys) -> None:
    assert run_cite(config_file, "--style", "nope", "--ids", "1") == 2
    assert "Unknown style" in capsys.readouterr().err
    assert run_cite(config_file, "--ids", "99") == 2
    assert "Unknown item id" in capsys.readouterr().err
    assert run_cite(config_file, "--ids", "x") == 2
    assert run_cite(config_file.with_name("none.toml"), "--ids", "1") == 2
    with pytest.raises(SystemExit):  # --ids is required
        run_cite(config_file, "--style", "apa")


_CSL_BASE = {
    "id": "1", "type": "article-journal", "container-title": "J", "volume": "1",
    "page": "1-2", "issued": {"date-parts": [[2020]]}, "title": "T",
    "author": [{"family": "Smith", "given": "Jane"}],
}


def test_html_format_escapes_item_text() -> None:
    item = {**_CSL_BASE, "title": "Hi <script>alert(1)</script> & <i>x</i>"}
    [entry] = citations.format_bibliography([item], "apa", fmt="html")
    assert "<script>" not in entry and "&lt;script&gt;" in entry and "&amp;" in entry
    assert "<i>J</i>" in entry  # the style's own markup stays


@pytest.mark.parametrize("style", ["ieee", "chicago", "apa", "vancouver"])
def test_title_ending_in_a_period_gets_no_doubled_punctuation(style: str) -> None:
    [entry] = citations.format_bibliography([{**_CSL_BASE, "title": "Foo."}], style)
    assert ".." not in entry and ".," not in entry and ".”" not in entry.replace("Foo.”", "")


@pytest.mark.parametrize("given", ["小明", "محمد", "jane"])
def test_given_names_without_an_upper_case_initial_are_printed_whole(given: str) -> None:
    item = {**_CSL_BASE, "author": [{"family": "Wang", "given": given}]}
    for style in ("apa", "ieee"):
        [entry] = citations.format_bibliography([item], style)
        assert given in entry


def test_concurrent_renders_do_not_mix_up_entries() -> None:
    from concurrent.futures import ThreadPoolExecutor

    authorless = {k: v for k, v in _CSL_BASE.items() if k != "author"}
    authorless["title"] = "Anonymous editorial title"
    expected = {
        id(item): citations.format_bibliography([item], "apa") for item in (_CSL_BASE, authorless)
    }

    def render(item):
        return [citations.format_bibliography([item], "apa") == expected[id(item)] for _ in range(25)]

    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(render, [_CSL_BASE, authorless] * 2))
    assert all(all(r) for r in results)
