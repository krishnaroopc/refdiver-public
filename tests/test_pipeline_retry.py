"""A failed lookup keeps what the PDF yielded, so a retry needs
only the network, and the number of attempts per file is capped.

Temp dirs and a fake Crossref only.
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from refdiver import db, pipeline
from refdiver.crossref import CrossrefError
from refdiver.extract import ExtractionResult
from refdiver.pipeline import MAX_ATTEMPTS, run_pipeline
from tests.pdfmaker import write_pdf

DOI = "10.1000/retry.a"
TITLE = "A Retried Paper"
META: dict[str, Any] = {
    "title": TITLE,
    "authors": [{"family": "Zed", "given": "Zoe"}],
    "year": 2020,
    "journal": "Journal of Tests",
    "volume": "1",
    "issue": "1",
    "pages": "1-2",
    "doi": DOI,
    "abstract": None,
    "url": None,
    "type": "journal-article",
}


class Lookup:
    """Fake Crossref that can be switched between failing and working."""

    def __init__(self, failing: bool = True) -> None:
        self.failing = failing
        self.calls = 0

    def lookup_doi(self, doi: str) -> dict[str, Any] | None:
        self.calls += 1
        if self.failing:
            raise CrossrefError("simulated outage")
        return META if doi == DOI else None


class ExtractSpy:
    """Counts calls to ``pipeline.extract_pdf`` (the only place PDFs are opened)."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls = 0
        real = pipeline.extract_pdf

        def spy(path):
            self.calls += 1
            return real(path)

        monkeypatch.setattr(pipeline, "extract_pdf", spy)


def make_pdf(path: Path, lines: list[str], metadata: dict[str, str] | None = None) -> None:
    write_pdf(path, [lines], metadata)


@pytest.fixture
def conn():
    connection = db.open_db(":memory:")
    yield connection
    connection.close()


@pytest.fixture
def root(tmp_path: Path) -> Path:
    root = tmp_path / "OneDrive"
    make_pdf(
        root / "Papers" / "a.pdf",
        [TITLE, f"doi:{DOI}", "Body text"],
        {"title": "Embedded Title", "author": "Jane Doe"},
    )
    return root


def run(conn, root: Path, lookup: Lookup, **kw):
    return run_pipeline(conn, root, ["Papers"], lookup, **kw)


def file_row(conn) -> sqlite3.Row:
    return conn.execute("SELECT * FROM files").fetchone()


def test_retry_after_crossref_failure_does_not_reread_the_pdf(conn, root, monkeypatch) -> None:
    spy = ExtractSpy(monkeypatch)
    lookup = Lookup(failing=True)
    first = run(conn, root, lookup)
    assert first.lookup_failed == ["Papers/a.pdf"] and spy.calls == 1
    assert file_row(conn)["item_id"] is None and file_row(conn)["pending_json"]

    lookup.failing = False
    second = run(conn, root, lookup)
    assert spy.calls == 1  # the PDF was not opened again
    assert second.matched == ["Papers/a.pdf"]
    row = file_row(conn)
    assert row["pending_json"] is None  # dropped once the file has an item
    assert db.get_item(conn, row["item_id"])["doi"] == DOI


def test_retry_keeps_title_author_and_verifies_against_stored_text(conn, root, monkeypatch) -> None:
    """A stored extraction must give the same outcome a fresh read would."""
    lookup = Lookup(failing=True)
    run(conn, root, lookup)
    monkeypatch.setattr(pipeline, "extract_pdf", lambda p: pytest.fail("re-read"))
    lookup.failing = False
    # Lookup now returns a hit whose title is NOT on the page: needs_review
    # with the embedded title/author from the stored extraction.
    lookup_other = Lookup(failing=False)
    lookup_other.lookup_doi = lambda doi: {**META, "title": "Completely Different Subject Matter"}
    result = run(conn, root, lookup_other)
    assert result.needs_review == ["Papers/a.pdf"]
    item = db.get_item(conn, file_row(conn)["item_id"])
    assert item["status"] == "needs_review" and item["suggested_doi"] == DOI
    assert item["title"] == "Embedded Title"
    assert item["authors"] == [{"family": "Doe", "given": "Jane"}]


def test_stored_extraction_is_used_even_for_cloud_only_file(conn, root, monkeypatch) -> None:
    lookup = Lookup(failing=True)
    run(conn, root, lookup)
    monkeypatch.setattr(pipeline, "extract_pdf", lambda p: pytest.fail("opened"))
    monkeypatch.setattr(pipeline, "_cloud_only_now", lambda *a: pytest.fail("not needed"))
    lookup.failing = False
    result = run(conn, root, lookup)  # hydrate=False
    assert result.matched == ["Papers/a.pdf"] and result.cloud_only_unprocessed == []


def test_cloud_only_file_without_stored_extraction_is_still_not_read(conn, root, monkeypatch) -> None:
    monkeypatch.setattr(pipeline, "_cloud_only_now", lambda *a: True)
    monkeypatch.setattr(pipeline, "extract_pdf", lambda p: pytest.fail("opened"))
    result = run(conn, root, Lookup(failing=False))
    assert result.cloud_only_unprocessed == ["Papers/a.pdf"]


def test_attempts_are_capped_then_queued_for_review(conn, root, monkeypatch) -> None:
    spy = ExtractSpy(monkeypatch)
    lookup = Lookup(failing=True)
    for attempt in range(1, MAX_ATTEMPTS):
        result = run(conn, root, lookup)
        assert result.lookup_failed == ["Papers/a.pdf"], attempt
        assert file_row(conn)["item_id"] is None
    final = run(conn, root, lookup)
    assert spy.calls == 1 and lookup.calls == MAX_ATTEMPTS
    assert final.needs_review == ["Papers/a.pdf"] and final.lookup_failed == []
    assert "Gave up after" in final.errors[-1][1]
    row = file_row(conn)
    item = db.get_item(conn, row["item_id"])
    assert item["status"] == "needs_review" and item["suggested_doi"] is None
    assert item["title"] == "Embedded Title"  # what the PDF yielded is kept
    assert row["pending_json"] is None

    again = run(conn, root, lookup)  # nothing left to retry
    assert again.already_done == 1 and lookup.calls == MAX_ATTEMPTS


def test_unexpected_reader_errors_are_capped_too(conn, root, monkeypatch) -> None:
    calls = []

    def broken(path):
        calls.append(path)
        raise RuntimeError("PDF library exploded")

    monkeypatch.setattr(pipeline, "extract_pdf", broken)
    lookup = Lookup(failing=False)
    for _ in range(MAX_ATTEMPTS - 1):
        result = run(conn, root, lookup)
        assert result.errors and file_row(conn)["item_id"] is None
    final = run(conn, root, lookup)
    assert len(calls) == MAX_ATTEMPTS
    assert final.needs_review == ["Papers/a.pdf"]
    item = db.get_item(conn, file_row(conn)["item_id"])
    assert item["status"] == "needs_review" and item["title"] is None
    run(conn, root, lookup)
    assert len(calls) == MAX_ATTEMPTS  # never opened again


def test_changed_file_discards_the_stored_extraction(conn, root, monkeypatch) -> None:
    spy = ExtractSpy(monkeypatch)
    lookup = Lookup(failing=True)
    run(conn, root, lookup)
    assert spy.calls == 1
    path = root / "Papers" / "a.pdf"
    make_pdf(path, [TITLE, f"doi:{DOI}", "Body text", "A new revision"])
    os.utime(path, ns=(10**18, 10**18))  # unmistakably a different mtime
    lookup.failing = False
    result = run(conn, root, lookup)
    assert spy.calls == 2  # the new version was read
    assert result.matched == ["Papers/a.pdf"]


@pytest.mark.parametrize(
    "raw",
    ["", "not json", "[]", "{}", '{"v": 99}', '{"v": 1, "size": 1}',
     '{"v": 1, "size": 1, "mtime_ns": 1, "attempts": "x", "extraction": null}'],
)
def test_unusable_pending_record_is_ignored(conn, root, monkeypatch, raw: str) -> None:
    run(conn, root, Lookup(failing=True))
    with conn:
        conn.execute("UPDATE files SET pending_json = ?", (raw or None,))
    spy = ExtractSpy(monkeypatch)
    result = run(conn, root, Lookup(failing=False))
    assert spy.calls == 1 and result.matched == ["Papers/a.pdf"]


def test_stored_text_is_bounded(conn) -> None:
    big = ExtractionResult(title=None, author=None, page_texts=("x" * 200_000,))
    with conn:
        db.insert_file(conn, rel_path="a.pdf", size=1, mtime_ns=1)
    pipeline._save_pending(conn, file_row(conn), big, 2)
    stored, attempts = pipeline._load_pending(file_row(conn))
    assert attempts == 2 and len(stored.page_texts[0]) == pipeline.MAX_STORED_PAGE_CHARS


def test_v3_database_gains_pending_column(tmp_path: Path) -> None:
    path = tmp_path / "lib.sqlite"
    c = db.open_db(path)
    with c:
        fid = db.insert_file(c, rel_path="a.pdf", size=1, mtime_ns=1)
    c.executescript("ALTER TABLE files DROP COLUMN pending_json; PRAGMA user_version = 3;")
    c.close()

    c = db.open_db(path)
    try:
        assert c.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION >= 4
        row = c.execute("SELECT * FROM files WHERE id = ?", (fid,)).fetchone()
        assert row["pending_json"] is None and row["rel_path"] == "a.pdf"
    finally:
        c.close()


def test_retry_after_onedrive_cut_mtime_does_not_reread(conn, root, monkeypatch) -> None:
    """The stored extraction stays valid when OneDrive cuts the mtime to whole seconds."""
    path = root / "Papers" / "a.pdf"
    os.utime(path, ns=(1792101946417772600, 1792101946417772600))
    spy = ExtractSpy(monkeypatch)
    lookup = Lookup(failing=True)
    run(conn, root, lookup)
    assert spy.calls == 1 and file_row(conn)["pending_json"]
    os.utime(path, ns=(1792101946000000000, 1792101946000000000))

    lookup.failing = False
    second = run(conn, root, lookup)

    assert spy.calls == 1  # not read again
    assert second.matched == ["Papers/a.pdf"]


def test_pending_record_keeps_the_title_guesses(conn, root) -> None:
    run(conn, root, Lookup(failing=True))
    stored, attempts = pipeline._load_pending(file_row(conn))
    assert attempts == 1 and stored is not None
    assert stored.title_guesses == ("Embedded Title",)


def test_old_format_pending_record_is_dropped_and_the_pdf_read_again(
    conn, root, monkeypatch
) -> None:
    """Version-1 records have no title guesses; bumping the version re-extracts them."""
    run(conn, root, Lookup(failing=True))
    row = file_row(conn)
    old = json.loads(row["pending_json"])
    old["v"] = 1
    del old["extraction"]["title_guesses"]
    with conn:
        conn.execute("UPDATE files SET pending_json = ?", (json.dumps(old),))
    assert pipeline._load_pending(file_row(conn)) == (None, 0)
    spy = ExtractSpy(monkeypatch)
    result = run(conn, root, Lookup(failing=False))
    assert spy.calls == 1 and result.matched == ["Papers/a.pdf"]


def test_an_outage_does_not_spend_the_files_attempts(conn, root) -> None:
    """Crossref unreachable for many runs must not queue a good file for review."""

    class Down(Lookup):
        def lookup_doi(self, doi: str) -> dict[str, Any] | None:
            self.calls += 1
            raise CrossrefError("offline", transient=True)

    lookup = Down()
    for _ in range(MAX_ATTEMPTS + 3):
        result = run(conn, root, lookup)
        assert result.lookup_failed == ["Papers/a.pdf"] and result.needs_review == []
    assert file_row(conn)["item_id"] is None

    back = Lookup(failing=False)
    assert run(conn, root, back).matched == ["Papers/a.pdf"]
