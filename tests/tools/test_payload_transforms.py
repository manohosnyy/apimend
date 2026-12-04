"""Before/after tests for the `payload_shape_change` codemod (design-doc decision 4)."""

from __future__ import annotations

import os
from pathlib import Path
from textwrap import dedent

import pytest

from apimend.errors import ToolError
from apimend.tools.payload_transforms import (
    apply_payload_shape_change,
    payload_shape_change_in_source,
)
from apimend.tools.transforms import SiteEdit

EVENT = "charge.succeeded"


def _shape(
    source: str,
    sites: list[tuple[int, int]],
    *,
    from_pointer: str = "/source",
    to_pointer: str = "/payment_method",
) -> tuple[str, list[SiteEdit]]:
    return payload_shape_change_in_source(
        dedent(source),
        file="app.py",
        event=EVENT,
        sites=sites,
        pointer="/data/object",
        from_pointer=from_pointer,
        to_pointer=to_pointer,
    )


def _statuses(edits: list[SiteEdit]) -> list[str]:
    return [e.status for e in edits]


def test_subscript_chain() -> None:
    out, edits = _shape(
        """\
        def on_charge_succeeded(event):
            return {"paid_with": event["data"]["object"]["source"]}

        HANDLERS = {"charge.succeeded": on_charge_succeeded}
        """,
        [(1, 1)],
    )

    assert out == dedent(
        """\
        def on_charge_succeeded(event):
            return {"paid_with": event["data"]["object"]["payment_method"]}

        HANDLERS = {"charge.succeeded": on_charge_succeeded}
        """
    )
    assert edits == [SiteEdit(line=1, column=1, status="applied")]


def test_alias_then_subscript() -> None:
    out, edits = _shape(
        """\
        from typing import Any


        def on_charge_succeeded(event: dict[str, Any]) -> dict[str, Any]:
            charge = event["data"]["object"]
            return {
                "charge": charge["id"],
                "amount": charge["amount"],
                "paid_with": charge["source"],
            }


        HANDLERS = {"charge.succeeded": on_charge_succeeded}
        """,
        [(4, 1)],
    )

    assert '"paid_with": charge["payment_method"],' in out
    assert '"charge": charge["id"]' in out
    assert _statuses(edits) == ["applied"]


def test_get_and_in() -> None:
    out, edits = _shape(
        """\
        @webhooks.on("charge.succeeded")
        def handle(event):
            charge = event.get("data", {}).get("object", {})
            if "source" in charge:
                return charge.get('source', "none")
            return None
        """,
        [(2, 1)],
    )

    assert out == dedent(
        """\
        @webhooks.on("charge.succeeded")
        def handle(event):
            charge = event.get("data", {}).get("object", {})
            if "payment_method" in charge:
                return charge.get('payment_method', "none")
            return None
        """
    )
    assert _statuses(edits) == ["applied"]


def test_attribute_access() -> None:
    out, edits = _shape(
        """\
        @router.handler("charge.succeeded")
        async def handle(event):
            return event.data.object.source
        """,
        [(2, 1)],
    )

    assert out.endswith("    return event.data.object.payment_method\n")
    assert _statuses(edits) == ["applied"]


def test_attribute_rename_needs_an_identifier() -> None:
    source = """\
        @router.handler("charge.succeeded")
        def handle(event):
            return event.data.object.source
        """

    out, [edit] = _shape(source, [(2, 1)], to_pointer="/payment-method")

    assert out == dedent(source)
    assert edit.status == "unresolved"
    assert "payment-method" in edit.detail


def test_branch_only_changes_its_own_event() -> None:
    out, edits = _shape(
        """\
        def handle(event):
            charge = event["data"]["object"]
            if event["type"] == "charge.succeeded":
                record(charge["id"], charge["source"])
            elif event["type"] == "charge.failed":
                record(charge["id"], charge["source"])
        """,
        [(3, 8)],
    )

    assert out == dedent(
        """\
        def handle(event):
            charge = event["data"]["object"]
            if event["type"] == "charge.succeeded":
                record(charge["id"], charge["payment_method"])
            elif event["type"] == "charge.failed":
                record(charge["id"], charge["source"])
        """
    )
    assert _statuses(edits) == ["applied"]


def test_match_case_branch() -> None:
    out, edits = _shape(
        """\
        def handle(event):
            match event["type"]:
                case "charge.succeeded":
                    return event["data"]["object"]["source"]
                case "charge.failed":
                    return event["data"]["object"]["source"]
        """,
        [(3, 14)],
    )

    assert out.count('["payment_method"]') == 1
    assert out.count('["source"]') == 1
    assert out.index('["payment_method"]') < out.index('["source"]')
    assert _statuses(edits) == ["applied"]


def test_table_handler() -> None:
    out, edits = _shape(
        """\
        def on_charge_succeeded(payload):
            obj = payload["data"]["object"]
            return obj["source"]

        def on_charge_failed(payload):
            return payload["data"]["object"]["source"]

        HANDLERS = {
            "charge.succeeded": on_charge_succeeded,
            "charge.failed": on_charge_failed,
        }
        """,
        [(1, 1)],
    )

    assert '    return obj["payment_method"]\n' in out
    assert '    return payload["data"]["object"]["source"]\n' in out
    assert _statuses(edits) == ["applied"]


def test_helper_call_is_unresolved_and_untouched() -> None:
    source = dedent(
        """\
        def on_charge_succeeded(event):
            charge = event["data"]["object"]
            save(charge)
            return charge["source"]

        HANDLERS = {"charge.succeeded": on_charge_succeeded}
        """
    )

    out, [edit] = _shape(source, [(1, 1)])

    assert out == source
    assert edit.status == "unresolved"
    assert edit.detail == "`charge` is passed to a call"


@pytest.mark.parametrize(
    ("statement", "detail"),
    [
        ("return charge", "`charge` is returned"),
        ("kept = [charge]", "`charge` is stored"),
        ("for key in charge: pass", "`charge` is iterated"),
        ("copy = {**charge}", "`charge` is spread"),
        ("items = charge.items()", "`charge` is method-called (`.items`)"),
        ('charge["source"] = None', '`charge["source"]` is written'),
        ("f = lambda: charge", "`charge` is used in a nested scope"),
        ('cache[0] = event["data"]', '`event["data"]` is stored'),
    ],
)
def test_escapes_are_unresolved(statement: str, detail: str) -> None:
    source = (
        "def on_charge_succeeded(event):\n"
        '    charge = event["data"]["object"]\n'
        f"    {statement}\n"
        '    return charge["source"]\n'
        "\n"
        'HANDLERS = {"charge.succeeded": on_charge_succeeded}\n'
    )

    out, [edit] = payload_shape_change_in_source(
        source,
        file="app.py",
        event=EVENT,
        sites=[(1, 1)],
        pointer="/data/object",
        from_pointer="/source",
        to_pointer="/payment_method",
    )

    assert out == source
    assert (edit.status, edit.detail) == ("unresolved", detail)


def test_computed_key_is_unresolved() -> None:
    source = dedent(
        """\
        def on_charge_succeeded(event, field="amount"):
            charge = event["data"]["object"]
            return charge[field], charge["source"]

        HANDLERS = {"charge.succeeded": on_charge_succeeded}
        """
    )

    out, [edit] = _shape(source, [(1, 1)])

    assert out == source
    assert edit.status == "unresolved"
    assert edit.detail == "a key of `charge` is computed"


def test_rebound_payload_is_unresolved() -> None:
    source = dedent(
        """\
        def on_charge_succeeded(event, fallback=None):
            if fallback is not None:
                event = fallback
            return event["data"]["object"]["source"]

        HANDLERS = {"charge.succeeded": on_charge_succeeded}
        """
    )

    out, [edit] = _shape(source, [(1, 1)])

    assert out == source
    assert edit.status == "unresolved"
    assert edit.detail == "`event` is rebound"


def test_alias_bound_twice_is_unresolved() -> None:
    source = dedent(
        """\
        def handle(event):
            charge = event["data"]["object"]
            if event["type"] == "charge.succeeded":
                return charge["source"]
            charge = {}
        """
    )

    out, [edit] = _shape(source, [(3, 8)])

    assert out == source
    assert (edit.status, edit.detail) == ("unresolved", "`charge` is bound more than once")


def test_field_read_outside_the_branch_is_unresolved() -> None:
    source = dedent(
        """\
        def handle(event):
            source = event["data"]["object"]["source"]
            if event["type"] == "charge.succeeded":
                return source
        """
    )

    out, [edit] = _shape(source, [(3, 8)])

    assert out == source
    assert edit.status == "unresolved"
    assert edit.detail == "`source` holds the field, read outside the handler"


def test_already_reads_the_new_key_is_unresolved() -> None:
    source = dedent(
        """\
        def on_charge_succeeded(event):
            charge = event["data"]["object"]
            return charge.get("payment_method") or charge.get("source")

        HANDLERS = {"charge.succeeded": on_charge_succeeded}
        """
    )

    out, [edit] = _shape(source, [(1, 1)])

    assert out == source
    assert (edit.status, edit.detail) == (
        "unresolved",
        "the handler already reads 'payment_method'",
    )


def test_move_is_unresolved() -> None:
    source = dedent(
        """\
        def on_charge_succeeded(event):
            return event["data"]["object"]["source"]

        HANDLERS = {"charge.succeeded": on_charge_succeeded}
        """
    )

    out, edits = _shape(source, [(1, 1), (9, 9)], to_pointer="/payment/method")

    assert out == source
    assert [(e.status, e.detail) for e in edits] == [
        ("unresolved", "/source -> /payment/method moves the field to another object")
    ] * 2


def test_handler_without_the_field_is_not_present() -> None:
    source = dedent(
        """\
        def on_charge_succeeded(event):
            charge = event["data"]["object"]
            return charge["id"]

        HANDLERS = {"charge.succeeded": on_charge_succeeded}
        """
    )

    out, edits = _shape(source, [(1, 1)])

    assert out == source
    assert _statuses(edits) == ["not_present"]


def test_site_without_a_handler_is_unresolved() -> None:
    source = 'def on_charge_succeeded(event):\n    return event["data"]["object"]["source"]\n'

    out, [edit] = _shape(source, [(2, 5)])

    assert out == source
    assert (edit.status, edit.detail) == ("unresolved", "no charge.succeeded handler at 2:5")


def test_handler_without_a_payload_is_unresolved() -> None:
    source = dedent(
        """\
        @webhooks.on("charge.succeeded")
        def handle():
            return request.json["data"]["object"]["source"]
        """
    )

    out, [edit] = _shape(source, [(2, 1)])

    assert out == source
    assert edit.status == "unresolved"
    assert "payload" in edit.detail


def test_invalid_pointer_or_source_raises() -> None:
    with pytest.raises(ToolError, match="invalid JSON pointer"):
        _shape("x = 1\n", [(1, 1)], from_pointer="source")
    with pytest.raises(ToolError, match="cannot parse"):
        _shape("def (:\n", [(1, 1)])


def test_apply_writes_only_on_change(tmp_path: Path) -> None:
    changed = tmp_path / "hooks.py"
    changed.write_text(
        'def on_charge_succeeded(event):\n    return event["data"]["object"]["source"]\n\n'
        'HANDLERS = {"charge.succeeded": on_charge_succeeded}\n',
        encoding="utf-8",
    )
    untouched = tmp_path / "other.py"
    untouched.write_text(
        'def on_charge_succeeded(event):\n    return event["id"]\n\n'
        'HANDLERS = {"charge.succeeded": on_charge_succeeded}\n',
        encoding="utf-8",
    )
    os.utime(untouched, (1_000_000, 1_000_000))
    kwargs = {"pointer": "/data/object", "from_pointer": "/source", "to_pointer": "/payment_method"}

    [applied] = apply_payload_shape_change(
        tmp_path, "hooks.py", event=EVENT, sites=[(1, 1)], **kwargs
    )
    [absent] = apply_payload_shape_change(
        tmp_path, "other.py", event=EVENT, sites=[(1, 1)], **kwargs
    )

    assert applied.status == "applied"
    assert '["object"]["payment_method"]' in changed.read_text(encoding="utf-8")
    assert absent.status == "not_present"
    assert untouched.stat().st_mtime == 1_000_000


def test_apply_refuses_symlink(tmp_path: Path) -> None:
    (tmp_path / "real.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "link.py").symlink_to(tmp_path / "real.py")

    with pytest.raises(ToolError, match="symlink"):
        apply_payload_shape_change(
            tmp_path,
            "link.py",
            event=EVENT,
            sites=[(1, 1)],
            pointer="/data/object",
            from_pointer="/source",
            to_pointer="/payment_method",
        )


@pytest.mark.parametrize(
    ("source", "site"),
    [
        (
            "def handle_charge(event):\n"
            '    return event["data"]["object"]["source"]\n'
            "\n"
            "HANDLERS = {\n"
            '    "charge.succeeded": handle_charge,\n'
            '    "charge.failed": handle_charge,\n'
            "}\n",
            (1, 1),
        ),
        (
            '@hooks.on("charge.failed")\n'
            '@hooks.on("charge.succeeded")\n'
            "def handle_charge(event):\n"
            '    return event["data"]["object"]["source"]\n',
            (3, 1),
        ),
        (
            "def handle_charge(event):\n"
            "    kind = event['type']\n"
            '    if kind == "charge.failed":\n'
            '        return event["data"]["object"]["source"]\n'
            '    return event["data"]["object"]["source"]\n'
            "\n"
            'HANDLERS = {"charge.succeeded": handle_charge}\n',
            (1, 1),
        ),
    ],
    ids=["table", "stacked-decorators", "branch-in-body"],
)
def test_function_shared_with_another_event_is_unresolved(
    source: str, site: tuple[int, int]
) -> None:
    out, [edit] = payload_shape_change_in_source(
        source,
        file="app.py",
        event=EVENT,
        sites=[site],
        pointer="/data/object",
        from_pointer="/source",
        to_pointer="/payment_method",
    )

    assert out == source
    assert (edit.status, edit.detail) == (
        "unresolved",
        "`handle_charge` also handles charge.failed",
    )


def test_function_dispatching_only_on_its_own_event_is_rewritten() -> None:
    out, edits = _shape(
        """\
        def handle_charge(event):
            if event["type"] == "charge.succeeded":
                return event["data"]["object"]["source"]
            return None

        HANDLERS = {"charge.succeeded": handle_charge}
        """,
        [(1, 1)],
    )

    assert '["object"]["payment_method"]' in out
    assert _statuses(edits) == ["applied"]


# --- a branch handler's shared code (the rest of the enclosing function) ---------------


@pytest.mark.parametrize(
    "source",
    [
        # The reviewer's reproducer: an alias read after the branch, under another `if`.
        """\
        def handle(event):
            charge = event["data"]["object"]
            if event["type"] == "charge.succeeded":
                notify(charge["source"])
            if charge.get("refunded") or charge["amount"] > 100000:
                audit(charge.get("source"))
        """,
        # The same through the payload variable itself.
        """\
        def handle(event):
            if event["type"] == "charge.succeeded":
                notify(event["data"]["object"]["source"])
            if event["data"]["object"].get("refunded"):
                audit(event["data"]["object"]["source"])
        """,
        # An earlier `if` of the chain that is not another event's dispatch can run.
        """\
        def handle(event):
            charge = event["data"]["object"]
            if charge.get("refunded"):
                audit(charge["source"])
            elif event["type"] == "charge.succeeded":
                notify(charge["source"])
        """,
    ],
    ids=["alias-after", "direct-after", "earlier-non-dispatch-if"],
)
def test_branch_field_read_in_shared_code_is_unresolved(source: str) -> None:
    source = dedent(source)
    site = next(
        (number, line.index("event") + 1)
        for number, line in enumerate(source.splitlines(), start=1)
        if '"charge.succeeded"' in line
    )

    out, [edit] = _shape(source, [site])

    assert out == source
    assert (edit.status, edit.detail) == (
        "unresolved",
        "/data/object/source is also read outside the charge.succeeded branch",
    )


def test_branch_escape_in_shared_code_is_unresolved() -> None:
    source = dedent(
        """\
        def handle(event):
            charge = event["data"]["object"]
            if event["type"] == "charge.succeeded":
                notify(charge["source"])
            if charge.get("refunded"):
                audit(charge)
        """
    )

    out, [edit] = _shape(source, [(3, 8)])

    assert out == source
    assert (edit.status, edit.detail) == (
        "unresolved",
        "`charge` is passed to a call outside the charge.succeeded branch",
    )


def test_branch_reads_in_sibling_branches_are_left_alone() -> None:
    out, edits = _shape(
        """\
        def handle(event):
            charge = event["data"]["object"]
            kind = event["type"]
            if kind == "charge.failed":
                record(charge["source"])
            elif kind == "charge.succeeded":
                record(charge["source"])
            elif kind == "charge.refunded":
                record(charge["source"])
            else:
                log(charge)
            match kind:
                case "charge.failed":
                    record(charge["source"])
            return charge["id"]
        """,
        [(6, 10)],
    )

    assert out.count('charge["payment_method"]') == 1
    assert '    elif kind == "charge.succeeded":\n        record(charge["payment_method"])' in out
    assert _statuses(edits) == ["applied"]


def test_match_branch_field_read_after_the_match_is_unresolved() -> None:
    source = dedent(
        """\
        def handle(event):
            match event["type"]:
                case "charge.failed":
                    audit(event["data"]["object"]["source"])
                case "charge.succeeded":
                    notify(event["data"]["object"]["source"])
                case _:
                    audit(event["data"]["object"]["source"])
            log(event["data"]["object"]["source"])
        """
    )

    out, [edit] = _shape(source, [(5, 14)])

    assert out == source
    assert (edit.status, edit.detail) == (
        "unresolved",
        "/data/object/source is also read outside the charge.succeeded branch",
    )
