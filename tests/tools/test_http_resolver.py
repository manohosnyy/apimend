from __future__ import annotations

from pathlib import Path

import pytest

from apimend.models import OperationRef
from apimend.tools.code_search import HttpCall
from apimend.tools.http_resolver import (
    match_path,
    resolve_call,
    strip_server,
    url_host_and_path,
    url_template,
)
from apimend.tools.openapi_spec import load_spec

SERVERS = ("https://api.acmepay.example",)
TEMPLATES = ["/v1/charges", "/v1/charges/{charge_id}", "/v1/charges/search"]


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ('"https://a.example/v1/x"', "https://a.example/v1/x"),
        ("'https://a.example/v1/x'", "https://a.example/v1/x"),
        ('f"https://a.example/v1/x/{cid}"', "https://a.example/v1/x/{}"),
        ('f"https://a.example/v1/{a!r:>4}"', "https://a.example/v1/{}"),
        ('("https://a.example" f"/v1/{x}")', "https://a.example/v1/{}"),
        ('(\n    "https://a.example"\n    "/v1/x"\n)', "https://a.example/v1/x"),
        ('BASE + "/v1"', None),
        ('"{}/v1".format(b)', None),
        ('b"https://a"', None),
        ("url", None),
        ('"unterminated', None),
    ],
)
def test_url_template(source: str, expected: str | None) -> None:
    assert url_template(source) == expected


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://API.AcmePay.example/v1/charges?limit=3#x", "/v1/charges"),
        ("https://api.acmepay.example/v1/charges?customer={}", "/v1/charges"),
        ("https://api.acmepay.example", "/"),
        ("{}/v1/charges", None),
        ("https://api.acmepay.example.evil.com/v1", None),
        ("https://other.example/v1/charges", None),
        ("http://api.acmepay.example/v1/charges", None),
    ],
)
def test_strip_server(url: str, expected: str | None) -> None:
    assert strip_server(url, SERVERS) == expected


def test_strip_server_with_a_base_path() -> None:
    assert strip_server("https://x.example/api/v2/items", ("https://x.example/api",)) == "/v2/items"
    assert strip_server("https://x.example/apiv2/items", ("https://x.example/api",)) is None


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/v1/charges", "/v1/charges"),
        ("/v1/charges/", "/v1/charges"),
        ("/v1/charges/ch_1", "/v1/charges/{charge_id}"),
        ("/v1/charges/{}", "/v1/charges/{charge_id}"),
        ("/v1/charges/search", "/v1/charges/search"),
        ("/v1/charges/ch_1/extra", None),
        ("/v1/{}", None),
        ("/v1/refunds", None),
    ],
)
def test_match_path(path: str, expected: str | None) -> None:
    assert match_path(path, TEMPLATES) == expected


def test_match_path_ambiguity_is_no_match() -> None:
    assert match_path("/v1/x/x", ["/v1/{a}/x", "/v1/x/{b}"]) is None


def _call(method: str | None, url_source: str | None) -> HttpCall:
    return HttpCall(
        file="m.py", line=1, column=1, client="requests", method=method, url_source=url_source
    )


def test_resolve_call_against_the_old_spec(fixtures_dir: Path) -> None:
    spec = load_spec(fixtures_dir / "acmepay" / "openapi-2026-05-01.json")
    url = 'f"https://api.acmepay.example/v1/charges/{charge_id}"'

    resolved = resolve_call(_call("GET", url), spec)

    assert resolved is not None
    assert resolved.operation == OperationRef(method="GET", path="/v1/charges/{charge_id}")
    assert resolved.url == "https://api.acmepay.example/v1/charges/{}"
    assert resolve_call(_call("DELETE", '"https://api.acmepay.example/v1/charges"'), spec) is None
    assert resolve_call(_call(None, url), spec) is None
    assert resolve_call(_call("GET", None), spec) is None
    assert resolve_call(_call("GET", 'f"{BASE}/v1/charges"'), spec) is None


@pytest.mark.parametrize(
    "source",
    [
        " + ".join(['"a"'] * 200_000),  # RecursionError in ast construction
        "-" * 300_000 + "1",  # parser stack overflow (MemoryError)
        "-" * 4_000 + "1",  # deep but short: must be caught, not just length-capped
    ],
)
def test_hostile_url_arguments_do_not_crash(source: str) -> None:
    assert url_template(source) is None


def test_resolve_call_uses_the_variable_value(fixtures_dir: Path) -> None:
    spec = load_spec(fixtures_dir / "acmepay" / "openapi-2026-05-01.json")
    call = HttpCall(
        file="m.py",
        line=3,
        column=12,
        client="requests",
        method="POST",
        url_source="CHARGES_URL",
        url_value="'https://api.acmepay.example/v1/charges'",
    )

    resolved = resolve_call(call, spec)

    assert resolved is not None
    assert resolved.operation == OperationRef(method="POST", path="/v1/charges")


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ('"https://API.GitHub.com:443/User?x=1#y"', ("api.github.com", "/User")),
        ('"http://me:secret@api.github.com/user"', ("api.github.com", "/user")),
        ('"https://api.github.com"', ("api.github.com", "/")),
        ('"https://api.github.com?x=1"', ("api.github.com", "/")),
        ('f"https://api.github.com/repos/{o}/{r}"', ("api.github.com", "/repos/{}/{}")),
        ('f"https://api.github.com{path}"', ("api.github.com{}", "/")),
        ('"https://api.github.com@evil.test/user"', ("evil.test", "/user")),
        ('"/user"', None),
        ('"ftp://api.github.com/user"', None),
        ('"https://[bad/user"', None),
        ('"https:///user"', None),
        ('API + "/user"', None),
    ],
)
def test_url_host_and_path(source: str, expected: tuple[str, str] | None) -> None:
    assert url_host_and_path(source) == expected
