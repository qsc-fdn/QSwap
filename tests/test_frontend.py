"""Run the Node front-end tests as part of the pytest suite."""
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_frontend_js_logic():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    res = subprocess.run(
        [node, "--test", str(ROOT / "tests" / "test_frontend.mjs")],
        capture_output=True, text=True, cwd=ROOT, timeout=60)
    assert res.returncode == 0, res.stdout + res.stderr
