from __future__ import annotations

from pathlib import Path
from textwrap import dedent

import pytest

from apimend.tools.code_search import (
    MAX_SOURCE_BYTES,
    HttpCall,
    find_http_calls,
    find_http_calls_in_source,
    find_sdk_calls,
    find_sdk_calls_in_source,
    locate_call,
)

SAMPLE_REPO = Path(__file__).resolve().parents[2] / "examples" / "sample-repo"


def _calls(source: str) -> list[HttpCall]:
    return find_http_calls_in_source(dedent(source), "m.py")


def _summary(calls: list[HttpCall]) -> list[tuple[str, str | None, str | None]]:
    return [(c.client, c.method, c.url_source) for c in calls]


def test_finds_module_session_and_client_calls() -> None:
    calls = _calls(
        """\
        import httpx
        import requests

        requests.post("u1")

        def f():
            with requests.Session() as s:
                s.get("u2")

        async def g():
            async with httpx.AsyncClient() as c:
                r = await c.post(url="u3")
            httpx.Client().close()
        """
    )

    assert _summary(calls) == [
        ("requests", "POST", '"u1"'),
        ("requests.Session", "GET", '"u2"'),
        ("httpx.AsyncClient", "POST", '"u3"'),
    ]
    awaited = calls[2]
    assert (awaited.file, awaited.line, awaited.column) == ("m.py", 12, 19)


def test_assignment_bindings_are_clients() -> None:
    calls = _calls(
        """\
        import requests

        def f():
            session = requests.Session()
            session.put("u", json={})
        """
    )

    assert _summary(calls) == [("requests.Session", "PUT", '"u"')]


def test_request_and_stream_take_the_method_argument() -> None:
    calls = _calls(
        """\
        import httpx
        import requests

        httpx.request("PATCH", "u1")
        requests.request(verb, "u2")
        httpx.stream(method="GET", url="u3")
        """
    )

    assert _summary(calls) == [
        ("httpx", "PATCH", '"u1"'),
        ("requests", None, '"u2"'),
        ("httpx", "GET", '"u3"'),
    ]


def test_aliases_and_from_imports() -> None:
    calls = _calls(
        """\
        import httpx as hx
        from httpx import Client

        hx.get("u1")

        def f():
            c = Client()
            c.delete("u2")
        """
    )

    assert _summary(calls) == [("httpx", "GET", '"u1"'), ("httpx.Client", "DELETE", '"u2"')]


def test_lookalikes_are_ignored() -> None:
    calls = _calls(
        """\
        import httpx
        import respx
        import responses

        requests = Fake()
        requests.post("u")
        client.post("u")
        respx.post("u")
        responses.post("u")

        def a():
            client = httpx.Client()

        def b():
            client.post("u")
        """
    )

    assert calls == []


def test_skips_virtualenvs_hidden_and_build_dirs(tmp_path: Path) -> None:
    body = 'import requests\nrequests.get("u")\n'
    for rel in [
        "app/x.py",
        ".venv/lib/requests/api.py",
        "venv/lib/m.py",
        "node_modules/a.py",
        "build/b.py",
        "dist/c.py",
        "lib/site-packages/d.py",
        "app/__pycache__/e.py",
    ]:
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
    (tmp_path / "venv" / "pyvenv.cfg").write_text("home = /usr\n", encoding="utf-8")

    calls = find_http_calls(tmp_path)

    assert [c.file for c in calls] == ["app/x.py"]


def test_undecodable_and_broken_files_do_not_crash(tmp_path: Path) -> None:
    (tmp_path / "bad.py").write_bytes(b"\xff\xfe\x00import requests\n")
    (tmp_path / "broken.py").write_text(
        "import requests\ndef f(:\nrequests.get('u')\n", encoding="utf-8"
    )
    (tmp_path / "ok.py").write_text('import requests\nrequests.get("u")\n', encoding="utf-8")

    files = {c.file for c in find_http_calls(tmp_path)}

    assert "ok.py" in files
    assert "bad.py" not in files


@pytest.mark.skipif(not SAMPLE_REPO.is_dir(), reason="sample repo missing")
def test_sample_repo_inventory() -> None:
    calls = find_http_calls(SAMPLE_REPO)

    assert {(c.file, c.line, c.client, c.method) for c in calls} == {
        ("acme_shop/billing.py", 15, "requests", "POST"),
        ("acme_shop/billing.py", 31, "requests", "GET"),
        ("acme_shop/billing.py", 45, "requests.Session", "GET"),
        ("acme_shop/checkout.py", 19, "httpx.Client", "POST"),
        ("acme_shop/checkout.py", 33, "httpx.AsyncClient", "POST"),
        ("acme_shop/refunds.py", 17, "httpx", "POST"),
    }
    assert len(calls) == 6


def test_symlinks_and_oversized_files_are_not_read(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    repo = tmp_path / "repo"
    outside.mkdir()
    repo.mkdir()
    body = 'import requests\nrequests.get("u")\n'
    (outside / "secret.py").write_text(body, encoding="utf-8")
    (repo / "ok.py").write_text(body, encoding="utf-8")
    (repo / "link.py").symlink_to(outside / "secret.py")
    (repo / "linkdir").symlink_to(outside, target_is_directory=True)
    (repo / "huge.py").write_text(body + "#" * MAX_SOURCE_BYTES, encoding="utf-8")

    assert [c.file for c in find_http_calls(repo)] == ["ok.py"]


def test_hostile_method_argument_does_not_crash() -> None:
    deep = "1+" * 200_000 + "1"
    source = f'import requests\nrequests.request(f"{{{deep}}}", "u")\n'

    [call] = find_http_calls_in_source(source, "m.py")

    assert call.method is None
    assert call.url_source == '"u"'


SDK = ["acmepay.Charge.create"]


def test_find_sdk_calls_import_styles() -> None:
    source = dedent(
        """\
        import acmepay
        import acmepay as ap
        from acmepay import Charge
        from acmepay import Charge as AcmeCharge
        from acmepay.Charge import create

        acmepay.Charge.create(amount=1, source="tok")
        ap.Charge.create(amount=1)
        Charge.create(amount=1)
        x = AcmeCharge.create(
            amount=1,
        )
        create(amount=1)
        """
    )
    calls = find_sdk_calls_in_source(source, "app.py", SDK)

    assert [(c.line, c.column, c.symbol) for c in calls] == [
        (7, 1, "acmepay.Charge.create"),
        (8, 1, "acmepay.Charge.create"),
        (9, 1, "acmepay.Charge.create"),
        (10, 5, "acmepay.Charge.create"),
        (13, 1, "acmepay.Charge.create"),
    ]
    assert {c.file for c in calls} == {"app.py"}


def test_find_sdk_calls_ignores_lookalikes() -> None:
    source = dedent(
        """\
        import acmepay
        import other

        other.Charge.create()
        acmepay.Charge.retrieve()
        acmepay.Refund.create()
        Charge.create()
        """
    )
    assert find_sdk_calls_in_source(source, "app.py", SDK) == []


def test_find_sdk_calls_walks_the_repo(tmp_path: Path) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "a.py").write_text("import acmepay\nacmepay.Charge.create()\n")
    (tmp_path / "b.py").write_text("print(1)\n")

    calls = find_sdk_calls(tmp_path, SDK)

    assert [(c.file, c.line) for c in calls] == [("pkg/a.py", 2)]
    assert find_sdk_calls(tmp_path, []) == []


LOCATE = dedent(
    """\
    # a comment
    response = client.post(
        "/v1/charges",
        json={"source": s},
    )

    data = client.post("/v1/charges").json()
    x = 1
    """
)


def test_locate_call_on_start_line() -> None:
    assert locate_call(LOCATE, 2) == (2, 12)


def test_locate_call_inside_multiline_call_normalizes_to_start() -> None:
    assert locate_call(LOCATE, 3) == (2, 12)
    assert locate_call(LOCATE, 4) == (2, 12)


def test_locate_call_none_for_comment_or_blank_line() -> None:
    assert locate_call(LOCATE, 1) is None
    assert locate_call(LOCATE, 6) is None
    assert locate_call(LOCATE, 8) is None
    assert locate_call(LOCATE, 99) is None


def test_locate_call_chained_call_column() -> None:
    assert locate_call(LOCATE, 7) == (7, 8)


def test_locate_call_in_nested_function_body_is_not_the_def() -> None:
    source = "run(lambda: 1)\ndef f():\n    pass\n"
    assert locate_call(source, 3) is None


def test_deep_attribute_chain_does_not_crash() -> None:
    """Scanned repos may be hostile: a very long `a.b.b.b…()` chain must not recurse."""
    source = "import acmepay\nacmepay" + ".Charge" * 5000 + ".create()\n"

    assert find_sdk_calls_in_source(source, "app.py", SDK) == []


def test_locate_call_nested_multiline_reports_inner_call() -> None:
    source = dedent(
        """\
        await gather(
            client.post(
                "/v1/charges",
                json=a,
            ),
            other(),
        )
        """
    )
    assert locate_call(source, 3) == (2, 5)
    assert locate_call(source, 4) == (2, 5)
    assert locate_call(source, 1) == (1, 7)
