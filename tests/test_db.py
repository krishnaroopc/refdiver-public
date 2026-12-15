"""Tests for refdiver.db using in-memory or temp-dir databases only."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from refdiver import db
from refdiver.config import REPO_ROOT, load_config


@pytest.fixture
def conn() -> sqlite3.Connection:
    connection = db.open_db(":memory:")
    yield connection
    connection.close()


def _fts_row(conn: sqlite3.Connection, item_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT title, authors, abstract, journal FROM items_fts WHERE rowid = ?",
        (item_id,),
    ).fetchone()


# --- connection and schema -------------------------------------------------


def test_foreign_keys_on(conn: sqlite3.Connection) -> None:
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_init_db_is_idempotent(tmp_path: Path) -> None:
    path = tmp_path / "sub" / "lib.sqlite"
    first = db.open_db(path)
    with first:
        item_id = db.insert_item(first, title="Persisted", authors=[("Doe", "Jane")])
    first.close()

    second = db.open_db(path)
    db.init_db(second)  # third run on the same file
    assert second.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    assert db.get_item(second, item_id)["title"] == "Persisted"
    assert db.search_items(second, "persisted") == [item_id]
    assert second.execute("SELECT count(*) FROM items_fts").fetchone()[0] == 1
    second.close()


def test_v2_database_gains_suggested_doi_column(tmp_path: Path) -> None:
    path = tmp_path / "lib.sqlite"
    c = db.open_db(path)
    with c:
        item_id = db.insert_item(c, title="Legacy", status="needs_review")
    # Turn it into a version-2 database (before items.suggested_doi).
    c.executescript("ALTER TABLE items DROP COLUMN suggested_doi; PRAGMA user_version = 2;")
    c.close()

    c = db.open_db(path)
    try:
        assert c.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION >= 3
        item = db.get_item(c, item_id)
        assert item["title"] == "Legacy" and item["suggested_doi"] is None
        with c:
            db.update_item(c, item_id, suggested_doi="10.1/x")
        assert db.get_item(c, item_id)["suggested_doi"] == "10.1/x"
    finally:
        c.close()


def test_v5_database_gains_article_number_column(tmp_path: Path) -> None:
    """Migration 5 -> 6: old rows keep their data and get a NULL article_number."""
    assert db.SCHEMA_VERSION >= 6
    path = tmp_path / "lib.sqlite"
    c = db.open_db(path)
    assert "article_number" in {r["name"] for r in c.execute("PRAGMA table_info(items)")}
    with c:
        item_id = db.insert_item(c, title="Legacy", pages="1-5", status="matched")
    # Turn it into a version-5 database (before items.article_number).
    c.executescript("ALTER TABLE items DROP COLUMN article_number; PRAGMA user_version = 5;")
    assert "article_number" not in {r["name"] for r in c.execute("PRAGMA table_info(items)")}
    c.close()

    c = db.open_db(path)
    try:
        assert c.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
        item = db.get_item(c, item_id)
        assert item["title"] == "Legacy" and item["pages"] == "1-5"
        assert item["article_number"] is None
        with c:
            db.update_item(c, item_id, article_number="e0193972")
            new_id = db.insert_item(c, title="New", article_number="061103")
        assert db.get_item(c, item_id)["article_number"] == "e0193972"
        assert db.get_item(c, new_id)["article_number"] == "061103"
    finally:
        c.close()


def test_newer_schema_version_refused(tmp_path: Path) -> None:
    path = tmp_path / "lib.sqlite"
    c = db.open_db(path)
    c.execute(f"PRAGMA user_version = {db.SCHEMA_VERSION + 1}")
    c.close()
    c = db.connect(path)
    with pytest.raises(RuntimeError, match="newer"):
        db.init_db(c)
    c.close()


def test_expected_tables_exist(conn: sqlite3.Connection) -> None:
    names = {
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    assert {"items", "authors", "item_authors", "files", "folders", "api_cache",
            "items_fts"} <= names
    file_cols = {r["name"] for r in conn.execute("PRAGMA table_info(files)")}
    assert {"rel_path", "size", "mtime_ns", "content_hash", "cloud_only",
            "original_filename", "item_id", "folder_id"} <= file_cols


def test_db_path_configurable(tmp_path: Path) -> None:
    base = f'onedrive_root = "{tmp_path.as_posix()}"\nmailto = "a@b.c"\nwatched_folders = []\n'
    cfg_path = tmp_path / "config.local.toml"
    cfg_path.write_text(base, encoding="utf-8")
    assert load_config(cfg_path).db_path == REPO_ROOT / "refdiver.sqlite"

    custom = tmp_path / "x" / "lib.sqlite"
    cfg_path.write_text(base + f"db_path = '{custom.as_posix()}'\n", encoding="utf-8")
    assert load_config(cfg_path).db_path == custom

    cfg_path.write_text(base + "db_path = 'data/lib.sqlite'\n", encoding="utf-8")
    assert load_config(cfg_path).db_path == REPO_ROOT / "data" / "lib.sqlite"


# --- items and ordered authors ---------------------------------------------


def test_insert_and_get_item_with_ordered_authors(conn: sqlite3.Connection) -> None:
    authors = [("Zeta", "Anna"), ("Alpha", "Bert"), "CMS Collaboration", ("Mid", "Carl")]
    with conn:
        item_id = db.insert_item(
            conn,
            title="Quantum widgets",
            year=2021,
            journal="Nature",
            volume="5",
            pages="1-10",
            doi="10.1000/ABC",
            abstract="We study widgets.",
            authors=authors,
        )
    item = db.get_item(conn, item_id)
    assert item["title"] == "Quantum widgets"
    assert item["year"] == 2021
    assert item["status"] == "new"
    assert [a["family"] for a in item["authors"]] == ["Zeta", "Alpha", "CMS Collaboration", "Mid"]
    assert item["authors"][0] == {"family": "Zeta", "given": "Anna"}
    assert item["authors"][2]["given"] == ""
    # DOI lookups are case-insensitive.
    row = conn.execute("SELECT id FROM items WHERE doi = ?", ("10.1000/abc",)).fetchone()
    assert row[0] == item_id


def test_reorder_authors_and_shared_author_rows(conn: sqlite3.Connection) -> None:
    with conn:
        a = db.insert_item(conn, title="A", authors=[("Doe", "Jane"), ("Roe", "Rick")])
        b = db.insert_item(conn, title="B", authors=[("Roe", "Rick")])
        db.set_item_authors(conn, a, [("Roe", "Rick"), ("Doe", "Jane")])
    assert [x["family"] for x in db.get_item(conn, a)["authors"]] == ["Roe", "Doe"]
    assert conn.execute("SELECT count(*) FROM authors").fetchone()[0] == 2
    assert db.get_item(conn, b)["authors"] == [{"family": "Roe", "given": "Rick"}]


def test_status_constraint(conn: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        db.insert_item(conn, title="x", status="bogus")
    with conn:
        item_id = db.insert_item(conn, title="x")
        db.update_item(conn, item_id, status="needs_review")
    assert db.get_item(conn, item_id)["status"] == "needs_review"


def test_unknown_field_rejected(conn: sqlite3.Connection) -> None:
    with pytest.raises(ValueError, match="Unknown field"):
        db.insert_item(conn, titel="typo")


# --- full-text search and sync ---------------------------------------------


def _seed(conn: sqlite3.Connection) -> tuple[int, int]:
    with conn:
        a = db.insert_item(
            conn,
            title="Graphene transport at low temperature",
            journal="Physical Review Letters",
            abstract="Electron mobility in suspended samples.",
            authors=[("Müller", "Hans"), ("Smith", "Alice")],
        )
        b = db.insert_item(
            conn,
            title="Protein folding kinetics",
            journal="Journal of Molecular Biology",
            abstract="Folding of small proteins.",
            authors=[("Jones", "Bob")],
        )
    return a, b


def test_fts_search_each_column(conn: sqlite3.Connection) -> None:
    a, b = _seed(conn)
    assert db.search_items(conn, "graphene") == [a]           # title
    assert db.search_items(conn, "smith") == [a]              # authors
    assert db.search_items(conn, "mobility") == [a]           # abstract
    assert db.search_items(conn, "molecular biology") == [b]  # journal
    assert db.search_items(conn, "muller") == [a]             # diacritics folded
    assert db.search_items(conn, "fold") == [b]               # prefix match
    assert db.search_items(conn, "graphene jones") == []      # all words required
    assert db.search_items(conn, "") == []
    # FTS syntax in user input must not raise.
    assert db.search_items(conn, 'smith* ("graphene" ^-:') == [a]
    assert db.search_items(conn, "NEAR OR AND") == []


def test_fts_follows_item_update(conn: sqlite3.Connection) -> None:
    a, _ = _seed(conn)
    with conn:
        db.update_item(conn, a, title="Bilayer transport", journal="Science")
    assert db.search_items(conn, "graphene") == []
    assert db.search_items(conn, "bilayer") == [a]
    assert db.search_items(conn, "science") == [a]
    assert db.search_items(conn, "physical review") == []
    # Status-only updates leave the FTS row intact.
    with conn:
        db.update_item(conn, a, status="matched")
    assert db.search_items(conn, "bilayer") == [a]


def test_fts_follows_author_changes(conn: sqlite3.Connection) -> None:
    a, b = _seed(conn)
    with conn:
        db.set_item_authors(conn, a, [("Garcia", "Luis")])
    assert db.search_items(conn, "smith") == []
    assert db.search_items(conn, "garcia") == [a]
    # Renaming an author record reindexes every item that uses it.
    with conn:
        db.set_item_authors(conn, b, [("Garcia", "Luis"), ("Jones", "Bob")])
        conn.execute("UPDATE authors SET family = 'Garcia-Lopez' WHERE family = 'Garcia'")
    assert sorted(db.search_items(conn, "lopez")) == sorted([a, b])
    # Removing all authors.
    with conn:
        db.set_item_authors(conn, a, [])
    assert db.search_items(conn, "lopez") == [b]
    assert _fts_row(conn, a)["authors"] is None


def test_fts_follows_delete(conn: sqlite3.Connection) -> None:
    a, b = _seed(conn)
    with conn:
        db.delete_item(conn, a)
    assert db.search_items(conn, "graphene") == []
    assert _fts_row(conn, a) is None
    assert conn.execute("SELECT count(*) FROM items_fts").fetchone()[0] == 1
    assert conn.execute(
        "SELECT count(*) FROM item_authors WHERE item_id = ?", (a,)
    ).fetchone()[0] == 0
    assert db.search_items(conn, "protein") == [b]


def test_rebuild_fts_matches_trigger_state(conn: sqlite3.Connection) -> None:
    _seed(conn)
    before = conn.execute("SELECT rowid, * FROM items_fts ORDER BY rowid").fetchall()
    with conn:
        db.rebuild_fts(conn)
    after = conn.execute("SELECT rowid, * FROM items_fts ORDER BY rowid").fetchall()
    assert [tuple(r) for r in before] == [tuple(r) for r in after]


# --- files, folders and relative paths -------------------------------------


def test_to_rel_path(tmp_path: Path) -> None:
    root = tmp_path / "OneDrive"
    assert db.to_rel_path(root / "Papers" / "x.pdf", root) == "Papers/x.pdf"
    assert db.to_rel_path("Papers\\sub\\x.pdf", root) == "Papers/sub/x.pdf"
    assert db.to_rel_path(root, root, allow_root=True) == ""
    with pytest.raises(ValueError, match="not inside"):
        db.to_rel_path(tmp_path / "elsewhere" / "x.pdf", root)
    with pytest.raises(ValueError, match="'..'"):
        db.to_rel_path("../x.pdf", root)
    assert db.from_rel_path("Papers/x.pdf", root) == root / "Papers" / "x.pdf"


def test_files_store_relative_paths(conn: sqlite3.Connection, tmp_path: Path) -> None:
    root = tmp_path / "OneDrive"
    abs_file = root / "Papers" / "Doe_2020.pdf"
    with conn:
        item_id = db.insert_item(conn, title="T")
        folder_id = db.get_or_create_folder(conn, db.to_rel_path(abs_file.parent, root))
        file_id = db.insert_file(
            conn,
            rel_path=db.to_rel_path(abs_file, root),
            size=1234,
            mtime_ns=1_700_000_000_123_456_789,
            content_hash="ab" * 32,
            cloud_only=True,
            item_id=item_id,
            folder_id=folder_id,
        )
    row = conn.execute("SELECT * FROM files WHERE id = ?", (file_id,)).fetchone()
    assert row["rel_path"] == "Papers/Doe_2020.pdf"
    assert str(tmp_path) not in row["rel_path"]
    assert row["original_filename"] == "Doe_2020.pdf"
    assert row["size"] == 1234
    assert row["mtime_ns"] == 1_700_000_000_123_456_789
    assert row["cloud_only"] == 1
    assert db.from_rel_path(row["rel_path"], root) == abs_file
    # Case-insensitive lookup and uniqueness, as on NTFS.
    assert db.get_file_by_path(conn, "papers\\doe_2020.PDF")["id"] == file_id
    with pytest.raises(sqlite3.IntegrityError):
        db.insert_file(conn, rel_path="PAPERS/doe_2020.pdf", size=1, mtime_ns=1)
    conn.rollback()
    folder = conn.execute("SELECT * FROM folders WHERE id = ?", (folder_id,)).fetchone()
    assert (folder["rel_path"], folder["name"]) == ("Papers", "Papers")
    assert db.get_or_create_folder(conn, "papers") == folder_id

    # Rename keeps original_filename; deleting the item unlinks the file.
    with conn:
        db.update_file(conn, file_id, rel_path="Papers/Doe-2020-T.pdf", cloud_only=False)
        db.delete_item(conn, item_id)
    row = conn.execute("SELECT * FROM files WHERE id = ?", (file_id,)).fetchone()
    assert row["rel_path"] == "Papers/Doe-2020-T.pdf"
    assert row["original_filename"] == "Doe_2020.pdf"
    assert row["cloud_only"] == 0
    assert row["item_id"] is None


@pytest.mark.parametrize(
    "bad", ["C:/OneDrive/x.pdf", "/abs/x.pdf", "\\\\server\\share\\x.pdf", "../x.pdf", ""]
)
def test_absolute_or_escaping_paths_rejected(conn: sqlite3.Connection, bad: str) -> None:
    with pytest.raises(ValueError):
        db.insert_file(conn, rel_path=bad, size=1, mtime_ns=1)


def test_schema_check_blocks_raw_absolute_insert(conn: sqlite3.Connection) -> None:
    for bad in ("C:/x.pdf", "/x.pdf", "a\\b.pdf", ""):
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO files(rel_path, original_filename, size, mtime_ns) "
                "VALUES (?, 'x.pdf', 1, 1)",
                (bad,),
            )


def test_foreign_key_enforced(conn: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        db.insert_file(conn, rel_path="x.pdf", size=1, mtime_ns=1, item_id=999)


# --- API cache --------------------------------------------------------------


def test_api_cache_roundtrip(conn: sqlite3.Connection) -> None:
    assert db.cache_get(conn, "crossref", "10.1/x") is None
    with conn:
        db.cache_put(conn, "crossref", "10.1/x", '{"a": 1}', 200)
        db.cache_put(conn, "crossref", "10.1/x", '{"a": 2}', 200)
        db.cache_put(conn, "openalex", "10.1/x", "{}", 404)
    row = db.cache_get(conn, "crossref", "10.1/x")
    assert row["response"] == '{"a": 2}'
    assert row["http_status"] == 200
    assert row["fetched_at"]
    assert db.cache_get(conn, "openalex", "10.1/x")["http_status"] == 404
    assert conn.execute("SELECT count(*) FROM api_cache").fetchone()[0] == 2


# A sub-second mtime as on a real OneDrive file, and the same cut to whole seconds.
PRECISE_NS = 1792101946417772600
WHOLE_NS = 1792101946000000000


@pytest.mark.parametrize(
    ("recorded", "current", "same"),
    [
        (PRECISE_NS, PRECISE_NS, True),
        (PRECISE_NS, WHOLE_NS, True),  # OneDrive cut it to whole seconds
        (WHOLE_NS, WHOLE_NS, True),
        (WHOLE_NS, PRECISE_NS, False),  # never the other way round
        (PRECISE_NS, WHOLE_NS + 1_000_000_000, False),  # rounded up: a real change
        (PRECISE_NS, WHOLE_NS - 1_000_000_000, False),
        (PRECISE_NS, PRECISE_NS + 1, False),
    ],
)
def test_same_mtime(recorded: int, current: int, same: bool) -> None:
    assert db.same_mtime(recorded, current) is same
