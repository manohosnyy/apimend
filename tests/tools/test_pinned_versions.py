"""`tools/pinned_versions.py`: pinned API versions read from source, and the next release."""

from __future__ import annotations

from pathlib import Path

import pytest

from apimend.tools.pinned_versions import (
    SDK_PINS,
    SDK_PLACES,
    AssumedVersion,
    BundledRelease,
    PinnedVersion,
    detect,
    find_assumed_version,
    find_pinned_versions,
    find_sdk_pins,
    find_sent_versions,
    find_version_places,
    imports_stripe,
    next_release,
    oldest,
    pins_in_source,
)
from apimend.tools.sdk_versions import SdkPin, SdkPins

HEADERS = {
    "Stripe-Version": "stripe",
    "X-GitHub-Api-Version": "github",
    "Acme-Version": "acmepay",
}

STRIPE = [
    BundledRelease(
        id="stripe/stripe-2025-09-30.clover",
        provider="stripe",
        provider_name="Stripe",
        header="Stripe-Version",
        from_version="2025-08-27.basil",
        to_version="2025-09-30.clover",
    ),
    BundledRelease(
        id="stripe/stripe-2026-03-25.dahlia",
        provider="stripe",
        provider_name="Stripe",
        header="Stripe-Version",
        from_version="2026-02-25.clover",
        also_from=("2025-09-30.clover", "2025-11-17.clover"),
        to_version="2026-03-25.dahlia",
    ),
    BundledRelease(
        id="stripe/stripe-2026-09-30.endive",
        provider="stripe",
        provider_name="Stripe",
        header="Stripe-Version",
        from_version="2026-08-26.dahlia",
        to_version="2026-09-30.endive",
    ),
]
GITHUB = [
    BundledRelease(
        id="github/github-2026-03-10",
        provider="github",
        provider_name="GitHub",
        header="X-GitHub-Api-Version",
        from_version="2022-11-28",
        to_version="2026-03-10",
        default_version="2022-11-28",
        hosts=("api.github.com",),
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

    pins = find_sdk_pins(tmp_path, header="stripe-version", versions={"2026-08-26.dahlia"})

    # Not the header: a raw request sends it. Columns count characters, not bytes.
    assert [(p.name, p.line, p.column) for p in pins] == [
        ("stripe.api_version", 2, 1),
        ("stripe_version", 5, 27),
    ]
    assert {p.name for p in pins} == SDK_PINS
    assert find_sdk_pins(tmp_path, header="Acme-Version", versions={"2026-08-26.dahlia"}) == []
    both = {"2026-08-26.dahlia", "2025-09-30.clover"}
    assert [
        (p.line, p.version) for p in find_sdk_pins(tmp_path, header="Stripe-Version", versions=both)
    ] == [(2, "2026-08-26.dahlia"), (5, "2026-08-26.dahlia"), (6, "2025-09-30.clover")]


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


@pytest.mark.parametrize("pin", ["2025-09-30.clover", "2025-11-17.clover"])
def test_next_release_from_an_older_version_it_lists(pin: str) -> None:
    assert next_release("stripe", pin, STRIPE) == ("stripe/stripe-2026-03-25.dahlia", None)


@pytest.mark.parametrize(
    ("pins", "past"),
    [
        (["2026-11-18.endive"], ["2025-09-30.clover", "2026-03-25.dahlia", "2026-09-30.endive"]),
        (["2026-09-30.endive"], ["2025-09-30.clover", "2026-03-25.dahlia", "2026-09-30.endive"]),
        (["2025-11-17.clover"], ["2025-09-30.clover"]),
        (["2025-09-30.clover"], ["2025-09-30.clover"]),
        (["2025-08-27.basil"], []),
        (["2026-11-18.endive", "2026-03-25.dahlia"], ["2025-09-30.clover", "2026-03-25.dahlia"]),
        (["next"], []),  # undated: nothing says what it is past
        (["next", "2026-11-18.endive"], []),  # no oldest
    ],
)
def test_past_releases_end_at_the_oldest_pin_or_before_it(
    tmp_path: Path, pins: list[str], past: list[str]
) -> None:
    code = "".join(f"H{n} = {{'Stripe-Version': '{pin}'}}\n" for n, pin in enumerate(pins))
    (tmp_path / "a.py").write_text(code, encoding="utf-8")

    [found] = detect(tmp_path, [*reversed(STRIPE), *GITHUB])

    assert found.past == tuple(f"stripe/stripe-{version}" for version in past)


def test_a_repo_past_a_release_because_of_its_sdk(tmp_path: Path) -> None:
    [found] = detect(_sdk_repo(tmp_path, prod="14.4.1"), STRIPE, [SDK])
    assert found.past == ("stripe/stripe-2025-09-30.clover",)

    [unclear] = detect(_sdk_repo(tmp_path, prod="14.4.1", dev="12.5.0"), STRIPE, [SDK])
    assert (unclear.pin, unclear.past) == (None, ())


def test_next_release_never_skips_a_gap() -> None:
    """Dahlia lists no such version, however near it is by name or date."""
    chosen, reason = next_release("stripe", "2025-10-29.clover", STRIPE)

    assert chosen is None
    assert reason == (
        "no bundled stripe release starts at 2025-10-29.clover (bundled stripe releases "
        "start at 2025-08-27.basil, 2026-02-25.clover, 2026-08-26.dahlia)"
    )


@pytest.mark.parametrize("pin", ["2026-09-30.endive", "2026-10-28.endive", "2026-12-16.endive"])
def test_a_pin_at_or_past_the_newest_release_says_none_is_later(pin: str) -> None:
    assert next_release("stripe", pin, STRIPE) == (
        None,
        "no later stripe release is bundled: the newest goes to 2026-09-30.endive",
    )


@pytest.mark.parametrize("pin", ["2025-02-24.acacia", "2026-04-22.dahlia", "basil"])
def test_a_pin_before_or_between_the_releases_says_where_they_start(pin: str) -> None:
    """Also a pin with no date: it can't be told to be past them."""
    chosen, reason = next_release("stripe", pin, STRIPE)

    assert chosen is None
    assert reason is not None
    assert reason.startswith(f"no bundled stripe release starts at {pin} (bundled stripe")


def test_an_undated_pin_is_the_newest_only_when_it_is_the_same() -> None:
    [github] = GITHUB
    named = [github.model_copy(update={"from_version": "v1", "to_version": "v2"})]

    assert next_release("github", "v2", named) == (
        None,
        "no later github release is bundled: the newest goes to v2",
    )
    assert next_release("github", "v3", named)[1] == (
        "no bundled github release starts at v3 (bundled github releases start at v1)"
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
            provider_name="AcmePay",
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


SDK = SdkPins(
    provider="stripe",
    package="stripe",
    through="14.4.2",
    pins=(
        SdkPin(since="12.5.0", api_version="2025-08-27.basil"),
        SdkPin(since="14.4.0", api_version="2026-02-25.clover"),
    ),
)
KEYED = "import stripe\nstripe.api_key = KEY\n"


def _sdk_repo(tmp_path: Path, code: str = KEYED, **locks: str) -> Path:
    (tmp_path / "pay.py").write_text(code, encoding="utf-8")
    for name, version in locks.items():
        (tmp_path / f"requirements-{name}.txt").write_text(f"stripe=={version}\n")
    return tmp_path


def test_detect_takes_the_locked_sdks_version_when_the_code_sets_none(tmp_path: Path) -> None:
    [found] = detect(_sdk_repo(tmp_path, prod="14.4.1", dev="14.4.0"), STRIPE, [SDK])

    assert (found.pin, found.pins, found.reason) == ("2026-02-25.clover", (), None)
    assert found.next_release == "stripe/stripe-2026-03-25.dahlia"
    assert found.sdk is not None
    assert (found.sdk.locked.version, found.sdk.locked.file) == ("14.4.0", "requirements-dev.txt")


def test_detect_chooses_nothing_when_lock_files_send_different_versions(tmp_path: Path) -> None:
    [found] = detect(_sdk_repo(tmp_path, prod="12.5.0", dev="14.4.1"), STRIPE, [SDK])

    assert (found.pin, found.next_release) == (None, None)
    assert found.reason == (
        "the locked stripe releases send different API versions "
        "(14.4.1 at requirements-dev.txt:1, 12.5.0 at requirements-prod.txt:1)"
    )


UV_LOCK = '[[package]]\nname = "stripe"\nversion = "{}"\nsource = {{ registry = "https://x" }}\n'


def test_a_pyproject_pin_and_a_lock_that_agree_are_one_version(tmp_path: Path) -> None:
    repo = _sdk_repo(tmp_path)
    (repo / "pyproject.toml").write_text('[project]\ndependencies = ["stripe==14.4.1"]\n')
    (repo / "uv.lock").write_text(UV_LOCK.format("14.4.1"))

    [found] = detect(repo, STRIPE, [SDK])

    assert (found.pin, found.reason) == ("2026-02-25.clover", None)
    assert found.next_release == "stripe/stripe-2026-03-25.dahlia"


def test_a_pyproject_pin_and_a_lock_that_differ_choose_nothing(tmp_path: Path) -> None:
    repo = _sdk_repo(tmp_path)
    (repo / "pyproject.toml").write_text('[project]\ndependencies = ["stripe==12.5.0"]\n')
    (repo / "uv.lock").write_text(UV_LOCK.format("14.4.1"))

    [found] = detect(repo, STRIPE, [SDK])

    assert (found.pin, found.next_release) == (None, None)
    assert found.reason == (
        "the locked stripe releases send different API versions "
        "(12.5.0 at pyproject.toml:2, 14.4.1 at uv.lock:2)"
    )


@pytest.mark.parametrize("other", ["15.0.0", "11.0.0", "14.4.0b1"])
def test_detect_chooses_nothing_when_one_lock_is_unknown(tmp_path: Path, other: str) -> None:
    [found] = detect(_sdk_repo(tmp_path, dev="14.4.1", prod=other), STRIPE, [SDK])

    assert (found.pin, found.next_release) == (None, None)
    assert found.reason is not None
    assert f"stripe {other}" in found.reason
    assert found.sdk is not None
    # The place is that release's, not the first one's.
    assert (found.sdk.locked.version, found.sdk.locked.file) == (other, "requirements-prod.txt")


def test_detect_ignores_a_locked_sdk_no_file_imports(tmp_path: Path) -> None:
    """Often another package's dependency: no run could ever move its version."""
    assert detect(_sdk_repo(tmp_path, "x = 1  # stripe\n", prod="14.4.1"), STRIPE, [SDK]) == []


def test_detect_needs_a_lock_or_a_table(tmp_path: Path) -> None:
    assert detect(_sdk_repo(tmp_path), STRIPE, [SDK]) == []
    assert detect(_sdk_repo(tmp_path, prod="14.4.1"), STRIPE) == []


@pytest.mark.parametrize(
    "line",
    [
        "stripe.api_version = settings.VERSION",
        "stripe.api_version = None",
        "setattr(stripe, 'api_version', V)",
        "stripe.Refund.create(stripe_version=V)",
        "H = {'Stripe-Version': V}",
        "c = stripe.StripeClient(KEY, **options)",
    ],
)
def test_a_version_that_cannot_be_read_still_counts_as_set(tmp_path: Path, line: str) -> None:
    repo = _sdk_repo(tmp_path, f"{KEYED}{line}\n", prod="14.4.1")

    sent, default = find_sent_versions(repo, provider="stripe", header="Stripe-Version", sdks=[SDK])

    assert sent == []
    assert default is not None
    assert default.api_version is None
    assert default.reason == "the code sets the version at pay.py:3 in a way apimend can't read"


def test_the_versions_in_the_code_count_before_the_sdks(tmp_path: Path) -> None:
    code = (
        "stripe.api_version = '2025-09-30.clover'\n"
        "H = {'Stripe-Version': '2025-08-27.basil'}\n"
        "f(stripe_version='2025-09-30.clover')\n"
    )
    repo = _sdk_repo(tmp_path, KEYED + code, prod="14.4.1")

    assert find_sent_versions(repo, provider="stripe", header="Stripe-Version", sdks=[SDK]) == (
        ["2025-08-27.basil", "2025-09-30.clover"],
        None,
    )
    assert find_sent_versions(repo, provider="github", header="X", sdks=[SDK]) == ([], None)


def test_with_no_version_in_the_code_the_sdks_is_sent(tmp_path: Path) -> None:
    repo = _sdk_repo(tmp_path, KEYED, prod="14.4.1")

    sent, default = find_sent_versions(repo, provider="stripe", header="Stripe-Version", sdks=[SDK])

    assert default is not None
    assert sent == [default.api_version] == ["2026-02-25.clover"]


def test_version_places_are_the_key_and_the_clients(tmp_path: Path) -> None:
    code = (
        "import stripe\n"
        "from stripe import StripeClient\n"
        "\n"
        "def a():\n"
        "    stripe.api_key = KEY\n"
        "é = StripeClient(KEY)\n"
        "stripe.api_key = old\n"
        "stripe.api_version = V\n"
        "c = stripe.StripeClient(KEY, stripe_version=V)\n"
    )
    places = find_version_places(_sdk_repo(tmp_path, code))

    assert [(p.name, p.file, p.line, p.column) for p in places] == [
        ("stripe.api_key", "pay.py", 5, 5),
        ("stripe.StripeClient", "pay.py", 6, 5),
    ]
    assert {p.name for p in places} == SDK_PLACES


@pytest.mark.parametrize(
    ("code", "uses"),
    [
        ("import stripe\n", True),
        ("import stripe.error\n", True),
        ("from stripe import Refund\n", True),
        ("from .stripe import x\n", False),
        ("import striped  # stripe\n", False),
    ],
)
def test_imports_stripe(tmp_path: Path, code: str, uses: bool) -> None:
    assert imports_stripe(_sdk_repo(tmp_path, code)) is uses


# --- a provider's default version, when the code sends none -----------------------------

CREATE_ISSUE = (
    "import requests\n"
    'requests.post("https://api.github.com/repos/o/r/issues", json={"assignee": "x"})\n'
)


def _assumed(root: Path) -> AssumedVersion | None:
    return find_assumed_version(
        root, header="X-GitHub-Api-Version", version="2022-11-28", hosts=["api.github.com"]
    )


def test_a_call_with_no_version_header_gets_the_providers_default(tmp_path: Path) -> None:
    _write(tmp_path, "z.py", CREATE_ISSUE)
    _write(tmp_path, "bot.py", "\n\n" + CREATE_ISSUE)

    assert _assumed(tmp_path) == AssumedVersion(version="2022-11-28", file="bot.py", line=4)


@pytest.mark.parametrize(
    "call",
    [
        'requests.get(f"https://api.github.com/repos/{o}/{r}")',
        'API = "https://api.github.com"\nrequests.get(f"{API}/user")',
        'requests.get("HTTPS://API.GitHub.com:443/user")',
        'requests.request("GET", "https://api.github.com/user")',
        'import httpx\nhttpx.get("https://api.github.com/user")',
        # one REST call is enough, whatever the others are
        'requests.post("https://api.github.com/graphql")\n'
        'requests.get("https://api.github.com/user")',
        'requests.get("https://api.github.com/graphql/schema")',
    ],
)
def test_calls_a_default_version_is_assumed_for(tmp_path: Path, call: str) -> None:
    _write(tmp_path, "bot.py", f"import requests\n{call}\n")

    assert _assumed(tmp_path) is not None


@pytest.mark.parametrize(
    "call",
    [
        # GraphQL isn't part of the versioned REST API
        'requests.post("https://api.github.com/graphql")',
        'requests.post("https://api.github.com/graphql/")',
        'requests.post("https://api.github.com/graphql?x=1")',
        'requests.post("https://api.github.com/graphql#x")',
        # another host
        'requests.get("https://api.github.com.evil.test/user")',
        'requests.get("https://api.github.com@evil.test/user")',
        'requests.get("https://github.com/o/r")',
        'requests.get("https://ghe.example/api/v3/user")',
        # a URL the scan can't resolve
        'requests.get(f"https://{host}/user")',
        'requests.get(f"https://api.github.com{path}")',
        "requests.get(url)",
        # no call at all
        'URL = "https://api.github.com/user"',
        'print("https://api.github.com/user")',
    ],
)
def test_calls_no_default_version_is_assumed_for(tmp_path: Path, call: str) -> None:
    _write(tmp_path, "bot.py", f"import requests\n{call}\n")

    assert _assumed(tmp_path) is None


@pytest.mark.parametrize(
    "setting",
    [
        'H = {"X-GitHub-Api-Version": "2022-11-28"}',
        'H = {"X-GitHub-Api-Version": settings.VERSION}',
        'session.headers["x-github-api-version"] = version',
        'API_HEADER = "X-GitHub-Api-Version"\nH = {API_HEADER: "2022-11-28"}',
        'H = [("X-GitHub-Api-Version", "2022-11-28")]',
        'H = [(b"X-GitHub-Api-Version", b"2022-11-28")]',
        'session.headers.setdefault("X-GitHub-Api-Version", version)',
        'print "X-GitHub-Api-Version"',  # Python 2: a file that can't be read may set it
    ],
)
def test_nothing_is_assumed_when_the_code_names_the_header(tmp_path: Path, setting: str) -> None:
    """Wherever it is, and whether or not the value can be read."""
    _write(tmp_path, "bot.py", CREATE_ISSUE)
    _write(tmp_path, "sub/settings.py", f"{setting}\n")

    assert _assumed(tmp_path) is None


def test_a_header_only_named_in_prose_is_not_sent(tmp_path: Path) -> None:
    _write(tmp_path, "bot.py", '"""We send no X-GitHub-Api-Version."""\n' + CREATE_ISSUE)
    _write(tmp_path, "notes.py", "# X-GitHub-Api-Version: 2022-11-28\n")

    assert _assumed(tmp_path) == AssumedVersion(version="2022-11-28", file="bot.py", line=3)


def test_an_assumed_version_is_no_certain_next_release(tmp_path: Path) -> None:
    _write(tmp_path, "bot.py", CREATE_ISSUE)

    [detection] = detect(tmp_path, STRIPE + GITHUB)

    assert (detection.provider, detection.pins, detection.pin) == ("github", (), "2022-11-28")
    assert detection.assumed == AssumedVersion(version="2022-11-28", file="bot.py", line=2)
    assert (detection.next_release, detection.reason) == ("github/github-2026-03-10", None)
    assert (detection.certain, detection.unsure) == (None, ("github/github-2026-03-10",))


def test_a_pinned_version_makes_the_next_release_certain(tmp_path: Path) -> None:
    _write(tmp_path, "bot.py", CREATE_ISSUE)
    _write(tmp_path, "h.py", "H = {'X-GitHub-Api-Version': '2022-11-28'}\n")
    _write(tmp_path, "pay.py", "H = {'Stripe-Version': '2026-02-25.clover'}\n")

    github, stripe = detect(tmp_path, STRIPE + GITHUB)

    assert github.assumed is None
    assert (github.certain, github.unsure) == ("github/github-2026-03-10", ())
    assert (stripe.certain, stripe.unsure) == (
        "stripe/stripe-2026-03-25.dahlia",
        ("stripe/stripe-2025-09-30.clover",),
    )


def test_past_releases_come_before_an_assumed_next_one(tmp_path: Path) -> None:
    earlier = GITHUB[0].model_copy(
        update={"id": "github/earlier", "from_version": "v0", "to_version": "2022-11-28"}
    )
    _write(tmp_path, "bot.py", CREATE_ISSUE)

    [detection] = detect(tmp_path, [*GITHUB, earlier])

    assert detection.unsure == ("github/earlier", "github/github-2026-03-10")


def test_no_default_version_is_assumed_for_a_provider_without_one(tmp_path: Path) -> None:
    """Stripe's depends on the account."""
    _write(
        tmp_path, "a.py", 'import requests\nrequests.post("https://api.stripe.com/v1/refunds")\n'
    )

    assert detect(tmp_path, STRIPE + GITHUB) == []
