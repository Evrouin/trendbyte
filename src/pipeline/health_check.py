"""Daily health check: print a report, exit 1 on problems."""

from __future__ import annotations

import os
import sys

import psycopg

from src.ml.health import (
    DEFAULT_REQUIRED_SOURCES,
    collect_health,
    evaluate_health,
    health_warnings,
)


def _required_sources() -> tuple[str, ...]:
    raw = os.environ.get("REQUIRED_SOURCES", "")
    parsed = tuple(s.strip() for s in raw.split(",") if s.strip())
    return parsed or DEFAULT_REQUIRED_SOURCES


def main() -> int:
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        health = collect_health(conn)
    problems = evaluate_health(health, required_sources=_required_sources())
    warnings = health_warnings(health)

    models = ", ".join(f"{m['name']} v{m['version']}" for m in health["active_models"]) or "none"
    print(f"active models: {models}")
    print(f"junk share: {health['junk']['share']:.1%}")
    print(f"candidate aliases: {health['candidate_aliases']['total']}")
    print(f"migrations: {health['migrations']['applied']}/{health['migrations']['latest_file']}")
    print(f"daily stats last day: {health['daily_stats']['last_day']}")
    for source, age in sorted(health["source_silence_days"].items()):
        print(f"  {source}: last mention {age}d ago")
    for w in warnings:
        print(f"WARNING: {w}")
    for p in problems:
        print(f"PROBLEM: {p}")
    print("OK" if not problems else f"FAILED: {len(problems)} problem(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
