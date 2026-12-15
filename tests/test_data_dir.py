"""Tests for the data folder (``--data-dir``, ``REFDIVER_HOME``, frozen default).

Temporary folders only; the real config and database are never read.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from refdiver import __main__ as cli
from refdiver import citations, config
from refdiver.config import ConfigError, load_config, resolve_data_dir

SOURCE_ROOT = Path(config.__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start every test with no data-dir environment variable and not frozen."""
    monkeypatch.delenv(config.HOME_ENV, raising=False)
    monkeypatch.delattr(sys, "frozen", raising=False)


def _write_config(folder: Path, extra: str = "") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    root = folder / "onedrive"
    root.mkdir(exist_ok=True)
    path = folder / "config.local.toml"
    path.write_text(
        f'onedrive_root = "{root.as_posix()}"\nmailto = "a@b.c"\n'
        f'watched_folders = ["Papers"]\n{extra}',
        encoding="utf-8",
    )
    return path


def _freeze(monkeypatch: pytest.MonkeyPatch, appdata: Path | None) -> None:
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    if appdata is None:
        monkeypatch.delenv("APPDATA", raising=False)
    else:
        monkeypatch.setenv("APPDATA", str(appdata))


# --- resolution order --------------------------------------------------------


def test_source_default_is_repo_root() -> None:
    assert resolve_data_dir() == SOURCE_ROOT
    assert (SOURCE_ROOT / "refdiver").is_dir()  # really the repo root
    assert config.REPO_ROOT == SOURCE_ROOT
    assert config.DEFAULT_CONFIG_PATH == SOURCE_ROOT / "config.local.toml"
    assert config.DEFAULT_DB_PATH == SOURCE_ROOT / "refdiver.sqlite"


def test_env_var_wins_over_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REFDIVER_HOME", str(tmp_path / "env"))
    assert resolve_data_dir() == tmp_path / "env"


def test_flag_wins_over_env_var(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REFDIVER_HOME", str(tmp_path / "env"))
    assert resolve_data_dir(tmp_path / "flag") == tmp_path / "flag"
    assert resolve_data_dir(str(tmp_path / "flag")) == tmp_path / "flag"


def test_blank_values_count_as_unset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REFDIVER_HOME", "   ")
    assert resolve_data_dir() == SOURCE_ROOT
    monkeypatch.setenv("REFDIVER_HOME", str(tmp_path / "env"))
    assert resolve_data_dir("  ") == tmp_path / "env"


def test_relative_value_becomes_absolute(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    assert resolve_data_dir("sub") == tmp_path / "sub"


def test_frozen_default_is_appdata_refdiver(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _freeze(monkeypatch, tmp_path / "Roaming")
    assert resolve_data_dir() == tmp_path / "Roaming" / "refdiver"
    assert config.default_config_path() == tmp_path / "Roaming" / "refdiver" / "config.local.toml"


def test_frozen_default_without_appdata_falls_back_to_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _freeze(monkeypatch, None)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    assert resolve_data_dir() == tmp_path / "AppData" / "Roaming" / "refdiver"


def test_frozen_flag_and_env_still_win(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _freeze(monkeypatch, tmp_path / "Roaming")
    monkeypatch.setenv("REFDIVER_HOME", str(tmp_path / "env"))
    assert resolve_data_dir() == tmp_path / "env"
    assert resolve_data_dir(tmp_path / "flag") == tmp_path / "flag"


def test_frozen_default_is_not_the_source_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bundle (where ``__file__`` points when frozen) is never the data folder."""
    _freeze(monkeypatch, tmp_path / "Roaming")
    assert config.default_data_dir() == tmp_path / "Roaming" / "refdiver"
    assert config.default_data_dir() != SOURCE_ROOT


# --- load_config -------------------------------------------------------------


def test_load_config_default_path_follows_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_config(tmp_path / "home")
    monkeypatch.setenv("REFDIVER_HOME", str(tmp_path / "home"))
    cfg = load_config()
    assert cfg.db_path == tmp_path / "home" / "refdiver.sqlite"
    assert cfg.watched_folders == ["Papers"]


def test_load_config_flag_beats_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_config(tmp_path / "flag")
    monkeypatch.setenv("REFDIVER_HOME", str(tmp_path / "env"))  # has no config at all
    cfg = load_config(data_dir=tmp_path / "flag")
    assert cfg.db_path == tmp_path / "flag" / "refdiver.sqlite"


def test_load_config_frozen_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _freeze(monkeypatch, tmp_path / "Roaming")
    _write_config(tmp_path / "Roaming" / "refdiver")
    cfg = load_config()
    assert cfg.db_path == tmp_path / "Roaming" / "refdiver" / "refdiver.sqlite"


def test_relative_db_path_resolves_against_data_dir(tmp_path: Path) -> None:
    _write_config(tmp_path / "home", 'db_path = "data/lib.sqlite"\n')
    cfg = load_config(data_dir=tmp_path / "home")
    assert cfg.db_path == tmp_path / "home" / "data" / "lib.sqlite"


def test_relative_db_path_resolves_against_env_data_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(tmp_path / "home", 'db_path = "lib.sqlite"\n')
    monkeypatch.setenv("REFDIVER_HOME", str(tmp_path / "home"))
    assert load_config().db_path == tmp_path / "home" / "lib.sqlite"


def test_absolute_db_path_is_left_alone(tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere" / "lib.sqlite"
    _write_config(tmp_path / "home", f'db_path = "{elsewhere.as_posix()}"\n')
    assert load_config(data_dir=tmp_path / "home").db_path == elsewhere


def test_explicit_config_path_still_uses_data_dir_for_default_db(tmp_path: Path) -> None:
    path = _write_config(tmp_path / "cfg")
    cfg = load_config(path, data_dir=tmp_path / "data")
    assert cfg.db_path == tmp_path / "data" / "refdiver.sqlite"


def test_an_old_quarantine_dir_key_is_ignored(tmp_path: Path) -> None:
    quarantine = tmp_path / "trash"
    _write_config(tmp_path / "home", f'quarantine_dir = "{quarantine.as_posix()}"\n')
    assert not hasattr(load_config(data_dir=tmp_path / "home"), "quarantine_dir")


def test_missing_config_message_names_the_folder(tmp_path: Path) -> None:
    folder = tmp_path / "empty"
    with pytest.raises(ConfigError) as info:
        load_config(data_dir=folder)
    text = str(info.value)
    assert str(folder / "config.local.toml") in text
    assert f"data folder {folder}" in text
    assert "--data-dir" in text and "REFDIVER_HOME" in text
    assert "onedrive_root" in text


def test_missing_config_message_frozen_names_appdata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _freeze(monkeypatch, tmp_path / "Roaming")
    folder = tmp_path / "Roaming" / "refdiver"
    with pytest.raises(ConfigError) as info:
        load_config()
    assert f"data folder {folder}" in str(info.value)


def test_missing_config_message_source_default_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Pretend tmp_path is the repo root so the real config is never looked at.
    monkeypatch.setattr(config, "_SOURCE_ROOT", tmp_path)
    with pytest.raises(ConfigError, match="in the repo root") as info:
        load_config()
    assert str(tmp_path / "config.local.toml") in str(info.value)


# --- citations / CSL ---------------------------------------------------------


def test_bundled_csl_dir_is_package_relative() -> None:
    assert citations.BUNDLED_DIR == Path(citations.__file__).resolve().parent / "csl"
    assert (citations.BUNDLED_DIR / "apa.csl").is_file()


def test_custom_csl_dir_defaults_to_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(citations.CSL_DIR_ENV, raising=False)
    assert citations.custom_dir() == SOURCE_ROOT / "csl"
    monkeypatch.setenv("REFDIVER_HOME", str(tmp_path))
    assert citations.custom_dir() == tmp_path / "csl"
    _freeze(monkeypatch, tmp_path / "Roaming")
    monkeypatch.delenv("REFDIVER_HOME")
    assert citations.custom_dir() == tmp_path / "Roaming" / "refdiver" / "csl"


# --- command line ------------------------------------------------------------


def test_serve_accepts_data_dir_flag(tmp_path: Path) -> None:
    args = cli.build_parser().parse_args(["serve", "--data-dir", str(tmp_path)])
    assert args.data_dir == tmp_path
    assert cli.build_parser().parse_args(["serve"]).data_dir is None


def test_blank_data_dir_flag_is_rejected(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["serve", "--data-dir", " "])
    assert "must not be empty" in capsys.readouterr().err


def _capture_serve(monkeypatch: pytest.MonkeyPatch) -> dict:
    seen: dict = {}

    def fake_serve(db_path, **kwargs):  # type: ignore[no-untyped-def]
        seen["db_path"] = db_path
        seen.update(kwargs)

    monkeypatch.setattr(cli, "serve", fake_serve)
    return seen


def test_serve_command_uses_data_dir_flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_config(tmp_path / "flag")
    monkeypatch.setenv("REFDIVER_HOME", str(tmp_path / "env"))
    seen = _capture_serve(monkeypatch)
    assert cli.main(["serve", "--data-dir", str(tmp_path / "flag")]) == 0
    assert seen["db_path"] == tmp_path / "flag" / "refdiver.sqlite"
    assert seen["config_path"] == tmp_path / "flag" / "config.local.toml"


def test_serve_command_uses_env_var(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_config(tmp_path / "env")
    monkeypatch.setenv("REFDIVER_HOME", str(tmp_path / "env"))
    seen = _capture_serve(monkeypatch)
    assert cli.main(["serve"]) == 0
    assert seen["db_path"] == tmp_path / "env" / "refdiver.sqlite"
    assert seen["config_path"] == tmp_path / "env" / "config.local.toml"


def test_serve_command_missing_config_names_folder(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["serve", "--data-dir", str(tmp_path / "nothing")]) == 2
    assert str(tmp_path / "nothing") in capsys.readouterr().err


def test_serve_command_explicit_config_keeps_db_in_data_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _write_config(tmp_path / "cfg")
    seen = _capture_serve(monkeypatch)
    assert cli.main(["serve", "--config", str(cfg), "--data-dir", str(tmp_path / "d")]) == 0
    assert seen["config_path"] == cfg
    assert seen["db_path"] == tmp_path / "d" / "refdiver.sqlite"
