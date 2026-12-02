"""The injected recorder sees requests made under `responses` / `respx` mocks."""

from __future__ import annotations

import ast
import asyncio
import json
import stat
import sys
from pathlib import Path
from textwrap import dedent

from apimend.tools.checks import run_tests
from apimend.tools.contract_check import (
    LOG_ENV,
    RECORDER_MODULE,
    install_recorder,
    record_test_run,
)

PY = Path(sys.executable)
API = "https://api.acmepay.example"

CONSUMER_TESTS = dedent(
    f'''
    import asyncio

    import httpx
    import requests
    import responses
    import respx

    API = "{API}"


    @responses.activate
    def test_requests_under_responses():
        responses.post(f"{{API}}/v1/charges", json={{}})
        requests.post(
            f"{{API}}/v1/charges?api_key=abc&limit=5",
            json={{"amount": 1}},
            headers={{"Authorization": "token secret123", "X-Api-Key": "k123"}},
        )


    @respx.mock
    def test_httpx_client_under_respx():
        respx.post(f"{{API}}/v1/charges").respond(json={{}})
        with httpx.Client() as client:
            client.post(f"{{API}}/v1/charges", json={{"amount": 2}})


    @respx.mock
    def test_httpx_async_client_under_respx():
        respx.post(f"{{API}}/v1/charges").respond(json={{}})

        async def go():
            async with httpx.AsyncClient() as client:
                await client.post(f"{{API}}/v1/charges", json={{"amount": 3}})

        asyncio.run(go())


    @respx.mock
    def test_httpx_module_api_under_respx():
        respx.get(f"{{API}}/v1/charges/ch_1").respond(json={{}})
        httpx.get(f"{{API}}/v1/charges/ch_1")
    '''
)


def _project(tmp_path: Path) -> Path:
    repo = tmp_path / "consumer"
    repo.mkdir()
    (repo / "test_calls.py").write_text(CONSUMER_TESTS, encoding="utf-8")
    return repo


def test_records_requests_made_under_responses_and_respx_mocks(tmp_path: Path) -> None:
    result, recordings, errors = asyncio.run(record_test_run(PY, _project(tmp_path)))

    assert result.status == "passed", result.details
    assert errors == 0
    assert [(r.client, r.method) for r in recordings] == [
        ("requests", "POST"),
        ("httpx", "POST"),
        ("httpx", "POST"),
        ("httpx", "GET"),
    ]
    bodies = [json.loads(r.body) if r.body else None for r in recordings]
    assert bodies == [{"amount": 1}, {"amount": 2}, {"amount": 3}, None]
    assert all(r.body_captured for r in recordings)


def test_redacts_credentials_but_keeps_the_scheme(tmp_path: Path) -> None:
    _result, recordings, _errors = asyncio.run(record_test_run(PY, _project(tmp_path)))

    first = recordings[0]
    headers = {k.lower(): v for k, v in first.headers.items()}
    assert headers["authorization"] == "token <redacted>"
    assert headers["x-api-key"] == "<redacted>"
    assert first.url == f"{API}/v1/charges?api_key=%3Credacted%3E&limit=5"


def test_raw_log_never_holds_credentials(tmp_path: Path) -> None:
    repo = _project(tmp_path)
    plugin_dir = install_recorder(tmp_path / "plugin")
    log = tmp_path / "requests.jsonl"

    result = asyncio.run(
        run_tests(
            PY,
            repo,
            extra_pythonpath=[plugin_dir],
            extra_args=["-p", RECORDER_MODULE],
            env={LOG_ENV: str(log)},
        )
    )

    assert result.status == "passed", result.details
    raw = log.read_text(encoding="utf-8")
    assert "secret123" not in raw
    assert "k123" not in raw
    assert "api_key=abc" not in raw
    assert stat.S_IMODE(log.stat().st_mode) == 0o600


def test_plugin_is_inert_without_log_env(tmp_path: Path) -> None:
    repo = _project(tmp_path)
    plugin_dir = install_recorder(tmp_path / "plugin")

    result = asyncio.run(
        run_tests(PY, repo, extra_pythonpath=[plugin_dir], extra_args=["-p", RECORDER_MODULE])
    )

    assert result.status == "passed", result.details
    assert list(tmp_path.rglob("*.jsonl")) == []


def test_recorder_source_has_no_third_party_imports() -> None:
    import apimend.tools as tools_pkg

    source = (Path(tools_pkg.__file__).parent / "_contract_recorder.py").read_text()
    tree = ast.parse(source)
    top_level = {
        alias.name.split(".")[0]
        for node in tree.body
        if isinstance(node, ast.Import)
        for alias in node.names
    } | {
        (node.module or "").split(".")[0] for node in tree.body if isinstance(node, ast.ImportFrom)
    }

    assert top_level <= {
        "__future__",
        "inspect",
        "base64",
        "collections",
        "contextlib",
        "functools",
        "json",
        "os",
        "re",
        "typing",
        "urllib",
    }
    every_import = {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    } | {node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    assert not any(name.startswith("apimend") for name in every_import)


def test_records_the_repo_frames_each_request_came_from(tmp_path: Path) -> None:
    result, recordings, _ = asyncio.run(record_test_run(PY, _project(tmp_path)))

    assert result.status == "passed", result.details
    sync_post, _, async_post, _ = recordings
    # requests.post( spans lines 15-19; the awaited client.post is on line 35.
    assert any(f == "test_calls.py" and 15 <= line <= 19 for f, line in sync_post.frames)
    assert ("test_calls.py", 35) in async_post.frames
    assert all(not Path(f).is_absolute() for r in recordings for f, _ in r.frames)


def test_frames_from_code_outside_the_repo_are_not_recorded(tmp_path: Path) -> None:
    elsewhere = tmp_path / "original_checkout"
    elsewhere.mkdir()
    (elsewhere / "shop.py").write_text(
        "import requests\n\ndef pay():\n    requests.post('https://x.example/p', json={})\n",
        encoding="utf-8",
    )
    repo = tmp_path / "consumer"
    repo.mkdir()
    (repo / "test_pay.py").write_text(
        "import responses\nimport shop\n\n@responses.activate\ndef test_pay():\n"
        "    responses.post('https://x.example/p', json={})\n    shop.pay()\n",
        encoding="utf-8",
    )
    log = tmp_path / "log.jsonl"
    result = asyncio.run(
        run_tests(
            PY,
            repo,
            extra_pythonpath=[install_recorder(tmp_path / "plugin")],
            extra_args=["-p", RECORDER_MODULE],
            env={
                LOG_ENV: str(log),
                "APIMEND_CONTRACT_ROOT": str(repo),
                "PYTHONPATH": str(elsewhere),
            },
        )
    )

    assert result.status == "passed", result.details
    [entry] = [json.loads(line) for line in log.read_text().splitlines()]
    assert [f for f, _ in entry["frames"]] == ["test_pay.py"]


def test_record_test_run_passes_extra_env_to_the_tests(tmp_path: Path) -> None:
    repo = tmp_path / "consumer"
    repo.mkdir()
    (repo / "test_env.py").write_text(
        "import os\ndef test_e():\n    assert os.environ['DJANGO_SETTINGS_MODULE'] == 'shop.s'\n",
        encoding="utf-8",
    )

    result, _, _ = asyncio.run(record_test_run(PY, repo, env={"DJANGO_SETTINGS_MODULE": "shop.s"}))

    assert result.status == "passed", result.details
