"""Groups UI routes: filter + search, manage, bulk assign, CSRF, escaping."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from refdiver import db
from refdiver.web import create_app

BASE = "http://127.0.0.1:8765"
GOOD = {"Origin": BASE}


@pytest.fixture
def env(tmp_path: Path):
    db_path = tmp_path / "lib.sqlite"
    conn = db.open_db(db_path)
    with conn:
        ids = [
            db.insert_item(conn, title="Magnetic alpha", year=2020, authors=[("Smith", "A")]),
            db.insert_item(conn, title="Magnetic beta", year=2021, authors=[("Jones", "B")]),
            db.insert_item(conn, title="Polymer gamma", year=2022, authors=[("Lee", "C")]),
        ]
    conn.close()
    client = TestClient(create_app(db_path), base_url=BASE)
    return client, db_path, ids


def group_ids(db_path: Path, name: str) -> list[int]:
    conn = db.connect(db_path)
    try:
        g = db.get_group_by_name(conn, name)
        return db.list_group_items(conn, g["id"]) if g else []
    finally:
        conn.close()


def make_group(client: TestClient, name: str) -> None:
    assert client.post("/groups/create", data={"name": name}, headers=GOOD).status_code == 200


def gid(db_path: Path, name: str) -> int:
    conn = db.connect(db_path)
    try:
        return db.get_group_by_name(conn, name)["id"]
    finally:
        conn.close()


def test_create_rename_delete(env):
    client, db_path, ids = env
    make_group(client, "phd")
    assert "phd" in client.get("/groups").text
    g = gid(db_path, "phd")
    r = client.post("/groups/rename", data={"group_id": g, "name": "postdoc"}, headers=GOOD)
    assert r.status_code == 200 and "postdoc" in r.text
    client.post("/groups/bulk", data={"group_id": g, "action": "assign", "ids": ids[:1]},
                headers=GOOD)
    assert client.post("/groups/delete", data={"group_id": g}, headers=GOOD).status_code == 200
    conn = db.connect(db_path)
    assert db.get_item(conn, ids[0]) is not None  # items survive
    conn.close()


def test_duplicate_and_blank_names(env):
    client, _, _ = env
    make_group(client, "phd")
    assert client.post("/groups/create", data={"name": "PHD"}, headers=GOOD).status_code == 400
    assert client.post("/groups/create", data={"name": "  "}, headers=GOOD).status_code == 400
    r = client.post("/groups/rename", data={"group_id": 999, "name": "x"}, headers=GOOD)
    assert r.status_code == 404


def test_bulk_assign_unassign_and_filter_with_search(env):
    client, db_path, ids = env
    make_group(client, "phd")
    g = gid(db_path, "phd")
    r = client.post("/groups/bulk", data={"group_id": g, "action": "assign",
                                          "ids": [ids[0], ids[2]]}, headers=GOOD)
    assert r.status_code == 200 and "Added 2" in r.text
    assert sorted(group_ids(db_path, "phd")) == sorted([ids[0], ids[2]])

    html = client.get("/items", params={"group": g}).text
    assert "Magnetic alpha" in html and "Polymer gamma" in html and "Magnetic beta" not in html
    html = client.get("/items", params={"group": g, "q": "magnetic"}).text
    assert "Magnetic alpha" in html and "Polymer gamma" not in html
    assert "Magnetic beta" not in html
    full = client.get("/", params={"group": g}).text
    assert f'<option value="{g}" selected>' in full

    r = client.post("/groups/bulk", data={"group_id": g, "action": "unassign",
                                          "ids": [ids[0]]}, headers=GOOD)
    assert "Removed 1" in r.text
    assert group_ids(db_path, "phd") == [ids[2]]


def test_bulk_errors(env):
    client, db_path, ids = env
    make_group(client, "phd")
    g = gid(db_path, "phd")
    post = lambda **d: client.post("/groups/bulk", data=d, headers=GOOD)
    assert post(group_id=g, action="assign").status_code == 400  # nothing selected
    assert post(group_id=g, action="nuke", ids=[ids[0]]).status_code == 400
    assert post(group_id="", action="assign", ids=[ids[0]]).status_code == 400
    assert post(group_id=999, action="assign", ids=[ids[0]]).status_code == 404
    assert post(group_id=g, action="assign", ids=[12345]).status_code == 400
    assert group_ids(db_path, "phd") == []


def test_bad_group_param_ignored(env):
    client, _, _ = env
    r = client.get("/items", params={"group": "abc"})
    assert r.status_code == 200 and "Polymer gamma" in r.text


def test_csrf_enforced(env):
    client, db_path, ids = env
    for path, data in (
        ("/groups/create", {"name": "x"}),
        ("/groups/rename", {"group_id": 1, "name": "x"}),
        ("/groups/delete", {"group_id": 1}),
        ("/groups/bulk", {"group_id": 1, "action": "assign", "ids": [ids[0]]}),
    ):
        assert client.post(path, data=data).status_code == 403
        evil = client.post(path, data=data, headers={"Origin": "http://evil.example"})
        assert evil.status_code == 403
    conn = db.connect(db_path)
    assert db.list_groups(conn) == []
    conn.close()


def test_escaping(env):
    client, db_path, ids = env
    make_group(client, "<script>alert(1)</script>")
    page = client.get("/groups").text
    assert "<script>alert(1)" not in page and "&lt;script&gt;" in page
    assert "<script>alert(1)" not in client.get("/").text
    g = gid(db_path, "<script>alert(1)</script>")
    conn = db.connect(db_path)
    with conn:
        conn.execute("UPDATE items SET title = ? WHERE id = ?", ("<b>x</b>", ids[0]))
        db.assign_to_group(conn, g, [ids[0]])
    conn.close()
    rows = client.get("/items", params={"group": g}).text
    assert "<b>x</b>" not in rows and "&lt;b&gt;x&lt;/b&gt;" in rows


def test_delete_of_an_unknown_group_is_a_404_not_a_success(env):
    client, db_path, ids = env
    r = client.post("/groups/delete", data={"group_id": 999}, headers=GOOD)
    assert r.status_code == 404 and "Group deleted" not in r.text


def test_bulk_messages_count_what_really_changed(env):
    client, db_path, ids = env
    make_group(client, "phd")
    g = gid(db_path, "phd")
    post = lambda **d: client.post("/groups/bulk", data=d, headers=GOOD)
    assert "Added 1 item(s)." in post(group_id=g, action="assign", ids=[ids[0]]).text
    again = post(group_id=g, action="assign", ids=[ids[0], ids[1]]).text
    assert "Added 1 item(s)." in again and "1 already in the group" in again
    gone = post(group_id=g, action="unassign", ids=[ids[0], ids[2]]).text
    assert "Removed 1 item(s)." in gone and "1 not in the group" in gone


@pytest.mark.parametrize("name", ["a\x00b", "x" * 201])
def test_group_names_with_control_characters_or_too_long_are_refused(env, name):
    client, db_path, ids = env
    r = client.post("/groups/create", data={"name": name}, headers=GOOD)
    assert r.status_code == 400 and group_ids(db_path, name) == []
