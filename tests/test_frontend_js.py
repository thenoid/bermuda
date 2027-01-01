"""Run the live map's dependency-free JavaScript tests when Node is installed."""

import shutil
import subprocess
from pathlib import Path

import pytest


def test_frontend_js() -> None:
    """Include the same Node tests that contributors can run independently."""
    if not (node := shutil.which("node")):
        pytest.skip("Node is unavailable")
    subprocess.run([node, "--test", "tests/frontend/"], cwd=Path(__file__).parents[1], check=True, timeout=5)
