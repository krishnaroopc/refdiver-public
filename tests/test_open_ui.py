"""POST /open: opens the item's file via an injected opener, inside the root only."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from refdiver import db
from refdiver.web import create_app

BASE = "http://127.0.0.1:8765"
GOOD = {"Origin": BASE}


class FakeOpener:
    def __init__(self, error: Exception | None = None) -> None:
        self.calls: list[str] = []
        self.error = error

    def __call__(self, path: str) -> None:
        self.calls.append(path)
        if self.error is not None:
            raise self.error


@pytest.fixture
def env(tmp_path: Path):
    root = tmp_path / "root"
    (root / "sub").mkdir(parents=True)
    (tmp_path / "outside.pdf").write_bytes(b"%PDF outside")
    (root / "sub" / "a.pdf").write_bytes(b"%PDF a")
    (root / "sub" / "b.pdf").write_bytes(b"%PDF b")
    db_path = tmp_path / "lib.sqlite"
    conn = db.open_db(db_path)
    with conn:
        ids = {
            "ok": db.insert_item(conn, title="With file"),
            "nofile": db.insert_item(conn, title="No file"),
            "missing": db.insert_item(conn, title="Missing"),
            "dots": db.insert_item(conn, title="Dots"),
            "multi": db.insert_item(conn, title="Multi"),
            "cloud": db.insert_item(conn, title="Cloud"),
        }
        db.insert_file(conn, rel_path="sub/a.pdf", size=6, mtime_ns=1, item_id=ids["ok"])
        db.insert_file(conn, rel_path="sub/gone.pdf", size=6, mtime_ns=1, item_id=ids["missing"])
        db.insert_file(conn, rel_path="sub/b.pdf", size=6, mtime_ns=1, item_id=ids["multi"])
        db.insert_file(conn, rel_path="sub/cloud.pdf", size=6, mtime_ns=1,
                       cloud_only=True, item_id=ids["cloud"])
        # normalize_rel_path refuses "..", but the table does not: simulate a bad row.
        fid = db.insert_file(conn, rel_path="sub/x.pdf", size=6, mtime_ns=1, item_id=ids["dots"])
        conn.execute("UPDATE files SET rel_path = ? WHERE id = ?", ("../outside.pdf", fid))
    conn.close()
    (root / "sub" / "cloud.pdf").write_bytes(b"%PDF placeholder")
    return db_path, root, ids


def make(env, root_arg="root", opener=None):
    db_path, root, ids = env
    opener = opener if opener is not None else FakeOpener()
    app = create_app(db_path, root if root_arg == "root" else None, file_opener=opener)
    return TestClient(app, base_url=BASE), opener, ids


def snapshot(db_path: Path) -> list:
    conn = db.connect(db_path)
    try:
        return [
            [tuple(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY 1")]
            for t in ("items", "files")
        ]
    finally:
        conn.close()


def post(client: TestClient, item_id, **kw):
    return client.post("/open", data={"item_id": item_id}, headers=kw.pop("headers", GOOD))


def test_opens_the_right_path(env):
    client, opener, ids = make(env)
    r = post(client, ids["ok"])
    assert r.status_code == 200 and "a.pdf" in r.text
    assert opener.calls == [str((env[1] / "sub" / "a.pdf").resolve())]


def test_cloud_only_file_is_opened_too(env):
    client, opener, ids = make(env)
    assert post(client, ids["cloud"]).status_code == 200
    assert opener.calls == [str((env[1] / "sub" / "cloud.pdf").resolve())]


def test_several_files_open_the_first_and_say_so(env):
    db_path, root, ids = env
    conn = db.open_db(db_path)
    with conn:
        (root / "sub" / "c.pdf").write_bytes(b"%PDF c")
        db.insert_file(conn, rel_path="sub/c.pdf", size=6, mtime_ns=1, item_id=ids["multi"])
    conn.close()
    client, opener, _ = make(env)
    r = post(client, ids["multi"])
    assert r.status_code == 200 and "first of 2 files" in r.text
    assert opener.calls == [str((root / "sub" / "b.pdf").resolve())]


@pytest.mark.parametrize("key", ["nofile", "missing"])
def test_no_file_or_missing_file_gives_a_message(env, key):
    client, opener, ids = make(env)
    r = post(client, ids[key])
    assert r.status_code == 404 and r.text.startswith("<span>")
    assert opener.calls == []


def test_unknown_item_and_bad_id(env):
    client, opener, _ = make(env)
    assert post(client, 99999).status_code == 404
    assert post(client, "abc").status_code == 400
    assert client.post("/open", headers=GOOD).status_code == 400
    assert opener.calls == []


def test_dotdot_in_stored_path_is_refused(env):
    client, opener, ids = make(env)
    r = post(client, ids["dots"])
    assert r.status_code == 403 and "not valid" in r.text
    assert opener.calls == []


def test_symlink_escaping_the_root_is_refused(env):
    db_path, root, ids = env
    link = root / "sub" / "link.pdf"
    try:
        link.symlink_to(root.parent / "outside.pdf")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks need privileges on this machine")
    conn = db.open_db(db_path)
    with conn:
        db.insert_file(conn, rel_path="sub/link.pdf", size=1, mtime_ns=1,
                       item_id=ids["nofile"])
    conn.close()
    client, opener, _ = make(env)
    r = post(client, ids["nofile"])
    assert r.status_code == 403 and "outside" in r.text
    assert opener.calls == []


@pytest.mark.skipif(os.name != "nt", reason="directory junctions are Windows only")
def test_junction_escaping_the_root_is_refused(env, tmp_path):
    import subprocess

    db_path, root, ids = env
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "secret.pdf").write_bytes(b"%PDF secret")
    made = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(root / "jn"), str(elsewhere)],
        capture_output=True, check=False,
    )
    if made.returncode != 0:
        pytest.skip("could not create a junction")
    conn = db.open_db(db_path)
    with conn:
        db.insert_file(conn, rel_path="jn/secret.pdf", size=1, mtime_ns=1,
                       item_id=ids["nofile"])
    conn.close()
    client, opener, _ = make(env)
    r = post(client, ids["nofile"])
    assert r.status_code == 403 and "outside" in r.text
    assert opener.calls == []
    os.rmdir(root / "jn")  # remove the junction itself, not its target


def test_no_onedrive_root_is_503(env):
    client, opener, ids = make(env, root_arg=None)
    r = post(client, ids["ok"])
    assert r.status_code == 503 and r.text.startswith("<span>")
    assert opener.calls == []


@pytest.mark.parametrize("headers", [
    {"Origin": "http://evil.example"},
    {},
])
def test_bad_origin_is_403(env, headers):
    client, opener, ids = make(env)
    assert post(client, ids["ok"], headers=headers).status_code == 403
    assert opener.calls == []


def test_opener_failure_is_a_message_not_a_500(env):
    client, opener, ids = make(env, opener=FakeOpener(OSError("no <b>handler</b>")))
    r = post(client, ids["ok"])
    assert r.status_code == 502 and "Could not open" in r.text
    assert "<b>" not in r.text and "&lt;b&gt;" in r.text  # output is escaped
    assert len(opener.calls) == 1


def test_opening_changes_no_db_row(env):
    before = snapshot(env[0])
    client, _, ids = make(env)
    for key in ("ok", "cloud", "missing", "nofile", "dots"):
        post(client, ids[key])
    assert snapshot(env[0]) == before


def test_message_escapes_stored_path(env):
    db_path, root, ids = env
    conn = db.open_db(db_path)
    with conn:
        conn.execute("UPDATE files SET rel_path = ? WHERE item_id = ?",
                     ("sub/<script>x</script>.pdf", ids["missing"]))
    conn.close()
    client, _, _ = make(env)
    r = post(client, ids["missing"])
    assert "<script>" not in r.text and "&lt;script&gt;" in r.text


@pytest.mark.parametrize("name", [
    "evil.exe", "evil.bat", "x.lnk", "x.url", "x.pdf.exe", "x.pdf.lnk", "evil.exe.", "noext",
])
def test_non_pdf_stored_path_is_refused(env, name):
    """os.startfile runs an .exe/.bat/.lnk, so only .pdf files are opened."""
    db_path, root, ids = env
    (root / "sub" / name.rstrip(".")).write_bytes(b"MZ")
    conn = db.open_db(db_path)
    with conn:
        conn.execute("UPDATE files SET rel_path = ? WHERE item_id = ?", (f"sub/{name}", ids["missing"]))
    conn.close()
    client, opener, _ = make(env)
    r = post(client, ids["missing"])
    assert r.status_code == 403 and "Only PDF files" in r.text
    assert opener.calls == []


def test_pdf_suffix_in_any_case_and_trailing_dot_still_opens(env):
    db_path, root, ids = env
    (root / "sub" / "UP.PDF").write_bytes(b"%PDF")
    conn = db.open_db(db_path)
    with conn:
        conn.execute("UPDATE files SET rel_path = 'sub/UP.PDF' WHERE item_id = ?", (ids["missing"],))
    conn.close()
    client, opener, _ = make(env)
    assert post(client, ids["missing"]).status_code == 200
    assert opener.calls == [str((root / "sub" / "UP.PDF").resolve())]


@pytest.mark.skipif(os.name != "nt", reason="directory junctions are Windows only")
def test_junction_inside_the_root_to_an_executable_is_refused(env, tmp_path):
    """A .pdf-free target reached through a link is judged by the resolved file."""
    import subprocess

    db_path, root, ids = env
    (root / "sub" / "run.bat").write_bytes(b"@echo off")
    made = subprocess.run(["cmd", "/c", "mklink", "/J", str(root / "jin"), str(root / "sub")],
                          capture_output=True, check=False)
    if made.returncode != 0:
        pytest.skip("could not create a junction")
    try:
        conn = db.open_db(db_path)
        with conn:
            db.insert_file(conn, rel_path="jin/run.bat", size=1, mtime_ns=1, item_id=ids["nofile"])
        conn.close()
        client, opener, _ = make(env)
        assert post(client, ids["nofile"]).status_code == 403
        assert opener.calls == []
    finally:
        os.rmdir(root / "jin")


@pytest.mark.skipif(os.name != "nt", reason="directory junctions are Windows only")
def test_containment_is_checked_on_the_resolved_path(env, tmp_path, monkeypatch):
    """Kills the mutation 'drop the root check': a junction to a PDF outside the root."""
    import subprocess

    db_path, root, ids = env
    made = subprocess.run(["cmd", "/c", "mklink", "/J", str(root / "out"), str(tmp_path)],
                          capture_output=True, check=False)
    if made.returncode != 0:
        pytest.skip("could not create a junction")
    try:
        conn = db.open_db(db_path)
        with conn:
            db.insert_file(conn, rel_path="out/outside.pdf", size=1, mtime_ns=1, item_id=ids["nofile"])
        conn.close()
        client, opener, _ = make(env)
        r = post(client, ids["nofile"])
        assert r.status_code == 403 and "outside" in r.text
        assert opener.calls == []
    finally:
        os.rmdir(root / "out")


def test_containment_check_does_not_rely_on_links(env, monkeypatch):
    """The root check itself (no junction needed): a path that leaves the root is refused
    even if ``from_rel_path`` let it through."""
    from refdiver import open_ui

    db_path, root, ids = env
    outside = root.parent / "outside.pdf"
    monkeypatch.setattr(open_ui.db, "from_rel_path", lambda rel, r: outside)
    client, opener, _ = make(env)
    r = post(client, ids["ok"])
    assert r.status_code == 403 and "outside" in r.text
    assert opener.calls == []


@pytest.mark.parametrize("value", ["99999999999999999999999", "0", "-1"])
def test_out_of_range_item_id_is_a_400_not_a_500(env, value):
    client, opener, _ = make(env)
    r = post(client, value)
    assert r.status_code == 400 and r.text.startswith("<span>")
    assert opener.calls == []


def test_default_opener_is_os_startfile(env, monkeypatch):
    called: list[str] = []
    monkeypatch.setattr(os, "startfile", called.append, raising=False)
    db_path, root, ids = env
    client = TestClient(create_app(db_path, root), base_url=BASE)
    assert post(client, ids["ok"]).status_code == 200
    assert called == [str((root / "sub" / "a.pdf").resolve())]


# ---- POST /open-folder ----

def make_folder(env, root_arg="root", folder_opener=None):
    db_path, root, ids = env
    file_op, folder_op = FakeOpener(), folder_opener if folder_opener is not None else FakeOpener()
    app = create_app(db_path, root if root_arg == "root" else None,
                     file_opener=file_op, folder_opener=folder_op)
    return TestClient(app, base_url=BASE), file_op, folder_op, ids


def post_folder(client: TestClient, item_id, headers=GOOD):
    return client.post("/open-folder", data={"item_id": item_id}, headers=headers)


def set_rel(db_path, item_id, rel):
    conn = db.open_db(db_path)
    with conn:
        conn.execute("UPDATE files SET rel_path = ? WHERE item_id = ?", (rel, item_id))
    conn.close()


def test_folder_route_opens_the_parent_directory(env):
    client, file_op, folder_op, ids = make_folder(env)
    r = post_folder(client, ids["ok"])
    assert r.status_code == 200 and r.text.startswith("<span>") and "sub" in r.text
    assert folder_op.calls == [str((env[1] / "sub").resolve())]
    assert file_op.calls == []  # the file opener is not used


def test_folder_route_cloud_only_file_and_missing_file_still_open_the_folder(env):
    client, _, folder_op, ids = make_folder(env)
    assert post_folder(client, ids["cloud"]).status_code == 200  # the file is never touched
    assert post_folder(client, ids["missing"]).status_code == 200  # sub/gone.pdf does not exist
    assert folder_op.calls == [str((env[1] / "sub").resolve())] * 2


def test_folder_route_library_root_item_opens_the_root(env):
    db_path, root, ids = env
    set_rel(db_path, ids["ok"], "top.pdf")
    client, _, folder_op, _ = make_folder(env)
    r = post_folder(client, ids["ok"])
    assert r.status_code == 200 and "(root)" in r.text
    assert folder_op.calls == [str(root.resolve())]


def test_folder_route_several_files_uses_the_first(env):
    db_path, root, ids = env
    (root / "other").mkdir()
    conn = db.open_db(db_path)
    with conn:
        db.insert_file(conn, rel_path="other/z.pdf", size=1, mtime_ns=1, item_id=ids["multi"])
    conn.close()
    client, _, folder_op, _ = make_folder(env)
    r = post_folder(client, ids["multi"])
    assert r.status_code == 200 and "first of 2 files" in r.text
    assert folder_op.calls == [str((root / "sub").resolve())]


def test_folder_route_no_file_is_404(env):
    client, _, folder_op, ids = make_folder(env)
    r = post_folder(client, ids["nofile"])
    assert r.status_code == 404 and r.text.startswith("<span>")
    assert post_folder(client, 99999).status_code == 404
    assert folder_op.calls == []


def test_folder_route_missing_folder_is_404(env):
    db_path, root, ids = env
    set_rel(db_path, ids["ok"], "nowhere/a.pdf")
    client, _, folder_op, _ = make_folder(env)
    r = post_folder(client, ids["ok"])
    assert r.status_code == 404 and "Folder not found" in r.text
    assert folder_op.calls == []


@pytest.mark.parametrize("rel", ["../outside2.pdf", "sub/../../outside.pdf", "../../x/y.pdf"])
def test_folder_route_dotdot_escape_is_refused(env, rel):
    db_path, root, ids = env
    set_rel(db_path, ids["ok"], rel)
    client, _, folder_op, _ = make_folder(env)
    assert post_folder(client, ids["ok"]).status_code == 403
    assert folder_op.calls == []


def test_folder_containment_does_not_rely_on_links(env, monkeypatch):
    from refdiver import open_ui

    db_path, root, ids = env
    monkeypatch.setattr(open_ui.db, "from_rel_path", lambda rel, r: root.parent / "outside.pdf")
    client, _, folder_op, _ = make_folder(env)
    r = post_folder(client, ids["ok"])
    assert r.status_code == 403 and "outside" in r.text
    assert folder_op.calls == []


@pytest.mark.skipif(os.name != "nt", reason="directory junctions are Windows only")
def test_folder_route_junction_outside_the_root_is_refused(env, tmp_path):
    import subprocess

    db_path, root, ids = env
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    made = subprocess.run(["cmd", "/c", "mklink", "/J", str(root / "jn"), str(elsewhere)],
                          capture_output=True, check=False)
    if made.returncode != 0:
        pytest.skip("could not create a junction")
    try:
        set_rel(db_path, ids["ok"], "jn/secret.pdf")
        client, _, folder_op, _ = make_folder(env)
        r = post_folder(client, ids["ok"])
        assert r.status_code == 403 and "outside" in r.text
        assert folder_op.calls == []
    finally:
        os.rmdir(root / "jn")  # the junction itself, not its target


def test_folder_route_parent_that_is_a_file_is_refused(env):
    db_path, root, ids = env
    set_rel(db_path, ids["ok"], "sub/a.pdf/inner.pdf")  # sub/a.pdf is a regular file
    client, _, folder_op, _ = make_folder(env)
    r = post_folder(client, ids["ok"])
    assert r.status_code in (403, 404) and r.text.startswith("<span>")
    assert folder_op.calls == []


def test_folder_route_no_onedrive_root_is_503(env):
    client, _, folder_op, ids = make_folder(env, root_arg=None)
    r = post_folder(client, ids["ok"])
    assert r.status_code == 503 and r.text.startswith("<span>")
    assert folder_op.calls == []


@pytest.mark.parametrize("headers", [{"Origin": "http://evil.example"}, {}])
def test_folder_route_bad_origin_is_403(env, headers):
    client, _, folder_op, ids = make_folder(env)
    assert post_folder(client, ids["ok"], headers=headers).status_code == 403
    assert folder_op.calls == []


def test_folder_route_opener_failure_is_a_message(env):
    client, _, folder_op, ids = make_folder(env, folder_opener=FakeOpener(OSError("no <b>shell</b>")))
    r = post_folder(client, ids["ok"])
    assert r.status_code == 502 and "Could not open folder" in r.text
    assert "<b>" not in r.text and "&lt;b&gt;" in r.text
    assert len(folder_op.calls) == 1


@pytest.mark.parametrize("value", ["99999999999999999999999", "0", "-1", "abc", ""])
def test_folder_route_bad_ids_are_400(env, value):
    client, _, folder_op, _ = make_folder(env)
    r = post_folder(client, value)
    assert r.status_code == 400 and r.text.startswith("<span>")
    assert client.post("/open-folder", headers=GOOD).status_code == 400
    assert folder_op.calls == []


def test_folder_route_escapes_html_in_folder_names(env):
    db_path, root, ids = env
    (root / "x&amp;y").mkdir()  # '&' is legal in Windows names; '<' and '>' are not
    set_rel(db_path, ids["ok"], "x&amp;y/a.pdf")
    client, _, folder_op, _ = make_folder(env)
    r = post_folder(client, ids["ok"])
    assert r.status_code == 200 and "x&amp;amp;y" in r.text and "x&amp;y" not in r.text.replace("&amp;amp;", "")
    set_rel(db_path, ids["ok"], "<u>gone/a.pdf")  # never created on disk: the 404 message
    r = post_folder(client, ids["ok"])
    assert r.status_code == 404 and "<u>" not in r.text and "&lt;u&gt;gone" in r.text


def test_folder_route_changes_no_db_row(env):
    before = snapshot(env[0])
    client, _, _, ids = make_folder(env)
    for key in ("ok", "cloud", "missing", "nofile", "dots"):
        post_folder(client, ids[key])
    assert snapshot(env[0]) == before


def test_default_folder_opener_is_os_startfile(env, monkeypatch):
    called: list[str] = []
    monkeypatch.setattr(os, "startfile", called.append, raising=False)
    db_path, root, ids = env
    client = TestClient(create_app(db_path, root), base_url=BASE)
    assert post_folder(client, ids["ok"]).status_code == 200
    assert called == [str((root / "sub").resolve())]
