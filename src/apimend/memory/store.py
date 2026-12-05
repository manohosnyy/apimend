"""The memory store contract: load a snapshot, save with compare-and-swap."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from pydantic import ValidationError

from apimend.errors import MemoryStoreError
from apimend.models import RepoMemory


@dataclass(frozen=True)
class Snapshot:
    """Memory plus the store revision it was read at (the compare-and-swap token)."""

    memory: RepoMemory
    revision: str


class MemoryStore(Protocol):
    async def load(self) -> Snapshot | None:
        """The stored memory, or None if nothing has been saved yet."""
        ...

    async def save(self, memory: RepoMemory, *, base: Snapshot | None) -> Snapshot:
        """Write `memory` if the store is still at `base`; `MemoryConflictError` if not."""
        ...


def parse_memory(text: str) -> RepoMemory:
    """Parse stored memory JSON. The single place a future version migration goes."""
    try:
        return RepoMemory.model_validate_json(text)
    except ValidationError as exc:
        raise MemoryStoreError(f"memory is invalid: {_summary(exc)}") from exc


def _summary(exc: ValidationError) -> str:
    """Error locations and types only, so stored text never reaches an exception."""
    return "; ".join(
        f"{'.'.join(str(p) for p in e['loc']) or '<root>'}: {e['type']}" for e in exc.errors()
    )
