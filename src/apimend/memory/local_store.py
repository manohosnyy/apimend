"""Memory in `<repo>/.apimend/state.json` for local runs; the revision is a counter."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any, cast

from apimend.errors import MemoryConflictError, MemoryStoreError
from apimend.memory.store import Snapshot, parse_memory
from apimend.models import RepoMemory

CORRUPT = "corrupt"  # revision reported when the file's outer document is unreadable


class LocalStore:
    """Single-user store. Its compare-and-swap is best-effort: two processes can still
    race between the re-read in `save` and `os.replace`."""

    def __init__(self, path: Path) -> None:
        self._path = path

    async def load(self) -> Snapshot | None:
        return self._read()

    async def save(self, memory: RepoMemory, *, base: Snapshot | None) -> Snapshot:
        try:
            current = self._read()
        except MemoryStoreError as exc:
            # A corrupt file is replaceable only by a caller that read its revision.
            if exc.revision is None or base is None or base.revision != exc.revision:
                raise
            current_revision = exc.revision
        else:
            current_revision = current.revision if current is not None else None
        expected = base.revision if base is not None else None
        if current_revision != expected:
            raise MemoryConflictError(f"{self._path.name} changed since it was read")
        previous = current_revision if current_revision is not None else CORRUPT
        revision = (int(previous) if previous.isdigit() else 0) + 1
        document = {"revision": revision, "memory": memory.model_dump(mode="json")}
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self._path.parent, prefix=".state-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(document, indent=2) + "\n")
            os.replace(tmp, self._path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        return Snapshot(memory, str(revision))

    def _read(self) -> Snapshot | None:
        try:
            text = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except (OSError, UnicodeDecodeError) as exc:
            raise MemoryStoreError(f"{self._path.name} could not be read") from exc
        try:
            document = cast(dict[str, Any], json.loads(text))
            revision = document["revision"]
            memory_doc = document["memory"]
        except (ValueError, KeyError, TypeError) as exc:
            raise MemoryStoreError(
                f"{self._path.name} is not a memory file", revision=CORRUPT
            ) from exc
        if not isinstance(revision, int) or isinstance(revision, bool) or revision < 0:
            raise MemoryStoreError(f"{self._path.name} has an invalid revision", revision=CORRUPT)
        try:
            memory = parse_memory(json.dumps(memory_doc))
        except MemoryStoreError as exc:
            raise MemoryStoreError(str(exc), revision=str(revision)) from exc
        return Snapshot(memory, str(revision))
