#!/usr/bin/env python3
"""Run persistent UX contracts and actual browser checks; never silently skip."""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for suite in ("tests", "tests/e2e"):
    result = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", suite], cwd=ROOT)
    if result.returncode:
        sys.exit(result.returncode)
