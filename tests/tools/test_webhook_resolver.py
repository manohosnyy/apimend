from __future__ import annotations

from pathlib import Path
from textwrap import dedent

import pytest

from apimend.errors import ToolError
from apimend.tools.webhook_resolver import (
    WebhookHandler,
    find_webhook_handlers,
    find_webhook_handlers_by_event,
    find_webhook_handlers_in_source,
    handler_at,
    handler_in_file,
)

EVENT = "charge.succeeded"


def _find(source: str, file: str = "hooks.py") -> tuple[list[WebhookHandler], list[str]]:
    return find_webhook_handlers_in_source(dedent(source), file, EVENT)


def _sites(handlers: list[WebhookHandler]) -> list[tuple[int, int, str, str | None, str | None]]:
    return [(h.line, h.column, h.style, h.event_var, h.function) for h in handlers]


def test_branch_on_subscript() -> None:
    handlers, notes = _find(
        """\
        def handle(event):
            if event["type"] == "charge.succeeded":
                charge = event["data"]["object"]
                return charge["source"]
        """
    )

    assert handlers == [
        WebhookHandler(
            file="hooks.py",
            line=2,
            column=8,
            style="branch",
            event_var="event",
            function="handle",
        )
    ]
    assert handlers[0].client == "webhook:branch"
    assert handlers[0].reason == ""
    assert notes == []


def test_branch_literal_on_left_and_get_and_attribute() -> None:
    handlers, _ = _find(
        """\
        def a(event):
            if "charge.succeeded" == event["type"]:
                pass

        def b(payload, verbose=False):
            if payload.get("type") == "charge.succeeded":
                pass

        def c(evt):
            if evt.type == "charge.succeeded":
                pass

        def d(body, *, strict=True):
            if body.get("event_type", "") == "charge.succeeded":
                pass
        """
    )

    assert _sites(handlers) == [
        (2, 8, "branch", "event", "a"),
        (6, 8, "branch", "payload", "b"),
        (10, 8, "branch", "evt", "c"),
        (14, 8, "branch", "body", "d"),
    ]


def test_branch_through_type_alias() -> None:
    handlers, _ = _find(
        """\
        def handle(event):
            kind = event["type"]
            if kind == "charge.succeeded":
                pass

        def rebound(event):
            kind = event["type"]
            kind = kind.lower()
            if kind == "charge.succeeded":
                pass
        """
    )

    assert _sites(handlers) == [(3, 8, "branch", "event", "handle")]


def test_match_case() -> None:
    handlers, _ = _find(
        """\
        def handle(event):
            match event["type"]:
                case "charge.failed":
                    pass
                case "charge.succeeded":
                    pass
        """
    )

    assert _sites(handlers) == [(5, 14, "branch", "event", "handle")]


def test_elif_branch_column() -> None:
    handlers, _ = _find(
        """\
        def handle(event):
            if event["type"] == "charge.failed":
                pass
            elif event["type"] == "charge.succeeded":
                pass
        """
    )

    assert _sites(handlers) == [(4, 10, "branch", "event", "handle")]


def test_routing_table() -> None:
    handlers, notes = _find(
        """\
        def on_charge(event):
            pass

        def on_other(event):
            pass

        HANDLERS = {
            "charge.succeeded": on_charge,
            "charge.failed": on_other,
        }
        """
    )

    assert _sites(handlers) == [(1, 1, "table", "event", "on_charge")]
    assert handlers[0].client == "webhook:table"
    assert notes == []


def test_routing_table_async_def_is_reported_at_async() -> None:
    handlers, _ = _find(
        """\
        import sys

        if sys.version_info >= (3, 11):
            async def on_charge(event, *, dry_run=False):
                pass

        HANDLERS = {"charge.succeeded": on_charge}
        """
    )

    assert _sites(handlers) == [(4, 5, "table", "event", "on_charge")]


def test_routing_table_to_imported_name_is_a_note() -> None:
    handlers, notes = _find(
        """\
        from acme.handlers import on_charge

        HANDLERS = {"charge.succeeded": on_charge, "charge.failed": on_charge}
        """,
        file="acme/hooks.py",
    )

    assert handlers == []
    assert notes == [
        "acme/hooks.py:3: routing table maps charge.succeeded to imported name on_charge;"
        " not followed"
    ]


def test_routing_table_to_lambda_is_a_note() -> None:
    handlers, notes = _find('HANDLERS = {"charge.succeeded": lambda e: None}\n')

    assert handlers == []
    assert notes == ["hooks.py:1: routing table maps charge.succeeded to a lambda; not followed"]


def test_decorator_registration() -> None:
    handlers, _ = _find(
        """\
        from acme import webhooks

        @webhooks.on("charge.succeeded")
        def on_charge(event, *, retry=False):
            pass

        @webhooks.on("charge.failed")
        def on_failed(event):
            pass

        @webhooks.on("charge.succeeded")
        def on_x(event, context):
            pass
        """
    )

    assert _sites(handlers) == [
        (4, 1, "decorator", "event", "on_charge"),
        (12, 1, "decorator", "event", None),
    ]
    assert handlers[0].client == "webhook:decorator"
    assert handlers[1].reason == "on_x needs more than one argument"


def test_function_handler_without_payload_parameter() -> None:
    handlers, _ = _find(
        """\
        @webhooks.on("charge.succeeded")
        def on_charge():
            pass
        """
    )

    assert _sites(handlers) == [(2, 1, "decorator", None, None)]
    assert handlers[0].reason == "takes no payload parameter"


def test_other_events_are_ignored() -> None:
    handlers, notes = _find(
        """\
        def on_failed(event):
            pass

        def handle(event):
            if event["type"] == "charge.failed":
                pass
            if event["kind"] == "charge.succeeded":
                pass
            if event["type"] != "charge.succeeded":
                pass

        LABELS = {"charge.succeeded": "Payment received"}
        HANDLERS = {"charge.failed": on_failed}

        @webhooks.on("charge.failed")
        def on_other(event):
            pass
        """
    )

    assert handlers == []
    assert notes == []


def test_flask_view_branch_is_not_callable() -> None:
    handlers, _ = _find(
        """\
        from flask import request

        @app.post("/webhooks/acmepay")
        def acmepay_webhook():
            event = request.get_json()
            if event["type"] == "charge.succeeded":
                pass
            return "", 204
        """
    )

    assert _sites(handlers) == [(6, 8, "branch", "event", None)]
    assert handlers[0].reason == "the payload is not a parameter of acmepay_webhook"


def test_method_handler_is_not_callable() -> None:
    handlers, _ = _find(
        """\
        class Hooks:
            def handle(self, event):
                if event["type"] == "charge.succeeded":
                    pass

            @webhooks.on("charge.succeeded")
            async def on_charge(self, event):
                pass
        """
    )

    assert _sites(handlers) == [
        (3, 12, "branch", "event", None),
        (7, 5, "decorator", "event", None),
    ]
    assert [h.reason for h in handlers] == ["handle is a method", "on_charge is a method"]


def test_nested_and_module_level_branches_are_not_callable() -> None:
    handlers, _ = _find(
        """\
        def outer():
            def inner(event):
                if event["type"] == "charge.succeeded":
                    pass
            return inner

        if payload["type"] == "charge.succeeded":
            pass
        """
    )

    assert _sites(handlers) == [
        (3, 12, "branch", "event", None),
        (7, 4, "branch", "payload", None),
    ]
    assert [h.reason for h in handlers] == [
        "inner is a nested function",
        "the branch is not inside a function",
    ]


def test_payload_not_first_parameter_is_not_callable() -> None:
    handlers, _ = _find(
        """\
        def handle(request, event):
            if event["type"] == "charge.succeeded":
                pass
        """
    )

    assert _sites(handlers) == [(2, 8, "branch", "event", None)]
    assert handlers[0].reason == "handle needs more than one argument"


def test_handler_at_relocates() -> None:
    source = dedent(
        """\
        def handle(event):
            if event["type"] == "charge.succeeded":
                pass
        """
    )
    edited = "import json\n" + source

    found = handler_at(source, "hooks.py", EVENT, 2, 8)
    moved = handler_at(edited, "hooks.py", EVENT, 3, 8)

    assert found is not None
    assert (found.line, found.column, found.function) == (2, 8, "handle")
    assert moved is not None
    assert (moved.line, moved.column) == (3, 8)
    assert handler_at(edited, "hooks.py", EVENT, 2, 8) is None
    assert handler_at(source, "hooks.py", EVENT, 2, 9) is None
    assert handler_at(source, "hooks.py", "charge.failed", 2, 8) is None


def test_handler_in_file_reads_the_repo_file(tmp_path: Path) -> None:
    (tmp_path / "hooks.py").write_text(
        'def handle(event):\n    if event["type"] == "charge.succeeded":\n        pass\n',
        encoding="utf-8",
    )
    (tmp_path / "bad.py").write_bytes(b"\xff\xfe")

    found = handler_in_file(tmp_path, "hooks.py", EVENT, 2, 8)

    assert found is not None
    assert (found.file, found.function) == ("hooks.py", "handle")
    assert handler_in_file(tmp_path, "hooks.py", EVENT, 1, 1) is None
    with pytest.raises(ToolError, match=r"cannot read bad\.py"):
        handler_in_file(tmp_path, "bad.py", EVENT, 1, 1)
    with pytest.raises(ToolError, match="outside the repository"):
        handler_in_file(tmp_path, "../hooks.py", EVENT, 1, 1)


@pytest.mark.parametrize(
    "source",
    [
        # Each holds the event literal, so the resolver gets as far as the parser.
        'def f(:\n    "charge.succeeded"\n',
        '"charge.succeeded"\0\n',
        "(" * 1000 + ")" * 1000 + '\n"charge.succeeded"\n',
    ],
    ids=["syntax-error", "nul-byte", "deep-nesting"],
)
def test_unparseable_source_is_empty(source: str) -> None:
    assert EVENT in source
    assert find_webhook_handlers_in_source(source, "hooks.py", EVENT) == ([], [])
    assert find_webhook_handlers_by_event(source, "hooks.py", [EVENT]) == {}


def test_handlers_by_event_parses_once_for_many_events() -> None:
    source = dedent(
        """\
        def handle(event):
            if event["type"] == "charge.succeeded":
                pass
            elif event["type"] == "charge.failed":
                pass

        HANDLERS = {"charge.refunded": handle}
        """
    )

    found = find_webhook_handlers_by_event(
        source, "hooks.py", ["charge.succeeded", "charge.failed", "charge.refunded", "nope", ""]
    )

    assert {event: _sites(handlers) for event, handlers in found.items()} == {
        "charge.failed": [(4, 10, "branch", "event", "handle")],
        "charge.refunded": [(1, 1, "table", "event", "handle")],
        "charge.succeeded": [(2, 8, "branch", "event", "handle")],
    }
    for event, handlers in found.items():
        assert handlers == find_webhook_handlers_in_source(source, "hooks.py", event)[0]


def test_find_webhook_handlers_walks_the_repo(tmp_path: Path) -> None:
    (tmp_path / "acme").mkdir()
    (tmp_path / "acme" / "hooks.py").write_text(
        'from acme.h import on_charge\nHANDLERS = {"charge.succeeded": on_charge}\n'
    )
    (tmp_path / "acme" / "views.py").write_text(
        'def handle(event):\n    if event["type"] == "charge.succeeded":\n        pass\n'
    )
    (tmp_path / "acme" / "latin1.py").write_bytes(
        b'# \xe9\nif e["type"] == "charge.succeeded": 0\n'
    )

    handlers, notes = find_webhook_handlers(tmp_path, EVENT)

    assert [(h.file, h.line, h.column, h.function) for h in handlers] == [
        ("acme/views.py", 2, 8, "handle")
    ]
    assert notes == [
        "acme/hooks.py:2: routing table maps charge.succeeded to imported name on_charge;"
        " not followed"
    ]
