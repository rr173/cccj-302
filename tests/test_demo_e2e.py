"""Opt-in subprocess test that runs the full restart/recovery demo.

Skipped by default so ``pytest -q`` stays fast. Run explicitly with::

    RUN_DEMO_E2E=1 python3 -m pytest tests/test_demo_e2e.py -q
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_DEMO_E2E") != "1",
    reason="set RUN_DEMO_E2E=1 to run the subprocess end-to-end demo",
)


def test_demo_orders_script_passes():
    proc = subprocess.run(
        [sys.executable, str(ROOT / "demo_orders.py")],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=240,
    )
    assert proc.returncode == 0, proc.stdout[-4000:] + proc.stderr[-4000:]
    assert "演示完成：所有断言通过" in proc.stdout


def test_demo_recall_script_passes():
    proc = subprocess.run(
        [sys.executable, str(ROOT / "demo_recall.py")],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=240,
    )
    assert proc.returncode == 0, proc.stdout[-4000:] + proc.stderr[-4000:]
    assert "召回演示完成：所有断言通过" in proc.stdout
