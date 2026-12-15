"""Skip the existing tests that check Windows-only behaviour when the suite runs elsewhere.

The suite was written on Windows; a few tests assert Windows behaviour itself
(the WebView2 window, native message boxes, ``%APPDATA%``, NTFS case
folding, backslashes as separators). They stay as they are and run on
Windows; on Linux and macOS each one is skipped with the reason below, keyed
by node id. The off-Windows behaviour of the same code is tested with a faked
platform in ``test_*_platform.py`` and ``test_portability_*.py``.

Nothing is ever skipped on Windows (``tests/test_portability_skips.py``
checks that on a Windows run).
"""

from __future__ import annotations

import os
import sys
import tempfile

import pytest

# Node id -> why it can only pass on Windows.
WINDOWS_ONLY: dict[str, str] = {
    # Asserts gui="edgechromium"; off Windows pywebview picks its own backend
    # (covered by test_desktop_platform.py).
    "tests/test_desktop_launcher.py::test_pywebview_gui_run_uses_edgechromium_and_a_persistent_profile":
        "asserts the Windows WebView2 (edgechromium) backend",
    # Asserts the MessageBoxW flags and IDYES/IDNO; off Windows the dialogs go to
    # the window or stderr (covered by test_desktop_platform.py).
    "tests/test_desktop_launcher.py::test_pywebview_gui_dialogs_map_the_buttons":
        "asserts native Windows message box flags",
    # The "database held open by another program" probe (share mode 0) exists
    # only on Windows; elsewhere it answers "unknown" (test_filelock.py).
    "tests/test_desktop_watch.py::test_db_held_open_by_another_connection_refuses":
        "the share-mode-0 open probe exists only on Windows",
    # Only os.startfile is faked; off Windows the real opener would start
    # xdg-open / open (the per-OS opener is covered by test_open_platform.py).
    "tests/test_open_ui.py::test_default_opener_is_os_startfile":
        "the default opener is os.startfile only on Windows",
    "tests/test_open_ui.py::test_default_folder_opener_is_os_startfile":
        "the default opener is os.startfile only on Windows",
    # Frozen data folder = %APPDATA%\refdiver; macOS / Linux folders are covered
    # by test_data_dir_platform.py.
    "tests/test_data_dir.py::test_frozen_default_is_appdata_refdiver":
        "the frozen data folder is %APPDATA% only on Windows",
    "tests/test_data_dir.py::test_frozen_default_without_appdata_falls_back_to_home":
        "the frozen data folder is %APPDATA% only on Windows",
    "tests/test_data_dir.py::test_frozen_default_is_not_the_source_tree":
        "the frozen data folder is %APPDATA% only on Windows",
    "tests/test_data_dir.py::test_load_config_frozen_default":
        "the frozen data folder is %APPDATA% only on Windows",
    "tests/test_data_dir.py::test_missing_config_message_frozen_names_appdata":
        "the frozen data folder is %APPDATA% only on Windows",
    "tests/test_data_dir.py::test_custom_csl_dir_defaults_to_data_dir":
        "the frozen data folder is %APPDATA% only on Windows",
    # Types "folder" and expects the on-disk "Folder": needs NTFS case folding
    # and resolve() returning the on-disk case.
    "tests/test_watchcfg.py::test_absolute_path_and_case_are_normalised":
        "expects NTFS to find a folder typed in another case",
    # str(root).lower() + "\\A": needs case-insensitive paths and "\" as a separator.
    "tests/test_watchcfg.py::test_normalize_absolute_inside_root":
        "expects a lower-cased root and '\\' separators to name the same folder",
    # _same_path uses os.path.normcase (folds case only on Windows) and a
    # trailing "\" is a separator only there.
    "tests/test_watchcfg_rebase.py::test_old_root_comparison_ignores_case_and_trailing_slash":
        "expects normcase to fold case and '\\' to be a separator",
    # "EMPTY" must find the folder "empty" (NTFS case folding); the other
    # spellings of this parametrised test run everywhere.
    "tests/test_watched_ui.py::test_add_accepts_spelling_variants_and_stores_on_disk_case[EMPTY]":
        "expects NTFS to find a folder typed in another case",
    # str(root) + "\\" and str(root).upper() must name the root.
    "tests/test_watched_profile_root.py::test_adding_the_root_is_refused_without_touching_anything":
        "expects '\\' separators and an upper-cased root to name the root",
    # Types "onedrive\\PAPERS2" for the on-disk "OneDrive/Papers2".
    "tests/test_watched_profile_root.py::test_a_folder_in_a_second_account_can_be_added_and_scanned_once":
        "expects NTFS to find a folder typed in another case",
    # REPO_ROOT / "REFDIVER.SQLITE" is refused through normcase (Windows only);
    # elsewhere it needs samefile and the live file, absent on CI.
    "tests/test_compare_backends.py::test_live_database_of_the_repo_root_is_refused[]":
        "the upper-case spelling of the live database is the same file only on Windows",
    "tests/test_compare_backends.py::test_live_database_of_the_repo_root_is_refused[-wal]":
        "the upper-case spelling of the live database is the same file only on Windows",
    "tests/test_compare_backends.py::test_live_database_of_the_repo_root_is_refused[-shm]":
        "the upper-case spelling of the live database is the same file only on Windows",
    # Runs the frozen dist\refdiver\refdiver-console.exe (built on Windows only);
    # already skipped unless REFDIVER_SMOKE=1, listed here to state the intent.
    "tests/test_smoke_desktop_exe.py::test_frozen_exe_smoke":
        "the frozen .exe is built and smoke-tested on Windows only",
}

# Node id -> why it needs a case-insensitive file system (NTFS, default APFS):
# skipped only where the temp folder is case-sensitive (Linux).
CASE_INSENSITIVE_FS: dict[str, str] = {
    # Opens the same DB through str(db_path).upper(): on Linux that is another
    # (non-existent) path and mkdir under "/TMP" fails.
    "tests/test_desktop_watch.py::test_second_controller_on_the_same_db_refuses":
        "opens the database through an upper-cased path",
    # acquire_watch_lock(str(db_path).upper()) must be the same lock file.
    "tests/test_watch_lock.py::test_helper_lock_is_exclusive_and_can_be_retaken":
        "takes the watch lock through an upper-cased path",
}


def temp_dir_is_case_sensitive() -> bool:
    """True if the system temp folder tells ``x`` and ``X`` apart (a stat of a temp file)."""
    with tempfile.NamedTemporaryFile(prefix="refdiver-case-") as handle:
        name = handle.name
        folded = os.path.join(os.path.dirname(name), os.path.basename(name).upper())
        return folded != name and not os.path.exists(folded)


def skip_reasons(platform: str, case_sensitive: bool) -> dict[str, str]:
    """Node id -> skip reason for a run on ``platform`` (empty on Windows)."""
    if platform == "win32":
        return {}
    reasons = {node: f"Windows only: {why}" for node, why in WINDOWS_ONLY.items()}
    if case_sensitive:
        reasons.update(
            {node: f"needs a case-insensitive file system: {why}"
             for node, why in CASE_INSENSITIVE_FS.items()}
        )
    return reasons


_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))


def node_key(path: str, nodeid: str) -> str:
    """``tests/<file>::<name>``, whatever folder pytest was started from."""
    rel = os.path.relpath(path, _TESTS_DIR).replace(os.sep, "/")
    return f"tests/{rel}::{nodeid.split('::', 1)[1]}" if "::" in nodeid else f"tests/{rel}"


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Mark the tests listed above as skipped when not running on Windows."""
    if sys.platform == "win32":
        return
    reasons = skip_reasons(sys.platform, temp_dir_is_case_sensitive())
    for item in items:
        node = node_key(str(item.path), item.nodeid)
        if node in reasons:
            item.add_marker(pytest.mark.skip(reason=reasons[node]))


# --- the Recycle Bin ----------------------------------------------------------------------------


class FakeRecycleBin:
    """Stands in for the system Recycle Bin: a recycled file is renamed into a temp folder."""

    def __init__(self, folder) -> None:
        self.folder = folder
        self.calls: list[str] = []  # the path each recycle call was given
        self.fail_with: Exception | None = None

    def recycle(self, path: str) -> None:
        self.calls.append(os.fspath(path))
        if self.fail_with is not None:
            raise self.fail_with
        from refdiver import recycle

        target = self.folder / f"{len(self.names())}_{os.path.basename(path)}"
        os.rename(recycle.long_path(path), recycle.long_path(str(target)))

    def names(self) -> list[str]:
        """File names in the bin, without the counter prefix, in the order they arrived."""
        files = sorted(self.folder.iterdir(), key=lambda p: int(p.name.split("_", 1)[0]))
        return [p.name.split("_", 1)[1] for p in files]


@pytest.fixture(autouse=True)
def fake_recycle_bin(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch):
    """No test ever touches the real Recycle Bin; ``refdiver.recycle._recycle`` is replaced."""
    from refdiver import recycle

    bin_ = FakeRecycleBin(tmp_path_factory.mktemp("recycle-bin"))
    monkeypatch.setattr(recycle, "_recycle", bin_.recycle)
    return bin_
