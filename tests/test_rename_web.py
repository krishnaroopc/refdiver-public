"""CSRF protection, rename web routes and the ``rename`` CLI (temp dirs only)."""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.datastructures import Headers

from refdiver import __main__ as cli
from refdiver import db
from refdiver.csrf import origin_allowed
from refdiver.web import ALLOWED_HOSTS, create_app

BASE = "http://127.0.0.1:8765"
GOOD = {"Origin": BASE}


@pytest.fixture
def setup(tmp_path: Path):
    root = tmp_path / "OneDrive"
    (root / "Papers").mkdir(parents=True)
    db_path = tmp_path / "lib.sqlite"
    conn = db.open_db(db_path)
    with conn:
        folder = db.get_or_create_folder(conn, "Papers")
        for name, family, year in (("p1.pdf", "Smith", 2020), ("p2.pdf", "Jones", 2019)):
            path = root / "Papers" / name
            path.write_bytes(b"%PDF " + name.encode())
            item = db.insert_item(conn, title="T", year=year, status="matched",
                                  authors=[(family, "")])
            db.insert_file(conn, rel_path=f"Papers/{name}", size=path.stat().st_size,
                           mtime_ns=path.stat().st_mtime_ns, item_id=item, folder_id=folder)
    conn.close()
    client = TestClient(create_app(db_path, root), base_url=BASE)
    return client, root


def _names(root: Path) -> set[str]:
    return set(os.listdir(root / "Papers"))


def _token(html: str) -> str:
    return re.search(r'name="token" value="([0-9a-f]+)"', html).group(1)


# --- CSRF ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "headers",
    [
        {},  # no Origin, no Referer
        {"Origin": "null"},
        {"Origin": "http://attacker.example"},
        {"Origin": "http://127.0.0.1:9999"},  # other local app
        {"Origin": "http://localhost:8765"},  # other origin than Host
        {"Origin": "https://127.0.0.1:8765"},
        {"Origin": "http://127.0.0.1.evil.com:8765"},
        {"Referer": "http://attacker.example/x"},
        {"Origin": BASE, "Sec-Fetch-Site": "cross-site"},
        {"Origin": BASE, "Sec-Fetch-Site": "same-site"},
    ],
)
def test_post_without_valid_origin_rejected(setup, headers) -> None:
    client, root = setup
    for path, data in (
        ("/rename/preview", {"template": "author_year"}),
        ("/rename/apply", {"template": "author_year", "token": "x", "confirm": "yes"}),
        ("/rename/undo", {"confirm": "yes"}),
        ("/items", {}),  # every unsafe request is checked, even unknown routes
    ):
        resp = client.post(path, data=data, headers=headers)
        assert resp.status_code == 403, (headers, path)
    assert client.delete("/items", headers=headers).status_code == 403
    assert _names(root) == {"p1.pdf", "p2.pdf"}


def test_same_origin_post_allowed(setup) -> None:
    client, _ = setup
    for headers in (GOOD, {"Referer": BASE + "/rename"},
                    {"Origin": BASE, "Sec-Fetch-Site": "same-origin"}):
        resp = client.post("/rename/preview", data={"template": "author_year"}, headers=headers)
        assert resp.status_code == 200, headers
    # Also via localhost when that is the Host in use.
    resp = client.post("/rename/preview", data={"template": "author_year"},
                       headers={"Host": "localhost:8765", "Origin": "http://localhost:8765"})
    assert resp.status_code == 200


def test_get_needs_no_origin(setup) -> None:
    client, _ = setup
    assert client.get("/rename").status_code == 200
    assert client.get("/").status_code == 200


def test_origin_allowed_unit() -> None:
    def ok(**h) -> bool:
        return origin_allowed(Headers(h), ALLOWED_HOSTS)

    assert ok(host="127.0.0.1:8765", origin="http://127.0.0.1:8765")
    assert not ok(origin="http://127.0.0.1:8765")  # no Host
    assert not ok(host="127.0.0.1:8765", origin="http://user@127.0.0.1:8765")
    assert not ok(host="evil.com", origin="http://evil.com")  # not a loopback name
    assert not ok(host="127.0.0.1:8765", origin="http://[::1")  # malformed


# --- rename routes -----------------------------------------------------------------


def test_preview_is_dry_run(setup) -> None:
    client, root = setup
    html = client.post("/rename/preview", data={"template": "author_year"}, headers=GOOD).text
    assert "Papers/Smith_2020.pdf" in html and "Papers/Jones_2019.pdf" in html
    assert 'name="confirm"' in html and _token(html)
    assert _names(root) == {"p1.pdf", "p2.pdf"}


def test_apply_needs_confirm_and_matching_token(setup) -> None:
    client, root = setup
    html = client.post("/rename/preview", data={"template": "author_year"}, headers=GOOD).text
    token = _token(html)
    form = {"template": "author_year", "token": token}

    resp = client.post("/rename/apply", data=form, headers=GOOD)  # no confirm
    assert resp.status_code == 400 and _names(root) == {"p1.pdf", "p2.pdf"}

    resp = client.post("/rename/apply", data={**form, "token": "0" * 32, "confirm": "yes"},
                       headers=GOOD)
    assert resp.status_code == 409 and _names(root) == {"p1.pdf", "p2.pdf"}

    # A different template than the previewed one gives a different plan.
    resp = client.post("/rename/apply",
                       data={**form, "template": "author-year-title", "confirm": "yes"},
                       headers=GOOD)
    assert resp.status_code == 409 and _names(root) == {"p1.pdf", "p2.pdf"}

    # The folder changed after the preview: preview again.
    (root / "Papers" / "Smith_2020.pdf").write_bytes(b"new")
    resp = client.post("/rename/apply", data={**form, "confirm": "yes"}, headers=GOOD)
    assert resp.status_code == 409
    (root / "Papers" / "Smith_2020.pdf").unlink()

    resp = client.post("/rename/apply", data={**form, "confirm": "yes"}, headers=GOOD)
    assert resp.status_code == 200, resp.text
    assert _names(root) == {"Smith_2020.pdf", "Jones_2019.pdf"}
    assert "2 done" in resp.text


def test_undo_route(setup) -> None:
    client, root = setup
    token = _token(client.post("/rename/preview", data={"template": "author_year"},
                               headers=GOOD).text)
    client.post("/rename/apply", data={"template": "author_year", "token": token,
                                       "confirm": "yes"}, headers=GOOD)
    page = client.get("/rename").text
    assert 'action="/rename/undo"' in page
    assert client.post("/rename/undo", data={}, headers=GOOD).status_code == 400
    resp = client.post("/rename/undo", data={"confirm": "yes"}, headers=GOOD)
    assert resp.status_code == 200 and _names(root) == {"p1.pdf", "p2.pdf"}
    resp = client.post("/rename/undo", data={"confirm": "yes"}, headers=GOOD)
    assert resp.status_code == 400 and "Nothing to undo" in resp.text


def test_custom_template_and_errors_escaped(setup) -> None:
    client, root = setup
    resp = client.post("/rename/preview", headers=GOOD,
                       data={"template": "custom", "pattern": "{year} {author}"})
    assert resp.status_code == 200 and "Papers/2020 Smith.pdf" in resp.text
    resp = client.post("/rename/preview", headers=GOOD,
                       data={"template": "custom", "pattern": "<script>{evil}"})
    assert resp.status_code == 400
    assert "<script>" not in resp.text and "&lt;script&gt;" in resp.text
    resp = client.post("/rename/preview", headers=GOOD,
                       data={"template": "author_year", "ids": "1,x"})
    assert resp.status_code == 400
    assert _names(root) == {"p1.pdf", "p2.pdf"}


def test_routes_unavailable_without_root(tmp_path: Path) -> None:
    client = TestClient(create_app(tmp_path / "x.sqlite"), base_url=BASE)
    assert client.get("/rename").status_code == 503
    assert client.post("/rename/preview", data={}, headers=GOOD).status_code == 503


# --- CLI ----------------------------------------------------------------------------


def test_cli_dry_run_apply_undo(setup, tmp_path: Path, capsys) -> None:
    _, root = setup
    cfg = tmp_path / "c.toml"
    cfg.write_text(
        f'onedrive_root = "{root.as_posix()}"\nmailto = "a@b.c"\nwatched_folders = []\n'
        f'db_path = "{(tmp_path / "lib.sqlite").as_posix()}"\n'
    )
    assert cli.main(["rename", "--config", str(cfg)]) == 0
    out = capsys.readouterr().out
    assert "Papers/Smith_2020.pdf" in out and "Dry run" in out
    assert cli.main(["rename", "--dry-run", "--config", str(cfg)]) == 0
    assert _names(root) == {"p1.pdf", "p2.pdf"}

    assert cli.main(["rename", "--apply", "--config", str(cfg)]) == 0
    assert _names(root) == {"Smith_2020.pdf", "Jones_2019.pdf"}
    assert "2 renamed" in capsys.readouterr().out

    assert cli.main(["rename", "--undo", "--config", str(cfg)]) == 0
    assert _names(root) == {"p1.pdf", "p2.pdf"}
    assert cli.main(["rename", "--undo", "--config", str(cfg)]) == 2  # nothing left
    assert cli.main(["rename", "--undo", "1", "--config", str(cfg)]) == 2  # batch 1 undone

    assert cli.main(["rename", "--template", "{nope}", "--config", str(cfg)]) == 2
    with pytest.raises(SystemExit):
        cli.main(["rename", "--apply", "--undo", "--config", str(cfg)])


def test_cli_undo_with_skipped_file_exits_1(setup, tmp_path: Path, capsys) -> None:
    _, root = setup
    cfg = tmp_path / "c.toml"
    cfg.write_text(
        f'onedrive_root = "{root.as_posix()}"\nmailto = "a@b.c"\nwatched_folders = []\n'
        f'db_path = "{(tmp_path / "lib.sqlite").as_posix()}"\n'
    )
    assert cli.main(["rename", "--apply", "--config", str(cfg)]) == 0
    (root / "Papers" / "Smith_2020.pdf").write_bytes(b"edited since the rename")
    capsys.readouterr()

    assert cli.main(["rename", "--undo", "--config", str(cfg)]) == 1
    out = capsys.readouterr().out
    assert "SKIPPED Papers/Smith_2020.pdf" in out and "1 restored" in out
    assert _names(root) == {"Smith_2020.pdf", "p2.pdf"}


def test_bad_id_list_gets_a_plain_message_not_pythons_error(setup) -> None:
    client, _ = setup
    resp = client.post("/rename/preview", data={"template": "author_year", "ids": "1,a"},
                       headers=GOOD)
    assert resp.status_code == 400
    assert "whole numbers" in resp.text and "invalid literal" not in resp.text
    resp = client.post("/rename/undo", data={"batch_id": "x"}, headers=GOOD)
    assert resp.status_code == 400 and "invalid literal" not in resp.text
