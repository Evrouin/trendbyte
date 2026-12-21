"""Open or resolve a per-workflow incident issue through the `gh` CLI.

    python scripts/incident.py open --workflow NAME --run-url URL
    python scripts/incident.py resolve --workflow NAME --run-url URL

Needs GH_TOKEN (or a logged-in gh) with `issues: write`. Stdlib only.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Callable, Sequence

LABEL = "incident"
LABEL_COLOR = "d73a4a"

Runner = Callable[[Sequence[str]], str]


def run_gh(args: Sequence[str]) -> str:
    """Run `gh` and return stdout; raise CalledProcessError (with stderr) on failure."""
    proc = subprocess.run(["gh", *args], capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise subprocess.CalledProcessError(
            proc.returncode, ["gh", *args], output=proc.stdout, stderr=proc.stderr
        )
    return proc.stdout


def title_for(workflow: str) -> str:
    return f"incident: {workflow} failing"


def ensure_label(runner: Runner) -> None:
    try:
        runner(
            [
                "label",
                "create",
                LABEL,
                "--color",
                LABEL_COLOR,
                "--description",
                "Failing scheduled workflow",
            ]
        )
    except subprocess.CalledProcessError as e:
        if "already exists" not in (e.stderr or ""):
            raise


def find_open_issue(runner: Runner, workflow: str) -> int | None:
    out = runner(
        [
            "issue",
            "list",
            "--label",
            LABEL,
            "--state",
            "open",
            "--search",
            f'"{title_for(workflow)}" in:title',
            "--json",
            "number,title",
            "--limit",
            "100",
        ]
    )
    for issue in json.loads(out or "[]"):
        if issue["title"] == title_for(workflow):
            return int(issue["number"])
    return None


def open_incident(runner: Runner, workflow: str, run_url: str) -> str:
    number = find_open_issue(runner, workflow)
    if number is not None:
        runner(["issue", "comment", str(number), "--body", f"Failed again: {run_url}"])
        return f"commented on #{number}"
    ensure_label(runner)
    runner(
        [
            "issue",
            "create",
            "--title",
            title_for(workflow),
            "--label",
            LABEL,
            "--body",
            f"The `{workflow}` workflow failed: {run_url}\n\n"
            "This issue closes automatically after the next successful run.",
        ]
    )
    return "created incident"


def resolve_incident(runner: Runner, workflow: str, run_url: str) -> str:
    number = find_open_issue(runner, workflow)
    if number is None:
        return "no open incident"
    runner(
        [
            "issue",
            "close",
            str(number),
            "--comment",
            f"Resolved: the next run succeeded: {run_url}",
        ]
    )
    return f"closed #{number}"


def main(argv: Sequence[str] | None = None, runner: Runner = run_gh) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["open", "resolve"])
    parser.add_argument("--workflow", required=True)
    parser.add_argument("--run-url", required=True)
    args = parser.parse_args(argv)
    action = open_incident if args.action == "open" else resolve_incident
    try:
        print(action(runner, args.workflow, args.run_url))
    except subprocess.CalledProcessError as e:
        print(f"gh failed: {e.stderr or e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
