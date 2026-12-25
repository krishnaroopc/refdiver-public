"""Tests for refdiver.config using temporary files only."""

import logging
from pathlib import Path

import pytest

from refdiver.config import ConfigError, load_config


def _valid(root: Path) -> str:
    return (
        f'onedrive_root = "{root.as_posix()}"\n'
        'mailto = "user@example.com"\n'
        'watched_folders = ["Papers", "Theses"]\n'
    )


def _write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "config.local.toml"
    path.write_text(text, encoding="utf-8")
    return path


def test_loads_valid_config(tmp_path: Path) -> None:
    cfg = load_config(_write(tmp_path, _valid(tmp_path)))
    assert cfg.onedrive_root == tmp_path.as_posix()
    assert cfg.mailto == "user@example.com"
    assert cfg.watched_folders == ["Papers", "Theses"]


def test_missing_file_raises_clear_error(tmp_path: Path) -> None:
    missing = tmp_path / "nope.toml"
    with pytest.raises(ConfigError, match="Config file not found") as info:
        load_config(missing)
    assert str(missing) in str(info.value)
    assert "onedrive_root" in str(info.value)


def test_missing_key_raises(tmp_path: Path) -> None:
    path = _write(tmp_path, 'mailto = "a@b.c"\nwatched_folders = []\n')
    with pytest.raises(ConfigError, match="onedrive_root"):
        load_config(path)


def test_mailto_is_optional(tmp_path: Path) -> None:
    text = _valid(tmp_path)
    assert load_config(_write(tmp_path, text.replace('mailto = "user@example.com"\n', ""))).mailto == ""
    with pytest.raises(ConfigError, match="mailto"):
        load_config(_write(tmp_path, text.replace('"user@example.com"', "5")))


def test_wrong_type_raises(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        f'onedrive_root = "{tmp_path.as_posix()}"\nmailto = "a@b.c"\nwatched_folders = "Papers"\n',
    )
    with pytest.raises(ConfigError, match="watched_folders"):
        load_config(path)


def test_invalid_toml_raises(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not valid TOML"):
        load_config(_write(tmp_path, "onedrive_root = "))


def test_relative_onedrive_root_rejected(tmp_path: Path) -> None:
    path = _write(tmp_path, _valid(tmp_path).replace(tmp_path.as_posix(), "relroot"))
    with pytest.raises(ConfigError, match="absolute"):
        load_config(path)


def test_nonexistent_onedrive_root_rejected(tmp_path: Path) -> None:
    path = _write(tmp_path, _valid(tmp_path / "does-not-exist"))
    with pytest.raises(ConfigError, match="existing directory"):
        load_config(path)


def test_onedrive_root_that_is_a_file_rejected(tmp_path: Path) -> None:
    a_file = tmp_path / "file.txt"
    a_file.write_text("x")
    with pytest.raises(ConfigError, match="existing directory"):
        load_config(_write(tmp_path, _valid(a_file)))


def test_empty_watched_folders_warns(tmp_path: Path, caplog) -> None:
    text = f'onedrive_root = "{tmp_path.as_posix()}"\nmailto = "a@b.c"\nwatched_folders = []\n'
    with caplog.at_level(logging.WARNING, logger="refdiver.config"):
        cfg = load_config(_write(tmp_path, text))
    assert cfg.watched_folders == []
    assert "watched_folders" in caplog.text


def test_non_empty_watched_folders_does_not_warn(tmp_path: Path, caplog) -> None:
    with caplog.at_level(logging.WARNING, logger="refdiver.config"):
        load_config(_write(tmp_path, _valid(tmp_path)))
    assert caplog.text == ""
