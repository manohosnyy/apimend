from __future__ import annotations

import pytest

from apimend import errors


@pytest.mark.parametrize(
    "exc_type",
    [
        errors.ConfigError,
        errors.ManifestError,
        errors.ToolError,
        errors.SandboxError,
        errors.SecretGuardError,
        errors.AgentError,
        errors.BudgetExceededError,
        errors.TimeLimitExceededError,
        errors.NotImplementedYetError,
    ],
)
def test_every_apimend_error_derives_from_the_base(exc_type: type[Exception]) -> None:
    assert issubclass(exc_type, errors.ApimendError)


@pytest.mark.parametrize(
    "exc_type",
    [
        errors.SandboxError,
        errors.SecretGuardError,
        errors.GitHubContentError,
        errors.BranchMovedError,
    ],
)
def test_tool_failures_are_tool_errors(exc_type: type[Exception]) -> None:
    assert issubclass(exc_type, errors.ToolError)


def test_a_time_limit_stops_a_run_like_the_spending_cap_and_names_itself() -> None:
    assert issubclass(errors.TimeLimitExceededError, errors.BudgetExceededError)
    assert errors.BudgetExceededError("m").what == "LLM budget"
    assert errors.TimeLimitExceededError("m").what == "LLM time limit"


def test_branch_moved_is_a_github_error_with_the_reply_text() -> None:
    err = errors.BranchMovedError()
    assert isinstance(err, errors.GitHubError)
    assert str(err) == "the branch moved; comment again"


def test_not_implemented_yet_names_the_feature_and_its_slice() -> None:
    err = errors.NotImplementedYetError("scan", planned_in="S1")
    assert err.feature == "scan"
    assert err.planned_in == "S1"
    assert str(err) == "`scan` is not implemented yet (planned for slice S1)."
