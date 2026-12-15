"""Runs ``scripts/smoke_desktop.py`` against the built exe; opt-in (``REFDIVER_SMOKE=1``)."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
EXE = REPO / "dist" / "refdiver" / "refdiver-console.exe"

pytestmark = pytest.mark.skipif(
    os.environ.get("REFDIVER_SMOKE") != "1" or not EXE.exists(),
    reason="set REFDIVER_SMOKE=1 and build dist\\refdiver to run the frozen-exe smoke test",
)


def test_frozen_exe_smoke() -> None:
    done = subprocess.run([sys.executable, str(REPO / "scripts" / "smoke_desktop.py")],
                          capture_output=True, text=True, timeout=600)
    assert done.returncode == 0, done.stdout + done.stderr
