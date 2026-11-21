"""Detection of test frameworks in a project workspace."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from velix_agent.test_runner.models import TestFramework


def find_workspace_python(workspace_root: Path) -> str:
    """Find the best python executable in or for the workspace."""
    for venv_name in [".venv", "venv"]:
        venv = workspace_root / venv_name
        if venv.is_dir():
            posix_bin = venv / "bin" / "python"
            win_bin = venv / "Scripts" / "python.exe"
            if posix_bin.exists():
                return str(posix_bin)
            if win_bin.exists():
                return str(win_bin)

    return shutil.which("python3") or shutil.which("python") or "python"


_find_workspace_python = find_workspace_python


def detect_test_framework(workspace_root: Path | str) -> tuple[TestFramework, list[str]]:
    """Inspect workspace root and return (TestFramework, default_command).

    Returns (TestFramework.UNKNOWN, []) if no framework is detected.
    """
    root = Path(workspace_root).resolve()
    if not root.is_dir():
        return TestFramework.UNKNOWN, []

    py_bin = _find_workspace_python(root)

    # 1. Pytest detection
    pytest_indicators = [
        root / "pytest.ini",
        root / "conftest.py",
        root / "tests",
        root / "test",
    ]
    if any(p.exists() for p in pytest_indicators):
        return TestFramework.PYTEST, [py_bin, "-m", "pytest"]

    pyproject = root / "pyproject.toml"
    if pyproject.is_file():
        try:
            content = pyproject.read_text(encoding="utf-8", errors="ignore")
            if "tool.pytest" in content or "pytest" in content:
                return TestFramework.PYTEST, [py_bin, "-m", "pytest"]
        except OSError:
            pass

    setup_cfg = root / "setup.cfg"
    if setup_cfg.is_file():
        try:
            content = setup_cfg.read_text(encoding="utf-8", errors="ignore")
            if "tool:pytest" in content or "[pytest]" in content:
                return TestFramework.PYTEST, [py_bin, "-m", "pytest"]
        except OSError:
            pass

    # 2. Python unittest detection
    has_test_files = False
    for item in root.glob("**/test*.py"):
        # Skip virtualenvs or node_modules
        rel = item.relative_to(root)
        parts = rel.parts
        if any(p in (".venv", "venv", "node_modules", ".git") for p in parts):
            continue
        has_test_files = True
        break

    if has_test_files:
        return TestFramework.UNITTEST, [py_bin, "-m", "unittest", "discover"]

    # 3. Node/NPM detection
    package_json = root / "package.json"
    if package_json.is_file():
        try:
            data = json.loads(package_json.read_text(encoding="utf-8", errors="ignore"))
            scripts = data.get("scripts", {})
            if "test" in scripts:
                return TestFramework.NPM, ["npm", "test"]
        except (OSError, json.JSONDecodeError):
            pass

    return TestFramework.UNKNOWN, []
