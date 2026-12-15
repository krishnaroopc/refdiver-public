"""Tests for the web UI using temp databases only."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from refdiver import __main__ as cli
from refdiver import db
from refdiver.web import create_app, doi_url


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    path = tmp_path / "t.sqlite"
    conn = db.open_db(path)
    with conn:
        db.insert_item(conn, title="Quantum gravity basics", year=2020, journal="Phys Rev",
                       doi="10.1/abc", status="matched", authors=[("Smith", "Jane")])
        db.insert_item(conn, title="Protein folding", year=2018, journal="Nature",
                       status="needs_review", authors=["Consortium"])
        db.insert_item(conn, title="<script>alert(1)</script>", doi='10.1/"><b>x',
                       authors=[("<i>Evil</i>", "")])
    conn.close()
    # The app only answers loopback Host headers; TestClient's default
    # host is "testserver".
    return TestClient(create_app(path), base_url="http://127.0.0.1:8765")


@pytest.mark.parametrize(
    "host",
    [
        "attacker.example",
        "attacker.example:8765",
        "testserver",
        "192.168.1.10",
        "127.0.0.1.evil.com",
    ],
)
def test_foreign_host_header_rejected(client: TestClient, host: str) -> None:
    """DNS rebinding: a page on another domain pointed at 127.0.0.1 gets 400."""
    for path in ("/", "/items", "/static/htmx.min.js"):
        resp = client.get(path, headers={"Host": host})
        assert resp.status_code == 400, (host, path)
        assert "Quantum gravity" not in resp.text


@pytest.mark.parametrize("host", ["127.0.0.1", "127.0.0.1:8765", "localhost", "localhost:9000"])
def test_loopback_host_header_accepted(client: TestClient, host: str) -> None:
    resp = client.get("/items", headers={"Host": host})
    assert resp.status_code == 200 and "Quantum gravity" in resp.text


def test_index_lists_all_columns(client: TestClient) -> None:
    html = client.get("/").text
    assert "Quantum gravity basics" in html and "Smith, Jane" in html
    assert "2020" in html and "Phys Rev" in html
    assert 'href="https://doi.org/10.1/abc"' in html
    assert "badge-matched" in html and "badge-needs_review" in html
    assert "/static/htmx.min.js" in html and 'hx-trigger="input changed delay:300ms' in html


def test_live_search_filters(client: TestClient) -> None:
    html = client.get("/items", params={"q": "quant"}).text
    assert "Quantum gravity" in html and "Protein" not in html
    assert "<html" not in html
    assert "No items found" in client.get("/items", params={"q": "zzzz"}).text
    assert "Protein folding" in client.get("/items", params={"q": "Consortium"}).text


def test_output_is_escaped(client: TestClient) -> None:
    html = client.get("/").text
    assert "<script>alert(1)" not in html and "&lt;script&gt;" in html
    assert "<i>Evil" not in html
    assert '"><b>x' not in html


def test_sort(client: TestClient) -> None:
    html = client.get("/items", params={"sort": "year", "desc": "true"}).text
    assert html.index("2020") < html.index("2018")
    html = client.get("/items", params={"sort": "year"}).text
    assert html.index("2018") < html.index("2020")
    assert client.get("/items", params={"sort": "evil; DROP"}).status_code == 200
    assert client.get("/items", params={"q": "gravity", "sort": "year"}).status_code == 200


def test_static_htmx_served(client: TestClient) -> None:
    resp = client.get("/static/htmx.min.js")
    assert resp.status_code == 200 and "htmx" in resp.text


def test_doi_url() -> None:
    assert doi_url("10.1/x") == "https://doi.org/10.1/x"
    assert doi_url("https://doi.org/10.1/x") == "https://doi.org/10.1/x"
    assert doi_url(None) is None


def test_cli_default_and_serve_start_server(monkeypatch, tmp_path: Path) -> None:
    cfg = tmp_path / "c.toml"
    cfg.write_text(
        f'onedrive_root = "{tmp_path.as_posix()}"\nmailto = "a@b.c"\nwatched_folders = []\n'
        f'db_path = "{(tmp_path / "d.sqlite").as_posix()}"\n'
    )
    calls = []
    monkeypatch.setattr(
        cli, "serve", lambda p, port=0, **kw: calls.append((Path(p), port))
    )
    assert cli.main(["serve", "--config", str(cfg)]) == 0
    assert calls == [(tmp_path / "d.sqlite", 8765)]
    assert cli.main(["serve", "--config", str(cfg), "--port", "9000"]) == 0
    assert calls[-1][1] == 9000
    assert cli.build_parser().parse_args([]).command is None


# --- Sortable headers -------------------------------------------------


@pytest.fixture
def sort_client(tmp_path: Path) -> TestClient:
    path = tmp_path / "s.sqlite"
    conn = db.open_db(path)
    with conn:
        db.insert_item(conn, title="bravo", year=2010, journal="Zeta J",
                       authors=[("Smith", "Zed"), ("Aaron", "A")])
        db.insert_item(conn, title="Alpha", year=2020, journal="alpha J",
                       authors=[("Smith", "Amy")])
        db.insert_item(conn, title="charlie", year=None, journal=None, authors=[])
        db.insert_item(conn, title="delta", year=2015, journal="Mu J",
                       authors=[("Smithson", "Al")])
        gid = db.create_group(conn, "G")
        db.assign_to_group(conn, gid, [1, 2])
    conn.close()
    return TestClient(create_app(path), base_url="http://127.0.0.1:8765")


def _titles(client: TestClient, **params: str) -> list[str]:
    import re
    html = client.get("/items", params=params).text
    return [t for t in re.findall(r'<td data-col="title">(bravo|Alpha|charlie|delta)</td>', html)]


@pytest.mark.parametrize("sort,asc", [
    ("title", ["Alpha", "bravo", "charlie", "delta"]),
    ("authors", ["Alpha", "bravo", "delta", "charlie"]),
    ("year", ["bravo", "delta", "Alpha", "charlie"]),
    ("journal", ["Alpha", "delta", "bravo", "charlie"]),
])
def test_sort_columns_both_directions_blanks_last(sort_client, sort, asc) -> None:
    assert _titles(sort_client, sort=sort) == asc
    desc = _titles(sort_client, sort=sort, desc="true")
    if sort == "title":
        assert desc == asc[::-1]
    else:  # blanks (charlie) stay last in both directions
        assert desc == asc[:-1][::-1] + ["charlie"]


def test_authors_sort_first_author_only_and_given_name_ties(sort_client) -> None:
    # bravo's first author is Smith, Zed (its second author Aaron is ignored);
    # Smith, Amy < Smith, Zed < Smithson.
    assert _titles(sort_client, sort="authors") == ["Alpha", "bravo", "delta", "charlie"]


def test_sort_combines_with_search_and_group(sort_client) -> None:
    assert _titles(sort_client, sort="year", desc="true", group="1") == ["Alpha", "bravo"]
    assert _titles(sort_client, sort="authors", q="bravo") == ["bravo"]
    assert _titles(sort_client, sort="year", group="1", q="alpha") == ["Alpha"]


def test_paging_links_keep_sort(sort_client, monkeypatch) -> None:
    from refdiver import web
    monkeypatch.setattr(web, "LIST_LIMIT", 2)
    html = sort_client.get("/items", params={"sort": "authors", "desc": "true"}).text
    assert "sort=authors&amp;desc=true&amp;page=2" in html
    assert 'hx-get="/items?q=&amp;group=&amp;sort=authors&amp;desc=true&amp;page=2"' in html
    assert _titles(sort_client, sort="authors", page="2") == ["delta", "charlie"]


def test_headers_are_htmx_sortable(sort_client) -> None:
    html = sort_client.get("/", params={"sort": "authors", "desc": "true"}).text
    for key in ("title", "authors", "year", "journal"):
        assert f'data-sort="{key}"' in html
    assert 'hx-get="/items"' in html and 'hx-target="#rows"' in html
    assert 'aria-sort="descending"' in html and "&#9660;" in html
    assert 'id="panel"' in html
    assert 'name="desc" value="true"' in html


@pytest.fixture
def folder_client(tmp_path: Path) -> TestClient:
    path = tmp_path / "f.sqlite"
    conn = db.open_db(path)
    with conn:
        def item(title, *folders):
            iid = db.insert_item(conn, title=title, authors=[])
            for n, rel in enumerate(folders):
                fid = db.get_or_create_folder(conn, rel)
                db.insert_file(conn, rel_path=f"{rel}/{title}{n}.pdf".lstrip("/"), size=1,
                               mtime_ns=1, item_id=iid, folder_id=fid)
        item("a1", "Papers/zeta")           # nested: last segment only
        item("b2", "")                      # library root
        item("c3", "Papers/<b>&x")          # needs escaping
        item("d4", "alpha")
        item("e5", "Zed", "aaa")            # first file by id wins
        db.insert_item(conn, title="f6", authors=[])  # no file -> blank
        gid = db.create_group(conn, "G")
        db.assign_to_group(conn, gid, [1, 2, 6])
    conn.close()
    return TestClient(create_app(path), base_url="http://127.0.0.1:8765")


def _folder_titles(client, **params):
    import re
    html = client.get("/items", params=params).text
    return re.findall(r'<td data-col="title">([a-f]\d)</td>', html)


def test_folder_cell_last_segment_root_blank_and_escaped(folder_client) -> None:
    html = folder_client.get("/").text
    assert '<th class="sortable" data-col="folder" data-sort="folder"' in html
    assert '<td data-col="folder" title="Papers/zeta">zeta</td>' in html
    assert '<td data-col="folder" title="Papers/zeta">Papers' not in html
    assert '<td data-col="folder" title="">(root)</td>' not in html  # root has no tooltip
    assert '<td data-col="folder">(root)</td>' in html
    assert 'title="Papers/&lt;b&gt;&amp;x">&lt;b&gt;&amp;x</td>' in html
    assert "<b>&x" not in html
    assert '<td data-col="folder" title="Zed">Zed</td>' in html
    assert '<td data-col="folder"></td>' in html  # item without a file


def test_folder_sort_both_directions_blanks_last_case_insensitive(folder_client) -> None:
    # (root) < <b>&x < alpha < Zed < zeta; f6 blank last in both directions
    asc = ["b2", "c3", "d4", "e5", "a1", "f6"]
    assert _folder_titles(folder_client, sort="folder") == asc
    assert _folder_titles(folder_client, sort="folder", desc="true") == [
        "a1", "e5", "d4", "c3", "b2", "f6"]


def test_folder_sort_with_search_group_and_paging(folder_client, monkeypatch) -> None:
    assert _folder_titles(folder_client, sort="folder", group="1") == ["b2", "a1", "f6"]
    assert _folder_titles(folder_client, sort="folder", q="d4") == ["d4"]
    from refdiver import web
    monkeypatch.setattr(web, "LIST_LIMIT", 2)
    assert _folder_titles(folder_client, sort="folder", page="2") == ["d4", "e5"]
    html = folder_client.get("/items", params={"sort": "folder"}).text
    assert 'colspan="8"' in html and "sort=folder&amp;desc=false&amp;page=2" in html


def test_folder_empty_table_colspan_and_row_refresh(folder_client) -> None:
    assert 'colspan="8"' in folder_client.get("/items", params={"q": "nomatchzzz"}).text


def test_folder_row_refresh_renders_same_cell(tmp_path: Path) -> None:
    from jinja2 import Environment, FileSystemLoader
    from refdiver import web
    conn = db.open_db(tmp_path / "r.sqlite")
    with conn:
        iid = db.insert_item(conn, title="t", authors=[])
        fid = db.get_or_create_folder(conn, "A/<i>")
        db.insert_file(conn, rel_path="A/<i>/t.pdf", size=1, mtime_ns=1, item_id=iid, folder_id=fid)
    item = web.decorate_items([db.get_item(conn, iid)])[0]
    conn.close()
    assert item["folder_name"] == "<i>"
    tdir = Path(web.__file__).parent / "templates"
    html = Environment(loader=FileSystemLoader(tdir), autoescape=True).get_template(
        "_row.html").render(item=item)
    assert '<td data-col="folder" title="A/&lt;i&gt;">&lt;i&gt;</td>' in html


@pytest.mark.parametrize(
    ("method", "path", "data"),
    [
        ("get", "/?page=99999999999999999999", None),
        ("get", "/items?group=99999999999999999999", None),
        ("get", "/items/99999999999999999999/panel", None),
        ("post", "/groups/bulk", {"group_id": "99999999999999999999", "action": "assign", "ids": "1"}),
        ("post", "/groups/delete", {"group_id": "99999999999999999999"}),
    ],
)
def test_integers_beyond_sqlite_are_a_400_not_a_crash(client: TestClient, method, path, data) -> None:
    headers = {"Origin": "http://127.0.0.1:8765"}
    resp = getattr(client, method)(path, headers=headers, **({"data": data} if data else {}))
    assert resp.status_code == 400 and "out of range" in resp.text


def test_a_page_past_the_end_shows_the_last_page(client: TestClient, monkeypatch) -> None:
    from refdiver import web
    monkeypatch.setattr(web, "LIST_LIMIT", 2)
    html = client.get("/items", params={"page": "9"}).text
    assert "No items found" not in html
    assert "Showing 3&ndash;3 of 3" in html and "Previous" in html


@pytest.mark.parametrize("port", ["0", "70000", "abc"])
def test_serve_refuses_a_bad_port(port: str, capsys) -> None:
    with pytest.raises(SystemExit):
        cli.main(["serve", "--port", port])
    assert "port" in capsys.readouterr().err.lower()
