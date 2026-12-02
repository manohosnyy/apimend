"""Load an OpenAPI document into an index of its servers and operations."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

import yaml
from pydantic import BaseModel, ConfigDict

from apimend.errors import ToolError
from apimend.models import OperationRef

HTTP_METHODS = frozenset({"get", "put", "post", "delete", "options", "head", "patch", "trace"})


class SpecIndex(BaseModel):
    """What the resolver needs from a spec: absolute server URLs and operations."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    servers: tuple[str, ...]
    operations: frozenset[OperationRef]

    @property
    def paths(self) -> frozenset[str]:
        return frozenset(op.path for op in self.operations)

    @classmethod
    def from_document(cls, doc: Mapping[str, Any]) -> SpecIndex:
        servers: list[str] = []
        for server in _as_list(doc.get("servers")):
            url = (
                cast(Mapping[Any, Any], server).get("url") if isinstance(server, Mapping) else None
            )
            # Server variables (`https://{region}.x`) can never match a literal URL.
            if isinstance(url, str) and url.startswith(("http://", "https://")) and "{" not in url:
                servers.append(url.rstrip("/"))

        operations: set[OperationRef] = set()
        paths = doc.get("paths")
        if isinstance(paths, Mapping):
            for path, item in cast(Mapping[Any, Any], paths).items():
                if not isinstance(path, str) or not isinstance(item, Mapping):
                    continue
                for key in cast(Mapping[Any, Any], item):
                    if isinstance(key, str) and key.lower() in HTTP_METHODS:
                        operations.add(OperationRef(method=key, path=path))
        return cls(servers=tuple(servers), operations=frozenset(operations))


def _as_list(value: object) -> list[Any]:
    return cast(list[Any], value) if isinstance(value, list) else []


def load_spec_document(path: Path) -> dict[str, Any]:
    """Read a JSON or YAML OpenAPI document. Raises `ToolError` naming the file."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ToolError(f"cannot read OpenAPI spec {path}: {exc}") from exc
    try:
        doc: object = (
            yaml.safe_load(text) if path.suffix.lower() in {".yaml", ".yml"} else json.loads(text)
        )
    except (json.JSONDecodeError, yaml.YAMLError) as exc:
        raise ToolError(f"cannot parse OpenAPI spec {path}: {exc}") from exc
    if not isinstance(doc, Mapping) or not isinstance(
        cast(Mapping[Any, Any], doc).get("paths"), Mapping
    ):
        raise ToolError(f"OpenAPI spec {path} has no `paths` object")
    return dict(cast(Mapping[str, Any], doc))


def load_spec(path: Path) -> SpecIndex:
    """Read a JSON or YAML OpenAPI document into a `SpecIndex`."""
    return SpecIndex.from_document(load_spec_document(path))
