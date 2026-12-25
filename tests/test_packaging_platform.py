"""Packaging on Windows, Linux and macOS: the PyInstaller spec, the build scripts and the release workflow.

Nothing here runs PyInstaller. The spec is executed against stand-ins for PyInstaller's classes
(so each platform's branch can be checked from any machine), the build scripts are only parsed or
run with ``--dry-run``, and the release workflow is read as YAML.
"""

from __future__ import annotations

import ast
import importlib.metadata
import importlib.util
import re
import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SPEC = ROOT / "refdiver-desktop.spec"
BUILD_PS1 = ROOT / "build_desktop.ps1"
BUILD_SH = ROOT / "build_desktop.sh"
# In the private repository the workflow sits in the overlay folder; in the exported tree it is
# at its final place.
WORKFLOW_CANDIDATES = (
    ROOT / "public-overlay" / ".github" / "workflows" / "release.yml",
    ROOT / ".github" / "workflows" / "release.yml",
)

WINDOWS_ONLY_MODULES = {
    "pystray._win32",
    "webview.platforms.edgechromium",
    "webview.platforms.winforms",
    "clr",
    "clr_loader",
    "pythonnet",
}


def _workflow_path() -> Path:
    for path in WORKFLOW_CANDIDATES:
        if path.is_file():
            return path
    pytest.skip("release workflow not found")


def _workflow_text() -> str:
    return _workflow_path().read_text(encoding="utf-8")


def _workflow() -> dict:
    return yaml.safe_load(_workflow_text())


# --- the spec, run against stand-ins -----------------------------------------------------------


class _Recorder:
    """Stand-in for a PyInstaller class: remembers how it was called."""

    def __init__(self, *args, **kwargs) -> None:
        self.args = args
        self.kwargs = kwargs
        self.binaries = list(kwargs.get("binaries", []))
        self.pure: list = []
        self.scripts: list = []
        self.datas = list(kwargs.get("datas", []))


class _Exe(_Recorder):
    pass


class _Collect(_Recorder):
    pass


class _Bundle(_Recorder):
    pass


def run_spec(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, platform: str,
             icons: tuple[str, ...] = ()) -> dict:
    """Execute the spec as ``platform`` in a scratch tree that holds only ``icons``; return its globals."""
    (tmp_path / "packaging").mkdir(exist_ok=True)
    for name in icons:
        (tmp_path / "packaging" / name).write_bytes(b"icon")

    # Licence files the spec copies into the app, found through the package metadata.
    pdfium = tmp_path / "meta" / "pypdfium2-1.0.dist-info" / "licenses"
    pdfium.mkdir(parents=True, exist_ok=True)
    (pdfium / "LICENSE").write_text("licence", encoding="utf-8")
    pystray = tmp_path / "meta" / "pystray-1.0.dist-info"
    pystray.mkdir(parents=True, exist_ok=True)
    for name in ("COPYING", "COPYING.LGPL"):
        (pystray / name).write_text("licence", encoding="utf-8")

    class FakeDistribution:
        version = "1.0"

        def locate_file(self, path):
            return tmp_path / "meta" / path

    monkeypatch.setattr(importlib.metadata, "distribution", lambda name: FakeDistribution())

    hooks = types.ModuleType("PyInstaller.utils.hooks")
    hooks.collect_data_files = lambda *a, **k: []
    hooks.collect_dynamic_libs = lambda *a, **k: []
    hooks.collect_submodules = lambda *a, **k: []
    utils = types.ModuleType("PyInstaller.utils")
    utils.hooks = hooks
    package = types.ModuleType("PyInstaller")
    package.utils = utils
    monkeypatch.setitem(sys.modules, "PyInstaller", package)
    monkeypatch.setitem(sys.modules, "PyInstaller.utils", utils)
    monkeypatch.setitem(sys.modules, "PyInstaller.utils.hooks", hooks)

    namespace = {
        "SPECPATH": str(tmp_path),
        "Analysis": _Recorder,
        "PYZ": _Recorder,
        "EXE": _Exe,
        "COLLECT": _Collect,
        "BUNDLE": _Bundle,
        "__name__": "refdiver_spec_under_test",
    }
    code = compile(SPEC.read_text(encoding="utf-8"), str(SPEC), "exec")
    with monkeypatch.context() as patch:
        patch.setattr(sys, "platform", platform)
        exec(code, namespace)  # noqa: S102 - our own spec file
    return namespace


def exes(namespace: dict) -> list[_Exe]:
    return [namespace["exe_windowed"], namespace["exe_console"]]


# --- parsing -------------------------------------------------------------------------------------


def test_spec_is_valid_python() -> None:
    ast.parse(SPEC.read_text(encoding="utf-8"), filename=str(SPEC))


def test_ps1_parses() -> None:
    shell = shutil.which("pwsh") or shutil.which("powershell")
    if shell is None:
        pytest.skip("no PowerShell on this machine")
    script = (
        "$errors = $null; "
        "[void][System.Management.Automation.Language.Parser]::ParseFile("
        f"'{BUILD_PS1}', [ref]$null, [ref]$errors); "
        "if ($errors) { $errors | ForEach-Object { $_.ToString() }; exit 1 }"
    )
    done = subprocess.run([shell, "-NoProfile", "-Command", script],
                          capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stdout + done.stderr


def _find_bash() -> str | None:
    """A bash that understands the paths of this machine (not the Windows WSL launcher)."""
    if sys.platform == "win32":
        git = shutil.which("git")
        if git:
            # git.exe sits in Git\cmd or Git\mingw64\bin; bash.exe in Git\bin.
            for parent in Path(git).resolve().parents[:3]:
                candidate = parent / "bin" / "bash.exe"
                if candidate.is_file():
                    return str(candidate)
        return None
    return shutil.which("bash")


def test_sh_parses_and_dry_run_changes_nothing() -> None:
    bash = _find_bash()
    if bash is None:
        pytest.skip("no usable bash on this machine")
    syntax = subprocess.run([bash, "-n", "build_desktop.sh"], cwd=ROOT,
                            capture_output=True, text=True, timeout=60)
    assert syntax.returncode == 0, syntax.stderr

    watched = [ROOT / "build", ROOT / "dist"]
    before = {p: p.stat().st_mtime_ns if p.exists() else None for p in watched}
    done = subprocess.run([bash, "build_desktop.sh", "--dry-run"], cwd=ROOT,
                          capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stdout + done.stderr
    out = done.stdout
    assert "Dry run: nothing was changed." in out
    assert "PyInstaller --noconfirm --clean" in out
    assert "refdiver-desktop.spec" in out
    assert "Built " not in out
    assert before == {p: p.stat().st_mtime_ns if p.exists() else None for p in watched}


def test_sh_rejects_unknown_option() -> None:
    bash = _find_bash()
    if bash is None:
        pytest.skip("no usable bash on this machine")
    done = subprocess.run([bash, "build_desktop.sh", "--no-such-option"], cwd=ROOT,
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 2
    assert "unknown argument" in done.stderr


def test_ps1_keeps_dry_run_switch() -> None:
    text = BUILD_PS1.read_text(encoding="utf-8")
    assert "[switch]$DryRun" in text
    assert "refdiver-desktop.spec" in text


# --- the spec on each platform -----------------------------------------------------------------


@pytest.mark.parametrize("platform", ["win32", "linux", "darwin"])
def test_spec_needs_no_icon_file(monkeypatch, tmp_path, platform) -> None:
    ns = run_spec(monkeypatch, tmp_path, platform, icons=())
    assert ns["ICON"] is None
    for exe in exes(ns):
        assert exe.kwargs.get("icon") is None
    bundle = ns.get("app")
    if platform == "darwin":
        assert bundle is not None and bundle.kwargs.get("icon") is None
    else:
        assert bundle is None


def test_spec_uses_icon_files_when_present(monkeypatch, tmp_path) -> None:
    icons = ("refdiver.ico", "refdiver.icns")
    win = run_spec(monkeypatch, tmp_path, "win32", icons=icons)
    assert win["ICON"] == str(tmp_path / "packaging" / "refdiver.ico")
    assert all(e.kwargs["icon"] == win["ICON"] for e in exes(win))
    mac = run_spec(monkeypatch, tmp_path, "darwin", icons=icons)
    assert mac["ICON"] == str(tmp_path / "packaging" / "refdiver.icns")
    assert mac["app"].kwargs["icon"] == mac["ICON"]
    linux = run_spec(monkeypatch, tmp_path, "linux", icons=icons)
    assert linux["ICON"] is None


@pytest.mark.parametrize("platform", ["win32", "linux", "darwin"])
def test_spec_hidden_imports_follow_the_platform(monkeypatch, tmp_path, platform) -> None:
    ns = run_spec(monkeypatch, tmp_path, platform)
    hidden = set(ns["hiddenimports"])
    # Common to every system.
    assert {"refdiver.pdfio_pdfium", "pypdfium2", "rapidocr_onnxruntime"} <= hidden
    if platform == "win32":
        assert WINDOWS_ONLY_MODULES <= hidden
    else:
        assert not (WINDOWS_ONLY_MODULES & hidden)
    if platform == "linux":
        assert {"pystray._xorg", "webview.platforms.gtk"} <= hidden
    if platform == "darwin":
        assert {"pystray._darwin", "webview.platforms.cocoa"} <= hidden


@pytest.mark.parametrize("platform", ["win32", "linux", "darwin"])
def test_spec_hidden_import_names_exist_in_the_installed_packages(monkeypatch, tmp_path, platform) -> None:
    """Every pystray / webview backend the spec names is a real module file (nothing invented)."""
    ns = run_spec(monkeypatch, tmp_path, platform)
    for package in ("pystray", "webview"):
        spec = importlib.util.find_spec(package)
        if spec is None or not spec.submodule_search_locations:
            pytest.skip(f"{package} is not installed")
        base = Path(next(iter(spec.submodule_search_locations)))
        for name in ns["hiddenimports"]:
            if name.startswith(package + "."):
                relative = Path(*name.split(".")[1:])
                assert (base / relative).with_suffix(".py").is_file(), name


@pytest.mark.parametrize("platform", ["win32", "linux", "darwin"])
def test_spec_keeps_licences_and_pystray_as_source(monkeypatch, tmp_path, platform) -> None:
    ns = run_spec(monkeypatch, tmp_path, platform)
    targets = {dest for _src, dest in ns["datas"]}
    assert "licenses/pypdfium2" in targets
    assert "licenses/pystray" in targets
    assert {"refdiver/templates", "refdiver/static", "refdiver/csl"} <= targets
    assert ns["a"].kwargs["module_collection_mode"] == {"pystray": "py"}


def test_spec_excludes_gi_and_xlib_only_off_linux(monkeypatch, tmp_path) -> None:
    for platform, excluded in (("win32", True), ("darwin", True), ("linux", False)):
        ns = run_spec(monkeypatch, tmp_path, platform)
        assert ("gi" in ns["excludes"]) is excluded
        assert ("Xlib" in ns["excludes"]) is excluded


@pytest.mark.parametrize("platform", ["win32", "linux", "darwin"])
def test_spec_executables_and_bundle(monkeypatch, tmp_path, platform) -> None:
    ns = run_spec(monkeypatch, tmp_path, platform)
    windowed, console = exes(ns)
    assert (windowed.kwargs["name"], windowed.kwargs["console"]) == ("refdiver", False)
    assert (console.kwargs["name"], console.kwargs["console"]) == ("refdiver-console", True)
    assert ns["coll"].kwargs["name"] == "refdiver"
    if platform == "darwin":
        bundle = ns["app"]
        assert bundle.kwargs["name"] == "refdiver.app"
        assert bundle.args == (ns["coll"],)
        # Unsigned and not notarised: nothing about signing in the bundle arguments.
        assert not {k for k in bundle.kwargs if "sign" in k or "entitlement" in k}


# --- the release workflow ----------------------------------------------------------------------


def test_workflow_parses_and_runs_only_on_version_tags() -> None:
    data = _workflow()
    triggers = data.get("on", data.get(True))  # YAML 1.1 reads a bare "on" as True
    assert triggers == {"push": {"tags": ["v*"]}}


def test_workflow_builds_on_the_three_systems_with_python_312_only() -> None:
    data = _workflow()
    build = data["jobs"]["build"]
    systems = {item["os"] for item in build["strategy"]["matrix"]["include"]}
    assert systems == {"windows-latest", "ubuntu-latest", "macos-latest"}
    text = _workflow_text()
    assert re.findall(r'python-version:\s*"?([\d.]+)"?', text) == ["3.12"]
    assert "x86_64" in text  # the comment saying why the macOS runner must stay arm64
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    assert "--only-binary" not in code  # proxy_tools has no wheel
    assert "-r requirements.txt -r requirements-build.txt" in text
    assert "build_desktop.ps1" in text and "build_desktop.sh" in text
    assert "--no-window" in text and "LICENSE" in text and "THIRD_PARTY_NOTICES.md" in text


def test_workflow_matrix_paths_match_what_the_spec_builds(monkeypatch, tmp_path) -> None:
    data = _workflow()
    exe_paths = {item["os"]: item["exe"] for item in data["jobs"]["build"]["strategy"]["matrix"]["include"]}
    win = run_spec(monkeypatch, tmp_path, "win32")
    mac = run_spec(monkeypatch, tmp_path, "darwin")
    console = win["exe_console"].kwargs["name"]
    assert exe_paths["windows-latest"] == f"dist/{win['coll'].kwargs['name']}/{console}.exe"
    assert exe_paths["ubuntu-latest"] == f"dist/{win['coll'].kwargs['name']}/{console}"
    assert exe_paths["macos-latest"] == f"dist/{mac['app'].kwargs['name']}/Contents/MacOS/{console}"


def test_workflow_creates_only_a_draft_release() -> None:
    data = _workflow()
    text = _workflow_text()
    commands = [line.strip() for line in text.splitlines() if "gh release" in line]
    assert len(commands) == 1 and commands[0].startswith("gh release create")
    assert "--draft" in text
    assert "--prerelease" not in text and "--latest" not in text
    assert "gh release edit" not in text and "gh release upload" not in text

    # Only the job that creates the release may write to the repository.
    assert data["permissions"] == {"contents": "read"}
    assert "permissions" not in data["jobs"]["build"]
    assert data["jobs"]["draft-release"]["permissions"] == {"contents": "write"}
    assert data["jobs"]["draft-release"]["needs"] == "build"


def test_workflow_uses_no_secret_but_the_github_token() -> None:
    text = _workflow_text()
    assert set(re.findall(r"secrets\.(\w+)", text)) == {"GITHUB_TOKEN"}
    assert "secrets:" not in text and "secrets[" not in text
    assert "pull_request_target" not in text


def test_workflow_has_no_signing_or_notarisation_commands() -> None:
    # The macOS disk image is made by build_dmg.sh (ad-hoc signature only, verified there).
    code = "\n".join(line for line in _workflow_text().splitlines() if not line.lstrip().startswith("#"))
    for word in ("codesign", "notarytool", "signtool", "productbuild", "pkgbuild", "hdiutil", "makensis"):
        assert word not in code.lower(), word
