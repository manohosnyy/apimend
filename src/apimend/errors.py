"""Exception hierarchy. Every error apimend raises on purpose derives from `ApimendError`."""

from __future__ import annotations

from typing import ClassVar


class ApimendError(Exception):
    """Base class for all apimend errors."""


class ConfigError(ApimendError):
    """Invalid configuration (`.apimend.yml`, CLI options, logging setup)."""


class ManifestError(ApimendError):
    """A migration manifest failed to load or validate."""


class ToolError(ApimendError):
    """A deterministic tool in `apimend.tools` failed."""


class SandboxError(ToolError):
    """A sandboxed subprocess or git worktree operation failed or timed out."""


class NotARegularFileError(SandboxError):
    """A path names a symlink, a submodule or a directory where a file was expected."""


class SecretGuardError(ToolError):
    """A diff was rejected because it touches a credential value, reference or secret config."""


class GitHubError(ToolError):
    """A GitHub API call or a push to GitHub failed."""


class BranchMovedError(GitHubError):
    """A push with a lease was refused: the branch no longer points where apimend read it."""

    def __init__(self, message: str = "the branch moved; comment again") -> None:
        super().__init__(message)


class GitHubContentError(GitHubError):
    """GitHub answered a file read with something apimend cannot read as a file: a
    directory, no base64 content (e.g. a file over 1 MB) or malformed base64."""


class PlanRefused(ToolError):
    """Publish refused a write plan: a re-check failed. The message names the check."""


class MemoryStoreError(ToolError):
    """Repo memory could not be loaded or saved.

    `revision` is the store revision the failure was found at, when known, so a caller
    that rebuilds memory can still compare-and-swap against it."""

    def __init__(self, message: str, *, revision: str | None = None) -> None:
        super().__init__(message)
        self.revision = revision


class MemoryConflictError(MemoryStoreError):
    """The memory store changed under us (compare-and-swap lost)."""


class AgentError(ApimendError):
    """An agent failed to produce valid structured output after its retries."""


class ModelUnavailableError(AgentError):
    """The provider did not serve a model request: it is down, over a limit, unreachable, or
    it refused the account. Says nothing about how well the model works."""


class BudgetExceededError(ApimendError):
    """A run used up what its config lets it spend on models. `what` names it in a note, and
    `setting` is the config key that raises it."""

    what: ClassVar[str] = "LLM budget"
    setting: ClassVar[str] = "budget.max_llm_cost_per_run"


class TimeLimitExceededError(BudgetExceededError):
    """A run waited for models as long as its config lets it."""

    what: ClassVar[str] = "LLM time limit"
    setting: ClassVar[str] = "budget.max_llm_minutes_per_run"


class NotImplementedYetError(ApimendError):
    """A command or feature that is planned for a later slice of the implementation plan."""

    def __init__(self, feature: str, *, planned_in: str) -> None:
        self.feature = feature
        self.planned_in = planned_in
        super().__init__(f"`{feature}` is not implemented yet (planned for slice {planned_in}).")
