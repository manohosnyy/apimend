"""Every eval case must be internally consistent: wrong ground truth scores models wrongly."""

from __future__ import annotations

import asyncio

import pytest
from evals.cases import EvalCase, load_cases

from apimend.orchestrator.pipeline import scan
from apimend.registry.loader import load_manifest
from apimend.tools.code_search import locate_call
from apimend.tools.openapi_spec import load_spec

CASES = load_cases()


def test_there_are_cases() -> None:
    assert {c.name for c in CASES} >= {"sample-repo", "sample-repo-wrapped", "self-client"}


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.name)
def test_every_case_is_consistent(case: EvalCase) -> None:
    assert case.repo.is_dir()
    manifest = load_manifest(case.manifest)
    load_spec(case.spec)
    assert set(case.expected) <= {c.id for c in manifest.changes}
    webhook_changes = {c.id for c in manifest.changes if c.target.type == "webhook"}
    for change_id, sites in case.expected.items():
        for site in sites:
            file, line = site.rsplit(":", 1)
            source = (case.repo / file).read_text(encoding="utf-8")
            if change_id in webhook_changes:
                # a webhook site is the handler's `def`, not a call
                handler = source.splitlines()[int(line) - 1].lstrip()
                assert handler.startswith(("def ", "async def ")), site
                continue
            located = locate_call(source, int(line))
            assert located is not None, site
            assert located[0] == int(line), site


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.name)
def test_static_sites_are_expected(case: EvalCase) -> None:
    state = asyncio.run(scan(case.repo, load_manifest(case.manifest), load_spec(case.spec)))
    for report in state.impacts:
        expected = set(case.expected.get(report.change_id, []))
        assert {f"{s.file}:{s.line}" for s in report.call_sites} <= expected
