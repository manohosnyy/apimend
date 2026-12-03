from __future__ import annotations

import asyncio
from pathlib import Path

from apimend.agents.analyst import StaticAnalyst
from apimend.agents.fixer import StaticFixer
from apimend.agents.planner import StaticPlanner
from apimend.agents.watcher import StaticWatcher
from apimend.models import MigrationPlan, Patch, RenameFieldSpec, RunState
from apimend.registry.loader import load_manifest
from apimend.tools.openapi_spec import load_spec
from apimend.tools.sandbox import run_git

ROOT = Path(__file__).resolve().parents[2]
MANIFEST = ROOT / "src/apimend/registry/providers/acmepay/acmepay-2026-11-01.yaml"
OLD_SPEC = ROOT / "tests/fixtures/acmepay/openapi-2026-05-01.json"


async def _plan(state: RunState) -> MigrationPlan:
    [event] = await StaticWatcher(load_manifest(MANIFEST)).watch(state)
    impact = await StaticAnalyst(load_spec(OLD_SPEC)).analyze(event, state)
    return await StaticPlanner().plan(event, impact, state)


def _fix(repo: Path, *, to_pointer: str | None = None) -> Patch:
    state = RunState(repo=repo, workspace=repo)

    async def scenario() -> Patch:
        plan = await _plan(state)
        if to_pointer is not None:
            rename = RenameFieldSpec(from_pointer="/source", to_pointer=to_pointer)
            plan = plan.model_copy(update={"transforms": [rename]})
        return await StaticFixer().fix([plan], state)

    return asyncio.run(scenario())


def test_fixer_rewrites_the_three_sample_call_sites(sample_git_repo: Path) -> None:
    patch = _fix(sample_git_repo)

    assert patch.files == ["acme_shop/billing.py", "acme_shop/checkout.py"]
    assert [(o.file, o.line, o.status) for o in patch.outcomes] == [
        ("acme_shop/billing.py", 15, "applied"),
        ("acme_shop/checkout.py", 19, "applied"),
        ("acme_shop/checkout.py", 33, "applied"),
    ]
    added = [ln for ln in patch.diff.splitlines() if ln.startswith("+") and '"' in ln]
    assert len([ln for ln in added if '"payment_method"' in ln]) == 3
    assert not any('"source"' in ln for ln in added)
    assert patch.applied


def test_fixer_skips_non_codemod_plans(sample_git_repo: Path) -> None:
    state = RunState(repo=sample_git_repo, workspace=sample_git_repo)

    async def scenario() -> Patch:
        plan = (await _plan(state)).model_copy(update={"strategy": "llm_edit"})
        return await StaticFixer().fix([plan], state)

    patch = asyncio.run(scenario())

    assert (patch.diff, patch.files, patch.outcomes) == ("", [], [])


def test_fixer_reports_transform_errors_as_unresolved(sample_git_repo: Path) -> None:
    patch = _fix(sample_git_repo, to_pointer="/card/payment_method")

    assert patch.diff == ""
    assert {o.status for o in patch.outcomes} == {"unresolved"}
    assert all("move_field" in o.detail for o in patch.outcomes)


def test_fixer_leaves_sdk_site_unresolved(sample_git_repo: Path) -> None:
    source = 'import acmepay\n\nacmepay.Charge.create(amount=1, source="tok")\n'
    (sample_git_repo / "acme_shop" / "sdk.py").write_text(source, encoding="utf-8")
    asyncio.run(_commit_all(sample_git_repo))

    patch = _fix(sample_git_repo)

    sdk = [(o.line, o.status) for o in patch.outcomes if o.file == "acme_shop/sdk.py"]
    assert sdk == [(3, "unresolved")]
    assert "acme_shop/sdk.py" not in patch.files
    assert (sample_git_repo / "acme_shop" / "sdk.py").read_text(encoding="utf-8") == source


async def _commit_all(repo: Path) -> None:
    await run_git(["add", "-A"], cwd=repo)
    await run_git(
        ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "sdk"],
        cwd=repo,
    )
