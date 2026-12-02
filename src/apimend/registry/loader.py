"""Load migration manifests from disk. (Remote registries arrive in a later slice.)"""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import ValidationError

from apimend.errors import ManifestError
from apimend.registry.schema import Manifest


def _describe(exc: ValidationError) -> str:
    return "; ".join(
        f"{'.'.join(str(part) for part in err['loc']) or '<root>'}: {err['msg']}"
        for err in exc.errors()
    )


def load_manifest(path: Path) -> Manifest:
    """Read and validate one manifest file. Raises `ManifestError` naming the file."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ManifestError(f"cannot read manifest {path}: {exc}") from exc
    try:
        data: object = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ManifestError(f"manifest {path} is not valid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise ManifestError(f"manifest {path} must be a YAML mapping at the top level")
    try:
        return Manifest.model_validate(data)
    except ValidationError as exc:
        raise ManifestError(f"invalid manifest {path}: {_describe(exc)}") from exc
