"""PDF metadata and DOI extraction.

Opens a PDF through ``refdiver.pdfio``, reads the embedded metadata, and scans the
text of the first ``DOI_PAGES`` pages for DOIs. It does not touch the network or the
database. Callers must skip cloud-only OneDrive files *before* calling
``extract_pdf`` (opening one would re-hydrate it).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote

from refdiver import arxiv, pdfio
from refdiver.pdfio import ExtractError  # noqa: F401  (re-exported: defined in pdfio)
from refdiver.titleguess import guess_titles

DOI_PAGES = 2

# A DOI: "10." + 4-9 digit registrant + "/" + suffix. The suffix is a run of
# non-whitespace, non-control characters (some PDFs end a DOI with a stray
# \x02 or \x04 glyph). A line break directly after a "/" or "-" is treated as
# a wrapped DOI, and the next line's first token is appended (the break is
# removed). Other wraps cannot be told apart from a following word.
_DOI_RE = re.compile(
    r"(?<!\d)10\.\d{4,9}/[^\s\x00-\x1f\x7f]*"
    r"(?:(?<=[-/\xad‐‑])[ \t]*\r?\n[ \t]*[^\s\x00-\x1f\x7f]+)*"
)
# A label just before the match: "doi:", "DOI ", "doi.org/", "dx.doi.org/".
_LABEL_RE = re.compile(r"doi(?:\.org)?\s*[:/]?\s*$", re.IGNORECASE)
_TRAILING_PUNCT = ".,;:!?\"'*‘’‚‛“”„‟–—…†‡"
# Never part of a DOI: soft hyphen, zero-width and bidi marks, BOM (PDF text
# layers leave them next to or inside a DOI). U+2010/2011 are hyphens.
_INVISIBLE_RE = re.compile("[\xad\u200b-\u200f\u2028\u2029\u202a-\u202e\u2060\ufeff]")
_BRACKETS = {")": "(", "]": "[", "}": "{", ">": "<"}

# An Elsevier PII (Publisher Item Identifier) as printed on the first page or
# put in the embedded title: "S0142-9612(97)00245-7", or without the "S" on
# papers from before about 1995: ISSN, (year), 5-digit number, check
# character (a digit or letter). Elsevier's DOI for the paper is
# ``ELSEVIER_PII_PREFIX`` + the PII.
_PII_RE = re.compile(
    r"(?<![\w-])(s?\d{4}-\d{3}[\dx])\s*\((\d{2})\)\s*(\d{5})\s*-\s*([\da-z])(?!\w)",
    re.IGNORECASE,
)
ELSEVIER_PII_PREFIX = "10.1016/"

# Book-chapter PIIs: the ISBN-13 of the book, a 5-digit chapter number and a
# check character, printed either in the DOI form "B978-0-08-096701-1.00033-1"
# or compact "B9780080967011000331" (embedded titles). The compact form needs
# the ISBN hyphenated, which depends on the publisher prefix; only Elsevier's
# are known (``_ELSEVIER_ISBN_PREFIXES``), any other prefix gives no candidate.
_BOOK_PII_HYPHENATED_RE = re.compile(
    r"(?<![\w-])(B97[89]-\d-\d+-\d+-\d)\s*\.\s*(\d{5})\s*-\s*([\dX])(?!\w)", re.IGNORECASE
)
_BOOK_PII_COMPACT_RE = re.compile(r"(?<![\w-])B(97[89])(\d{10})(\d{5})([\dX])(?!\w)", re.IGNORECASE)
# ISBN digits after the 978/979 prefix -> length of "registration group +
# publisher" in those digits (e.g. "012" = group 0, publisher 12).
_ELSEVIER_ISBN_PREFIXES = {
    "012": 3, "008": 3, "0444": 4, "0323": 4, "0443": 4, "07506": 5,
    "14160": 5, "14377": 5, "14557": 5, "185617": 6, "159749": 6,
}

# Embedded titles that are tool artefacts rather than real titles.
_JUNK_TITLE_RE = re.compile(
    r"^(untitled|microsoft word\s*-.*|.*\.(docx?|tex|pdf|indd|pptx?|rtf)"
    r"|arxiv\s*:.*"  # the margin stamp, taken for the title by the PDF producer
    r"|pii\s*:?\s*[sb]?\d{4}-?\d{3}[\dx].*|pii\s*:?\s*b97[89]-.*)$",
    re.IGNORECASE,
)
_METADATA_DOI_FIELDS = ("title", "subject", "keywords")


@dataclass(frozen=True)
class DoiCandidate:
    """One DOI found in a PDF. ``page`` is 1-based; 0 means embedded metadata."""

    doi: str
    page: int
    labeled: bool


@dataclass(frozen=True)
class ExtractionResult:
    """What ``extract_pdf`` learned from one PDF."""

    title: str | None
    author: str | None
    candidates: list[DoiCandidate] = field(default_factory=list)
    has_text_layer: bool = False
    page_count: int = 0
    # Raw text of the pages that were read (at most ``DOI_PAGES``), in order.
    # Used to check that a Crossref hit is really this paper.
    page_texts: tuple[str, ...] = ()
    # Ranked title guesses from the page layout plus the embedded title
    # (``titleguess.guess_titles``); empty when there is no usable text.
    title_guesses: tuple[str, ...] = ()

    @property
    def dois(self) -> list[str]:
        """All distinct candidate DOIs, best first."""
        return [c.doi for c in self.candidates]

    @property
    def doi(self) -> str | None:
        """The best candidate DOI, or None when none was found."""
        return self.candidates[0].doi if self.candidates else None


def normalize_doi(raw: str) -> str | None:
    """Clean a raw DOI match: join wraps, drop trailing punctuation, lowercase.

    Returns None if nothing usable remains after the "10.xxxx/" prefix.
    """
    doi = re.sub(r"\s+", "", _INVISIBLE_RE.sub("", raw))
    doi = doi.replace("\u2010", "-").replace("\u2011", "-")
    if "%" in doi:
        doi = unquote(doi)
    while doi:
        last = doi[-1]
        if last in _TRAILING_PUNCT:
            doi = doi[:-1]
        elif last in _BRACKETS and doi.count(last) > doi.count(_BRACKETS[last]):
            doi = doi[:-1]  # unbalanced closer, e.g. "(see 10.1000/x)"
        else:
            break
    doi = doi.lower()
    match = re.fullmatch(r"10\.\d{4,9}/(.+)", doi)
    return doi if match else None


def find_dois(text: str) -> list[tuple[str, bool]]:
    """Find DOIs in ``text``; returns (normalized_doi, labeled) in text order.

    ``labeled`` is True when the DOI is preceded by "doi", "doi:" or a
    "doi.org/" URL. Duplicates are collapsed, keeping the first occurrence
    (labeled if any occurrence was).
    """
    found: dict[str, bool] = {}
    for match in _DOI_RE.finditer(text):
        doi = normalize_doi(match.group(0))
        if doi is None:
            continue
        before = text[max(0, match.start() - 24) : match.start()]
        labeled = _LABEL_RE.search(before) is not None
        found[doi] = found.get(doi, False) or labeled
    return list(found.items())


def find_pii_dois(text: str) -> list[str]:
    """DOIs derived from Elsevier PIIs in ``text`` (see ``_PII_RE``), in text order.

    The DOI is a guess: a PII from another publisher gives a DOI Crossref
    does not know, and the caller's title check still applies. Book-chapter
    PIIs ("B978-0-08-096701-1.00033-1" or compact) follow the journal ones.
    """
    found: dict[str, None] = {}
    for match in _PII_RE.finditer(text):
        issn, year, number, check = match.groups()
        found.setdefault(f"{ELSEVIER_PII_PREFIX}{issn}({year}){number}-{check}".lower(), None)
    for match in _BOOK_PII_HYPHENATED_RE.finditer(text):
        isbn, chapter, check = match.groups()
        found.setdefault(f"{ELSEVIER_PII_PREFIX}{isbn}.{chapter}-{check}".lower(), None)
    for match in _BOOK_PII_COMPACT_RE.finditer(text):
        prefix, rest, chapter, check = match.groups()
        isbn = _hyphenate_elsevier_isbn(prefix, rest)
        if isbn is not None:
            found.setdefault(f"{ELSEVIER_PII_PREFIX}b{isbn}.{chapter}-{check}".lower(), None)
    return list(found)


def _hyphenate_elsevier_isbn(prefix: str, rest: str) -> str | None:
    """"978" + 10 digits -> "978-0-08-096701-1", or None for a publisher not in the table."""
    body = rest[:-1]  # without the ISBN check digit
    for known, length in _ELSEVIER_ISBN_PREFIXES.items():
        if body.startswith(known):
            return f"{prefix}-{body[0]}-{body[1:length]}-{body[length:]}-{rest[-1]}"
    return None


def _clean_meta(value: str | None) -> str | None:
    value = (value or "").strip()
    return value or None


def _clean_title(value: str | None) -> str | None:
    title = _clean_meta(value)
    if title is None or _JUNK_TITLE_RE.match(title):
        return None
    return title


def extract_pdf(path: str | Path) -> ExtractionResult:
    """Extract embedded metadata and DOI candidates from a PDF.

    Candidate order: DOIs in embedded metadata first (page 0), then page 1,
    then page 2; within a page, labeled DOIs ("doi:", doi.org URLs) before
    unlabeled ones, then in reading order, then DOIs derived from Elsevier
    PIIs. The DOI for page 1's arXiv stamp comes right after page 1's labeled
    DOIs, so the published version, if the page names one, is tried first. Only the
    first ``DOI_PAGES`` pages are read.

    Raises ExtractError if the file cannot be opened or needs a password.
    """
    with pdfio.open_pdf(path) as doc:
        meta = doc.metadata
        candidates: list[DoiCandidate] = []
        seen: set[str] = set()

        def add(doi: str, page: int, labeled: bool) -> None:
            doi = arxiv.canonical_doi(doi)
            if doi not in seen:
                seen.add(doi)
                candidates.append(DoiCandidate(doi, page, labeled))

        for key in _METADATA_DOI_FIELDS:
            for doi, labeled in find_dois(meta.get(key) or ""):
                add(doi, 0, labeled)
        for key in _METADATA_DOI_FIELDS:
            for doi in find_pii_dois(meta.get(key) or ""):
                add(doi, 0, False)

        has_text = False
        page_texts: list[str] = []
        for index in range(min(DOI_PAGES, doc.page_count)):
            text = doc.page_text(index)
            page_texts.append(text)
            has_text = has_text or bool(text.strip())
            page_hits = find_dois(text)
            # Labeled first, reading order preserved within groups.
            for doi, labeled in page_hits:
                if labeled:
                    add(doi, index + 1, True)
            if index == 0:
                for doi in arxiv.find_stamp_dois(text):
                    add(doi, 1, True)
            for doi, labeled in page_hits:
                if not labeled:
                    add(doi, index + 1, False)
            for doi in find_pii_dois(text):
                add(doi, index + 1, False)

        title = _clean_title(meta.get("title"))
        return ExtractionResult(
            title=title,
            author=_clean_meta(meta.get("author")),
            candidates=candidates,
            has_text_layer=has_text,
            page_count=doc.page_count,
            page_texts=tuple(page_texts),
            title_guesses=guess_titles(doc, title),
        )
