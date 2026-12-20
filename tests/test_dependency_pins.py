"""ML libraries are pinned so CI, Render and model training use identical versions.

Models in model_registry are pickled with scikit-learn; loading them under another
version can warn or behave differently, and newer numpy stubs break mypy.
"""

from __future__ import annotations

import importlib.metadata as md
import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PINNED = ("scikit-learn", "scipy", "joblib", "numpy")


def _deps() -> dict[str, str]:
    deps = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["dependencies"]
    return dict(re.match(r"([A-Za-z0-9_.-]+)\s*(.*)", d).groups() for d in deps)  # type: ignore[union-attr]


def test_ml_libraries_are_exactly_pinned() -> None:
    deps = _deps()
    for name in PINNED:
        assert deps[name].startswith("=="), f"{name} must be pinned with =="


def test_requirements_match_pyproject() -> None:
    deps = _deps()
    req = dict(line.split("==") for line in (ROOT / "requirements.txt").read_text().split() if line)
    for name in PINNED:
        assert req[name] == deps[name].removeprefix("==")


def test_installed_versions_match_pins() -> None:
    deps = _deps()
    for name in PINNED:
        assert md.version(name) == deps[name].removeprefix("==")
