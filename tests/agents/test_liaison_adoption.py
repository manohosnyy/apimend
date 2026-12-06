from __future__ import annotations

import asyncio
import re
from pathlib import Path

from apimend.agents.liaison import (
    MAX_DIGEST_BODY,
    Opportunity,
    StaticLiaison,
    render_digest,
    with_opportunities,
)
from apimend.models import (
    ChangeEvent,
    Decision,
    DigestEntry,
    DigestState,
    OperationRef,
    RunState,
    Stage,
)
from apimend.tools.github import parse_digest_meta, parse_meta

A = "acmepay/2026-11-01/charges-source-renamed"


def _state() -> RunState:
    event = ChangeEvent(
        change_id=A,
        provider="acmepay",
        release="acmepay-2026-11-01",
        from_version="2026-05-01",
        to_version="2026-11-01",
        kind="request-property-removed",
        category="breaking",
        severity="error",
        operation=OperationRef(method="POST", path="/v1/charges"),
        location="request.body",
        pointer="/source",
        fixability="auto",
        provenance="community",
        summary="`source` replaced by `payment_method`.",
    )
    return RunState(
        run_id="run-1",
        repo=Path("/repo"),
        stage=Stage.VERIFIED,
        events=[event],
        decisions=[Decision(change_id=A, action="pr", reasons=["autonomy `pr`"])],
    )


def _live_links(text: str) -> list[int]:
    """Offsets of `](` preceded by an even number (zero included) of backslashes."""
    live: list[int] = []
    for m in re.finditer(r"(\\*)\]\(", text):
        if len(m.group(1)) % 2 == 0:
            live.append(m.start())
    return live


def _entry(n: int, **kw: object) -> DigestEntry:
    base: dict[str, object] = {
        "change_id": f"acmepay/2026-11-0{n}/feature-{n}",
        "provider": "acmepay",
        "release": f"2026-11-0{n}",
        "published": f"2026-11-0{n}",
        "change_digest": f"d{n}",
        "summary": f"Feature {n} summary",
        "benefit": f"Benefit {n}",
        "suggest_when": f"When you do thing {n}",
        "sites": [f"app/pay{n}.py:{n}"],
        "first_seen_run": f"run-{n}",
    }
    base.update(kw)
    return DigestEntry.model_validate(base)


def test_render_digest_lists_entries_newest_release_first_with_block_last() -> None:
    state = DigestState(entries=[_entry(3, adopted_in=7), _entry(1)])
    body, rendered = render_digest(state)
    assert rendered == state
    assert body.index("Feature 3 summary") < body.index("Feature 1 summary")
    assert "`app/pay3.py:3`" in body
    assert "Suggested when:" in body
    assert "Adopted in #7" in body
    assert "First seen in run `run-1`" in body
    assert "apimend never merges" in body
    assert body.rstrip().endswith("-->")
    assert parse_digest_meta(body) == state


def test_render_empty_digest_is_valid() -> None:
    body, rendered = render_digest(DigestState(entries=[]))
    assert "No open API opportunities right now." in body
    assert parse_digest_meta(body) == rendered


def test_render_digest_drops_oldest_to_fit_60000() -> None:
    long = "x" * 240
    sites = [f"{'p' * 190}.py:{i}" for i in range(10)]
    entries = [
        _entry(1 + i % 9, change_id=f"acmepay/r/f-{i:03d}", summary=long, benefit=long, sites=sites)
        for i in range(50)
    ]
    state = DigestState(entries=entries)
    body, rendered = render_digest(state)
    assert len(body) <= MAX_DIGEST_BODY
    assert 0 < len(rendered.entries) < len(entries)
    assert rendered.entries == entries[: len(rendered.entries)]
    assert parse_digest_meta(body) == rendered


def test_digest_neutralises_mentions_refs_and_links() -> None:
    nasty = "@team see #12 and GH-3 [x](http://e) ![i](u) <b>"
    state = DigestState(
        entries=[_entry(1, summary=nasty, benefit=nasty, suggest_when=nasty, provider="@acme")]
    )
    body, _ = render_digest(state)
    visible = body.split("<!-- apimend:digest", 1)[0]
    assert "@team" not in visible
    assert "#12" not in visible
    assert "GH-3" not in visible
    assert _live_links(visible) == []
    assert "<b>" not in visible
    assert "\\[x\\]" in visible


def _delivery_body() -> str:
    return asyncio.run(StaticLiaison().compose(_state()))[0].body


OPPS = [
    Opportunity(change_id="acmepay/r/f-1", summary="New [x](http://e) @team", benefit="Faster #3")
]


def test_with_opportunities_inserts_before_footer_and_keeps_meta_last() -> None:
    body = _delivery_body()
    out = with_opportunities(body, OPPS)
    assert "## Related API opportunities" in out
    assert out.index("## Related API opportunities") < out.index("apimend never merges")
    assert out.rstrip().endswith("-->")
    assert out.count("<!-- apimend:meta") == 1
    assert parse_meta(out) == parse_meta(body)
    assert "@team" not in out
    assert "#3" not in out
    assert _live_links(out) == []


def test_with_opportunities_without_footer_goes_before_meta_or_appends() -> None:
    out = with_opportunities("hello\n<!-- apimend:meta {} -->\n", OPPS)
    assert out.index("## Related") < out.index("<!-- apimend:meta")
    assert out.rstrip().endswith("-->")
    plain = with_opportunities("hello\n", OPPS)
    assert plain.startswith("hello")
    assert "## Related API opportunities" in plain


def test_with_no_opportunities_is_identity() -> None:
    body = _delivery_body()
    assert with_opportunities(body, []) == body


def test_feature_liaison_title_and_intro() -> None:
    state = _state()
    plain = asyncio.run(StaticLiaison().compose(state))[0]
    feat = asyncio.run(StaticLiaison(features=True).compose(state))[0]
    assert plain.title == "fix(acmepay): migrate to API 2026-11-01"
    assert feat.title == "feat(acmepay): adopt API 2026-11-01 features"
    assert "Opt-in feature PR" in feat.body
    assert "`adoption: pr`" in feat.body


def test_backslash_cannot_reopen_a_link() -> None:
    nasty = "\\[x\\](http://e) !\\[i\\](u)"
    entry = _entry(
        1,
        summary=nasty,
        benefit=nasty,
        suggest_when=nasty,
        provider="[p](http://e)",
        release="[r](http://e)",
        change_id="acmepay/[c](http://e)",
    )
    body, _ = render_digest(DigestState(entries=[entry]))
    visible = body.split("<!-- apimend:digest", 1)[0]
    assert _live_links(visible) == []
    notes = with_opportunities(
        "x\n---\n\n" + "apimend never merges: a human reviews and merges this change.\n",
        [Opportunity(change_id="c", summary=nasty, benefit=nasty)],
    )
    assert _live_links(notes) == []


def test_digest_summary_cannot_open_a_fence_or_heading() -> None:
    """F4: the summary sits on its own line; a leading fence, heading, quote, list marker
    or ordered-list number must not take effect."""
    for summary in ("```python", "# Big heading", "> quoted", "- item", "+ item", "1. first"):
        body, _ = render_digest(DigestState(entries=[_entry(1, summary=summary)]))
        visible = body.split("<!-- apimend:digest", 1)[0]
        [line] = [
            ln for ln in visible.splitlines() if summary.split()[-1] in ln and "###" not in ln
        ]
        assert not line.startswith(summary.split()[0][0]), line
    body, _ = render_digest(DigestState(entries=[_entry(1, summary="```python")]))
    assert not any(ln.startswith("```") for ln in body.splitlines())
