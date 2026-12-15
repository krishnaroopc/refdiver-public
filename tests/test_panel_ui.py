"""Details panel: fragment, groups, citation, BibTeX, and the table's click hooks."""

from __future__ import annotations

import html
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from refdiver import citations, db
from refdiver.web import create_app

BASE = "http://127.0.0.1:8765"
GOOD = {"Origin": BASE}


@pytest.fixture
def env(tmp_path: Path):
    db_path = tmp_path / "p.sqlite"
    conn = db.open_db(db_path)
    with conn:
        full = db.insert_item(
            conn, title="Quantum gravity basics", year=2020, journal="Phys Rev",
            volume="12", issue="3", pages="100-110", doi="10.1/abc", status="needs_review",
            url="https://example.org/paper", abstract="An abstract about gravity.",
            suggested_doi="10.2/sugg", authors=[("Smith", "Jane"), ("Doe", "Al")],
        )
        hostile = db.insert_item(
            conn, title="<script>alert(1)</script>", abstract="<img src=x onerror=alert(2)>",
            journal="<b>J</b>", doi='10.1/"><b>x', url="javascript:alert(3)",
            authors=[("<i>Evil</i>", "")],
        )
        bare = db.insert_item(conn, title="Bare item")
        dup = db.insert_item(conn, title="A duplicate", status="duplicate")
        folder = conn.execute(
            "INSERT INTO folders(rel_path, name) VALUES ('Physics/QM', 'QM')"
        ).lastrowid
        fid = db.insert_file(conn, rel_path="Physics/QM/gravity.pdf", size=5, mtime_ns=1,
                             item_id=full, cloud_only=True)
        conn.execute("UPDATE files SET folder_id = ? WHERE id = ?", (folder, fid))
        g_a = db.create_group(conn, "Alpha")
        g_b = db.create_group(conn, "Beta <b>")
        db.assign_to_group(conn, g_a, [full])
    conn.close()
    client = TestClient(create_app(db_path, tmp_path), base_url=BASE)
    return client, {"full": full, "hostile": hostile, "bare": bare, "dup": dup,
                    "a": g_a, "b": g_b}, db_path


def test_panel_shows_all_fields(env) -> None:
    client, ids, _ = env
    r = client.get(f"/items/{ids['full']}/panel")
    assert r.status_code == 200 and "<html" not in r.text
    for text in ("Quantum gravity basics", "Smith, Jane; Doe, Al", "2020", "Phys Rev", 'value="12"', 'value="3"',  # Inputs now
                 "100-110", "10.1/abc", "https://doi.org/10.1/abc", "https://example.org/paper",
                 "An abstract about gravity.", "needs_review", "10.2/sugg",
                 "Physics/QM/gravity.pdf", "Folder: ", "cloud-only"):
        assert text in r.text, text
    assert f'data-item-id="{ids["full"]}"' in r.text
    assert 'id="panel-slot-edit"' in r.text and 'id="panel-slot-rename"' in r.text
    assert "Open PDF" not in r.text  # The file name is the control now
    # Names only; the full relative path is the tooltip.
    assert '>gravity.pdf</button>' in r.text and 'title="Physics/QM/gravity.pdf"' in r.text
    assert '>QM</button>' in r.text and 'title="Physics/QM"' in r.text


def test_panel_file_and_folder_controls_post_the_item_id(env) -> None:
    client, ids, _ = env
    text = client.get(f"/items/{ids['full']}/panel").text
    item = ids["full"]
    file_btn = re.search(r'<button[^>]*class="linklike file-link"[^>]*>', text).group(0)
    folder_btn = re.search(r'<button[^>]*class="linklike folder-link"[^>]*>', text).group(0)
    for btn, url in ((file_btn, "/open"), (folder_btn, "/open-folder")):
        assert 'type="button"' in btn and f'hx-post="{url}"' in btn
        assert html.unescape(re.search(r"hx-vals='([^']*)'", btn).group(1)) == f'{{"item_id": "{item}"}}'
        assert 'hx-target="#open-msg"' in btn
    assert "cloud-only" in text


def test_panel_without_root_or_file_has_no_open_controls(env, tmp_path) -> None:
    _, ids, db_path = env
    no_root = TestClient(create_app(db_path), base_url=BASE)
    text = no_root.get(f"/items/{ids['full']}/panel").text
    assert "hx-post=\"/open" not in text and "linklike" not in text
    assert "gravity.pdf" in text  # still shown, as plain text
    client, _, _ = env
    r = client.get(f"/items/{ids['bare']}/panel")
    assert "No file recorded" in r.text and "linklike" not in r.text


def test_panel_library_root_file_and_extra_files(env) -> None:
    client, ids, db_path = env
    conn = db.open_db(db_path)
    with conn:
        db.insert_file(conn, rel_path="top.pdf", size=1, mtime_ns=1, item_id=ids["bare"])
        db.insert_file(conn, rel_path="Deep/er/<b>x.pdf", size=1, mtime_ns=1, item_id=ids["bare"])
    conn.close()
    text = client.get(f"/items/{ids['bare']}/panel").text
    assert ">top.pdf</button>" in text and ">(root)</button>" in text
    assert text.count('hx-post="/open"') == 1 and text.count('hx-post="/open-folder"') == 1  # first file only
    assert "&lt;b&gt;x.pdf" in text and "<b>x" not in text
    assert ">er</span>" in text and "not clickable" in text


def test_panel_escapes_hostile_values(env) -> None:
    client, ids, _ = env
    text = client.get(f"/items/{ids['hostile']}/panel").text
    for raw in ("<script>alert(1)", "<img src=x", "<b>J</b>", "<i>Evil</i>", '"><b>x', "<b>"):
        assert raw not in text, raw
    assert "&lt;script&gt;alert(1)" in text and "&lt;img src=x" in text
    assert 'href="javascript:' not in text  # a non-http URL is text, not a link
    assert "javascript:alert(3)" in text


def test_unknown_item_is_404(env) -> None:
    client, _, _ = env
    r = client.get("/items/99999/panel")
    assert r.status_code == 404 and r.text.startswith("<span>")
    assert client.get("/items/99999/citation").status_code == 404
    assert client.post("/items/99999/groups/add", data={"group_id": 1}, headers=GOOD).status_code == 404


def test_groups_listed_and_other_groups_offered(env) -> None:
    client, ids, _ = env
    text = client.get(f"/items/{ids['full']}/panel").text
    members, add = text.split('id="panel-groups"')[1].split('id="panel-group-add"')
    assert "Alpha" in members and "Beta" not in members
    assert f'<option value="{ids["b"]}">Beta &lt;b&gt;</option>' in add and "Alpha" not in add


def test_group_add_and_remove_swap_the_panel(env) -> None:
    client, ids, db_path = env
    item = ids["full"]
    r = client.post(f"/items/{item}/groups/add", data={"group_id": ids["b"]}, headers=GOOD)
    assert r.status_code == 200 and 'id="panel-body"' in r.text and "Beta &lt;b&gt;" in r.text
    conn = db.connect(db_path)
    assert {g["id"] for g in db.get_item_groups(conn, item)} == {ids["a"], ids["b"]}
    r = client.post(f"/items/{item}/groups/remove", data={"group_id": ids["a"]}, headers=GOOD)
    assert r.status_code == 200
    assert [g["id"] for g in db.get_item_groups(conn, item)] == [ids["b"]]
    assert 'id="panel-group-add"' in r.text  # Alpha is offered again
    conn.close()


def test_group_post_keeps_chosen_style(env) -> None:
    client, ids, _ = env
    r = client.post(f"/items/{ids['full']}/groups/add",
                    data={"group_id": ids["b"], "style": "ieee"}, headers=GOOD)
    assert '<option value="ieee" selected>' in r.text


def test_group_errors_are_visible_and_change_nothing(env) -> None:
    client, ids, db_path = env
    for data in ({"group_id": 99999}, {"group_id": "abc"}, {}):
        r = client.post(f"/items/{ids['full']}/groups/add", data=data, headers=GOOD)
        assert r.status_code == 400 and "Choose an existing group." in r.text
        assert 'id="panel-body"' in r.text
    conn = db.connect(db_path)
    assert [g["id"] for g in db.get_item_groups(conn, ids["full"])] == [ids["a"]]
    conn.close()


@pytest.mark.parametrize("path", ["add", "remove"])
@pytest.mark.parametrize("headers", [{"Origin": "http://evil.example"}, {}])
def test_group_posts_need_same_origin(env, path, headers) -> None:
    client, ids, db_path = env
    r = client.post(f"/items/{ids['full']}/groups/{path}", data={"group_id": ids["a"]},
                    headers=headers)
    assert r.status_code == 403
    conn = db.connect(db_path)
    assert [g["id"] for g in db.get_item_groups(conn, ids["full"])] == [ids["a"]]
    conn.close()


@pytest.mark.parametrize("style", list(citations.BUNDLED_ALIASES))
def test_citation_for_each_bundled_style(env, style) -> None:
    client, ids, db_path = env
    conn = db.connect(db_path)
    expected = citations.cite_items(conn, [ids["full"]], style)[0]
    conn.close()
    assert "Smith" in expected
    panel = client.get(f"/items/{ids['full']}/panel", params={"style": style}).text
    frag = client.get(f"/items/{ids['full']}/citation", params={"style": style})
    for text in (panel, frag.text):
        got = re.search(r'id="panel-citation"[^>]*>(.*?)</div>', text, re.S).group(1)
        assert html.unescape(got) == expected
        assert f'<option value="{style}" selected>' in text
    assert frag.status_code == 200 and "<html" not in frag.text


def test_unknown_style_is_a_visible_error(env) -> None:
    client, ids, _ = env
    frag = client.get(f"/items/{ids['full']}/citation", params={"style": "nope"})
    assert frag.status_code == 400 and "Unknown style" in frag.text
    panel = client.get(f"/items/{ids['full']}/panel", params={"style": "nope"})
    assert panel.status_code == 200 and "Unknown style" in panel.text
    assert 'id="panel-bibtex"' in panel.text  # the rest of the panel still renders


def test_bibtex_matches_export_bib(env) -> None:
    client, ids, _ = env
    for key in ("full", "hostile", "bare"):
        exported = client.get("/export.bib", params={"ids": ids[key]}).text
        panel = client.get(f"/items/{ids[key]}/panel").text
        got = re.search(r'<pre id="panel-bibtex"[^>]*>(.*?)</pre>', panel, re.S).group(1)
        assert html.unescape(got) == exported.strip()
    # duplicates are never exported, so the panel says so instead of showing nothing
    assert "not exported" in client.get(f"/items/{ids['dup']}/panel").text


def test_panel_has_copy_buttons_and_close(env) -> None:
    client, ids, _ = env
    text = client.get(f"/items/{ids['full']}/panel").text
    assert 'data-copy-target="panel-citation"' in text and 'data-copy-target="panel-bibtex"' in text
    assert "data-panel-close" in text


def test_panel_changes_no_database_row(env) -> None:
    client, ids, db_path = env

    def snap():
        conn = db.connect(db_path)
        try:
            return [[tuple(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY 1")]
                    for t in ("items", "files", "item_groups", "authors")]
        finally:
            conn.close()

    before = snap()
    for key in ("full", "hostile", "bare", "dup"):
        client.get(f"/items/{ids[key]}/panel")
        client.get(f"/items/{ids[key]}/citation", params={"style": "ieee"})
    assert snap() == before


# --- the table's click / double-click hooks ------------------------------------


def test_rows_carry_item_id_and_exclusion_hooks(env) -> None:
    client, ids, _ = env
    rows = client.get("/items").text
    assert f'<tr id="row-{ids["full"]}" data-item-id="{ids["full"]}"' in rows
    assert '<td data-col="select" data-no-panel><input type="checkbox" name="ids"' in rows  # checkbox cell
    assert '<a data-no-panel href="https://doi.org/10.1/abc"' in rows  # DOI link
    assert 'class="pager"' not in rows and rows.count("data-item-id=") == 4


def test_index_has_click_dblclick_and_close_hooks(env) -> None:
    client, _, _ = env
    page = client.get("/").text
    assert '<tbody id="rows" data-panel-url="/items/{id}/panel" data-open-url="/open">' in page
    assert '<aside id="panel"' in page and 'id="open-msg"' in page
    js = client.get("/static/panel.js").text
    assert "<script>" not in page.split('<script src="/static/panel.js"')[1].split("</head>")[0]
    assert 'rows.addEventListener("click"' in js and 'rows.addEventListener("dblclick"' in js
    assert "[data-no-panel]" in js and "setTimeout" in js and "clearTimeout" in js
    assert '"Escape"' in js and "data-panel-close" in js
    assert "htmx:beforeSwap" in js and "shouldSwap = true" in js
    assert "tr.selected" not in js and '"selected"' in js
    assert "rows.addEventListener" not in page and "htmx:beforeSwap" not in page
    assert "/static/app.css" in page and "defer" in page.split("panel.js")[1][:10]
    css = client.get("/static/app.css").text
    assert "html { font-size: 90%; }" in css and "tr.selected" in css and not __import__("re").search(r"font-size:s*[d.]+px", css)
    i = page.index('id="toolbar"')
    assert page.index('name="group"', i) < page.index('id="bulk"', i) < page.index('toolbar-right', i) < page.index('type="search"', i)
    assert ".toolbar-right { margin-left: auto; }" in css
    for path in ("/review", "/rename", "/duplicates", "/groups"):
        assert "/static/app.css" in client.get(path).text, path
    assert "<th" in page and 'data-item-id' not in page.split("<thead>")[1].split("</thead>")[0]
    assert "dark" not in page.lower().replace("color-scheme: light", "")


def test_bibtex_is_collapsed_details(env) -> None:
    client, ids, _ = env
    text = client.get(f"/items/{ids['full']}/panel").text
    m = re.search(r"<details\b([^>]*)>(.*?)</details>", text[text.index("panel-cite"):], re.S)
    assert m and "panel-bibtex" in m.group(2) and "Copy BibTeX" in m.group(2)
    assert not re.search(r"\bopen\b", m.group(1))
    assert 'id="panel-bibtex-details"' in text


def test_style_options_show_display_names(env) -> None:
    client, ids, _ = env
    text = client.get(f"/items/{ids['full']}/panel").text
    opts = re.findall(r'<option value="([^"]+)"[^>]*>([^<]*)</option>', text.split('id="cite-style"')[1].split("</select>")[0])
    labels = dict(opts)
    assert {k: labels[k] for k in citations.BUNDLED_ALIASES} == {
        "apa": "APA", "ieee": "IEEE", "nature": "Nature", "acs": "ACS",
        "vancouver": "Vancouver", "chicago": "Chicago"}
    from refdiver import panel_ui
    assert panel_ui.style_label("my-custom_style") == "My Custom Style"


def test_refetch_block_precedes_metadata(env) -> None:
    client, ids, _ = env
    text = client.get(f"/items/{ids['full']}/panel").text
    assert text.index('id="panel-refetch"') < text.index('class="meta"')
    assert 'id="panel-slot-edit"' in text and 'id="panel-slot-refetch"' in text


def test_app_css_contains_overscroll_rule() -> None:
    css = (Path(__file__).resolve().parent.parent / "refdiver" / "static" / "app.css").read_text(encoding="utf-8")
    assert re.search(r"#panel[^{]*\{[^}]*overscroll-behavior:\s*contain", css)
