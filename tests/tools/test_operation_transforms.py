"""Before/after tests for the `replace_operation` and `bump_version` codemods."""

from __future__ import annotations

from pathlib import Path
from textwrap import dedent

from apimend.models import OperationRef
from apimend.tools.operation_transforms import (
    apply_bump_version,
    apply_replace_operation,
    bump_version_in_source,
    replace_operation_in_source,
    update_version_test_expectations,
)

ROOT = Path(__file__).resolve().parents[2]
V1 = OperationRef(method="GET", path="/v1/charges/{charge_id}")
V2 = OperationRef(method="GET", path="/v2/charges/{charge_id}")


def _src(text: str) -> str:
    return dedent(text).lstrip("\n")


def test_replace_operation_rewrites_fstring_path_prefix() -> None:
    source = _src(
        """
        import requests
        def get(cid):
            return requests.get(f"https://api.acmepay.example/v1/charges/{cid}", timeout=5)
        """
    )

    new, [edit] = replace_operation_in_source(
        source, sites=[(3, 12)], from_operation=V1, to_operation=V2
    )

    assert edit.status == "applied"
    assert 'requests.get(f"https://api.acmepay.example/v2/charges/{cid}", timeout=5)' in new


def test_replace_operation_rewrites_relative_path_with_base_url() -> None:
    source = 'async def g(c, cid):\n    return await c.get(f"/v1/charges/{cid}")\n'

    new, [edit] = replace_operation_in_source(
        source, sites=[(2, 18)], from_operation=V1, to_operation=V2
    )

    assert edit.status == "applied"
    assert 'c.get(f"/v2/charges/{cid}")' in new


def test_replace_operation_changes_method_attribute() -> None:
    source = 'import requests\nrequests.get("https://api.acmepay.example/v1/charges/ch_1")\n'
    to = OperationRef(method="POST", path="/v2/charges/{charge_id}")

    new, [edit] = replace_operation_in_source(
        source, sites=[(2, 1)], from_operation=V1, to_operation=to
    )

    assert edit.status == "applied"
    assert 'requests.post("https://api.acmepay.example/v2/charges/ch_1")' in new


def test_replace_operation_changes_request_method_literal() -> None:
    source = (
        "import requests\nrequests.request('GET', f'https://api.acmepay.example/v1/charges/{c}')\n"
    )
    to = OperationRef(method="POST", path="/v2/charges/{charge_id}")

    new, [edit] = replace_operation_in_source(
        source, sites=[(2, 1)], from_operation=V1, to_operation=to
    )

    assert edit.status == "applied"
    assert "requests.request('POST', f'https://api.acmepay.example/v2/charges/{c}')" in new


def test_replace_operation_leaves_helper_built_url_unresolved() -> None:
    source = "import requests\nrequests.get(url_for(cid))\n"

    new, [edit] = replace_operation_in_source(
        source, sites=[(2, 1)], from_operation=V1, to_operation=V2
    )

    assert edit.status == "unresolved"
    assert new == source


def test_replace_operation_refuses_different_suffix_shape() -> None:
    source = 'import requests\nrequests.get(f"https://h/v1/a/{x}")\n'

    new, [edit] = replace_operation_in_source(
        source,
        sites=[(2, 1)],
        from_operation=OperationRef(method="GET", path="/v1/a/{x}"),
        to_operation=OperationRef(method="GET", path="/v2/a/{x}/b"),
    )

    assert edit.status == "unresolved"
    assert new == source


def test_apply_replace_operation_writes_the_file(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text(
        'import requests\nrequests.get(f"https://h/v1/charges/{c}")\n', encoding="utf-8"
    )

    [edit] = apply_replace_operation(
        tmp_path, "app.py", sites=[(2, 1)], from_operation=V1, to_operation=V2
    )

    assert edit.status == "applied"
    assert "/v2/charges/" in (tmp_path / "app.py").read_text(encoding="utf-8")


def test_bump_version_rewrites_module_constant_used_in_header_dict() -> None:
    source = (ROOT / "examples/sample-repo/acme_shop/acmepay.py").read_text(encoding="utf-8")

    new, lines = bump_version_in_source(
        source, header="Acme-Version", from_version="2026-05-01", to_version="2026-11-01"
    )

    assert 'ACME_VERSION = "2026-11-01"' in new
    assert "2026-05-01" not in new
    assert lines == [7]


def test_bump_version_rewrites_inline_header_literal() -> None:
    source = _src(
        """
        def h():
            return {"acme-version": '2026-05-01', "X": "2026-05-01"}
        """
    )

    new, lines = bump_version_in_source(
        source, header="Acme-Version", from_version="2026-05-01", to_version="2026-11-01"
    )

    assert """{"acme-version": '2026-11-01', "X": "2026-05-01"}""" in new
    assert lines == [2]


def test_bump_version_rewrites_subscript_assignment() -> None:
    source = "s.headers['Acme-Version'] = '2026-05-01'\n"

    new, _ = bump_version_in_source(
        source, header="Acme-Version", from_version="2026-05-01", to_version="2026-11-01"
    )

    assert new == "s.headers['Acme-Version'] = '2026-11-01'\n"


def test_bump_version_ignores_same_literal_elsewhere() -> None:
    source = 'SINCE = "2026-05-01"\nVERSION = "2026-05-01"\nH = {"Other": VERSION}\n'

    new, lines = bump_version_in_source(
        source, header="Acme-Version", from_version="2026-05-01", to_version="2026-11-01"
    )

    assert new == source
    assert lines == []


def test_bump_version_rewrites_each_version_it_can_start_from() -> None:
    source = _src(
        """
        V = "2026-03-01"
        A = {"Acme-Version": "2026-04-01"}
        B = {"Acme-Version": "2026-05-01"}
        C = {"Acme-Version": V}
        D = {"Acme-Version": "2026-02-01"}
        """
    )

    new, lines = bump_version_in_source(
        source,
        header="Acme-Version",
        from_version="2026-05-01",
        to_version="2026-11-01",
        also_from=["2026-03-01", "2026-04-01"],
    )

    assert lines == [1, 2, 3]
    assert new.count("2026-11-01") == 3
    assert 'D = {"Acme-Version": "2026-02-01"}' in new


def test_apply_bump_version_follows_an_imported_constant(tmp_path: Path) -> None:
    pkg = tmp_path / "shop"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "versions.py").write_text('ACME = "2026-05-01"\n', encoding="utf-8")
    (pkg / "client.py").write_text(
        'from shop.versions import ACME\nHEADERS = {"Acme-Version": ACME}\n', encoding="utf-8"
    )

    edits = apply_bump_version(
        tmp_path,
        header="Acme-Version",
        from_version="2026-08-01",
        to_version="2026-11-01",
        also_from=("2026-05-01",),
    )

    assert edits == [("shop/versions.py", 1, "2026-05-01")]
    assert (pkg / "versions.py").read_text(encoding="utf-8") == 'ACME = "2026-11-01"\n'


def test_replace_operation_refuses_a_target_path_that_is_not_url_safe() -> None:
    source = 'import requests\nrequests.get(f"https://api.x/v1/charges/{cid}")\n'
    evil = OperationRef(method="GET", path='/v2/"+__import__("os").getcwd()+"/{charge_id}')

    new, [edit] = replace_operation_in_source(
        source, sites=[(2, 1)], from_operation=V1, to_operation=evil
    )

    assert (new, edit.status) == (source, "unresolved")


def test_replace_operation_refuses_a_url_literal_with_escapes() -> None:
    source = 'import requests\nrequests.get("https://api.x\\x2fv1/charges/\\x2fv1/charges/ch_1")\n'

    new, [edit] = replace_operation_in_source(
        source, sites=[(2, 1)], from_operation=V1, to_operation=V2
    )

    assert (new, edit.status) == (source, "unresolved")


def test_bump_version_refuses_a_version_that_is_not_a_plain_token() -> None:
    source = 'H = {"Acme-Version": "2026-05-01"}\n'

    new, lines = bump_version_in_source(
        source, header="Acme-Version", from_version="2026-05-01", to_version='x" + secret + "'
    )

    assert (new, lines) == (source, [])


def test_bump_version_refuses_a_version_with_a_trailing_newline() -> None:
    source = 'H = {"Acme-Version": "2026-05-01"}\n'

    new, lines = bump_version_in_source(
        source, header="Acme-Version", from_version="2026-05-01", to_version="2027-03-01\n"
    )

    assert (new, lines) == (source, [])


def _stripe_bump(source: str, header: str = "Stripe-Version") -> tuple[str, list[int]]:
    return bump_version_in_source(
        source, header=header, from_version="2025-08-27.basil", to_version="2025-09-30.clover"
    )


def test_bump_version_rewrites_stripe_api_version() -> None:
    source = 'import stripe\nstripe.api_version = "2025-08-27.basil"\n'

    new, lines = _stripe_bump(source)

    assert new == 'import stripe\nstripe.api_version = "2025-09-30.clover"\n'
    assert lines == [2]


def test_bump_version_rewrites_stripe_api_version_through_an_alias_and_a_constant() -> None:
    source = _src(
        """
        import stripe as s
        STRIPE_VERSION = "2025-08-27.basil"
        s.api_version = STRIPE_VERSION
        """
    )

    new, lines = _stripe_bump(source)

    assert 'STRIPE_VERSION = "2025-09-30.clover"' in new
    assert "s.api_version = STRIPE_VERSION" in new
    assert lines == [2]


def test_bump_version_rewrites_the_stripe_version_keyword() -> None:
    source = _src(
        """
        import stripe
        client = stripe.StripeClient(key, stripe_version="2025-08-27.basil")
        stripe.Customer.create(email=e, stripe_version='2025-08-27.basil', other="2025-08-27.basil")
        """
    )

    new, lines = _stripe_bump(source)

    assert 'stripe_version="2025-09-30.clover")' in new
    assert "stripe_version='2025-09-30.clover', other=\"2025-08-27.basil\")" in new
    assert lines == [2, 3]


def test_bump_version_rewrites_the_stripe_version_option() -> None:
    source = _src(
        """
        client.v1.refunds.create(p, options={"stripe_version": "2025-08-27.basil"})
        opts["stripe_version"] = "2025-08-27.basil"
        other = {"version": "2025-08-27.basil"}
        """
    )

    new, lines = _stripe_bump(source)

    assert 'options={"stripe_version": "2025-09-30.clover"}' in new
    assert 'opts["stripe_version"] = "2025-09-30.clover"' in new
    assert 'other = {"version": "2025-08-27.basil"}' in new
    assert lines == [1, 2]
    assert _stripe_bump(source, header="X-GitHub-Api-Version") == (source, [])


def test_bump_version_rewrites_an_annotated_header_store() -> None:
    source = 'h: dict[str, str] = {}\nh["Stripe-Version"]: str = "2025-08-27.basil"\n'

    new, lines = _stripe_bump(source)

    assert new.endswith('h["Stripe-Version"]: str = "2025-09-30.clover"\n')
    assert lines == [2]


def test_bump_version_leaves_stripe_sdk_forms_to_stripe() -> None:
    source = _src(
        """
        import stripe
        import openai
        openai.api_version = "2025-08-27.basil"
        stripe.api_version = "2025-08-27.basil"
        f(stripe_version="2025-08-27.basil")
        """
    )

    # Another provider's bump never touches Stripe's SDK pins, and Stripe's never
    # touches another module's `api_version`.
    assert _stripe_bump(source, header="X-GitHub-Api-Version") == (source, [])
    new, lines = _stripe_bump(source)
    assert 'openai.api_version = "2025-08-27.basil"' in new
    assert lines == [4, 5]


def test_bump_version_moves_every_pin_registry_detect_finds(tmp_path: Path) -> None:
    """The codemod rewrites each form `tools/pinned_versions.py` reads, so after a bump
    detect sees only the new version."""
    from apimend.tools.pinned_versions import find_pinned_versions

    (tmp_path / "a.py").write_text(
        _src(
            """
            import requests
            import stripe
            V = "2025-08-27.basil"
            stripe.api_version = V
            c = stripe.StripeClient(k, stripe_version="2025-08-27.basil")
            H = {"Stripe-Version": "2025-08-27.basil"}
            s = requests.Session()
            s.headers["stripe-version"] = V
            c.v1.refunds.create(p, options={"stripe_version": V})
            """
        ),
        encoding="utf-8",
    )
    headers = {"Stripe-Version": "stripe"}
    assert {p.version for p in find_pinned_versions(tmp_path, headers)} == {"2025-08-27.basil"}

    apply_bump_version(
        tmp_path,
        header="Stripe-Version",
        from_version="2025-08-27.basil",
        to_version="2025-09-30.clover",
    )

    assert {p.version for p in find_pinned_versions(tmp_path, headers)} == {"2025-09-30.clover"}


def _version_tests(root: Path, files: dict[str, str]) -> list[tuple[str, int]]:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_src(text), encoding="utf-8")
    return update_version_test_expectations(
        root, header="Acme-Version", from_version="2026-05-01", to_version="2026-11-01"
    )


def test_version_test_expectations_rewrite_equality_assertions(tmp_path: Path) -> None:
    found = _version_tests(
        tmp_path,
        {
            "tests/test_client.py": """
                def test_headers(sent):
                    assert sent.headers["Acme-Version"] == "2026-05-01"
                    assert "2026-05-01" == sent.headers.get("acme-version")
                    assert sent.headers.get("Acme-Version", "x") == '2026-05-01'
                    assert sent.headers["Acme-Version"] != "2026-05-01"
                    assert sent.headers["Other"] == "2026-05-01"
                    assert sent.headers["Acme-Version"] == "2025-01-01"
                """,
        },
    )

    text = (tmp_path / "tests/test_client.py").read_text(encoding="utf-8")
    assert found == [
        ("tests/test_client.py", 2),
        ("tests/test_client.py", 3),
        ("tests/test_client.py", 4),
    ]
    assert 'assert sent.headers["Acme-Version"] == "2026-11-01"' in text
    assert 'assert "2026-11-01" == sent.headers.get("acme-version")' in text
    assert 'assert sent.headers.get("Acme-Version", "x") == \'2026-11-01\'' in text
    # `!=`, another header and another version stay as written.
    assert 'sent.headers["Acme-Version"] != "2026-05-01"' in text
    assert 'sent.headers["Other"] == "2026-05-01"' in text
    assert 'sent.headers["Acme-Version"] == "2025-01-01"' in text


def test_version_test_expectations_cover_each_version_a_bump_starts_from(tmp_path: Path) -> None:
    test = tmp_path / "test_client.py"
    test.write_text('def test(r):\n    assert r.headers["Acme-Version"] == "2026-03-01"\n')

    found = update_version_test_expectations(
        tmp_path,
        header="Acme-Version",
        from_version="2026-05-01",
        to_version="2026-11-01",
        also_from=("2026-03-01",),
    )

    assert found == [("test_client.py", 2)]
    assert '== "2026-11-01"' in test.read_text()


def test_version_test_expectations_touch_test_files_only(tmp_path: Path) -> None:
    pinned = 'def check(sent):\n    assert sent.headers["Acme-Version"] == "2026-05-01"\n'
    found = _version_tests(
        tmp_path,
        {"app/check.py": pinned, "tests/conftest.py": pinned, "tests/test_ok.py": pinned},
    )

    assert found == [("tests/test_ok.py", 2)]
    assert "2026-05-01" in (tmp_path / "app/check.py").read_text(encoding="utf-8")
    assert "2026-05-01" in (tmp_path / "tests/conftest.py").read_text(encoding="utf-8")


def test_version_test_expectations_skip_an_unparsable_test(tmp_path: Path) -> None:
    assert _version_tests(tmp_path, {"tests/test_bad.py": "def (:\n"}) == []
