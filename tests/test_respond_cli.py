"""`apimend respond`: the CLI around `respond_github`, with the orchestrator stubbed."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner, Result

from apimend import cli
from apimend.cli import app
from apimend.errors import GitHubError
from apimend.orchestrator.respond import RespondResult

ROOT = Path(__file__).resolve().parents[1]
OPTIONS = [
    "--manifest",
    str(ROOT / "src/apimend/registry/providers/acmepay/acmepay-2026-11-01.yaml"),
    "--spec",
    str(ROOT / "tests/fixtures/acmepay/openapi-2026-05-01.json"),
    "--to-spec",
    str(ROOT / "tests/fixtures/acmepay/openapi-2026-11-01.json"),
]
TOKEN = "ghs_FAKEtoken0123456789"
ENV: dict[str, str | None] = {
    "GITHUB_TOKEN": TOKEN,
    "GITHUB_REPOSITORY": "acme/shop",
    "GITHUB_EVENT_PATH": None,
}

runner = CliRunner()


# A trusted collaborator's comment on PR #1: passes the static event filters.
COMMENT_EVENT: dict[str, Any] = {
    "action": "created",
    "issue": {"number": 1, "pull_request": {"url": "https://api.github.test/pulls/1"}},
    "comment": {
        "id": 5,
        "body": "/apimend fix x",
        "author_association": "COLLABORATOR",
        "user": {"login": "alice", "type": "User"},
    },
}


def _event(tmp_path: Path, payload: Any = None) -> Path:
    path = tmp_path / "event.json"
    path.write_text(json.dumps(payload if payload is not None else COMMENT_EVENT))
    return path


def _invoke(repo: Path, env: dict[str, str | None], *extra: str) -> Result:
    return runner.invoke(app, ["respond", str(repo), *OPTIONS, *extra], env=env)


def _stub(monkeypatch: pytest.MonkeyPatch, result: RespondResult | Exception) -> dict[str, Any]:
    seen: dict[str, Any] = {}

    async def fake(*args: Any, **kwargs: Any) -> RespondResult:
        seen["event"] = kwargs["event"]
        seen["target"] = kwargs["target"]
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(cli, "respond_github", fake)
    return seen


def test_respond_cli_ignored_event_exits_0(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _stub(monkeypatch, RespondResult(action="ignored", reason="the commenter is a bot"))

    result = _invoke(tmp_path, ENV, "--event", str(_event(tmp_path)))

    assert result.exit_code == 0, result.output
    assert "ignored: the commenter is a bot" in result.stdout


def test_respond_cli_reads_github_event_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _stub(monkeypatch, RespondResult(action="replied", reason="pushed", reply_id=7))
    event = _event(tmp_path, {**COMMENT_EVENT, "marker": 1})

    result = _invoke(tmp_path, {**ENV, "GITHUB_EVENT_PATH": str(event)})

    assert result.exit_code == 0, result.output
    assert seen["event"] == {**COMMENT_EVENT, "marker": 1}
    assert seen["target"].repo == "acme/shop"
    assert "replied" in result.stdout
    assert TOKEN not in result.output


def test_respond_cli_error_before_reply_exits_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub(monkeypatch, GitHubError("GitHub said no"))

    result = _invoke(tmp_path, ENV, "--event", str(_event(tmp_path)))

    assert result.exit_code == 1
    assert "GitHub said no" in result.stderr


def test_respond_cli_nothing_to_do_exits_0(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _stub(monkeypatch, RespondResult(action="nothing_to_do", reason="no requests"))

    result = _invoke(tmp_path, ENV, "--event", str(_event(tmp_path)))

    assert result.exit_code == 0
    assert "nothing_to_do: no requests" in result.stdout


def test_respond_cli_requires_event(tmp_path: Path) -> None:
    result = _invoke(tmp_path, ENV)

    assert result.exit_code == 1
    assert "--event" in result.stderr


@pytest.mark.parametrize("content", ["not json", "[1, 2]"])
def test_respond_cli_rejects_bad_event_file(tmp_path: Path, content: str) -> None:
    path = tmp_path / "event.json"
    path.write_text(content)

    result = _invoke(tmp_path, ENV, "--event", str(path))

    assert result.exit_code == 1
    assert "event" in result.stderr
    assert "Traceback" not in result.output


def test_respond_cli_missing_event_file(tmp_path: Path) -> None:
    result = _invoke(tmp_path, ENV, "--event", str(tmp_path / "nope.json"))

    assert result.exit_code == 1
    assert "event" in result.stderr


def test_respond_cli_requires_github_repo(tmp_path: Path) -> None:
    result = _invoke(tmp_path, {**ENV, "GITHUB_REPOSITORY": None}, "--event", str(_event(tmp_path)))

    assert result.exit_code == 1
    assert "--github-repo" in result.stderr


def _bot_event() -> dict[str, Any]:
    comment = {**COMMENT_EVENT["comment"], "user": {"login": "ci[bot]", "type": "Bot"}}
    return {**COMMENT_EVENT, "comment": comment}


@pytest.mark.parametrize(
    ("payload", "reason"),
    [
        (_bot_event(), "the commenter is a bot"),
        ({"action": "created"}, "not a comment or review on a pull request"),
        (
            {**COMMENT_EVENT, "issue": {"number": 1}},
            "not a comment or review on a pull request",
        ),
    ],
)
def test_respond_cli_filters_the_event_before_loading_anything(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, payload: dict[str, Any], reason: str
) -> None:
    seen = _stub(monkeypatch, RespondResult(action="replied", reason="should not run"))

    def no_fetch(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("specs are not fetched for an ignored event")

    monkeypatch.setattr(cli, "_spec_document", no_fetch)
    event = _event(tmp_path, payload)
    broken = tmp_path / "broken-manifest.yaml"
    broken.write_text("release: [not a manifest\n")  # never read for an ignored event
    options = ["--manifest", str(broken), "--event", str(event)]

    result = runner.invoke(app, ["respond", str(tmp_path), *options], env=ENV)

    assert result.exit_code == 0, result.output
    assert f"ignored: {reason}" in result.stdout
    assert seen == {}
