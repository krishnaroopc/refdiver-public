"""Tests for BibTeX export using temp databases only."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import bibtexparser
import pytest
from bibtexparser.middlewares import LatexDecodingMiddleware
from fastapi.testclient import TestClient

from refdiver import __main__ as cli
from refdiver import bibtex, db
from refdiver.web import create_app


@pytest.fixture
def conn(tmp_path: Path):
    c = db.open_db(tmp_path / "t.sqlite")
    yield c
    c.close()


def add(conn: sqlite3.Connection, **kw) -> int:
    with conn:
        return db.insert_item(conn, **kw)


def parse(text: str):
    """(raw library, LaTeX-decoded library) of the exported text."""
    raw = bibtexparser.parse_string(text)
    decoded = bibtexparser.parse_string(text, append_middleware=[LatexDecodingMiddleware()])
    assert not raw.failed_blocks and not decoded.failed_blocks
    return raw, decoded


def keys_of(text: str) -> list[str]:
    return [e.key for e in bibtexparser.parse_string(text).entries]


@pytest.fixture
def library(conn: sqlite3.Connection, tmp_path: Path) -> dict[str, int]:
    """Three items: a, b in folder papers/magnetic (b in a sub-folder), c elsewhere."""
    ids = {
        "a": add(conn, title="Alpha results", year=2020, journal="Phys Rev", doi="10.1/a",
                 item_type="journal-article", authors=[("Smith", "Jane")]),
        "b": add(conn, title="Beta results", year=2019, authors=[("Brown", "Bob")]),
        "c": add(conn, title="Gamma results", year=2018, authors=[("Cole", "Cy")]),
    }
    with conn:
        for name, rel in (("a", "papers/magnetic/a.pdf"), ("b", "papers/magnetic/sub/b.pdf"),
                          ("c", "papers/other/c.pdf")):
            folder = db.get_or_create_folder(conn, rel.rsplit("/", 1)[0])
            db.insert_file(conn, rel_path=rel, size=1, mtime_ns=1, item_id=ids[name],
                           folder_id=folder)
        gid = db.create_group(conn, "Thesis")
        db.assign_to_group(conn, gid, [ids["a"], ids["c"]])
    return ids


# ---- scopes ---------------------------------------------------------------


def test_whole_library(conn, library) -> None:
    assert keys_of(bibtex.export_bibtex(conn)) == ["brown2019", "cole2018", "smith2020"]


def test_selection(conn, library) -> None:
    text = bibtex.export_bibtex(conn, item_ids=[library["c"], library["a"]])
    assert keys_of(text) == ["cole2018", "smith2020"]
    assert bibtex.export_bibtex(conn, item_ids=[]) == ""


def test_selection_unknown_id(conn, library) -> None:
    with pytest.raises(bibtex.ExportError, match="999"):
        bibtex.export_bibtex(conn, item_ids=[library["a"], 999])


def test_folder_recursive_and_not(conn, library) -> None:
    text = bibtex.export_bibtex(conn, folder="papers/magnetic")
    assert keys_of(text) == ["brown2019", "smith2020"]
    flat = bibtex.export_bibtex(conn, folder="Papers/Magnetic/", recursive=False)
    assert keys_of(flat) == ["smith2020"]
    assert keys_of(bibtex.export_bibtex(conn, folder="papers/magnetic/sub")) == ["brown2019"]


def test_folder_unknown(conn, library) -> None:
    with pytest.raises(bibtex.ExportError, match="Unknown folder"):
        bibtex.export_bibtex(conn, folder="nope")


def test_group_by_name_and_id(conn, library) -> None:
    expected = ["cole2018", "smith2020"]
    assert keys_of(bibtex.export_bibtex(conn, group="thesis")) == expected
    gid = db.get_group_by_name(conn, "Thesis")["id"]
    assert keys_of(bibtex.export_bibtex(conn, group=gid)) == expected
    with pytest.raises(bibtex.ExportError, match="Unknown group"):
        bibtex.export_bibtex(conn, group="missing")


def test_two_scopes_rejected(conn, library) -> None:
    with pytest.raises(bibtex.ExportError):
        bibtex.export_bibtex(conn, item_ids=[1], group="Thesis")


def test_export_is_read_only(conn, library) -> None:
    before = conn.total_changes
    bibtex.export_bibtex(conn)
    assert conn.total_changes == before


# ---- entry types ----------------------------------------------------------


@pytest.mark.parametrize(
    "item_type, container, expected",
    [
        ("article", True, "article"),
        ("journal-article", True, "article"),
        ("article", False, "misc"),
        ("journal-article", False, "misc"),
        ("proceedings-article", True, "inproceedings"),
        ("book", False, "book"),
        ("monograph", False, "book"),
        ("book-chapter", True, "incollection"),
        ("report", False, "techreport"),
        ("dissertation", False, "phdthesis"),
        ("posted-content", True, "misc"),
        ("Journal-Article ", True, "article"),
        ("something-new", True, "misc"),
        (None, True, "misc"),
    ],
)
def test_entry_type_mapping(item_type, container, expected) -> None:
    assert bibtex.entry_type(item_type, container) == expected


def test_container_goes_to_the_right_field(conn) -> None:
    j = add(conn, item_type="journal-article", title="J", journal="Nature", year=2001,
            authors=[("A", "A")])
    p = add(conn, item_type="proceedings-article", title="P", journal="Proc X", year=2002,
            authors=[("B", "B")])
    text = bibtex.export_bibtex(conn, item_ids=[j, p])
    entries = {e.key: e for e in bibtexparser.parse_string(text).entries}
    assert entries["a2001"].entry_type == "article"
    assert entries["a2001"]["journal"] == "Nature"
    assert entries["b2002"].entry_type == "inproceedings"
    assert entries["b2002"]["booktitle"] == "Proc X" and "journal" not in entries["b2002"]


# ---- cite keys ------------------------------------------------------------


def test_duplicate_keys_disambiguated_and_stable(conn) -> None:
    ids = [add(conn, title=f"T{i}", year=2020, authors=[("Smith", "J")]) for i in range(3)]
    other = add(conn, title="Other", year=2020, authors=[("Jones", "K")])
    text = bibtex.export_bibtex(conn)
    assert keys_of(text) == ["jones2020", "smith2020", "smith2020b", "smith2020c"]
    # A subset keeps the keys it has in the full library.
    subset = bibtex.export_bibtex(conn, item_ids=[ids[2], other])
    assert keys_of(subset) == ["jones2020", "smith2020c"]


def test_many_duplicates_and_case_insensitive_uniqueness(conn) -> None:
    for i in range(30):
        add(conn, title=f"T{i}", year=1999, authors=[("Lee", "X")])
    add(conn, title="Upper", year=1999, authors=[("LEE", "Y")])
    keys = keys_of(bibtex.export_bibtex(conn))
    assert len(keys) == 31 and len({k.lower() for k in keys}) == 31
    assert "lee1999aa" in keys and "lee1999z" in keys


def test_key_fallbacks_and_folding(conn) -> None:
    add(conn, title="No author", year=2000)
    add(conn, title="No year", authors=[("Müller-Åkesson", "A")])
    add(conn, title="CJK", year=2005, authors=[("王", "小明")])
    add(conn, title="Spaces", year=2010, authors=[("van der Waals", "J")])
    assert keys_of(bibtex.export_bibtex(conn)) == [
        "anon2000", "anon2005", "mullerakessonnd", "vanderwaals2010"
    ]


def test_output_is_deterministic(conn, library) -> None:
    assert bibtex.export_bibtex(conn) == bibtex.export_bibtex(conn)


def test_ordering_independent_of_insertion_order(tmp_path: Path) -> None:
    texts = []
    for order in ([0, 1, 2], [2, 1, 0]):
        c = db.open_db(tmp_path / f"o{order[0]}.sqlite")
        specs = [("Zed", 2001), ("Abe", 2002), ("Mia", 2003)]
        for i in order:
            add(c, title="t", year=specs[i][1], authors=[(specs[i][0], "X")])
        texts.append(bibtex.export_bibtex(c))
        c.close()
    assert texts[0] == texts[1]
    assert keys_of(texts[0]) == ["abe2002", "mia2003", "zed2001"]


# ---- escaping -------------------------------------------------------------


@pytest.mark.parametrize(
    "raw, escaped",
    [
        ("A & B", r"A \& B"),
        ("100%", r"100\%"),
        ("snake_case", r"snake\_case"),
        ("#1", r"\#1"),
        ("{x}", r"\{x\}"),
        ("a\\b", r"a\textbackslash{}b"),
        ("$5", r"\$5"),
        ("a~b^c", r"a\textasciitilde{}b\textasciicircum{}c"),
        ("plain", "plain"),
    ],
)
def test_latex_escape_specials(raw: str, escaped: str) -> None:
    assert bibtex.latex_escape(raw) == escaped


def test_latex_escape_unicode_is_ascii_for_known_letters() -> None:
    out = bibtex.latex_escape("Müller Ångström Dvořák ß")
    assert out.isascii() and "ü" not in out and "\\" in out


NASTY = "Fe & Co: 50% of A_B #1 {sets} \\ back, Müller – Ångström ß"


def test_special_characters_round_trip(conn) -> None:
    item = add(
        conn, title=NASTY, journal="J. of A & B_C", volume="1_2", issue="#3", pages="1-9",
        doi="10.1/a_b%20c#d&e", url="https://x.org/a_b?c=1&d=2#frag%20x", year=2021,
        abstract="Uses 5% {braces} and \\ slashes\nover lines. Café.",
        authors=[("O'Neil & Sons", "Ann-Marie"), ("Müller", "Jörg")], item_type="article",
    )
    text = bibtex.export_bibtex(conn, item_ids=[item])
    assert text.isascii()  # everything escaped (kept chars would be flagged here)
    raw, decoded = parse(text)
    (entry,) = decoded.entries
    (raw_entry,) = raw.entries
    assert entry["title"] == NASTY
    assert entry["journal"] == "J. of A & B_C"
    assert entry["volume"] == "1_2" and entry["number"] == "#3"
    assert raw_entry["pages"] == "1--9"  # LaTeX range dash (decodes to an en dash)
    assert entry["pages"] == "1–9"
    assert entry["abstract"] == "Uses 5% {braces} and \\ slashes over lines. Café."
    assert entry["year"] == "2021"
    # url and doi are raw, not LaTeX-escaped, so read them from the raw parse.
    assert raw_entry["doi"] == "10.1/a_b%20c#d&e"
    assert raw_entry["url"] == "https://x.org/a_b?c=1&d=2#frag%20x"
    names = [n.strip("{}") for n in entry["author"].split(" and ")]
    assert names == ["O'Neil & Sons, Ann-Marie", "Müller, Jörg"]


def test_url_with_braces_and_backslash_cannot_break_entry(conn) -> None:
    item = add(conn, title="T", url="https://x.org/{a}\\b c", authors=[("A", "B")], year=1)
    raw, _ = parse(bibtex.export_bibtex(conn, item_ids=[item]))
    assert raw.entries[0]["url"] == "https://x.org/%7Ba%7D%5Cbc"


def test_unknown_script_is_kept_not_dropped(conn) -> None:
    item = add(conn, title="日本語 study", authors=[("王", "小明")], year=2020)
    text = bibtex.export_bibtex(conn, item_ids=[item])
    assert "日本語" in text and "王" in text


def test_capitals_protected_in_titles() -> None:
    p = bibtex.protect_title
    assert p("Quantum gravity basics") == "Quantum gravity basics"
    assert p("DNA repair in iPhone-era MnO2") == "{DNA} repair in {iPhone-era} {MnO2}"
    assert p("A study of Gaussian and Bayesian methods") == (
        "A study of {Gaussian} and {Bayesian} methods"
    )
    assert p("(DNA): the Fe & Co story") == "({DNA}): the {Fe} \\& {Co} story"
    assert p("300 K, 5 nm") == "300 {K}, 5 nm"  # units keep their capital; digits/lowercase untouched
    assert p("X-ray of Nature's Fe") == "X-ray of {Nature's} {Fe}"  # first word: internal capitals only


def test_protected_titles_decode_back(conn) -> None:
    title = "A study of Gaussian DNA models in Müller-type systems"
    item = add(conn, title=title, authors=[("A", "B")], year=2000)
    _, decoded = parse(bibtex.export_bibtex(conn, item_ids=[item]))
    assert decoded.entries[0]["title"] == title


# ---- authors --------------------------------------------------------------


def test_author_formatting() -> None:
    f = bibtex.format_author
    assert f("Smith", "Jane Q.") == "Smith, Jane Q."
    assert f("The ATLAS Collaboration", "") == "{The ATLAS Collaboration}"
    assert f("Smith, Jr", "John") == "{Smith, Jr}, John"
    assert f("Anderson and Sons", "Ed") == "{Anderson and Sons}, Ed"
    assert f("Müller", "Jörg").isascii()


def test_author_order_and_and_separator(conn) -> None:
    item = add(conn, title="T", year=2000,
               authors=[("Zed", "Zoe"), ("Abe", "Al"), "Big Consortium"])
    raw, _ = parse(bibtex.export_bibtex(conn, item_ids=[item]))
    assert raw.entries[0]["author"] == "Zed, Zoe and Abe, Al and {Big Consortium}"
    assert raw.entries[0].key == "zed2000"


# ---- missing fields -------------------------------------------------------


def test_missing_fields_omitted_not_empty(conn) -> None:
    item = add(conn, title="Only title", journal="  ", doi="", abstract=None, pages="  ")
    text = bibtex.export_bibtex(conn, item_ids=[item])
    raw, _ = parse(text)
    (entry,) = raw.entries
    assert entry.entry_type == "misc"  # default 'article' without a journal
    assert set(entry.fields_dict) == {"title"}
    assert "{}" not in text and "= ," not in text


def test_item_with_no_fields_still_valid(conn) -> None:
    add(conn)
    raw, _ = parse(bibtex.export_bibtex(conn))
    assert [e.key for e in raw.entries] == ["anonnd"]


def test_full_item_has_every_field(conn) -> None:
    item = add(conn, item_type="journal-article", title="Full", year=2022, journal="Nature",
               volume="5", issue="2", pages="10-20", doi="10.1/full", url="https://x.org",
               abstract="Abs", authors=[("Smith", "Jane")])
    raw, _ = parse(bibtex.export_bibtex(conn, item_ids=[item]))
    fields = {k: v.value for k, v in raw.entries[0].fields_dict.items()}
    assert fields == {
        "author": "Smith, Jane", "title": "Full", "year": "2022", "journal": "Nature",
        "volume": "5", "number": "2", "pages": "10--20", "doi": "10.1/full",
        "url": "https://x.org", "abstract": "Abs",
    }


def test_article_number_is_eid_and_pages_fallback(conn) -> None:
    """eid always; pages = real pages, else the article number; number = issue only."""
    def fields_of(**kw):
        item = add(conn, item_type="journal-article", title="T", year=2018, journal="PLoS ONE",
                   authors=[("Doe", "Jo")], **kw)
        raw, _ = parse(bibtex.export_bibtex(conn, item_ids=[item]))
        return {k: v.value for k, v in raw.entries[0].fields_dict.items()}

    no_issue = fields_of(article_number="e0193972")
    assert no_issue["eid"] == "e0193972" and no_issue["pages"] == "e0193972"
    assert "number" not in no_issue  # an article number is not an issue number
    with_issue = fields_of(article_number="061103", issue="6", volume="9")
    assert with_issue["eid"] == "061103" and with_issue["number"] == "6"
    assert with_issue["pages"] == "061103"  # still printed by styles that ignore eid
    # Both pages and an article number: pages are primary, eid keeps the number.
    both = fields_of(article_number="e12", issue="3", pages="1-12")
    assert both["pages"] == "1--12" and both["eid"] == "e12" and both["number"] == "3"
    # An article number is never rewritten as a page range.
    dashed = fields_of(article_number="2020-12")
    assert dashed["pages"] == "2020-12" and dashed["eid"] == "2020-12"
    plain = fields_of(issue="2", pages="1-2")
    assert "eid" not in plain and plain["number"] == "2" and plain["pages"] == "1--2"


# ---- re-parse of a whole library -----------------------------------------


def test_whole_library_reparses_to_same_data(conn) -> None:
    specs = [
        dict(title="DNA & RNA", year=2001, journal="J_1", authors=[("Åberg", "Ö")], doi="10.1/x"),
        dict(title="Plain", year=2002, authors=[("Z", "Y"), ("W", "V")], pages="e123"),
        dict(title="100% {sure}", year=2003, item_type="book", authors=["Group"]),
    ]
    ids = [add(conn, **s) for s in specs]
    text = bibtex.export_bibtex(conn)
    _, decoded = parse(text)
    assert len(decoded.entries) == 3
    by_title = {e["title"]: e for e in decoded.entries}
    assert set(by_title) == {"DNA & RNA", "Plain", "100% {sure}"}
    assert by_title["Plain"]["pages"] == "e123"
    assert by_title["DNA & RNA"]["journal"] == "J_1"
    assert by_title["DNA & RNA"]["author"].strip("{}") == "Åberg, Ö"
    assert by_title["100% {sure}"].entry_type == "book"
    assert ids  # all inserted


# ---- web route ------------------------------------------------------------


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    path = tmp_path / "w.sqlite"
    c = db.open_db(path)
    with c:
        a = db.insert_item(c, title="Alpha", year=2020, authors=[("Smith", "Jane")])
        db.insert_item(c, title="Beta", year=2021, authors=[("Brown", "Bob")])
        gid = db.create_group(c, "G")
        db.assign_to_group(c, gid, [a])
    c.close()
    return TestClient(create_app(path), base_url="http://127.0.0.1:8765")


def test_route_whole_library(client: TestClient) -> None:
    resp = client.get("/export.bib")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("application/x-bibtex")
    assert "attachment" in resp.headers["content-disposition"]
    assert keys_of(resp.text) == ["brown2021", "smith2020"]


def test_route_scopes(client: TestClient) -> None:
    assert keys_of(client.get("/export.bib", params={"ids": "1"}).text) == ["smith2020"]
    assert keys_of(client.get("/export.bib", params={"group": "g"}).text) == ["smith2020"]
    assert client.get("/export.bib", params={"folder": ""}).status_code == 200


@pytest.mark.parametrize(
    "params, status",
    [
        ({"ids": "1,x"}, 400),
        ({"ids": "99"}, 404),
        ({"group": "nope"}, 404),
        ({"folder": "nope"}, 404),
        ({"folder": "../x"}, 400),
        ({"ids": "1", "group": "g"}, 400),
    ],
)
def test_route_errors(client: TestClient, params, status) -> None:
    assert client.get("/export.bib", params=params).status_code == status


def test_route_is_read_only_and_get_only(client: TestClient) -> None:
    # Same-origin, so the CSRF check (403 otherwise) lets it reach routing.
    same_origin = {"Origin": "http://127.0.0.1:8765"}
    assert client.post("/export.bib", headers=same_origin).status_code == 405
    assert client.post("/export.bib").status_code == 403


def test_route_rejects_foreign_host(client: TestClient) -> None:
    assert client.get("/export.bib", headers={"Host": "evil.example"}).status_code == 400


# ---- CLI ------------------------------------------------------------------


@pytest.fixture
def config_file(tmp_path: Path) -> Path:
    db_path = tmp_path / "cli.sqlite"
    c = db.open_db(db_path)
    with c:
        a = db.insert_item(c, title="Alpha", year=2020, authors=[("Smith", "Jane")])
        db.insert_item(c, title="Beta", year=2021, authors=[("Brown", "Bob")])
        db.assign_to_group(c, db.create_group(c, "G"), [a])
    c.close()
    root = tmp_path / "root"
    root.mkdir()
    cfg = tmp_path / "config.local.toml"
    cfg.write_text(
        f'onedrive_root = "{root.as_posix()}"\nmailto = "t@example.com"\n'
        f'db_path = "{db_path.as_posix()}"\nwatched_folders = []\n',
        encoding="utf-8",
    )
    return cfg


def test_cli_to_file(config_file: Path, tmp_path: Path) -> None:
    out = tmp_path / "out.bib"
    assert cli.main(["export-bib", "--config", str(config_file), "--out", str(out)]) == 0
    assert keys_of(out.read_text(encoding="utf-8")) == ["brown2021", "smith2020"]


def test_cli_scopes_to_stdout(config_file: Path, capsysbinary) -> None:
    assert cli.main(["export-bib", "--config", str(config_file), "--group", "G"]) == 0
    assert keys_of(capsysbinary.readouterr().out.decode("utf-8")) == ["smith2020"]
    assert cli.main(["export-bib", "--config", str(config_file), "--ids", "2"]) == 0
    assert keys_of(capsysbinary.readouterr().out.decode("utf-8")) == ["brown2021"]


def test_cli_errors_exit_2(config_file: Path, capsys) -> None:
    assert cli.main(["export-bib", "--config", str(config_file), "--group", "zzz"]) == 2
    assert "Unknown group" in capsys.readouterr().err
    assert cli.main(["export-bib", "--config", str(config_file), "--ids", "a"]) == 2
    assert cli.main(["export-bib", "--config", str(config_file.with_name("none.toml"))]) == 2


def test_given_name_with_a_comma_is_braced() -> None:
    assert bibtex.format_author("Smith", "John, Jr.") == "Smith, {John, Jr.}"
