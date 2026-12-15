"""Per-platform default data folder for a frozen build (fake platforms only)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from refdiver import config


@pytest.fixture(autouse=True)
def _frozen_clean(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(config.HOME_ENV, raising=False)
    monkeypatch.delenv("APPDATA", raising=False)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setattr(sys, "frozen", True, raising=False)


def _fake_home(monkeypatch: pytest.MonkeyPatch, home: Path) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))


def test_windows_uses_appdata(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    assert config.default_data_dir() == tmp_path / "Roaming" / "refdiver"


def test_macos_uses_application_support(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    _fake_home(monkeypatch, tmp_path)
    monkeypatch.setenv("APPDATA", str(tmp_path / "ignored"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "ignored"))
    assert config.default_data_dir() == tmp_path / "Library" / "Application Support" / "refdiver"


def test_linux_uses_xdg_config_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    _fake_home(monkeypatch, tmp_path / "home")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    assert config.default_data_dir() == tmp_path / "xdg" / "refdiver"


@pytest.mark.parametrize("blank", [None, "", "   "])
def test_linux_without_xdg_uses_dot_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, blank: str | None
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    _fake_home(monkeypatch, tmp_path)
    if blank is not None:
        monkeypatch.setenv("XDG_CONFIG_HOME", blank)
    assert config.default_data_dir() == tmp_path / ".config" / "refdiver"


@pytest.mark.parametrize("platform", ["win32", "darwin", "linux"])
def test_source_run_keeps_repo_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str
) -> None:
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.setattr(sys, "platform", platform)
    _fake_home(monkeypatch, tmp_path)
    assert config.default_data_dir() == config._SOURCE_ROOT


@pytest.mark.parametrize("platform", ["win32", "darwin", "linux"])
def test_flag_beats_env_beats_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str
) -> None:
    monkeypatch.setattr(sys, "platform", platform)
    _fake_home(monkeypatch, tmp_path / "home")
    assert config.resolve_data_dir() == config.default_data_dir()
    monkeypatch.setenv(config.HOME_ENV, str(tmp_path / "env"))
    assert config.resolve_data_dir() == tmp_path / "env"
    assert config.resolve_data_dir(tmp_path / "flag") == tmp_path / "flag"


def test_help_text_names_all_three_defaults() -> None:
    import argparse

    from refdiver.__main__ import add_data_dir_option

    parser = argparse.ArgumentParser(prog="x")
    add_data_dir_option(parser)
    text = " ".join(parser.format_help().split())
    for needle in ("%APPDATA%", "Application Support", "XDG_CONFIG_HOME", "~/.config"):
        assert needle in text, needle
