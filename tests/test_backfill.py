"""Tests for the article-number backfill (cached Crossref data only; temp databases)."""

from __future__ import annotations

import builtins
import json
import pathlib
import socket
from pathlib import Path

import httpx
import pytest

from refdiver import __main__ as cli
from refdiver import backfill, db

PLOS_DOI = "10.1371/journal.pone.0193972"
APS_DOI = "10.1103/physrevlett.98.061103"


def crossref_body(doi: str, **extra) -> str:
    """A minimal Crossref ``/works/{doi}`` response body as it is cached."""
    message = {"DOI": doi, "title": ["T"], "type": "journal-article", "volume": "13", **extra}
    return json.dumps({"status": "ok", "message-type": "work", "message": message})


@pytest.fixture
def conn(tmp_path: Path):
    c = db.open_db(tmp_path / "b.sqlite")
    yield c
    c.close()


def _library(conn) -> dict[str, int]:
    """Items covering every case, plus their cache rows; returns name -> item id."""
    put = lambda key, body, status=200: db.cache_put(conn, "crossref", key, body, status)
    with conn:
        ids = {
            "plos": db.insert_item(conn, title="P", doi=PLOS_DOI, pages=None, volume="13",
                                   issue="3", status="matched"),
            # Stored DOI in another spelling than the cache key (normalised lower-case).
            "aps": db.insert_item(conn, title="A", doi="https://doi.org/10.1103/PhysRevLett.98.061103",
                                  pages="061103-1", status="matched"),
            "paged": db.insert_item(conn, title="Pg", doi="10.1000/paged", pages="1-10"),
            "uncached": db.insert_item(conn, title="U", doi="10.1000/uncached"),
            "notfound": db.insert_item(conn, title="N", doi="10.1000/notfound"),
            "corrupt": db.insert_item(conn, title="C", doi="10.1000/corrupt"),
            "bad_doi": db.insert_item(conn, title="B", doi="not a doi"),
            "no_doi": db.insert_item(conn, title="ND"),
            "already": db.insert_item(conn, title="Al", doi="10.1000/already", article_number="kept"),
            "edited": db.insert_item(conn, title="E", doi="10.1000/edited", article_number=""),
        }
        put(PLOS_DOI, crossref_body(PLOS_DOI, **{"article-number": " e0193972 "}))
        put(APS_DOI, crossref_body(APS_DOI, **{"article-number": "061103", "page": "061103-1"}))
        put("10.1000/paged", crossref_body("10.1000/paged", page="1-10"))
        # Only a 200 is trusted, even if a non-200 body happens to parse.
        put("10.1000/notfound", crossref_body("10.1000/notfound", **{"article-number": "X"}), 404)
        put("10.1000/corrupt", "{not json")
        put("10.1000/already", crossref_body("10.1000/already", **{"article-number": "NEW"}))
        put("10.1000/edited", crossref_body("10.1000/edited", **{"article-number": "NEW"}))
    return ids


def _article_numbers(conn) -> dict[int, str | None]:
    return {r["id"]: r["article_number"] for r in conn.execute("SELECT id, article_number FROM items")}


@pytest.fixture
def offline(monkeypatch):
    """Fail the test on any network or file access."""
    def refuse(*_a, **_k):
        raise AssertionError("backfill must not use the network or read files")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(httpx.Client, "send", refuse)
    monkeypatch.setattr(builtins, "open", refuse)
    monkeypatch.setattr(pathlib.Path, "open", refuse)


def test_backfill_fills_only_null_from_cache(conn, offline) -> None:
    ids = _library(conn)
    before = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM items")}
    result = backfill.backfill_article_numbers(conn)
    assert result.filled == [(ids["plos"], "e0193972"), (ids["aps"], "061103")]
    # plos, aps, paged, uncached, notfound, corrupt, bad_doi (no_doi/already/edited are skipped)
    assert result.checked == 7
    assert result.no_article_number == 1  # paged
    assert result.no_cache == 3  # uncached, notfound (404), corrupt
    assert result.bad_doi == 1
    numbers = _article_numbers(conn)
    assert numbers[ids["plos"]] == "e0193972" and numbers[ids["aps"]] == "061103"
    assert numbers[ids["already"]] == "kept" and numbers[ids["edited"]] == ""  # never overwritten
    for name in ("paged", "uncached", "notfound", "corrupt", "bad_doi", "no_doi"):
        assert numbers[ids[name]] is None
    # Nothing but article_number (and updated_at) changes.
    for row in conn.execute("SELECT * FROM items"):
        changed = {k for k, v in dict(row).items() if before[row["id"]][k] != v}
        assert changed <= {"article_number", "updated_at"}


def test_backfill_is_idempotent_and_dry_run_writes_nothing(conn, offline) -> None:
    ids = _library(conn)
    dry = backfill.backfill_article_numbers(conn, dry_run=True)
    assert [i for i, _ in dry.filled] == [ids["plos"], ids["aps"]]
    assert _article_numbers(conn)[ids["plos"]] is None  # dry run: unchanged
    first = backfill.backfill_article_numbers(conn)
    assert first.filled == dry.filled
    snapshot = _article_numbers(conn)
    second = backfill.backfill_article_numbers(conn)
    assert second.filled == [] and second.checked == 5  # the 5 that cannot be filled
    assert _article_numbers(conn) == snapshot


def test_backfilled_number_reaches_the_exports(conn, offline) -> None:
    from refdiver import bibtex, citations

    ids = _library(conn)
    backfill.backfill_article_numbers(conn)
    csl = citations.item_to_csl(db.get_item(conn, ids["plos"]))
    assert csl["number"] == "e0193972"
    assert "eid = {e0193972}" in bibtex.format_entry(db.get_item(conn, ids["plos"]), "k")


def test_cli_backfill(tmp_path: Path, capsys) -> None:
    db_path = tmp_path / "lib.sqlite"
    c = db.open_db(db_path)
    try:
        ids = _library(c)
    finally:
        c.close()
    root = tmp_path / "root"
    root.mkdir()
    cfg = tmp_path / "config.local.toml"
    cfg.write_text(
        f'onedrive_root = "{root.as_posix()}"\nmailto = "t@example.com"\n'
        f'db_path = "{db_path.as_posix()}"\nwatched_folders = []\n',
        encoding="utf-8",
    )
    assert cli.main(["backfill-article-number", "--config", str(cfg), "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert f"item {ids['plos']}: article_number = e0193972" in out and "would fill 2" in out
    assert cli.main(["backfill-article-number", "--config", str(cfg)]) == 0
    assert "filled 2" in capsys.readouterr().out
    assert cli.main(["backfill-article-number", "--config", str(cfg)]) == 0
    assert "filled 0" in capsys.readouterr().out
    c = db.open_db(db_path)
    try:
        assert db.get_item(c, ids["aps"])["article_number"] == "061103"
    finally:
        c.close()


def test_cli_backfill_bad_config(tmp_path: Path, capsys) -> None:
    assert cli.main(["backfill-article-number", "--config", str(tmp_path / "missing.toml")]) == 2
    assert "refdiver:" in capsys.readouterr().err


# --- years -------------------------------------------------------------------


def dated_body(doi: str, **dates: int) -> str:
    """A cached body with the given date fields (``published_print`` -> ``published-print``)."""
    return crossref_body(
        doi, **{f.replace("_", "-"): {"date-parts": [[y]]} for f, y in dates.items()}
    )


def _year_library(conn) -> dict[str, int]:
    put = lambda key, body, status=200: db.cache_put(conn, "crossref", key, body, status)
    with conn:
        ids = {
            # Online first 2019, print 2020; stored with the old (issued) year.
            "online_first": db.insert_item(conn, title="O", doi="10.1000/of", year=2019),
            "online_only": db.insert_item(conn, title="N", doi="10.1000/oo", year=2019),
            "already": db.insert_item(conn, title="A", doi="10.1000/al", year=2020),
            # Year edited by hand to neither Crossref value: left alone.
            "edited": db.insert_item(conn, title="E", doi="10.1000/ed", year=2005),
            "uncached": db.insert_item(conn, title="U", doi="10.1000/un", year=2019),
            "no_year": db.insert_item(conn, title="Y", doi="10.1000/ny"),
        }
        put("10.1000/of", dated_body("10.1000/of", issued=2019, published_print=2020))
        put("10.1000/oo", dated_body("10.1000/oo", issued=2019, published_online=2019))
        put("10.1000/al", dated_body("10.1000/al", issued=2020, published_print=2020))
        put("10.1000/ed", dated_body("10.1000/ed", issued=2019, published_print=2020))
        put("10.1000/ny", dated_body("10.1000/ny", issued=2019, published_print=2020))
    return ids


def _years(conn) -> dict[int, int | None]:
    return {r["id"]: r["year"] for r in conn.execute("SELECT id, year FROM items")}


def test_year_backfill_changes_only_years_from_the_old_rule(conn, offline) -> None:
    ids = _year_library(conn)
    before = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM items")}
    result = backfill.backfill_years(conn)
    assert result.changed == [(ids["online_first"], 2019, 2020)]
    assert result.checked == 5  # no_year is not looked at
    assert (result.same, result.edited, result.no_cache) == (2, 1, 1)
    years = _years(conn)
    assert years[ids["online_first"]] == 2020
    assert years[ids["edited"]] == 2005 and years[ids["no_year"]] is None
    for row in conn.execute("SELECT * FROM items"):
        changed = {k for k, v in dict(row).items() if before[row["id"]][k] != v}
        assert changed <= {"year", "updated_at"}


def test_year_backfill_is_idempotent_and_dry_run_writes_nothing(conn, offline) -> None:
    ids = _year_library(conn)
    dry = backfill.backfill_years(conn, dry_run=True)
    assert dry.changed == [(ids["online_first"], 2019, 2020)]
    assert _years(conn)[ids["online_first"]] == 2019
    backfill.backfill_years(conn)
    again = backfill.backfill_years(conn)
    assert again.changed == [] and again.same == 3


def test_cli_backfill_year(tmp_path: Path, capsys) -> None:
    db_path = tmp_path / "lib.sqlite"
    c = db.open_db(db_path)
    try:
        ids = _year_library(c)
    finally:
        c.close()
    root = tmp_path / "root"
    root.mkdir()
    cfg = tmp_path / "config.local.toml"
    cfg.write_text(
        f'onedrive_root = "{root.as_posix()}"\nmailto = "t@example.com"\n'
        f'db_path = "{db_path.as_posix()}"\nwatched_folders = []\n',
        encoding="utf-8",
    )
    assert cli.main(["backfill-year", "--config", str(cfg), "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert f"item {ids['online_first']}: year 2019 -> 2020" in out and "would change 1" in out
    assert cli.main(["backfill-year", "--config", str(cfg)]) == 0
    assert "changed 1" in capsys.readouterr().out
