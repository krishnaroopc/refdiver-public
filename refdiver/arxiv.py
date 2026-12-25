"""arXiv identifiers and the DOIs arXiv registers for them (string handling only).

arXiv registers ``10.48550/arXiv.<id>`` for every paper, with DataCite, not
Crossref (``crossref.CrossrefClient`` sends these DOIs to DataCite). The PDF
itself usually prints no DOI, only a stamp in the margin of page 1:
``arXiv:1706.03762v7 [cs.CL] 2 Aug 2023``.

The DOI names the paper, not one version of it, so a version suffix (``v7``) is
always dropped, and so is the subject class of an old identifier
(``math.GT/0309136`` is registered as ``math/0309136``).
"""

from __future__ import annotations

import re

DOI_PREFIX = "10.48550/arxiv."

_ID = r"(?:\d{4}\.\d{4,5}|[a-z][a-z-]*(?:\.[a-z]{2})?/\d{7})"
_VERSION = r"v\d{1,3}"

# The margin stamp: identifier, version, category (absent before about 2007) and
# date. Reference lists print "arXiv:1706.03762" or "arXiv:1706.03762 [cs.CL]",
# so the version and the date are both required.
_STAMP_RE = re.compile(
    rf"\barXiv\s*:\s*({_ID}){_VERSION}\s*(?:\[[a-z-]+(?:\.[a-z-]+)?\]\s*)?"
    r"\d{1,2}\s+[a-z]{3,9}\s+(?:19|20)\d{2}\b",
    re.IGNORECASE,
)
_TYPED_RE = re.compile(
    rf"(?:arXiv\s*:\s*|(?:https?://)?(?:www\.|export\.)?arxiv\.org/(?:abs|pdf|html)/)?"
    rf"({_ID})(?:{_VERSION})?(?:\.pdf)?/?(?:[?#].*)?",
    re.IGNORECASE,
)
_DOI_RE = re.compile(rf"10\.48550/arxiv\.({_ID})(?:{_VERSION})?", re.IGNORECASE)


def doi_for_id(arxiv_id: str) -> str:
    """The (lower-case) DOI of an identifier without a version."""
    archive, slash, number = arxiv_id.lower().partition("/")
    return DOI_PREFIX + (archive.partition(".")[0] + slash + number if slash else archive)


def is_arxiv_doi(doi: str) -> bool:
    """True for a DOI registered by arXiv."""
    return doi.lower().startswith(DOI_PREFIX)


def canonical_doi(doi: str) -> str:
    """``doi`` without an arXiv version suffix; any other DOI is returned unchanged."""
    match = _DOI_RE.fullmatch(doi)
    return doi_for_id(match.group(1)) if match else doi


def parse_reference(text: str) -> str | None:
    """The DOI for a typed identifier (``arXiv:1706.03762v7``, ``1706.03762``) or arxiv.org URL."""
    match = _TYPED_RE.fullmatch(text.strip())
    return doi_for_id(match.group(1)) if match else None


def find_stamp_dois(text: str) -> list[str]:
    """DOIs of the arXiv margin stamps in ``text``, in text order."""
    return list(dict.fromkeys(doi_for_id(m.group(1)) for m in _STAMP_RE.finditer(text)))
