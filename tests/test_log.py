from __future__ import annotations

import io
import json
from typing import Any

import pytest

from apimend.errors import ConfigError
from apimend.log import REDACTED, configure_logging, get_logger, redact_sensitive


def _redact(**event: Any) -> dict[str, Any]:
    return dict(redact_sensitive(None, "info", event))


@pytest.mark.parametrize(
    "key",
    [
        "authorization",
        "Authorization",
        "headers",
        "body",
        "json",
        "payload",
        "cookie",
        "Set-Cookie",
        "password",
        "api_key",
        "Api-Key",
        "access_token",
        "github_token",
        "client_secret",
        "stripe_secret_key",
    ],
)
def test_sensitive_keys_are_redacted(key: str) -> None:
    assert _redact(**{key: "sk_live_abc"})[key] == REDACTED


def test_non_sensitive_keys_pass_through() -> None:
    event = _redact(event="scan.done", repo="examples/sample-repo", call_sites=3)
    assert event == {"event": "scan.done", "repo": "examples/sample-repo", "call_sites": 3}


def test_sensitive_keys_inside_nested_mappings_are_redacted() -> None:
    event = _redact(request={"method": "POST", "headers": {"Authorization": "token x"}})
    assert event["request"] == {"method": "POST", "headers": REDACTED}


def test_configured_logger_writes_redacted_json_to_the_given_stream() -> None:
    stream = io.StringIO()
    configure_logging(level="info", json_output=True, stream=stream)

    get_logger("apimend.test").info("call.sent", path="/v1/charges", authorization="token sk")

    record = json.loads(stream.getvalue())
    assert record["event"] == "call.sent"
    assert record["level"] == "info"
    assert record["path"] == "/v1/charges"
    assert record["authorization"] == REDACTED
    assert "token sk" not in stream.getvalue()


def test_messages_below_the_configured_level_are_dropped() -> None:
    stream = io.StringIO()
    configure_logging(level="warning", json_output=True, stream=stream)

    get_logger("apimend.test").info("too.chatty")

    assert stream.getvalue() == ""


def test_unknown_level_is_rejected() -> None:
    with pytest.raises(ConfigError, match="verbose"):
        configure_logging(level="verbose")


def test_sensitive_keys_inside_lists_of_mappings_are_redacted() -> None:
    event = _redact(requests=[{"path": "/v1/charges", "headers": {"Authorization": "t"}}])
    assert event["requests"] == [{"path": "/v1/charges", "headers": REDACTED}]


@pytest.mark.parametrize("json_output", [False, True])
def test_exception_tracebacks_never_show_local_variables(json_output: bool) -> None:
    stream = io.StringIO()
    configure_logging(level="info", json_output=json_output, stream=stream)

    def send() -> None:
        headers = {"Authorization": "Bearer sk_live_LEAKED"}
        raise RuntimeError(f"request failed with {len(headers)} headers")

    try:
        send()
    except RuntimeError:
        get_logger("apimend.test").exception("send.failed")

    output = stream.getvalue()
    assert "RuntimeError" in output  # the traceback itself is still useful
    assert "sk_live_LEAKED" not in output


def test_a_logger_created_before_configuration_follows_the_later_configuration(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Modules create their logger at import time, before the CLI configures logging.
    Those loggers must still honour the level and stream set later (stdout stays clean)."""
    early = get_logger("apimend.early")
    stream = io.StringIO()
    configure_logging(level="warning", json_output=True, stream=stream)

    early.info("too.chatty")
    early.warning("kept", path="/v1/charges")

    assert [json.loads(line)["event"] for line in stream.getvalue().splitlines()] == ["kept"]
    assert json.loads(stream.getvalue())["logger"] == "apimend.early"
    assert capsys.readouterr().out == ""
