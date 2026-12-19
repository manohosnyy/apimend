"""Calls on an object stripe-python returned: `intent.confirm(...)` is
`stripe.PaymentIntent.confirm(...)` when the code shows what `intent` is."""

from __future__ import annotations

from pathlib import Path
from textwrap import dedent

import pytest

from apimend.tools.code_search import (
    SdkCall,
    find_sdk_calls_in_source,
    find_unfollowed_object_calls,
)
from apimend.tools.field_changes import sdk_call_at

CONFIRM, MODIFY = "stripe.PaymentIntent.confirm", "stripe.PaymentIntent.modify"
RESUME, REJECT = "stripe.Subscription.resume", "stripe.Account.reject"
SYMBOLS = [CONFIRM, MODIFY, RESUME, REJECT]


def _calls(source: str) -> list[SdkCall]:
    return find_sdk_calls_in_source(dedent(source), "m.py", SYMBOLS)


def _found(source: str) -> list[tuple[int, str]]:
    return [(c.line, c.symbol) for c in _calls(source)]


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        # eventyay: retrieved, then confirmed, in one function
        (
            """\
            import stripe
            def confirm(pi, pm):
                payment_intent = stripe.PaymentIntent.retrieve(pi)
                payment_intent.confirm(payment_method=pm)
                return payment_intent
            """,
            [(4, CONFIRM)],
        ),
        # created at module level, used in a function; the class imported by name
        (
            """\
            from stripe import PaymentIntent as PI, Subscription
            intent = PI.create(amount=1)
            def go():
                intent.confirm()
                Subscription("sub_1").resume()
            """,
            [(4, CONFIRM), (5, RESUME)],
        ),
        # an object's method returns the object again; `None` is no other object
        (
            """\
            import stripe
            def go(pi):
                intent = None
                intent = stripe.PaymentIntent.retrieve(pi)
                intent = intent.confirm()
                intent.confirm(payment_method_types=["card"])
            """,
            [(5, CONFIRM), (6, CONFIRM)],
        ),
        # every branch binds the same class
        (
            """\
            import stripe
            def go(pi):
                if pi:
                    intent = stripe.PaymentIntent.retrieve(pi)
                else:
                    intent = stripe.PaymentIntent.create(amount=1)
                intent.confirm()
            """,
            [(7, CONFIRM)],
        ),
        # chained, and async
        (
            """\
            import stripe
            async def go(pi):
                stripe.PaymentIntent.retrieve(pi).confirm()
                sub = await stripe.Subscription.retrieve_async("sub_1")
                await sub.resume_async()
                (await stripe.Account.retrieve_async("a")).reject(reason="fraud")
            """,
            [(3, CONFIRM), (5, RESUME), (6, REJECT)],
        ),
        # returned by a client the scan follows
        (
            """\
            from stripe import StripeClient
            class Pay:
                def __init__(self, key):
                    self._stripe = StripeClient(key)
                def go(self, pi):
                    intent = self._stripe.v1.payment_intents.update(pi, {"amount": 1})
                    intent.confirm()
            """,
            [(6, MODIFY), (7, CONFIRM)],
        ),
    ],
)
def test_calls_on_a_returned_object_are_sites(source: str, expected: list[tuple[int, str]]) -> None:
    assert _found(source) == expected


@pytest.mark.parametrize(
    "body",
    [
        "payment.confirm()",  # pretix: the project's own model, passed in
        "payment = Payment.objects.get(id=pi)\n    payment.confirm()",
        "sub = service.get_subscription(pi)\n    sub.resume()",  # OmoiOS
        "sub = stripe.PaymentIntent.retrieve(pi)\n    sub.resume()",  # another class's method
        "x = stripe.PaymentIntent.list(limit=1)\n    x.confirm()",  # a list, not an intent
        "for x in stripe.PaymentIntent.list():\n        x.confirm()",
        "x = stripe.PaymentIntent.retrieve(pi)\n    x = Payment()\n    x.confirm()",
        "x = stripe.PaymentIntent.retrieve(pi)\n    x, y = pi\n    x.confirm()",
        "x = stripe.PaymentIntent.retrieve(pi).charges\n    x.confirm()",
        "payment = None\n    payment.confirm()",
        "global g\n    g = stripe.PaymentIntent.retrieve(pi)\n    g.confirm()",
        "x = y = other.PaymentIntent.retrieve(pi)\n    x.confirm()",
    ],
)
def test_other_objects_are_no_sites(body: str) -> None:
    assert _found(f"import stripe\ndef go(payment, pi):\n    {body}\n") == []


def test_a_parameter_hides_the_modules_object() -> None:
    source = """\
        import stripe
        intent = stripe.PaymentIntent.retrieve("pi")
        def go(intent):
            intent.confirm()
        """
    assert _found(source) == []


def test_the_fields_an_object_call_sends() -> None:
    plain, sends, chained, unknown = _calls(
        """\
        import stripe
        def go(pi, extra):
            intent = stripe.PaymentIntent.retrieve(pi)
            intent.confirm()
            intent.confirm(payment_method_types=["card"])
            stripe.PaymentIntent.retrieve(pi, expand=["x"]).confirm(return_url="u").refresh()
            intent.confirm(**extra)
        """
    )
    assert plain.body_keys == ()
    assert sends.body_keys == ("payment_method_types",)
    assert chained.body_keys == ("return_url",)  # not the inner call's `expand`
    assert unknown.body_keys is None


def test_a_call_on_an_awaited_object_starts_at_its_parenthesis() -> None:
    source = """\
        import stripe
        async def go():
            (await stripe.Account.retrieve_async("a")).reject(reason="fraud")
        """
    [call] = _calls(source)
    assert (call.line, call.column, call.body_keys) == (3, 5, ("reason",))


def test_a_chained_call_and_the_call_inside_it_keep_their_own_fields() -> None:
    source = 'import stripe\nstripe.PaymentIntent.modify("p", amount=1).confirm(off_session=True)\n'
    found = find_sdk_calls_in_source(source, "m.py", SYMBOLS)
    assert {(c.symbol, c.body_keys) for c in found} == {
        (MODIFY, ("amount",)),
        (CONFIRM, ("off_session",)),
    }


def test_the_verifier_reads_an_object_call_from_source(tmp_path: Path) -> None:
    (tmp_path / "m.py").write_text(
        'import stripe\ni = stripe.PaymentIntent.retrieve("p")\ni.confirm(return_url="u")\n'
    )
    call = sdk_call_at(tmp_path, "m.py", line=3, column=1, symbols=[CONFIRM])
    assert call is not None
    assert call.body_keys == ("return_url",)


def _leads(tmp_path: Path, source: str, name: str = "m.py") -> list[tuple[int, str]]:
    (tmp_path / name).parent.mkdir(exist_ok=True)
    (tmp_path / name).write_text(dedent(source), encoding="utf-8")
    return [(c.line, c.symbol) for c in find_unfollowed_object_calls(tmp_path, SYMBOLS)]


def test_unfollowed_object_calls_are_those_that_show_the_fields_they_send(tmp_path: Path) -> None:
    source = """\
        import stripe
        def go(intent, payment, extra):
            intent.confirm(payment_method_types=["card"])
            payment.confirm()
            payment.confirm(**extra)
            get(intent).confirm(return_url="u")
            intent.modify(amount=1)
            stripe.SetupIntent.confirm("s", return_url="u")
            mine = stripe.PaymentIntent.retrieve("p")
            mine.confirm(return_url="u")
        """
    # `modify` and `create` are no object methods; line 10 is a call site.
    assert _leads(tmp_path, source) == [(3, CONFIRM), (6, CONFIRM)]


def test_an_object_of_another_class_is_not_a_lead(tmp_path: Path) -> None:
    source = """\
        import stripe
        client = stripe.StripeClient("x")
        def go(s, extra):
            setup = stripe.SetupIntent.retrieve(s)
            setup.confirm(payment_method_types=["card"])
            stripe.SetupIntent(s).confirm(payment_method_types=["card"])
            other = client.v1.setup_intents.retrieve(s)
            other.confirm(payment_method_types=["card"])
            either = stripe.SetupIntent.retrieve(s)
            either = extra
            either.confirm(payment_method_types=["card"])
        """
    assert _leads(tmp_path, source) == [(11, CONFIRM)]


def test_no_unfollowed_object_calls_without_stripe_or_in_tests(tmp_path: Path) -> None:
    assert _leads(tmp_path, "def f(leave):\n    leave.reject(reason='late')\n") == []
    assert _leads(tmp_path, "import stripe\nx.reject(reason='late')\n", "tests/test_x.py") == []


def test_hostile_sources_do_not_crash() -> None:
    head = 'import stripe\ni = stripe.PaymentIntent.retrieve("p")\ni.confirm()\n'
    for tail in ("i" + ".confirm()" * 3000 + "\n", "x = " + "1+" * 20000 + "1\n", "def (\n", "\0"):
        assert len(find_sdk_calls_in_source(head + tail, "m.py", SYMBOLS)) <= 2
