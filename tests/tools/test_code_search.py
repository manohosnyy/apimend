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


OPENAI_SDK = ["openai.responses.create", "openai.evals.runs.create"]


def _openai_lines(source: str) -> list[tuple[int, int, str]]:
    calls = find_sdk_calls_in_source(dedent(source), "app.py", OPENAI_SDK)
    return [(c.line, c.column, c.symbol) for c in calls]


@pytest.mark.parametrize(
    "source",
    [
        # a module client used in a function, sync and async
        """\
        from openai import OpenAI
        client = OpenAI()
        def ask():
            return client.responses.create(input="hi")
        """,
        """\
        import openai
        client = openai.AsyncOpenAI(api_key=KEY, timeout=5)
        async def ask():
            return client.responses.create(input="hi")
        """,
        # local, annotated, aliased
        """\
        from openai import OpenAI as Client
        def ask():
            client: Client = Client()
            return client.responses.create(input="hi")
        """,
        # a context manager
        """\
        from openai import AsyncOpenAI
        async def ask():
            async with AsyncOpenAI() as client:
                return client.responses.create(input="hi")
        """,
        # every binding is a client
        """\
        from openai import OpenAI
        client = OpenAI() if False else None
        def ask(client=None):
            client = None
        def go():
            if KEY: c = OpenAI(api_key=KEY)
            else: c = OpenAI()
            return c.responses.create(input="hi")
        """,
        # on self, with and without a bare annotation
        """\
        from openai import OpenAI
        class Bot:
            client: OpenAI
            def __init__(self):
                self.client = OpenAI()
            def ask(self):
                return self.client.responses.create(input="hi")
        """,
        """\
        from openai import OpenAI
        class Bot:
            client = OpenAI()
            def ask(self):
                return self.client.responses.create(input="hi")
        """,
        # OpenAI's own hosts
        """\
        from openai import OpenAI
        client = OpenAI(base_url="https://eu.api.openai.com/v1")
        def ask():
            return client.responses.create(input="hi")
        """,
    ],
)
def test_find_sdk_calls_on_a_client_object(source: str) -> None:
    lines = dedent(source).splitlines()
    (line,) = [i for i, text in enumerate(lines, 1) if ".responses.create(" in text]
    column = lines[line - 1].index("return ") + len("return ") + 1

    assert _openai_lines(source) == [(line, column, "openai.responses.create")]


@pytest.mark.parametrize(
    "source",
    [
        # a parameter hides the module's client; its type proves no host
        """\
        from openai import OpenAI
        client = OpenAI()
        def ask(client):
            return client.responses.create(input="hi")
        """,
        """\
        from openai import OpenAI
        def ask(client: OpenAI):
            return client.responses.create(input="hi")
        """,
        # bound to something else too
        """\
        from openai import OpenAI
        client = OpenAI()
        client = wrap(client)
        client.responses.create(input="hi")
        """,
        """\
        from openai import OpenAI
        client = OpenAI()
        def reset():
            global client
            client = Fake()
        client.responses.create(input="hi")
        """,
        # another provider behind the same SDK, or possibly one
        """\
        from openai import OpenAI
        client = OpenAI(base_url="https://api.groq.com/openai/v1")
        client.responses.create(input="hi")
        """,
        """\
        from openai import OpenAI
        client = OpenAI(base_url="https://openai.com.evil.example/v1")
        client.responses.create(input="hi")
        """,
        """\
        from openai import OpenAI
        client = OpenAI(base_url=URL)
        client.responses.create(input="hi")
        """,
        """\
        from openai import OpenAI
        client = OpenAI(**options)
        client.responses.create(input="hi")
        """,
        """\
        from openai import OpenAI
        from openai.providers import bedrock
        client = OpenAI(provider=bedrock(region="us-west-2"))
        client.responses.create(input="hi")
        """,
        """\
        from openai import AzureOpenAI
        client = AzureOpenAI()
        client.responses.create(input="hi")
        """,
        # same names, another package
        """\
        from other import OpenAI
        import openai
        client = OpenAI()
        client.responses.create(input="hi")
        """,
        # `self.client` set to something else too, or in another class
        """\
        from openai import OpenAI
        class Bot:
            def __init__(self, client=None):
                self.client = OpenAI()
                if client: self.client = client
            def ask(self):
                return self.client.responses.create(input="hi")
        """,
        """\
        from openai import OpenAI
        class A:
            def __init__(self):
                self.client = OpenAI()
        class B:
            def ask(self):
                return self.client.responses.create(input="hi")
        """,
        """\
        from openai import OpenAI
        class Bot:
            def __init__(self):
                self._client = OpenAI()
            @property
            def client(self):
                return self._client
            def ask(self):
                return self.client.responses.create(input="hi")
        """,
        # a class attribute is not a name in its methods
        """\
        from openai import OpenAI
        class Bot:
            client = OpenAI()
            def ask(self):
                return client.responses.create(input="hi")
        """,
        # another operation
        """\
        from openai import OpenAI
        client = OpenAI()
        client.chat.completions.create(messages=[])
        """,
    ],
)
def test_find_sdk_calls_leaves_unproven_clients_alone(source: str) -> None:
    assert _openai_lines(source) == []


def test_client_calls_mix_with_module_calls_and_read_their_fields() -> None:
    source = dedent(
        """\
        import openai
        client = openai.OpenAI()
        openai.responses.create(prompt={"id": "p"})
        s = "é"; client.responses.create(model="m", input="hi"); client.evals.runs.create("e")
        """
    )
    calls = find_sdk_calls_in_source(source, "app.py", OPENAI_SDK)

    assert [(c.line, c.column, c.symbol, c.body_keys) for c in calls] == [
        (3, 1, "openai.responses.create", ("prompt",)),
        (4, 10, "openai.responses.create", ("input", "model")),
        (4, 58, "openai.evals.runs.create", ()),
    ]


def test_hostile_client_sources_do_not_crash() -> None:
    head = "from openai import OpenAI\nclient = OpenAI()\n"
    for tail in ("client" + ".a" * 5000 + "()\n", "x = " + "1+" * 20000 + "1\n", "def (\n", "\0"):
        source = head + "client.responses.create()\n" + tail
        assert len(find_sdk_calls_in_source(source, "m.py", OPENAI_SDK)) <= 1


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


# --- URLs held in variables (keyless scan) ------------------------------------------


def _template(source: str) -> str | None:
    """The URL template the resolver sees for the single call in `source`."""
    from apimend.tools.http_resolver import url_template

    [call] = _calls(source)
    return url_template(call.url_value or call.url_source or "")


def test_inline_literal_url_needs_no_resolution() -> None:
    [call] = _calls(
        """
        import requests
        def f():
            return requests.get("https://api.acmepay.example/v1/charges")
        """
    )
    assert call.url_value is None
    assert call.url_source == '"https://api.acmepay.example/v1/charges"'


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (  # a local variable bound once to an f-string
            """
            import requests
            def f(cid):
                url = f"https://api.acmepay.example/v1/charges/{cid}"
                return requests.get(url)
            """,
            "https://api.acmepay.example/v1/charges/{}",
        ),
        (  # a module constant
            """
            import requests
            CHARGES_URL = "https://api.acmepay.example/v1/charges"
            def f():
                return requests.post(CHARGES_URL, json={})
            """,
            "https://api.acmepay.example/v1/charges",
        ),
        (  # an inline f-string with a module constant for the base
            """
            import httpx
            API: str = "https://api.acmepay.example"
            def f(cid):
                return httpx.get(f"{API}/v1/charges/{cid}")
            """,
            "https://api.acmepay.example/v1/charges/{}",
        ),
        (  # a local variable whose f-string uses a module constant
            """
            import requests
            API = "https://api.acmepay.example"
            def f(cid):
                url = f"{API}/v1/charges/{cid}"
                return requests.get(url)
            """,
            "https://api.acmepay.example/v1/charges/{}",
        ),
        (  # a local variable bound to a module constant
            """
            import requests
            CHARGES_URL = "https://api.acmepay.example/v1/charges"
            def f():
                url = CHARGES_URL
                return requests.get(url)
            """,
            "https://api.acmepay.example/v1/charges",
        ),
        (  # a method: class attributes are not in a method's scope, the module's are
            """
            import requests
            API = "https://api.acmepay.example"
            class Client:
                API = "https://evil.example"
                def charges(self):
                    return requests.get(f"{API}/v1/charges")
            """,
            "https://api.acmepay.example/v1/charges",
        ),
    ],
)
def test_url_held_in_a_variable_is_resolved(source: str, expected: str) -> None:
    assert _template(source) == expected


@pytest.mark.parametrize(
    "source",
    [
        """
        import requests
        def f(flag):
            url = "https://api.acmepay.example/v1/charges"
            if flag:
                url = "https://api.acmepay.example/v1/refunds"
            return requests.get(url)
        """,
        """
        import requests
        def f(url):
            return requests.get(url)
        """,
        """
        import requests
        def f():
            url = build_url()
            return requests.get(url)
        """,
        """
        import requests
        URL = "https://api.acmepay.example/v1/charges"
        URL = "https://api.acmepay.example/v1/refunds"
        def f():
            return requests.get(URL)
        """,
        """
        import requests
        URL = "https://api.acmepay.example/v1/charges"
        def switch():
            global URL
            URL = "https://api.acmepay.example/v1/refunds"
        def f():
            return requests.get(URL)
        """,
        """
        import requests
        if DEBUG:
            URL = "https://api.acmepay.example/v1/charges"
        def f():
            return requests.get(URL)
        """,
        """
        import requests
        def outer():
            url = "https://api.acmepay.example/v1/charges"
            def inner():
                return requests.get(url)
            return inner
        """,
        """
        import requests
        from settings import URL
        def f():
            return requests.get(URL)
        """,
    ],
    ids=[
        "assigned-twice",
        "parameter",
        "not-a-string",
        "module-constant-assigned-twice",
        "rebound-through-global",
        "conditional-module-constant",
        "closure-variable",
        "imported-name",
    ],
)
def test_ambiguous_url_variable_stays_unresolved(source: str) -> None:
    [call] = _calls(source)
    assert call.url_value is None


@pytest.mark.parametrize(
    "source",
    [
        """
        import requests
        API = "https://api.acmepay.example"
        def f(API):
            return requests.get(f"{API}/v1/charges")
        """,
        """
        import requests
        API = "https://api.acmepay.example"
        def f():
            return requests.get(f"{API!r}/v1/charges")
        """,
    ],
    ids=["shadowed-by-a-parameter", "conversion"],
)
def test_fstring_constant_is_not_inlined_when_unsafe(source: str) -> None:
    assert _template(source) == "{}/v1/charges"


def test_unparseable_module_keeps_the_inline_behaviour() -> None:
    source = "import requests\nrequests.get(url)\ndef broken(:\n"
    [call] = find_http_calls_in_source(source, "m.py")
    assert call.url_value is None


def test_oversized_constant_is_not_inlined() -> None:
    from apimend.tools.http_resolver import MAX_URL_SOURCE_CHARS

    source = (
        "import requests\n"
        f'BIG = "https://api.acmepay.example/{"a" * MAX_URL_SOURCE_CHARS}"\n'
        "def f():\n"
        '    return requests.get(f"{BIG}/v1/charges")\n'
    )
    [call] = find_http_calls_in_source(source, "m.py")
    assert call.url_value is None


def test_many_calls_in_a_large_file_resolve_in_linear_time() -> None:
    import time

    body = "".join(
        f'def f{i}(cid):\n    url = f"{{API}}/v1/charges/{{cid}}"\n    return requests.get(url)\n'
        for i in range(6000)
    )
    source = 'import requests\nAPI = "https://api.acmepay.example"\n' + body
    assert len(source.encode()) < MAX_SOURCE_BYTES

    start = time.perf_counter()
    calls = find_http_calls_in_source(source, "m.py")
    elapsed = time.perf_counter() - start

    assert len(calls) == 6000
    assert all(c.url_value == "f'https://api.acmepay.example/v1/charges/{cid}'" for c in calls)
    assert elapsed < 10, elapsed
