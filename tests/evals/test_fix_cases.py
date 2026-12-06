"""The fix eval cases are sound: each repo's own tests pass on the old API shape, and
the new spec's contract fails until the code is fixed."""

from __future__ import annotations

import asyncio
import shutil
from functools import cache
from pathlib import Path

import pytest
from evals.fix_cases import load_fix_cases

from apimend.agents.verifier import StaticVerifier
from apimend.models import Patch, RunState, VerificationReport
from apimend.tools.openapi_spec import load_spec_document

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
def test_every_fix_case_fails_the_contract_without_a_fix(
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
