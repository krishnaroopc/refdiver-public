"""The optional Crossref contact address: when it is asked for, and how it is saved."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from refdiver import db, review
from refdiver.config import load_config
from refdiver.contact import Contact, as_contact, valid_address
from refdiver.watchcfg import WatchConfigError, set_mailto
from refdiver.web import create_app

BASE = "http://127.0.0.1:8765"
GOOD = {"Origin": BASE, "Sec-Fetch-Site": "same-origin"}
REPO = Path(__file__).resolve().parents[1]


def write_config(folder: Path, extra: str = "", newline: str = "\n") -> Path:
    path = folder / "config.local.toml"
    text = f"# mine\nonedrive_root = '{folder}'  # root\n{extra}watched_folders = []\n[other]\nx = 1\n"
    path.write_bytes(text.replace("\n", newline).encode("utf-8"))
    return path


@pytest.mark.parametrize(("text", "ok"), [
    ("me@example.org", True), ("a@b", True), ("first.last+x@sub.example.org", True),
    ("", False), ("me", False), ("@example.org", False), ("me@", False), ("a@b@c", False),
    ("me @example.org", False), ("o'brien@example.org", False), ('a"b@c', False),
    ("me@example.org)\r\nX: y", False), ("me@example.org\n", False), ("jürgen@example.org", False),
    ("a" * 250 + "@b.org", False),
])
def test_valid_address(text: str, ok: bool) -> None:
    assert valid_address(text) is ok


# -- when it is wanted ------------------------------------------------------------------------


def test_wanted_only_while_anonymous_lookups_are_refused(tmp_path: Path) -> None:
    contact = Contact("", tmp_path / "c.toml")
    assert contact.wanted is False
    contact.anonymous_refused()
    assert contact.wanted is True
    contact.anonymous_worked()
    assert contact.wanted is False
    contact.anonymous_refused()
    contact.dismiss()
    contact.anonymous_refused()
    assert contact.wanted is False  # not again until a restart


def test_never_wanted_with_an_address_or_without_a_config_file() -> None:
    for contact in (Contact("me@example.org", "c.toml"), Contact("")):
        contact.anonymous_refused()
        assert contact.wanted is False


def test_unusable_text_in_the_config_counts_as_no_address() -> None:
    assert Contact("not an address").address == ""
    shared = Contact("me@example.org")
    assert as_contact(shared) is shared and as_contact("me@example.org").address == "me@example.org"


# -- saving -----------------------------------------------------------------------------------


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
@pytest.mark.parametrize(("extra", "after"), [
    ("", None),
    ("mailto = 'old@example.org'  # me\n", "mailto = 'new@example.org'  # me\n"),
    ('mailto = ""\n', 'mailto = "new@example.org"\n'),
])
def test_set_mailto_changes_nothing_else(tmp_path: Path, newline: str, extra: str,
                                         after: str | None) -> None:
    path = write_config(tmp_path, extra, newline)
    before = path.read_bytes().decode("utf-8")
    set_mailto(path, "new@example.org")
    text = path.read_bytes().decode("utf-8")
    if after is None:
        line = f'mailto = "new@example.org"{newline}'
        assert text == before.replace("onedrive_root", line + "onedrive_root", 1)
    else:
        assert text == before.replace(extra.replace("\n", newline), after.replace("\n", newline))
    assert load_config(path).mailto == "new@example.org"
    assert path.with_name(path.name + ".bak").read_bytes().decode("utf-8") == before


def test_failed_save_keeps_file_and_state(tmp_path: Path) -> None:
    path = write_config(tmp_path, 'mailto = """old@example.org"""\n')
    before = path.read_bytes()
    contact = Contact("", path)
    contact.anonymous_refused()
    with pytest.raises(ValueError):
        contact.save("nope")
    with pytest.raises(WatchConfigError):
        contact.save("me@example.org")
    assert path.read_bytes() == before and contact.address == "" and contact.wanted is True


# -- the page --------------------------------------------------------------------------------


@pytest.fixture
def app(tmp_path: Path) -> tuple[TestClient, Contact, Path]:
    path = write_config(tmp_path)
    contact = Contact("", path)
    return (TestClient(create_app(tmp_path / "l.sqlite", tmp_path, contact, config_path=path),
                       base_url=BASE), contact, path)


@pytest.mark.parametrize("url", ["/", "/review", "/watched"])
def test_pages_load_the_notice_but_do_not_show_it(app, url: str) -> None:
    html = app[0].get(url).text
    assert html.count('id="contact"') == 1 and 'hx-trigger="load, every 300s"' in html
    assert "email" not in html.lower()


def test_notice_appears_only_when_needed_and_never_replaces_itself(app) -> None:
    client, contact, _ = app
    idle = client.get("/contact").text
    assert "<form" not in idle and 'hx-trigger="every 300s"' in idle
    contact.anonymous_refused()
    ask = client.get("/contact").text
    assert "<form" in ask and "Not now" in ask and "hx-trigger" not in ask


def test_saving_an_address(app) -> None:
    client, contact, path = app
    contact.anonymous_refused()
    bad = client.post("/contact", data={"address": '"><b>x'}, headers=GOOD)
    assert bad.status_code == 200 and "not a valid email" in bad.text and "<b>x" not in bad.text
    r = client.post("/contact", data={"address": " me@example.org "}, headers=GOOD)
    assert "Saved" in r.text and "me@example.org" not in r.text
    assert load_config(path).mailto == contact.address == "me@example.org"
    assert "<form" not in client.get("/contact").text


def test_dismissing_the_notice(app) -> None:
    client, contact, path = app
    before = path.read_bytes()
    contact.anonymous_refused()
    assert "<form" not in client.post("/contact/dismiss", headers=GOOD).text
    assert "<form" not in client.get("/contact").text and path.read_bytes() == before


def test_foreign_origin_cannot_set_the_address(app) -> None:
    client, _, path = app
    before = path.read_bytes()
    r = client.post("/contact", data={"address": "x@evil.example"},
                    headers={"Origin": "https://evil.example"})
    assert r.status_code == 403 and path.read_bytes() == before


def test_unwritable_config_is_reported_in_the_form(app) -> None:
    client, contact, path = app
    contact.anonymous_refused()
    path.unlink()
    r = client.post("/contact", data={"address": "me@example.org"}, headers=GOOD)
    assert "could not be saved" in r.text and 'value="me@example.org"' in r.text


def test_scans_and_lookups_are_available_without_an_address(tmp_path: Path) -> None:
    path = write_config(tmp_path)
    client = TestClient(create_app(tmp_path / "l.sqlite", tmp_path, "", config_path=path), base_url=BASE)
    assert "No scan has run" in client.get("/watched/scan").text
    assert review.resolve_lookup_factory("") is not None and review.resolve_lookup_factory(None) is None


def test_publisher_pages_never_get_the_address(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, dict[str, object]]] = []

    def fetch(url: str, **kwargs: object) -> object:
        calls.append((url, kwargs))
        raise review.ReviewError("stop")

    monkeypatch.setattr(review, "fetch_page", fetch)
    db_path = tmp_path / "l.sqlite"
    conn = db.open_db(db_path)
    with conn:
        item = db.insert_item(conn, title="T", status="needs_review")
    conn.close()
    client = TestClient(create_app(db_path, tmp_path, "me@example.org"), base_url=BASE)
    client.post(f"/review/{item}/lookup", data={"query": "https://example.org/paper"}, headers=GOOD)
    assert calls == [("https://example.org/paper", {})]


def test_windows_installer_asks_for_no_address() -> None:
    script = (REPO / "packaging" / "installer" / "refdiver.iss").read_text(encoding="utf-8")
    assert "CreateInputQueryPage" not in script and "mailto" not in script.lower()
    assert "watched_folders = []" in script
