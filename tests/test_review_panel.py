"""The needs-review page carries the shared details panel (static/panel.js), like the library page."""

from __future__ import annotations

import contextlib
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from refdiver import db
from refdiver.web import create_app

BASE = "http://127.0.0.1:8765"
GOOD = {"Origin": BASE}
HOSTILE = "<script>alert(1)</script>"
META = {"title": "Looked up <b>title</b>", "authors": [{"family": "Roe", "given": "Rae"}], "year": 2020,
        "journal": "J. Test", "volume": None, "issue": None, "pages": None, "doi": "10.1234/looked",
        "abstract": None, "url": None, "type": "journal-article"}


class FakeLookup:
    def lookup_doi(self, doi: str):
        return META if doi == "10.1234/looked" else None


@pytest.fixture
def env(tmp_path: Path):
    db_path = tmp_path / "lib.sqlite"
    conn = db.open_db(db_path)
    with conn:
        folder = db.get_or_create_folder(conn, "Papers")
        a = db.insert_item(conn, title="Needs a look", status="needs_review", suggested_doi="10.5/sugg",
                           authors=[("Smith", "Jane")])
        db.insert_file(conn, rel_path="Papers/a.pdf", size=1, mtime_ns=1, item_id=a, folder_id=folder)
        b = db.insert_item(conn, title=HOSTILE, status="needs_review", authors=[("<i>Evil</i>", "")])
        db.insert_file(conn, rel_path="Papers/<b>b</b>.pdf", size=1, mtime_ns=1, item_id=b, folder_id=folder)
        c = db.insert_item(conn, title="Already fine", status="matched", doi="10.1234/looked")
        db.insert_file(conn, rel_path="Papers/c.pdf", size=1, mtime_ns=1, item_id=c, folder_id=folder)
    conn.close()
    app = create_app(db_path, tmp_path, mailto="me@example.com",
                     lookup_factory=lambda conn: contextlib.nullcontext(FakeLookup()))
    client = TestClient(app, base_url=BASE)
    return client, {"a": a, "b": b, "c": c}


def test_review_page_has_panel_open_msg_and_shared_assets(env) -> None:
    client, ids = env
    page = client.get("/review").text
    assert page.count('<aside id="panel"') == 1 and page.count('id="open-msg"') == 1
    assert '<tbody id="rows" data-panel-url="/items/{id}/panel" data-open-url="/open">' in page
    assert page.count('<script src="/static/panel.js" defer></script>') == 1
    assert page.count('<script src="/static/htmx.min.js"></script>') == 1
    assert '<link rel="stylesheet" href="/static/app.css">' in page
    assert '<div id="layout">' in page and '<div id="table-pane">' in page
    assert page.index('id="table-pane"') < page.index('<table') < page.index('<aside id="panel"')
    assert page.index('<aside id="panel"') > page.index("</table>")
    assert "review-refresh-note" in page and "Reload the page" in page


def test_panel_js_is_the_shared_file_not_inlined(env) -> None:
    client, _ = env
    page = client.get("/review").text
    for marker in ("htmx:beforeSwap", "addEventListener", "confirmDiscard", "dblclick", "setTimeout"):
        assert marker not in page, marker
    assert client.get("/static/panel.js").status_code == 200
    assert len(re.findall(r"<script\b", page)) == 3  # htmx + panel.js + fontsize.js, nothing inline


def test_rows_carry_item_id_but_not_the_preview_row(env) -> None:
    client, ids = env
    page = client.get("/review").text
    assert page.count("data-item-id=") == 2
    assert f'<tr data-item-id="{ids["a"]}"' in page and f'<tr data-item-id="{ids["b"]}"' in page
    assert f'data-item-id="{ids["c"]}"' not in page
    # No library row id: the library's out-of-band row would replace review markup.
    assert 'id="row-' not in page


def test_preview_row_has_no_item_id_and_its_controls_are_excluded(env) -> None:
    client, ids = env
    r = client.post(f"/review/{ids['a']}/lookup", data={"query": "10.1234/looked"}, headers=GOOD)
    assert r.status_code == 200 and 'class="preview"' in r.text
    assert r.text.count("data-item-id=") == 2  # the two item rows only
    row_after_item = r.text.split(f'<tr data-item-id="{ids["a"]}"')[1].split("</tr>")[1]
    assert "colspan" in row_after_item and "Looked up &lt;b&gt;title&lt;/b&gt;" in row_after_item
    assert "data-item-id" not in row_after_item
    assert '<a data-no-panel href="https://doi.org/10.1234/looked"' in r.text
    assert f'<form data-no-panel method="post" action="/review/{ids["a"]}/confirm">' in r.text
    assert '<button type="submit" data-no-panel>Use this (mark matched)</button>' in r.text


def test_duplicate_doi_checkbox_is_excluded(env) -> None:
    client, ids = env  # item c (matched) already owns 10.1234/looked
    r = client.post(f"/review/{ids['a']}/lookup", data={"query": "10.1234/looked"}, headers=GOOD)
    assert f"Item #{ids['c']} already has this DOI" in r.text
    assert '<label data-no-panel><input type="checkbox" data-no-panel name="dup_ok" value="yes">' in r.text


def test_exclusion_hooks_on_links_forms_buttons_inputs(env) -> None:
    client, ids = env
    page = client.get("/review").text
    assert re.search(r'<a data-no-panel href="https://doi.org/10.5/sugg"', page)
    assert f'<form class="inline" data-no-panel method="post" action="/review/{ids["a"]}/accept">' in page
    assert '<button type="submit" data-no-panel>Accept</button>' in page
    assert f'<form data-no-panel method="post" action="/review/{ids["a"]}/lookup">' in page
    assert '<input type="text" data-no-panel name="query"' in page
    assert '<button type="submit" data-no-panel>Look up</button>' in page
    for tag in re.findall(r"<(?:a|form|button|input)[^>]*>", page.split("<tbody")[1]):
        assert "data-no-panel" in tag, tag


def test_escaping_of_title_author_and_file_names(env) -> None:
    client, ids = env
    page = client.get("/review").text
    assert HOSTILE not in page and "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert "<i>Evil</i>" not in page and "&lt;i&gt;Evil&lt;/i&gt;" in page
    assert "<b>b</b>.pdf" not in page and "&lt;b&gt;b&lt;/b&gt;.pdf" in page


def test_panel_route_works_for_a_needs_review_item(env) -> None:
    client, ids = env
    r = client.get(f"/items/{ids['a']}/panel")
    assert r.status_code == 200 and "<html" not in r.text
    assert "10.5/sugg" in r.text and "Needs a look" in r.text and "needs_review" in r.text
    r = client.get(f"/items/{ids['b']}/panel")
    assert r.status_code == 200 and HOSTILE not in r.text


def test_panel_edit_and_refetch_routes_work_from_review_context(env) -> None:
    client, ids = env
    r = client.post(f"/items/{ids['a']}/edit", data={"title": "Edited title", "authors": "Smith, Jane"},
                    headers=GOOD)
    assert r.status_code == 200 and "Edited title" in r.text
    # The out-of-band library row is in the response; the review page has no #row-N for it (see review.html).
    assert 'id="row-' in r.text
    page = client.get("/review").text
    assert "Edited title" in page and f'data-item-id="{ids["a"]}"' in page  # still listed until it is matched


def test_open_route_takes_the_item_id_the_row_carries(env) -> None:
    client, ids = env
    page = client.get("/review").text
    assert f'data-item-id="{ids["a"]}"' in page
    r = client.post("/open", data={"item_id": str(ids["a"])}, headers=GOOD)
    assert r.status_code in (200, 403, 404, 502)  # route answers; the real opener is never started here


def test_doi_links_on_the_review_page_open_in_a_new_window(env) -> None:
    """Desktop app: target=_blank is what sends a link to the external browser (not the app window)."""
    client, ids = env
    r = client.post(f"/review/{ids['a']}/lookup", data={"query": "10.1234/looked"}, headers=GOOD)
    links = re.findall(r'<a data-no-panel href="https://doi\.org/[^"]*"[^>]*>', r.text)
    assert links and all('target="_blank"' in a and "noopener" in a for a in links)
