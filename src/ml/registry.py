"""Postgres-backed model registry.

Models live in the ``model_registry`` table. Training saves a new version,
``should_promote`` decides whether it beats the active model and baselines,
and consumers call ``load_active`` (cached per process).
"""

from __future__ import annotations

import argparse
import io
import json
import sys
import tarfile
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import joblib
import psycopg
from psycopg.types.json import Jsonb


@dataclass(frozen=True)
class ModelInfo:
    """Registry row metadata (no artifact bytes)."""

    name: str
    version: int
    created_at: datetime | None
    metrics: dict[str, Any]
    params: dict[str, Any]
    artifact_format: str
    is_active: bool
    notes: str | None


@dataclass(frozen=True)
class RegisteredModel(ModelInfo):
    """Registry row including the serialized artifact."""

    artifact: bytes = b""


_INFO_COLS = "name, version, created_at, metrics, params, artifact_format, is_active, notes"


def to_jsonable(value: Any) -> Any:
    """Recursively coerce numpy scalars/arrays so the value is JSON-serializable."""
    if isinstance(value, dict):
        return {str(k): to_jsonable(v) for k, v in value.items()}
    if isinstance(value, list | tuple | set):
        return [to_jsonable(v) for v in value]
    if hasattr(value, "tolist") and hasattr(value, "dtype"):  # numpy scalar / array
        return to_jsonable(value.tolist())
    if isinstance(value, bool | int | float | str) or value is None:
        return value
    if hasattr(value, "item"):
        return value.item()
    return str(value)


def should_promote(
    candidate_metrics: dict[str, Any],
    active_metrics: dict[str, Any] | None,
    baselines: Sequence[dict[str, Any]],
    key: str,
    higher_is_better: bool = True,
) -> bool:
    """True only if the candidate beats the active model and every baseline on ``key``.

    Ties do not count as beating. A missing active model (None or lacking
    ``key``) is beaten by any candidate that has the metric.
    """
    if key not in candidate_metrics:
        return False
    sign = 1.0 if higher_is_better else -1.0
    cand = sign * float(candidate_metrics[key])
    if active_metrics and key in active_metrics and cand <= sign * float(active_metrics[key]):
        return False
    return all(key not in base or cand > sign * float(base[key]) for base in baselines)


def dump_joblib(obj: Any) -> bytes:
    buf = io.BytesIO()
    joblib.dump(obj, buf)
    return buf.getvalue()


def load_joblib(data: bytes) -> Any:
    return joblib.load(io.BytesIO(data))


def pack_dir(path: str | Path) -> bytes:
    """Tar+gzip a directory (contents at the archive root)."""
    src = Path(path)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for item in sorted(src.iterdir()):
            tar.add(item, arcname=item.name)
    return buf.getvalue()


def unpack_dir(data: bytes, dest: str | Path) -> Path:
    """Extract an archive made by ``pack_dir`` into ``dest``."""
    out = Path(dest)
    out.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        tar.extractall(out, filter="data")
    return out


def _info(row: tuple[Any, ...]) -> ModelInfo:
    return ModelInfo(*row)


class ModelRegistry:
    def __init__(self, database_url: str) -> None:
        self.database_url = database_url
        self._cache: dict[tuple[str, int], RegisteredModel] = {}
        self._lock = threading.Lock()

    def _connect(self) -> psycopg.Connection[tuple[Any, ...]]:
        return psycopg.connect(self.database_url)

    def save(
        self,
        name: str,
        artifact: bytes,
        artifact_format: str,
        metrics: dict[str, Any],
        params: dict[str, Any] | None = None,
        notes: str | None = None,
    ) -> int:
        """Store a new inactive version and return its version number."""
        with self._connect() as conn:
            # Serialize concurrent saves of the same name.
            conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (name,))
            row = conn.execute(
                "SELECT COALESCE(MAX(version), 0) + 1 FROM model_registry WHERE name = %s",
                (name,),
            ).fetchone()
            version = int(row[0]) if row else 1
            conn.execute(
                "INSERT INTO model_registry"
                " (name, version, metrics, params, artifact, artifact_format, notes)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (
                    name,
                    version,
                    Jsonb(to_jsonable(metrics)),
                    Jsonb(to_jsonable(params or {})),
                    artifact,
                    artifact_format,
                    notes,
                ),
            )
        return version

    def promote(self, name: str, version: int) -> None:
        """Make ``version`` the only active version of ``name``."""
        with self._connect() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (name,))
            exists = conn.execute(
                "SELECT 1 FROM model_registry WHERE name = %s AND version = %s",
                (name, version),
            ).fetchone()
            if not exists:
                raise ValueError(f"no such model: {name} v{version}")
            conn.execute(
                "UPDATE model_registry SET is_active = FALSE WHERE name = %s AND is_active",
                (name,),
            )
            conn.execute(
                "UPDATE model_registry SET is_active = TRUE WHERE name = %s AND version = %s",
                (name, version),
            )

    def _fetch(self, where: str, args: tuple[Any, ...]) -> RegisteredModel | None:
        with self._connect() as conn:
            row = conn.execute(
                f"SELECT {_INFO_COLS}, artifact FROM model_registry WHERE {where}",  # noqa: S608
                args,
            ).fetchone()
        if row is None:
            return None
        info = _info(row[:-1])
        return RegisteredModel(**vars(info), artifact=bytes(row[-1]))

    def get_active(self, name: str) -> RegisteredModel | None:
        return self._fetch("name = %s AND is_active", (name,))

    def get(self, name: str, version: int) -> RegisteredModel | None:
        return self._fetch("name = %s AND version = %s", (name, version))

    def list_versions(self, name: str) -> list[ModelInfo]:
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT {_INFO_COLS} FROM model_registry WHERE name = %s"  # noqa: S608
                " ORDER BY version DESC",
                (name,),
            ).fetchall()
        return [_info(r) for r in rows]

    def active_version(self, name: str) -> int | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT version FROM model_registry WHERE name = %s AND is_active",
                (name,),
            ).fetchone()
        return int(row[0]) if row else None

    def load_active(self, name: str) -> RegisteredModel | None:
        """Active model, cached by (name, version).

        Each call does one cheap version lookup, so a promotion is picked up
        while the artifact is only downloaded once per version.
        """
        version = self.active_version(name)
        if version is None:
            return None
        key = (name, version)
        with self._lock:
            cached = self._cache.get(key)
        if cached is not None:
            return cached
        model = self.get(name, version)
        if model is not None:
            with self._lock:
                self._cache[key] = model
        return model

    def clear_cache(self) -> None:
        with self._lock:
            self._cache.clear()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m src.ml.registry")
    sub = parser.add_subparsers(dest="command", required=True)
    p_list = sub.add_parser("list", help="list versions of a model")
    p_list.add_argument("name")
    p_promote = sub.add_parser("promote", help="activate a version")
    p_promote.add_argument("name")
    p_promote.add_argument("version", type=int)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    import os

    args = build_parser().parse_args(argv)
    url = os.environ.get("DATABASE_URL")
    if not url:
        print("DATABASE_URL is not set", file=sys.stderr)
        return 2
    registry = ModelRegistry(url)
    if args.command == "list":
        for info in registry.list_versions(args.name):
            flag = "*" if info.is_active else " "
            print(f"{flag} v{info.version} {info.artifact_format} {json.dumps(info.metrics)}")
    else:
        registry.promote(args.name, args.version)
        print(f"promoted {args.name} v{args.version}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
