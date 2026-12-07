"""Before/after tests for the `change_auth_header` codemod (manifest spec §6, §11).

Only the scheme word or the header name around a credential reference may change: every
test that rewrites a value also checks the credential expression is byte-for-byte the
same afterwards.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from textwrap import dedent

import pytest

from apimend.errors import ToolError
from apimend.tools.auth_transforms import (
    ImportedSource,
    apply_change_auth_header,
    change_auth_header_in_source,
)
from apimend.tools.code_search import find_http_calls
from apimend.tools.transforms import SiteEdit

ROOT = Path(__file__).resolve().parents[2]


def _src(text: str) -> str:
    return dedent(text).lstrip("\n")


def at(source: str, marker: str, nth: int = 0) -> tuple[int, int]:
    """1-based (line, column) of the `nth` occurrence of `marker` in `source`."""
    index = -1
    for _ in range(nth + 1):
        index = source.index(marker, index + 1)
    line = source.count("\n", 0, index) + 1
    return line, index - (source.rfind("\n", 0, index) + 1) + 1


def run(
    source: str,
    sites: list[tuple[int, int]],
    *,
    header: str = "Authorization",
    from_scheme: str = "token",
    to_scheme: str = "Bearer",
    to_header: str | None = None,
) -> tuple[str, list[SiteEdit], list[ImportedSource]]:
    return change_auth_header_in_source(
        source,
        sites=sites,
        header=header,
        from_scheme=from_scheme,
        to_scheme=to_scheme,
        to_header=to_header,
    )


def statuses(edits: list[SiteEdit]) -> list[str]:
    return [edit.status for edit in edits]


SAMPLE = _src(
    """
    import os

    import requests

    ACME_VERSION = "2026-05-01"


    def auth_headers() -> dict[str, str]:
        return {
            "Authorization": f"token {os.environ['ACMEPAY_API_KEY']}",
            "Acme-Version": ACME_VERSION,
        }


    def retrieve_charge(charge_id: str) -> object:
        return requests.get(
            f"https://api.acmepay.example/v1/charges/{charge_id}", headers=auth_headers()
        ).json()
    """
)


def test_rewrites_an_fstring_scheme_and_keeps_the_credential() -> None:
    credential = "{os.environ['ACMEPAY_API_KEY']}"

    new, edits, imported = run(SAMPLE, [at(SAMPLE, "requests.get(")])

    assert statuses(edits) == ["applied"]
    assert imported == []
    assert new == SAMPLE.replace('f"token {', 'f"Bearer {')
    assert new.count(credential) == SAMPLE.count(credential) == 1
    assert f'"Authorization": f"Bearer {credential}",' in new


@pytest.mark.parametrize(
    ("value", "expected", "credential"),
    [
        (
            '"token " + os.environ["ACMEPAY_API_KEY"]',
            '"Bearer " + os.environ["ACMEPAY_API_KEY"]',
            ' + os.environ["ACMEPAY_API_KEY"]',
        ),
        (
            '"token {}".format(os.environ["ACMEPAY_API_KEY"])',
            '"Bearer {}".format(os.environ["ACMEPAY_API_KEY"])',
            '{}".format(os.environ["ACMEPAY_API_KEY"])',
        ),
        (
            '"token %s" % os.environ["ACMEPAY_API_KEY"]',
            '"Bearer %s" % os.environ["ACMEPAY_API_KEY"]',
            '%s" % os.environ["ACMEPAY_API_KEY"]',
        ),
        ("'Token ' + key + ''", "'Bearer ' + key + ''", "' + key + ''"),
        ("rf'token {key}'", "rf'Bearer {key}'", "{key}'"),
        ('"token sk_test_placeholder"', '"Bearer sk_test_placeholder"', 'sk_test_placeholder"'),
    ],
    ids=["concatenation", "format", "percent", "chained-concat", "raw-fstring", "plain-literal"],
)
def test_rewrites_concatenation_format_and_percent_forms(
    value: str, expected: str, credential: str
) -> None:
    source = _src(
        f"""
        import os
        import requests

        def charge(key: str) -> None:
            requests.post("https://api.acmepay.example", headers={{"Authorization": {value}}})
        """
    )

    new, edits, _ = run(source, [at(source, "requests.post(")])

    assert statuses(edits) == ["applied"]
    assert new == source.replace(value, expected)
    assert new.count(credential) == source.count(credential) == 1


def test_follows_a_client_constructor_and_headers_update() -> None:
    source = _src(
        """
        import os

        import httpx
        import requests

        KEY = os.environ["ACMEPAY_API_KEY"]


        def auth_headers() -> dict[str, str]:
            return {"Authorization": f"token {KEY}", "Acme-Version": "2026-05-01"}


        def checkout() -> None:
            with httpx.Client(headers=auth_headers(), timeout=10) as client:
                client.post("https://api.acmepay.example/v1/charges", json={})


        def list_charges() -> None:
            with requests.Session() as session:
                session.headers.update(auth_headers())
                session.get("https://api.acmepay.example/v1/charges")


        def refunds() -> None:
            session = requests.Session()
            session.headers["authorization"] = "token %s" % KEY
            session.get("https://api.acmepay.example/v1/refunds")
        """
    )
    sites = [at(source, "client.post("), at(source, "session.get("), at(source, "session.get(", 1)]

    new, edits, _ = run(source, sites)

    assert statuses(edits) == ["applied", "applied", "applied"]
    assert new == source.replace('f"token {KEY}"', 'f"Bearer {KEY}"').replace(
        '"token %s" % KEY', '"Bearer %s" % KEY'
    )
    assert new.count("{KEY}") == 1
    assert new.count("% KEY") == 1


def test_follows_a_local_dict_and_its_stores() -> None:
    source = _src(
        """
        import requests

        def charge(key: str) -> None:
            headers = {"Accept": "application/json"}
            headers["Authorization"] = "token " + key
            requests.post("https://api.acmepay.example/v1/charges", headers=headers)
            requests.get("https://api.acmepay.example/v1/charges", headers=headers)
        """
    )
    sites = [at(source, "requests.post("), at(source, "requests.get(")]

    new, edits, _ = run(source, sites)

    assert statuses(edits) == ["applied", "applied"]
    assert new == source.replace('"token " + key', '"Bearer " + key')


def _write(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_src(text), encoding="utf-8")


HELPER = """
    import os


    def auth_headers() -> dict[str, str]:
        return {"Authorization": f"token {os.environ['ACMEPAY_API_KEY']}"}
    """
BILLING = """
    import requests

    from shop.acmepay import auth_headers


    def charge() -> None:
        requests.post("https://api.acmepay.example/v1/charges", headers=auth_headers())
    """
CHECKOUT = """
    import httpx

    from shop.acmepay import auth_headers


    def checkout() -> None:
        with httpx.Client(headers=auth_headers()) as client:
            client.post("https://api.acmepay.example/v1/charges")
    """


def test_follows_an_imported_header_function(tmp_path: Path) -> None:
    _write(
        tmp_path,
        {
            "shop/__init__.py": "",
            "shop/acmepay.py": HELPER,
            "shop/billing.py": BILLING,
            "shop/checkout.py": CHECKOUT,
        },
    )
    billing, checkout = _src(BILLING), _src(CHECKOUT)
    sites = [
        ("shop/billing.py", *at(billing, "requests.post(")),
        ("shop/checkout.py", *at(checkout, "client.post(")),
    ]
    kwargs = {"header": "Authorization", "from_scheme": "token", "to_scheme": "Bearer"}

    results = apply_change_auth_header(tmp_path, sites=sites, to_header=None, **kwargs)

    assert [(file, edit.status) for file, edit in results] == [
        ("shop/billing.py", "applied"),
        ("shop/checkout.py", "applied"),
    ]
    helper = (tmp_path / "shop/acmepay.py").read_text(encoding="utf-8")
    assert helper == _src(HELPER).replace('f"token {', 'f"Bearer {')
    assert "Bearer Bearer" not in helper
    assert (tmp_path / "shop/billing.py").read_text(encoding="utf-8") == billing
    assert (tmp_path / "shop/checkout.py").read_text(encoding="utf-8") == checkout

    again = apply_change_auth_header(tmp_path, sites=sites, to_header=None, **kwargs)

    assert [edit.status for _, edit in again] == ["not_present", "not_present"]
    assert (tmp_path / "shop/acmepay.py").read_text(encoding="utf-8") == helper


def test_reports_imported_sources_from_one_file() -> None:
    source = _src(BILLING)

    new, edits, imported = run(source, [at(source, "requests.post(")])

    assert new == source
    assert statuses(edits) == ["unresolved"]
    assert imported == [ImportedSource(module="shop.acmepay", function="auth_headers")]


def test_rewrites_the_sample_repo(tmp_path: Path) -> None:
    shutil.copytree(ROOT / "examples/sample-repo/acme_shop", tmp_path / "acme_shop")
    calls = find_http_calls(tmp_path)
    before = {p.name: p.read_text(encoding="utf-8") for p in (tmp_path / "acme_shop").glob("*.py")}

    results = apply_change_auth_header(
        tmp_path,
        sites=[(c.file, c.line, c.column) for c in calls],
        header="Authorization",
        from_scheme="token",
        to_scheme="Bearer",
        to_header=None,
    )

    assert len(results) == len(calls) >= 6
    assert {edit.status for _, edit in results} == {"applied"}
    after = {p.name: p.read_text(encoding="utf-8") for p in (tmp_path / "acme_shop").glob("*.py")}
    changed = {name for name in before if before[name] != after[name]}
    assert changed == {"acmepay.py"}
    assert after["acmepay.py"] == before["acmepay.py"].replace(
        "f\"token {os.environ['ACMEPAY_API_KEY']}\"", "f\"Bearer {os.environ['ACMEPAY_API_KEY']}\""
    )


@pytest.mark.parametrize(
    ("value", "from_scheme", "to_header", "expected"),
    [
        (
            "{'Authorization': f'token {key}'}",
            "token",
            "X-Acme-Key",
            "{'X-Acme-Key': f'Bearer {key}'}",
        ),
        (
            '{"Authorization": "Bearer " + key}',
            "Bearer",
            "X-Acme-Key",
            '{"X-Acme-Key": "Bearer " + key}',
        ),
        ('dict(Authorization="token " + key)', "token", "ApiKey", 'dict(ApiKey="Bearer " + key)'),
    ],
    ids=["scheme-and-header", "header-only", "dict-keyword"],
)
def test_renames_the_header_with_to_header(
    value: str, from_scheme: str, to_header: str, expected: str
) -> None:
    source = _src(
        f"""
        import requests

        def charge(key: str) -> None:
            requests.post("https://api.acmepay.example/v1/charges", headers={value})
        """
    )

    new, edits, _ = run(
        source, [at(source, "requests.post(")], from_scheme=from_scheme, to_header=to_header
    )

    assert statuses(edits) == ["applied"]
    assert new == source.replace(value, expected)


def test_renames_a_stored_header_keeping_its_quotes() -> None:
    source = _src(
        """
        import requests

        def charge(key: str) -> None:
            session = requests.Session()
            session.headers['Authorization'] = f"token {key}"
            session.post("https://api.acmepay.example/v1/charges")
        """
    )

    new, edits, _ = run(source, [at(source, "session.post(")], to_header="X-Acme-Key")

    assert statuses(edits) == ["applied"]
    assert "session.headers['X-Acme-Key'] = f\"Bearer {key}\"" in new


def test_already_migrated_is_not_present() -> None:
    migrated = SAMPLE.replace('f"token {', 'f"Bearer {')

    new, edits, _ = run(migrated, [at(migrated, "requests.get(")])

    assert statuses(edits) == ["not_present"]
    assert new == migrated
    assert "Bearer Bearer" not in new


def test_a_partly_migrated_file_edits_only_the_stale_helper() -> None:
    source = _src(
        """
        import requests

        def _charges_headers(key: str) -> dict[str, str]:
            return {"Authorization": f"Bearer {key}"}

        def _refunds_headers(key: str) -> dict[str, str]:
            headers = {"Authorization": "token " + key}
            return headers

        def run(key: str) -> None:
            requests.get("https://api.acmepay.example/v1/charges", headers=_charges_headers(key))
            requests.get("https://api.acmepay.example/v1/refunds", headers=_refunds_headers(key))
        """
    )
    sites = [at(source, "requests.get("), at(source, "requests.get(", 1)]

    new, edits, _ = run(source, sites)

    assert statuses(edits) == ["not_present", "applied"]
    assert new == source.replace('"token " + key', '"Bearer " + key')
    assert "Bearer Bearer" not in new


def test_no_header_entry_in_a_resolved_source_is_not_present() -> None:
    source = 'import requests\nrequests.get("https://x.example", headers={"Accept": "json"})\n'

    new, edits, _ = run(source, [at(source, "requests.get(")])

    assert statuses(edits) == ["not_present"]
    assert new == source


def test_edits_only_provider_header_sources() -> None:
    source = _src(
        """
        import os

        import requests

        def sync(gh: str) -> None:
            acme = {"Authorization": f"token {os.environ['ACMEPAY_API_KEY']}"}
            requests.get("https://api.acmepay.example/v1/charges", headers=acme)
            github = {"Authorization": f"token {gh}"}
            requests.get("https://api.github.com/user", headers=github)
            requests.get("https://api.github.com/repos", headers={"Authorization": f"token {gh}"})
        """
    )

    new, edits, _ = run(source, [at(source, "requests.get(")])

    assert statuses(edits) == ["applied"]
    assert new == source.replace('f"token {os.environ', 'f"Bearer {os.environ')
    assert new.count('f"token {gh}"') == 2


def test_a_helper_shared_with_other_calls_is_not_rewritten() -> None:
    source = _src(
        """
        import requests

        def token_headers(key: str) -> dict[str, str]:
            return {"Authorization": f"token {key}"}

        def sync(acme: str, gh: str) -> None:
            requests.get("https://api.acmepay.example/v1/charges", headers=token_headers(acme))
            requests.get("https://api.github.com/user", headers=token_headers(gh))
        """
    )

    new, edits, _ = run(source, [at(source, "requests.get(")])

    assert statuses(edits) == ["unresolved"]
    assert "token_headers" in edits[0].detail
    assert new == source


@pytest.mark.parametrize(
    "body",
    [
        "requests.get(URL, auth=MyAuth())",
        'requests.get(URL, headers={"Accept": "json"}, auth=("user", key))',
        "requests.get(URL)",
        "requests.get(URL, headers=build())",
        "requests.get(URL, headers=headers)",
        "client.get(URL)",
        "requests.get(URL, headers=settings.HEADERS)",
        "requests.get(URL, **options)",
        'requests.get(URL, headers={"Authorization": AUTH_VALUE})',
        'requests.get(URL, headers={"Authorization": f"{scheme} {key}"})',
        'requests.get(URL, headers={**base, "Accept": "json"})',
    ],
    ids=[
        "auth-object",
        "auth-tuple",
        "no-headers",
        "unresolvable-import",
        "parameter",
        "client-parameter",
        "attribute",
        "kwargs",
        "name-value",
        "scheme-not-literal",
        "spread",
    ],
)
def test_invisible_header_source_is_unresolved(body: str) -> None:
    source = _src(
        f"""
        import requests
        from vendor.auth import build, MyAuth
        from shop import settings

        URL = "https://api.acmepay.example/v1/charges"

        def call(headers, client, options, base, key, scheme) -> None:
            {body}
        """
    )
    marker = "client.get(" if body.startswith("client") else "requests.get("

    new, edits, _ = run(source, [at(source, marker)])

    assert statuses(edits) == ["unresolved"]
    assert new == source


def test_unresolvable_import_is_unresolved_across_the_repo(tmp_path: Path) -> None:
    caller = _src(
        """
        import requests
        from vendor.auth import build

        def call() -> None:
            requests.get("https://api.acmepay.example/v1/charges", headers=build())
        """
    )
    (tmp_path / "caller.py").write_text(caller, encoding="utf-8")

    [(file, edit)] = apply_change_auth_header(
        tmp_path,
        sites=[("caller.py", *at(caller, "requests.get("))],
        header="Authorization",
        from_scheme="token",
        to_scheme="Bearer",
        to_header=None,
    )

    assert (file, edit.status) == ("caller.py", "unresolved")
    assert "Authorization" in edit.detail


def test_no_call_at_the_site_is_unresolved() -> None:
    new, edits, _ = run(SAMPLE, [(1, 1)])

    assert statuses(edits) == ["unresolved"]
    assert new == SAMPLE


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("to_scheme", "Bearer {os.environ['AWS_SECRET']}"),
        ("to_scheme", "Bearer sk_live_abcdefghijklmnop"),
        ("to_scheme", "Bearer\n"),
        ("to_scheme", ""),
        ("to_scheme", "B" * 41),
        ("from_scheme", "to ken"),
        ("header", "Authorization: x"),
        ("header", "Authorization\n"),
        ("to_header", "X-Key\n"),
        ("to_header", "X" * 101),
    ],
)
def test_rejects_a_scheme_or_header_outside_the_pattern(
    tmp_path: Path, field: str, value: str
) -> None:
    params = {"header": "Authorization", "from_scheme": "token", "to_scheme": "Bearer"}
    to_header: str | None = None
    if field == "to_header":
        to_header = value
    else:
        params[field] = value
    (tmp_path / "a.py").write_text(SAMPLE, encoding="utf-8")
    site = at(SAMPLE, "requests.get(")

    with pytest.raises(ToolError):
        change_auth_header_in_source(SAMPLE, sites=[site], to_header=to_header, **params)
    with pytest.raises(ToolError):
        apply_change_auth_header(tmp_path, sites=[("a.py", *site)], to_header=to_header, **params)
    assert (tmp_path / "a.py").read_text(encoding="utf-8") == SAMPLE


def test_a_helper_imported_by_other_code_is_not_rewritten(tmp_path: Path) -> None:
    github = """
        import requests

        from shop.acmepay import auth_headers as acme_style_headers


        def user() -> None:
            requests.get("https://api.github.com/user", headers=acme_style_headers())
        """
    _write(
        tmp_path,
        {"shop/__init__.py": "", "shop/acmepay.py": HELPER, "shop/billing.py": BILLING},
    )
    _write(tmp_path, {"shop/github.py": github})
    billing = _src(BILLING)

    [(_, edit)] = apply_change_auth_header(
        tmp_path,
        sites=[("shop/billing.py", *at(billing, "requests.post("))],
        header="Authorization",
        from_scheme="token",
        to_scheme="Bearer",
        to_header=None,
    )

    assert edit.status == "unresolved"
    assert "auth_headers" in edit.detail
    assert (tmp_path / "shop/acmepay.py").read_text(encoding="utf-8") == _src(HELPER)


def test_a_call_level_header_settles_a_client_it_cannot_see() -> None:
    source = _src(
        """
        from httpx import Client

        class Api:
            def __init__(self, key: str) -> None:
                self.session = make_session()
                self.key = key

            def charge(self) -> None:
                self.session.post("https://x", headers={"Authorization": "token " + self.key})
                self.session.get("https://x.example", headers={"Accept": "json"})

        def checkout(key: str) -> None:
            with Client(headers={"Authorization": f"token {key}"}) as client:
                client.post("https://x.example")
        """
    )
    sites = [
        at(source, "self.session.post("),
        at(source, "self.session.get("),
        at(source, "client.post("),
    ]

    new, edits, _ = run(source, sites)

    assert statuses(edits) == ["applied", "unresolved", "applied"]
    assert new == source.replace('"token " + self', '"Bearer " + self').replace(
        'f"token {key}"', 'f"Bearer {key}"'
    )


@pytest.mark.parametrize(
    "value",
    [
        '"\\x74oken " + key',
        'b"token " + key',
        '"token " "abc"',
        '"Basic " + key',
        "key",
        'scheme + " " + key',
    ],
)
def test_a_scheme_it_cannot_see_is_unresolved(value: str) -> None:
    source = f'import requests\nrequests.get("https://x", headers={{"Authorization": {value}}})\n'

    new, edits, _ = run(source, [at(source, "requests.get(")])

    assert statuses(edits) == ["unresolved"]
    assert new == source


def test_rewrites_the_charge_ledger_eval_repo(tmp_path: Path) -> None:
    shutil.copytree(ROOT / "evals/repos/charge-ledger/charge_ledger", tmp_path / "charge_ledger")
    calls = find_http_calls(tmp_path)
    before = (tmp_path / "charge_ledger/ledger.py").read_text(encoding="utf-8")

    results = apply_change_auth_header(
        tmp_path,
        sites=[(c.file, c.line, c.column) for c in calls],
        header="Authorization",
        from_scheme="token",
        to_scheme="Bearer",
        to_header=None,
    )

    assert len(results) == len(calls) >= 5
    assert {edit.status for _, edit in results} == {"applied"}
    after = (tmp_path / "charge_ledger/ledger.py").read_text(encoding="utf-8")
    assert after == before.replace(
        "f\"token {os.environ['ACMEPAY", "f\"Bearer {os.environ['ACMEPAY"
    )


# Fix round 1: header sources shared with non-provider calls (Review Focus 1) ----------

UTIL_HTTP = """
    def token_headers(key: str) -> dict[str, str]:
        return {"Authorization": f"token {key}"}
    """
UTIL_BILLING = """
    import requests

    from shop.util.http import token_headers


    def charge(acme: str) -> None:
        requests.post("https://api.acmepay.example/v1/charges", headers=token_headers(acme))
    """


@pytest.mark.parametrize(
    ("github_file", "github", "util_init"),
    [
        (
            "shop/github.py",
            """
            import requests

            from shop.util import token_headers


            def user(g: str) -> None:
                requests.get("https://api.github.com/user", headers=token_headers(g))
            """,
            "from .http import token_headers\n",
        ),
        (
            "shop/util/github.py",
            """
            import requests

            from . import http


            def user(g: str) -> None:
                requests.get("https://api.github.com/user", headers=http.token_headers(g))
            """,
            "",
        ),
        (
            "shop/github.py",
            """
            import requests

            from shop.util import http as h


            def user(g: str) -> None:
                requests.get("https://api.github.com/user", headers=h.token_headers(g))
            """,
            "",
        ),
        (
            "shop/github.py",
            """
            import requests


            def user(g: str) -> None:
                import shop.util.http as h

                requests.get("https://api.github.com/user", headers=h.token_headers(g))
            """,
            "",
        ),
        (
            "shop/github.py",
            """
            import requests

            from shop.util import http as h


            def user(g: str) -> None:
                requests.get("https://api.github.com/user", headers=getattr(h, "token_headers")(g))
            """,
            "",
        ),
    ],
    ids=["re-export", "relative-module", "aliased-module", "function-level-import", "getattr"],
)
def test_a_helper_reached_through_any_import_style_is_not_rewritten(
    tmp_path: Path, github_file: str, github: str, util_init: str
) -> None:
    _write(
        tmp_path,
        {
            "shop/__init__.py": "",
            "shop/util/http.py": UTIL_HTTP,
            "shop/billing.py": UTIL_BILLING,
            github_file: github,
        },
    )
    (tmp_path / "shop/util/__init__.py").write_text(util_init, encoding="utf-8")
    billing = _src(UTIL_BILLING)

    [(_, edit)] = apply_change_auth_header(
        tmp_path,
        sites=[("shop/billing.py", *at(billing, "requests.post("))],
        header="Authorization",
        from_scheme="token",
        to_scheme="Bearer",
        to_header=None,
    )

    assert edit.status == "unresolved"
    assert "token_headers" in edit.detail
    assert (tmp_path / "shop/util/http.py").read_text(encoding="utf-8") == _src(UTIL_HTTP)


def test_a_file_that_names_the_helper_but_cannot_be_read_counts_as_a_use(
    tmp_path: Path,
) -> None:
    _write(
        tmp_path,
        {"shop/__init__.py": "", "shop/util/http.py": UTIL_HTTP, "shop/billing.py": UTIL_BILLING},
    )
    (tmp_path / "shop/util/__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "shop/legacy.py").write_bytes(
        b"# caf\xe9\nfrom shop.util.http import token_headers\ntoken_headers('g')\n"
    )
    billing = _src(UTIL_BILLING)

    [(_, edit)] = apply_change_auth_header(
        tmp_path,
        sites=[("shop/billing.py", *at(billing, "requests.post("))],
        header="Authorization",
        from_scheme="token",
        to_scheme="Bearer",
        to_header=None,
    )

    assert edit.status == "unresolved"
    assert (tmp_path / "shop/util/http.py").read_text(encoding="utf-8") == _src(UTIL_HTTP)


def test_a_call_level_header_leaves_the_shared_client_alone() -> None:
    source = _src(
        """
        import os

        import requests

        ACME = os.environ["ACMEPAY_API_KEY"]


        def sync() -> None:
            s = requests.Session()
            s.headers["Authorization"] = f"token {os.environ['GITHUB_TOKEN']}"
            s.get("https://api.github.com/user")
            s.post("https://acme.example/v1/charges", headers={"Authorization": f"token {ACME}"})
        """
    )

    new, edits, _ = run(source, [at(source, "s.post(")])

    assert statuses(edits) == ["applied"]
    assert new == source.replace('f"token {ACME}"', 'f"Bearer {ACME}"')
    assert "f\"token {os.environ['GITHUB_TOKEN']}\"" in new


def test_client_headers_shared_with_a_non_provider_call_are_unresolved() -> None:
    source = _src(
        """
        import requests


        def sync(key: str) -> None:
            with requests.Session() as s:
                s.headers.update({"Authorization": f"token {key}"})
                s.get("https://api.github.com/user")
                s.post("https://api.acmepay.example/v1/charges", json={})
        """
    )

    new, edits, _ = run(source, [at(source, "s.post(")])

    assert statuses(edits) == ["unresolved"]
    assert new == source


@pytest.mark.parametrize(
    ("value", "expected", "credential"),
    [
        ('"""token """ + key', '"""Bearer """ + key', '""" + key'),
        ('R"token " + key', 'R"Bearer " + key', '" + key'),
        ('f"token {key!s:>10}"', 'f"Bearer {key!s:>10}"', "{key!s:>10}"),
        ("f'''token {key!r}'''", "f'''Bearer {key!r}'''", "{key!r}'''"),
    ],
    ids=["triple-quoted", "upper-raw-prefix", "fstring-format-spec", "fstring-conversion"],
)
def test_pins_quoting_and_fstring_forms(value: str, expected: str, credential: str) -> None:
    source = f'import requests\nrequests.get("https://x", headers={{"Authorization": {value}}})\n'

    new, edits, _ = run(source, [at(source, "requests.get(")])

    assert statuses(edits) == ["applied"]
    assert new == source.replace(value, expected)
    assert new.count(credential) == source.count(credential) == 1


@pytest.mark.parametrize(
    ("setup", "hidden"),
    [
        (
            's = requests.Session(); s.headers.update({"Accept": "json"}); '
            's.mount("https://", AuthAdapter())',
            "`s.mount`",
        ),
        (
            's = httpx.Client(transport=AuthTransport(), headers={"Accept": "x"})',
            "`transport=`",
        ),
        (
            's = httpx.Client(event_hooks={"request": [sign]}, headers={"Accept": "x"})',
            "`event_hooks=`",
        ),
        (
            's = httpx.Client(mounts={"https://": AuthTransport()}, headers={"Accept": "x"})',
            "`mounts=`",
        ),
        (
            's = requests.Session(); s.headers.update({"Accept": "json"}); '
            's.hooks["response"].append(sign)',
            "`s.hooks`",
        ),
        (
            's = requests.Session(); s.headers.update({"Accept": "json"}); s.auth = AcmeAuth()',
            "`s.auth`",
        ),
        ('s = httpx.Client(auth=AcmeAuth(), headers={"Accept": "x"})', "`auth=`"),
        (
            's = httpx.Client(headers={"Accept": "x"}); s.event_hooks["request"] = [sign]',
            "`s.event_hooks`",
        ),
        ('s = httpx.Client(headers={"Accept": "x"}, **options)', "`**`"),
    ],
    ids=[
        "mount",
        "transport",
        "event-hooks",
        "mounts",
        "hooks",
        "auth-attr",
        "auth-kwarg",
        "event-hooks-attr",
        "kwargs",
    ],
)
def test_a_client_with_hidden_auth_is_unresolved(setup: str, hidden: str) -> None:
    """Auth added by an adapter, transport, hook or auth object never shows in the
    headers, and the recorder can't see it either: never `not_present`."""
    source = _src(
        f"""
        import httpx
        import requests
        from vendor.auth import AcmeAuth, AuthAdapter, AuthTransport, options, sign

        def sync() -> None:
            {setup}
            s.get("https://api.acmepay.example/v1/charges")
        """
    )

    new, edits, _ = run(source, [at(source, "s.get(")])

    assert statuses(edits) == ["unresolved"]
    assert hidden in edits[0].detail
    assert "Authorization" in edits[0].detail
    assert new == source


def test_hidden_client_auth_beats_a_call_level_header() -> None:
    """The transport may rewrite the header the call sets: the site is unresolved."""
    source = _src(
        """
        import httpx
        from vendor.auth import AuthTransport

        def sync(key: str) -> None:
            s = httpx.Client(transport=AuthTransport())
            s.get("https://acme.example/v1/charges", headers={"Authorization": f"token {key}"})
        """
    )

    new, edits, _ = run(source, [at(source, "s.get(")])

    assert statuses(edits) == ["unresolved"]
    assert "`transport=`" in edits[0].detail
    assert new == source


@pytest.mark.parametrize(
    "setup",
    [
        's = httpx.Client(headers={"Accept": "x"}, timeout=10)',
        's = requests.Session(); s.headers.update({"Accept": "json"}); s.verify = False',
    ],
    ids=["httpx-headers", "session-settings"],
)
def test_an_unauthenticated_client_stays_not_present(setup: str) -> None:
    source = _src(
        f"""
        import httpx
        import requests

        def sync() -> None:
            {setup}
            s.get("https://api.acmepay.example/v1/charges")
        """
    )

    new, edits, _ = run(source, [at(source, "s.get(")])

    assert statuses(edits) == ["not_present"]
    assert new == source
