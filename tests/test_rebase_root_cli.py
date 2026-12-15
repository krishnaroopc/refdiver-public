"""Tests for ``python -m refdiver rebase-root`` / ``rootchange.run_rebase``.

Everything lives under pytest's tmp_path: a temp new root ``<tmp>/new`` that
contains the old root ``<tmp>/new/acct/Papers``, a temp config file and a temp
database. The real config.local.toml and refdiver.sqlite are never read.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from refdiver import __main__ as cli
from refdiver import db, duplicates, folderremove, rename, rootchange, watchcfg
from refdiver.config import load_config
from refdiver.pipeline import run_pipeline
from refdiver.rootchange import RootChangeError
from tests.test_pipeline import DOI_A, DOI_B, META_A, META_B, TITLE_A, TITLE_B, FakeLookup, make_pdf
from tests.test_rootchange import Lib, dump, populate

SECRET = "secret-mailto@example.org"
PREFIX = "acct/Papers"
REPO_ROOT = Path(__file__).resolve().parent.parent


class Env:
    """A temp library (``Lib``) plus a temp config that points at it."""

    def __init__(self, tmp_path: Path, *, prefix: str = PREFIX, newline: str = "\n",
                 watched: str = '["."]', extra: str = "") -> None:
        self.lib = Lib(tmp_path, prefix)
        self.tmp = tmp_path
        self.prefix = prefix
        self.config_path = tmp_path / "config.local.toml"
        self.newline = newline
        self.watched = watched
        self.extra = extra
        self.write_config()

    @property
    def old_root(self) -> Path:
        return self.lib.old_root

    @property
    def new_root(self) -> Path:
        return self.lib.new_root

    @property
    def db_path(self) -> Path:
        return self.lib.db_path

    def config_text(self, root: str | None = None) -> str:
        lines = [
            "# local config (temp)",
            f"onedrive_root = '{root if root is not None else self.old_root}'",
            f'mailto = "{SECRET}"',
            f"watched_folders = {self.watched}",
            f"db_path = '{self.db_path}'",
        ]
        if self.extra:
            lines.append(self.extra)
        return self.newline.join(lines) + self.newline

    def write_config(self, text: str | None = None) -> None:
        self.config_path.write_bytes((text if text is not None else self.config_text()).encode())

    def populate(self) -> dict[str, int]:
        ids = populate(self.lib)
        self.lib.conn.close()
        return ids

    def conn(self):
        return db.connect(self.db_path)

    def run(self, capsys, *extra: str, new_root: object | None = None) -> tuple[int, str, str]:
        capsys.readouterr()
        argv = ["rebase-root", "--new-root", str(self.new_root if new_root is None else new_root),
                "--config", str(self.config_path), *extra]
        code = cli.main(argv)
        out, err = capsys.readouterr()
        assert SECRET not in out and SECRET not in err
        return code, out, err

    def state(self) -> dict:
        """Everything a refused or dry run must leave alone."""
        conn = self.conn()
        try:
            tables = dump(conn)
        finally:
            conn.close()
        tree = {
            p.relative_to(self.tmp).as_posix(): (p.stat().st_size, p.stat().st_mtime_ns)
            for p in sorted(self.new_root.rglob("*")) if p.is_file()
        }
        return {
            "db": tables,
            "config": self.config_path.read_bytes(),
            "tree": tree,
            "backups": folderremove.list_backups(self.db_path),
            "config_bak": watchcfg.backup_path(self.config_path).exists(),
            "tmp_files": sorted(p.name for p in self.config_path.parent.glob("*.tmp")),
        }


@pytest.fixture
def env(tmp_path: Path):
    environment = Env(tmp_path)
    yield environment
    try:
        environment.lib.conn.close()
    except Exception:
        pass


def expected_config(text: str, env: Env, *, watched: str) -> str:
    """The original text with exactly the root and the array changed."""
    out = text.replace(f"onedrive_root = '{env.old_root}'", f"onedrive_root = '{env.new_root}'")
    out = out.replace(f"watched_folders = {env.watched}", f"watched_folders = {watched}")
    return out


# ---------------------------------------------------------------- dry run


def test_dry_run_changes_nothing_and_prints_the_plan(env: Env, capsys) -> None:
    env.populate()
    before = env.state()
    code, out, err = env.run(capsys, "--dry-run")
    assert (code, err) == (0, "")
    assert env.state() == before
    assert "Dry run: nothing was changed." in out
    assert f"Prefix added to every stored path: {PREFIX}" in out
    assert "files.rel_path: 6" in out and "dup_ops.file_row: 1" in out
    assert f"onedrive_root = '{env.new_root}'" in out
    assert f"""watched_folders = ["{PREFIX}"]""" in out
    assert "quarantine_dir = '" not in out
    assert "Sample paths" in out and f" -> {PREFIX}/" in out
    assert "6 of 6" in out  # every file row would resolve under the new root
    assert "Copy-Item" in out and ".bak" in out
    assert "WOULD REFUSE" not in out
    assert not (env.new_root / "mailto").exists()


def test_dry_run_on_a_busy_database_reports_that_apply_would_refuse(env: Env, capsys) -> None:
    env.populate()
    before = env.state()
    other = db.connect(env.db_path)
    other.execute("BEGIN IMMEDIATE")
    try:
        code, out, err = env.run(capsys, "--dry-run")
    finally:
        other.rollback()
        other.close()
    assert code == 1
    assert "WOULD REFUSE: The database is busy" in out and "Stop the server" in out
    assert env.state() == before


# ---------------------------------------------------------------- apply


def test_apply_rewrites_config_and_database(tmp_path: Path, capsys) -> None:
    env = Env(tmp_path)
    ids = env.populate()
    original = env.config_path.read_bytes()
    hashes = env.lib.pdf_hashes()
    code, out, err = env.run(capsys)
    assert (code, err) == (0, "")
    assert "Database backup:" in out and "Done." in out

    # Config: only the root and the array changed (byte compare).
    assert env.config_path.read_bytes() == expected_config(
        original.decode(), env, watched=f'["{PREFIX}"]').encode()
    assert watchcfg.backup_path(env.config_path).read_bytes() == original
    cfg = load_config(env.config_path)
    assert cfg.onedrive_root == str(env.new_root)
    assert cfg.watched_folders == [PREFIX]

    # Database: every path prefixed, every file row resolves, nothing else lost.
    conn = env.conn()
    try:
        rels = [r[0] for r in conn.execute("SELECT rel_path FROM files")]
        assert len(rels) == 6 and all(r.startswith(f"{PREFIX}/") for r in rels)
        assert all(db.from_rel_path(r, cfg.onedrive_root).is_file() for r in rels)
        assert conn.execute("SELECT count(*) FROM items").fetchone()[0] == len(ids)
        assert conn.execute("SELECT prefix FROM rebase_log").fetchall()[0][0] == PREFIX
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()
    backups = folderremove.list_backups(env.db_path)
    assert len(backups) == 1 and str(backups[0]) in out
    assert env.lib.pdf_hashes() == hashes


def test_apply_with_crlf_config_and_a_multiline_array(tmp_path: Path, capsys) -> None:
    env = Env(tmp_path, newline="\r\n", watched='[\r\n  ".",\r\n]')
    env.populate()
    original = env.config_path.read_bytes()
    code, out, err = env.run(capsys)
    assert (code, err) == (0, "")
    assert env.config_path.read_bytes() == expected_config(
        original.decode(), env, watched=f'[\r\n  "{PREFIX}",\r\n]').encode()
    assert b"\r\n" in env.config_path.read_bytes() and b"\n" not in env.config_path.read_bytes().replace(
        b"\r\n", b"")


def test_apply_with_spaces_and_unicode_in_the_prefix(tmp_path: Path, capsys) -> None:
    prefix = "Group x/Papers é"
    env = Env(tmp_path, prefix=prefix, watched='[".", "sub"]')
    env.lib.item("t", "a.pdf", "sub/b.pdf")
    env.lib.conn.close()
    code, out, err = env.run(capsys)
    assert (code, err) == (0, "")
    cfg = load_config(env.config_path)
    assert cfg.watched_folders == [prefix, f"{prefix}/sub"]
    conn = env.conn()
    try:
        rels = sorted(r[0] for r in conn.execute("SELECT rel_path FROM files"))
    finally:
        conn.close()
    assert rels == [f"{prefix}/a.pdf", f"{prefix}/sub/b.pdf"]
    assert all(db.from_rel_path(r, cfg.onedrive_root).is_file() for r in rels)


@pytest.mark.skipif(os.name != "nt", reason="case-insensitive on-disk case is a Windows matter")
def test_prefix_uses_the_on_disk_case_of_the_old_root(tmp_path: Path, capsys) -> None:
    env = Env(tmp_path)
    env.lib.item("t", "a.pdf")
    env.lib.conn.close()
    # The config spells the old root in another case than the folders on disk.
    shouty = str(env.old_root).replace("Papers", "PAPERS").replace("acct", "ACCT")
    env.write_config(env.config_text(root=shouty))
    code, out, err = env.run(capsys)
    assert (code, err) == (0, "")
    assert load_config(env.config_path).watched_folders == [PREFIX]
    conn = env.conn()
    try:
        assert [r[0] for r in conn.execute("SELECT rel_path FROM files")] == [f"{PREFIX}/a.pdf"]
    finally:
        conn.close()


def test_rescan_after_the_rebase_finds_nothing_new(tmp_path: Path, capsys) -> None:
    env = Env(tmp_path)
    make_pdf(env.old_root / "a_match.pdf", [TITLE_A, f"doi:{DOI_A}", "Body text"])
    make_pdf(env.old_root / "Sub" / "b_match.pdf", [TITLE_B, f"doi:{DOI_B}", "Body text"])
    lookup = FakeLookup({DOI_A: META_A, DOI_B: META_B})
    first = run_pipeline(env.lib.conn, env.old_root, ["."], lookup)
    assert len(first.matched) == 2
    items_before = [tuple(r) for r in env.lib.conn.execute("SELECT * FROM items ORDER BY id")]
    folders_before = env.lib.conn.execute("SELECT count(*) FROM folders").fetchone()[0]
    env.lib.conn.close()

    code, out, err = env.run(capsys)
    assert (code, err) == (0, "")

    cfg = load_config(env.config_path)
    again = FakeLookup({DOI_A: META_A, DOI_B: META_B})
    conn = env.conn()
    try:
        result = run_pipeline(conn, cfg.onedrive_root, cfg.watched_folders, again)
        assert result.errors == []
        assert [s.added for s in result.scans] == [[]]
        assert not result.matched and not result.needs_review and result.already_done == 2
        assert again.calls == []  # nothing was read or looked up
        assert [tuple(r) for r in conn.execute("SELECT * FROM items ORDER BY id")] == items_before
        assert conn.execute("SELECT count(*) FROM files").fetchone()[0] == 2
        # The old root's folder row was renamed, not duplicated (the empty row is the same one).
        assert conn.execute("SELECT count(*) FROM folders").fetchone()[0] == folders_before
    finally:
        conn.close()


# ---------------------------------------------------------------- refusals


def _outside(env: Env) -> Path:
    other = env.tmp / "other"
    other.mkdir()
    return other


@pytest.mark.parametrize("case", ["sibling", "equal", "inside_old_root", "relative", "missing", "file"])
def test_bad_new_root_is_refused_and_nothing_changes(env: Env, capsys, case: str) -> None:
    env.populate()
    target: object
    if case == "sibling":
        target = _outside(env)
    elif case == "equal":
        target = env.old_root
    elif case == "inside_old_root":
        (env.old_root / "sub" / "dir").mkdir(parents=True, exist_ok=True)
        target = env.old_root / "sub"
    elif case == "relative":
        target = Path("new")
    elif case == "missing":
        target = env.tmp / "does-not-exist"
    else:
        target = env.tmp / "a-file.txt"
        target.write_text("x")
    before = env.state()
    for extra in ((), ("--dry-run",)):
        code, out, err = env.run(capsys, *extra, new_root=target)
        assert code == 1 and err.startswith("refdiver: ") and "Traceback" not in err
        assert out == ""
        assert env.state() == before


def test_new_root_that_reaches_the_old_root_only_through_a_junction_is_refused(
    tmp_path: Path, capsys,
) -> None:
    """Resolving both roots: a junction that leaves the new root is not 'inside' it."""
    if os.name != "nt":
        pytest.skip("junctions are a Windows feature")
    env = Env(tmp_path)
    env.lib.item("t", "a.pdf")
    env.lib.conn.close()
    real = tmp_path / "elsewhere" / "Papers"
    real.mkdir(parents=True)
    link = env.new_root / "link"
    made = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(real)],
                          capture_output=True, text=True)
    if made.returncode != 0:
        pytest.skip("could not create a junction here")
    env.write_config(env.config_text(root=str(link)))
    before = env.state()
    code, out, err = env.run(capsys)
    assert code == 1 and "must contain the current root" in err
    assert env.state() == before


def test_missing_config_or_database_is_refused(tmp_path: Path, capsys) -> None:
    env = Env(tmp_path)
    env.lib.conn.close()
    env.db_path.unlink()
    for suffix in ("-wal", "-shm"):
        Path(str(env.db_path) + suffix).unlink(missing_ok=True)
    code, out, err = env.run(capsys)
    assert code == 1 and "database file does not exist" in err
    assert not env.db_path.exists()  # not created by the refusal
    env.config_path.unlink()
    code, out, err = env.run(capsys)
    assert code == 1 and "Config file not found" in err


def test_busy_database_is_refused(env: Env, capsys) -> None:
    env.populate()
    before = env.state()
    other = db.connect(env.db_path)
    other.execute("BEGIN IMMEDIATE")
    try:
        code, out, err = env.run(capsys)
    finally:
        other.rollback()
        other.close()
    assert code == 1 and "busy" in err and "Stop the server" in err
    assert env.state() == before
    # Once the other process lets go, the same command works.
    code, out, err = env.run(capsys)
    assert (code, err) == (0, "")


def test_second_run_is_refused(env: Env, capsys) -> None:
    env.populate()
    assert env.run(capsys)[0] == 0
    after_first = env.state()
    code, out, err = env.run(capsys)
    assert code == 1 and "nothing to do" in err
    assert env.state() == after_first


def test_database_already_rebased_with_old_config_is_refused(env: Env, capsys) -> None:
    """Config rolled back by hand but DB still prefixed: never prefix twice."""
    env.populate()
    original = env.config_path.read_bytes()
    assert env.run(capsys)[0] == 0
    env.config_path.write_bytes(original)
    before = env.state()
    code, out, err = env.run(capsys)
    assert code == 1 and "already" in err
    assert env.state() == before


# ---------------------------------------------------------------- failure ordering


def test_failure_in_the_database_step_leaves_the_config_alone(env: Env, capsys) -> None:
    env.populate()
    conn = env.conn()
    conn.execute("ALTER TABLE items ADD COLUMN pdf_path TEXT")  # a path column nobody knows
    conn.commit()
    conn.close()
    before = env.state()
    code, out, err = env.run(capsys)
    assert code == 1 and "items.pdf_path" in err
    assert env.state() == before


def test_unexpected_database_error_leaves_the_config_alone(env: Env, capsys, monkeypatch) -> None:
    import sqlite3

    env.populate()
    before = env.state()

    def boom(*a, **k):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(rootchange, "apply_rebase", boom)
    code, out, err = env.run(capsys)
    assert code == 1 and "database step failed" in err and "config was not touched" in err
    assert env.state() == before


def _without_log(tables: dict) -> dict:
    return {t: rows for t, rows in tables.items() if t != "rebase_log"}


def test_failure_in_the_config_step_puts_the_database_back(env: Env, capsys, monkeypatch) -> None:
    env.populate()
    before = env.state()

    def boom(*a, **k):
        raise watchcfg.WatchConfigError("The config file could not be written; nothing was changed.")

    monkeypatch.setattr(watchcfg, "rebase_config", boom)
    code, out, err = env.run(capsys)
    assert code == 1 and "database paths were put back" in err and "could not be written" in err
    after = env.state()
    assert after["config"] == before["config"] and not after["config_bak"]
    assert _without_log(after["db"]) == _without_log(before["db"])  # paths and root row name back
    assert after["db"]["rebase_log"] == []
    assert after["tree"] == before["tree"]
    assert len(after["backups"]) == 1  # the backup stays
    # And the whole thing can be run again afterwards.
    monkeypatch.undo()
    assert env.run(capsys)[0] == 0


def test_config_changed_during_the_rebase_restores_the_database(env: Env, capsys, monkeypatch) -> None:
    """A real failure of the config step: the file changes under it (hash check)."""
    env.populate()
    before = env.state()
    real = watchcfg._commit
    edited = env.config_path.read_bytes() + b"# edited meanwhile\n"

    def racing(path, old, new_text, verify=None):
        path.write_bytes(edited)  # after the edit was computed, before it is committed
        return real(path, old, new_text, verify)

    monkeypatch.setattr(watchcfg, "_commit", racing)
    code, out, err = env.run(capsys)
    assert code == 1 and "changed while it was being edited" in err
    after = env.state()
    assert after["config"] == edited  # the other edit is kept, ours never landed
    assert _without_log(after["db"]) == _without_log(before["db"])
    assert not after["config_bak"] and after["tmp_files"] == []


def test_failure_of_the_restore_is_reported_loudly_with_the_backup(
    env: Env, capsys, monkeypatch,
) -> None:
    env.populate()

    def boom(*a, **k):
        raise watchcfg.WatchConfigError("The config file could not be written; nothing was changed.")

    def boom_undo(*a, **k):
        raise RootChangeError("cannot strip")

    monkeypatch.setattr(watchcfg, "rebase_config", boom)
    monkeypatch.setattr(rootchange, "unrebase", boom_undo)
    code, out, err = env.run(capsys)
    backups = folderremove.list_backups(env.db_path)
    assert code == 1 and "OUT OF STEP" in err and len(backups) == 1
    assert str(backups[0]) in err and "cannot strip" in err


# ---------------------------------------------------------------- old quarantine key


def test_a_leftover_quarantine_dir_key_in_the_config_is_left_alone(tmp_path: Path, capsys) -> None:
    """Removed duplicates go to the Recycle Bin now; an old config line is just kept."""
    other = tmp_path / "elsewhere-trash"
    env = Env(tmp_path, extra=f"quarantine_dir = '{other}'")
    env.lib.item("t", "a.pdf")
    env.lib.conn.close()
    code, out, err = env.run(capsys)
    assert (code, err) == (0, "")
    assert "quarantine_dir = '" not in out
    lines = env.config_path.read_text().splitlines()
    assert lines.count(f"quarantine_dir = '{other}'") == 1
    assert load_config(env.config_path).onedrive_root == str(env.new_root)


# ---------------------------------------------------------------- output


def test_output_is_safe_on_an_ascii_console(tmp_path: Path) -> None:
    prefix = "Group é/Papers"
    env = Env(tmp_path, prefix=prefix)
    env.lib.item("t", "a.pdf")
    env.lib.conn.close()
    result = subprocess.run(
        [sys.executable, "-m", "refdiver", "rebase-root", "--dry-run", "--new-root",
         str(env.new_root), "--config", str(env.config_path)],
        cwd=REPO_ROOT, capture_output=True, env={**os.environ, "PYTHONIOENCODING": "ascii"},
    )
    assert result.returncode == 0, result.stderr.decode("ascii", "replace")
    assert b"Group ?/Papers" in result.stdout
    assert SECRET.encode() not in result.stdout + result.stderr


def test_mailto_never_appears_in_dry_run_or_apply_output(env: Env, capsys) -> None:
    env.populate()
    for extra in (("--dry-run",), ()):
        code, out, err = env.run(capsys, *extra)  # env.run asserts the secret is absent
        assert code == 0 and out
