"""Render runs migrations before each deploy, using a module that exists."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import yaml

RENDER = Path(__file__).resolve().parents[1] / "render.yaml"


def _api_service() -> dict:
    services = yaml.safe_load(RENDER.read_text())["services"]
    return next(s for s in services if s["name"] == "trendbyte-api")


def test_predeploy_runs_migrations() -> None:
    cmd = _api_service()["preDeployCommand"]
    assert cmd == "python -m src.infra.migrate"
    assert importlib.util.find_spec(cmd.split()[-1]) is not None


def test_predeploy_has_required_env() -> None:
    keys = {e["key"] for e in _api_service()["envVars"]}
    assert {"DATABASE_URL", "GITHUB_TOKEN"} <= keys
