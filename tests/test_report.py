from __future__ import annotations

from dataclasses import replace
from datetime import date
from pathlib import Path

from apimend.models import (
    BumpVersionSpec,
    CallSite,
    ChangeEvent,
    CheckResult,
    CheckStatus,
    ContractViolation,
    Decision,
    ImpactReport,
    MigrationPlan,
    OperationRef,
    Patch,
    RepairFeedback,
    RepairRound,
    RunState,
    SiteOutcome,
    Stage,
    VerificationReport,
    WebhookRef,
)
from apimend.orchestrator.github_run import RunResult
from apimend.orchestrator.pipeline import FixResult
from apimend.report import memory_line, render_report, render_summary

CHANGE = "acmepay/2026-11-01/charges-source-renamed"
OP = OperationRef(method="POST", path="/v1/charges")
DIFF = "--- a/acme_shop/billing.py\n+++ b/acme_shop/billing.py\n@@ -1 +1 @@\n-a\n+b\n"


def _result(
    *,
    guard: CheckStatus = "passed",
    contract: CheckStatus = "passed",
    violations: list[ContractViolation] | None = None,
    branch: str | None = "apimend/acmepay-2026-11-01",
) -> FixResult:
    event = ChangeEvent(
        change_id=CHANGE,
        provider="acmepay",
        release="acmepay-2026-11-01",
        from_version="2026-05-01",
        to_version="2026-11-01",
        kind="request-property-removed",
        category="breaking",
        severity="error",
        operation=OP,
        location="request.body",
        pointer="/source",
        fixability="auto",
        provenance="community",
        summary="`source` replaced by `payment_method` on charge creation.",
        sunset_at=date(2027, 5, 1),
        guidance="Exchange card tokens first.",
    )
    site = CallSite(
        file="acme_shop/billing.py",
        line=15,
        column=16,
        client="requests",
        operation=OP,
        url="https://api.acmepay.example/v1/charges",
    )
    state = RunState(
        repo=Path("/r"),
        stage=Stage.VERIFIED,
        events=[event],
        impacts=[ImpactReport(change_id=CHANGE, call_sites=[site])],
        plans=[
            MigrationPlan(
                change_id=CHANGE,
                strategy="codemod",
                operation=OP,
                location="request.body",
                sites=[site],
                reason="auto: deterministic rename_field transform",
            )
        ],
        patch=Patch(
            diff=DIFF,
            files=["acme_shop/billing.py"],
            outcomes=[
                SiteOutcome(
                    change_id=CHANGE,
                    file="acme_shop/billing.py",
                    line=15,
                    column=16,
                    status="applied",
                )
            ],
        ),
        verification=VerificationReport(
            checks=[
                CheckResult(name="secret_guard", status=guard, summary="g"),
                CheckResult(name="tests", status="passed", summary="11 passed"),
                CheckResult(name="contract", status=contract, summary="c", details=["d1"]),
            ],
            contract_violations=violations or [],
        ),
    )
    return FixResult(
        state=state,
        release_id="acmepay-2026-11-01",
        to_version="2026-11-01",
        branch=branch,
        commit="0123456789abcdef0123" if branch else None,
    )


def test_report_for_verified_run() -> None:
    report = render_report(_result())

    assert report.startswith("# apimend report: acmepay-2026-11-01\n")
    assert "**Verified**" in report
    assert "`apimend/acmepay-2026-11-01` (0123456789ab)" in report
    assert CHANGE in report
    assert "sunset 2027-05-01" in report
    assert "Exchange card tokens first." in report
    assert "| acme_shop/billing.py:15:16 | requests | applied |" in report
    assert "| tests | passed | 11 passed |" in report
    assert "| contract | passed | c |" in report
    assert "```diff\n" + DIFF in report


def test_report_names_the_version_the_code_had() -> None:
    result = _result()
    [event], [impact] = result.state.events, result.state.impacts
    bump = BumpVersionSpec(
        header="Acme-Version",
        from_version="2026-05-01",
        to_version="2026-11-01",
        also_from=("2026-03-01",),
    )
    summary = "Send `Acme-Version: 2026-11-01` (was `2026-05-01`)."
    event = event.model_copy(update={"summary": summary, "transforms": [bump]})
    impact = impact.model_copy(update={"code_versions": ["2026-03-01"]})
    state = result.state.model_copy(update={"events": [event], "impacts": [impact]})

    report = render_report(replace(result, state=state))

    assert "Send `Acme-Version: 2026-11-01` (was `2026-03-01`).\n" in report


def test_report_for_unverified_run_says_no_branch() -> None:
    report = render_report(_result(contract="failed", branch=None))

    assert "**Not verified**" in report
    assert "No branch created." in report


def _unchecked(result: FixResult, *others: str) -> FixResult:
    """`result` where the model stopped on its change, and on `others` with no site."""
    [impact] = result.state.impacts
    stopped = [
        impact.model_copy(update={"llm_failed": True}),
        *(ImpactReport(change_id=other, llm_failed=True) for other in others),
    ]
    return replace(result, state=result.state.model_copy(update={"impacts": stopped}))


def _nothing_found(result: FixResult) -> FixResult:
    """`result` when no change had a call site."""
    impacts = [i.model_copy(update={"call_sites": []}) for i in result.state.impacts]
    update = {"impacts": impacts, "plans": [], "patch": None, "verification": None}
    return replace(result, state=result.state.model_copy(update=update), branch=None, commit=None)


def test_a_verified_report_says_what_the_model_did_not_check() -> None:
    one = render_report(_unchecked(_result()))
    two = render_report(_unchecked(_result(), "acmepay/2026-11-01/other"))

    assert one.splitlines()[2] == (
        "**Verified**, but the model did not finish checking 1 change, so an affected call may "
        "be missing; see the notes."
    )
    assert "did not finish checking 2 changes, so" in two.splitlines()[2]
    assert render_report(_result()).splitlines()[2] == "**Verified**"


def test_a_failed_report_says_what_the_model_did_not_check() -> None:
    failed = _result(contract="failed", branch=None)
    untouched = replace(failed, state=failed.state.model_copy(update={"verification": None}))
    rest = (
        "the model did not finish checking 1 change, so an affected call may be missing; see the "
        "notes."
    )

    assert render_report(_unchecked(failed)).splitlines()[2] == f"**Not verified**, and {rest}"
    assert render_report(_unchecked(untouched)).splitlines()[2] == (
        f"**Not verified**: no call site could be rewritten automatically, and {rest}"
    )
    assert render_report(failed).splitlines()[2] == "**Not verified**"
    assert render_report(untouched).splitlines()[2] == (
        "**Not verified**: no call site could be rewritten automatically."
    )


def test_nothing_found_is_not_an_all_clear_when_the_model_did_not_finish() -> None:
    unchecked = render_report(_nothing_found(_unchecked(_result())))
    checked = render_report(_nothing_found(_result()))

    assert unchecked.splitlines()[2] == (
        "**Not fixed**: no call sites found, but the model did not finish checking 1 change; "
        "see the notes."
    )
    assert checked.splitlines()[2] == "Nothing to fix: no affected call sites."


def test_nothing_found_names_both_reasons_why_it_is_not_an_all_clear() -> None:
    hook = "acmepay/2026-11-01/hook"
    result = _nothing_found(_unchecked(_result(), "acmepay/2026-11-01/other"))
    [event] = result.state.events
    webhook = event.model_copy(
        update={"change_id": hook, "operation": WebhookRef(event="charge.succeeded")}
    )
    impacts = [*result.state.impacts, ImpactReport(change_id=hook, notes=["a.py:3: imported"])]
    state = result.state.model_copy(update={"events": [event, webhook], "impacts": impacts})

    both = render_report(replace(result, state=state))
    handlers = render_report(
        replace(result, state=state.model_copy(update={"impacts": impacts[-1:]}))
    )

    assert both.splitlines()[2] == (
        "**Not fixed**: no call sites found, but some handler references could not be followed "
        "and the model did not finish checking 2 changes; see the notes."
    )
    assert handlers.splitlines()[2] == (
        "**Not fixed**: no call sites found, but some handler references could not be followed; "
        "see the notes."
    )


def test_report_omits_diff_when_secret_guard_failed() -> None:
    report = render_report(_result(guard="failed", branch=None))

    assert "```diff" not in report
    assert "withheld" in report


def test_report_lists_contract_violations() -> None:
    violation = ContractViolation(
        method="POST",
        path="/v1/charges",
        operation=OP,
        message="Additional properties are not allowed ('payment_methods' was unexpected)",
    )

    report = render_report(_result(contract="failed", violations=[violation], branch=None))

    assert "## Contract violations" in report
    assert (
        "- `POST /v1/charges`: Additional properties are not allowed "
        "('payment_methods' was unexpected)"
    ) in report


def test_report_with_nothing_to_fix() -> None:
    result = _result()
    state = result.state.model_copy(update={"plans": [], "patch": None, "verification": None})
    report = render_report(
        FixResult(state=state, release_id="r", to_version="v", branch=None, commit=None)
    )

    assert "Nothing to fix" in report
    assert "## Verification" not in report


def test_report_shows_one_repair_round() -> None:
    result = _result()
    feedback = RepairFeedback(round=1, failed_checks=["tests: 1 failed"])
    state = result.state.model_copy(
        update={
            "repair_rounds": [RepairRound(round=1, feedback=feedback, passed=True)],
            "notes": ["LLM budget used up during repair; LLM work stopped"],
        }
    )

    report = render_report(replace(result, state=state))

    assert "## Repair rounds" in report
    assert "| 1 | tests: 1 failed | yes |" in report
    assert "## Notes" in report
    assert "- LLM budget used up during repair; LLM work stopped" in report


def test_report_lists_escalated_sites() -> None:
    result = _result()
    [plan] = result.state.plans
    site = plan.sites[0].model_copy(update={"line": 40})
    escalated = plan.model_copy(update={"escalated": [site]})
    state = result.state.model_copy(update={"plans": [escalated]})

    report = render_report(replace(result, state=state))

    assert "| acme_shop/billing.py:40:16 | requests | escalated |" in report


def test_memory_line_is_inert_markdown() -> None:
    line = memory_line("@octocat <img src=x> [x](http://e) #12 `code`")

    assert "@octocat" not in line
    assert "<img" not in line
    assert "[x](" not in line
    assert "\\#\u206012" in line
    assert "`" not in line.replace("\\`", "")


def test_memory_line_breaks_issue_references() -> None:
    line = memory_line("see #12 and GH-7, not # heading")

    assert "#12" not in line
    assert "\\#\u206012" in line
    assert "GH\u2060\\-7" in line
    assert "\\# heading" in line


def test_summary_reasons_are_inert() -> None:
    reason = "@octocat see #12 [x](//e.x)"
    state = RunState(
        repo=Path("."),
        decisions=[Decision(change_id=CHANGE, action="skip", reasons=[reason])],
    )

    summary = render_summary(RunResult(state=state, release_id="acmepay-2026-11-01"))

    assert "@octocat" not in summary
    assert "#12" not in summary
    assert "[x](" not in summary
    assert "@\u2060octocat" in summary


def test_memory_line_escapes_backslashes_first() -> None:
    assert memory_line("\\[x\\](http://e)") == "\\\\\\[x\\\\\\]\\(http:\\/\\/\u2060e\\)".replace(
        "\\/", "/"
    )
    assert memory_line("\\`code\\`") == "\\\\\\`code\\\\\\`"


def test_memory_line_breaks_autolinks() -> None:
    assert "://\u2060evil" in memory_line("https://evil.example/x")
    assert "WWW\\.\u2060evil" in memory_line("go to WWW.evil.com")


def test_memory_line_escapes_strike_and_heading() -> None:
    assert memory_line("~~strike~~") == "\\~\\~strike\\~\\~"
    assert memory_line("# heading") == "\\# heading"


def test_memory_line_is_capped_on_a_whole_entity() -> None:
    line = memory_line("<" * 500)

    assert len(line) <= 500
    assert line == "&lt;" * 125
    assert len(memory_line("x" * 900)) <= 500
