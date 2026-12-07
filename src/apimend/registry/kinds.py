"""Change kinds: the registry's own (`kinds.yaml`) and oasdiff's pinned check ids.

A manifest's `kind` is an oasdiff check id when oasdiff can see the change, else a
registry kind (manifest spec §1, §10). `oasdiff-checks.yaml` pins oasdiff's list at the
version apimend uses, so the collision check doesn't depend on what is installed.
"""

from __future__ import annotations

import functools
from collections.abc import Mapping
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from types import MappingProxyType
from typing import Literal, Self, TypeVar

import yaml
from pydantic import BaseModel, ConfigDict, ValidationError, model_validator

from apimend.errors import ManifestError
from apimend.models import Category, ChangeEvent, Fixability

_T = TypeVar("_T")

Group = Literal["behavioral", "webhooks", "auth", "lifecycle", "sdk"]


class Kind(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: str
    group: Group
    description: str
    default_category: Category
    max_fixability: Fixability | None
    example_ref: str | None = None
    deprecated: bool = False
    replaced_by: str | None = None

    @model_validator(mode="after")
    def _deprecated_names_its_replacement(self) -> Self:
        if self.deprecated and not self.replaced_by:
            raise ValueError(f"deprecated kind {self.kind!r} needs `replaced_by`")
        return self


class OasdiffCheck(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    level: Literal["error", "warning", "info"]
    description: str


class _KindsFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kinds: list[Kind]


class _ChecksFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    oasdiff_version: str
    checks: list[OasdiffCheck]


@dataclass(frozen=True)
class KindRegistry:
    registry_kinds: Mapping[str, Kind]
    oasdiff_checks: Mapping[str, OasdiffCheck]
    oasdiff_version: str

    def is_known(self, kind: str) -> bool:
        return kind in self.registry_kinds or kind in self.oasdiff_checks

    def registry_kind(self, kind: str) -> Kind | None:
        return self.registry_kinds.get(kind)


def _read(path: Path) -> object:
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise ManifestError(f"cannot read {path.name}: {exc}") from exc


def _unique(items: list[_T], key: str, name: str) -> dict[str, _T]:
    out: dict[str, _T] = {}
    for item in items:
        value: str = getattr(item, key)
        if value in out:
            raise ManifestError(f"{name}: duplicate entry {value!r}")
        out[value] = item
    return out


def _load(kinds_path: Path, checks_path: Path) -> KindRegistry:
    try:
        kinds_file = _KindsFile.model_validate(_read(kinds_path))
    except ValidationError as exc:
        raise ManifestError(f"invalid {kinds_path.name}: {exc}") from exc
    try:
        checks_file = _ChecksFile.model_validate(_read(checks_path))
    except ValidationError as exc:
        raise ManifestError(f"invalid {checks_path.name}: {exc}") from exc
    return KindRegistry(
        registry_kinds=MappingProxyType(_unique(kinds_file.kinds, "kind", kinds_path.name)),
        oasdiff_checks=MappingProxyType(_unique(checks_file.checks, "id", checks_path.name)),
        oasdiff_version=checks_file.oasdiff_version,
    )


@functools.cache
def load_kinds() -> KindRegistry:
    """The packaged `kinds.yaml` and `oasdiff-checks.yaml`, validated and cached."""
    package = resources.files("apimend.registry")
    with (
        resources.as_file(package / "kinds.yaml") as kinds_path,
        resources.as_file(package / "oasdiff-checks.yaml") as checks_path,
    ):
        return _load(kinds_path, checks_path)


def collisions(registry: KindRegistry) -> list[str]:
    """Registry kinds that are also oasdiff check ids (must be none)."""
    return sorted(set(registry.registry_kinds) & set(registry.oasdiff_checks))


def is_report_only(event: ChangeEvent) -> bool:
    """Whether no code change can fix `event`: the manifest says `report_only`, or the
    kind's ceiling does (manifest spec §11: the ceiling beats the manifest's `fixability`)."""
    if event.fixability == "report_only":
        return True
    kind = load_kinds().registry_kind(event.kind)
    return kind is not None and kind.max_fixability == "report_only"


def needs_admin(event: ChangeEvent) -> bool:
    """Whether `event` needs an admin outside the repo (manifest spec §11): a
    `report_only` change of a registry kind in group `auth`, such as a new credential
    scope. Other `report_only` changes (a rate limit, a manifest's "no code changes
    needed") need no admin."""
    if not is_report_only(event):
        return False
    kind = load_kinds().registry_kind(event.kind)
    return kind is not None and kind.group == "auth"
