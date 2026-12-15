import json

from refdiver import db, textexport


def _make(tmp_path):
    conn = db.open_db(tmp_path / "t.sqlite")
    conn.execute(
        "INSERT INTO items(id, title, year, doi, article_number) "
        "VALUES (1,'A',2020,'10.1/a','e12')"
    )
    conn.execute("INSERT INTO items(id, title) VALUES (2,'B')")
    conn.execute("INSERT INTO authors(id, family, given) VALUES (1,'Doe','J'),(2,'Roe','R')")
    conn.execute("INSERT INTO item_authors VALUES (1,2,1),(1,1,0)")
    conn.execute(
        "INSERT INTO files(item_id, rel_path, original_filename, size, mtime_ns) "
        "VALUES (1,'Papers/a.pdf','a.pdf',5,1)"
    )
    conn.execute("INSERT INTO user_groups(id, name, name_key) VALUES (1,'Mag','mag')")
    conn.execute("INSERT INTO item_groups VALUES (1,1)")
    conn.commit()
    return conn


def _snap(d):
    return {p.name: p.read_bytes() for p in sorted(d.iterdir())}


def test_deterministic(tmp_path):
    conn = _make(tmp_path)
    out = tmp_path / "out"
    textexport.export_db(conn, out)
    first = _snap(out)
    textexport.export_db(conn, out)
    assert _snap(out) == first
    assert all(b.endswith(b"\n") and b"\r" not in b for b in first.values())


def test_content_groups_authors_no_abs_paths(tmp_path):
    conn = _make(tmp_path)
    out = tmp_path / "out"
    textexport.export_db(conn, out)
    doc = json.loads((out / "item-000001.json").read_text(encoding="utf-8"))
    assert doc["groups"] == ["Mag"]
    assert [a["family"] for a in doc["authors"]] == ["Doe", "Roe"]
    assert doc["article_number"] == "e12"
    assert doc["files"][0]["rel_path"] == "Papers/a.pdf"
    assert json.loads((out / "groups.json").read_text())["groups"] == ["Mag"]
    blob = b"".join(_snap(out).values()).decode()
    assert str(tmp_path) not in blob and "created_at" not in blob
    assert not list(out.glob("*.pdf")) and not list(out.glob("*.sqlite"))


def test_stale_removed_only_in_export_dir(tmp_path):
    conn = _make(tmp_path)
    out = tmp_path / "out"
    textexport.export_db(conn, out)
    outside = tmp_path / "item-000002.json"
    outside.write_text("keep")
    (out / "notes.txt").write_text("keep")
    conn.execute("DELETE FROM items WHERE id = 2")
    conn.commit()
    _, removed = textexport.export_db(conn, out)
    assert removed == 1
    assert not (out / "item-000002.json").exists()
    assert (out / "notes.txt").exists() and outside.exists()
    assert (out / "item-000001.json").exists()
