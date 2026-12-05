"""Memory on an orphan branch of the repo, updated by non-forced ref moves (CAS)."""

from __future__ import annotations

from apimend.errors import GitHubContentError, MemoryStoreError
from apimend.memory.store import Snapshot, parse_memory
from apimend.models import RepoMemory
from apimend.tools.github import GitHubClient

MEMORY_FILE = "memory.json"


class BranchStore:
    def __init__(self, gh: GitHubClient, *, run_id: str, branch: str = "apimend/state") -> None:
        self._gh = gh
        self._run_id = run_id
        self._branch = branch

    async def load(self) -> Snapshot | None:
        sha = await self._gh.get_ref(self._branch)
        if sha is None:
            return None
        try:
            text = await self._gh.read_file(MEMORY_FILE, sha)
        except GitHubContentError as exc:
            # A directory, a file over 1 MB or bad base64: unreadable, so the run rebuilds
            # and the next save replaces it on top of `sha`.
            raise MemoryStoreError(str(exc), revision=sha) from exc
        if text is None:
            raise MemoryStoreError(f"{self._branch} has no {MEMORY_FILE}", revision=sha)
        try:
            memory = parse_memory(text)
        except MemoryStoreError as exc:
            raise MemoryStoreError(str(exc), revision=sha) from exc
        return Snapshot(memory, sha)

    async def save(self, memory: RepoMemory, *, base: Snapshot | None) -> Snapshot:
        """Commit on top of `base` and move the branch. If the branch was deleted after
        `load`, `update_ref` fails with `MemoryConflictError`; the caller reloads."""
        parent = base.revision if base is not None else None
        sha = await self._gh.commit_file(
            path=MEMORY_FILE,
            content=memory.model_dump_json(indent=2) + "\n",
            message=f"apimend: update memory (run {self._run_id})",
            parent=parent,
        )
        if base is None:
            await self._gh.create_ref(self._branch, sha)
        else:
            await self._gh.update_ref(self._branch, sha)
        return Snapshot(memory, sha)
