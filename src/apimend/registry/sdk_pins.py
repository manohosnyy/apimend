"""The bundled `sdk-pins.yaml`: the API version each release of an SDK sends by default."""

from __future__ import annotations

import functools
from importlib import resources

import yaml
from pydantic import BaseModel, ConfigDict, ValidationError

from apimend.errors import ManifestError
from apimend.tools.sdk_versions import SdkPins


class _PinsFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sdks: tuple[SdkPins, ...]


def parse_sdk_pins(text: str) -> tuple[SdkPins, ...]:
    try:
        sdks = _PinsFile.model_validate(yaml.safe_load(text)).sdks
    except (yaml.YAMLError, ValidationError) as exc:
        raise ManifestError(f"invalid sdk-pins.yaml: {exc}") from exc
    if len({s.provider for s in sdks}) != len(sdks):
        raise ManifestError("invalid sdk-pins.yaml: a provider is listed twice")
    return sdks


@functools.cache
def load_sdk_pins() -> tuple[SdkPins, ...]:
    """The packaged table, validated and cached. Never fetched: see `scripts/`."""
    path = resources.files("apimend.registry") / "sdk-pins.yaml"
    try:
        return parse_sdk_pins(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as exc:
        raise ManifestError(f"cannot read sdk-pins.yaml: {exc}") from exc
