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


def test_apply_bump_version_follows_an_imported_constant(tmp_path: Path) -> None:
    pkg = tmp_path / "shop"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "versions.py").write_text('ACME = "2026-05-01"\n', encoding="utf-8")
    (pkg / "client.py").write_text(
        'from shop.versions import ACME\nHEADERS = {"Acme-Version": ACME}\n', encoding="utf-8"
    )

    edits = apply_bump_version(
        tmp_path, header="Acme-Version", from_version="2026-05-01", to_version="2026-11-01"
    )

    assert edits == [("shop/versions.py", 1)]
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
