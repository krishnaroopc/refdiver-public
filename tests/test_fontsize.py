from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from refdiver import db, web
from refdiver.web import create_app

STATIC = Path(web.__file__).parent / "static"
JS = STATIC / "fontsize.js"
CSS = STATIC / "app.css"
PAGES = ["/", "/review", "/rename", "/duplicates", "/groups"]


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    path = tmp_path / "f.sqlite"
    conn = db.open_db(path)
    conn.close()
    return TestClient(create_app(path), base_url="http://127.0.0.1:8765")


@pytest.mark.parametrize("page", PAGES)
def test_page_loads_fontsize_once_in_head_without_defer(client, page) -> None:
    html = client.get(page).text
    assert html.count("/static/fontsize.js") == 1
    head = html.split("</head>")[0]
    tags = re.findall(r"<script[^>]*fontsize\.js[^>]*>", head)
    assert len(tags) == 1
    assert "defer" not in tags[0] and "async" not in tags[0]


def test_fontsize_js_served(client) -> None:
    assert client.get("/static/fontsize.js").status_code == 200


def test_constants() -> None:
    js = JS.read_text(encoding="utf-8")
    assert "STEP = 5" in js and "MIN = 40" in js and "MAX = 150" in js and "DEFAULT = 90" in js
    assert "refdiver.fontpct" in js


def test_no_network_calls() -> None:
    js = JS.read_text(encoding="utf-8")
    for word in ("fetch", "XMLHttpRequest", "htmx.ajax"):
        assert word not in js


def test_storage_only_in_try_wrapped_helpers() -> None:
    js = JS.read_text(encoding="utf-8")
    assert "function storageReadPct()" in js and "function storageWritePct(" in js
    hits = [m.start() for m in re.finditer("localStorage", js)]
    assert hits
    for pos in hits:
        before = js[:pos]
        fn = max(before.rfind("function storageReadPct"), before.rfind("function storageWritePct"))
        assert fn >= 0 and "try {" in before[fn:] and "catch" in js[pos:pos + 400]
        assert "function " not in before[fn + 10:pos]
    assert js.count("function storage") == 2


def test_control_markup_has_labelled_buttons() -> None:
    js = JS.read_text(encoding="utf-8")
    assert '"A-"' in js and '"A+"' in js
    assert js.count("setAttribute(\"aria-label\"") >= 2
    assert '"Decrease font size"' in js and '"Increase font size"' in js
    assert "position" not in js


def test_css_default_and_block_light_only() -> None:
    css = CSS.read_text(encoding="utf-8")
    assert re.search(r"html\s*\{\s*font-size:\s*90%\s*;?\s*\}", css)
    assert "#fontsize-strip" in css
    block = css[css.index("#fontsize-strip"):]
    assert "prefers-color-scheme" not in block and "dark" not in block.lower()
    assert "position: fixed" not in block and "position:fixed" not in block
    assert "#fontsize-strip" in block
