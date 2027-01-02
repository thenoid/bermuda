"""Run the live map's dependency-free JavaScript tests when Node is installed."""

import shutil
import subprocess
from pathlib import Path

import pytest


def test_frontend_js() -> None:
    """Include the same Node tests that contributors can run independently."""
    if not (node := shutil.which("node")):
        pytest.skip("Node is unavailable")
    # Name each file: older Node versions (such as CI's) do not accept a directory here.
    tests = sorted(str(path) for path in (Path(__file__).parent / "frontend").glob("*.test.mjs"))
    assert tests, "no frontend tests found"
    subprocess.run([node, "--test", *tests], check=True, timeout=30)
