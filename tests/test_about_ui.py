"""About page: author, copyright, licence and the bundled third-party notices."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from refdiver import __version__, about_ui
from refdiver.web import create_app

BASE = "http://127.0.0.1:8765"


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    return TestClient(create_app(tmp_path / "lib.sqlite"), base_url=BASE)


def test_about_shows_author_copyright_licence_and_version(client: TestClient):
    r = client.get("/about")
    assert r.status_code == 200
    body = r.text
    assert about_ui.AUTHOR_NAME in body
    assert f'href="mailto:{about_ui.AUTHOR_EMAIL}"' in body
    assert "Copyright &copy; 2026" in body or "Copyright © 2026" in body
    assert "MIT License" in body and "WITHOUT WARRANTY OF ANY KIND" in body
    assert __version__ in body


def test_library_page_links_to_about(client: TestClient):
    assert 'href="/about"' in client.get("/").text


def test_about_text_matches_the_licence_file():
    licence = (Path(__file__).resolve().parents[1] / "LICENSE").read_text(encoding="utf-8")
    assert about_ui.COPYRIGHT.replace("©", "(c)") in licence
    template = (Path(about_ui.PACKAGE_DIR) / "templates" / "about.html").read_text(encoding="utf-8")
    body = licence.split("\n\n", 2)[2].strip()  # everything after the copyright line
    assert body in template


def test_notices_are_served_when_bundled(client: TestClient):
    assert about_ui.notices_path() is not None
    r = client.get("/about/notices")
    assert r.status_code == 200
    assert "pypdfium2" in r.text


def test_notices_404_when_not_bundled(client: TestClient, monkeypatch):
    monkeypatch.setattr(about_ui, "notices_path", lambda: None)
    assert client.get("/about/notices").status_code == 404
    assert "/about/notices" not in client.get("/about").text
