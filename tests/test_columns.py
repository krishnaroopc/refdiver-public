"""Column controls (data-col markup, Columns menu, static/table.js). Static checks only; temp DBs."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from jinja2 import Environment, FileSystemLoader

from refdiver import db, web
from refdiver.web import create_app

KEYS = ["select", "title", "authors", "year", "journal", "folder", "doi", "status"]
TDIR = Path(web.__file__).parent / "templates"
TABLE_JS = Path(web.__file__).parent / "static" / "table.js"


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    path = tmp_path / "c.sqlite"
    conn = db.open_db(path)
    with conn:
        db.insert_item(conn, title="One", year=2020, journal="J", doi="10.1/abc",
                       status="matched", authors=[("Smith", "Jane")])
        db.insert_item(conn, title="<b>Two</b>", authors=[])
    conn.close()
    return TestClient(create_app(path), base_url="http://127.0.0.1:8765")


def _cell_keys(html: str, tag: str) -> list[str]:
    return re.findall(rf"<{tag}\b[^>]*?\sdata-col=\"([a-z]+)\"", html)


def test_every_th_and_td_has_data_col_with_same_keys(client) -> None:
    html = client.get("/").text
    head = html.split("<thead>")[1].split("</thead>")[0]
    assert _cell_keys(head, "th") == KEYS
    assert head.count("<th") == len(KEYS)
    body = client.get("/items").text
    assert body.count("<td") == 2 * len(KEYS)
    for tr in re.findall(r"<tr id=\"row-\d+\".*?</tr>", body, re.S):
        assert _cell_keys(tr, "td") == KEYS
    assert re.findall(r'<col data-col="([a-z]+)"', html) == KEYS


def test_columns_menu_lists_all_but_select_and_reset(client) -> None:
    html = client.get("/").text
    menu = html.split('id="col-menu"')[1].split("</details>")[0]
    assert re.findall(r'data-col-toggle="([a-z]+)"', menu) == KEYS[1:]
    for label in ("Title", "Authors", "Year", "Journal", "Folder", "DOI", "Status"):
        assert f"> {label}</label>" in menu
    assert "data-col-reset" in menu and "Reset columns" in menu
    assert 'data-col-toggle="select"' not in menu
    assert 'id="lib-table"' in html


def test_table_js_served_with_defer_and_inline_sort_script_gone(client) -> None:
    html = client.get("/").text
    assert '<script src="/static/table.js" defer></script>' in html
    assert client.get("/static/table.js").status_code == 200
    assert "htmx:configRequest" not in html and "<script>" not in html
    js = TABLE_JS.read_text(encoding="utf-8")
    assert "htmx:configRequest" in js


def test_empty_and_pager_rows_cover_all_columns(client, monkeypatch) -> None:
    assert f'colspan="{len(KEYS)}"' in client.get("/items", params={"q": "nomatchzzz"}).text
    monkeypatch.setattr(web, "LIST_LIMIT", 1)
    assert f'<tr class="pager"><td colspan="{len(KEYS)}">' in client.get("/items").text


def test_oob_row_keeps_data_col() -> None:
    item = {"id": 5, "title": "T<i>", "author_text": "A", "year": 2001, "journal": "J", "doi": "10.1/x",
            "doi_link": "https://doi.org/10.1/x", "status": "matched", "folder_name": "f", "folder_rel": "a/f"}
    html = Environment(loader=FileSystemLoader(TDIR), autoescape=True).get_template(
        "_row.html").render(item=item, oob=True)
    assert 'hx-swap-oob="true"' in html and 'id="row-5"' in html
    assert _cell_keys(html, "td") == KEYS
    assert "T&lt;i&gt;" in html


def test_table_js_has_no_network_calls() -> None:
    js = TABLE_JS.read_text(encoding="utf-8")
    for bad in ("fetch(", "XMLHttpRequest", "htmx.ajax", "sendBeacon", "WebSocket"):
        assert bad not in js


def test_a_new_press_clears_the_post_drag_click_suppression() -> None:
    """Edge fires no click after a header drag that moved the column, so the
    'eat the next click' flag stayed armed for 400 ms and swallowed the user's next real
    click anywhere (a row, a checkbox, the Columns button). A new pointer press must clear
    it, in the capture phase so it runs before anything else sees the press. Browser-checked;
    this guards the code."""
    js = TABLE_JS.read_text(encoding="utf-8")
    assert re.search(r'document\.addEventListener\("pointerdown",\s*function \(\) \{\s*suppress = false;\s*\},\s*true\)', js)


def test_table_js_storage_only_in_try_wrapped_helpers() -> None:
    js = TABLE_JS.read_text(encoding="utf-8")
    assert "function storageRead()" in js and "function storageWrite(" in js
    hits = [m.start() for m in re.finditer("localStorage", js)]
    assert hits
    for pos in hits:
        before = js[:pos]
        fn = max(before.rfind("function storageRead"), before.rfind("function storageWrite"))
        assert fn >= 0 and "try {" in before[fn:] and "catch" in js[pos:pos + 400]
        # no other function starts between the helper header and the access
        assert "function " not in before[fn + 10:pos]
    assert js.count("function storage") == 2  # nothing else reads/writes storage
