"""Sanity checks that a Crossref hit really is the PDF it was found in.

A DOI printed on page 1-2 is not always the paper's own: it can be a cited
reference, or (in a Supporting Information file) the main article's DOI.
These pure functions let the pipeline accept a hit as ``matched`` only when
the evidence agrees, and send everything else to ``needs_review``.

- ``title_in_text``: most of the Crossref title's words appear close
  together in the PDF text. Tolerant to case, accents (also the detached
  ``o¨`` form old PDFs produce), punctuation, line breaks, hyphenation
  (``nano-\\nparticles``), ligatures, footnote digits glued to words, and
  markup/LaTeX in the title. Small function words are ignored.
- ``strip_references``: drops everything from a "References" heading on, so
  a cited paper's title in the reference list does not count as evidence.
- ``looks_like_supporting_info``: page 1 opens like an SI/ESI document.
- ``title_similarity``: how close two spellings of a title are (title search).
- ``family_name_in_text`` / ``year_in_text``: corroboration for a title-search
  hit (the hit's first author or year printed on the page).
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from difflib import SequenceMatcher

# Fraction of the title's content words that must be found (3 of 4, 6 of 8).
TITLE_MATCH_FRACTION = 0.75
MIN_TOKEN_LEN = 3
# Shortest title (letters and digits) that ``title_letters_in_text`` accepts.
MIN_RUN_LETTERS = 20

# Function words that say nothing about which paper this is. Words shorter
# than MIN_TOKEN_LEN are dropped anyway.
STOPWORDS = frozenset(
    """
    the and for with from into onto via its are was were has have had our
    their this that these those than but not nor can may upon over under
    between within among through toward towards about after before during
    les des une und der die das von zur zum del los las
    """.split()
)

# Spacing accents that old PDFs emit next to the base letter ("Schro¨dinger").
_SPACING_ACCENTS = dict.fromkeys(
    map(ord, "¨´`ˆ˜¸ˇ˘˚˝¯˙"), None
)
_SOFT_HYPHEN = {0x00AD: None}
_LATEX_COMMAND_RE = re.compile(r"\\[A-Za-z]+")
_MARKUP_RE = re.compile(r"<[^>]+>")
_TOKEN_RE = re.compile(r"[^\W_]+")

_REFERENCES_HEADING_RE = re.compile(
    r"^[ \t]*(?:\d+\.?[ \t]*)?"
    r"(?:references?(?:[ \t]+and[ \t]+notes|[ \t]+cited|[ \t]+list)?|"
    r"cited[ \t]+references|notes[ \t]+and[ \t]+references|endnotes|"
    r"bibliography|literature[ \t]+cited|works[ \t]+cited|"
    r"literatur|r[ée]f[ée]rences(?:[ \t]+bibliographiques)?|referencias|riferimenti)"
    r"[ \t]*:?[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)

# "Supporting Information", "Supplementary Materials", "Electronic
# Supplementary Information (ESI)", ... either ending the line or followed by
# "for"/"to"/"of"/"accompanying" (the SI's own heading). A main article that
# merely mentions its SI ("Supplementary Information The online version
# contains ...", ACS's "Supporting Information" marker under the abstract
# box) does not match, or not within the first lines.
_SI_PHRASE_RE = re.compile(
    r"(?:^|[^\w])(?:electronic\s+)?(?:supporting|supplementary|supplemental)\s+"
    r"(?:information|info|materials?|data|online\s+material|text|notes?|methods?|"
    r"figures?(?:\s+and\s+tables)?)"
    r"(?:\s*\((?:esi|si|esm)\))?"
    r"\s*(?:[:.]?\s*$|(?:for|to|of|accompanying)\b)",
    re.IGNORECASE,
)
SI_HEADER_LINES = 5


def _fold(text: str) -> str:
    """Casefold and strip accents/markup so only comparable letters remain."""
    text = text.translate(_SPACING_ACCENTS).translate(_SOFT_HYPHEN)
    text = unicodedata.normalize("NFKD", text)  # also splits ligatures (fi)
    text = "".join(c for c in text if not unicodedata.combining(c))
    return text.casefold()


def tokenize(text: str) -> list[str]:
    """Folded alphanumeric tokens in reading order (punctuation separates)."""
    return _TOKEN_RE.findall(_fold(text))


def title_tokens(title: str) -> list[str]:
    """Distinct content words of a title (markup, LaTeX commands, numbers,
    short words and stopwords removed), in order."""
    title = _LATEX_COMMAND_RE.sub(" ", _MARKUP_RE.sub(" ", title))
    seen: dict[str, None] = {}
    for tok in tokenize(title):
        if len(tok) >= MIN_TOKEN_LEN and not tok.isdigit() and tok not in STOPWORDS:
            seen.setdefault(tok, None)
    return list(seen)


def strip_references(text: str) -> str:
    """Text before the first line that is only a references heading."""
    match = _REFERENCES_HEADING_RE.search(text)
    return text[: match.start()] if match else text


def title_in_text(title: str | None, text: str) -> bool:
    """True if most of ``title``'s content words occur close together in ``text``.

    "Close together" means within a window of ``2 * n + 10`` text tokens for
    ``n`` title words, so the words must come from one place (the title on
    the page), not be scattered over two pages of related vocabulary. A text
    token matches a title word if equal, equal after dropping trailing
    digits (footnote markers), or when two adjacent tokens join to it (line
    or hyphen break, detached accent, ``TiO 2``). An empty title is never
    verified.
    """
    words = title_tokens(title or "")
    if not words:
        return False
    wanted = set(words)
    toks = tokenize(text)
    events: list[tuple[int, str]] = []
    for i, tok in enumerate(toks):
        forms = {tok, tok.rstrip("0123456789")}
        if i + 1 < len(toks):
            forms.add(tok + toks[i + 1])
        events.extend((i, w) for w in forms & wanted)
    if not events:
        return False
    events.sort()
    positions = [p for p, _ in events]
    window = 2 * len(words) + 10
    best = 0
    counts: Counter[str] = Counter()
    lo = 0
    for pos, word in events:  # two pointers over events sorted by position
        counts[word] += 1
        while positions[lo] <= pos - window:
            old = events[lo][1]
            counts[old] -= 1
            if not counts[old]:
                del counts[old]
            lo += 1
        best = max(best, len(counts))
    return best >= TITLE_MATCH_FRACTION * len(words)


def title_letters_in_text(title: str | None, text: str) -> bool:
    """True if ``title``'s letters and digits occur in ``text`` as one unbroken run.

    For text layers that lost their spaces ("TheLargeNLimitof..."), where
    ``title_in_text`` finds no words. Titles under ``MIN_RUN_LETTERS`` never match.
    """
    letters = _letters_and_digits(title or "")
    return len(letters) >= MIN_RUN_LETTERS and letters in _letters_and_digits(text)


def looks_like_supporting_info(page1_text: str) -> bool:
    """True if one of page 1's first lines is an SI/ESI heading."""
    lines = [line.strip() for line in page1_text.splitlines() if line.strip()]
    return any(_SI_PHRASE_RE.search(line) for line in lines[:SI_HEADER_LINES])


def _letters_and_digits(text: str) -> str:
    """Folded letters and digits only: markup, LaTeX, punctuation and spaces dropped."""
    text = _LATEX_COMMAND_RE.sub(" ", _MARKUP_RE.sub(" ", text))
    return "".join(tokenize(text))


def title_similarity(a: str | None, b: str | None) -> float:
    """Similarity of two titles in [0, 1]; 1.0 means the same letters and digits.

    Both titles are folded (case, accents, ligatures, markup) and reduced to
    their letters and digits with every space and punctuation mark removed,
    so a text layer that lost its spaces ("ViscoelasticRelaxationof...")
    compares equal to the spaced title. The score is difflib's
    ``SequenceMatcher.ratio()`` on those two strings: ``2 * M / T`` with
    ``M`` matched characters and ``T`` the total length of both. A title
    that is a prefix of the other (a missing subtitle) scores
    ``2 * len(short) / (len(short) + len(long))``. An empty title scores 0.
    """
    x, y = _letters_and_digits(a or ""), _letters_and_digits(b or "")
    if not x or not y:
        return 0.0
    return SequenceMatcher(None, x, y, autojunk=False).ratio()


def family_name_in_text(family: str | None, text: str) -> bool:
    """True if every word (2+ letters) of a family name is a word of ``text``.

    Folded like ``title_in_text`` (case, accents), so "Müller-Plathe" is
    found as "MULLER-PLATHE"; "O'Brien" needs only "brien". A name with no
    word of 2+ characters is never found.
    """
    words = [w for w in tokenize(family or "") if len(w) >= 2]
    if not words:
        return False
    present = set(tokenize(text))
    return all(w in present for w in words)


def year_in_text(year: int | None, text: str) -> bool:
    """True if ``year`` appears as a word of ``text`` ("1991," counts, "19912" does not)."""
    if not year:
        return False
    return str(year) in set(tokenize(text))
