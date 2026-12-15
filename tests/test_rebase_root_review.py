"""Regression tests for findings.

After ``rebase-root`` the root is the user profile, and the database (in a
repo inside the profile) is now inside the root. Rename and duplicate removal,
and the undo of their old batches, must keep working there; the undo log must
still be refused inside a folder the library is built from.

Everything lives under pytest's tmp_path (a temp "profile"); the real config
and database are never read.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from refdiver import __main__ as cli
from refdiver import db, duplicates, rename, rootchange
from refdiver.config import load_config
from refdiver.duplicates import Selection

PREFIX = "acct/Papers"
SECRET = "secret-mailto@example.org"


def _write(path: Path, data: bytes) -> tuple[int, int]:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    st = path.stat()
    return st.st_size, st.st_mtime_ns


class Profile:
    """A temp profile with the old root at ``<profile>/acct/Papers`` and the DB at ``db_rel``."""

    def __init__(self, tmp_path: Path, db_rel: str = "repos/refdiver/lib.sqlite") -> None:
        self.profile = tmp_path / "profile"
        self.old_root = self.profile / "acct" / "Papers"
        self.old_root.mkdir(parents=True)
        self.db_path = self.profile.joinpath(*db_rel.split("/"))
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = db.open_db(self.db_path)
        rename.ensure_schema(self.conn)
        duplicates.ensure_schema(self.conn)
        self.config = tmp_path / "config.local.toml"
        self.config.write_text(
            f"onedrive_root = '{self.old_root}'\n"
            f'mailto = "{SECRET}"\n'
            'watched_folders = ["."]\n'
            f"db_path = '{self.db_path}'\n",
            encoding="utf-8",
        )

    def item(self, rel: str, *, title: str, doi: str | None = None, data: bytes | None = None) -> int:
        size, mtime = _write(db.from_rel_path(rel, self.old_root), data or rel.encode())
        parent = rel.rsplit("/", 1)[0] if "/" in rel else ""
        with self.conn:
            item = db.insert_item(self.conn, title=title, year=2020, status="matched", doi=doi,
                                  authors=[("Smith", "Jane")])
            return db.insert_file(self.conn, rel_path=rel, size=size, mtime_ns=mtime, item_id=item,
                                  folder_id=db.get_or_create_folder(self.conn, parent),
                                  content_hash="h" + rel)


def _old_batches(p: Profile) -> None:
    """A done rename of a root-level file and a done duplicate removal, before the rebase.

    The database is outside the old root here, as it is in the real setup.
    """
    a = p.item("a.pdf", title="Granular flows down inclined planes")
    plan = rename.plan_renames(p.conn, p.old_root, file_ids=[a])
    assert len(rename.apply_plan(p.conn, p.old_root, plan).done) == 1
    keep = p.item("dups/c1.pdf", title="Jamming of frictional spheres", doi="10.1000/jam",
                  data=b"%PDF same bytes")
    gone = p.item("dups/c2.pdf", title="Jamming of frictional spheres", doi="10.1000/jam",
                  data=b"%PDF same bytes")
    rplan = duplicates.plan_removal(p.conn, p.old_root, [Selection(keep, [gone])])
    assert len(duplicates.apply_removal(p.conn, p.old_root, rplan).done) == 1


def test_rename_and_duplicates_work_after_rebase_with_the_db_inside_the_new_root(
    tmp_path: Path, capsys,
) -> None:
    """The real layout (DB in a repo under the profile) after ``rebase-root``."""
    p = Profile(tmp_path)
    _old_batches(p)
    p.conn.close()
    code = cli.main(["rebase-root", "--new-root", str(p.profile), "--config", str(p.config)])
    out, err = capsys.readouterr()
    assert (code, err) == (0, "")
    cfg = load_config(p.config)
    assert cfg.onedrive_root == str(p.profile)

    conn = db.connect(p.db_path)
    try:
        # The old batches undo ...
        res = rename.undo_batch(conn, cfg.onedrive_root)
        assert not res.failed and len(res.done) == 1 and (p.old_root / "a.pdf").is_file()
        # ... the removal log (that file went to the Recycle Bin) got the new prefix ...
        logged = conn.execute("SELECT rel_path FROM dup_ops").fetchone()[0]
        assert logged == f"{PREFIX}/dups/c2.pdf"
        # ... and a new rename works.
        fid = conn.execute("SELECT id FROM files WHERE rel_path = ?", (f"{PREFIX}/a.pdf",)).fetchone()[0]
        plan = rename.plan_renames(conn, cfg.onedrive_root, file_ids=[fid])
        res = rename.apply_plan(conn, cfg.onedrive_root, plan)
        assert not res.failed and len(res.done) == 1
    finally:
        conn.close()


def test_profile_root_without_a_rebase_allows_a_db_outside_the_library_folders(tmp_path: Path) -> None:
    """A new setup with the profile as root from the start (README example)."""
    profile = tmp_path / "profile"
    folder = profile / "OneDrive" / "Papers"
    size, mtime = _write(folder / "x.pdf", b"%PDF x")
    conn = db.open_db(profile / "repos" / "lib.sqlite")
    try:
        with conn:
            item = db.insert_item(conn, title="Some title", year=2021, status="matched",
                                  authors=[("Lee", "Al")])
            fid = db.insert_file(conn, rel_path="OneDrive/Papers/x.pdf", size=size, mtime_ns=mtime,
                                 item_id=item, folder_id=db.get_or_create_folder(conn, "OneDrive/Papers"))
        plan = rename.plan_renames(conn, profile, file_ids=[fid])
        res = rename.apply_plan(conn, profile, plan)
        assert not res.failed and len(res.done) == 1
    finally:
        conn.close()


@pytest.mark.parametrize("db_rel", ["acct/Papers/lib.sqlite", "acct/Papers/sub/deeper/lib.sqlite"])
def test_db_inside_a_library_folder_is_still_refused_after_a_rebase(tmp_path: Path, db_rel: str) -> None:
    """The undo log stays refused inside the folders the library is built from."""
    p = Profile(tmp_path, db_rel=db_rel)
    p.item("a.pdf", title="Granular flows down inclined planes")
    rootchange.apply_rebase(p.conn, p.db_path, PREFIX)
    try:
        with pytest.raises(rename.RenameError, match="must be local"):
            rename.undo_batch(p.conn, p.profile)
        with pytest.raises(rename.RenameError, match="must be local"):
            duplicates.undo_batch(p.conn, p.profile)
        plan = rename.plan_renames(p.conn, p.profile)
        with pytest.raises(rename.RenameError, match="must be local"):
            rename.apply_plan(p.conn, p.profile, plan)
    finally:
        p.conn.close()


def test_undo_text_warns_that_the_backups_go_stale_after_the_next_watched_edit(
    tmp_path: Path, capsys,
) -> None:
    """config.local.toml.bak is overwritten by the next /watched add (README step 6)."""
    p = Profile(tmp_path)
    p.item("a.pdf", title="Granular flows down inclined planes")
    p.conn.close()
    for extra in (["--dry-run"], []):
        code = cli.main(["rebase-root", "--new-root", str(p.profile), "--config", str(p.config), *extra])
        out, err = capsys.readouterr()
        assert (code, err) == (0, "")
        assert "only until the next config edit or folder removal on /watched" in out
        assert "copies you made yourself before the rebase" in out


def test_db_inside_the_old_style_root_is_still_refused(tmp_path: Path) -> None:
    """Unchanged for a root that is itself a library folder (watched ".")."""
    root = tmp_path / "OneDrive"
    size, mtime = _write(root / "sub" / "x.pdf", b"%PDF x")
    conn = db.open_db(root / "elsewhere" / "lib.sqlite")
    try:
        with conn:
            db.get_or_create_folder(conn, "")
            db.insert_file(conn, rel_path="sub/x.pdf", size=size, mtime_ns=mtime,
                           folder_id=db.get_or_create_folder(conn, "sub"))
        with pytest.raises(rename.RenameError, match="inside the OneDrive root"):
            rename.apply_plan(conn, root, rename.plan_renames(conn, root))
    finally:
        conn.close()
