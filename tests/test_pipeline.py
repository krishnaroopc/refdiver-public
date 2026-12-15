"""Integration tests for refdiver.pipeline on temp dirs with a fake Crossref.

PDFs are generated with ReportLab (``tests/pdfmaker.py``). Nothing here touches the network or any real
OneDrive folder.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest

from refdiver import __main__ as cli
from refdiver import db, pipeline, scan
from refdiver.crossref import CrossrefClient, CrossrefError
from refdiver.pipeline import parse_embedded_authors, run_pipeline
from tests.pdfmaker import write_pdf

FIXTURES = Path(__file__).parent / "fixtures"
LECUN = FIXTURES / "crossref_10_1038_nature14539.json"

DOI_A = "10.1000/match.a"
DOI_B = "10.1000/match.b"
DOI_UNKNOWN = "10.1000/unknown.c"

# Printed on page 1 of PDFs that should match META_A. A Crossref hit is only
# accepted as ``matched`` when its title is found in the page text.
TITLE_A = "A Matched Paper"

META_A: dict[str, Any] = {
    "title": TITLE_A,
    "authors": [
        {"family": "Zed", "given": "Zoe"},
        {"family": "Alpha", "given": "Abe"},
        {"family": "Mid", "given": "Max"},
    ],
    "year": 2020,
    "journal": "Journal of Tests",
    "volume": "7",
    "issue": "3",
    "pages": "100-110",
    "doi": DOI_A,
    "abstract": "We test things.",
    "url": "https://doi.org/10.1000/match.a",
    "type": "journal-article",
}

TITLE_B = "Another Verified Article"
META_B: dict[str, Any] = {**META_A, "title": TITLE_B, "doi": DOI_B, "url": None}


def make_pdf(path: Path, lines: list[str], metadata: dict[str, str] | None = None) -> Path:
    """Write a one-page PDF with one text line per entry (blank page if none)."""
    return write_pdf(path, [lines], metadata)


def make_pdf_pages(path: Path, pages: list[list[str]]) -> Path:
    """Write a PDF with one page per entry, one text line per string."""
    return write_pdf(path, pages)


class FakeLookup:
    """Stands in for CrossrefClient: known DOIs, unknown DOIs, failing DOIs."""

    def __init__(self, known: dict[str, dict[str, Any]], failing: set[str] | None = None) -> None:
        self.known = known
        self.failing = failing if failing is not None else set()
        self.calls: list[str] = []

    def lookup_doi(self, doi: str) -> dict[str, Any] | None:
        self.calls.append(doi)
        if doi in self.failing:
            raise CrossrefError(f"simulated outage for {doi}")
        return self.known.get(doi)


class ExtractSpy:
    """Wraps ``pipeline.extract_pdf`` and records the file names it was given."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.names: list[str] = []
        real = pipeline.extract_pdf

        def spy(path):
            self.names.append(Path(path).name)
            return real(path)

        monkeypatch.setattr(pipeline, "extract_pdf", spy)


@pytest.fixture
def conn():
    connection = db.open_db(":memory:")
    yield connection
    connection.close()


@pytest.fixture
def library(tmp_path: Path) -> Path:
    """Temp OneDrive root with four PDFs: match, no DOI, unknown DOI, no text."""
    root = tmp_path / "OneDrive"
    make_pdf(root / "Papers" / "a_match.pdf", [TITLE_A, f"doi:{DOI_A}", "Body text"])
    make_pdf(
        root / "Papers" / "b_nodoi.pdf",
        ["Just some words, no identifier."],
        {"title": "Embedded Title", "author": "Jane Doe; Smith, John"},
    )
    make_pdf(root / "Papers" / "Sub" / "c_unknown.pdf", [f"https://doi.org/{DOI_UNKNOWN}"])
    make_pdf(root / "Papers" / "Sub" / "d_scanned.pdf", [])
    return root


def items_by_file(conn) -> dict[str, dict[str, Any] | None]:
    out: dict[str, dict[str, Any] | None] = {}
    for row in conn.execute("SELECT rel_path, item_id FROM files ORDER BY rel_path"):
        out[row["rel_path"]] = None if row["item_id"] is None else db.get_item(conn, row["item_id"])
    return out


def snapshot(conn) -> tuple[list[tuple], list[tuple], list[tuple]]:
    """All items, files and author links; ``last_seen_at`` is excluded because a
    rescan legitimately refreshes it."""
    return (
        [tuple(r) for r in conn.execute("SELECT * FROM items ORDER BY id")],
        [
            tuple(r)
            for r in conn.execute(
                "SELECT id, item_id, folder_id, rel_path, size, mtime_ns, content_hash, "
                "cloud_only, added_at FROM files ORDER BY id"
            )
        ],
        [tuple(r) for r in conn.execute("SELECT * FROM item_authors ORDER BY item_id, position")],
    )


def count_items(conn) -> int:
    return conn.execute("SELECT count(*) FROM items").fetchone()[0]


# --- end to end -----------------------------------------------------------------


def test_end_to_end_statuses_and_fields(conn, library: Path) -> None:
    lookup = FakeLookup({DOI_A: META_A})
    result = run_pipeline(conn, library, ["Papers"], lookup)

    assert result.matched == ["Papers/a_match.pdf"]
    assert sorted(result.needs_review) == [
        "Papers/Sub/c_unknown.pdf",
        "Papers/Sub/d_scanned.pdf",
        "Papers/b_nodoi.pdf",
    ]
    assert result.errors == []
    assert result.lookup_failed == []
    assert lookup.calls == [DOI_A, DOI_UNKNOWN]  # no lookup for DOI-less files

    items = items_by_file(conn)
    matched = items["Papers/a_match.pdf"]
    assert matched is not None
    assert matched["status"] == "matched"
    assert matched["item_type"] == "journal-article"
    assert (matched["title"], matched["year"], matched["journal"]) == (
        "A Matched Paper",
        2020,
        "Journal of Tests",
    )
    assert (matched["volume"], matched["issue"], matched["pages"]) == ("7", "3", "100-110")
    assert matched["doi"] == DOI_A
    assert matched["abstract"] == "We test things."
    assert matched["url"] == "https://doi.org/10.1000/match.a"
    # Author order is Crossref's, not alphabetical.
    assert [a["family"] for a in matched["authors"]] == ["Zed", "Alpha", "Mid"]

    nodoi = items["Papers/b_nodoi.pdf"]
    assert nodoi["status"] == "needs_review"
    assert nodoi["title"] == "Embedded Title"
    assert nodoi["authors"] == [
        {"family": "Doe", "given": "Jane"},
        {"family": "Smith", "given": "John"},
    ]
    assert nodoi["doi"] is None

    unknown = items["Papers/Sub/c_unknown.pdf"]
    assert unknown["status"] == "needs_review"
    assert unknown["doi"] is None

    scanned = items["Papers/Sub/d_scanned.pdf"]
    assert scanned["status"] == "needs_review"
    assert scanned["title"] is None and scanned["authors"] == []

    # Every file is linked to exactly one item, and each item to one file.
    assert all(item is not None for item in items.values())
    assert count_items(conn) == 4


def test_rerun_is_a_noop(conn, library: Path, monkeypatch) -> None:
    lookup = FakeLookup({DOI_A: META_A})
    run_pipeline(conn, library, ["Papers"], lookup)
    before = snapshot(conn)

    spy = ExtractSpy(monkeypatch)
    lookup.calls.clear()
    result = run_pipeline(conn, library, ["Papers"], lookup)

    assert spy.names == []  # no PDF opened
    assert lookup.calls == []  # no lookup
    assert result.matched == [] and result.needs_review == []
    assert result.already_done == 4
    assert result.errors == []
    assert snapshot(conn) == before


def test_new_file_after_first_run_is_the_only_one_processed(
    conn, library: Path, monkeypatch
) -> None:
    lookup = FakeLookup({DOI_A: META_A})
    run_pipeline(conn, library, ["Papers"], lookup)
    make_pdf(library / "Papers" / "e_new.pdf", ["no doi here"])

    spy = ExtractSpy(monkeypatch)
    result = run_pipeline(conn, library, ["Papers"], lookup)
    assert spy.names == ["e_new.pdf"]
    assert result.needs_review == ["Papers/e_new.pdf"]
    assert count_items(conn) == 5


# --- Crossref failure is retryable ----------------------------------------------


def test_lookup_failure_leaves_file_retryable(conn, tmp_path: Path) -> None:
    root = tmp_path / "root"
    make_pdf(root / "a.pdf", [TITLE_A, f"doi:{DOI_A}"], {"title": "Embedded", "author": "Jane Doe"})
    lookup = FakeLookup({DOI_A: META_A}, failing={DOI_A})

    first = run_pipeline(conn, root, [""], lookup)
    assert first.lookup_failed == ["a.pdf"]
    assert first.matched == [] and first.needs_review == []
    assert count_items(conn) == 0
    assert db.get_file_by_path(conn, "a.pdf")["item_id"] is None
    assert len(first.errors) == 1 and "will retry" in first.errors[0][1]

    lookup.failing.clear()  # network is back
    second = run_pipeline(conn, root, [""], lookup)
    assert second.matched == ["a.pdf"]
    assert second.lookup_failed == []
    item = items_by_file(conn)["a.pdf"]
    assert item is not None and item["status"] == "matched"
    assert count_items(conn) == 1


def test_failed_first_candidate_is_not_skipped(conn, tmp_path: Path) -> None:
    """A later candidate must not win just because an earlier one errored."""
    root = tmp_path / "root"
    make_pdf(root / "a.pdf", [f"doi:{DOI_A}", f"doi:{DOI_UNKNOWN}"])
    lookup = FakeLookup({DOI_UNKNOWN: {**META_A, "doi": DOI_UNKNOWN}}, failing={DOI_A})

    result = run_pipeline(conn, root, [""], lookup)
    assert result.lookup_failed == ["a.pdf"]
    assert lookup.calls == [DOI_A]  # stopped at the failure
    assert count_items(conn) == 0


def test_not_found_is_needs_review_not_retried(conn, tmp_path: Path) -> None:
    root = tmp_path / "root"
    make_pdf(root / "a.pdf", [f"doi:{DOI_UNKNOWN}"])
    lookup = FakeLookup({})
    run_pipeline(conn, root, [""], lookup)
    lookup.calls.clear()
    run_pipeline(conn, root, [""], lookup)
    assert lookup.calls == []
    assert items_by_file(conn)["a.pdf"]["status"] == "needs_review"


# --- A Crossref hit must be this paper ---------------------

REF_DOI = "10.2000/ref.one"
META_REF: dict[str, Any] = {
    **META_A,
    "title": "Some Cited Paper",
    "doi": REF_DOI,
    "url": None,
    "authors": [{"family": "Cited", "given": "Carl"}],
}
REFERENCE_PAGE = [
    "Discussion continues here.",
    "References",
    f"1. C. Cited, Some Cited Paper, J. Tests 1 (2000) 1. doi:{REF_DOI}",
]


def test_second_candidate_used_when_first_not_found_and_title_on_page(
    conn, tmp_path: Path
) -> None:
    """The fallback to a later candidate is fine when its title verifies."""
    root = tmp_path / "root"
    make_pdf(root / "a.pdf", [TITLE_A, f"doi:{DOI_UNKNOWN}", f"doi:{DOI_A}"])
    lookup = FakeLookup({DOI_A: META_A})
    result = run_pipeline(conn, root, [""], lookup)
    assert result.matched == ["a.pdf"]
    assert lookup.calls == [DOI_UNKNOWN, DOI_A]
    item = items_by_file(conn)["a.pdf"]
    assert item["status"] == "matched" and item["doi"] == DOI_A
    assert item["suggested_doi"] is None


def test_b1a_reference_doi_on_page2_is_not_matched(conn, tmp_path: Path) -> None:
    """(a) No own DOI on p1; a cited paper's DOI (and title) in p2's references."""
    root = tmp_path / "root"
    make_pdf_pages(
        root / "preprint.pdf",
        [["Our Own Preprint About Widgets", "A. Author", "Abstract text."], REFERENCE_PAGE],
    )
    lookup = FakeLookup({REF_DOI: META_REF})
    result = run_pipeline(conn, root, [""], lookup)

    assert lookup.calls == [REF_DOI]
    assert result.matched == [] and result.needs_review == ["preprint.pdf"]
    item = items_by_file(conn)["preprint.pdf"]
    assert item["status"] == "needs_review"
    assert item["doi"] is None
    assert item["suggested_doi"] == REF_DOI  # kept for one-click review
    assert item["title"] != "Some Cited Paper" and item["authors"] == []


def test_b1b_supporting_information_file_is_not_matched(conn, tmp_path: Path) -> None:
    """(b) An SI file printing the main article's DOI (and title) on p1."""
    root = tmp_path / "root"
    make_pdf(
        root / "a_SI.pdf",
        ["Supporting Information for", TITLE_A, f"DOI: {DOI_A}", "Figure S1."],
    )
    lookup = FakeLookup({DOI_A: META_A})
    result = run_pipeline(conn, root, [""], lookup)

    assert result.matched == [] and result.needs_review == ["a_SI.pdf"]
    item = items_by_file(conn)["a_SI.pdf"]
    assert item["status"] == "needs_review"
    assert item["doi"] is None and item["suggested_doi"] == DOI_A


def test_b1b_si_next_to_main_article(conn, tmp_path: Path) -> None:
    """The main article matches; its SI (processed after it) goes to review."""
    root = tmp_path / "root"
    make_pdf(root / "main.pdf", [TITLE_A, f"doi:{DOI_A}"])
    make_pdf(root / "main_si.pdf", ["Supplementary Information", TITLE_A, f"doi:{DOI_A}"])
    result = run_pipeline(conn, root, [""], FakeLookup({DOI_A: META_A}))

    assert result.matched == ["main.pdf"]
    assert result.needs_review == ["main_si.pdf"]
    items = items_by_file(conn)
    assert items["main.pdf"]["status"] == "matched"
    assert items["main_si.pdf"]["status"] == "needs_review"
    assert items["main_si.pdf"]["suggested_doi"] == DOI_A
    # Only one item carries the DOI, so exact-DOI duplicate detection is not
    # misled into pairing the SI with its main article.
    assert conn.execute("SELECT count(*) FROM items WHERE doi = ?", (DOI_A,)).fetchone()[0] == 1


def test_b1c_own_doi_unknown_then_reference_is_not_matched(conn, tmp_path: Path) -> None:
    """(c) The paper's own DOI is not in Crossref (DataCite); a reference is."""
    own = "10.5281/zenodo.123"
    root = tmp_path / "root"
    make_pdf_pages(
        root / "dataset.pdf",
        [["A Dataset Of Widget Measurements", f"doi:{own}", "Abstract text."], REFERENCE_PAGE],
    )
    lookup = FakeLookup({REF_DOI: META_REF})
    result = run_pipeline(conn, root, [""], lookup)

    assert lookup.calls == [own, REF_DOI]
    assert result.matched == [] and result.needs_review == ["dataset.pdf"]
    item = items_by_file(conn)["dataset.pdf"]
    assert item["status"] == "needs_review"
    assert item["doi"] is None and item["suggested_doi"] == REF_DOI


def test_doi_already_on_another_item_goes_to_review(conn, tmp_path: Path) -> None:
    root = tmp_path / "root"
    make_pdf(root / "a.pdf", [TITLE_A, f"doi:{DOI_A}"])
    make_pdf(root / "b_copy.pdf", [TITLE_A, f"doi:{DOI_A}", "a different version"])
    result = run_pipeline(conn, root, [""], FakeLookup({DOI_A: META_A}))

    assert result.matched == ["a.pdf"] and result.needs_review == ["b_copy.pdf"]
    copy = items_by_file(conn)["b_copy.pdf"]
    assert copy["status"] == "needs_review"
    assert copy["doi"] is None and copy["suggested_doi"] == DOI_A


# --- Circuit breaker ------------------------------------------------------------


def test_circuit_breaker_defers_remaining_files_unread(
    conn, tmp_path: Path, monkeypatch
) -> None:
    root = tmp_path / "root"
    for i in range(6):
        make_pdf(root / f"f{i}.pdf", [TITLE_A, f"doi:{DOI_A}"])
    spy = ExtractSpy(monkeypatch)
    lookup = FakeLookup({DOI_A: META_A}, failing={DOI_A})

    result = run_pipeline(conn, root, [""], lookup)

    threshold = pipeline.CROSSREF_BREAKER_THRESHOLD
    assert threshold == 3
    assert len(lookup.calls) == threshold  # no lookup after the breaker trips
    assert spy.names == ["f0.pdf", "f1.pdf", "f2.pdf"]  # the rest never opened
    assert result.crossref_unavailable
    assert result.deferred == ["f3.pdf", "f4.pdf", "f5.pdf"]
    assert result.lookup_failed == [f"f{i}.pdf" for i in range(6)]
    assert count_items(conn) == 0  # everything stays retryable
    assert "Crossref unavailable" in pipeline.format_summary(result)
    assert "3 file(s) deferred" in pipeline.format_summary(result)

    # Next run with Crossref back: everything is processed.
    lookup.failing.clear()
    again = run_pipeline(conn, root, [""], lookup)
    assert not again.crossref_unavailable and again.deferred == []
    assert again.matched == ["f0.pdf"]  # the rest share its DOI -> review
    assert count_items(conn) == 6


def test_circuit_breaker_needs_consecutive_failures(conn, tmp_path: Path) -> None:
    root = tmp_path / "root"
    dois = []
    for i in range(5):
        doi = f"10.1000/f{i}"
        dois.append(doi)
        make_pdf(root / f"f{i}.pdf", [f"Distinct Paper Number {i}", f"doi:{doi}"])
    known = {
        d: {**META_A, "title": f"Distinct Paper Number {i}", "doi": d}
        for i, d in enumerate(dois)
    }
    # Fail, fail, succeed, fail, fail: never 3 in a row.
    lookup = FakeLookup(known, failing={dois[0], dois[1], dois[3], dois[4]})

    result = run_pipeline(conn, root, [""], lookup)
    assert lookup.calls == dois
    assert not result.crossref_unavailable and result.deferred == []
    assert result.matched == ["f2.pdf"]
    assert result.lookup_failed == ["f0.pdf", "f1.pdf", "f3.pdf", "f4.pdf"]


def test_real_crossref_client_with_mock_transport(conn, tmp_path: Path) -> None:
    """503 -> retryable; later 200 with a recorded response -> matched."""
    root = tmp_path / "root"
    make_pdf(root / "lecun.pdf", ["Deep learning", "doi:10.1038/nature14539"])
    responses = [
        httpx.Response(503),
        httpx.Response(200, content=LECUN.read_bytes()),
    ]
    http = httpx.Client(transport=httpx.MockTransport(lambda request: responses.pop(0)))
    client = CrossrefClient(
        conn, "tester@example.org", client=http, max_retries=0, min_interval=0, sleep=lambda s: None
    )

    first = run_pipeline(conn, root, [""], client)
    assert first.lookup_failed == ["lecun.pdf"] and count_items(conn) == 0

    second = run_pipeline(conn, root, [""], client)
    assert second.matched == ["lecun.pdf"]
    item = items_by_file(conn)["lecun.pdf"]
    assert item["status"] == "matched"
    assert item["doi"] == "10.1038/nature14539"
    assert item["title"] and item["year"] == 2015 and item["authors"]


# --- cloud-only -------------------------------------------------------------------


def _mark_cloud_only(monkeypatch, library: Path, rel: str) -> None:
    st = (library / rel).stat()
    key = (st.st_size, st.st_mtime_ns)
    real = scan.file_attributes
    monkeypatch.setattr(
        scan,
        "file_attributes",
        lambda s: real(s) | (0x400000 if (s.st_size, s.st_mtime_ns) == key else 0),
    )


def test_cloud_only_left_unprocessed_then_hydrated(conn, library: Path, monkeypatch) -> None:
    _mark_cloud_only(monkeypatch, library, "Papers/a_match.pdf")
    spy = ExtractSpy(monkeypatch)
    lookup = FakeLookup({DOI_A: META_A})

    result = run_pipeline(conn, library, ["Papers"], lookup)
    assert result.cloud_only_unprocessed == ["Papers/a_match.pdf"]
    assert "a_match.pdf" not in spy.names
    assert DOI_A not in lookup.calls
    assert result.errors == []  # not an error
    assert db.get_file_by_path(conn, "Papers/a_match.pdf")["item_id"] is None
    assert count_items(conn) == 3

    # Still left alone (and still not opened) on the next run.
    again = run_pipeline(conn, library, ["Papers"], lookup)
    assert again.cloud_only_unprocessed == ["Papers/a_match.pdf"]
    assert "a_match.pdf" not in spy.names

    # Opting in processes it.
    hydrated = run_pipeline(conn, library, ["Papers"], lookup, hydrate=True)
    assert hydrated.matched == ["Papers/a_match.pdf"]
    assert hydrated.cloud_only_unprocessed == []
    assert "a_match.pdf" in spy.names
    assert count_items(conn) == 4


# --- per-file errors ----------------------------------------------------------------


def test_corrupt_pdf_goes_to_review_and_does_not_stop_run(conn, tmp_path: Path) -> None:
    root = tmp_path / "root"
    (root).mkdir()
    (root / "aaa_corrupt.pdf").write_bytes(b"this is not a pdf")
    make_pdf(root / "zzz_ok.pdf", [TITLE_A, f"doi:{DOI_A}"])

    result = run_pipeline(conn, root, [""], FakeLookup({DOI_A: META_A}))
    assert result.matched == ["zzz_ok.pdf"]
    assert result.needs_review == ["aaa_corrupt.pdf"]
    assert [p for p, _ in result.errors] == ["aaa_corrupt.pdf"]
    assert items_by_file(conn)["aaa_corrupt.pdf"]["status"] == "needs_review"


def test_unexpected_error_is_recorded_and_file_stays_retryable(
    conn, tmp_path: Path, monkeypatch
) -> None:
    root = tmp_path / "root"
    # Distinct papers: two files with the same DOI would (rightly) put the
    # second one in review as a possible duplicate.
    make_pdf(root / "a.pdf", [TITLE_A, f"doi:{DOI_A}"])
    make_pdf(root / "b.pdf", [TITLE_B, f"doi:{DOI_B}"])
    known = {DOI_A: META_A, DOI_B: META_B}
    real = pipeline.extract_pdf

    def flaky(path):
        if Path(path).name == "a.pdf":
            raise RuntimeError("boom")
        return real(path)

    monkeypatch.setattr(pipeline, "extract_pdf", flaky)
    result = run_pipeline(conn, root, [""], FakeLookup(known))
    assert result.matched == ["b.pdf"]
    assert [p for p, _ in result.errors] == ["a.pdf"]
    assert "boom" in result.errors[0][1]
    assert db.get_file_by_path(conn, "a.pdf")["item_id"] is None

    monkeypatch.setattr(pipeline, "extract_pdf", real)
    assert run_pipeline(conn, root, [""], FakeLookup(known)).matched == ["a.pdf"]


def test_missing_watched_folder_is_recorded_and_others_still_run(
    conn, library: Path
) -> None:
    result = run_pipeline(
        conn, library, ["DoesNotExist", "Papers"], FakeLookup({DOI_A: META_A})
    )
    assert [p for p, _ in result.errors] == ["DoesNotExist"]
    assert len(result.matched) == 1


def test_overlapping_folders_process_each_file_once(conn, library: Path, monkeypatch) -> None:
    spy = ExtractSpy(monkeypatch)
    run_pipeline(conn, library, ["Papers", "Papers/Sub"], FakeLookup({DOI_A: META_A}))
    assert sorted(spy.names) == sorted(set(spy.names))
    assert count_items(conn) == 4


# --- helpers ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, []),
        ("", []),
        ("Jane Doe", [("Doe", "Jane")]),
        ("Doe, Jane", [("Doe", "Jane")]),
        ("Jane Q. Doe; John Smith", [("Doe", "Jane Q."), ("Smith", "John")]),
        ("Jane Doe and John Smith", [("Doe", "Jane"), ("Smith", "John")]),
        ("Smith, J., Doe, A.", [("Smith, J., Doe, A.", "")]),
        ("Cher", [("Cher", "")]),
    ],
)
def test_parse_embedded_authors(raw, expected) -> None:
    assert parse_embedded_authors(raw) == expected


# --- CLI ----------------------------------------------------------------------------


def test_cli_scan_uses_config_and_hydrate_off_by_default(
    tmp_path: Path, library: Path, monkeypatch, capsys
) -> None:
    db_path = tmp_path / "test.sqlite"
    config = tmp_path / "config.local.toml"
    config.write_text(
        f'onedrive_root = "{library.as_posix()}"\n'
        'mailto = "tester@example.org"\n'
        'watched_folders = ["Papers"]\n'
        f'db_path = "{db_path.as_posix()}"\n',
        encoding="utf-8",
    )

    class FakeClient(FakeLookup):
        def __init__(self, conn, mailto) -> None:
            super().__init__({DOI_A: META_A})
            assert mailto == "tester@example.org"

        def __enter__(self):
            return self

        def __exit__(self, *exc_info) -> None:
            return None

    monkeypatch.setattr(cli, "CrossrefClient", FakeClient)
    seen: dict[str, Any] = {}
    real_run = cli.run_pipeline

    def spy_run(*args, **kwargs):
        seen.update(kwargs)
        return real_run(*args, **kwargs)

    monkeypatch.setattr(cli, "run_pipeline", spy_run)

    assert cli.main(["scan", "--config", str(config)]) == 0
    assert seen["hydrate"] is False
    out = capsys.readouterr().out
    assert "matched:        1" in out and "needs review:   3" in out

    conn = db.open_db(db_path)
    try:
        assert count_items(conn) == 4
    finally:
        conn.close()

    assert cli.main(["scan", "--config", str(config), "--hydrate"]) == 0
    assert seen["hydrate"] is True


def test_cli_missing_config_returns_error(tmp_path: Path, capsys) -> None:
    assert cli.main(["scan", "--config", str(tmp_path / "nope.toml")]) == 2
    assert "Config file not found" in capsys.readouterr().err


def test_matched_fields_carries_article_number() -> None:
    fields = pipeline.matched_fields({"title": "T", "article_number": "e1", "doi": "10.1/x"}, "")
    assert fields["article_number"] == "e1" and fields["status"] == "matched"
    assert pipeline.matched_fields({"title": "T"}, "10.1/x")["article_number"] is None


# --- _lookup_candidates: only a malformed DOI is skipped -----------------------


class _Extraction:
    def __init__(self, *dois: str) -> None:
        self.dois = list(dois)


def test_lookup_candidates_skips_a_malformed_doi() -> None:
    from refdiver.crossref import InvalidDoiError

    class Lookup:
        def lookup_doi(self, doi: str):
            if doi == "junk":
                raise InvalidDoiError("Not a valid DOI: 'junk'")
            return {"title": "Real title of a paper"}

    verified, first_known = pipeline._lookup_candidates(
        _Extraction("junk", "10.1/ok"), Lookup(), "Real title of a paper")
    assert verified == ({"title": "Real title of a paper"}, "10.1/ok")
    assert first_known == verified


def test_lookup_candidates_does_not_swallow_an_internal_value_error() -> None:
    class Lookup:
        def lookup_doi(self, doi: str):
            raise ValueError("bug in the lookup")

    with pytest.raises(ValueError, match="bug in the lookup"):
        pipeline._lookup_candidates(_Extraction("10.1/ok"), Lookup(), "text")
