"""Before/after tests for the `rename_field` transform (manifest spec §6)."""

from __future__ import annotations

import os
from pathlib import Path
from textwrap import dedent

import libcst as cst
import pytest
from libcst.metadata import MetadataWrapper

from apimend.errors import ToolError
from apimend.models import Location, SiteStatus
from apimend.tools.transforms import (
    ApplyEdits,
    NodeEdits,
    PayloadAnalysis,
    SiteDecision,
    SiteEdit,
    apply_rename_field,
    rename_field_in_source,
)


def _rename(
    source: str,
    sites: list[tuple[int, int]],
    *,
    location: Location = "request.body",
    from_pointer: str = "/source",
    to_pointer: str = "/payment_method",
) -> tuple[str, list[str]]:
    out, edits = rename_field_in_source(
        dedent(source),
        sites=sites,
        location=location,
        from_pointer=from_pointer,
        to_pointer=to_pointer,
    )
    return out, [e.status for e in edits]


def test_renames_key_in_json_dict_literal() -> None:
    out, statuses = _rename(
        """\
        import requests
        requests.post(URL, json={"amount": 1, "source": tok})
        """,
        [(2, 1)],
    )

    assert out == dedent(
        """\
        import requests
        requests.post(URL, json={"amount": 1, "payment_method": tok})
        """
    )
    assert statuses == ["applied"]


def test_keeps_quote_style() -> None:
    out, statuses = _rename("httpx.post(URL, json={'source': s})\n", [(1, 1)])

    assert out == "httpx.post(URL, json={'payment_method': s})\n"
    assert statuses == ["applied"]


def test_keeps_comments_and_layout() -> None:
    out, _ = _rename(
        """\
        requests.post(
            URL,
            json={
                "amount": 1,  # cents
                "source": tok,  # card token
            },
        )
        """,
        [(1, 1)],
    )

    assert '"payment_method": tok,  # card token' in out
    assert '"amount": 1,  # cents' in out


def test_follows_local_name_to_its_dict_literal() -> None:
    out, statuses = _rename(
        """\
        async def charge_async(amount, currency, source):
            payload = {"amount": amount, "currency": currency, "source": source}
            async with httpx.AsyncClient() as client:
                response = await client.post(URL, json=payload, headers=h())
            return response
        """,
        [(4, 26)],
    )

    assert 'payload = {"amount": amount, "currency": currency, "payment_method": source}' in out
    assert statuses == ["applied"]


def test_renames_subscript_stores_on_the_same_name() -> None:
    out, statuses = _rename(
        """\
        def refund(c, s):
            body: dict[str, Any] = {"charge": c}
            body["source"] = s
            return httpx.post(URL, json=body)
        """,
        [(4, 12)],
    )

    assert 'body["payment_method"] = s' in out
    assert statuses == ["applied"]


def test_renames_dict_call_keyword() -> None:
    out, statuses = _rename("requests.post(URL, json=dict(amount=1, source=s))\n", [(1, 1)])

    assert out == "requests.post(URL, json=dict(amount=1, payment_method=s))\n"
    assert statuses == ["applied"]


def test_nested_pointer() -> None:
    out, statuses = _rename(
        'requests.post(URL, json={"card": {"source": s}, "source": t})\n',
        [(1, 1)],
        from_pointer="/card/source",
        to_pointer="/card/payment_method",
    )

    assert out == 'requests.post(URL, json={"card": {"payment_method": s}, "source": t})\n'
    assert statuses == ["applied"]


def test_pointer_segments_are_unescaped() -> None:
    out, _ = _rename(
        'requests.post(URL, json={"a/b": 1})\n',
        [(1, 1)],
        from_pointer="/a~1b",
        to_pointer="/a~0b",
    )

    assert out == 'requests.post(URL, json={"a~b": 1})\n'


def test_query_location_uses_params() -> None:
    out, statuses = _rename(
        'requests.get(URL, params={"source": s}, json={"source": s})\n',
        [(1, 1)],
        location="request.query",
    )

    assert out == 'requests.get(URL, params={"payment_method": s}, json={"source": s})\n'
    assert statuses == ["applied"]


def test_data_kwarg_counts_as_body() -> None:
    out, statuses = _rename('requests.post(URL, data={"source": s})\n', [(1, 1)])

    assert out == 'requests.post(URL, data={"payment_method": s})\n'
    assert statuses == ["applied"]


def test_only_the_targeted_call_changes() -> None:
    source = 'requests.post(URL, json={"source": a})\nrequests.post(URL, json={"source": b})\n'

    out, statuses = _rename(source, [(2, 1)])

    assert out == (
        'requests.post(URL, json={"source": a})\nrequests.post(URL, json={"payment_method": b})\n'
    )
    assert statuses == ["applied"]


def test_not_present_when_literal_lacks_key() -> None:
    source = 'requests.post(URL, json={"amount": 1})\n'

    out, statuses = _rename(source, [(1, 1)])

    assert (out, statuses) == (source, ["not_present"])


def test_not_present_when_kwarg_missing() -> None:
    source = "requests.post(URL, headers=h)\n"

    out, statuses = _rename(source, [(1, 1)])

    assert (out, statuses) == (source, ["not_present"])


def _edits(source: str, sites: list[tuple[int, int]]) -> list[SiteEdit]:
    return rename_field_in_source(
        dedent(source),
        sites=sites,
        location="request.body",
        from_pointer="/source",
        to_pointer="/payment_method",
    )[1]


def test_unresolved_for_function_call_payload() -> None:
    [edit] = _edits("requests.post(URL, json=build())\n", [(1, 1)])

    assert edit.status == "unresolved"
    assert "json" in edit.detail


def test_unresolved_when_name_is_rebound() -> None:
    source = """\
    def f(s, flag):
        payload = {"source": s}
        if flag:
            payload = {"source": "x"}
        return requests.post(URL, json=payload)
    """
    [edit] = _edits(source, [(5, 12)])

    assert edit.status == "unresolved"
    assert "payload" in edit.detail


def test_unresolved_for_parameter_name() -> None:
    [edit] = _edits("def f(payload):\n    return requests.post(URL, json=payload)\n", [(2, 12)])

    assert edit.status == "unresolved"


def test_unresolved_when_spread_may_hold_key() -> None:
    source = 'requests.post(URL, json={"amount": 1, **extra})\n'

    out, statuses = _rename(source, [(1, 1)])

    assert (out, statuses) == (source, ["unresolved"])


def test_spread_with_literal_key_still_renames() -> None:
    out, statuses = _rename(
        """\
        requests.post(
            URL,
            json={
                "source": source,
                **({"description": d} if d else {}),
            },
        )
        """,
        [(1, 1)],
    )

    assert '"payment_method": source,' in out
    assert statuses == ["applied"]


def test_unresolved_when_target_key_exists() -> None:
    source = 'requests.post(URL, json={"source": a, "payment_method": b})\n'

    out, statuses = _rename(source, [(1, 1)])

    assert (out, statuses) == (source, ["unresolved"])


def test_unresolved_when_no_call_at_position() -> None:
    [edit] = _edits('requests.post(URL, json={"source": a})\n', [(1, 5)])

    assert edit.status == "unresolved"
    assert "1:5" in edit.detail


def test_reports_one_edit_per_site_in_order() -> None:
    edits = _edits(
        'requests.post(URL, json={"amount": 1})\nrequests.post(URL, json={"source": b})\n',
        [(2, 1), (1, 1)],
    )

    assert [(e.line, e.status) for e in edits] == [(2, "applied"), (1, "not_present")]


def test_rejects_move_between_parents() -> None:
    with pytest.raises(ToolError, match="move_field"):
        _rename("requests.post(URL)\n", [(1, 1)], from_pointer="/a/b", to_pointer="/c/d")


def test_rejects_header_location() -> None:
    with pytest.raises(ToolError, match=r"request\.header"):
        _rename("requests.post(URL)\n", [(1, 1)], location="request.header")


def test_apply_rewrites_the_file(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text('requests.post(URL, json={"source": s})\n', encoding="utf-8")

    [edit] = apply_rename_field(
        tmp_path,
        "app.py",
        sites=[(1, 1)],
        location="request.body",
        from_pointer="/source",
        to_pointer="/payment_method",
    )

    assert edit.status == "applied"
    assert (tmp_path / "app.py").read_text() == 'requests.post(URL, json={"payment_method": s})\n'


def test_apply_refuses_symlink_and_path_escape(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (tmp_path / "outside.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "link.py").symlink_to(tmp_path / "outside.py")
    kwargs: dict[str, object] = {
        "sites": [(1, 1)],
        "location": "request.body",
        "from_pointer": "/source",
        "to_pointer": "/payment_method",
    }

    with pytest.raises(ToolError, match="symlink"):
        apply_rename_field(repo, "link.py", **kwargs)  # type: ignore[arg-type]
    with pytest.raises(ToolError, match="outside"):
        apply_rename_field(repo, "../outside.py", **kwargs)  # type: ignore[arg-type]


def test_apply_writes_only_on_change(tmp_path: Path) -> None:
    path = tmp_path / "app.py"
    path.write_text('requests.post(URL, json={"amount": 1})\n', encoding="utf-8")
    os.utime(path, (1_000_000, 1_000_000))

    [edit] = apply_rename_field(
        tmp_path,
        "app.py",
        sites=[(1, 1)],
        location="request.body",
        from_pointer="/source",
        to_pointer="/payment_method",
    )

    assert edit.status == "not_present"
    assert path.stat().st_mtime == 1_000_000


def test_call_span_covers_a_multi_line_call() -> None:
    from apimend.tools.transforms import call_span

    source = 'import requests\n\nr = requests.post(\n    "u",\n    json={"a": 1},\n)\n'

    assert call_span(source, line=3, column=5) == (3, 6)
    assert call_span(source, line=1, column=1) is None


@pytest.mark.parametrize(
    ("source", "site"),
    [
        pytest.param(
            """\
            body = {"source": tok}
            send = lambda body: requests.post(URL, json=body)
            """,
            (2, 21),
            id="lambda-parameter-shadows-outer-name",
        ),
        pytest.param(
            """\
            body = {"source": tok}
            if body["source"].startswith("tok_"):
                requests.post(URL, json=body)
            """,
            (3, 5),
            id="later-read-of-the-old-key",
        ),
        pytest.param(
            """\
            body = {"source": tok}
            body.update(extra)
            requests.post(URL, json=body)
            """,
            (3, 1),
            id="mutating-method-may-re-add-the-key",
        ),
        pytest.param(
            """\
            body = {"amount": 1}
            b2 = body
            b2["source"] = tok
            requests.post(URL, json=body)
            """,
            (4, 1),
            id="alias-sets-the-key",
        ),
        pytest.param(
            """\
            def pay():
                body = {"amount": 1}
                def add():
                    body["source"] = tok
                add()
                requests.post(URL, json=body)
            """,
            (6, 5),
            id="nested-function-sets-the-key",
        ),
        pytest.param(
            """\
            body = {"amount": 1}
            add_source(body, tok)
            requests.post(URL, json=body)
            """,
            (3, 1),
            id="helper-sets-the-key",
        ),
    ],
)
def test_unresolved_when_the_name_escapes_or_is_read(source: str, site: tuple[int, int]) -> None:
    out, statuses = _rename(source, [site])

    assert statuses == ["unresolved"]
    assert out == dedent(source)


def test_call_in_a_class_body_uses_the_class_binding() -> None:
    out, statuses = _rename(
        """\
        body = {"source": 1}
        class C:
            body = {"source": 2}
            r = requests.post(URL, json=body)
        """,
        [(4, 9)],
    )

    assert statuses == ["applied"]
    assert out == dedent(
        """\
        body = {"source": 1}
        class C:
            body = {"payment_method": 2}
            r = requests.post(URL, json=body)
        """
    )


class _ZeroKey(PayloadAnalysis):
    """A minimal payload codemod: sets the pointer's key to 0 in a dict literal."""

    follow_conditionals = True
    returns_unresolved = False  # return "unresolved" from hooks instead of raising

    def _unresolved(self, detail: str) -> SiteStatus:
        if self.returns_unresolved:
            return "unresolved"
        raise SiteDecision("unresolved", detail)

    def edit_in(
        self, node: cst.BaseExpression, edits: NodeEdits, *, extra_keys: bool
    ) -> SiteStatus:
        if not isinstance(node, cst.Dict):
            return self._unresolved("not a dict literal")
        found = False
        for element in node.elements:
            if not isinstance(element, cst.DictElement):
                return self._unresolved("spread")
            if (
                isinstance(element.key, cst.SimpleString)
                and element.key.evaluated_value == self.key
            ):
                edits.nodes[id(element.value)] = cst.Integer("0")
                found = True
        return "applied" if found else "not_present"

    def on_store(
        self, name: str, key: cst.SimpleString | None, store: cst.Subscript, edits: NodeEdits
    ) -> str:
        return "unknown"

    def on_missing_parent(self, segment: str, *, unknown: bool) -> SiteStatus:
        return self._unresolved("missing parent") if self.returns_unresolved else "not_present"

    def on_no_argument(self, call: cst.Call, edits: NodeEdits) -> SiteStatus:
        edits.nodes[id(call)] = cst.parse_expression("added()")
        return self._unresolved("no argument")


class _ZeroKeyReturns(_ZeroKey):
    returns_unresolved = True


def _zero_key(
    source: str,
    *,
    follow: bool = True,
    segments: tuple[str, ...] = ("limit",),
    line: int = 2,
    analysis_type: type[_ZeroKey] = _ZeroKey,
) -> tuple[str, SiteStatus]:
    wrapper = MetadataWrapper(cst.parse_module(dedent(source)))
    analysis = analysis_type(wrapper, kwargs=("params",), segments=list(segments))
    analysis.follow_conditionals = follow
    edits = NodeEdits()
    result = analysis.site(line, 1, edits)
    return wrapper.module.visit(ApplyEdits(edits)).code, result.status


def test_follow_conditionals_edits_both_branches() -> None:
    both = """\
        params = {"limit": 5} if c else {"limit": 7}
        requests.get(URL, params=params)
        """
    out, status = _zero_key(both)
    assert status == "applied"
    assert out == dedent(
        """\
        params = {"limit": 0} if c else {"limit": 0}
        requests.get(URL, params=params)
        """
    )

    one = """\
        params = {"limit": 5} if c else {}
        requests.get(URL, params=params)
        """
    out, status = _zero_key(one)
    assert status == "applied"
    assert out.startswith('params = {"limit": 0} if c else {}')

    neither = """\
        params = {"a": 1} if c else {}
        requests.get(URL, params=params)
        """
    assert _zero_key(neither) == (dedent(neither), "not_present")

    # The worst status wins: an unresolved branch leaves the other branch unedited.
    spread = """\
        params = {"limit": 5} if c else {**base}
        requests.get(URL, params=params)
        """
    assert _zero_key(spread) == (dedent(spread), "unresolved")

    # Off by default (as for rename_field): a conditional is not a mapping.
    assert _zero_key(both, follow=False) == (dedent(both), "unresolved")


def test_follow_conditionals_under_a_parent_or_passed_directly() -> None:
    nested = """\
        params = {"page": {"limit": 5} if c else {"limit": 7}}
        requests.get(URL, params=params)
        """
    out, status = _zero_key(nested, segments=("page", "limit"))
    assert status == "applied"
    assert out.startswith('params = {"page": {"limit": 0} if c else {"limit": 0}}')

    direct = """\
        requests.get(URL, params={"limit": 5} if c else {"limit": 7})
        """
    out, status = _zero_key(direct, line=1)
    assert status == "applied"
    assert out == 'requests.get(URL, params={"limit": 0} if c else {"limit": 0})\n'

    # A branch that is not a mapping makes the conditional not a mapping.
    not_mapping = """\
        params = {"limit": 5} if c else None
        requests.get(URL, params=params)
        """
    assert _zero_key(not_mapping) == (dedent(not_mapping), "unresolved")


def test_a_returned_unresolved_discards_the_sites_edits() -> None:
    spread = """\
        params = {"limit": 5} if c else {**base}
        requests.get(URL, params=params)
        """
    assert _zero_key(spread, analysis_type=_ZeroKeyReturns) == (dedent(spread), "unresolved")

    missing = """\
        params = {"page": {"limit": 5}} if c else {}
        requests.get(URL, params=params)
        """
    assert _zero_key(missing, segments=("page", "limit"), analysis_type=_ZeroKeyReturns) == (
        dedent(missing),
        "unresolved",
    )

    no_argument = """\
        requests.get(URL)
        """
    for analysis_type in (_ZeroKey, _ZeroKeyReturns):
        assert _zero_key(no_argument, line=1, analysis_type=analysis_type) == (
            dedent(no_argument),
            "unresolved",
        )


# The parent of a nested pointer ------------------------------------------------------


@pytest.mark.parametrize(
    "store",
    [
        'body["card"]["source"] = t',
        'body["card"] = {"source": t}',
        'body["card"].update(source=t)',
        'del body["card"]',
    ],
)
def test_nested_pointer_store_through_the_parent_is_unresolved(store: str) -> None:
    # The walk cannot see a key set through `body["card"]`: renaming the literal would
    # still send the old key.
    source = f"""\
        body = {{"card": {{"source": s}}}}
        {store}
        requests.post(URL, json=body)
        """
    out, statuses = _rename(
        source, [(3, 1)], from_pointer="/card/source", to_pointer="/card/payment_method"
    )

    assert (out, statuses) == (dedent(source), ["unresolved"])


def test_nested_pointer_ignores_stores_of_other_top_level_keys() -> None:
    out, statuses = _rename(
        """\
        body = {"card": {"source": s}}
        body["amount"] = 1
        requests.post(URL, json=body)
        """,
        [(3, 1)],
        from_pointer="/card/source",
        to_pointer="/card/payment_method",
    )

    assert 'body = {"card": {"payment_method": s}}' in out
    assert statuses == ["applied"]


@pytest.mark.parametrize("to_key", ["class", "None", "match"])
def test_dict_call_keyword_must_stay_valid_python(to_key: str) -> None:
    source = "requests.post(URL, json=dict(source=s))\n"
    out, edits = rename_field_in_source(
        source,
        sites=[(1, 1)],
        location="request.body",
        from_pointer="/source",
        to_pointer=f"/{to_key}",
    )

    if to_key == "match":  # a soft keyword is a valid keyword argument
        assert out == "requests.post(URL, json=dict(match=s))\n"
        assert edits[0].status == "applied"
    else:
        assert (out, edits[0].status) == (source, "unresolved")
        cst.parse_module(out)


@pytest.mark.parametrize(
    "source",
    [
        'requests.get("https://x/v1/charges?source=x", params={"source": s})\n',
        'u = "https://x/v1/charges?source=x"\nrequests.get(u, params={"source": s})\n',
    ],
)
def test_query_rename_with_a_url_query_string_is_unresolved(source: str) -> None:
    # The URL may send the old key too; renaming params= alone would leave it.
    line = source.count("\n")
    out, statuses = _rename(source, [(line, 1)], location="request.query")

    assert (out, statuses) == (source, ["unresolved"])


@pytest.mark.parametrize(
    "source",
    [
        # Bound in an enclosing function, called from a lambda or a nested function.
        'def f():\n    u = "https://x?source=old"\n'
        '    return run(lambda: requests.get(u, params={"source": s}))\n',
        'def outer():\n    u = "https://x?source=old"\n'
        '    def inner():\n        return requests.get(u, params={"source": s})\n',
        # Tuple unpacking, a for target, a global set elsewhere, and a second hop.
        'u, v = "https://x?source=old", 1\nrequests.get(u, params={"source": s})\n',
        'for u in ["https://x?source=old"]:\n    requests.get(u, params={"source": s})\n',
        'def setup():\n    global U\n    U = "https://x?source=old"\n'
        'requests.get(U, params={"source": s})\n',
        'Q = "?source=old"\nU = BASE + Q\nrequests.get(U, params={"source": s})\n',
    ],
)
def test_query_rename_sees_a_query_string_through_any_visible_binding(source: str) -> None:
    lines = source.splitlines()
    line = next(n for n, text in enumerate(lines, 1) if "requests.get" in text)
    column = lines[line - 1].index("requests") + 1
    out, statuses = _rename(source, [(line, column)], location="request.query")

    assert (out, statuses) == (source, ["unresolved"])


@pytest.mark.parametrize("to_key", ["__debug__", "ﬁeld"])
def test_dict_call_keyword_refuses_names_python_rejects_or_rewrites(to_key: str) -> None:
    # `dict(__debug__=s)` is a SyntaxError; `dict(ﬁeld=s)` sends the NFKC form `field`.
    source = "requests.post(URL, json=dict(source=s))\n"
    out, edits = rename_field_in_source(
        source,
        sites=[(1, 1)],
        location="request.body",
        from_pointer="/source",
        to_pointer=f"/{to_key}",
    )

    assert (out, edits[0].status) == (source, "unresolved")


@pytest.mark.parametrize(
    "source",
    [
        'requests.post(URL, {"source": s})\n',
        "requests.post(URL, *args)\n",
        'session.request("POST", URL, {"source": s})\n',
    ],
)
def test_rename_with_a_payload_it_cannot_see_is_unresolved(source: str) -> None:
    out, statuses = _rename(source, [(1, 1)], location="request.query")

    assert (out, statuses) == (source, ["unresolved"])


def test_query_guard_scales_with_file_size() -> None:
    # The URL guard must index bindings once per file, not rescan it for each name:
    # 200 query sites took over a minute when it did.
    import time

    body = "".join(
        f'def f{i}(c):\n    u{i} = f"{{BASE}}/v1/charges/{{c}}"\n'
        f'    return requests.get(u{i}, params={{"source": c}})\n'
        for i in range(200)
    )
    sites = [(3 * i + 3, 12) for i in range(200)]
    started = time.perf_counter()
    _, statuses = _rename(body, sites, location="request.query")
    elapsed = time.perf_counter() - started

    assert statuses == ["applied"] * 200
    assert elapsed < 10, f"{elapsed:.1f}s for 200 query sites"
