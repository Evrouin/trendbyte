"""Tests for scripts/incident.py (mocked gh) and the workflow wiring."""

from __future__ import annotations

import importlib.util
import json
import subprocess
from collections.abc import Sequence
from pathlib import Path
from types import ModuleType

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
URL = "https://github.com/o/r/actions/runs/1"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("incident", ROOT / "scripts" / "incident.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


incident = _load()


class FakeGh:
    def __init__(self, open_issues: list[dict] | None = None, label_exists: bool = False) -> None:
        self.open_issues = open_issues or []
        self.label_exists = label_exists
        self.calls: list[list[str]] = []

    def __call__(self, args: Sequence[str]) -> str:
        self.calls.append(list(args))
        if args[:2] == ["label", "create"] and self.label_exists:
            raise subprocess.CalledProcessError(
                1, ["gh"], stderr='label with name "incident" already exists'
            )
        if args[:2] == ["issue", "list"]:
            return json.dumps(self.open_issues)
        return ""

    def verbs(self) -> list[str]:
        return [" ".join(c[:2]) for c in self.calls]


def test_open_creates_issue_when_none_open() -> None:
    gh = FakeGh()
    assert incident.main(["open", "--workflow", "daily", "--run-url", URL], gh) == 0
    assert gh.verbs() == ["issue list", "label create", "issue create"]
    create = gh.calls[-1]
    assert create[create.index("--title") + 1] == "incident: daily failing"
    assert create[create.index("--label") + 1] == "incident"
    assert URL in create[create.index("--body") + 1]


def test_open_ignores_existing_label() -> None:
    gh = FakeGh(label_exists=True)
    assert incident.main(["open", "--workflow", "daily", "--run-url", URL], gh) == 0
    assert gh.verbs()[-1] == "issue create"


def test_open_propagates_other_label_errors() -> None:
    class Boom(FakeGh):
        def __call__(self, args: Sequence[str]) -> str:
            if args[:2] == ["label", "create"]:
                raise subprocess.CalledProcessError(1, ["gh"], stderr="HTTP 403")
            return super().__call__(args)

    assert incident.main(["open", "--workflow", "daily", "--run-url", URL], Boom()) == 1


def test_open_comments_when_issue_exists() -> None:
    gh = FakeGh([{"number": 7, "title": "incident: daily failing"}])
    incident.main(["open", "--workflow", "daily", "--run-url", URL], gh)
    assert gh.verbs() == ["issue list", "issue comment"]
    assert gh.calls[-1][2] == "7"
    assert URL in gh.calls[-1][-1]


def test_other_workflow_issue_is_not_matched() -> None:
    gh = FakeGh([{"number": 3, "title": "incident: weekly failing"}])
    incident.main(["open", "--workflow", "daily", "--run-url", URL], gh)
    assert gh.verbs()[-1] == "issue create"


def test_resolve_comments_and_closes() -> None:
    gh = FakeGh([{"number": 7, "title": "incident: daily failing"}])
    assert incident.main(["resolve", "--workflow", "daily", "--run-url", URL], gh) == 0
    assert gh.verbs() == ["issue list", "issue close"]
    close = gh.calls[-1]
    assert close[2] == "7"
    assert URL in close[close.index("--comment") + 1]


def test_resolve_noop_when_none_open() -> None:
    gh = FakeGh()
    assert incident.main(["resolve", "--workflow", "daily", "--run-url", URL], gh) == 0
    assert gh.verbs() == ["issue list"]


@pytest.mark.parametrize("name", ["daily", "weekly", "train", "backfill"])
def test_workflow_alerts_wired(name: str) -> None:
    doc = yaml.safe_load((ROOT / ".github" / "workflows" / f"{name}.yml").read_text())
    (job,) = doc["jobs"].values()
    assert job["permissions"]["issues"] == "write"
    assert job["permissions"]["contents"] == "read"
    steps = job["steps"]
    opens = [s for s in steps if s.get("if") == "failure()"]
    resolves = [s for s in steps if s.get("if") == "success()"]
    assert len(opens) == 1 and len(resolves) == 1
    assert steps[-2:] == [opens[0], resolves[0]]
    for step, action in ((opens[0], "open"), (resolves[0], "resolve")):
        assert step["env"]["GH_TOKEN"] == "${{ github.token }}"
        run = step["run"].replace('"', "")
        assert f"scripts/incident.py {action} --workflow {name}" in run
        assert (
            "${{ github.server_url }}/${{ github.repository }}/actions/runs/${{ github.run_id }}"
            in run
        )


@pytest.mark.parametrize("path", sorted((ROOT / ".github" / "workflows").glob("*.yml")))
def test_all_workflows_are_valid_yaml(path: Path) -> None:
    assert yaml.safe_load(path.read_text())["jobs"]
