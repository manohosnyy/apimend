"""Before/after tests for the `rename_symbol` codemod (manifest spec §6).

Sites come from `code_search.find_sdk_calls`, as they do in the pipeline, so these tests
also pin that the codemod resolves names the way the search does.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from textwrap import dedent

import pytest

from apimend.errors import ToolError
from apimend.tools.code_search import find_sdk_calls, find_sdk_calls_in_source
from apimend.tools.sdk_transforms import apply_rename_symbol, rename_symbol_in_source
from apimend.tools.transforms import SiteEdit

ROOT = Path(__file__).resolve().parents[2]
FROM = "acmepay.Charge.create"
TO = "acmepay.Charges.create"


def _src(text: str) -> str:
    return dedent(text).lstrip("\n")


def sites_of(source: str, symbol: str = FROM) -> list[tuple[int, int]]:
    return [(c.line, c.column) for c in find_sdk_calls_in_source(source, "m.py", [symbol])]


def run(
    source: str,
    sites: list[tuple[int, int]] | None = None,
    *,
    from_symbol: str = FROM,
    to_symbol: str = TO,
) -> tuple[str, list[SiteEdit]]:
    return rename_symbol_in_source(
        source,
        sites=sites_of(source, from_symbol) if sites is None else sites,
        from_symbol=from_symbol,
        to_symbol=to_symbol,
    )


def statuses(edits: list[SiteEdit]) -> list[str]:
    return [e.status for e in edits]


def test_renames_the_attribute_chain_after_import_pkg() -> None:
    source = _src(
        """
        import acmepay

        def charge(amount):
            return acmepay.Charge.create(amount=amount)
        """
    )
    new, edits = run(source)

    assert new == source.replace("acmepay.Charge.create", "acmepay.Charges.create")
    assert statuses(edits) == ["applied"]
    assert run(new) == (new, [])  # a second run finds no site and changes nothing


def test_renames_through_an_aliased_package_and_a_dotted_import() -> None:
    source = _src(
        """
        import acmepay as ap
        import acmepay.billing

        ap.Charge.create(amount=1)
        acmepay.Charge.create(amount=2)
        """
    )
    new, edits = run(source)

    assert new == _src(
        """
        import acmepay as ap
        import acmepay.billing

        ap.Charges.create(amount=1)
        acmepay.Charges.create(amount=2)
        """
    )
    assert statuses(edits) == ["applied", "applied"]


def test_rewrites_an_aliased_import_and_keeps_the_local_name() -> None:
    source = _src(
        """
        from acmepay import Charge as AcmeCharge, Refund

        def charge(amount):
            return AcmeCharge.create(amount=amount)

        def deposit(amount):
            return AcmeCharge.create(amount=amount, capture=False)

        def refund(charge_id):
            return Refund.create(charge=charge_id)
        """
    )
    new, edits = run(source)

    assert new == source.replace("import Charge as AcmeCharge", "import Charges as AcmeCharge")
    assert statuses(edits) == ["applied", "applied"]
    assert run(new) == (new, [])


def test_rewrites_an_import_without_as_and_keeps_the_local_name() -> None:
    source = _src(
        """
        from acmepay import Charge

        Charge.create(amount=1)
        """
    )
    new, edits = run(source)

    assert new == _src(
        """
        from acmepay import Charges as Charge

        Charge.create(amount=1)
        """
    )
    assert statuses(edits) == ["applied"]


def test_rewrites_a_direct_function_import() -> None:
    source = _src(
        """
        from acmepay.Charge import create

        create(amount=1)
        """
    )
    new, edits = run(source)

    assert new == source.replace("acmepay.Charge import", "acmepay.Charges import")
    assert statuses(edits) == ["applied"]

    renamed, edits = run(source, to_symbol="acmepay.Charges.create_charge")

    assert renamed == _src(
        """
        from acmepay.Charges import create_charge as create

        create(amount=1)
        """
    )
    assert statuses(edits) == ["applied"]


def test_shared_import_is_unresolved() -> None:
    """Review Focus 1: `Charge` also names `Charge.retrieve`, which is not renamed."""
    source = _src(
        """
        from acmepay import Charge

        def charge(amount):
            return Charge.create(amount=amount)

        def lookup(charge_id):
            return Charge.retrieve(charge_id)
        """
    )
    new, edits = run(source)

    assert new == source
    assert edits == [
        SiteEdit(
            line=4, column=12, status="unresolved", detail="`Charge` is used for other names too"
        )
    ]


def test_an_import_that_cannot_be_rewritten_is_unresolved() -> None:
    sources = {
        "bound twice": "from acmepay import Charge\nfrom acmepay import Charge\nCharge.create()\n",
        "rebound": "from acmepay import Charge\nCharge = None\nCharge.create()\n",
        "other names": "from acmepay.v1 import Charge, Refund\nCharge.create()\nRefund.create()\n",
        "dotted import": "import acmepay.billing\nacmepay.Charge.create()\n",
    }
    targets = {
        "bound twice": TO,
        "rebound": TO,
        "other names": "acmepay.v2.Charge.create",  # the shared `from acmepay.v1` would change
        "dotted import": "acmepay.v2.Charge.create",  # a plain import cannot prove `acmepay.v2`
    }
    for name, source in sources.items():
        from_symbol = "acmepay.v1.Charge.create" if name == "other names" else FROM
        new, edits = run(source, from_symbol=from_symbol, to_symbol=targets[name])

        assert new == source, name
        assert statuses(edits) == ["unresolved"], name
        assert edits[0].detail, name


def test_a_shorter_target_than_the_import_is_unresolved() -> None:
    source = "from acmepay.Charge import create\ncreate()\n"
    new, edits = run(source, to_symbol="acmepay.create")

    assert new == source
    assert statuses(edits) == ["unresolved"]


@pytest.mark.parametrize(
    ("source", "from_symbol", "to_symbol"),
    [
        ("import acmepay.Charge as C\nC.create(1)\n", FROM, "acmepay.create"),
        (
            "import acmepay.v1 as v\nv.Charge.create(1)\n",
            "acmepay.v1.Charge.create",
            "acmepay.Charge.create",
        ),
        (
            "from acmepay.v1 import Charge\nCharge.create(1)\n",
            "acmepay.v1.Charge.create",
            "acmepay.Charge.create",
        ),
    ],
)
def test_an_import_rewrite_that_changes_depth_is_unresolved(
    source: str, from_symbol: str, to_symbol: str
) -> None:
    """`to[:len(P)]` at another depth may not be a module (`acmepay.Charge` is a class)."""
    new, edits = run(source, from_symbol=from_symbol, to_symbol=to_symbol)

    assert new == source
    assert statuses(edits) == ["unresolved"]
    assert "would change depth" in edits[0].detail


def test_a_depth_change_keeping_the_from_module_is_rewritten() -> None:
    source = "from acmepay import Charge\nCharge.create(1)\n"
    new, edits = run(source, to_symbol="acmepay.billing.Charge.create")

    assert new == "from acmepay import billing as Charge\nCharge.Charge.create(1)\n"
    assert statuses(edits) == ["applied"]
    compile(new, "m.py", "exec")
    assert sites_of(new, "acmepay.billing.Charge.create") == [(2, 1)]


def test_non_call_reference_in_a_site_module_is_rewritten() -> None:
    source = _src(
        """
        import acmepay

        acmepay.Charge.create(amount=1)
        handler = acmepay.Charge.create
        HOOKS = {"charge": (acmepay.Charge.create)}
        acmepay.Charge.retrieve("ch_1")
        """
    )
    new, edits = run(source)

    assert new == _src(
        """
        import acmepay

        acmepay.Charges.create(amount=1)
        handler = acmepay.Charges.create
        HOOKS = {"charge": (acmepay.Charges.create)}
        acmepay.Charge.retrieve("ch_1")
        """
    )
    assert statuses(edits) == ["applied"]


def test_a_longer_target_rebuilds_the_chain() -> None:
    source = "from acmepay import Charge\nCharge.create(amount=1)\n"
    new, edits = run(source, to_symbol="acmepay.Charge.v2.create")

    assert new == "from acmepay import Charge\nCharge.v2.create(amount=1)\n"
    assert statuses(edits) == ["applied"]


def test_a_depth_change_through_a_plain_import_is_unresolved() -> None:
    """`import acmepay` proves nothing about `acmepay.billing` being imported."""
    source = "import acmepay\nacmepay.Charge.create(1)\n"
    new, edits = run(source, to_symbol="acmepay.billing.Charge.create")

    assert new == source
    assert statuses(edits) == ["unresolved"]
    assert "changes depth" in edits[0].detail


def test_a_renamed_submodule_of_a_dotted_import_is_unresolved() -> None:
    """`import acmepay.v1` imports `acmepay.v1`, never `acmepay.v2`."""
    source = "import acmepay.v1\nacmepay.v1.Charge.create(1)\n"
    new, edits = run(
        source, from_symbol="acmepay.v1.Charge.create", to_symbol="acmepay.v2.Charge.create"
    )

    assert new == source
    assert statuses(edits) == ["unresolved"]
    assert "acmepay.v1" in edits[0].detail


def test_a_same_depth_rename_through_a_plain_import_still_applies() -> None:
    source = "import acmepay\nacmepay.Charge.create(1)\n"
    new, edits = run(source)

    assert new == "import acmepay\nacmepay.Charges.create(1)\n"
    assert statuses(edits) == ["applied"]


def test_unresolvable_callees_are_unresolved() -> None:
    source = _src(
        """
        from .vendored import Charge
        from acmepay import *

        Charge.create(amount=1)
        Refund.create(amount=1)
        clients["acme"].Charge.create(amount=1)
        """
    )
    new, edits = run(source, sites=[(4, 1), (5, 1), (6, 1), (9, 1)])

    assert new == source
    assert statuses(edits) == ["unresolved"] * 4
    assert "relative import" in edits[0].detail
    assert "star import" in edits[1].detail
    assert "dotted name" in edits[2].detail
    assert edits[3].detail == "no call at 9:1"


def test_already_migrated_and_unrelated_modules_are_untouched(tmp_path: Path) -> None:
    """Review Focus 5: calls on `to` are not sites, and a module that imports the SDK
    without calling `from` is left alone (even a non-call reference in it)."""
    files = {
        "migrated.py": "import acmepay\nacmepay.Charges.create(amount=1)\n",
        "unrelated.py": (
            "import acmepay\nhandler = acmepay.Charge.create\nacmepay.Refund.create()\n"
        ),
        "no_sdk.py": "import requests\nrequests.get('https://example.com')\n",
        "site.py": "import acmepay\nacmepay.Charge.create(amount=1)\n",
    }
    for name, text in files.items():
        (tmp_path / name).write_text(text)
    sites = [(c.file, c.line, c.column) for c in find_sdk_calls(tmp_path, [FROM])]

    assert sites == [("site.py", 2, 1)]
    results = apply_rename_symbol(tmp_path, sites=sites, from_symbol=FROM, to_symbol=TO)

    assert results == [("site.py", SiteEdit(line=2, column=1, status="applied"))]
    for name in ("migrated.py", "unrelated.py", "no_sdk.py"):
        assert (tmp_path / name).read_text() == files[name]
    assert (tmp_path / "site.py").read_text() == files["migrated.py"]

    # A stale site on an already-migrated call is a no-op, and a second scan finds nothing.
    again = apply_rename_symbol(tmp_path, sites=sites, from_symbol=FROM, to_symbol=TO)
    assert [edit.status for _, edit in again] == ["not_present"]
    assert find_sdk_calls(tmp_path, [FROM]) == []
    assert (tmp_path / "site.py").read_text() == files["migrated.py"]


def test_apply_rename_symbol_over_the_wrapped_sample_repo(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    shutil.copytree(ROOT / "examples" / "sample-repo-wrapped", repo)
    before = (repo / "acme_ops" / "sdk_billing.py").read_text()
    sites = [(c.file, c.line, c.column) for c in find_sdk_calls(repo, [FROM])]

    assert [file for file, _, _ in sites] == ["acme_ops/sdk_billing.py"] * 2
    results = apply_rename_symbol(repo, sites=sites, from_symbol=FROM, to_symbol=TO)

    assert [edit.status for _, edit in results] == ["applied", "applied"]
    after = (repo / "acme_ops" / "sdk_billing.py").read_text()
    assert after == before.replace(
        "from acmepay import Charge as AcmeCharge", "from acmepay import Charges as AcmeCharge"
    ).replace("acmepay.Charge.create(", "acmepay.Charges.create(")
    assert "acmepay.Refund.create(charge=charge_id)" in after
    assert "AcmeCharge.create(" in after
    assert find_sdk_calls(repo, [FROM]) == []


def test_apply_reports_an_unreadable_file(tmp_path: Path) -> None:
    (tmp_path / "broken.py").write_text("import acmepay\nacmepay.Charge.create(\n")

    results = apply_rename_symbol(
        tmp_path, sites=[("broken.py", 2, 1)], from_symbol=FROM, to_symbol=TO
    )

    assert results == [
        (
            "broken.py",
            SiteEdit(
                line=2, column=1, status="unresolved", detail="cannot read or parse broken.py"
            ),
        )
    ]


def test_a_call_on_a_client_object_is_unresolved() -> None:
    # The search follows `client = OpenAI()`; the rename leaves such a call for the Fixer.
    source = _src(
        """
        from openai import OpenAI

        client = OpenAI()
        client.responses.create(input="hi")
        """
    )
    new, edits = run(
        source, from_symbol="openai.responses.create", to_symbol="openai.responses.generate"
    )

    assert new == source
    assert statuses(edits) == ["unresolved"]


def test_a_hostile_deep_chain_is_unresolved_not_a_crash(tmp_path: Path) -> None:
    source = "import acmepay\nacmepay.Charge.create()\nx = acmepay" + ".Charge" * 1000 + ".a()\n"
    (tmp_path / "deep.py").write_text(source)

    results = apply_rename_symbol(
        tmp_path, sites=[("deep.py", 2, 1)], from_symbol=FROM, to_symbol=TO
    )

    assert [edit.status for _, edit in results] == ["unresolved"]
    assert (tmp_path / "deep.py").read_text() == source


@pytest.mark.parametrize(
    ("from_symbol", "to_symbol"),
    [
        ("acmepay", TO),  # one segment
        (FROM, "acmepay.class.create"),  # a keyword segment
        (FROM, "acmepay.__debug__.create"),
        (FROM, "acmepay.Charge-s.create"),
        (FROM, "acmepay." + "a" * 200),  # over SYMBOL_MAX
        (FROM, FROM),  # no change
        (FROM, "os.system"),  # another package
        (FROM, "acmepay_evil.Charge.create"),
    ],
)
def test_rejects_a_bad_symbol(tmp_path: Path, from_symbol: str, to_symbol: str) -> None:
    with pytest.raises(ToolError, match="rename_symbol"):
        rename_symbol_in_source(
            "import acmepay\n", sites=[], from_symbol=from_symbol, to_symbol=to_symbol
        )
    # Checked before any file is read: the site's file does not even exist.
    with pytest.raises(ToolError, match="rename_symbol"):
        apply_rename_symbol(
            tmp_path, sites=[("missing.py", 1, 1)], from_symbol=from_symbol, to_symbol=to_symbol
        )
