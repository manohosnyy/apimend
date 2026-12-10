"""The manifest JSON Schema, generated from the Pydantic model (manifest spec §9).

The model and `registry check` stay the authority: the schema cannot express the
model validators or the registry CI rules. It exists for editors and non-Python tooling.
"""

from __future__ import annotations

import json
from typing import Any, Final

from apimend.registry.schema import Manifest

SCHEMA_VERSION: Final = "0.3"
SCHEMA_ID: Final = (
    "https://raw.githubusercontent.com/manohosnyy/apimend/main/schemas/manifest-0.3.json"
)
_DRAFT: Final = "https://json-schema.org/draft/2020-12/schema"
_TITLE: Final = "apimend migration manifest"


def manifest_json_schema() -> dict[str, Any]:
    generated = Manifest.model_json_schema(by_alias=True, mode="validation")
    generated.pop("title", None)
    return {"$schema": _DRAFT, "$id": SCHEMA_ID, "title": _TITLE, **generated}


def schema_text() -> str:
    """The exact content of `schemas/manifest-<version>.json`."""
    return json.dumps(manifest_json_schema(), indent=2, ensure_ascii=False) + "\n"
