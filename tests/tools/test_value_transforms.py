"""Before/after tests for `change_default`, `change_enum`, `remove_field` and
`move_field` (spec §6)."""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from pathlib import Path
from textwrap import dedent

import pytest

from apimend.errors import ToolError
from apimend.models import Location
from apimend.tools.transforms import SiteEdit
from apimend.tools.value_transforms import (
    apply_change_default,
    apply_change_enum,
    apply_move_field,
    apply_remove_field,
    change_default_in_source,
    change_enum_in_source,
    move_field_in_source,
    python_literal,
    remove_field_in_source,
)

ENUM: Mapping[str, str] = {"requested_by_customer": "customer_request"}


def _default(
    source: str,
    site: tuple[int, int] = (1, 1),
    *,
    location: Location = "request.query",
    pointer: str = "/limit",
    value: str | int | float | bool | None = 10,
) -> tuple[str, SiteEdit]:
    out, [edit] = change_default_in_source(
        dedent(source), sites=[site], location=location, pointer=pointer, value=value
    )
    return out, edit


def _enum(
    source: str,
    site: tuple[int, int] = (1, 1),
    *,
    location: Location = "request.body",
    pointer: str = "/reason",
) -> tuple[str, SiteEdit]:
    out, [edit] = change_enum_in_source(
        dedent(source), sites=[site], location=location, pointer=pointer, mapping=ENUM
    )
    return out, edit


def _remove(
    source: str,
    site: tuple[int, int] = (1, 1),
    *,
    location: Location = "request.body",
    pointer: str = "/legacy",
) -> tuple[str, SiteEdit]:
    out, [edit] = remove_field_in_source(
        dedent(source), sites=[site], location=location, pointer=pointer
    )
    return out, edit


# change_default ---------------------------------------------------------------------


def test_change_default_pins_the_old_value_in_a_literal() -> None:
    out, edit = _default('requests.get(URL, params={"customer": c})\n')

    assert out == 'requests.get(URL, params={"customer": c, "limit": 10})\n'
    assert edit.status == "applied"

    out, edit = _default("requests.get(URL, params=dict(customer=c))\n")
    assert out == "requests.get(URL, params=dict(customer=c, limit=10))\n"
    assert edit.status == "applied"

    out, edit = _default("requests.get(URL, params={})\n", value="desc", pointer="/order")
    assert out == 'requests.get(URL, params={"order": "desc"})\n'


def test_change_default_adds_params_when_absent() -> None:
    out, edit = _default("requests.get(URL)\n")

    assert out == 'requests.get(URL, params={"limit": 10})\n'
    assert edit.status == "applied"

    out, edit = _default("requests.get(URL, timeout=5)\n")
    assert out == 'requests.get(URL, timeout=5, params={"limit": 10})\n'

    # The payload may already travel through **kwargs: we cannot tell.
    kwargs = "requests.get(URL, **options)\n"
    out, edit = _default(kwargs)
    assert (out, edit.status) == (kwargs, "unresolved")

    # `requests.get(url, params)` passes params positionally.
    positional = "requests.get(URL, query)\n"
    out, edit = _default(positional)
    assert (out, edit.status) == (positional, "unresolved")

    # A URL that visibly carries a query string would get it twice.
    for url in ('URL + "?limit=50"', 'f"{BASE}/charges?limit=50"', 'url="/charges?x=1"'):
        source = f"requests.get({url})\n"
        out, edit = _default(source)
        assert (out, edit.status) == (source, "unresolved"), url


def test_change_default_keeps_an_explicit_value() -> None:
    source = 'requests.get(URL, params={"limit": 50})\n'
    out, edit = _default(source)

    assert out == source
    assert edit.status == "not_present"
    assert "already sends `limit`" in edit.detail


@pytest.mark.parametrize(
    "source",
    [
        'requests.get("https://x/v1/charges?limit=50", params={"customer": c})\n',
        'requests.get(f"{BASE}/charges?customer={c}", params={"customer": c})\n',
        'requests.get(url="/charges?x=1", params=dict(customer=c))\n',
        'requests.get("https://x/v1/charges?limit=50", params={"limit": 50})\n',
    ],
)
def test_change_default_url_with_a_query_is_unresolved(source: str) -> None:
    # The URL may already send the key; adding it to params= would send it twice.
    out, edit = _default(source)

    assert (out, edit.status) == (source, "unresolved")
    assert "query string" in edit.detail


def test_change_default_pins_a_query_bool_as_its_wire_string() -> None:
    # requests sends a Python bool as `True` / `False`; the API reads `true` / `false`.
    out, edit = _default(
        'requests.get(URL, params={"customer": c})\n', pointer="/include_archived", value=False
    )
    assert out == 'requests.get(URL, params={"customer": c, "include_archived": "false"})\n'
    assert edit.status == "applied"

    out, edit = _default("requests.get(URL)\n", pointer="/include_archived", value=True)
    assert out == 'requests.get(URL, params={"include_archived": "true"})\n'
    assert edit.status == "applied"

    out, edit = _default("requests.get(URL, params=dict(a=1))\n", pointer="/expand", value=True)
    assert out == 'requests.get(URL, params=dict(a=1, expand="true"))\n'


def test_change_default_pins_a_form_bool_as_its_wire_string() -> None:
    out, edit = _default(
        'requests.post(URL, data={"amount": 1})\n',
        location="request.body",
        pointer="/capture",
        value=True,
    )
    assert out == 'requests.post(URL, data={"amount": 1, "capture": "true"})\n'
    assert edit.status == "applied"


@pytest.mark.parametrize(
    ("source", "location"),
    [
        ('requests.get(URL, params={"customer": c})\n', "request.query"),
        ("requests.get(URL)\n", "request.query"),
        ('requests.post(URL, data={"amount": 1})\n', "request.body"),
    ],
)
def test_change_default_none_in_a_query_or_form_is_unresolved(
    source: str, location: Location
) -> None:
    # requests drops a None value and httpx sends it empty: neither sends the default.
    out, edit = _default(source, location=location, pointer="/expand", value=None)

    assert (out, edit.status) == (source, "unresolved")
    assert "None" in edit.detail


def test_change_default_keeps_python_literals_in_a_json_body() -> None:
    # json= serializes True / None as true / null, so the Python literal is right there.
    for value, literal in ((False, "False"), (True, "True"), (None, "None")):
        out, edit = _default(
            'requests.post(URL, json={"amount": 1})\n',
            location="request.body",
            pointer="/capture",
            value=value,
        )
        assert out == f'requests.post(URL, json={{"amount": 1, "capture": {literal}}})\n'
        assert edit.status == "applied"


def test_change_default_pins_even_when_a_store_may_override() -> None:
    # A store that runs overrides the pin; one that doesn't keeps the old default.
    conditional = """\
        def page(n):
            params = {"customer": c}
            if n:
                params["limit"] = n
            return requests.get(URL, params=params)
        """
    out, edit = _default(conditional, (5, 12))
    assert edit.status == "applied"
    assert 'params = {"customer": c, "limit": 10}' in out

    after_the_call = """\
        def pages(n):
            params = {"customer": c}
            while True:
                r = requests.get(URL, params=params)
                params["limit"] = n
        """
    out, edit = _default(after_the_call, (4, 13))
    assert edit.status == "applied"
    assert 'params = {"customer": c, "limit": 10}' in out

    computed = after_the_call.replace('params["limit"]', "params[key]")
    out, edit = _default(computed, (4, 13))
    assert edit.status == "applied"

    # A del could drop the pin; a method call could do anything.
    for undo in ('del params["limit"]', "del params[key]", 'params.pop("limit")'):
        source = after_the_call.replace('params["limit"] = n', undo)
        out, edit = _default(source, (4, 13))
        assert (out, edit.status) == (dedent(source), "unresolved"), undo


def test_change_default_pins_both_branches_of_a_conditional() -> None:
    source = """\
        def list_charges(customer=None):
            params = {"customer": customer} if customer else {}
            with requests.Session() as session:
                response = session.get(URL, params=params, timeout=TIMEOUT)
            return response.json()
        """
    out, edit = _default(source, (4, 20))

    assert edit.status == "applied"
    assert out == dedent(
        """\
        def list_charges(customer=None):
            params = {"customer": customer, "limit": 10} if customer else {"limit": 10}
            with requests.Session() as session:
                response = session.get(URL, params=params, timeout=TIMEOUT)
            return response.json()
        """
    )


def test_change_default_on_body_without_payload_is_unresolved() -> None:
    source = "requests.post(URL)\n"
    out, edit = _default(source, location="request.body")

    assert (out, edit.status) == (source, "unresolved")
    assert "body" in edit.detail


def test_change_default_missing_parent_is_unresolved() -> None:
    source = 'requests.get(URL, params={"customer": c})\n'
    out, edit = _default(source, pointer="/page/limit")

    assert (out, edit.status) == (source, "unresolved")


def test_change_default_keeps_a_multiline_layout() -> None:
    out, edit = _default(
        """\
        requests.get(
            URL,
            params={
                "customer": c,  # who
            },
        )
        """
    )

    assert edit.status == "applied"
    assert out == dedent(
        """\
        requests.get(
            URL,
            params={
                "customer": c,  # who
                "limit": 10,
            },
        )
        """
    )

    out, _ = _default(
        """\
        requests.get(
            URL,
            timeout=5,  # seconds
        )
        """
    )
    assert out == dedent(
        """\
        requests.get(
            URL,
            timeout=5,  # seconds
            params={"limit": 10},
        )
        """
    )


# change_enum ------------------------------------------------------------------------


def test_change_enum_rewrites_a_literal() -> None:
    out, edit = _enum('requests.post(URL, json={"reason": "requested_by_customer"})\n')

    assert out == 'requests.post(URL, json={"reason": "customer_request"})\n'
    assert edit.status == "applied"

    out, edit = _enum("requests.post(URL, json={'reason': 'requested_by_customer'})\n")
    assert out == "requests.post(URL, json={'reason': 'customer_request'})\n"
    assert edit.status == "applied"

    out, edit = _enum("requests.post(URL, json=dict(reason='requested_by_customer'))\n")
    assert out == "requests.post(URL, json=dict(reason='customer_request'))\n"


def test_change_enum_rewrites_a_subscript_store() -> None:
    out, edit = _enum(
        """\
        def refund(c):
            body = {"charge": c}
            body["reason"] = "requested_by_customer"
            return requests.post(URL, json=body)
        """,
        (4, 12),
    )

    assert edit.status == "applied"
    assert 'body["reason"] = "customer_request"' in out


def test_change_enum_leaves_computed_values_unresolved() -> None:
    source = """\
        REASON = "requested_by_customer"
        requests.post(URL, json={"reason": REASON})
        """
    out, edit = _enum(source, (2, 1))

    assert (out, edit.status) == (dedent(source), "unresolved")
    assert "`reason` is computed" in edit.detail

    stored = """\
        def refund(c, why):
            body = {"charge": c}
            body["reason"] = why
            return requests.post(URL, json=body)
        """
    out, edit = _enum(stored, (4, 12))
    assert (out, edit.status) == (dedent(stored), "unresolved")


def test_change_enum_leaves_hidden_keys_unresolved() -> None:
    # A spread or computed key in the same mapping could still send the old value.
    spread = 'requests.post(URL, json={"reason": "requested_by_customer", **base})\n'
    out, edit = _enum(spread)
    assert (out, edit.status) == (spread, "unresolved")

    computed = """\
        def refund(k):
            body = {"reason": "requested_by_customer"}
            body[k] = "x"
            return requests.post(URL, json=body)
        """
    out, edit = _enum(computed, (4, 12))
    assert (out, edit.status) == (dedent(computed), "unresolved")


def test_change_enum_unwritable_value_names_a_value() -> None:
    source = 'requests.post(URL, json={"reason": "requested_by_customer"})\n'
    out, [edit] = change_enum_in_source(
        source,
        sites=[(1, 1)],
        location="request.body",
        pointer="/reason",
        mapping={"requested_by_customer": 'say "hi"'},
    )

    assert (out, edit.status) == (source, "unresolved")
    assert edit.detail.startswith("cannot write value 'say \"hi\"'")


def test_change_enum_other_literal_is_not_present() -> None:
    source = 'requests.post(URL, json={"reason": "fraudulent"})\n'
    out, edit = _enum(source)

    assert (out, edit.status) == (source, "not_present")

    absent = 'requests.post(URL, json={"amount": 1})\n'
    assert _enum(absent)[1].status == "not_present"


# remove_field -----------------------------------------------------------------------


def test_remove_field_drops_the_key() -> None:
    out, edit = _remove(
        'requests.post(URL, json={"amount": 1, "legacy": True, "currency": "usd"})\n'
    )
    assert out == 'requests.post(URL, json={"amount": 1, "currency": "usd"})\n'
    assert edit.status == "applied"

    out, edit = _remove('requests.post(URL, json={"amount": 1, "legacy": True})\n')
    assert out == 'requests.post(URL, json={"amount": 1})\n'

    out, edit = _remove('requests.post(URL, json={"legacy": True})\n')
    assert out == "requests.post(URL, json={})\n"
    assert edit.status == "applied"

    out, edit = _remove("requests.post(URL, json=dict(a=1, legacy=2))\n")
    assert out == "requests.post(URL, json=dict(a=1))\n"
    assert edit.status == "applied"

    absent = 'requests.post(URL, json={"amount": 1})\n'
    out, edit = _remove(absent)
    assert (out, edit.status) == (absent, "not_present")


def test_remove_field_keeps_a_multiline_layout() -> None:
    out, _ = _remove(
        """\
        requests.post(
            URL,
            json={
                "amount": 1,  # cents
                "legacy": True,  # old flag
            },
        )
        """
    )
    assert out == dedent(
        """\
        requests.post(
            URL,
            json={
                "amount": 1,  # cents
            },
        )
        """
    )

    out, _ = _remove(
        """\
        requests.post(
            URL,
            json={
                "amount": 1,
                "legacy": True,
                "currency": "usd",
            },
        )
        """
    )
    assert '"amount": 1,\n        "currency": "usd",\n    },' in out

    # The kept item's comment survives when the removed last item had no comma.
    out, _ = _remove(
        """\
        requests.post(URL, json={
            "a": 1,  # keep
            "legacy": 2})
        """
    )
    assert out == 'requests.post(URL, json={\n    "a": 1  # keep\n})\n'


def test_remove_field_leaves_later_stores_unresolved() -> None:
    source = """\
        payload = {"amount": 1, "legacy": True}
        payload["legacy"] = x
        requests.post(URL, json=payload)
        """
    out, edit = _remove(source, (3, 1))
    assert (out, edit.status) == (dedent(source), "unresolved")

    deleted = """\
        payload = {"amount": 1, "legacy": True}
        del payload["legacy"]
        requests.post(URL, json=payload)
        """
    out, edit = _remove(deleted, (3, 1))
    assert (out, edit.status) == (dedent(deleted), "unresolved")


@pytest.mark.parametrize(
    ("source", "site"),
    [
        # Dropping the value would unbind `tok`, which is read after the call.
        (
            """\
            requests.post(URL, json={"amount": 1, "legacy": (tok := make())})
            print(tok)
            """,
            (1, 1),
        ),
        (
            """\
            def gen():
                requests.post(URL, json={"amount": 1, "legacy": (yield)})
            """,
            (2, 5),
        ),
        (
            """\
            async def send():
                requests.post(URL, json=dict(amount=1, legacy=await token()))
            """,
            (2, 5),
        ),
    ],
)
def test_remove_field_leaves_a_binding_or_suspending_value_unresolved(
    source: str, site: tuple[int, int]
) -> None:
    out, edit = _remove(source, site)

    assert (out, edit.status) == (dedent(source), "unresolved")
    assert "legacy" in edit.detail


# move_field -------------------------------------------------------------------------


def _move(
    source: str,
    site: tuple[int, int] = (1, 1),
    *,
    from_location: Location = "request.query",
    from_pointer: str = "/customer",
    to_location: Location = "request.body",
    to_pointer: str = "/customer",
) -> tuple[str, SiteEdit]:
    out, [edit] = move_field_in_source(
        dedent(source),
        sites=[site],
        from_location=from_location,
        from_pointer=from_pointer,
        to_location=to_location,
        to_pointer=to_pointer,
    )
    return out, edit


def test_move_field_query_to_body() -> None:
    out, edit = _move('requests.post(URL, params={"customer": c}, json={"amount": 1})\n')

    assert out == 'requests.post(URL, params={}, json={"amount": 1, "customer": c})\n'
    assert edit.status == "applied"

    # The destination comes first in the call; the value keeps its quote style.
    out, edit = _move("requests.post(URL, json={'amount': 1}, params={'customer': c, 'x': 2})\n")
    assert out == "requests.post(URL, json={'amount': 1, 'customer': c}, params={'x': 2})\n"

    # dict() calls on either side.
    out, edit = _move("requests.post(URL, params=dict(customer=c), json=dict(amount=1))\n")
    assert out == "requests.post(URL, params=dict(), json=dict(amount=1, customer=c))\n"
    out, edit = _move('requests.post(URL, params=dict(customer=c), json={"amount": 1})\n')
    assert out == 'requests.post(URL, params=dict(), json={"amount": 1, "customer": c})\n'

    # Body to query, under a new name.
    out, edit = _move(
        'requests.get(URL, params={"limit": 1}, json={"cust": c})\n',
        from_location="request.body",
        from_pointer="/cust",
        to_location="request.query",
        to_pointer="/customer",
    )
    assert out == 'requests.get(URL, params={"limit": 1, "customer": c}, json={})\n'
    assert edit.status == "applied"


def test_move_field_creates_the_destination() -> None:
    out, edit = _move('requests.post(URL, params={"customer": c})\n')

    assert out == 'requests.post(URL, params={}, json={"customer": c})\n'
    assert edit.status == "applied"

    # A form body stays a form body.
    out, edit = _move('requests.post(URL, params={"customer": c}, data={"a": 1})\n')
    assert out == 'requests.post(URL, params={}, data={"a": 1, "customer": c})\n'

    out, edit = _move(
        'requests.post(URL, json={"customer": c})\n',
        from_location="request.body",
        to_location="request.query",
    )
    assert out == 'requests.post(URL, json={}, params={"customer": c})\n'
    assert edit.status == "applied"


@pytest.mark.parametrize(
    ("source", "to_location"),
    [
        # The destination may already arrive another way.
        ('requests.post(URL, params={"customer": c}, **options)\n', "request.body"),
        ('requests.post(URL, body, params={"customer": c})\n', "request.body"),
        ('session.request("POST", URL, body, params={"customer": c})\n', "request.body"),
        ('requests.post(URL, *args, params={"customer": c})\n', "request.body"),
        ('requests.post(URL + "?customer=d", json={"customer": c})\n', "request.query"),
        ('requests.post(f"{BASE}/x?a=1", json={"customer": c})\n', "request.query"),
        ('requests.post(url="/x?a=1", json={"customer": c}, params={})\n', "request.query"),
        # The body may be sent by files= / content=, which win over json=.
        ('requests.post(URL, params={"customer": c}, files=f)\n', "request.body"),
        ('httpx.post(URL, params={"customer": c}, content=raw)\n', "request.body"),
        # Two bodies: which one is sent is not ours to guess.
        ('requests.post(URL, params={"customer": c}, json={}, data={})\n', "request.body"),
    ],
)
def test_move_field_leaves_another_way_in_unresolved(source: str, to_location: Location) -> None:
    from_location: Location = "request.body" if to_location == "request.query" else "request.query"
    out, edit = _move(source, from_location=from_location, to_location=to_location)

    assert (out, edit.status) == (source, "unresolved")


def test_move_field_into_a_nested_body_key() -> None:
    out, edit = _move(
        'requests.post(URL, params={"customer": c}, json={"billing": {"name": n}})\n',
        to_pointer="/billing/customer",
    )
    assert out == 'requests.post(URL, params={}, json={"billing": {"name": n, "customer": c}})\n'
    assert edit.status == "applied"

    # Within one body, into a nested key and back out.
    out, edit = _move(
        'requests.post(URL, json={"customer": c, "billing": dict(name=n)})\n',
        from_location="request.body",
        to_pointer="/billing/customer",
    )
    assert out == 'requests.post(URL, json={"billing": dict(name=n, customer=c)})\n'
    out, edit = _move(
        'requests.post(URL, json={"billing": {"customer": c}, "amount": 1})\n',
        from_location="request.body",
        from_pointer="/billing/customer",
    )
    assert out == 'requests.post(URL, json={"billing": {}, "amount": 1, "customer": c})\n'
    assert edit.status == "applied"


@pytest.mark.parametrize(
    "source",
    [
        # The parent must already be there, inline.
        'requests.post(URL, params={"customer": c}, json={"amount": 1})\n',
        'requests.post(URL, params={"customer": c})\n',
        'requests.post(URL, params={"customer": c}, json={"billing": billing})\n',
        'requests.post(URL, params={"customer": c}, json={"billing": None})\n',
    ],
)
def test_move_field_into_a_missing_parent_is_unresolved(source: str) -> None:
    out, edit = _move(source, to_pointer="/billing/customer")

    assert (out, edit.status) == (source, "unresolved")


@pytest.mark.parametrize(
    "source",
    [
        'requests.post(URL, params={**base, "customer": c})\n',
        'requests.post(URL, params={"customer": c, **base})\n',
        'requests.post(URL, params={"customer": c, key: 1})\n',
        "requests.post(URL, params=dict(base, customer=c))\n",
        "requests.post(URL, params=dict(customer=c, **base))\n",
        'requests.post(URL, params={"customer": c}, json={**base})\n',
        'requests.post(URL, params={"customer": c}, json=dict(**base))\n',
        'requests.post(URL, params={"customer": c}, json={"billing": {}, **base})\n',
        "requests.post(URL, params={**base})\n",
    ],
)
def test_move_field_leaves_spread_unresolved(source: str) -> None:
    out, edit = _move(source)

    assert (out, edit.status) == (source, "unresolved")


def test_move_field_leaves_a_spread_beside_a_parent_unresolved() -> None:
    # `**base` may hold another "billing" that wins over the inline one.
    source = 'requests.post(URL, params={"customer": c}, json={"billing": {}, **base})\n'
    out, edit = _move(source, to_pointer="/billing/customer")
    assert (out, edit.status) == (source, "unresolved")

    nested = 'requests.post(URL, json={"billing": {"customer": c}, **base})\n'
    out, edit = _move(nested, from_location="request.body", from_pointer="/billing/customer")
    assert (out, edit.status) == (nested, "unresolved")


@pytest.mark.parametrize(
    "source",
    [
        """\
        params = {"customer": c}
        requests.post(URL, params=params)
        """,
        """\
        requests.post(URL, params=build_params())
        """,
        """\
        requests.post(URL, params={"customer": c} if c else {})
        """,
    ],
)
def test_move_field_from_a_local_name_is_unresolved(source: str) -> None:
    site = (2, 1) if dedent(source).startswith("params") else (1, 1)
    out, edit = _move(source, site)

    assert (out, edit.status) == (dedent(source), "unresolved")
    assert "inline" in edit.detail


@pytest.mark.parametrize(
    "source",
    [
        'requests.post(URL, params={"customer": c}, json={"customer": d})\n',
        'requests.post(URL, params={"customer": c}, json=dict(customer=d))\n',
        'requests.post(URL, params={"customer": c}, json=body)\n',
        'requests.post(URL, params={"customer": c}, json=make_body())\n',
        'requests.post(URL, params={"customer": c}, data="raw")\n',
    ],
)
def test_move_field_destination_already_set_is_unresolved(source: str) -> None:
    out, edit = _move(source)

    assert (out, edit.status) == (source, "unresolved")


@pytest.mark.parametrize(
    ("source", "site"),
    [
        # Moved after `"ref": cid`, the walrus would bind `cid` after its read.
        (
            'requests.post(URL, params={"customer": (cid := lookup())}, json={"ref": cid})\n',
            (1, 1),
        ),
        # The other way round: the moved read would now follow the walrus.
        (
            'requests.post(URL, params={"customer": cid}, json={"ref": (cid := lookup())})\n',
            (1, 1),
        ),
        (
            """\
            async def send():
                requests.post(URL, params={"customer": await lookup()}, json={"amount": 1})
            """,
            (2, 5),
        ),
        (
            """\
            def gen():
                requests.post(URL, params={"customer": (yield)}, json={"amount": 1})
            """,
            (2, 5),
        ),
    ],
)
def test_move_field_leaves_a_binding_or_suspending_value_unresolved(
    source: str, site: tuple[int, int]
) -> None:
    out, edit = _move(source, site)

    assert (out, edit.status) == (dedent(source), "unresolved")


def test_move_field_missing_source_is_not_present() -> None:
    for source in (
        'requests.post(URL, params={"limit": 1}, json={"customer": c})\n',
        'requests.post(URL, json={"amount": 1})\n',
        "requests.post(URL)\n",
    ):
        out, edit = _move(source)
        assert (out, edit.status) == (source, "not_present"), source

    # A missing source parent is not sent either.
    source = 'requests.post(URL, json={"amount": 1})\n'
    out, edit = _move(source, from_location="request.body", from_pointer="/billing/customer")
    assert (out, edit.status) == (source, "not_present")

    # ... unless the call could send it some other way.
    for source in ("requests.post(URL, **options)\n", 'requests.post(URL + "?customer=c")\n'):
        out, edit = _move(source)
        assert (out, edit.status) == (source, "unresolved"), source


def test_move_field_keeps_a_multiline_layout() -> None:
    out, edit = _move(
        """\
        requests.post(
            URL,
            params={
                "customer": c,  # who
                "expand": e,
            },
            json={
                "amount": 1,  # cents
            },
        )
        """
    )

    assert edit.status == "applied"
    assert out == dedent(
        """\
        requests.post(
            URL,
            params={
                "expand": e,
            },
            json={
                "amount": 1,  # cents
                "customer": c,
            },
        )
        """
    )


def test_move_field_nested_sites_keep_both_edits() -> None:
    source = (
        'requests.post(A, params={"customer": requests.post(B, params={"customer": c})'
        '.json()["id"]})\n'
    )
    inner = source.index("requests.post(B") + 1
    out, edits = move_field_in_source(
        source,
        sites=[(1, 1), (1, inner)],
        from_location="request.query",
        from_pointer="/customer",
        to_location="request.body",
        to_pointer="/customer",
    )

    assert [e.status for e in edits] == ["applied", "applied"]
    assert out == (
        'requests.post(A, params={}, json={"customer": requests.post(B, params={},'
        ' json={"customer": c}).json()["id"]})\n'
    )


def test_move_field_header_location_raises() -> None:
    pairs: list[tuple[Location, Location]] = [
        ("request.header", "request.body"),
        ("request.query", "request.header"),
        ("request.path", "request.query"),
        ("request.query", "response.body"),
    ]
    for from_location, to_location in pairs:
        with pytest.raises(ToolError, match=r"not supported"):
            move_field_in_source(
                'requests.post(URL, params={"customer": c})\n',
                sites=[(1, 1)],
                from_location=from_location,
                from_pointer="/customer",
                to_location=to_location,
                to_pointer="/customer",
            )


def test_move_field_into_itself_raises() -> None:
    for to_pointer in ("/customer", "/customer/id"):
        with pytest.raises(ToolError, match="into itself"):
            move_field_in_source(
                'requests.post(URL, json={"customer": c})\n',
                sites=[(1, 1)],
                from_location="request.body",
                from_pointer="/customer",
                to_location="request.body",
                to_pointer=to_pointer,
            )


def test_apply_move_field_writes_only_on_change(tmp_path: Path) -> None:
    path = tmp_path / "app.py"
    path.write_text('requests.post(URL, params={"customer": c})\n', encoding="utf-8")

    [edit] = apply_move_field(
        tmp_path,
        "app.py",
        sites=[(1, 1)],
        from_location="request.query",
        from_pointer="/customer",
        to_location="request.body",
        to_pointer="/customer",
    )
    assert edit.status == "applied"
    assert path.read_text() == 'requests.post(URL, params={}, json={"customer": c})\n'

    os.utime(path, (1_000_000, 1_000_000))
    [edit] = apply_move_field(
        tmp_path,
        "app.py",
        sites=[(1, 1)],
        from_location="request.query",
        from_pointer="/customer",
        to_location="request.body",
        to_pointer="/customer",
    )
    assert edit.status == "not_present"
    assert path.stat().st_mtime == 1_000_000


# Shared -----------------------------------------------------------------------------

Codemod = Callable[[str, tuple[int, int]], tuple[str, SiteEdit]]


def _query_default(source: str, site: tuple[int, int]) -> tuple[str, SiteEdit]:
    return _default(source, site)


def _body_default(source: str, site: tuple[int, int]) -> tuple[str, SiteEdit]:
    return _default(source, site, location="request.body")


def _query_enum(source: str, site: tuple[int, int]) -> tuple[str, SiteEdit]:
    return _enum(source, site, location="request.query")


def _query_remove(source: str, site: tuple[int, int]) -> tuple[str, SiteEdit]:
    return _remove(source, site, location="request.query")


@pytest.mark.parametrize(
    ("codemod", "source"),
    [
        (_query_default, "requests.get(URL, params={**base})\n"),
        (_body_default, "requests.post(URL, json={**base})\n"),
        (_enum, "requests.post(URL, json={**base})\n"),
        (_query_enum, "requests.get(URL, params={**base})\n"),
        (_remove, "requests.post(URL, json={**base})\n"),
        (_query_remove, "requests.get(URL, params={**base})\n"),
        (_remove, 'requests.post(URL, json={**base, "legacy": 1})\n'),
        (_query_default, "requests.get(URL, params=build_params())\n"),
        (_enum, "requests.post(URL, json=build_payload())\n"),
        (_remove, "requests.post(URL, json=dict(base))\n"),
    ],
)
def test_value_codemods_leave_spread_payloads_unresolved(codemod: Codemod, source: str) -> None:
    out, edit = codemod(source, (1, 1))

    assert (out, edit.status) == (source, "unresolved")


@pytest.mark.parametrize(
    ("codemod", "expected"),
    [
        (
            _body_default,
            'payload = {"reason": "requested_by_customer", "legacy": 1, "limit": 10}',
        ),
        (_enum, 'payload = {"reason": "customer_request", "legacy": 1}'),
        (_remove, 'payload = {"reason": "requested_by_customer"}'),
    ],
)
def test_value_codemods_follow_a_once_bound_local(codemod: Codemod, expected: str) -> None:
    source = """\
        async def refund(client):
            payload = {"reason": "requested_by_customer", "legacy": 1}
            response = await client.post(URL, json=payload)
            return response
        """
    out, edit = codemod(source, (3, 22))

    assert edit.status == "applied"
    assert f"    {expected}\n" in out

    rebound = source.replace(
        "            response =", "            payload = {}\n            response ="
    )
    out, edit = codemod(rebound, (4, 22))
    assert (out, edit.status) == (dedent(rebound), "unresolved")


def test_nested_sites_keep_both_edits() -> None:
    source = 'requests.get(A, params={"q": requests.get(B, params={}).json()["q"]})\n'
    out, edits = change_default_in_source(
        source, sites=[(1, 1), (1, 30)], location="request.query", pointer="/limit", value=10
    )

    assert [e.status for e in edits] == ["applied", "applied"]
    assert out == (
        'requests.get(A, params={"q": requests.get(B, params={"limit": 10}).json()["q"],'
        ' "limit": 10})\n'
    )


_NESTED = """\
    def refund():
        body = {"refund": {"legacy": 1, "reason": "requested_by_customer"}}
        body["refund"]["STORED"] = VALUE
        return requests.post(URL, json=body)
    """


@pytest.mark.parametrize(
    ("transform", "stored", "value"),
    [
        ("change_default", "limit", "50"),
        ("change_enum", "reason", '"requested_by_customer"'),
        ("remove_field", "legacy", "2"),
        ("remove_field", "other", "2"),
    ],
)
def test_value_codemods_leave_stores_through_the_parent_unresolved(
    transform: str, stored: str, value: str
) -> None:
    source = dedent(_NESTED.replace("STORED", stored).replace("VALUE", value))
    if transform == "change_default":
        out, edit = _default(source, (4, 12), location="request.body", pointer="/refund/limit")
    elif transform == "change_enum":
        out, edit = _enum(source, (4, 12), pointer="/refund/reason")
    else:
        out, edit = _remove(source, (4, 12), pointer="/refund/legacy")

    assert (out, edit.status) == (source, "unresolved")

    replaced = dedent(_NESTED.replace('["STORED"]', "").replace("VALUE", "{}"))
    out, edit = _remove(replaced, (4, 12), pointer="/refund/legacy")
    assert (out, edit.status) == (replaced, "unresolved")


@pytest.mark.parametrize(
    "source",
    [
        'requests.post(URL, {"legacy": 1, "reason": "requested_by_customer"})\n',
        "requests.post(URL, *args)\n",
        "requests.post(URL, **options)\n",
        'session.request("POST", URL, {"legacy": 1})\n',
    ],
)
@pytest.mark.parametrize("codemod", [_enum, _remove])
def test_value_codemods_leave_positional_payloads_unresolved(codemod: Codemod, source: str) -> None:
    out, edit = codemod(source, (1, 1))

    assert (out, edit.status) == (source, "unresolved")


@pytest.mark.parametrize(
    "source",
    [
        'requests.post(URL, json={"amount": 1, "legacy": 1, "reason": "fraudulent"}, files=f)\n',
        'httpx.post(URL, json={"legacy": 1, "reason": "requested_by_customer"}, content=raw)\n',
        'httpx.post(URL, data={"legacy": 1, "reason": "requested_by_customer"}, content=raw)\n',
    ],
)
@pytest.mark.parametrize("codemod", [_body_default, _enum, _remove])
def test_value_codemods_leave_a_body_sent_by_files_or_content_unresolved(
    codemod: Codemod, source: str
) -> None:
    # requests and httpx send files= / content= in place of json=, so an edit there is lost.
    out, edit = codemod(source, (1, 1))

    assert (out, edit.status) == (source, "unresolved")
    assert "files= or content=" in edit.detail


def test_value_codemods_on_the_query_ignore_files_and_content() -> None:
    out, edit = _default('requests.post(URL, params={"a": 1}, files=f)\n', (1, 1))

    assert out == 'requests.post(URL, params={"a": 1, "limit": 10}, files=f)\n'
    assert edit.status == "applied"


def test_python_literal() -> None:
    assert python_literal(None) == "None"
    assert python_literal(True) == "True"
    assert python_literal(False) == "False"
    assert python_literal(10) == "10"
    assert python_literal(1.5) == "1.5"
    assert python_literal("a") == '"a"'
    assert python_literal('say "hi"') == '"say \\"hi\\""'
    with pytest.raises(ToolError):
        python_literal(float("nan"))
    with pytest.raises(ToolError, match="source file"):
        python_literal("\ud800")


def test_value_codemods_reject_bad_locations_and_pointers() -> None:
    with pytest.raises(ToolError, match=r"request\.header"):
        change_default_in_source(
            "requests.get(URL)\n", sites=[(1, 1)], location="request.header", pointer="/x", value=1
        )
    with pytest.raises(ToolError, match=r"request\.path"):
        change_enum_in_source(
            "requests.get(URL)\n", sites=[(1, 1)], location="request.path", pointer="/x", mapping={}
        )
    with pytest.raises(ToolError, match=r"response\.body"):
        remove_field_in_source(
            "requests.get(URL)\n", sites=[(1, 1)], location="response.body", pointer="/x"
        )
    with pytest.raises(ToolError, match="pointer"):
        remove_field_in_source(
            "requests.get(URL)\n", sites=[(1, 1)], location="request.body", pointer="legacy"
        )


def test_apply_functions_write_only_on_change(tmp_path: Path) -> None:
    path = tmp_path / "app.py"
    path.write_text('requests.post(URL, json={"amount": 1, "legacy": True})\n', encoding="utf-8")

    [edit] = apply_remove_field(
        tmp_path, "app.py", sites=[(1, 1)], location="request.body", pointer="/legacy"
    )
    assert edit.status == "applied"
    assert path.read_text() == 'requests.post(URL, json={"amount": 1})\n'

    os.utime(path, (1_000_000, 1_000_000))
    [edit] = apply_change_enum(
        tmp_path, "app.py", sites=[(1, 1)], location="request.body", pointer="/reason", mapping=ENUM
    )
    assert edit.status == "not_present"
    assert path.stat().st_mtime == 1_000_000

    [edit] = apply_change_default(
        tmp_path, "app.py", sites=[(1, 1)], location="request.body", pointer="/limit", value=10
    )
    assert edit.status == "applied"
    assert path.read_text() == 'requests.post(URL, json={"amount": 1, "limit": 10})\n'

    with pytest.raises(ToolError, match="outside"):
        apply_remove_field(
            tmp_path, "../x.py", sites=[(1, 1)], location="request.body", pointer="/legacy"
        )


# A URL that already carries a query string --------------------------------------------


def test_change_enum_and_remove_field_leave_a_url_query_string_unresolved() -> None:
    enum = 'requests.get("https://x/v1/charges?reason=old", params={"reason": "old"})\n'
    out, edit = _enum(enum, location="request.query")
    assert (out, edit.status) == (enum, "unresolved")
    assert "query string" in edit.detail

    remove = 'requests.get("https://x/v1/charges?legacy=1", params={"legacy": 1})\n'
    out, edit = _remove(remove, location="request.query")
    assert (out, edit.status) == (remove, "unresolved")
    assert "query string" in edit.detail


@pytest.mark.parametrize(
    "source",
    [
        # The URL is a local name bound to a string with a query.
        'u = "https://x/v1/charges?limit=50"\nrequests.get(u, params={"customer": c})\n',
        # A module constant interpolated into the URL.
        'BASE = "https://x/v1/charges?limit=50"\n'
        'def f(c):\n    return requests.get(f"{BASE}", params={"customer": c})\n',
        # Built up by augmented assignment.
        'u = URL\nu += "?limit=50"\nrequests.get(url=u, params={"customer": c})\n',
    ],
)
def test_change_default_sees_a_query_string_through_a_url_name(source: str) -> None:
    call_line = next(n for n, line in enumerate(source.splitlines(), 1) if "requests.get" in line)
    column = source.splitlines()[call_line - 1].index("requests") + 1
    out, edit = _default(source, (call_line, column))

    assert (out, edit.status) == (source, "unresolved")
    assert "query string" in edit.detail


def test_change_default_pins_when_the_url_name_has_no_query() -> None:
    out, edit = _default(
        'u = "https://x/v1/charges"\nrequests.get(u, params={"customer": c})\n', (2, 1)
    )

    assert out.endswith('requests.get(u, params={"customer": c, "limit": 10})\n')
    assert edit.status == "applied"


def test_move_field_sees_a_query_string_through_a_url_name() -> None:
    source = (
        'u = "https://x/v1/charges?customer=c"\n'
        'requests.post(u, params={"customer": c}, json={"amount": 1})\n'
    )
    out, edit = _move(source, (2, 1))

    assert (out, edit.status) == (source, "unresolved")
