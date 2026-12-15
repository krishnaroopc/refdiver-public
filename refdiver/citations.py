"""Formatted citations (CSL) for library items (read-only: never writes to the database).

Choices worth knowing:
- Formatting is done by ``citeproc-py`` from real CSL files. Six styles are
  bundled in ``refdiver/csl/`` (CC BY-SA 3.0, from the CSL style repository):
  ``apa`` (APA 7th), ``ieee``, ``nature``, ``acs`` (American Chemical
  Society), ``vancouver`` (NLM "Citing Medicine", citation-sequence) and
  ``chicago`` (Chicago 18th, author-date). Locale files come from
  ``citeproc-py`` itself (it ships the full CSL locale set); styles are
  rendered with their own default locale, else ``en-US``.
- Custom styles: any ``*.csl`` in the custom directory (``--csl-dir``, else
  the ``REFDIVER_CSL_DIR`` environment variable, else ``<data folder>/csl``, i.e. ``<repo>/csl`` from source) is
  available under its file name without ``.csl`` (case-insensitive). A custom
  style with the same name as a bundled one or alias replaces it. Only
  independent styles work (``citeproc-py`` cannot follow dependent styles).
- Items become CSL-JSON in ``item_to_csl``; the item type is mapped through
  ``bibtex.entry_type`` so both vocabularies of ``items.item_type`` behave
  as in the BibTeX export.
- Order: author-date styles (APA, Chicago) sort their bibliography; numbered
  styles (IEEE, Nature, ACS, Vancouver) number entries in the order the ids
  were given. Duplicate ids are cited once.
- Year suffixes: ``citeproc-py`` has no disambiguation, so for styles whose
  ``cs:citation`` asks for ``disambiguate-add-year-suffix`` (APA, Chicago)
  refdiver adds it itself: entries with the same authors (family name +
  initials, in order; the title for authorless items) and the same year get
  ``a``, ``b``, ... in bibliography order (APA 9.47: by title), so two
  ``Smith (2020)`` entries print ``2020a`` and ``2020b``. No-date items get
  ``n.d.-a``. Only the bibliography is produced, so this is the
  reference-list rule, not full in-text disambiguation.
- Article numbers (Crossref ``article-number``): real pages are primary.
  With pages, CSL gets only ``page`` (no ``number``: APA, IEEE, Vancouver
  and Chicago print ``number`` *instead of* the pages if it is present).
  Without pages, the article number goes to ``number`` (APA "Article e1",
  IEEE "Art. no. e1") and to ``page`` (styles that only print ``page``).
  The BibTeX mapping is documented in ``bibtex.py``.
- Known ``citeproc-py`` limits: no ``second-field-align`` and no
  ``punctuation-in-quote`` (both handled below). Outright bugs (abbreviated
  page ranges, ``initialize="false"``, capitalising Greek letters,
  substituted variables printed twice, hyphenated words in title case,
  locants such as ``p-``/``n-`` upper-cased, accented names and quoted
  authorless titles sorting after Z) are fixed in ``_patch_citeproc``.
- ``citeproc-py`` does not implement ``punctuation-in-quote``; when the
  style's locale sets it (en-US does), a ``.`` or ``,`` right after a closing
  curly quote is moved inside it (``“Title,”``), and ``?.`` loses the period.
  A ``?.`` / ``!.`` anywhere else (before a space, a tag or the end) also loses
  the period; URLs are not touched.
- ``citeproc-py`` does not implement ``second-field-align``, so numbered
  labels would run into the text (``[1]Smith``); for styles declaring
  ``citation-format="numeric"`` a space is inserted.
"""

from __future__ import annotations

import argparse
import html
import os
import re
import sqlite3
import sys
import threading
import unicodedata
import warnings
from collections.abc import Iterable, Sequence
from functools import lru_cache
from pathlib import Path
from typing import Any

from lxml import etree

from refdiver import bibtex, db
from refdiver.config import resolve_data_dir

# Package-relative, so a frozen build finds it inside the bundle (PyInstaller
# keeps ``__file__`` under its bundle folder; the spec collects ``csl/``).
BUNDLED_DIR = Path(__file__).resolve().parent / "csl"
CSL_DIR_ENV = "REFDIVER_CSL_DIR"

# Short name -> bundled file stem. The file stems themselves also work.
BUNDLED_ALIASES = {
    "apa": "apa",
    "ieee": "ieee",
    "nature": "nature",
    "acs": "american-chemical-society",
    "vancouver": "nlm-citation-sequence",
    "chicago": "chicago-author-date",
}
FORMATS = ("text", "html")

# bibtex.entry_type() result -> CSL type.
_CSL_TYPE = {
    "article": "article-journal",
    "inproceedings": "paper-conference",
    "proceedings": "book",
    "book": "book",
    "incollection": "chapter",
    "techreport": "report",
    "phdthesis": "thesis",
    "misc": "document",
}
# Crossref types that have a better CSL type than their BibTeX equivalent.
_CSL_TYPE_OVERRIDE = {
    "posted-content": "article",
    "preprint": "article",
    "dataset": "dataset",
    "standard": "standard",
}
_PREPRINT_TYPES = ("posted-content", "preprint")
# Numbered label (``[1]``, ``(1)``, ``1.``) glued to the start of an entry.
_LABEL_RE = re.compile(r"^(\[\d+\]|\(\d+\)|\d+\.)(?=\S)")
# Closing quote followed by . or , (moved inside the quote, as US English wants).
_QUOTE_PUNCT_RE = re.compile(r"”([.,])")
# ``?.`` / ``!.`` after a title that ends in ? or ! (the period is redundant).
# Only before whitespace, a closing tag or the end, so URLs are untouched.
_REDUNDANT_PERIOD_RE = re.compile(r"([?!])\.(?=\s|$|<)")
# A title that already ends in "." plus the style's own "." or "," (``Foo..”``, ``Foo.,”``).
_DOUBLE_PUNCT_RE = re.compile(r"\.([.,])(?=”)")
# citeproc-py keeps per-render state on the cached styles (and in ``_patch_citeproc``):
# the web server renders in worker threads, so one render at a time.
_RENDER_LOCK = threading.RLock()
# CSL variables that hold text; ``format_bibliography`` escapes them for the html format.
_CSL_TEXT_KEYS = ("title", "container-title", "publisher", "volume", "issue", "page", "number",
                  "DOI", "URL", "abstract")
_CSL_NS = {"cs": "http://purl.org/net/xbiblio/csl"}


class CiteError(ValueError):
    """Bad citation request (unknown style, unreadable style file)."""


class UnknownItemError(CiteError):
    """An item id that is not in the library."""


# --------------------------------------------------------------------------
# Items -> CSL-JSON
# --------------------------------------------------------------------------


def csl_type(item_type: str | None, has_container: bool = True) -> str:
    """CSL item type for an ``items.item_type`` value (reusing the BibTeX mapping)."""
    key = (item_type or "").strip().lower()
    if key in _CSL_TYPE_OVERRIDE:
        return _CSL_TYPE_OVERRIDE[key]
    return _CSL_TYPE[bibtex.entry_type(item_type, has_container)]


def item_to_csl(item: dict[str, Any], csl_id: str | None = None) -> dict[str, Any]:
    """Convert a ``db.get_item`` dict to a CSL-JSON item; empty fields are left out.

    A name without a given part (a collaboration) becomes a ``literal`` name.
    """
    container = (item.get("journal") or "").strip()
    out: dict[str, Any] = {
        "id": csl_id if csl_id is not None else str(item["id"]),
        "type": csl_type(item.get("item_type"), bool(container)),
    }
    # A preprint's "journal" is the server (arXiv, PsyArXiv): it is the
    # publisher, not a container, or styles print "In arXiv.".
    preprint = (item.get("item_type") or "").strip().lower() in _PREPRINT_TYPES
    authors = []
    for a in item.get("authors") or []:
        family, given = (a["family"] or "").strip(), (a["given"] or "").strip()
        if family and given:
            authors.append({"family": family, "given": given})
        elif family:
            authors.append({"literal": family})
    if authors:
        out["author"] = authors
    if item.get("year"):
        out["issued"] = {"date-parts": [[int(item["year"])]]}
    for key, value in (
        ("title", item.get("title")),
        ("publisher" if preprint else "container-title", container),
        ("volume", item.get("volume")),
        ("issue", item.get("issue")),
        ("page", item.get("pages")),
        ("DOI", item.get("doi")),
        ("URL", item.get("url")),
        ("abstract", item.get("abstract")),
    ):
        text = " ".join(str(value).split()) if value is not None else ""
        if text:
            out[key] = text
    # Journals that number articles instead of paging them (APS, PLoS, Nat.
    # Commun.): ``number`` makes APA print "Article e1" and IEEE "Art. no. e1".
    # Other styles only print ``page``, so it is set too, but only when there
    # are no real pages. Real pages win everywhere: ``number`` is then left
    # out, because APA, IEEE, Vancouver and Chicago print ``number`` in place
    # of the pages whenever it is set.
    article_number = " ".join(str(item.get("article_number") or "").split())
    if article_number and "page" not in out:
        out["number"] = article_number
        out["page"] = article_number
    return out


# --------------------------------------------------------------------------
# Styles
# --------------------------------------------------------------------------


def custom_dir(csl_dir: str | Path | None = None) -> Path:
    """The custom style directory: argument, else environment, else ``<data folder>/csl``
    (the repo root's ``csl`` when run from source)."""
    if csl_dir is not None:
        return Path(csl_dir)
    env = os.environ.get(CSL_DIR_ENV, "").strip()
    return Path(env) if env else resolve_data_dir() / "csl"


def available_styles(csl_dir: str | Path | None = None) -> dict[str, Path]:
    """Style name -> file, bundled ones first, custom ones replacing same names.

    A missing custom directory is fine (no custom styles).
    """
    styles: dict[str, Path] = {}
    for path in sorted(BUNDLED_DIR.glob("*.csl")):
        styles[path.stem.lower()] = path
    for alias, stem in BUNDLED_ALIASES.items():
        styles[alias] = BUNDLED_DIR / f"{stem}.csl"
    folder = custom_dir(csl_dir)
    if folder.is_dir():
        for path in sorted(folder.glob("*.csl")):
            styles[path.stem.lower()] = path
    return styles


def resolve_style(name: str, csl_dir: str | Path | None = None) -> Path:
    """File for a style name (case-insensitive, optional ``.csl``); ``CiteError`` if unknown."""
    key = name.strip().lower()
    key = key[:-4] if key.endswith(".csl") else key
    styles = available_styles(csl_dir)
    if key not in styles:
        raise CiteError(f"Unknown style {name!r}. Available: {', '.join(sorted(styles))}")
    return styles[key]


@lru_cache(maxsize=16)
def _load_style(path: str, mtime_ns: int):
    """Parse and validate one CSL file (cached; the mtime makes edits take effect)."""
    from citeproc import CitationStylesStyle

    try:
        return CitationStylesStyle(path, validate=True)
    except Exception as exc:  # citeproc raises assorted types for bad styles
        raise CiteError(f"Cannot load style {Path(path).name}: {exc}") from exc


def load_style(path: Path):
    """Load a style file, raising ``CiteError`` if it is missing or not a valid CSL style."""
    try:
        mtime = path.stat().st_mtime_ns
    except OSError as exc:
        raise CiteError(f"Cannot read style {path.name}: {exc}") from exc
    return _load_style(str(path), mtime)


def _is_numbered(path: Path) -> bool:
    """True if the style declares ``citation-format="numeric"`` in its info block."""
    root = etree.parse(str(path)).getroot()
    return bool(root.xpath(
        "cs:info/cs:category[@citation-format='numeric']", namespaces=_CSL_NS
    ))


# --------------------------------------------------------------------------
# Formatting
# --------------------------------------------------------------------------


# Greek letters (incl. symbol forms such as ϕ, ϑ): never upper-cased by text-case.
_GREEK_LOWER = re.compile(r"[Ͱ-Ͽἀ-῿]")
# A word that starts with one lower-case letter and a hyphen: a locant or a
# symbol (``p-xylene``, ``n-butyl``, ``o-``, ``p-type``, ``a-Si``). Its case
# carries meaning (``P-xylene`` reads as phosphorus), so it is never
# upper-cased (ACS: ``p-Xylene``, ``n-Butyl``; pandoc does the same).
_LOWER_LETTER_PREFIX = re.compile(r"[a-z]-")
# Leading punctuation of a sort key (the curly quotes Chicago puts around a
# title that stands in for a missing author), ignored when sorting.
_SORT_LEADING_PUNCT = re.compile(r"^[\W_]+")
# Prefixes that cannot stand alone as words: in title case the element after
# them stays lower-case (CMOS 8.161: "Anti-inflammatory", "Non-equilibrium").
_BOUND_PREFIXES = frozenset(
    "anti bi co de extra hyper hypo infra inter intra macro meta micro mid mini multi "
    "nano neo non para post pre pro proto pseudo quasi re semi sub supra trans tri "
    "ultra un".split()
)
# Letters that Unicode decomposition does not fold to ASCII (for sort keys).
_SORT_FOLD = str.maketrans({
    "Ø": "O", "ø": "o", "Æ": "AE", "æ": "ae", "Œ": "OE", "œ": "oe", "ß": "ss",
    "Ł": "L", "ł": "l", "Đ": "D", "đ": "d", "Þ": "Th", "þ": "th", "ð": "d", "ı": "i",
})
_patched = False


def sort_fold(text: str) -> str:
    """Sort form of a string: accents removed (``Åberg`` -> ``Aberg``, ``Øst`` -> ``Ost``).

    English-language reference lists alphabetise accented letters with their
    base letter; code-point order would put ``Å`` after ``Z``.
    """
    decomposed = unicodedata.normalize("NFKD", text.translate(_SORT_FOLD))
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def sort_text(text: str) -> str:
    """A text sort key: ``sort_fold`` without leading punctuation.

    Chicago renders an authorless item's title, in curly quotes, as the
    author sort key; ``“Anonymous Work”`` must sort under A, not after Z.
    """
    return _SORT_LEADING_PUNCT.sub("", sort_fold(text))


def _title_case_compound(word):
    """Capitalise the later elements of a hyphenated word in title case.

    ``Solid-organ`` -> ``Solid-Organ``, ``HIV-infected`` -> ``HIV-Infected``,
    ``state-of-the-art`` -> ``State-of-the-Art`` (CMOS 8.161). Left alone:
    elements that are not all lower-case, stop words (unless last), the element
    after a bound prefix (``Anti-inflammatory``) or after a single capital or
    Greek letter (``X-ray``, ``T-cell``, ``β-amino``), and Greek-initial
    elements. After a single lower-case letter (a locant or symbol, which
    itself stays lower-case) the element is capitalised: ``p-Xylene``,
    ``n-Butyl``, ``p-Type`` (ACS, pandoc).
    """
    from citeproc.model import TextCased
    from citeproc.string import NoCase

    text = str(word)
    if isinstance(word, NoCase) or "-" not in text:
        return word
    parts = text.split("-")
    for i in range(1, len(parts)):
        part, prev = parts[i], parts[i - 1]
        raw_prev = prev.strip("([{\"'‘“")
        core_prev = raw_prev.lower()
        if (not part or not part.islower() or _GREEK_LOWER.match(part[0])
                or (len(core_prev) == 1 and core_prev.isalpha()
                    and not ("a" <= raw_prev <= "z"))
                or core_prev in _BOUND_PREFIXES
                or (part in TextCased._stop_words and i < len(parts) - 1)):
            continue
        parts[i] = part[0].upper() + part[1:]
    return word.__class__("-".join(parts))


def _patch_citeproc() -> None:
    """Fix four ``citeproc-py`` 0.11.1 bugs that produce wrong citations (idempotent).

    - Abbreviated page ranges (``minimal``, ``minimal-two``, ``chicago*``)
      compared digits without checking lengths: ``1-12`` became ``1–2``,
      ``101-1100`` became ``101–100`` and ``12-12`` became ``12–``. Now only
      all-digit ranges of equal length are shortened; anything else is kept
      in full (``expanded``), which is always correct if less compact.
    - ``initialize="false"`` on ``cs:name`` was ignored, so Chicago printed
      ``Smith, J. A.`` instead of ``Smith, Jane A.``. Now full given names are
      kept and only existing initials get the ``initialize-with`` mark (CSL 1.0.2).
    - Title/sentence case upper-cased a leading lower-case Greek letter
      (``β-amino`` -> ``Β-amino``, which reads as ``B-amino``). Such words
      are now left alone, as are words starting with one lower-case letter
      and a hyphen (``p-xylene`` was printed ``P-xylene``, ``n-butyl``
      ``N-butyl``).
    - A variable rendered inside ``cs:substitute`` (an authorless item's title
      standing in for the author) must not be printed again later (CSL spec).
      citeproc-py only suppressed it when the substitute was a plain
      ``names``/``text variable`` child, not a ``text macro``, so the title
      was printed twice. Variables rendered while a substitute runs are now
      recorded and suppressed.
    - Title case only looked at whole words, so ``Solid-organ`` and
      ``HIV-infected`` kept a lower-case second element (CMOS and pandoc:
      ``Solid-Organ``, ``HIV-Infected``). See ``_title_case_compound``.
    - Sort keys were compared by code point, so ``Åberg`` sorted after
      ``Zhou``, and Chicago's quoted title key of an authorless item
      (``“Anonymous Work”``) after every author. Text sort keys are now
      accent-folded without leading punctuation (``sort_text``).
    """
    global _patched
    if _patched:
        return
    from citeproc import model
    from citeproc.string import MixedString, String

    original_last_page = model.FormatNumber._format_last_page

    def _format_last_page(self, first: str, last: str) -> str:
        if first == last or len(first) != len(last) or not (first.isdigit() and last.isdigit()):
            return last
        return original_last_page(self, first, last)

    original_initialize = model.Name.initialize

    def initialize(self, given: str, mark: str, context) -> str:
        if (self.get("initialize") or "true").strip().lower() != "false":
            # citeproc-py only knows upper-case initials: a CJK, Arabic or lower-case
            # given name would print as a stray "." instead of a name.
            if any(not word[0].isupper() for word in re.split(r"[\s.\-]+", given) if word):
                return given
            return original_initialize(self, given, mark, context)
        parts = []
        for hyphen_part in given.split("-"):
            words = []
            for word in hyphen_part.replace(".", ". ").split():
                core = word.rstrip(".")
                if len(core) == 1 and core.isupper():  # an existing initial
                    words.append(core + mark)
                else:
                    words.append(word + " ")
            parts.append(" ".join("".join(words).split()))
        return "-".join(parts)

    original_capitalize_first = String.capitalize_first

    def capitalize_first(self):
        if self and (_GREEK_LOWER.match(self[0]) or _LOWER_LETTER_PREFIX.match(self)):
            return self
        return original_capitalize_first(self)

    original_variable = model.Text._variable
    original_substitute = model.Substitute.render
    recording: list[set[tuple[str, str]]] = []  # one set per running substitute

    def _variable(self, item, context):
        text = original_variable(self, item, context)
        if text and recording:
            recording[-1].add((self.tag, self.get("variable")))
        return text

    def substitute_render(self, item, context=None, **kwargs):
        seen: set[tuple[str, str]] = set()
        recording.append(seen)
        try:
            text = original_substitute(self, item, context=context, **kwargs)
        finally:
            recording.pop()
        if text:
            repressed = (self if context is None else context).get_layout().repressed
            for tag, variable in seen:
                repressed.setdefault(tag, []).append(variable)
        return text

    original_case = model.TextCased.case

    def case(self, text, language=None):
        cased = original_case(self, text, language)
        if self.get("text-case") != "title" or language != "en":
            return cased
        # citeproc-py title-cased whole words and joined them with spaces;
        # handle the hyphenated elements of each word as well.
        return " ".join(str(_title_case_compound(String(w))) for w in str(cased).split(" "))

    original_sort_keys = model.Key.sort_keys

    def sort_keys(self, items, context):
        keys = original_sort_keys(self, items, context)
        return [sort_text(str(k)) if isinstance(k, (str, MixedString)) else k for k in keys]

    model.FormatNumber._format_last_page = _format_last_page
    model.TextCased.case = case
    model.Key.sort_keys = sort_keys
    model.Text._variable = _variable
    model.Substitute.render = substitute_render
    model.Name.initialize = initialize
    String.capitalize_first = capitalize_first
    _patched = True


def _adds_year_suffix(path: Path) -> bool:
    """True if the style's ``cs:citation`` sets ``disambiguate-add-year-suffix``."""
    root = etree.parse(str(path)).getroot()
    return bool(root.xpath(
        "cs:citation[@disambiguate-add-year-suffix='true']", namespaces=_CSL_NS
    ))


def _norm(text: Any) -> str:
    return " ".join(unicodedata.normalize("NFC", str(text or "")).split()).casefold()


def _initials(given: str) -> str:
    """``Jane A.`` / ``J. A.`` / ``J.A.`` -> ``ja``; ``Yu-Ting`` -> ``yt``."""
    return "".join(w[0] for w in re.split(r"[\s.\-‐]+", _norm(given)) if w)


def _author_year_key(csl: dict[str, Any]) -> tuple:
    """Who and when, as a reference list shows it: authors in order + year.

    Authors are compared by family name and initials (``Smith, Jane A.`` and
    ``Smith, J. A.`` are the same author); an authorless item is keyed by its
    title, which stands in for the author.
    """
    names = tuple(
        ("literal", _norm(a["literal"])) if "literal" in a
        else (_norm(a.get("family")), _initials(a.get("given") or ""))
        for a in csl.get("author") or []
    )
    who = names or (("title", _norm(csl.get("title"))),)
    try:
        year = csl["issued"]["date-parts"][0][0]
    except (KeyError, IndexError, TypeError):
        year = None
    return who, year


def year_suffix(n: int) -> str:
    """0 -> ``a``, 25 -> ``z``, 26 -> ``aa``, 27 -> ``ab`` (CSL year-suffix letters)."""
    out = ""
    n += 1
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out = chr(ord("a") + rem) + out
    return out


def _assign_year_suffixes(sorted_items: Sequence[Any], by_key: dict[str, dict[str, Any]]) -> None:
    """Give same-author, same-year entries ``a``, ``b``, ... in bibliography order.

    ``sorted_items`` are citeproc ``CitationItem``s after ``bibliography.sort()``;
    the suffix is stored as the reference's ``year-suffix`` variable, which the
    style prints after the year.
    """
    from citeproc.string import String

    groups: dict[tuple, list[Any]] = {}
    for item in sorted_items:
        groups.setdefault(_author_year_key(by_key[item.key]), []).append(item)
    for members in groups.values():
        if len(members) > 1:
            for n, item in enumerate(members):
                item.reference["year_suffix"] = String(year_suffix(n))


def _escape_item(item: dict[str, Any]) -> dict[str, Any]:
    """A copy of a CSL item with its text escaped for HTML output."""
    out = dict(item)
    for key in _CSL_TEXT_KEYS:
        if isinstance(out.get(key), str):
            out[key] = html.escape(out[key], quote=False)
    out["author"] = [
        {k: html.escape(v, quote=False) for k, v in name.items()} for name in item.get("author", [])
    ]
    if not out["author"]:
        del out["author"]
    return out


def _move_punctuation_into_quotes(entry: str) -> str:
    """Apply the ``punctuation-in-quote`` locale option that citeproc-py ignores."""
    entry = _QUOTE_PUNCT_RE.sub(r"\1”", entry)
    return re.sub(r"([?!])\.”", r"\1”", entry)


def format_bibliography(
    csl_items: Sequence[dict[str, Any]],
    style: str,
    csl_dir: str | Path | None = None,
    fmt: str = "text",
) -> list[str]:
    """Render CSL-JSON items as bibliography entries in the given style.

    ``fmt`` is ``text`` (no markup) or ``html`` (``<i>``, ``<b>``, escaped
    ``&``). Entries follow the style's own order (see module docstring).
    """
    from citeproc import Citation, CitationItem, CitationStylesBibliography, formatter
    from citeproc.source.json import CiteProcJSON

    if fmt not in FORMATS:
        raise CiteError(f"Unknown format {fmt!r}; use one of: {', '.join(FORMATS)}")
    if not csl_items:
        return []
    path = resolve_style(style, csl_dir)
    if fmt == "html":  # citeproc-py does not escape item text: titles can hold "<" and "&"
        csl_items = [_escape_item(item) for item in csl_items]
    with _RENDER_LOCK:
        _patch_citeproc()
        csl_style = load_style(path)
        bibliography = CitationStylesBibliography(
            csl_style, CiteProcJSON(list(csl_items)),
            formatter.plain if fmt == "text" else formatter.html,
        )
        for item in csl_items:
            bibliography.register(Citation([CitationItem(item["id"])]))
        bibliography.sort()  # applies the style's own <sort>; numbered styles keep the given order
        if _adds_year_suffix(path):
            by_key = {str(item["id"]).lower(): item for item in csl_items}  # citeproc lower-cases ids
            _assign_year_suffixes(bibliography.items, by_key)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # citeproc-py warns about unsupported CSL bits
            entries = [str(entry) for entry in bibliography.bibliography()]
        punctuation_in_quote = (
            csl_style.root.get_locale_option("punctuation-in-quote").lower() == "true"
        )
    if punctuation_in_quote:
        entries = [_move_punctuation_into_quotes(e) for e in entries]
    entries = [_DOUBLE_PUNCT_RE.sub(r"\1", e) for e in entries]
    entries = [_REDUNDANT_PERIOD_RE.sub(r"\1", e) for e in entries]
    if _is_numbered(path):
        entries = [_LABEL_RE.sub(r"\1 ", e) for e in entries]
    return entries


def cite_items(
    conn: sqlite3.Connection,
    item_ids: Iterable[int],
    style: str,
    csl_dir: str | Path | None = None,
    fmt: str = "text",
) -> list[str]:
    """Bibliography entries for the given item ids (duplicates cited once). Reads only.

    Raises ``UnknownItemError`` for ids not in the library and ``CiteError``
    for an unknown style or format.
    """
    ids = list(dict.fromkeys(item_ids))
    items = []
    missing = []
    for item_id in ids:
        item = db.get_item(conn, item_id)
        if item is None:
            missing.append(item_id)
        else:
            items.append(item)
    if missing:
        raise UnknownItemError(f"Unknown item id(s): {', '.join(map(str, sorted(missing)))}")
    return format_bibliography([item_to_csl(i) for i in items], style, csl_dir, fmt)


# --------------------------------------------------------------------------
# Web route and CLI
# --------------------------------------------------------------------------


def _parse_ids(text: str) -> list[int]:
    ids = [int(p) for p in text.split(",") if p.strip()]
    if not ids:
        raise ValueError("ids is empty")
    return ids


def render_entries(entries: Sequence[str], fmt: str) -> str:
    """One entry per line (``text``) or one ``<div class="csl-entry">`` per entry (``html``)."""
    if fmt == "html":
        return "\n".join(f'<div class="csl-entry">{e}</div>' for e in entries) + "\n"
    return "\n".join(entries) + "\n"


def make_router(db_path: str | Path, csl_dir: str | Path | None = None):
    """APIRouter with the read-only ``GET /cite`` route.

    Query: ``ids`` (comma separated, required), ``style`` (default ``apa``),
    ``format`` (``text`` or ``html``, default ``text``). 400 for bad input or an
    unknown style, 404 for an unknown item id.
    """
    from fastapi import APIRouter, HTTPException
    from fastapi.responses import Response

    router = APIRouter()

    @router.get("/cite")
    def cite(ids: str, style: str = "apa", format: str = "text"):
        try:
            selection = _parse_ids(ids)
        except ValueError:
            raise HTTPException(400, "ids must be comma-separated integers") from None
        conn = db.connect(db_path)
        try:
            entries = cite_items(conn, selection, style, csl_dir, format)
        except UnknownItemError as exc:
            raise HTTPException(404, str(exc)) from None
        except CiteError as exc:
            raise HTTPException(400, str(exc)) from None
        finally:
            conn.close()
        media = "text/html" if format == "html" else "text/plain"
        return Response(render_entries(entries, format), media_type=f"{media}; charset=utf-8")

    return router


def add_cite_parser(sub: Any) -> None:
    """Register the ``cite`` sub-command on an argparse sub-parser group."""
    cmd = sub.add_parser("cite", help="print formatted citations (CSL) for items")
    cmd.add_argument("--style", default="apa", help="style name (default apa; bundled: "
                     + ", ".join(BUNDLED_ALIASES) + ")")
    cmd.add_argument("--ids", required=True, help="comma-separated item ids")
    cmd.add_argument("--format", choices=FORMATS, default="text", help="default text")
    cmd.add_argument("--csl-dir", type=Path, default=None,
                     help=f"folder with custom .csl files (default: ${CSL_DIR_ENV} or <repo>/csl)")
    cmd.add_argument("--config", type=Path, default=None, help="path to config.local.toml")


def cmd_cite(args: argparse.Namespace) -> int:
    """Run ``cite``; returns the exit code (2 for config or request errors)."""
    from refdiver.config import ConfigError, load_config

    try:
        config = load_config(args.config)
        selection = _parse_ids(args.ids)
        conn = db.open_db(config.db_path)
        try:
            entries = cite_items(conn, selection, args.style, args.csl_dir, args.format)
        finally:
            conn.close()
    except (ConfigError, ValueError) as exc:  # CiteError is a ValueError
        print(f"refdiver: {exc}", file=sys.stderr)
        return 2
    sys.stdout.buffer.write(render_entries(entries, args.format).encode("utf-8"))
    return 0


__all__: Sequence[str] = (
    "CiteError", "UnknownItemError", "csl_type", "item_to_csl", "available_styles",
    "resolve_style", "format_bibliography", "cite_items", "make_router",
    "add_cite_parser", "cmd_cite",
)
