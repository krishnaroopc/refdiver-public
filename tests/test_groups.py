"""Tests for the user-defined groups in refdiver.db (in-memory/temp DBs only)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from refdiver import db


@pytest.fixture
def conn() -> sqlite3.Connection:
    connection = db.open_db(":memory:")
    yield connection
    connection.close()


def _items(conn: sqlite3.Connection) -> tuple[int, int, int]:
    with conn:
        a = db.insert_item(conn, title="Graphene transport", authors=[("Smith", "Alice")])
        b = db.insert_item(conn, title="Graphene sensors", authors=[("Jones", "Bob")])
        c = db.insert_item(conn, title="Protein folding", authors=[("Smith", "Carol")])
    return a, b, c


def _link_count(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT count(*) FROM item_groups").fetchone()[0]


# --- create / rename / delete ----------------------------------------------


def test_create_group_trims_and_lists(conn: sqlite3.Connection) -> None:
    with conn:
        phd = db.create_group(conn, "  phd \t")
        post = db.create_group(conn, "Postdoc1")
    assert db.get_group_by_name(conn, "phd")["id"] == phd
    assert db.get_group_by_name(conn, "phd")["name"] == "phd"
    assert db.get_group_by_name(conn, " POSTDOC1 ")["id"] == post
    assert db.get_group_by_name(conn, "nope") is None
    assert db.list_groups(conn) == [
        {"id": phd, "name": "phd", "item_count": 0},
        {"id": post, "name": "Postdoc1", "item_count": 0},
    ]


@pytest.mark.parametrize("bad", ["", "   ", "\t\n"])
def test_empty_group_name_rejected(conn: sqlite3.Connection, bad: str) -> None:
    with pytest.raises(ValueError, match="empty"):
        db.create_group(conn, bad)
    gid = db.create_group(conn, "ok")
    with pytest.raises(ValueError, match="empty"):
        db.rename_group(conn, gid, bad)
    assert db.list_groups(conn)[0]["name"] == "ok"


def test_group_names_unique_ignoring_case_and_padding(conn: sqlite3.Connection) -> None:
    with conn:
        db.create_group(conn, "phd")
        db.create_group(conn, "Ünïcode")
    for dup in ("PHD", "  Phd  ", "phd", "ünïcode", "ÜNÏCODE"):
        with pytest.raises(sqlite3.IntegrityError):
            db.create_group(conn, dup)
    assert len(db.list_groups(conn)) == 2


def test_schema_rejects_untrimmed_or_empty_names_via_raw_sql(
    conn: sqlite3.Connection,
) -> None:
    for bad in ("", " x", "x ", "\tx"):
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO user_groups(name, name_key) VALUES (?, ?)", (bad, bad))
    with pytest.raises(sqlite3.IntegrityError):  # raw insert, case-insensitive clash
        with conn:
            db.create_group(conn, "phd")
            conn.execute("INSERT INTO user_groups(name, name_key) VALUES ('PHD', 'other')")


def test_rename_group(conn: sqlite3.Connection) -> None:
    with conn:
        a = db.create_group(conn, "postdoc1")
        b = db.create_group(conn, "phd")
    with conn:
        db.rename_group(conn, a, "  Postdoc-A ")
    assert db.get_group_by_name(conn, "postdoc-a")["id"] == a
    assert db.get_group_by_name(conn, "postdoc1") is None
    # Changing only the case of its own name is fine.
    with conn:
        db.rename_group(conn, b, "PhD")
    assert db.get_group_by_name(conn, "phd")["name"] == "PhD"
    # Colliding with another group is not, and leaves the name unchanged.
    with pytest.raises(sqlite3.IntegrityError):
        db.rename_group(conn, a, "PHD")
    assert db.get_group_by_name(conn, "postdoc-a")["id"] == a
    with pytest.raises(KeyError):
        db.rename_group(conn, 999, "x")


def test_rename_keeps_assignments(conn: sqlite3.Connection) -> None:
    a, _, _ = _items(conn)
    with conn:
        gid = db.create_group(conn, "old")
        db.assign_to_group(conn, gid, [a])
        db.rename_group(conn, gid, "new")
    assert db.get_item_groups(conn, a) == [{"id": gid, "name": "new"}]


def test_delete_group_keeps_items(conn: sqlite3.Connection) -> None:
    a, b, c = _items(conn)
    with conn:
        gone = db.create_group(conn, "gone")
        kept = db.create_group(conn, "kept")
        db.assign_to_group(conn, gone, [a, b])
        db.assign_to_group(conn, kept, [a])
    with conn:
        db.delete_group(conn, gone)
    assert db.get_group_by_name(conn, "gone") is None
    assert conn.execute("SELECT count(*) FROM items").fetchone()[0] == 3
    assert db.get_item(conn, a)["title"] == "Graphene transport"
    assert sorted(db.search_items(conn, "graphene")) == [a, b]
    assert db.get_item_groups(conn, a) == [{"id": kept, "name": "kept"}]
    assert db.get_item_groups(conn, b) == []
    assert _link_count(conn) == 1
    # The name can be reused, and deleting an unknown group is a no-op.
    with conn:
        db.delete_group(conn, 999)
        db.create_group(conn, "GONE")


# --- assign / unassign ------------------------------------------------------


def test_assign_unassign(conn: sqlite3.Connection) -> None:
    a, b, c = _items(conn)
    with conn:
        gid = db.create_group(conn, "phd")
        db.assign_to_group(conn, gid, [a, b])
        db.assign_to_group(conn, gid, [b, c])  # b again: no error, no duplicate
    assert sorted(db.list_group_items(conn, gid)) == sorted([a, b, c])
    assert db.list_groups(conn)[0]["item_count"] == 3
    with conn:
        db.unassign_from_group(conn, gid, [a, b])
        db.unassign_from_group(conn, gid, [a])  # not assigned: no-op
    assert db.list_group_items(conn, gid) == [c]
    assert db.get_item_groups(conn, a) == []
    assert db.list_groups(conn)[0]["item_count"] == 1
    # Accepts any iterable, including an empty one.
    with conn:
        db.assign_to_group(conn, gid, iter([a]))
        db.assign_to_group(conn, gid, [])
    assert sorted(db.list_group_items(conn, gid)) == sorted([a, c])


def test_assign_unknown_group_or_item_rejected(conn: sqlite3.Connection) -> None:
    a, _, _ = _items(conn)
    with conn:
        gid = db.create_group(conn, "phd")
    with pytest.raises(sqlite3.IntegrityError):
        db.assign_to_group(conn, gid, [999])
    with pytest.raises(sqlite3.IntegrityError):
        db.assign_to_group(conn, 999, [a])
    assert _link_count(conn) == 0


def test_item_in_several_groups(conn: sqlite3.Connection) -> None:
    a, b, _ = _items(conn)
    with conn:
        phd = db.create_group(conn, "phd")
        post1 = db.create_group(conn, "postdoc1")
        post2 = db.create_group(conn, "postdoc2")
        db.assign_to_group(conn, phd, [a, b])
        db.assign_to_group(conn, post1, [a])
        db.assign_to_group(conn, post2, [a])
    assert [g["name"] for g in db.get_item_groups(conn, a)] == ["phd", "postdoc1", "postdoc2"]
    assert [g["name"] for g in db.get_item_groups(conn, b)] == ["phd"]
    assert db.list_group_items(conn, post1) == [a]
    assert sorted(db.list_group_items(conn, phd)) == sorted([a, b])
    assert [(g["name"], g["item_count"]) for g in db.list_groups(conn)] == [
        ("phd", 2), ("postdoc1", 1), ("postdoc2", 1),
    ]
    with conn:
        db.unassign_from_group(conn, phd, [a])
    assert [g["name"] for g in db.get_item_groups(conn, a)] == ["postdoc1", "postdoc2"]
    assert db.list_group_items(conn, phd) == [b]


# --- listing by group, combined with search --------------------------------


def test_list_group_items_ordering_and_limit(conn: sqlite3.Connection) -> None:
    with conn:
        z = db.insert_item(conn, title="zebra")
        a = db.insert_item(conn, title="Apple")
        m = db.insert_item(conn, title="mango")
        gid = db.create_group(conn, "g")
        db.assign_to_group(conn, gid, [z, a, m])
    assert db.list_group_items(conn, gid) == [a, m, z]
    assert db.list_group_items(conn, gid, limit=2) == [a, m]
    assert db.list_group_items(conn, 999) == []


def test_list_group_items_with_search(conn: sqlite3.Connection) -> None:
    a, b, c = _items(conn)
    with conn:
        g1 = db.create_group(conn, "g1")
        g2 = db.create_group(conn, "g2")
        db.assign_to_group(conn, g1, [a, c])
        db.assign_to_group(conn, g2, [b])
    # Search narrows the group; items outside the group never appear.
    assert db.list_group_items(conn, g1, "graphene") == [a]
    assert db.list_group_items(conn, g1, "smith") == sorted([a, c])
    assert db.list_group_items(conn, g1, "protein") == [c]
    assert db.list_group_items(conn, g2, "smith") == []
    assert db.list_group_items(conn, g2, "graphene sensors") == [b]
    assert db.list_group_items(conn, g1, "graphene", limit=0) == []
    # Blank/None text means no search filter; wordless text matches nothing.
    assert sorted(db.list_group_items(conn, g1, None)) == sorted([a, c])
    assert sorted(db.list_group_items(conn, g1, "   ")) == sorted([a, c])
    assert db.list_group_items(conn, g1, "!!!") == []
    # FTS syntax in user input must not raise, same as search_items.
    assert db.list_group_items(conn, g1, 'smith* ("graphene" ^-:') == [a]
    # Search results stay in sync after edits.
    with conn:
        db.update_item(conn, a, title="Bilayer transport")
    assert db.list_group_items(conn, g1, "graphene") == []
    assert db.list_group_items(conn, g1, "bilayer") == [a]


# --- deleting items ----------------------------------------------------------


def test_delete_item_removes_links_only(conn: sqlite3.Connection) -> None:
    a, b, _ = _items(conn)
    with conn:
        g1 = db.create_group(conn, "g1")
        g2 = db.create_group(conn, "g2")
        db.assign_to_group(conn, g1, [a, b])
        db.assign_to_group(conn, g2, [a])
    with conn:
        db.delete_item(conn, a)
    assert conn.execute(
        "SELECT count(*) FROM item_groups WHERE item_id = ?", (a,)
    ).fetchone()[0] == 0
    assert db.list_group_items(conn, g1) == [b]
    assert db.list_group_items(conn, g2) == []
    assert db.list_group_items(conn, g1, "graphene") == [b]
    # Both groups survive, with updated counts.
    assert [(g["name"], g["item_count"]) for g in db.list_groups(conn)] == [
        ("g1", 1), ("g2", 0),
    ]


# --- schema version and migration ------------------------------------------


def test_groups_schema_present_and_version(conn: sqlite3.Connection) -> None:
    assert db.SCHEMA_VERSION >= 2
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert {"user_groups", "item_groups"} <= names


def test_version_1_database_migrates_and_keeps_data(tmp_path: Path) -> None:
    path = tmp_path / "old.sqlite"
    c = db.open_db(path)
    with c:
        item_id = db.insert_item(c, title="Legacy paper", authors=[("Doe", "Jane")])
        db.insert_file(c, rel_path="Papers/a.pdf", size=1, mtime_ns=1, item_id=item_id)
    # Turn it into a pre-groups (version 1) database.
    c.executescript("DROP TABLE item_groups; DROP TABLE user_groups; PRAGMA user_version = 1;")
    c.close()

    c = db.connect(path)
    assert not c.execute(
        "SELECT 1 FROM sqlite_master WHERE name IN ('user_groups', 'item_groups')"
    ).fetchall()
    db.init_db(c)
    assert c.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    # Existing data and search are untouched; groups work on the old items.
    assert db.get_item(c, item_id)["title"] == "Legacy paper"
    assert db.search_items(c, "legacy") == [item_id]
    assert db.get_file_by_path(c, "Papers/a.pdf")["item_id"] == item_id
    with c:
        gid = db.create_group(c, "phd")
        db.assign_to_group(c, gid, [item_id])
    assert db.list_group_items(c, gid, "legacy") == [item_id]
    db.init_db(c)  # idempotent afterwards, keeps the group data
    assert db.list_group_items(c, gid) == [item_id]
    c.close()

    c = db.open_db(path)  # and a normal reopen
    assert db.get_group_by_name(c, "PHD")["id"] == gid
    c.close()
