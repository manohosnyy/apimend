"""The fix eval cases are sound: each repo's own tests pass on the old API shape, and
the new spec's contract fails until the code is fixed. The cases the spec cannot reject
(`contract_fails_unfixed: false`) are caught by the Verifier's transform check instead
(default-limit, idempotency-key); card-velocity is evidenced by the Critic alone."""

from __future__ import annotations

import asyncio
import shutil
from functools import cache
from pathlib import Path

import pytest
from evals.fix_cases import load_fix_cases

from apimend.agents.analyst import StaticAnalyst
from apimend.agents.planner import StaticPlanner
from apimend.agents.verifier import StaticVerifier, transform_violations
from apimend.agents.watcher import StaticWatcher
from apimend.models import Patch, RunState, VerificationReport
from apimend.registry.loader import load_manifest
from apimend.tools.contract_check import record_test_run
from apimend.tools.openapi_spec import load_spec, load_spec_document

CASES = load_fix_cases()


def test_fix_cases_load_with_defaults() -> None:
    names = [c.name for c in CASES]
    assert names == sorted(names)
    assert {"refund-desk", "refund-wrapper", "charge-lookup", "charge-export"} <= set(names)
    for case in CASES:
        assert case.repo.is_dir()
        assert case.python.name == "python"
        assert set(case.expect.values()) <= {"verified", "issue"}


@cache
def _unchanged(name: str, python: Path, scratch: Path) -> VerificationReport:
    """Verify the case's repo as it is, against the new spec."""
    case = next(c for c in CASES if c.name == name)
    repo = scratch / name
    shutil.copytree(case.repo, repo, ignore=shutil.ignore_patterns(".pytest_cache", "__pycache__"))
    verifier = StaticVerifier(load_spec_document(case.to_spec), python=python)
    patch = Patch(diff="", files=[], outcomes=[])
    return asyncio.run(verifier.verify(patch, RunState(repo=repo, workspace=repo)))


@pytest.fixture(scope="module")
def scratch(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("fix-cases")


@pytest.mark.parametrize("name", [c.name for c in CASES])
def test_every_fix_case_repo_passes_its_own_tests_on_the_old_shape(
    name: str, sample_python: Path, scratch: Path
) -> None:
    tests = _unchanged(name, sample_python, scratch).check("tests")

    assert tests is not None
    assert tests.status == "passed", tests.details


@pytest.mark.parametrize("name", [c.name for c in CASES if c.contract_fails_unfixed])
def test_every_spec_checkable_fix_case_fails_the_contract_without_a_fix(
    name: str, sample_python: Path, scratch: Path
) -> None:
    contract = _unchanged(name, sample_python, scratch).check("contract")

    assert contract is not None
    assert contract.status == "failed"
    assert "violate the 2027-03-01 spec" in contract.summary


@pytest.mark.parametrize("name", [c.name for c in CASES if not c.contract_fails_unfixed])
def test_cases_the_spec_cannot_reject_pass_the_contract_unfixed(
    name: str, sample_python: Path, scratch: Path
) -> None:
    """These changes are caught by the Verifier's transform checks, not by the spec."""
    contract = _unchanged(name, sample_python, scratch).check("contract")

    assert contract is not None
    assert contract.status == "passed", contract.details


@pytest.mark.parametrize(
    ("name", "field"),
    [("ledger-default-limit", "limit"), ("ledger-idempotency-key", "Idempotency-Key")],
)
def test_unfixed_repo_fails_the_transform_check(
    name: str, field: str, sample_python: Path, scratch: Path
) -> None:
    """The spec accepts the old request, but the plan's transform check does not."""
    case = next(c for c in CASES if c.name == name)
    repo = scratch / f"{name}-transform"
    shutil.copytree(case.repo, repo, ignore=shutil.ignore_patterns(".pytest_cache", "__pycache__"))

    async def scenario() -> list[str]:
        state = RunState(repo=repo, workspace=repo)
        [event] = await StaticWatcher(load_manifest(case.manifest)).watch(state)
        impact = await StaticAnalyst(load_spec(case.spec)).analyze(event, state)
        plan = await StaticPlanner().plan(event, impact, state)
        plan = plan.model_copy(update={"strategy": "codemod"})  # as if the fix were applied
        tests, recordings, _ = await record_test_run(sample_python, repo)
        assert tests.status == "passed", tests.details
        found = transform_violations(
            recordings,
            [plan],
            to_spec=load_spec_document(case.to_spec),
            from_spec=load_spec_document(case.spec),
        )
        return [v.message for v in found]

    messages = asyncio.run(scenario())
    assert messages
    assert all(field in message for message in messages), messages
