"""`obj.save()` is `stripe.<Class>.modify(...)`, sending the attributes set on `obj` before.
What counts as sent was checked on stripe-python 17.2.0."""

from __future__ import annotations

import time
from pathlib import Path
from textwrap import dedent, indent

import pytest

from apimend.tools.code_search import (
    SdkCall,
    find_sdk_calls,
    find_sdk_calls_in_source,
    find_unfollowed_object_calls,
)
from apimend.tools.field_changes import sdk_call_at
from apimend.tools.workspace import relocate_call

REPO = Path(__file__).resolve().parents[1] / "fixtures/repos/stripe_save"
CUSTOMER, INTENT = "stripe.Customer.modify", "stripe.PaymentIntent.modify"
SYMBOLS = [CUSTOMER, INTENT, "stripe.PaymentIntent.confirm"]


def _calls(source: str) -> list[SdkCall]:
    return find_sdk_calls_in_source(dedent(source), "m.py", SYMBOLS)


def _saved(body: str) -> tuple[str, ...] | None:
    """The fields the last `save()` in `body` may send; None when they can't be read."""
    head = "import stripe\ndef go(cid, flag, ids):\n    c = stripe.Customer.retrieve(cid)\n"
    call = _calls(head + indent(dedent(body), "    "))[-1]
    assert call.symbol == CUSTOMER
    assert call.body_keys in ((), None)  # a store is often under an `if`: never certain
    return None if call.body_keys is None else call.optional_keys


def test_the_saves_of_a_repo() -> None:
    found = [
        (c.line, c.symbol, c.body_keys, c.optional_keys) for c in find_sdk_calls(REPO, [INTENT])
    ]
    assert found == [
        (16, INTENT, (), ("payment_method_types",)),
        (24, INTENT, (), ("description", "metadata")),
    ]


@pytest.mark.parametrize(
    ("body", "fields"),
    [
        ("c.email = 'x'\nc.save()", ("email",)),
        ("c['email'] = 'x'\nc.name, c.phone = 'n', 'p'\nc.save()", ("email", "name", "phone")),
        ("c.update({'email': 'x', 'name': 'n'})\nc.save()", ("email", "name")),
        ("setattr(c, 'email', 'x')\nc.save(idempotency_key='k')", ("email",)),
        ("if flag:\n    c.email = 'x'\nc.balance += 1\nc.save()", ("balance", "email")),
        # an object inside it sends what changed in it
        ("c.address.city = 'x'\nc.metadata['k'] = 'v'\nc.save()", ("address", "metadata")),
        ("c.metadata.update({'k': 'v'})\nc.save()", ("metadata",)),
        ("a = c.address\na.city = 'x'\nc.save()", ("address",)),
        # read, not set; options and the id are no fields; a list changed in place isn't sent
        ("print(c.email, c)\nif c and c.address:\n    pass\nc.save()", ()),
        ("a = c.address\nshow(a.city, c.phone)\nc.save()", ()),
        ("c.api_key = 'k'\nc.stripe_version = 'v'\nc.id = cid\nc.save()", ()),
        ("c.tax_ids.append(1)\nc.save()", ()),
        # what is set after the save, or was saved before it, is not sent by it
        ("c.email = 'x'\nc.save()\nc.name = 'n'\nlog(c)\nreturn c", ("email",)),
        ("c.email = 'x'\nc.save()\nc.name = 'n'\nc.save()", ("name",)),
        ("c.email = 'x'\nc.refresh()\nc.name = 'n'\nc = c.save()", ("name",)),
        ("if flag:\n    c.email = 'x'\n    c.save()\nc.name = 'n'\nc.save()", ("email", "name")),
        (
            "log(c)\nc.email = 'x'\nc = stripe.Customer.retrieve(cid)\nc.name = 'n'\nc.save()",
            ("name",),
        ),
        # in a loop, code below the save runs before the next one, unless the object is new
        ("for i in ids:\n    c.save()\n    c.email = i", ("email",)),
        (
            "for i in ids:\n    c = stripe.Customer.retrieve(i)\n    c.name = 'n'\n    c.save()\n"
            "    c.email = i\n    log(c)",
            ("name",),
        ),
    ],
)
def test_the_fields_a_save_may_send(body: str, fields: tuple[str, ...]) -> None:
    assert _saved(body) == fields


@pytest.mark.parametrize(
    "body",
    [
        "fill(c)\nc.save()",
        "d = c\nd.email = 'x'\nc.save()",
        "d = c or flag\nc.save()",
        "c[flag] = 'x'\nc.save()",
        "setattr(c, flag, 'x')\nc.save()",
        "c.update(ids)\nc.save()",
        "c.update({**ids})\nc.save()",
        "change = c.update\nc.save()",
        "def fill():\n    c.email = 'x'\nfill()\nc.save()",
        "d = c = stripe.Customer.retrieve(cid)\nd.email = 'x'\nc.save()",
        "fill(c)\nc.save()\nc.name = 'n'\nc.save()",  # `fill` may have kept it
        "for i in ids:\n    c.save()\n    fill(c)",
    ],
)
def test_fields_that_cannot_be_read(body: str) -> None:
    assert _saved(body) is None


def test_the_object_of_an_outer_scope_is_a_site_with_unknown_fields() -> None:
    [call] = _calls(
        """\
        import stripe
        c = stripe.Customer.retrieve("c")
        def go():
            c.email = "x"
            c.save()
        """
    )
    assert (call.line, call.symbol, call.body_keys) == (5, CUSTOMER, None)
    assert call.optional_keys == ("email",)


def test_a_save_on_a_client_object_and_after_another_call() -> None:
    found = _calls(
        """\
        from stripe import StripeClient
        client = StripeClient("x")
        def go(pi):
            intent = client.v1.payment_intents.retrieve(pi)
            intent = intent.confirm()
            intent = intent.refresh()
            intent.amount = 1
            intent.save()
        """
    )
    assert [(c.line, c.symbol, c.optional_keys) for c in found] == [
        (5, "stripe.PaymentIntent.confirm", ()),
        (8, INTENT, ("amount",)),
    ]


@pytest.mark.parametrize(
    "body",
    [
        "c.email = 'x'\n    c.save()",  # passed in
        "c = User.objects.get(id=1)\n    c.email = 'x'\n    c.save()",
        "c = stripe.Subscription.retrieve('s')\n    c.email = 'x'\n    c.save()",  # no symbol
        "stripe.Customer.retrieve('c').save()",  # sends nothing
    ],
)
def test_other_saves_are_no_sites(body: str) -> None:
    assert _calls(f"import stripe\ndef go(c):\n    {body}\n") == []


def test_the_verifier_reads_a_fixed_save_from_source(tmp_path: Path) -> None:
    """The edit is above the call, which moves: the Fixer still finds it."""
    before = (REPO / "billing.py").read_text(encoding="utf-8")
    edit = "# Filters the eligible methods.\n    intent.allowed_payment_method_types"
    after = before.replace("intent.payment_method_types", edit)
    (tmp_path / "m.py").write_text(after, encoding="utf-8")
    place = relocate_call(before, after, 16, 5)
    assert place == (17, 5)
    call = sdk_call_at(tmp_path, "m.py", line=17, column=5, symbols=[INTENT])
    assert call is not None
    assert (call.body_keys, call.optional_keys) == ((), ("allowed_payment_method_types",))


def _leads(tmp_path: Path, body: str) -> list[tuple[int, tuple[str, ...]]]:
    source = f"import stripe\nclass A:\n  def go(self, c):\n{indent(dedent(body), '    ')}\n"
    (tmp_path / "m.py").write_text(source, encoding="utf-8")
    return [(c.line, c.optional_keys) for c in find_unfollowed_object_calls(tmp_path, [CUSTOMER])]


@pytest.mark.parametrize(
    ("body", "leads"),
    [
        ("c.email = 'x'\nc.save()", [(5, ("email",))]),
        ("c.email = 'x'\nlog(c)\nc.save()", [(6, ("email",))]),  # it shows this one at least
        ("self.c.email = 'x'\nself.c.save(idempotency_key='k')", [(5, ("email",))]),
        ("c.save()", []),  # shows no field
        ("other.email = 'x'\nself.d.email = 'y'\nself.c.save()", []),
        ("c.email = 'x'\nc.save(update_fields=['email'])", []),  # Django's
        ("self.email = 'x'\nself.save()", []),  # the project's own class
        ("s = stripe.Subscription.retrieve('s')\ns.email = 'x'\ns.save()", []),
        ("s = stripe.Customer.retrieve('s')\ns.email = 'x'\ns.save()", []),  # a site
    ],
)
def test_unfollowed_saves_are_those_that_show_a_field(
    tmp_path: Path, body: str, leads: list[tuple[int, tuple[str, ...]]]
) -> None:
    assert _leads(tmp_path, body) == leads


def test_hostile_sources_stay_fast_and_do_not_crash() -> None:
    head = "import stripe\nc = stripe.Customer.retrieve('c')\n"
    many = _calls(head + "c.a = 1\nc.save()\n" * 5000)
    assert len(many) == 5000
    assert _calls(head + "c" + ".a" * 5000 + " = 1\nc.save()\n") is not None
    nested = "".join(" " * i + "if c.a:\n" for i in range(90))
    assert _calls(head + nested + " " * 90 + "c.save()\n") is not None


def test_thousands_of_objects_under_one_name_are_read_in_linear_time() -> None:
    """About 2 s; over 30 s when each save read every use of `c`."""
    body = "".join(f"c.a{i}.x = 1\nc.a{i}.save()\n" for i in range(12_000))
    source = "import stripe\nc = stripe.Customer.retrieve('c')\n" + body
    start = time.perf_counter()
    find_sdk_calls_in_source(source, "m.py", [CUSTOMER])
    assert time.perf_counter() - start < 20


@pytest.mark.parametrize(("sets", "saves", "body_keys"), [(5, 20, ()), (500, 50, None)])
def test_a_name_with_too_much_to_read_shows_its_fields_but_is_not_complete(
    sets: int, saves: int, body_keys: tuple[str, ...] | None
) -> None:
    head = "import stripe\nc = stripe.Customer.retrieve('c')\n"
    call = _calls(head + "c.email = 'x'\n" * sets + "c.save()\n" * saves)[0]
    assert (call.body_keys, call.optional_keys) == (body_keys, ("email",))
