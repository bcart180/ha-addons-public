"""Run the Node UI suites under pytest so CI and the box run them together."""
from __future__ import annotations

import pathlib
import shutil
import subprocess

import pytest

TESTS = pathlib.Path(__file__).resolve().parent


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
@pytest.mark.parametrize("name", ["test_transcript_polish.js", "test_transcript_ui.js"])
def test_js_suite(name):
    proc = subprocess.run(["node", str(TESTS / name)], capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr or proc.stdout
