"""A small OpenAPI spec for a bundled manifest, so a scan of it needs no download."""

from __future__ import annotations

from typing import Any

from apimend.models import OperationRef, WebhookRef
from apimend.registry.schema import Manifest


def spec_for(manifest: Manifest) -> dict[str, Any]:
    """The operations and webhook events `manifest` targets, and nothing else."""
    servers = {"stripe": "https://api.stripe.com", "github": "https://api.github.com"}
    paths: dict[str, dict[str, Any]] = {}
    webhooks: dict[str, Any] = {}
    for change in manifest.changes:
        ref = change.target.ref
        if isinstance(ref, OperationRef):
            paths.setdefault(ref.path, {})[ref.method.lower()] = {"responses": {}}
        elif isinstance(ref, WebhookRef):
            webhooks[ref.event] = {"post": {"responses": {}}}
    return {
        "openapi": "3.1.0",
        "info": {"title": manifest.provider.name, "version": manifest.release.from_version},
        "servers": [{"url": servers[manifest.provider.id]}],
        "paths": paths,
        "webhooks": webhooks,
    }
