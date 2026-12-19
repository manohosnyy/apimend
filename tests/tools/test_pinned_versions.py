"""`tools/pinned_versions.py`: pinned API versions read from source, and the next release."""

from __future__ import annotations

from pathlib import Path

import pytest

from apimend.tools.pinned_versions import (
    SDK_PINS,
    BundledRelease,
    PinnedVersion,
    detect,
    find_pinned_versions,
    find_sdk_pins,
    next_release,
    oldest,
    pins_in_source,
)

HEADERS = {
    "Stripe-Version": "stripe",
    "X-GitHub-Api-Version": "github",
    "Acme-Version": "acmepay",
}

STRIPE = [
    BundledRelease(
        id="stripe/stripe-2025-09-30.clover",
        provider="stripe",
        header="Stripe-Version",
        from_version="2025-08-27.basil",
        to_version="2025-09-30.clover",
    ),
    BundledRelease(
        id="stripe/stripe-2026-03-25.dahlia",
        provider="stripe",
        header="Stripe-Version",
        from_version="2026-02-25.clover",
        to_version="2026-03-25.dahlia",
    ),
    BundledRelease(
        id="stripe/stripe-2026-09-30.endive",
        provider="stripe",
        header="Stripe-Version",
        from_version="2026-08-26.dahlia",
        to_version="2026-09-30.endive",
    ),
]
GITHUB = [
    BundledRelease(
        id="github/github-2026-03-10",
        provider="github",
        header="X-GitHub-Api-Version",
        from_version="2022-11-28",
        to_version="2026-03-10",
    )
]


def _pins(source: str) -> list[tuple[str, str, int]]:
    return [(p.provider, p.version, p.line) for p in pins_in_source(source, "m.py", HEADERS)]


def _write(root: Path, rel: str, source: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")


# --- detection patterns ---------------------------------------------------------------


def test_header_in_a_dict_literal() -> None:
    source = "import requests\nrequests.post(url, headers={'Stripe-Version': '2025-08-27.basil'})\n"
    assert _pins(source) == [("stripe", "2025-08-27.basil", 2)]


def test_header_names_compare_case_insensitively() -> None:
    assert _pins("H = {'x-github-api-version': '2022-11-28'}\n") == [("github", "2022-11-28", 1)]


def test_header_in_a_subscript_store() -> None:
    source = (
        "import requests\n"
        "s = requests.Session()\n"
        "s.headers['X-GitHub-Api-Version'] = '2022-11-28'\n"
        "h = {}\n"
        "h['Acme-Version']: str = '2026-05-01'\n"
    )
    assert _pins(source) == [("acmepay", "2026-05-01", 5), ("github", "2022-11-28", 3)]


def test_module_constant_is_resolved_and_located_at_its_assignment() -> None:
    source = (
        "import os\n"
        "\n"
        "ACME_VERSION = '2026-05-01'\n"
        "\n"
        "def auth_headers():\n"
        "    return {'Authorization': os.environ['K'], 'Acme-Version': ACME_VERSION}\n"
    )
    assert _pins(source) == [("acmepay", "2026-05-01", 3)]


def test_annotated_module_constant_is_resolved() -> None:
    source = "V: str = '2026-05-01'\nH = {'Acme-Version': V}\n"
    assert _pins(source) == [("acmepay", "2026-05-01", 1)]


@pytest.mark.parametrize(
    "source",
    [
        # bound twice in the module
        "V = '2026-05-01'\nV = '2026-11-01'\nH = {'Acme-Version': V}\n",
        # a parameter shadows the constant
        "V = '2026-05-01'\ndef f(V):\n    return {'Acme-Version': V}\n",
        # a local shadows it
        "V = '2026-05-01'\ndef f():\n    V = g()\n    return {'Acme-Version': V}\n",
        # a class body binds it
        "V = '2026-05-01'\nclass C:\n    V = g()\n    H = {'Acme-Version': V}\n",
        # imported from another module
        "from settings import V\nH = {'Acme-Version': V}\n",
        # an f-string or a call
        "H = {'Acme-Version': f'{Y}-05-01'}\n",
        "H = {'Acme-Version': version()}\n",
        # not shaped like a version
        "H = {'Acme-Version': 'latest version please'}\n",
        "H = {'Acme-Version': ''}\n",
    ],
    ids=[
        "rebound",
        "parameter",
        "local",
        "class-body",
        "imported",
        "f-string",
        "call",
        "not-a-version",
        "empty",
    ],
)
def test_values_that_are_not_certain_are_not_pins(source: str) -> None:
    assert _pins(source) == []


def test_stripe_api_version_attribute() -> None:
    source = "import stripe\nstripe.api_version = '2025-08-27.basil'\n"
    assert _pins(source) == [("stripe", "2025-08-27.basil", 2)]


def test_stripe_api_version_through_an_alias_and_a_constant() -> None:
    source = (
        "import stripe as s\nSTRIPE_VERSION = '2026-02-25.clover'\ns.api_version = STRIPE_VERSION\n"
    )
    assert _pins(source) == [("stripe", "2026-02-25.clover", 2)]


def test_api_version_of_another_module_is_not_stripe() -> None:
    source = "import openai\nopenai.api_version = '2024-01-01'\n"
    assert _pins(source) == []


def test_stripe_version_keyword() -> None:
    source = (
        "import stripe\n"
        "client = stripe.StripeClient(key, stripe_version='2026-08-26.dahlia')\n"
        "stripe.Customer.create(email=e, stripe_version='2026-08-26.dahlia')\n"
    )
    assert _pins(source) == [
        ("stripe", "2026-08-26.dahlia", 2),
        ("stripe", "2026-08-26.dahlia", 3),
    ]


def test_stripe_version_option() -> None:
    source = (
        "client.v1.refunds.create(p, options={'stripe_version': '2026-08-26.dahlia'})\n"
        "opts = {}\n"
        "opts['stripe_version'] = '2026-08-26.dahlia'\n"
        "other = {'STRIPE_VERSION': '2026-08-26.dahlia', 'version': '2026-08-26.dahlia'}\n"
    )
    assert _pins(source) == [
        ("stripe", "2026-08-26.dahlia", 1),
        ("stripe", "2026-08-26.dahlia", 3),
    ]


def test_sdk_pins_are_stripe_pythons_own_settings(tmp_path: Path) -> None:
    (tmp_path / "pay.py").write_text(
        "import stripe\n"
        "V = '2026-08-26.dahlia'\n"
        "stripe.api_version = V\n"
        "h = {'Stripe-Version': '2026-08-26.dahlia'}\n"
        "s = 'é'; f(stripe_version='2026-08-26.dahlia')\n"
        "f(stripe_version='2025-09-30.clover')\n",
        encoding="utf-8",
    )

    pins = find_sdk_pins(tmp_path, header="stripe-version", version="2026-08-26.dahlia")

    # Not the header: a raw request sends it. Columns count characters, not bytes.
    assert [(p.name, p.line, p.column) for p in pins] == [
        ("stripe.api_version", 2, 1),
        ("stripe_version", 5, 27),
    ]
    assert {p.name for p in pins} == SDK_PINS
    assert find_sdk_pins(tmp_path, header="Acme-Version", version="2026-08-26.dahlia") == []


def test_stripe_patterns_need_stripe_among_the_providers() -> None:
    source = "import stripe\nstripe.api_version = '2025-08-27.basil'\nf(stripe_version='x')\n"
    assert pins_in_source(source, "m.py", {"Acme-Version": "acmepay"}) == []


def test_versions_in_comments_and_docstrings_are_not_pins() -> None:
    source = (
        '"""Pinned to Stripe-Version: 2025-08-27.basil.\n'
        "\n"
        "    headers={'Stripe-Version': '2025-08-27.basil'}\n"
        '"""\n'
        "# headers = {'Stripe-Version': '2025-08-27.basil'}\n"
        "# stripe.api_version = '2025-08-27.basil'\n"
        "def f():\n"
        "    '''{\"X-GitHub-Api-Version\": \"2022-11-28\"}'''\n"
        "    return 'Stripe-Version'\n"
    )
    assert _pins(source) == []


def test_unparsable_source_has_no_pins() -> None:
    assert _pins("def (:\n") == []
    assert _pins("x = 1\x00\n") == []


# --- files ----------------------------------------------------------------------------


def test_find_skips_the_dirs_scan_skips(tmp_path: Path) -> None:
    pin = "H = {'Acme-Version': '2026-05-01'}\n"
    _write(tmp_path, "app/client.py", pin)
    _write(tmp_path, ".venv/lib/acmepay/client.py", pin)
    _write(tmp_path, "env/lib/acmepay/client.py", pin)
    (tmp_path / "env" / "pyvenv.cfg").write_text("home = /usr\n")
    _write(tmp_path, "node_modules/x/client.py", pin)
    _write(tmp_path, "build/lib/client.py", pin)
    _write(tmp_path, "site-packages/acmepay/client.py", pin)

    found = find_pinned_versions(tmp_path, HEADERS)

    assert found == [
        PinnedVersion(provider="acmepay", version="2026-05-01", file="app/client.py", line=1)
    ]


# --- choosing the pin and the next release --------------------------------------------


def test_oldest_orders_by_date() -> None:
    assert oldest(["2026-02-25.clover", "2025-08-27.basil"]) == "2025-08-27.basil"
    assert oldest(["2026-05-01"]) == "2026-05-01"
    assert oldest(["v2", "2026-05-01"]) is None


def test_next_release_is_the_exact_match() -> None:
    assert next_release("stripe", "2026-02-25.clover", STRIPE) == (
        "stripe/stripe-2026-03-25.dahlia",
        None,
    )


def test_next_release_never_skips_a_gap() -> None:
    # 2025-09-30.clover is clover's to_version, but dahlia starts at 2026-02-25.clover.
    chosen, reason = next_release("stripe", "2025-09-30.clover", STRIPE)

    assert chosen is None
    assert reason == (
        "no bundled stripe release starts at 2025-09-30.clover (bundled stripe releases "
        "start at 2025-08-27.basil, 2026-02-25.clover, 2026-08-26.dahlia)"
    )


def test_next_release_when_already_on_the_newest() -> None:
    assert next_release("stripe", "2026-09-30.endive", STRIPE) == (
        None,
        "2026-09-30.endive is the newest stripe version apimend bundles",
    )


def test_detect_one_release_per_provider(tmp_path: Path) -> None:
    _write(tmp_path, "pay.py", "import stripe\nstripe.api_version = '2025-08-27.basil'\n")
    _write(tmp_path, "gh.py", "H = {'X-GitHub-Api-Version': '2022-11-28'}\n")

    detections = detect(tmp_path, STRIPE + GITHUB)

    assert [(d.provider, d.pin, d.next_release, d.reason) for d in detections] == [
        ("github", "2022-11-28", "github/github-2026-03-10", None),
        ("stripe", "2025-08-27.basil", "stripe/stripe-2025-09-30.clover", None),
    ]


def test_detect_two_pins_reports_both_and_uses_the_oldest(tmp_path: Path) -> None:
    _write(tmp_path, "a.py", "H = {'Stripe-Version': '2026-02-25.clover'}\n")
    _write(tmp_path, "b.py", "import stripe\n\nstripe.api_version = '2025-08-27.basil'\n")

    [detection] = detect(tmp_path, STRIPE)

    assert [(p.version, p.file, p.line) for p in detection.pins] == [
        ("2026-02-25.clover", "a.py", 1),
        ("2025-08-27.basil", "b.py", 3),
    ]
    assert detection.pin == "2025-08-27.basil"
    assert detection.next_release == "stripe/stripe-2025-09-30.clover"


def test_detect_reports_nothing_for_a_provider_with_no_pin(tmp_path: Path) -> None:
    _write(tmp_path, "a.py", "import stripe\nstripe.Customer.create(email='a@b.c')\n")

    assert detect(tmp_path, STRIPE + GITHUB) == []


def test_detect_unordered_pins_choose_nothing(tmp_path: Path) -> None:
    acme = [
        BundledRelease(
            id="acmepay/acmepay-2026-11-01",
            provider="acmepay",
            header="Acme-Version",
            from_version="2026-05-01",
            to_version="2026-11-01",
        )
    ]
    _write(tmp_path, "a.py", "H = {'Acme-Version': '2026-05-01'}\nG = {'Acme-Version': 'v2'}\n")

    [detection] = detect(tmp_path, acme)

    assert detection.pin is None
    assert detection.next_release is None
    assert detection.reason == "can't tell which of 2026-05-01, v2 is oldest"
