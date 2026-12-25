"""Editing in the details panel (hand edits, DOI/URL re-fetch).

Temp databases, a fake Crossref (``lookup_factory``) and a fake page fetcher,
exactly as in ``test_review``; nothing touches the network or the real library.
"""

from __future__ import annotations

import contextlib
import html
import os
import re
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from refdiver import backfill, db, retitle, review, scan, textexport
from refdiver.panel_edit_ui import parse_authors, parse_doi, parse_year, EditError
from refdiver.web import create_app
from tests.test_pipeline_title import FakeCrossref as TitleCrossref
from tests.test_pipeline_title import DOI_T, TITLE, article_page, hit, make_pdf
from tests.test_review import (
    LECUN, LECUN_DOI, PBE, PBE_DOI, FakeFetcher, FakeLookup, meta_page,
)

BASE = "http://127.0.0.1:8765"
GOOD = {"Origin": BASE}
PAGE_URL = "https://pub.example/paper"
DOI_PAGE_URL = "https://pub.example/with-doi"

FIELDS = ("title", "authors", "year", "journal", "volume", "issue", "pages",
          "article_number", "doi", "abstract")


@pytest.fixture
def env(tmp_path: Path):
    db_path = tmp_path / "p.sqlite"
    conn = db.open_db(db_path)
    with conn:
        main = db.insert_item(
            conn, title="Old title", year=2001, journal="Old Journal", volume="1", issue="2",
            pages="3-4", article_number="e5", doi="10.1000/old", abstract="Old abstract.",
            status="matched", authors=[("Smith", "Jane"), ("Doe", "Al")],
        )
        other = db.insert_item(conn, title="Other", doi="10.1000/other", status="matched")
        review_item = db.insert_item(conn, title="Junk", status="needs_review",
                                     suggested_doi="10.2/sugg")
        dup = db.insert_item(conn, title="A copy", status="duplicate", doi="10.1000/copy")
    conn.close()
    lookup = FakeLookup({LECUN_DOI: LECUN, PBE_DOI: PBE})
    fetcher = FakeFetcher({
        PAGE_URL: meta_page(citation_title="Page Only Title", citation_author="Roe, Rae",
                            citation_publication_date="2018", citation_journal_title="J. Pages"),
        DOI_PAGE_URL: meta_page(citation_doi=PBE_DOI),
    })
    app = create_app(
        db_path, tmp_path, mailto="me@example.com",
        lookup_factory=lambda c: contextlib.nullcontext(lookup), page_fetcher=fetcher,
    )
    client = TestClient(app, base_url=BASE)
    ids = {"main": main, "other": other, "review": review_item, "dup": dup}
    return client, ids, db_path, lookup, fetcher


def item_of(db_path: Path, item_id: int) -> dict[str, Any]:
    conn = db.connect(db_path)
    try:
        return db.get_item(conn, item_id)
    finally:
        conn.close()


def message_of(text: str) -> str:
    """The text of ``#panel-msg``, unescaped ('' if there is none)."""
    match = re.search(r'<p class="panel-error" id="panel-msg"[^>]*>(.*?)</p>', text, re.S)
    return html.unescape(match.group(1)) if match else ""


def edit(client, item_id: int, **fields: str):
    return client.post(f"/items/{item_id}/edit", data=fields, headers=GOOD)


# --------------------------------------------------------------------------
# Hand edits
# --------------------------------------------------------------------------

NEW_VALUES = {
    "title": "A new title",
    "authors": "Roe, Rae; Poe, Pat Q.",
    "year": "2019",
    "journal": "New Journal",
    "volume": "77",
    "issue": "8",
    "pages": "100-199",
    "article_number": "e0193972",
    "doi": "https://doi.org/10.5555/NEW.1",
    "abstract": "A new abstract.\nWith two lines.",
}
STORED = {"authors": [{"family": "Roe", "given": "Rae"}, {"family": "Poe", "given": "Pat Q."}],
          "year": 2019, "doi": "10.5555/new.1"}


@pytest.mark.parametrize("name", FIELDS)
def test_each_field_saves_and_shows(env, name: str) -> None:
    client, ids, db_path, *_ = env
    before = item_of(db_path, ids["main"])
    r = edit(client, ids["main"], **{name: NEW_VALUES[name]})
    assert r.status_code == 200 and "<html" not in r.text
    after = item_of(db_path, ids["main"])
    assert after[name] == STORED.get(name, NEW_VALUES[name])
    assert after["edited_fields"] == [name]
    for other in FIELDS:  # nothing else moved
        if other != name:
            assert after[other] == before[other], other
    assert html.unescape(r.text).count(
        NEW_VALUES[name].replace("https://doi.org/", "").lower() if name == "doi" else
        "Roe, Rae; Poe, Pat Q." if name == "authors" else NEW_VALUES[name]) >= 1
    assert "Saved:" in r.text and "Edited by hand" in r.text
    # The GET panel shows it too (header, meta list and the form's value).
    panel = client.get(f"/items/{ids['main']}/panel")
    assert "Edited by hand" in panel.text
    if name == "title":
        assert "<h2>A new title</h2>" in panel.text


def test_saving_all_fields_at_once_and_blank_clears(env) -> None:
    client, ids, db_path, *_ = env
    r = edit(client, ids["main"], **NEW_VALUES)
    assert r.status_code == 200
    item = item_of(db_path, ids["main"])
    assert item["edited_fields"] == sorted(FIELDS)
    assert item["abstract"] == "A new abstract.\nWith two lines."
    r = edit(client, ids["main"], journal="", volume="  ", year="", article_number="")
    assert r.status_code == 200
    item = item_of(db_path, ids["main"])
    assert item["journal"] is None and item["volume"] is None and item["year"] is None
    assert item["article_number"] is None


def test_only_changed_fields_are_recorded_and_no_change_says_so(env) -> None:
    client, ids, db_path, *_ = env
    same = {"title": "Old title", "year": "2001", "authors": "Smith, Jane; Doe, Al",
            "doi": "10.1000/OLD"}
    r = edit(client, ids["main"], **same)
    assert r.status_code == 200 and "No changes to save." in r.text
    assert item_of(db_path, ids["main"])["edited_fields"] == []
    edit(client, ids["main"], title="Changed", journal="Old Journal")
    assert item_of(db_path, ids["main"])["edited_fields"] == ["title"]
    edit(client, ids["main"], year="2002")
    assert item_of(db_path, ids["main"])["edited_fields"] == ["title", "year"]


def browser_form(page_html: str) -> dict[str, str]:
    """The edit form as a browser submits it: textarea text with CRLF line ends,
    text inputs with line breaks removed (HTML value sanitisation)."""
    from html.parser import HTMLParser

    form = page_html[page_html.index('id="panel-edit-form"'):]
    form = form[:form.index("</form>")]

    class P(HTMLParser):
        def __init__(self) -> None:
            super().__init__(convert_charrefs=True)
            self.values: dict[str, str] = {}
            self.area: str | None = None

        def handle_starttag(self, tag, attrs):
            a = dict(attrs)
            if tag == "textarea":
                self.area = a["name"]
                self.values[self.area] = ""
            elif tag == "input" and a.get("type") == "text":
                self.values[a["name"]] = (a.get("value") or "").replace("\r", "").replace("\n", "")

        def handle_endtag(self, tag):
            if tag == "textarea":
                text = self.values[self.area]
                if text.startswith("\n"):  # the parser drops a newline right after <textarea>
                    text = text[1:]
                self.values[self.area] = text.replace("\r\n", "\n").replace("\n", "\r\n")
                self.area = None

        def handle_data(self, data):
            if self.area:
                self.values[self.area] += data

    p = P()
    p.feed(form)
    return p.values


def test_saving_the_untouched_form_records_nothing(env) -> None:
    """Values from PDFs keep odd whitespace and control characters; an
    untouched field must not be rewritten or recorded as edited (it would then
    block Crossref re-matching), and must not block saving another field."""
    client, ids, db_path, *_ = env
    conn = db.connect(db_path)
    with conn:
        db.update_item(conn, ids["review"], title="Embedded  title\nfrom a PDF\x01 ",
                       journal="J.  Odd ", pages=" 3 - 4", abstract=" Para one.\n\n Para two.  ")
        db.set_item_authors(conn, ids["review"], [("Doe  Smith", "J.  A."), ("van der Berg", "")])
    conn.close()
    before = item_of(db_path, ids["review"])
    form = browser_form(client.get(f"/items/{ids['review']}/panel").text)
    assert set(form) == set(FIELDS)
    r = edit(client, ids["review"], **form)
    assert r.status_code == 200 and "No changes to save." in r.text, message_of(r.text)
    after = item_of(db_path, ids["review"])
    assert after["edited_fields"] == [] and after == before
    # Changing one field records just that one; the odd values stay as they were.
    r = edit(client, ids["review"], **{**form, "year": "1999"})
    assert r.status_code == 200 and "Saved: year." in r.text, message_of(r.text)
    after = item_of(db_path, ids["review"])
    assert after["edited_fields"] == ["year"] and after["title"] == before["title"]
    assert after["authors"] == before["authors"] and after["abstract"] == before["abstract"]


def test_line_break_in_a_text_input_field_is_not_an_edit(env) -> None:
    """A browser drops line breaks from a text input's value ("J.\\nOdd" posts
    as "J.Odd"), so a single-line field stored with a line break must not be rewritten
    or recorded as edited when another field is saved (the class, for inputs)."""
    client, ids, db_path, *_ = env
    conn = db.connect(db_path)
    with conn:
        db.update_item(conn, ids["review"], journal="J.\nOdd", pages="3 -\r\n4", volume="1\n",
                       doi="10.1000/\nnl")
    conn.close()
    before = item_of(db_path, ids["review"])
    form = browser_form(client.get(f"/items/{ids['review']}/panel").text)
    assert form["journal"] == "J.Odd" and form["pages"] == "3 -4"  # what the browser posts
    r = edit(client, ids["review"], **form)
    assert r.status_code == 200 and "No changes to save." in r.text, message_of(r.text)
    r = edit(client, ids["review"], **{**form, "year": "1999"})
    assert r.status_code == 200 and "Saved: year." in r.text, message_of(r.text)
    after = item_of(db_path, ids["review"])
    assert after["edited_fields"] == ["year"]
    assert (after["journal"], after["pages"], after["volume"], after["doi"]) == (
        before["journal"], before["pages"], before["volume"], before["doi"])
    # a real change to such a field is still saved
    form = browser_form(client.get(f"/items/{ids['review']}/panel").text)
    r = edit(client, ids["review"], **{**form, "journal": "J. Even"})
    assert "Saved: journal." in r.text and item_of(db_path, ids["review"])["journal"] == "J. Even"


def oob_row(text: str, item_id: int) -> str | None:
    """The out-of-band table row in a panel response, if any."""
    m = re.search(rf'<template>\s*(<tr id="row-{item_id}"[^>]*hx-swap-oob="true".*?</tr>)\s*</template>',
                  text, re.S)
    return m.group(1) if m else None


def test_saved_edit_also_refreshes_the_table_row(env) -> None:
    """The panel response carries the item's table row out of band."""
    client, ids, db_path, *_ = env
    assert f'<tr id="row-{ids["main"]}"' in client.get("/items").text
    r = edit(client, ids["main"], title="New <b>title</b>", year="1999", authors="Roe, Rae")
    row = oob_row(r.text, ids["main"])
    assert row is not None, r.text[-800:]
    assert "New &lt;b&gt;title&lt;/b&gt;" in row and "<b>" not in row
    assert ">1999<" in row and "Roe, Rae" in row and 'data-item-id="%d"' % ids["main"] in row
    # No row when nothing was saved or the save was refused.
    assert oob_row(edit(client, ids["main"], year="1999").text, ids["main"]) is None
    assert oob_row(edit(client, ids["main"], year="x").text, ids["main"]) is None


def test_refetch_apply_also_refreshes_the_table_row(env) -> None:
    client, ids, db_path, *_ = env
    r = client.post(f"/items/{ids['main']}/refetch/apply",
                    data={"doi": LECUN_DOI, "confirm": "yes"}, headers=GOOD)
    assert r.status_code == 200
    row = oob_row(r.text, ids["main"])
    assert row is not None and html.escape(LECUN["title"], quote=False) in row


def test_unchanged_legacy_values_are_not_revalidated(env) -> None:
    client, ids, db_path, *_ = env
    conn = db.connect(db_path)
    with conn:
        db.update_item(conn, ids["main"], doi="10.1/short", year=999)
    conn.close()
    r = edit(client, ids["main"], doi="10.1/short", year="999", title="Fixed title")
    assert r.status_code == 200 and "Saved: title." in r.text
    item = item_of(db_path, ids["main"])
    assert item["doi"] == "10.1/short" and item["year"] == 999 and item["title"] == "Fixed title"


@pytest.mark.parametrize("year", ["abc", "12", "20199", "1399", "2999", "20 19", "-2019", "2019.0"])
def test_invalid_year_is_rejected_with_a_message(env, year: str) -> None:
    client, ids, db_path, *_ = env
    before = item_of(db_path, ids["main"])
    r = edit(client, ids["main"], year=year, title="Would be saved")
    assert r.status_code == 400
    assert "Year must be four digits" in message_of(r.text)
    assert item_of(db_path, ids["main"]) == before  # all or nothing
    assert f'value="{year}"' in r.text and "Would be saved" in r.text  # form keeps what was typed
    # No <details> any more; Save and Cancel come back enabled so the typed text can be fixed.
    save, cancel = header_buttons(r.text)
    assert "disabled" not in save and "disabled" not in cancel


@pytest.mark.parametrize("doi", ["not a doi", "10.12/short", "10.1000/has space", "doi:", "http://x.org/10.1000/a"])
def test_invalid_doi_is_rejected_with_a_message(env, doi: str) -> None:
    client, ids, db_path, *_ = env
    before = item_of(db_path, ids["main"])
    r = edit(client, ids["main"], doi=doi)
    assert r.status_code == 400 and "Not a valid DOI" in message_of(r.text)
    assert item_of(db_path, ids["main"]) == before


def test_doi_is_normalised_and_blank_clears_it(env) -> None:
    client, ids, db_path, *_ = env
    edit(client, ids["main"], doi=" DOI: 10.5555/ABC.2. ")
    assert item_of(db_path, ids["main"])["doi"] == "10.5555/abc.2"
    edit(client, ids["main"], doi="")
    item = item_of(db_path, ids["main"])
    assert item["doi"] is None and item["edited_fields"] == ["doi"]


def test_doi_of_another_item_is_rejected(env) -> None:
    client, ids, db_path, *_ = env
    r = edit(client, ids["main"], doi="10.1000/OTHER")
    assert r.status_code == 400
    assert f"Item {ids['other']} already has the DOI 10.1000/other" in message_of(r.text)
    assert item_of(db_path, ids["main"])["doi"] == "10.1000/old"


def test_authors_parse_and_keep_order(env) -> None:
    client, ids, db_path, *_ = env
    edit(client, ids["main"], authors="  Zed ,  Zoe ;Abe, Al B. ; ; Plain")
    item = item_of(db_path, ids["main"])
    assert item["authors"] == [{"family": "Zed", "given": "Zoe"}, {"family": "Abe", "given": "Al B."},
                               {"family": "Plain", "given": ""}]
    # Editing other text leaves the author list alone, group names survive the round trip.
    edit(client, ids["main"], authors="World Health Organization,; Zed, Zoe")
    edit(client, ids["main"], title="x", authors="World Health Organization; Zed, Zoe")
    assert item_of(db_path, ids["main"])["authors"][0] == {"family": "World Health Organization", "given": ""}


@pytest.mark.parametrize("text, fragment", [
    ("Jane Smith", "needs a comma"),
    ("Smith, Jane; Al Doe", "needs a comma"),
    ("Smith, Jr., John", "more than one comma"),
    (", Jane", "no family name"),
])
def test_authors_in_the_wrong_format_are_rejected(env, text: str, fragment: str) -> None:
    client, ids, db_path, *_ = env
    before = item_of(db_path, ids["main"])
    r = edit(client, ids["main"], authors=text)
    assert r.status_code == 400
    assert fragment in message_of(r.text) and "Family, Given; Family, Given" in message_of(r.text)
    assert item_of(db_path, ids["main"]) == before


def test_parsers_directly() -> None:
    assert parse_authors("") == [] and parse_authors("A, B; C") == [("A", "B"), ("C", "")]
    assert parse_year("") is None and parse_year("1999") == 1999
    assert parse_doi("") is None and parse_doi("https://doi.org/10.1000/X.") == "10.1000/x"
    with pytest.raises(EditError):
        parse_year("99")


def test_too_long_and_control_characters_are_rejected(env) -> None:
    client, ids, db_path, *_ = env
    assert edit(client, ids["main"], title="x" * 2001).status_code == 400
    r = edit(client, ids["main"], journal="bad\x00journal")
    assert r.status_code == 400 and "control characters" in message_of(r.text)
    assert item_of(db_path, ids["main"])["title"] == "Old title"


def test_hand_edits_are_escaped(env) -> None:
    client, ids, db_path, *_ = env
    r = edit(client, ids["main"], title="<script>alert(1)</script>", abstract='"><img src=x onerror=alert(2)>',
             authors="<i>Evil</i>, A")
    assert r.status_code == 200
    assert "<script>alert(1)</script>" not in r.text and "<img src=x" not in r.text
    assert "&lt;script&gt;" in r.text
    r = edit(client, ids["main"], year="oops<script>")
    assert "<script>" not in r.text


def test_search_finds_edited_text_and_not_the_old(env) -> None:
    client, ids, db_path, *_ = env
    edit(client, ids["main"], title="Zyzzyva dynamics", abstract="quokka habitats",
         journal="Marsupial Letters", authors="Wombat, Willa")
    conn = db.connect(db_path)
    try:
        for word in ("zyzzyva", "quokka", "marsupial", "wombat"):
            assert db.search_items(conn, word) == [ids["main"]], word
        assert db.search_items(conn, "Old") == []  # old title, journal and abstract are gone
        assert db.search_items(conn, "Smith") == []
    finally:
        conn.close()
    assert "Zyzzyva dynamics" in client.get("/items", params={"q": "quokka"}).text


def test_unknown_item_and_missing_fields(env) -> None:
    client, ids, db_path, *_ = env
    assert edit(client, 9999, title="x").status_code == 404
    assert client.post("/items/abc/edit", data={}, headers=GOOD).status_code == 422
    before = item_of(db_path, ids["main"])
    r = client.post(f"/items/{ids['main']}/edit", data={}, headers=GOOD)  # nothing posted
    assert r.status_code == 200 and "No changes" in r.text
    assert item_of(db_path, ids["main"]) == before


def test_edit_forms_target_the_panel_and_keep_the_style(env) -> None:
    client, ids, *_ = env
    text = client.get(f"/items/{ids['main']}/panel").text
    for needle in (f'hx-post="/items/{ids["main"]}/edit"', f'hx-post="/items/{ids["main"]}/refetch"'):
        assert needle in text
    forms = re.findall(r"<form[^>]*>", text)
    edit_forms = [f for f in forms if "/edit" in f or "/refetch" in f]
    assert edit_forms and all('hx-target="#panel"' in f and 'hx-swap="innerHTML"' in f
                              and 'hx-include="#cite-style"' in f for f in edit_forms)
    for name in FIELDS:
        assert f'name="{name}"' in text


# --------------------------------------------------------------------------
# Origin check
# --------------------------------------------------------------------------


@pytest.mark.parametrize("path, data", [
    ("edit", {"title": "hacked"}),
    ("refetch", {"query": LECUN_DOI}),
    ("refetch/apply", {"doi": LECUN_DOI, "confirm": "yes"}),
])
def test_origin_check_covers_every_post(env, path: str, data: dict) -> None:
    client, ids, db_path, lookup, _ = env
    before = item_of(db_path, ids["main"])
    for headers in ({}, {"Origin": "http://evil.example"}, {"Origin": "null"}):
        r = client.post(f"/items/{ids['main']}/{path}", data=data, headers=headers)
        assert r.status_code == 403
    assert item_of(db_path, ids["main"]) == before and lookup.calls == []


# --------------------------------------------------------------------------
# Re-fetch by DOI / URL
# --------------------------------------------------------------------------


def lookup_post(client, item_id: int, query: str):
    return client.post(f"/items/{item_id}/refetch", data={"query": query}, headers=GOOD)


def apply_post(client, item_id: int, **data: str):
    return client.post(f"/items/{item_id}/refetch/apply", data=data, headers=GOOD)


def test_refetch_by_doi_previews_without_changing_then_confirm_applies(env) -> None:
    client, ids, db_path, lookup, _ = env
    before = item_of(db_path, ids["main"])
    r = lookup_post(client, ids["main"], f"https://doi.org/{LECUN_DOI.upper()}")
    assert r.status_code == 200
    assert LECUN["title"] in r.text and "Old title" in r.text and "Nothing has been changed yet" in r.text
    assert f'name="doi" value="{LECUN_DOI}"' in r.text and 'name="confirm" value="yes"' in r.text
    assert item_of(db_path, ids["main"]) == before  # preview only

    r = apply_post(client, ids["main"], doi=LECUN_DOI, confirm="yes")
    assert r.status_code == 200 and "Metadata re-fetched" in r.text
    item = item_of(db_path, ids["main"])
    assert (item["title"], item["year"], item["journal"], item["doi"]) == (
        LECUN["title"], LECUN["year"], LECUN["journal"], LECUN_DOI)
    assert [a["family"] for a in item["authors"]] == [a["family"] for a in LECUN["authors"]]
    assert item["status"] == "matched" and item["edited_fields"] == []
    # Another paper: the old paper's abstract, volume, issue, pages and article number
    # must not stay just because the new record lacks them.
    assert item["abstract"] is None
    assert item["volume"] == LECUN["volume"] and item["issue"] == LECUN["issue"]
    conn = db.connect(db_path)
    try:
        assert db.search_items(conn, "Deep learning") == [ids["main"]]
        assert db.search_items(conn, "Old title") == []
    finally:
        conn.close()


def test_refetch_without_confirm_changes_nothing(env) -> None:
    client, ids, db_path, *_ = env
    before = item_of(db_path, ids["main"])
    for data in ({"doi": LECUN_DOI}, {"doi": LECUN_DOI, "confirm": "no"}, {"confirm": "yes"}):
        r = apply_post(client, ids["main"], **data)
        assert r.status_code == 400 and message_of(r.text)
        assert item_of(db_path, ids["main"]) == before


def test_refetch_preview_warns_before_replacing_hand_edits_and_apply_overwrites(env) -> None:
    client, ids, db_path, *_ = env
    edit(client, ids["main"], title="My own title", year="1999")
    r = lookup_post(client, ids["main"], LECUN_DOI)
    assert "This replaces what you edited by hand: Title, Year" in r.text
    assert item_of(db_path, ids["main"])["title"] == "My own title"
    apply_post(client, ids["main"], doi=LECUN_DOI, confirm="yes")
    item = item_of(db_path, ids["main"])
    assert item["title"] == LECUN["title"] and item["year"] == LECUN["year"]
    assert item["edited_fields"] == []


def test_refetch_by_url_with_citation_doi_uses_crossref(env) -> None:
    client, ids, db_path, lookup, fetcher = env
    r = lookup_post(client, ids["main"], DOI_PAGE_URL)
    assert r.status_code == 200 and PBE["title"] in r.text and f'name="doi" value="{PBE_DOI}"' in r.text
    assert fetcher.calls == [DOI_PAGE_URL]
    apply_post(client, ids["main"], doi=PBE_DOI, confirm="yes")
    assert item_of(db_path, ids["main"])["title"] == PBE["title"]


def test_refetch_by_url_page_only_candidate(env) -> None:
    client, ids, db_path, lookup, fetcher = env
    r = lookup_post(client, ids["main"], PAGE_URL)
    assert r.status_code == 200 and "Page Only Title" in r.text and "no Crossref record" in r.text
    assert f'name="source_url" value="{PAGE_URL}"' in r.text
    assert item_of(db_path, ids["main"])["title"] == "Old title"
    r = apply_post(client, ids["main"], source_url=PAGE_URL, confirm="yes")
    assert r.status_code == 200
    item = item_of(db_path, ids["main"])
    assert item["title"] == "Page Only Title" and item["year"] == 2018 and item["journal"] == "J. Pages"
    assert item["authors"] == [{"family": "Roe", "given": "Rae"}]
    assert item["item_type"] == "article" and fetcher.calls == [PAGE_URL]  # second step used the cache


def test_refetch_errors_show_in_the_panel(env) -> None:
    client, ids, db_path, lookup, fetcher = env
    before = item_of(db_path, ids["main"])
    cases = [
        ("", 400, "Enter a DOI or a publisher URL"),
        ("hello there", 400, "Not a valid DOI"),
        ("10.9999/unknown", 404, "does not know the DOI"),
        ("https://pub.example/missing", 502, "HTTP 404"),
    ]
    for query, status, fragment in cases:
        r = lookup_post(client, ids["main"], query)
        assert r.status_code == status, query
        assert fragment in message_of(r.text), query
        assert 'id="panel-body"' in r.text  # the whole panel, not a bare error
    assert item_of(db_path, ids["main"]) == before
    assert lookup_post(client, 9999, LECUN_DOI).status_code == 404


def test_refetch_without_lookups_answers_503_in_the_panel(tmp_path: Path) -> None:
    db_path = tmp_path / "n.sqlite"
    conn = db.open_db(db_path)
    with conn:
        item = db.insert_item(conn, title="T")
    conn.close()
    client = TestClient(create_app(db_path), base_url=BASE)
    r = lookup_post(client, item, LECUN_DOI)
    assert r.status_code == 503 and "not available" in message_of(r.text)


def test_refetch_doi_owned_by_another_item_needs_the_checkbox(env) -> None:
    client, ids, db_path, *_ = env
    conn = db.connect(db_path)
    with conn:
        db.update_item(conn, ids["other"], doi=LECUN_DOI)
    conn.close()
    r = lookup_post(client, ids["main"], LECUN_DOI)
    assert f"Item {ids['other']} already has this DOI" in r.text and 'name="dup_ok"' in r.text
    r = apply_post(client, ids["main"], doi=LECUN_DOI, confirm="yes")
    assert r.status_code == 409 and "Tick the box" in message_of(r.text)
    assert item_of(db_path, ids["main"])["title"] == "Old title"
    r = apply_post(client, ids["main"], doi=LECUN_DOI, confirm="yes", dup_ok="yes")
    assert r.status_code == 200 and item_of(db_path, ids["main"])["title"] == LECUN["title"]


def test_refetch_on_a_review_item_matches_it_and_on_a_duplicate_keeps_the_status(env) -> None:
    client, ids, db_path, *_ = env
    apply_post(client, ids["review"], doi=LECUN_DOI, confirm="yes")
    item = item_of(db_path, ids["review"])
    assert item["status"] == "matched" and item["suggested_doi"] is None
    apply_post(client, ids["dup"], doi=PBE_DOI, confirm="yes")
    item = item_of(db_path, ids["dup"])
    assert item["status"] == "duplicate" and item["title"] == PBE["title"]


# --------------------------------------------------------------------------
# Hand edits survive rescan, backfills, retitle and re-matching
# --------------------------------------------------------------------------


@pytest.fixture
def conn(tmp_path: Path):
    connection = db.open_db(tmp_path / "lib.sqlite")
    yield connection
    connection.close()


def snapshot_item(conn, item_id: int) -> dict[str, Any]:
    item = db.get_item(conn, item_id)
    item.pop("updated_at")
    return item


def test_edited_fields_survive_a_rescan(conn, tmp_path: Path) -> None:
    from refdiver import pipeline
    root = tmp_path / "OneDrive"
    make_pdf(root / "a.pdf", [article_page(TITLE)])
    pipeline.run_pipeline(conn, root, [""], TitleCrossref({}))
    item_id = db.get_file_by_path(conn, "a.pdf")["item_id"]
    with conn:
        db.update_item(conn, item_id, title="My title", year=1999, journal="My journal")
        db.set_item_authors(conn, item_id, [("Mine", "M")])
        db.mark_edited(conn, item_id, ["title", "year", "journal", "authors"])
    before = snapshot_item(conn, item_id)

    scan.scan_folder(conn, root, "")  # unchanged file
    path = root / "a.pdf"
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    scan.scan_folder(conn, root, "")  # changed mtime
    pipeline.run_pipeline(conn, root, [""], TitleCrossref({}, known={DOI_T: hit()}))
    assert snapshot_item(conn, item_id) == before
    assert conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 1


def crossref_body(doi: str, **extra: Any) -> str:
    import json
    message = {"DOI": doi, "title": ["T"], "type": "journal-article",
               "published-print": {"date-parts": [[2015, 5]]},
               "issued": {"date-parts": [[2014, 12]]}, **extra}
    return json.dumps({"status": "ok", "message-type": "work", "message": message})


def test_edited_year_survives_backfill_year(conn) -> None:
    doi_edited, doi_plain = "10.1000/edited", "10.1000/plain"
    with conn:
        # Both years equal the old ``issued`` rule (2014), so a plain item is changed.
        edited = db.insert_item(conn, title="E", doi=doi_edited, year=2014, status="matched")
        plain = db.insert_item(conn, title="P", doi=doi_plain, year=2014, status="matched")
        db.mark_edited(conn, edited, ["year"])
        for doi in (doi_edited, doi_plain):
            db.cache_put(conn, "crossref", doi, crossref_body(doi), 200)
    result = backfill.backfill_years(conn)
    assert result.changed == [(plain, 2014, 2015)] and result.edited == 1
    assert db.get_item(conn, edited)["year"] == 2014
    assert db.get_item(conn, plain)["year"] == 2015


def test_edited_article_number_survives_backfill_article_number(conn) -> None:
    doi_a, doi_b = "10.1000/a", "10.1000/b"
    with conn:
        edited = db.insert_item(conn, title="E", doi=doi_a, status="matched")  # NULL: blanked by hand
        plain = db.insert_item(conn, title="P", doi=doi_b, status="matched")
        db.mark_edited(conn, edited, ["article_number"])
        for doi in (doi_a, doi_b):
            db.cache_put(conn, "crossref", doi, crossref_body(doi, **{"article-number": "e1"}), 200)
    result = backfill.backfill_article_numbers(conn)
    assert result.filled == [(plain, "e1")] and result.edited == 1
    assert db.get_item(conn, edited)["article_number"] is None
    assert "edited by hand (left alone) 1" in backfill.format_result(result)


def test_edited_fields_survive_retitle(conn, tmp_path: Path) -> None:
    from refdiver import pipeline
    root = tmp_path / "OneDrive"
    make_pdf(root / "a.pdf", [article_page(TITLE)])
    pipeline.run_pipeline(conn, root, [""], TitleCrossref({}))
    item_id = db.get_file_by_path(conn, "a.pdf")["item_id"]
    with conn:
        db.update_item(conn, item_id, title="My own title", volume="9")
        db.mark_edited(conn, item_id, ["title", "volume"])
    result = retitle.run_retitle(conn, root, TitleCrossref({"*": [hit()]}))
    assert [e.outcome for e in result.entries] == [retitle.OUTCOME_MATCHED]
    item = db.get_item(conn, item_id)
    assert item["title"] == "My own title" and item["volume"] == "9"  # edits kept
    # The rest of the verified match was applied.
    assert item["status"] == "matched" and item["doi"] == DOI_T and item["year"] == 1991
    assert item["journal"] == "Macromolecules" and item["edited_fields"] == ["title", "volume"]


def test_review_page_and_ocr_apply_keep_hand_edits(conn) -> None:
    with conn:
        item_id = db.insert_item(conn, title="Mine", status="needs_review", year=1900,
                                 authors=[("Mine", "M")])
        db.mark_edited(conn, item_id, ["title", "year", "authors"])
    candidate = review.Candidate("crossref", LECUN, LECUN_DOI)
    review.apply_candidate(conn, item_id, candidate)  # what OCR and retitle call
    item = db.get_item(conn, item_id)
    assert (item["title"], item["year"], item["authors"]) == ("Mine", 1900, [{"family": "Mine", "given": "M"}])
    assert item["status"] == "matched" and item["journal"] == LECUN["journal"]
    # Only an explicit overwrite replaces them, and then they are no longer "edited".
    with conn:
        db.update_item(conn, item_id, status="needs_review")
    review.apply_candidate(conn, item_id, candidate, overwrite_edited=True)
    item = db.get_item(conn, item_id)
    assert item["title"] == LECUN["title"] and item["edited_fields"] == []


# --------------------------------------------------------------------------
# Schema and export
# --------------------------------------------------------------------------


def test_v8_database_is_migrated_and_stays_idempotent(tmp_path: Path) -> None:
    path = tmp_path / "v8.sqlite"
    conn = db.open_db(path)
    with conn:
        item = db.insert_item(conn, title="Legacy", doi="10.1000/x")
    conn.executescript("ALTER TABLE items DROP COLUMN edited_fields; PRAGMA user_version = 8;")
    conn.close()
    conn = db.open_db(path)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION == 9
        assert "edited_fields" in {r[1] for r in conn.execute("PRAGMA table_info(items)")}
        got = db.get_item(conn, item)
        assert got["title"] == "Legacy" and got["edited_fields"] == []
        with conn:
            db.mark_edited(conn, item, ["doi", "title"])
    finally:
        conn.close()
    conn = db.open_db(path)  # a second open must not fail or change anything
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 9
        assert db.get_item(conn, item)["edited_fields"] == ["doi", "title"]
    finally:
        conn.close()


def test_edit_record_helpers(conn) -> None:
    with conn:
        item = db.insert_item(conn, title="T")
    assert db.get_edited_fields(conn, item) == frozenset() and db.get_edited_fields(conn, 999) == frozenset()
    with conn:
        db.mark_edited(conn, item, ["year", "authors"])
        db.mark_edited(conn, item, ["year", "title"])
    assert db.get_item(conn, item)["edited_fields"] == ["authors", "title", "year"]
    with pytest.raises(ValueError):
        db.mark_edited(conn, item, ["status"])
    with conn:
        db.clear_edited(conn, item, ["year"])
    assert db.get_item(conn, item)["edited_fields"] == ["authors", "title"]
    assert conn.execute("SELECT edited_fields FROM items").fetchone()[0] == '["authors", "title"]'
    with conn:
        db.clear_edited(conn, item)
    assert conn.execute("SELECT edited_fields FROM items").fetchone()[0] is None
    for raw in ("not json", '{"a": 1}', '["title", "bogus"]'):
        assert db.parse_edited_fields(raw) <= {"title"}


def test_text_export_lists_edited_fields_only_when_set(conn) -> None:
    with conn:
        plain = db.insert_item(conn, title="Plain")
        edited = db.insert_item(conn, title="Edited")
        db.mark_edited(conn, edited, ["title", "year"])
    docs = textexport.build_items(conn)
    assert "edited_fields" not in docs[plain] and docs[edited]["edited_fields"] == ["title", "year"]


# --------------------------------------------------------------------------
# Inline editing in the panel
# --------------------------------------------------------------------------

STATIC = Path(__file__).resolve().parent.parent / "refdiver" / "static"


def header_buttons(text: str) -> tuple[str, str]:
    """The opening tags of the Save and Cancel buttons (both live in ``.panel-head``)."""
    head = text[text.index('class="panel-head"'):text.index('id="panel-slot-edit"')]
    save = re.search(r"<button[^>]*data-edit-save[^>]*>", head)
    cancel = re.search(r"<button[^>]*data-edit-cancel[^>]*>", head)
    assert save and cancel, head
    return save.group(0), cancel.group(0)


def test_inline_editing_replaces_the_edit_section(env) -> None:
    client, ids, *_ = env
    text = client.get(f"/items/{ids['main']}/panel").text
    assert "Edit metadata by hand" not in text and 'id="panel-edit"' not in text
    assert "<details id=\"panel-edit\"" not in text and "<h3>Edit</h3>" not in text
    # exactly one form takes the metadata (the re-fetch forms are separate and post elsewhere)
    assert len(re.findall(r'<form[^>]*hx-post="/items/\d+/edit"', text)) == 1
    assert text.count('id="panel-edit-form"') == 1
    form = text[text.index('id="panel-edit-form"'):]
    form = form[:form.index("</form>")]
    assert "<form" not in form[1:] and 'class="meta"' in form
    for name in FIELDS:  # an input or textarea per editable line, with its stored value
        tag = "textarea" if name in ("title", "authors", "abstract") else "input"
        assert re.search(rf'<{tag}\b[^>]*\bname="{name}"', form), name
        assert re.search(rf'name="{name}"[^>]*data-orig="', form), name
    # status is a dropdown (needs_review / matched only); type and URL stay plain text
    assert re.search(r'<select[^>]*name="status"', form)
    assert 'name="url"' not in text and 'name="item_type"' not in text
    # the DOI keeps a link to doi.org beside (not inside) the input
    assert '<a class="doi-open" href="https://doi.org/10.1000/old"' in form


def test_save_and_cancel_are_in_the_header_and_start_disabled(env) -> None:
    client, ids, *_ = env
    text = client.get(f"/items/{ids['main']}/panel").text
    head = text[text.index('class="panel-head"'):text.index('id="panel-edit-form"')]
    save, cancel = header_buttons(text)
    assert save in head and cancel in head and 'id="panel-close"' in head
    assert "disabled" in save and 'form="panel-edit-form"' in save and 'type="submit"' in save
    assert "disabled" in cancel and 'type="button"' in cancel
    assert text.count("Save changes") == 1
    # a successful save re-renders the panel from the disabled state again
    ok = edit(client, ids["main"], title="Another title")
    assert ok.status_code == 200 and "Saved:" in ok.text
    save, cancel = header_buttons(ok.text)
    assert "disabled" in save and "disabled" in cancel


def test_rejected_save_keeps_typed_text_and_enables_the_buttons(env) -> None:
    client, ids, db_path, *_ = env
    r = edit(client, ids["main"], year="20x", title="Typed <title>", doi="not a doi")
    assert r.status_code == 400
    save, cancel = header_buttons(r.text)
    assert "disabled" not in save and "disabled" not in cancel
    assert 'value="20x"' in r.text and "Typed &lt;title&gt;</textarea>" in r.text
    assert 'value="not a doi"' in r.text
    # data-orig still holds the stored value, so Cancel restores it and a revert disables the buttons again
    assert 'name="year" value="20x" data-orig="2001"' in r.text
    assert 'data-orig="Old title"' in r.text
    assert item_of(db_path, ids["main"])["title"] == "Old title"


def test_panel_shows_edit_notice_and_edited_note(env) -> None:
    client, ids, *_ = env
    r = edit(client, ids["main"], journal="J. New")
    assert 'id="panel-edit-note"' in r.text and "Saved: journal." in r.text
    assert "Edited by hand: journal." in r.text
    assert oob_row(r.text, ids["main"]) is not None
    assert 'id="panel-edited"' in client.get(f"/items/{ids['main']}/panel").text


def test_one_changed_field_saves_and_records_only_that_field(env) -> None:
    """The form as a browser posts it (all ten controls), with one control changed."""
    client, ids, db_path, *_ = env
    form = browser_form(client.get(f"/items/{ids['main']}/panel").text)
    assert set(form) == set(FIELDS)
    r = edit(client, ids["main"], **{**form, "pages": "9-10"})
    assert r.status_code == 200 and "Saved: pages." in r.text
    item = item_of(db_path, ids["main"])
    assert item["edited_fields"] == ["pages"] and item["pages"] == "9-10" and item["title"] == "Old title"


def test_inline_values_are_escaped_in_attributes_and_textareas(env) -> None:
    client, ids, db_path, *_ = env
    nasty = '"><script>alert(1)</script> & \'q\''
    conn = db.connect(db_path)
    with conn:
        db.update_item(conn, ids["main"], title=nasty, journal=nasty, abstract=nasty, doi="10.1000/a&b")
        db.set_item_authors(conn, ids["main"], [("<i>Evil</i>", 'A"B')])
    conn.close()
    for text in (client.get(f"/items/{ids['main']}/panel").text,
                 edit(client, ids["main"], year="oops", journal=nasty).text):  # also on a rejected re-render
        assert "<script>alert(1)</script>" not in text and "<i>Evil</i>" not in text
        assert 'value="&#34;&gt;&lt;script&gt;' in text and 'data-orig="&#34;&gt;&lt;script&gt;' in text
        assert "&#34;&gt;&lt;script&gt;alert(1)&lt;/script&gt; &amp; &#39;q&#39;</textarea>" in text
        assert "&lt;i&gt;Evil&lt;/i&gt;, A&#34;B</textarea>" in text
    # the nasty value survives a round trip through the browser's reading of the form
    values = browser_form(client.get(f"/items/{ids['main']}/panel").text)
    assert values["title"].replace("\r\n", "\n") == nasty and values["journal"] == nasty


def test_panel_js_has_the_edit_state_logic() -> None:
    js = (STATIC / "panel.js").read_text(encoding="utf-8")
    for needle in ("panel-edit-form", "data-orig", "data-edit-save", "data-edit-cancel", "panelEditDirty",
                   "syncEditButtons", "cancelEdit", "confirmDiscard", "Discard unsaved changes?",
                   '"input"', "htmx:afterSettle", ".disabled = "):
        assert needle in js, needle
    # the discard prompt guards the row click (after the 250 ms wait, so a double-click never asks) and close
    click = js[js.index('rows.addEventListener("click"'):js.index('rows.addEventListener("dblclick"')]
    assert click.index("setTimeout") < click.index("confirmDiscard()") < click.index("htmx.ajax")
    dbl = js[js.index('rows.addEventListener("dblclick"'):js.index('document.addEventListener("keydown"')]
    assert "confirmDiscard" not in dbl and "openUrl" in dbl
    assert "confirmDiscard()) closePanel()" in js and js.count("confirmDiscard()") >= 4
    assert 'e.target.closest("input, textarea, select")) return;' in js  # Esc inside a field still does nothing


def test_other_requests_that_replace_the_panel_ask_before_dropping_edits() -> None:
    """Re-fetch Look up, group add/remove and Rename selected replace the whole
    panel; with unsaved inline edits they used to throw the typed text away without asking.
    An htmx:beforeRequest guard asks (and cancels the request on "no") for every request
    aimed at #panel except the edit form's own Save; the row click resets the form after
    the user agreed, so it asks once. Browser-checked."""
    js = (STATIC / "panel.js").read_text(encoding="utf-8")
    guard = js[js.index('addEventListener("htmx:beforeRequest"'):]
    guard = guard[:guard.index("});")]
    assert "e.detail.target !== panel" in guard
    assert 'closest("#panel-edit-form")) return;' in guard
    assert "if (!confirmDiscard()) e.preventDefault();" in guard
    click = js[js.index('rows.addEventListener("click"'):js.index('rows.addEventListener("dblclick"')]
    assert click.index("confirmDiscard()") < click.index("cancelEdit();") < click.index("htmx.ajax")


def test_inline_edit_css_is_light_only(env) -> None:
    css = (STATIC / "app.css").read_text(encoding="utf-8")
    block = css[css.index(".panel-head h2"):]
    assert ".meta .ef:hover" in block and ".meta .ef:focus" in block and "disabled" in block
    assert "dark" not in block and "prefers-color-scheme" not in block


def test_refetch_preview_asks_crossref_again_but_apply_does_not(env) -> None:
    client, ids, db_path, lookup, _ = env
    fresh_calls: list[str] = []
    lookup.lookup_doi_fresh = lambda doi: (fresh_calls.append(doi), lookup.lookup_doi(doi))[1]
    r = lookup_post(client, ids["main"], LECUN_DOI)
    assert r.status_code == 200 and fresh_calls == [LECUN_DOI]
    plain_before = len(lookup.calls)
    r = apply_post(client, ids["main"], doi=LECUN_DOI, confirm="yes")
    assert r.status_code == 200 and fresh_calls == [LECUN_DOI]  # apply reuses what preview fetched
    assert len(lookup.calls) == plain_before + 1


# -- status dropdown (Needs review / Matched), labels without underscores ------------------


def edit_post(client: TestClient, item_id: int, **fields: str):
    return client.post(f"/items/{item_id}/edit", data=fields, headers=GOOD)


def test_panel_shows_status_dropdown_with_plain_labels(env) -> None:
    client, ids, *_ = env
    text = client.get(f"/items/{ids['review']}/panel").text
    assert '<select id="pf-status"' in text
    assert re.search(r'<option value="needs_review" selected>Needs review</option>', text)
    assert "<option value=\"matched\">Matched</option>" in text
    assert "needs_review</span>" not in text  # no underscored badge text


def test_duplicate_status_is_shown_not_editable(env) -> None:
    client, ids, db_path, *_ = env
    text = client.get(f"/items/{ids['dup']}/panel").text
    assert 'id="pf-status"' not in text and ">Duplicate</span>" in text
    resp = edit_post(client, ids["dup"], status="matched")
    assert resp.status_code == 200
    assert item_of(db_path, ids["dup"])["status"] == "duplicate"


def test_status_can_be_set_matched_for_an_item_without_a_doi(env) -> None:
    client, ids, db_path, *_ = env
    resp = edit_post(client, ids["review"], title="Hand typed", status="matched")
    assert resp.status_code == 200 and "status (Matched)" in resp.text
    item = item_of(db_path, ids["review"])
    assert item["status"] == "matched" and item["doi"] is None and item["title"] == "Hand typed"
    assert item["edited_fields"] == ["title"]  # status is not a hand-edited field
    assert "Matched</span>" in resp.text  # the refreshed table row


def test_status_alone_can_be_saved_and_switched_back(env) -> None:
    client, ids, db_path, *_ = env
    assert edit_post(client, ids["main"], status="needs_review").status_code == 200
    assert item_of(db_path, ids["main"])["status"] == "needs_review"
    assert edit_post(client, ids["main"], status="matched").status_code == 200
    assert item_of(db_path, ids["main"])["status"] == "matched"


def test_bad_status_is_refused_and_nothing_is_saved(env) -> None:
    client, ids, db_path, *_ = env
    resp = edit_post(client, ids["main"], status="duplicate", title="New title")
    assert resp.status_code == 400 and "Needs review or Matched" in message_of(resp.text)
    item = item_of(db_path, ids["main"])
    assert item["status"] == "matched" and item["title"] == "Old title"


def test_table_and_other_pages_show_status_without_underscore(env) -> None:
    client, *_ = env
    text = client.get("/").text
    assert "Needs review</span>" in text and "needs_review</span>" not in text
