"""Calls on a `StripeClient` object, as the module-level symbols the manifests name."""

from __future__ import annotations

from pathlib import Path
from textwrap import dedent

import pytest

from apimend.tools.code_search import (
    SdkCall,
    find_sdk_calls_in_source,
    find_unfollowed_calls,
    find_unfollowed_calls_in_source,
)
from apimend.tools.field_changes import sdk_call_at
from apimend.tools.sdk_clients import client_paths

CREATE, MODIFY = "stripe.PaymentIntent.create", "stripe.PaymentIntent.modify"
SESSION = "stripe.checkout.Session.create"
SYMBOLS = [CREATE, MODIFY, SESSION]


def _src(text: str) -> str:
    return dedent(text).lstrip("\n")


def _calls(source: str) -> list[SdkCall]:
    return find_sdk_calls_in_source(_src(source), "m.py", SYMBOLS)


def _unfollowed(source: str) -> list[tuple[int, str]]:
    found = find_unfollowed_calls_in_source(_src(source), "m.py", SYMBOLS)
    return [(c.line, c.symbol) for c in found]


@pytest.mark.parametrize(
    ("symbol", "path"),
    [
        # Checked against stripe-python 17.2.0: same HTTP method and URL on both sides.
        ("stripe.Account.reject", "accounts.reject"),
        ("stripe.Invoice.create_preview", "invoices.create_preview"),
        ("stripe.PaymentIntent.confirm", "payment_intents.confirm"),
        ("stripe.PaymentIntent.modify", "payment_intents.update"),
        ("stripe.checkout.Session.create", "checkout.sessions.create"),
        ("stripe.financial_connections.Session.create", "financial_connections.sessions.create"),
        ("stripe.radar.PaymentEvaluation.create", "radar.payment_evaluations.create"),
        ("stripe.TaxId.list", "tax_ids.list"),
        ("stripe.issuing.Dispute.modify", "issuing.disputes.update"),
        ("stripe.CountrySpec.retrieve", "country_specs.retrieve"),
    ],
)
def test_client_paths_of_a_stripe_symbol(symbol: str, path: str) -> None:
    assert client_paths(symbol) == (
        f"v1.{path}",
        f"v1.{path}_async",
        path,  # `client.payment_intents`: deprecated, still works
        f"{path}_async",
    )


def test_client_paths_of_an_openai_symbol_are_its_own() -> None:
    assert client_paths("openai.responses.create") == ("responses.create",)
    assert client_paths("acmepay.Charge.create") == ()


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (
            """
            from stripe import StripeClient
            client = StripeClient("k")
            client.v1.payment_intents.create(params={"amount": 1})
            client.payment_intents.update("pi_1", {"amount": 1})
            client.v1.checkout.sessions.create({"mode": "payment"})
            client.v1.payment_intents.retrieve("pi_1")
            """,
            [(3, CREATE), (4, MODIFY), (5, SESSION)],
        ),
        (
            """
            import stripe
            class Pay:
                def __init__(self, key):
                    self._stripe = stripe.StripeClient(key, stripe_version="2026-08-26.dahlia")
                async def pay(self):
                    return await self._stripe.v1.payment_intents.create_async({"amount": 1})
            """,
            [(6, CREATE)],
        ),
        (
            """
            import stripe
            stripe.PaymentIntent.create(amount=1)
            """,
            [(2, CREATE)],
        ),
        # Another server (stripe-mock), and options nobody can read.
        (
            """
            from stripe import StripeClient
            a = StripeClient("k", base_addresses={"api": "http://localhost:12111"})
            a.v1.payment_intents.create({"amount": 1})
            b = StripeClient(**options)
            b.v1.payment_intents.create({"amount": 1})
            """,
            [],
        ),
    ],
)
def test_calls_on_a_stripe_client_are_sites(source: str, expected: list[tuple[int, str]]) -> None:
    assert [(c.line, c.symbol) for c in _calls(source)] == expected


CLIENT = "from stripe import StripeClient\nclient = StripeClient('k')\n"


@pytest.mark.parametrize(
    ("call", "sure", "maybe"),
    [
        ("client.v1.payment_intents.create(params={'amount': 1})", ("amount",), ()),
        (
            "client.v1.payment_intents.create({'amount': 1}, {'idempotency_key': 'i'})",
            ("amount",),
            (),
        ),
        ("client.v1.payment_intents.create({'amount': 1}, options={'max': 2})", ("amount",), ()),
        ("client.v1.payment_intents.update('pi_1', {'metadata[a]': 1})", ("metadata",), ()),
        ("client.v1.payment_intents.update(pi, params={'amount': 1})", ("amount",), ()),
        # No params: no field is sent.
        ("client.v1.payment_intents.update('pi_1')", (), ()),
        ("client.v1.payment_intents.create(params=None, options=o)", (), ()),
    ],
)
def test_the_fields_a_client_call_sends(
    call: str, sure: tuple[str, ...], maybe: tuple[str, ...]
) -> None:
    [found] = find_sdk_calls_in_source(CLIENT + call + "\n", "m.py", SYMBOLS)
    assert (found.body_keys, found.optional_keys) == (sure, maybe)


@pytest.mark.parametrize(
    "call",
    [
        "client.v1.payment_intents.create(params)",
        # The dict is the options; the fields are in `params`.
        "client.v1.payment_intents.create(params, {'idempotency_key': 'i'})",
        "client.v1.payment_intents.update('pi_1', build())",
        "client.v1.payment_intents.create({**base, 'amount': 1})",
        "client.v1.payment_intents.create(*args)",
        "client.v1.payment_intents.create(**kwargs)",
    ],
)
def test_fields_that_cannot_be_read_are_unknown(call: str) -> None:
    [found] = find_sdk_calls_in_source(CLIENT + call + "\n", "m.py", SYMBOLS)
    assert found.body_keys is None


def test_params_built_in_the_function_are_read() -> None:
    [found] = _calls(
        """
        from stripe import StripeClient
        client = StripeClient("k")
        def pay(card):
            params = {"amount": 1}
            if card:
                params["payment_method_types"] = ["card"]
            return client.v1.payment_intents.create(params)
        """
    )
    assert found.body_keys == ("amount",)
    assert found.optional_keys == ("payment_method_types",)


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        # A client from another module, a parameter, a function, a container.
        ("client.v1.payment_intents.create({'amount': 1})", [(1, CREATE)]),
        ("def f(sc):\n    sc.payment_intents.update('pi', params={})", [(2, MODIFY)]),
        ("get_client().v1.checkout.sessions.create(params=p)", [(1, SESSION)]),
        ("clients['eu'].v1.payment_intents.create_async(p)", [(1, CREATE)]),
        ("client.v1.payment_intents.create(**kwargs)", [(1, CREATE)]),
        # A service, a namespace or a method kept for later.
        ("intents = client.v1.payment_intents", [(1, CREATE), (1, MODIFY)]),
        ("checkout = client.v1.checkout", [(1, SESSION)]),
        ("run(client.v1.payment_intents.create, p)", [(1, CREATE)]),
        ("v1 = client.v1\nv1.payment_intents.create(p)", [(2, CREATE)]),
        # Not a call of these symbols.
        ("client.v1.payment_intents.retrieve('pi')", []),
        ("client.v1.refunds.create(p)", []),
        ("client.v1.sessions.create(p)", []),
        # An ORM relation, not a StripeClient: it takes fields as keyword arguments.
        ("user.payment_intents.create(amount=1)", []),
        ("user.payment_intents", []),
        ("self.payment_intents = []", []),
        ("import stripe\nstripe.PaymentIntent.create(amount=1)", []),
    ],
)
def test_calls_that_look_like_a_clients_are_reported_unfollowed(
    source: str, expected: list[tuple[int, str]]
) -> None:
    assert _unfollowed(source) == expected


def test_a_followed_call_is_not_unfollowed() -> None:
    assert _unfollowed(CLIENT + "client.v1.payment_intents.create({'amount': 1})\n") == []
    # A service taken from a followed client, by its deprecated path too.
    assert _unfollowed(CLIENT + "intents = client.payment_intents\n") == [
        (3, CREATE),
        (3, MODIFY),
    ]


def test_the_fields_of_an_unfollowed_call() -> None:
    source = (
        "client.v1.payment_intents.create({'amount': 1})\n"
        "get(amount=1).v1.payment_intents.create({'payment_method_types': []})\n"
    )
    first, second = find_unfollowed_calls_in_source(source, "m.py", SYMBOLS)
    assert first.body_keys == ("amount",)
    # Two calls start at the same place: not read, so never cleared.
    assert second.body_keys is None


def test_hostile_sources_do_not_crash() -> None:
    chain = "client.v1.payment_intents" + ".x" * 50_000
    for source in (chain, "client.v1.payment_intents.create(" * 400, "\0payment_intents"):
        assert find_unfollowed_calls_in_source(source, "m.py", SYMBOLS) == []


def _found(root: Path) -> list[tuple[str, int]]:
    return [(c.file, c.line) for c in find_unfollowed_calls(root, SYMBOLS)]


def test_unfollowed_calls_of_a_repo(tmp_path: Path) -> None:
    (tmp_path / "jobs.py").write_text("def run(sc):\n    sc.v1.payment_intents.create({})\n")
    assert _found(tmp_path) == []  # no StripeClient anywhere: not stripe-python's client

    (tmp_path / "deps.py").write_text("from stripe import StripeClient\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_jobs.py").write_text(
        "patch.object(deps.client.v1.payment_intents, 'create')\n"
    )
    assert _found(tmp_path) == [("jobs.py", 2)]


def test_the_verifier_reads_a_client_call_from_source(tmp_path: Path) -> None:
    (tmp_path / "pay.py").write_text(CLIENT + "client.v1.checkout.sessions.create({'mode': 'm'})\n")

    call = sdk_call_at(tmp_path, "pay.py", line=3, column=1, symbols=[SESSION])

    assert call is not None
    assert (call.symbol, call.body_keys) == (SESSION, ("mode",))
