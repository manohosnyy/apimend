from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

import jsonschema
import pytest
import yaml
from pydantic import ValidationError

from apimend.registry.ci import registry_manifests
from apimend.registry.json_schema import (
    SCHEMA_ID,
    SCHEMA_VERSION,
    manifest_json_schema,
    schema_text,
)
from apimend.registry.schema import Manifest

ROOT = Path(__file__).resolve().parents[2]
MANIFESTS = registry_manifests()


def _errors(document: Any) -> list[Any]:
    # YAML parses bare dates to `date`; JSON tooling sees ISO strings.
    instance = cast("dict[str, Any]", json.loads(json.dumps(document, default=str)))
    validator = jsonschema.Draft202012Validator(manifest_json_schema())
    return list(validator.iter_errors(instance))  # pyright: ignore[reportUnknownMemberType]


def test_checked_in_schema_is_current() -> None:
    assert (ROOT / "schemas/manifest-0.3.json").read_text(encoding="utf-8") == schema_text(), (
        "schemas/manifest-0.3.json is stale: "
        "run uv run apimend registry schema --out schemas/manifest-0.3.json"
    )


def test_schema_header() -> None:
    schema = manifest_json_schema()
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert schema["$id"] == SCHEMA_ID
    assert schema["title"] == "apimend migration manifest"


def test_schema_version_matches_manifest_format() -> None:
    pattern = manifest_json_schema()["properties"]["manifest"]["pattern"]
    assert pattern.startswith(r"^0\.3\.")
    assert SCHEMA_VERSION == "0.3"


@pytest.mark.parametrize("path", MANIFESTS, ids=lambda p: f"{p.parent.name}/{p.name}")
def test_every_registry_manifest_validates(path: Path) -> None:
    assert _errors(yaml.safe_load(path.read_text(encoding="utf-8"))) == []


def _github_manifest() -> dict[str, Any]:
    path = next(p for p in MANIFESTS if p.parent.name == "github")
    return cast("dict[str, Any]", yaml.safe_load(path.read_text(encoding="utf-8")))


def _extra_key(data: dict[str, Any]) -> None:
    data["surprise"] = 1


def _future_format(data: dict[str, Any]) -> None:
    data["manifest"] = "0.4.0"


def _no_release(data: dict[str, Any]) -> None:
    del data["release"]


@pytest.mark.parametrize("mutate", [_extra_key, _future_format, _no_release])
def test_schema_rejects_what_the_model_rejects(mutate: Any) -> None:
    data = _github_manifest()
    mutate(data)
    assert _errors(data)
    with pytest.raises(ValidationError):
        Manifest.model_validate(data)
