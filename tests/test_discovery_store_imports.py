"""Desktop on Windows imports the saved-check store, so it must import there."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_the_store_imports_without_unix_only_modules():
    code = (
        "import sys\n"
        "for name in ('grp', 'pwd', 'fcntl', 'resource'):\n"
        "    sys.modules[name] = None  # an import of it now fails, as on Windows\n"
        "import inkly.discovery.store\n"
        "import inkly.gaussian.tensor\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
