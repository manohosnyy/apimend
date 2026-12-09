"""Load migration manifests from disk. (Remote registries arrive in a later slice.)"""

from __future__ import annotations

from importlib import resources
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


def registry_manifests() -> list[Path]:
    """The manifests shipped in the package (`registry/providers/<provider>/*.yaml`)."""
    root = Path(str(resources.files("apimend.registry") / "providers"))
    return sorted(root.glob("*/*.yaml"))


def registry_ids() -> dict[str, Path]:
    """Registry id (`<provider dir>/<file stem>`) -> the packaged manifest file."""
    return {f"{path.parent.name}/{path.stem}": path for path in registry_manifests()}


def resolve_manifest(value: str, *, cwd: Path | None = None) -> Path:
    """Turn a `--manifest` value into a file: an existing file wins, else a registry id.

    Ids are only looked up as dict keys; the value is never joined onto a package path.
    """
    candidate = (cwd or Path.cwd()) / value
    if candidate.is_file():
        return candidate.resolve()
    if candidate.exists():
        raise ManifestError(f"manifest {value} is not a file")
    ids = registry_ids()
    if value in ids:
        return ids[value]
    raise ManifestError(
        f"no manifest file {value} and no registry manifest with that id; "
        f"known ids: {', '.join(sorted(ids))}"
    )
