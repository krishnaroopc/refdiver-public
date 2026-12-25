"""Guess a paper's title from its first page (extraction step 3 input).

Pure layout heuristics over the text lines a PDF backend reports
(``pdfio.Line``: text, dominant font size, bold, top, bottom). Lines that
cannot be a title are dropped (running heads, journal banners, download
notices, e-mail and affiliation lines, numbers), and runs of adjacent lines in
the same large font become title candidates, largest font first. A cover or
notice page (ResearchGate, UMI, JSTOR) is skipped in favour of the next page. The
embedded metadata title is an extra candidate. Footnote-marker removal and the
dominant-size rule live in the PDF backend (see ``refdiver.pdfio``), not here.
No network, no database; callers must not open cloud-only files.

The result is a ranked list: callers try the candidates in order and still
verify any Crossref hit against the page text, so a wrong guess costs a
search, not a wrong match.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter

from refdiver.pdfio import Line, PdfDocument, clean_line

# Pages looked at: the first page that is not a cover/notice page among these.
MAX_TITLE_PAGES = 3
# Candidate limits.
MAX_LAYOUT_CANDIDATES = 4
MAX_TITLE_LINES = 5
MIN_TITLE_WORDS = 2
MIN_TITLE_CHARS = 10
MAX_TITLE_CHARS = 300
MAX_TITLE_WORDS = 30
# A single token this long is a title whose spaces the text layer lost.
MIN_SPACELESS_CHARS = 20
# Two guesses "agree" when one contains the other and it has this many letters/digits.
MIN_AGREE_CHARS = 15
# A title line is at least this much larger than body text (ratio of font sizes).
LARGER_THAN_BODY = 1.1
# Lines this close in font size (points) are "the same size".
SIZE_TOLERANCE = 0.75
# A line more than this many font sizes below the previous one starts a new block.
MAX_LINE_GAP_EM = 1.5
# Lines starting below this fraction of the page height are footers.
FOOTER_FRACTION = 0.92
# A page with less text than this (characters) and no usable lines is a notice
# page, not an article, so the next page is tried.
SPARSE_PAGE_CHARS = 400

_WS_RE = re.compile(r"\s+")

# Cover/notice pages that never carry the title in a usable form.
_COVER_PATTERNS = (
    re.compile(r"see discussions,? stats,? and author profiles"),  # ResearchGate
    re.compile(r"information to users"),  # ProQuest/UMI
    re.compile(r"reproduced from the microfilm master"),  # UMI
)
# JSTOR cover: "<TITLE> Author(s): ... Source: ...". The title is the text before it.
_JSTOR_AUTHOR_RE = re.compile(r"^author\(s\)\s*:", re.IGNORECASE)
_JSTOR_PAGE_RE = re.compile(r"author\(s\)\s*:.*?\bsource\s*:", re.IGNORECASE | re.DOTALL)

# Lines that are never (part of) a title.
_YEAR = r"(?:1[5-9]\d\d|20\d\d)"
_JUNK_LINE_RES = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        # Journal citation line: "Macromolecules 1991, 24, 5670-5675",
        # "Rheol Acta 28:511-519 (1989)": a year plus a page range or vol:page.
        rf"(?=.*\b{_YEAR}\b)(?=.*(?:\b\d+\s*[-–—]\s*\d+\b|\b\d+\s*:\s*\d+))",
        r"\bvol(?:ume)?\.?\s*\d+|\bno\.\s*\d+|\bpp?\.\s*\d+|\bissn\b",
        r"^arxiv\s*:",  # the margin stamp, often the largest type on the page
        r"downloaded from|all rights reserved|©|\(c\)\s*\d{4}|copyright",
        r"https?://|www\.|\bdoi\b|\b10\.\d{4,9}/",
        r"\b(?:received|accepted|published|revised|available online)\b.{0,20}\d",
        r"sage social science collections|contents lists available|journal homepage|sciencedirect",
        r"^(?:abstract|summary|keywords?|key words|article info|article history|introduction)\b",
        r"^(?:(?:original|research|review|regular|full|short|technical)\s+)?"
        r"(?:article|paper|letter|communication|report|note)s?\s*$",
        r"^(?:\*|†|corresponding author|present address|author to whom|electronic mail|e-?mail)",
        r"page \d+ of \d+",
        r"^by\s+\S+",  # "by A. Author" byline
        r"\b(?:fax|tel|phone)\b\s*[:.]|(?-i:\b[A-Z]{2}\s+\d{5}\b)|\bunited states\b",
        r"^\d+(?:\.\d+)*\.\s+[A-Z]",  # numbered section heading "1. Introduction"
        r"cite this article|you may also like|^scholarship at\b",
    )
)
_EMAIL_RE = re.compile(r"\S+@\S+")
# Affiliation: an institution word plus a comma or digit ("Department of X, University of Y").
_AFFILIATION_RE = re.compile(
    r"\b(?:universit\w*|department|dept\.|institut\w*|laborator\w*|school of|college|"
    r"faculty|hospital|polytechnic)\b",
    re.IGNORECASE,
)


def _normalize(text: str) -> str:
    """Lowercase letters and digits only, for comparing two guesses."""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed.casefold() if ch.isalnum())


def _is_cover_page(text: str) -> bool:
    flat = _WS_RE.sub(" ", text).lower()
    return any(p.search(flat) for p in _COVER_PATTERNS) or bool(_JSTOR_PAGE_RE.search(text))


def _is_junk_line(text: str) -> bool:
    """True for a line that cannot be part of a title (see module docstring)."""
    if sum(ch.isalpha() for ch in text) < 3:
        return True  # numbers, rules, page labels
    if _EMAIL_RE.search(text):
        return True
    if any(p.search(text) for p in _JUNK_LINE_RES):
        return True
    return bool(_AFFILIATION_RE.search(text)) and bool(re.search(r"[,\d]", text))


def _join(lines: list[Line]) -> str:
    """Join wrapped lines; ``poly-`` + ``urethane`` becomes ``polyurethane``."""
    text = lines[0].text
    for line in lines[1:]:
        if text.endswith("-") and line.text[:1].islower() and text[-2:-1].isalpha():
            text = text[:-1] + line.text
        else:
            text = f"{text} {line.text}"
    return text.strip().rstrip("*†‡ ").strip()


def _usable(title: str) -> bool:
    words = len(title.split())
    spaceless = words == 1 and len(title) >= MIN_SPACELESS_CHARS
    return (
        (MIN_TITLE_WORDS <= words <= MAX_TITLE_WORDS or spaceless)
        and MIN_TITLE_CHARS <= len(title) <= MAX_TITLE_CHARS
    )


def _is_caps(text: str) -> bool:
    letters = [ch for ch in text if ch.isalpha()]
    return len(letters) >= MIN_TITLE_CHARS and all(ch.isupper() for ch in letters)


def _body_size(lines: list[Line]) -> float:
    weight: Counter[float] = Counter()
    for line in lines:
        weight[line.size] += len(line.text)
    return max(weight.items(), key=lambda item: (item[1], -item[0]))[0] if weight else 0.0


def _layout_candidates(lines: list[Line], page_height: float) -> list[str]:
    """Title candidates from one page's lines, largest font first, then reading order."""
    if not lines:
        return []
    body = _body_size(lines)
    keep = [
        not _is_junk_line(line.text) and line.top < FOOTER_FRACTION * page_height
        for line in lines
    ]
    larger = [
        i for i, line in enumerate(lines) if keep[i] and line.size >= body * LARGER_THAN_BODY
    ]
    if larger:
        pool = larger
    else:
        # No line stands out by size (same-size typescript, theses): bold or
        # ALL-CAPS lines are the best remaining signal. Neither -> no guess.
        pool = [i for i, line in enumerate(lines) if keep[i] and (line.bold or _is_caps(line.text))]
    if not pool:
        return []

    sizes: list[float] = []
    for i in sorted(pool, key=lambda i: -lines[i].size):
        if not any(abs(lines[i].size - s) <= SIZE_TOLERANCE for s in sizes):
            sizes.append(lines[i].size)

    ranked: list[tuple[float, int, str]] = []
    in_pool = set(pool)
    for size in sizes:
        run: list[int] = []

        def flush() -> None:
            if run:
                title = _join([lines[i] for i in run])
                if _usable(title):
                    ranked.append((-size, run[0], title))
            run.clear()

        for i, line in enumerate(lines):
            if i not in in_pool or abs(line.size - size) > SIZE_TOLERANCE:
                flush()
                continue
            too_far = bool(run) and line.top - lines[run[-1]].bottom > MAX_LINE_GAP_EM * size
            if too_far or len(run) >= MAX_TITLE_LINES:
                flush()
            run.append(i)
        flush()
    ranked.sort()
    return [title for _, _, title in ranked]


def _jstor_cover_title(lines: list[Line]) -> str | None:
    """The title printed above "Author(s):" on a JSTOR cover page."""
    head: list[Line] = []
    for line in lines:
        if _JSTOR_AUTHOR_RE.match(line.text):
            break
        if not _is_junk_line(line.text):
            head.append(line)
    else:
        return None
    title = _join(head[:MAX_TITLE_LINES]) if head else ""
    return title if _usable(title) else None


def _agree(a: str, b: str) -> bool:
    """Equal ignoring case/spacing/punctuation, or one contains the other."""
    na, nb = _normalize(a), _normalize(b)
    short, long_ = sorted((na, nb), key=len)
    return len(short) >= MIN_AGREE_CHARS and short in long_


def _add(result: list[str], title: str | None) -> None:
    """Append ``title`` unless an equivalent guess is already there."""
    if title and _normalize(title) and _normalize(title) not in {_normalize(t) for t in result}:
        result.append(title)


def guess_titles(doc: PdfDocument, embedded_title: str | None = None) -> tuple[str, ...]:
    """Ranked title guesses for an open PDF; empty when the pages have no text.

    ``embedded_title`` is the metadata title with tool-artefact junk already
    removed (``extract._clean_title``). Ranking, best first:

    1. a JSTOR cover page's own title, when the first page is a JSTOR cover;
    2. the layout candidates of the first non-cover page (up to
       ``MAX_TITLE_PAGES`` pages in), largest font first, reading order within
       a size, up to ``MAX_LAYOUT_CANDIDATES``;
    3. the embedded title. When it agrees with a candidate (equal, or one
       contains the other: two independent sources) the pair moves to the
       front, the longer spelling first; otherwise it goes last.
    """
    guesses: list[str] = []
    for index in range(min(MAX_TITLE_PAGES, doc.page_count)):
        text = doc.page_text(index)
        lines = doc.page_lines(index)
        if _JSTOR_PAGE_RE.search(text):
            _add(guesses, _jstor_cover_title(lines))
        if _is_cover_page(text):
            continue
        candidates = _layout_candidates(lines, doc.page_height(index))
        if not candidates and len(text.strip()) < SPARSE_PAGE_CHARS:
            continue  # blank or notice-only page: try the next one
        for title in candidates[:MAX_LAYOUT_CANDIDATES]:
            _add(guesses, title)
        break

    if embedded_title:
        embedded = clean_line(embedded_title)
        agree = next((g for g in guesses if _agree(g, embedded)), None)
        if agree is None:
            _add(guesses, embedded)
        else:
            # Two independent sources agree: that title goes first, the longer
            # (more complete) of the two spellings ahead of the shorter.
            if _normalize(agree) == _normalize(embedded):
                # One title: keep the spelling with the better word spacing.
                pair = [embedded if embedded.count(" ") > agree.count(" ") else agree]
            else:
                pair = sorted((agree, embedded), key=lambda t: -len(_normalize(t)))
            guesses = pair + [g for g in guesses if g != agree]
    return tuple(guesses)
