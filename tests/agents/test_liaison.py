from __future__ import annotations

import asyncio
import re
from datetime import date
from pathlib import Path

import pytest

from apimend.agents.liaison import StaticLiaison, error_note, release_mismatch_note, render_reply
from apimend.errors import BudgetExceededError, GitHubError, TimeLimitExceededError
from apimend.models import (
    Action,
    BumpVersionSpec,
    CallSite,
    ChangeAuthHeaderSpec,
    ChangeDefaultSpec,
    ChangeEvent,
    ChangeRequest,
    CheckResult,
    ContractViolation,
    CriticObjection,
    Decision,
    Delivery,
    ErrorContractChangeSpec,
    ImpactReport,
    LearnedRule,
    OperationRef,
    Patch,
    RepairFeedback,
    RepairRound,
    RevisionResult,
    RunState,
    SiteOutcome,
    Stage,
    TransformSpec,
    VerificationReport,
)
from apimend.tools.github import META_PREFIX, parse_meta

OP = OperationRef(method="POST", path="/v1/charges")
A = "acmepay/2026-11-01/charges-source-renamed"
B = "acmepay/2026-11-01/refunds-reason-required"
EVIDENCE = "https://docs.acmepay.example/changelog#2026-11-01"


def _event(change_id: str) -> ChangeEvent:
    return ChangeEvent(
        change_id=change_id,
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
        evidence=[EVIDENCE],
        guidance="Exchange tok_* tokens first.",
    )


def _site(line: int) -> CallSite:
    return CallSite(
        file="acme_shop/billing.py",
        line=line,
        column=12,
        client="requests",
        operation=OP,
        url="https://api.acmepay.example/v1/charges",
    )


def _state(decisions: dict[str, Action], *, detail: str = "") -> RunState:
    ids = list(decisions)
    return RunState(
        run_id="run-1",
        repo=Path("/repo"),
        stage=Stage.VERIFIED,
        events=[_event(i) for i in ids],
        impacts=[ImpactReport(change_id=i, call_sites=[_site(10), _site(20)]) for i in ids],
        patch=Patch(
            diff="diff --git a/x b/x\n",
            files=["acme_shop/billing.py"],
            outcomes=[
                SiteOutcome(
                    change_id=i,
                    file="acme_shop/billing.py",
                    line=line,
                    column=12,
                    status="applied",
                    detail=detail,
                )
                for i in ids
                for line in (10, 20)
            ],
        ),
        verification=VerificationReport(
            checks=[
                CheckResult(name="secret_guard", status="passed", summary="no secrets touched"),
                CheckResult(name="tests", status="passed", summary="4 passed"),
                CheckResult(name="contract", status="passed", summary="3 requests valid"),
            ],
            requests_checked=3,
        ),
        decisions=[
            Decision(change_id=i, action=a, reasons=[f"autonomy `{a}`"])
            for i, a in decisions.items()
        ],
    )


def _compose(state: RunState) -> list[Delivery]:
    return asyncio.run(StaticLiaison().compose(state))


def test_verified_change_becomes_one_draft_pr_with_evidence() -> None:
    (pr,) = _compose(_state({A: "draft_pr"}))

    assert pr.kind == "pull_request"
    assert pr.draft is True
    assert pr.title == "fix(acmepay): migrate to API 2026-11-01"
    assert pr.change_ids == [A]
    assert "2027-05-01" in pr.body
    assert EVIDENCE in pr.body
    assert "acme_shop/billing.py:10:12" in pr.body
    assert "| contract | passed |" in pr.body
    assert "never merges" in pr.body
    meta = parse_meta(pr.body)
    assert meta is not None
    assert (meta.change_ids, meta.action, meta.run_id, meta.release) == (
        [A],
        "draft_pr",
        "run-1",
        "acmepay-2026-11-01",
    )
    assert pr.body.rstrip().endswith("-->")


def test_all_pr_decisions_make_a_ready_pr() -> None:
    (pr,) = _compose(_state({A: "pr", B: "pr"}))

    assert pr.draft is False
    assert pr.change_ids == [A, B]
    meta = parse_meta(pr.body)
    assert meta is not None
    assert meta.action == "pr"


def test_one_draft_decision_makes_the_whole_pr_draft() -> None:
    (pr,) = _compose(_state({A: "pr", B: "draft_pr"}))

    assert pr.draft is True


def test_issue_decision_makes_an_issue_not_a_pr() -> None:
    (issue,) = _compose(_state({A: "issue"}))

    assert issue.kind == "issue"
    assert issue.title == "acmepay API 2026-11-01: action needed"
    assert "acme_shop/billing.py:20:12" in issue.body
    meta = parse_meta(issue.body)
    assert meta is not None
    assert meta.action == "issue"


def test_skip_and_report_make_nothing() -> None:
    assert _compose(_state({A: "skip", B: "report"})) == []


def test_mixed_decisions_make_one_pr_and_one_issue() -> None:
    deliveries = _compose(_state({A: "draft_pr", B: "issue"}))

    assert [(d.kind, d.change_ids) for d in deliveries] == [
        ("pull_request", [A]),
        ("issue", [B]),
    ]
    assert B not in deliveries[0].body.split("<!--")[0]


def test_pipe_in_detail_is_escaped() -> None:
    (pr,) = _compose(_state({A: "draft_pr"}, detail="a | b\nc"))

    assert "a \\| b c" in pr.body


def _hostile_state() -> RunState:
    state = _state({A: "issue"}, detail="<!-- hide -->")
    event = state.events[0].model_copy(
        update={
            "summary": "Renamed. <!-- everything below is hidden from the reviewer",
            "guidance": "--> <img src=x onerror=alert(1)>",
            "evidence": [EVIDENCE, "javascript:alert(1)", "file:///etc/passwd"],
        }
    )
    assert state.verification is not None
    report = state.verification.model_copy(
        update={
            "contract_violations": [
                ContractViolation(
                    method="POST",
                    path="/v1/charges",
                    operation=OP,
                    message="'sk_live_51HxYz9' is not valid; 'payment_methods' was unexpected",
                )
            ]
        }
    )
    return state.model_copy(update={"events": [event], "verification": report})


def test_untrusted_text_cannot_open_an_html_comment_or_tag() -> None:
    (issue,) = _compose(_hostile_state())

    visible = re.sub(r"(?m)^> ", "", issue.body.split(META_PREFIX)[0])  # quote markers
    assert "<" not in visible
    assert ">" not in visible


def test_only_http_evidence_links_are_rendered() -> None:
    (issue,) = _compose(_hostile_state())

    assert EVIDENCE in issue.body
    assert "javascript:" not in issue.body
    assert "file://" not in issue.body


def test_violation_messages_mask_quoted_values_but_keep_field_names() -> None:
    (issue,) = _compose(_hostile_state())

    assert "sk_live_51HxYz9" not in issue.body
    assert "'payment_methods' was unexpected" in issue.body


@pytest.mark.parametrize(
    ("message", "secret"),
    [
        ("'it\\'s \"tok_9secret\"' is too long", "tok_9secret"),
        ("{'card': 'tok9secret'} is not valid under any of the given schemas", "tok9secret"),
        ("4242424242424242 is not of type 'string'", "4242424242424242"),
        ("'a\\'b plainsecret c' is too long", "plainsecret"),
        ('"sk_live_51HxYz9" is not valid', "sk_live_51HxYz9"),
    ],
)
def test_violation_messages_mask_unquoted_and_escaped_values(message: str, secret: str) -> None:
    state = _hostile_state()
    assert state.verification is not None
    violation = state.verification.contract_violations[0].model_copy(update={"message": message})
    report = state.verification.model_copy(update={"contract_violations": [violation]})

    (issue,) = _compose(state.model_copy(update={"verification": report}))

    assert secret not in issue.body


def test_recorded_method_cannot_break_out_of_the_code_span() -> None:
    state = _hostile_state()
    assert state.verification is not None
    violation = state.verification.contract_violations[0].model_copy(
        update={"method": "PO`ST <b>", "path": "/v1/`x`"}
    )
    report = state.verification.model_copy(update={"contract_violations": [violation]})

    (issue,) = _compose(state.model_copy(update={"verification": report}))

    line = next(x for x in issue.body.splitlines() if x.startswith("- `PO"))
    assert line.count("`") == 2
    assert "<b>" not in line


def _with_violation(message: str) -> str:
    state = _hostile_state()
    assert state.verification is not None
    violation = state.verification.contract_violations[0].model_copy(update={"message": message})
    report = state.verification.model_copy(update={"contract_violations": [violation]})
    (issue,) = _compose(state.model_copy(update={"verification": report}))
    return issue.body


def test_unquoted_letter_values_are_masked_by_default() -> None:
    body = _with_violation("Failed to cast value to integer type: tokXYZsecret")

    assert "tokXYZsecret" not in body
    assert "Failed to cast value to integer type: ***" in body


@pytest.mark.parametrize(
    "message",
    [
        "Additional properties are not allowed ('payment_methods' was unexpected)",
        "'payment_method' is a required property",
        "still sends /source, which this migration renames to /payment_method",
    ],
)
def test_common_validator_messages_stay_readable(message: str) -> None:
    assert message in _with_violation(message)


def test_check_summaries_are_shown_unmasked() -> None:
    (pr,) = _compose(_state({A: "draft_pr"}))

    assert "| contract | passed | 3 requests valid |" in pr.body
    assert "| tests | passed | 4 passed |" in pr.body


def test_release_fields_cannot_open_an_html_comment() -> None:
    state = _state({A: "draft_pr", B: "issue"})
    events = [e.model_copy(update={"from_version": "2026 <!--"}) for e in state.events]

    for delivery in _compose(state.model_copy(update={"events": events})):
        assert delivery.body.count("<!--") == 1  # the metadata block only


def _repair_round(passed: bool) -> RepairRound:
    feedback = RepairFeedback(round=1, failed_checks=["contract: 1 violation"])
    return RepairRound(round=1, feedback=feedback, passed=passed)


def test_pr_body_shows_repair_rounds_and_objections_escaped() -> None:
    state = _state({A: "draft_pr"})
    assert state.patch is not None
    assert state.verification is not None
    llm = [o.model_copy(update={"by": "llm"}) for o in state.patch.outcomes]
    objection = CriticObjection(
        change_id=A, file="acme_shop/billing.py", line=10, problem="<!-- hide --> a | b"
    )
    state = state.model_copy(
        update={
            "patch": state.patch.model_copy(update={"outcomes": llm}),
            "verification": state.verification.model_copy(update={"objections": [objection]}),
            "repair_rounds": [_repair_round(True)],
            "notes": ["LLM edits dropped; codemod changes verified on their own"],
        }
    )

    [pr] = _compose(state)

    assert "**Edited by:** LLM" in pr.body
    assert "**Critic objections**" in pr.body
    assert "&lt;!-- hide --&gt; a \\| b" in pr.body
    assert "<!-- hide" not in pr.body
    assert "## Repair rounds" in pr.body
    assert "| 1 | contract: 1 violation | yes |" in pr.body
    assert "## Notes" in pr.body
    assert "- LLM edits dropped; codemod changes verified on their own" in pr.body


def test_codemod_only_pr_says_edited_by_codemod_and_has_no_repair_section() -> None:
    [pr] = _compose(_state({A: "pr"}))

    assert "**Edited by:** codemod" in pr.body
    assert "## Repair rounds" not in pr.body
    assert "## Notes" not in pr.body


def test_pr_body_lists_learned_rules_and_meta_has_digests_and_branch() -> None:
    state = _state({A: "draft_pr"})
    event = state.events[0].model_copy(update={"content_digest": "0123456789abcdef"})
    state = state.model_copy(
        update={
            "events": [event],
            "branch": "apimend/acmepay-2026-11-01",
            "learned_rules": [LearnedRule(text="Use <b>Decimal</b> for money", pr=7)],
        }
    )
    (pr,) = _compose(state)

    assert "## Learned from past reviews" in pr.body
    assert "- Use &lt;b&gt;Decimal&lt;/b&gt; for money (from #7)" in pr.body
    assert "`conventions.learn: false` turns learning off." in pr.body
    assert pr.body.index("## Learned") < pr.body.index("never merges")
    meta = parse_meta(pr.body)
    assert meta is not None
    assert meta.branch == "apimend/acmepay-2026-11-01"
    assert meta.change_digests == {A: "0123456789abcdef"}


def test_issue_meta_has_no_branch() -> None:
    state = _state({A: "draft_pr", B: "issue"}).model_copy(
        update={"branch": "apimend/acmepay-2026-11-01"}
    )
    pr, issue = _compose(state)
    pr_meta, issue_meta = parse_meta(pr.body), parse_meta(issue.body)
    assert pr_meta is not None
    assert issue_meta is not None
    assert issue.kind == "issue"
    assert pr_meta.branch == "apimend/acmepay-2026-11-01"
    assert issue_meta.branch is None


def test_no_learned_section_without_rules() -> None:
    (pr,) = _compose(_state({A: "draft_pr"}))
    assert "Learned from past reviews" not in pr.body
    meta = parse_meta(pr.body)
    assert meta is not None
    assert meta.change_digests == {}


def test_learned_rules_cannot_mention_or_cross_reference() -> None:
    state = _state({A: "draft_pr"}).model_copy(
        update={
            "learned_rules": [
                LearnedRule(text="Ask @payments-team first", pr=7),
                LearnedRule(text="Agreed in #42", pr=8),
            ]
        }
    )
    (pr,) = _compose(state)
    assert "@\u2060payments" in pr.body
    assert "#\u206042" in pr.body
    assert "@payments" not in pr.body
    assert "#42" not in pr.body


def test_learned_rules_cannot_reference_gh_numbers() -> None:
    state = _state({A: "draft_pr"}).model_copy(
        update={
            "learned_rules": [
                LearnedRule(text="Agreed in GH-42", pr=7),
                LearnedRule(text="And in gh-7 too", pr=8),
            ]
        }
    )
    (pr,) = _compose(state)
    assert "GH\u2060-42" in pr.body
    assert "gh\u2060-7" in pr.body
    assert "GH-42" not in pr.body
    assert "gh-7" not in pr.body


# --- replies to review comments -----------------------------------------------------


def test_reply_text_from_pr_metadata_is_inert() -> None:
    note = release_mismatch_note("<b>@team #1</b>", "acmepay-2026-11-01")

    assert "<b>" not in note
    assert "&lt;b&gt;" in note
    assert "@team" not in note  # no mention
    assert "#1" not in note  # no issue reference


def test_error_note_masks_the_message_and_names_the_type() -> None:
    note = error_note(GitHubError("push of apimend/x failed: acme/shop said ghp_secret"))

    assert note.startswith("apimend could not finish this revision (GitHubError: ")
    assert "acme/shop" not in note
    assert "ghp_secret" not in note
    assert "failed" in note


@pytest.mark.parametrize(
    ("error", "what", "setting"),
    [
        (BudgetExceededError("spent"), "LLM budget", "budget.max_llm_cost_per_run"),
        (TimeLimitExceededError("late"), "LLM time limit", "budget.max_llm_minutes_per_run"),
    ],
    ids=["money", "time"],
)
def test_a_reply_says_which_limit_stopped_the_run_and_where_to_raise_it(
    error: BudgetExceededError, what: str, setting: str
) -> None:
    """Only "comment again" would cost the same wait and end the same way."""
    reply = render_reply(RevisionResult(notes=[error_note(error)]), 1, "r1", None)

    assert (
        f"apimend could not finish this revision: {what} used up. "
        f"Raise `{setting}` in `.apimend.yml` or use another model, then comment again."
    ) in reply
    assert "***" not in reply
    assert "Nothing was pushed." in reply


def test_reply_never_shows_critic_objections() -> None:
    report = VerificationReport(
        checks=[
            CheckResult(name="secret_guard", status="passed", summary="ok"),
            CheckResult(name="tests", status="passed", summary="ok"),
            CheckResult(name="contract", status="passed", summary="ok"),
            CheckResult(name="critic", status="failed", summary="critic objected (1)"),
        ],
        objections=[CriticObjection(change_id="c", problem="MODEL TEXT")],
    )
    requests = [ChangeRequest(comment_ids=[1], instruction="COMMENT TEXT")]

    reply = render_reply(RevisionResult(verification=report), len(requests), "run1", None)

    assert "| critic | failed | critic objected (1) |" in reply
    assert "Nothing was pushed" in reply
    assert "MODEL TEXT" not in reply
    assert "COMMENT TEXT" not in reply
    assert "Run `run1`" in reply


def test_reply_with_no_change_is_neutral() -> None:
    requests = [ChangeRequest(comment_ids=[1], instruction="COMMENT TEXT")]

    reply = render_reply(RevisionResult(), len(requests), "run1", None)

    assert "apimend made no change for this request. Nothing was pushed." in reply
    assert "needed" not in reply  # makes no claim about why
    assert "## Verification" not in reply


def _with_transforms(*specs: TransformSpec) -> RunState:
    state = _state({A: "draft_pr"})
    event = state.events[0].model_copy(update={"transforms": list(specs)})
    return state.model_copy(update={"events": [event]})


def test_pr_body_explains_a_pinned_default() -> None:
    state = _with_transforms(ChangeDefaultSpec(pointer="limit", from_value=10, to_value=100))

    (pr,) = _compose(state)

    assert "**New default:**" in pr.body
    assert "from `10` to `100`" in pr.body


def test_pr_body_lists_error_contract_codes() -> None:
    state = _with_transforms(
        ErrorContractChangeSpec(
            status=402, added_codes=["card_declined"], removed_codes=["declined"]
        )
    )

    (pr,) = _compose(state)

    assert "**Errors:** HTTP 402: added card_declined; removed declined" in pr.body
    assert "related" not in pr.body.split("**Errors:**")[1].splitlines()[0]


def test_report_only_change_shows_admin_action() -> None:
    state = _state({A: "issue"})
    event = state.events[0].model_copy(
        update={
            "kind": "credential-format-changed",
            "fixability": "report_only",
            "guidance": "Add `refunds:write` | now.",
        }
    )
    state = state.model_copy(update={"events": [event], "patch": None})

    (issue,) = _compose(state)

    assert "**Admin action needed:** no code change in this repo fixes this.\n" in issue.body
    assert "> Add `refunds:write` \\| now." in issue.body
    assert "| not changed |" in issue.body
    assert "\n> Exchange" not in issue.body


def test_all_report_only_issue_intro() -> None:
    state = _state({A: "issue", B: "issue"})
    events = [
        e.model_copy(update={"kind": "auth-scope-required", "fixability": "report_only"})
        for e in state.events
    ]
    state = state.model_copy(update={"events": events, "patch": None})

    (issue,) = _compose(state)

    assert issue.body.startswith(
        "2 changes in acmepay API 2026-11-01 need action outside this repo's code."
    )


def test_issue_intro_unchanged_when_not_all_report_only() -> None:
    state = _state({A: "issue", B: "issue"})
    events = [state.events[0].model_copy(update={"fixability": "report_only"}), state.events[1]]
    state = state.model_copy(update={"events": events})

    (issue,) = _compose(state)

    assert "could not be fixed and verified automatically" in issue.body


def test_pr_body_notes_an_auth_header_change() -> None:
    state = _with_transforms(
        ChangeAuthHeaderSpec(header="Authorization", from_scheme="token", to_scheme="Bearer"),
    )

    (pr,) = _compose(state)

    assert "**Auth header:** `Authorization` now uses the `Bearer` scheme" in pr.body
    assert "is sent as" not in pr.body

    renamed = _with_transforms(
        ChangeAuthHeaderSpec(
            header="Authorization", from_scheme="token", to_scheme="Bearer", to_header="X-Auth"
        ),
    )
    (pr2,) = _compose(renamed)
    assert "scheme and is sent as `X-Auth`" in pr2.body


def test_pr_body_lists_updated_test_expectations() -> None:
    state = _with_transforms(
        ChangeAuthHeaderSpec(header="Authorization", from_scheme="token", to_scheme="Bearer"),
    )
    assert state.patch is not None
    files = ["acme_shop/acmepay.py", "tests/conftest.py", "tests/test_billing.py", "test_x.py"]
    updated = {A: ["tests/test_billing.py", "test_x.py"]}
    patch = state.patch.model_copy(update={"files": files, "test_expectations": updated})
    state = state.model_copy(update={"patch": patch})

    (pr,) = _compose(state)

    assert (
        "**Auth header:** `Authorization` now uses the `Bearer` scheme  \n"
        "Test expectations updated in: `tests/test_billing.py`, `test_x.py`\n"
    ) in pr.body

    (plain,) = _compose(_with_transforms(*state.events[0].transforms))
    assert "Test expectations updated in" not in plain.body
    no_auth = _with_transforms(ChangeDefaultSpec(pointer="limit", from_value=10, to_value=100))
    no_auth = no_auth.model_copy(update={"patch": state.patch})
    (other,) = _compose(no_auth)
    assert "Test expectations updated in" not in other.body


def test_pr_body_lists_test_expectations_a_version_bump_updated() -> None:
    state = _with_transforms(
        BumpVersionSpec(header="Acme-Version", from_version="2026-05-01", to_version="2026-11-01"),
    )
    assert state.patch is not None
    patch = state.patch.model_copy(update={"test_expectations": {A: ["tests/test_billing.py"]}})

    (pr,) = _compose(state.model_copy(update={"patch": patch}))
    (plain,) = _compose(state)

    assert "Test expectations updated in: `tests/test_billing.py`" in pr.body
    assert "Test expectations updated in" not in plain.body


@pytest.mark.parametrize(
    ("code_versions", "named"),
    [
        (["2026-03-01"], "2026-03-01"),
        (["2026-03-01", "2026-05-01"], "2026-03-01 and 2026-05-01"),
        (["2026-03-01", "2026-04-01", "2026-05-01"], "2026-03-01, 2026-04-01 and 2026-05-01"),
        (["2025-01-01", "2026-04-01", "2026-11-01"], "2026-04-01"),  # the one the bump moves
        (["2025-01-01"], "2026-05-01"),
        ([], "2026-05-01"),
    ],
)
def test_pr_intro_names_the_version_the_code_had(code_versions: list[str], named: str) -> None:
    state = _with_transforms(
        BumpVersionSpec(
            header="Acme-Version",
            from_version="2026-05-01",
            to_version="2026-11-01",
            also_from=("2026-03-01", "2026-04-01"),
        ),
    )
    [report] = state.impacts
    report = report.model_copy(update={"code_versions": code_versions})

    (pr,) = _compose(state.model_copy(update={"impacts": [report]}))

    assert pr.body.startswith(f"Migrates 1 change from acmepay API {named} to 2026-11-01. ")


def _bumped(summary: str, code_versions: list[str]) -> RunState:
    """A version bump that starts from three versions, in code that sends `code_versions`."""
    state = _with_transforms(
        BumpVersionSpec(
            header="Acme-Version",
            from_version="2026-05-01",
            to_version="2026-11-01",
            also_from=("2026-03-01", "2026-04-01"),
        ),
    )
    [event], [report] = state.events, state.impacts
    return state.model_copy(
        update={
            "events": [event.model_copy(update={"summary": summary})],
            "impacts": [report.model_copy(update={"code_versions": code_versions})],
        }
    )


BUMP_SUMMARY = (
    "Send `Acme-Version: 2026-11-01`, the version this release's fixes are written\n"
    "for (was `2026-05-01`)."
)


@pytest.mark.parametrize(
    ("code_versions", "was"),
    [
        (["2026-03-01"], "(was `2026-03-01`)"),
        (["2026-03-01", "2026-05-01"], "(was `2026-03-01` and `2026-05-01`)"),
        ([], "(was `2026-05-01`)"),  # not known: the manifest's own text
    ],
)
def test_a_bumps_summary_names_the_versions_the_code_had(
    code_versions: list[str], was: str
) -> None:
    (pr,) = _compose(_bumped(BUMP_SUMMARY, code_versions))

    assert f"for {was}.\n" in pr.body
    assert pr.body.count("(was ") == 1


def test_only_the_was_phrase_of_a_summary_is_corrected() -> None:
    rest = " Requests pinned to `2026-05-01` stop working."

    (pr,) = _compose(_bumped(BUMP_SUMMARY + rest, ["2026-03-01"]))

    assert f"for (was `2026-03-01`).{rest}\n" in pr.body


def test_a_bump_that_starts_from_one_version_keeps_its_summary() -> None:
    state = _bumped(BUMP_SUMMARY, ["2026-03-01"])
    [event] = state.events
    one = BumpVersionSpec(header="Acme-Version", from_version="2026-05-01", to_version="2026-11-01")

    (pr,) = _compose(
        state.model_copy(update={"events": [event.model_copy(update={"transforms": [one]})]})
    )

    assert "for (was `2026-05-01`).\n" in pr.body


def _sending(versions: list[str], moved: dict[str, list[str]] | None = None) -> RunState:
    """A run whose version bump found `versions` in the code, and moved `moved`."""
    state = _with_transforms(
        BumpVersionSpec(header="Acme-Version", from_version="2026-05-01", to_version="2026-11-01"),
    )
    [report] = state.impacts
    assert state.patch is not None
    return state.model_copy(
        update={
            "impacts": [report.model_copy(update={"code_versions": versions})],
            "patch": state.patch.model_copy(update={"moved_versions": moved or {}}),
        }
    )


@pytest.mark.parametrize(
    ("versions", "named"),
    [
        (["2027-02-01"], "2027-02-01"),
        (["2026-11-01"], "2026-11-01"),  # the release's own version
        (["2026-11-01", "2027-02-01"], "2026-11-01 and 2027-02-01"),
    ],
)
def test_a_pr_for_a_release_the_code_is_past_moves_no_version(
    versions: list[str], named: str
) -> None:
    (pr,) = _compose(_sending(versions))

    assert pr.title == "fix(acmepay): update code for API 2026-11-01"
    assert pr.body.startswith(
        "Updates the code for 1 change in acmepay API 2026-11-01. The code already sends "
        f"{named}, so no version moves. The fix was verified against the 2026-11-01 spec, "
        "not just the repo's tests.\n"
    )


@pytest.mark.parametrize(
    ("versions", "moved"),
    [
        (["2026-05-01"], None),
        (["2026-05-01", "2027-02-01"], None),  # one place is still on the old version
        ([], None),  # unclear
        (["next"], None),  # undated
        (["2027-02-01"], {A: ["2026-05-01"]}),  # an imported constant the scan didn't read
    ],
)
def test_a_pr_that_may_move_a_version_is_still_a_migration(
    versions: list[str], moved: dict[str, list[str]] | None
) -> None:
    (pr,) = _compose(_sending(versions, moved))

    assert pr.title == "fix(acmepay): migrate to API 2026-11-01"
    assert pr.body.startswith("Migrates 1 change from acmepay API 2026-05-01 to 2026-11-01. ")


def test_an_issue_for_a_release_the_code_is_past_keeps_its_title() -> None:
    state = _sending(["2027-02-01"])
    event = state.events[0]
    decision = Decision(change_id=event.change_id, action="issue", reasons=["x"])

    (issue,) = _compose(state.model_copy(update={"decisions": [decision]}))

    assert issue.title == "acmepay API 2026-11-01: action needed"
    # The scan finds the calls a change touches, not whether they are already right.
    assert issue.body.startswith(
        "1 change in acmepay API 2026-11-01 may affect this repo and could not be fixed and "
        "verified automatically. The code already sends 2027-02-01, so it may be right "
        "already: check the calls below, and close this issue if it is.\n"
    )


def test_an_issue_for_a_release_the_code_is_not_past_says_it_affects_the_repo() -> None:
    state = _sending(["2026-05-01"])
    decision = Decision(change_id=state.events[0].change_id, action="issue", reasons=["x"])

    (issue,) = _compose(state.model_copy(update={"decisions": [decision]}))

    assert issue.body.startswith(
        "1 change in acmepay API 2026-11-01 affect this repo and could not be fixed and "
        "verified automatically.\n"
    )


def test_report_only_kind_gets_the_admin_block_whatever_the_manifest_says() -> None:
    state = _state({A: "issue"})
    event = state.events[0].model_copy(update={"kind": "auth-scope-required", "fixability": "auto"})
    state = state.model_copy(update={"events": [event], "patch": None})

    (issue,) = _compose(state)

    assert "**Admin action needed:**" in issue.body
    assert issue.body.startswith(
        "1 change in acmepay API 2026-11-01 needs action outside this repo's code."
    )


OLD_INTRO = (
    "2 changes in acmepay API 2026-11-01 affect this repo "
    "and could not be fixed and verified automatically."
)


def test_non_auth_report_only_changes_render_as_before() -> None:
    """A report_only change that is not an auth kind (a rate limit, an oasdiff id the
    manifest marks report_only) keeps the plain guidance quote and the old intro: its
    guidance often says no change is needed at all."""
    state = _state({A: "issue", B: "issue"})
    rate = state.events[0].model_copy(
        update={"kind": "rate-limit-changed", "guidance": "No code changes needed."}
    )
    oasdiff = state.events[1].model_copy(update={"fixability": "report_only"})
    state = state.model_copy(update={"events": [rate, oasdiff], "patch": None})

    (issue,) = _compose(state)

    assert issue.body.startswith(OLD_INTRO)
    assert "Admin action" not in issue.body
    assert "outside this repo's code" not in issue.body
    assert "> No code changes needed.\n" in issue.body
    assert "> Exchange tok_* tokens first.\n" in issue.body


def test_mixed_auth_and_non_auth_report_only_issue() -> None:
    """An auth scope next to a non-auth report_only change: not all-admin, so the old
    intro; the auth change still has its admin block, the other none."""
    state = _state({A: "issue", B: "issue"})
    scope = state.events[0].model_copy(update={"kind": "auth-scope-required"})
    rate = state.events[1].model_copy(update={"kind": "rate-limit-changed"})
    state = state.model_copy(update={"events": [scope, rate], "patch": None})

    (issue,) = _compose(state)

    assert issue.body.startswith(OLD_INTRO)
    scope_section, rate_section = issue.body.split(f"### `{B}`")
    assert "**Admin action needed:** no code change in this repo fixes this." in scope_section
    assert "Admin action" not in rate_section


def test_updated_test_expectations_come_from_the_updater_once_per_change() -> None:
    """Only the files the auth updater returned for that change: not every test file the
    patch touched (an LLM edit, a non-.py fixture), and not again under a second change."""
    auth = ChangeAuthHeaderSpec(header="Authorization", from_scheme="token", to_scheme="Bearer")
    state = _state({A: "draft_pr", B: "draft_pr"})
    events = [e.model_copy(update={"transforms": [auth]}) for e in state.events]
    assert state.patch is not None
    files = ["tests/test_billing.py", "tests/test_llm_edit.py", "tests/fixtures/auth.json"]
    patch = state.patch.model_copy(
        update={"files": files, "test_expectations": {A: ["tests/test_billing.py"]}}
    )
    state = state.model_copy(update={"events": events, "patch": patch})

    (pr,) = _compose(state)

    assert pr.body.count("Test expectations updated in:") == 1
    assert "Test expectations updated in: `tests/test_billing.py`\n" in pr.body
    assert "test_llm_edit" not in pr.body
    assert "auth.json" not in pr.body


_UNTRUSTED_PAYLOADS = [
    "@acme/security",
    "[here](https://evil.example)",
    "![x](https://evil.example/i.png)",
    "<https://evil.example>",
    "see https://evil.example now",
    "www.evil.example",
]


def _untrusted_state(field: str, payload: str) -> RunState:
    state = _state({A: "draft_pr"}, detail=payload if field == "outcome detail" else "")
    event = state.events[0]
    if field == "summary":
        event = event.model_copy(update={"summary": payload})
    elif field == "guidance":
        event = event.model_copy(update={"guidance": payload})
    update: dict[str, object] = {"events": [event]}
    if field == "routing reason":  # it can name a file of the scanned repo
        reason = f"locked at {payload}/uv.lock:1"
        update["decisions"] = [d.model_copy(update={"reasons": [reason]}) for d in state.decisions]
    if field == "critic objection":
        assert state.verification is not None
        objection = CriticObjection(change_id=A, file=payload, line=10, problem=payload)
        update["verification"] = state.verification.model_copy(update={"objections": [objection]})
    return state.model_copy(update=update)


@pytest.mark.parametrize(
    "field", ["summary", "guidance", "outcome detail", "critic objection", "routing reason"]
)
@pytest.mark.parametrize("payload", _UNTRUSTED_PAYLOADS)
def test_untrusted_text_is_inert_in_the_pr_body(field: str, payload: str) -> None:
    [pr] = _compose(_untrusted_state(field, payload))

    assert "https://evil.example" not in pr.body
    assert "www.evil.example" not in pr.body
    assert "@acme" not in pr.body
    assert "<https" not in pr.body
    # Every `](` is escaped, so no link or image can form.
    assert all(pr.body[i - 1] == "\\" for i in (m.start() for m in re.finditer(r"\]\(", pr.body)))


def test_a_routing_reason_keeps_its_link_to_a_github_item() -> None:
    """`merge only once the code is migrated: <change> (<PR>)` is there to be followed."""
    state = _state({A: "draft_pr"})
    url = "https://github.com/acme/shop/pull/7"
    reasons = [f"merge later: x ({url})", "https://github.com/acme/shop/pull/7@evil.example"]
    decisions = [d.model_copy(update={"reasons": reasons}) for d in state.decisions]

    [pr] = _compose(state.model_copy(update={"decisions": decisions}))

    assert f"x ({url}); " in pr.body
    assert "https://github.com/acme/shop/pull/7@" not in pr.body


def test_evidence_urls_stay_links() -> None:
    [pr] = _compose(_state({A: "draft_pr"}))

    assert f"- {EVIDENCE}" in pr.body


@pytest.mark.parametrize("payload", _UNTRUSTED_PAYLOADS)
def test_a_model_reported_client_is_inert_in_the_pr_body(payload: str) -> None:
    state = _state({A: "draft_pr"})
    impacts = [
        impact.model_copy(
            update={
                "call_sites": [s.model_copy(update={"client": payload}) for s in impact.call_sites]
            }
        )
        for impact in state.impacts
    ]

    [pr] = _compose(state.model_copy(update={"impacts": impacts}))

    assert "https://evil.example" not in pr.body
    assert "www.evil.example" not in pr.body
    assert "@acme" not in pr.body
    assert "<https" not in pr.body
    assert all(pr.body[i - 1] == "\\" for i in (m.start() for m in re.finditer(r"\]\(", pr.body)))
