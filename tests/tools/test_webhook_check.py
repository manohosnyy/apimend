"""The webhook handler harness: run handlers on fixtures and record payload reads."""

from __future__ import annotations

import ast
import asyncio
import sys
from pathlib import Path
from textwrap import dedent
from typing import Any

import pytest

from apimend.errors import ToolError
from apimend.tools.webhook_check import (
    WebhookJob,
    WebhookRun,
    handler_problems,
    module_for,
    run_webhook_handlers,
)

PY = Path(sys.executable)
OLD = "/data/object/source"
NEW = "/data/object/payment_method"
HANDLES_NEW = "def handle(event):\n    return event['data']['object']['payment_method']\n"


def _fixture() -> dict[str, Any]:
    return {
        "id": "evt_1",
        "type": "charge.succeeded",
        "data": {
            "object": {
                "id": "ch_1",
                "amount": 100,
                "payment_method": "pm_1",
                "refunds": [{"id": "re_1"}, {"id": "re_2"}],
            }
        },
    }


def _repo(tmp_path: Path, files: dict[str, str]) -> Path:
    repo = tmp_path / "consumer"
    for name, source in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(dedent(source), encoding="utf-8")
    return repo


def _run(repo: Path, jobs: list[WebhookJob], **kwargs: Any) -> list[WebhookRun]:
    return asyncio.run(run_webhook_handlers(PY, repo, jobs, **kwargs))


def _job(function: str, module: str = "shop.webhooks", id: str = "j1") -> WebhookJob:
    return WebhookJob(id=id, module=module, function=function, fixture=_fixture())


def test_records_subscript_get_contains_and_attribute_reads(tmp_path: Path) -> None:
    repo = _repo(
        tmp_path,
        {
            "shop/__init__.py": "",
            "shop/webhooks.py": """
                import json

                def handle(event):
                    assert isinstance(event, dict)
                    assert len(event) == 3 and sorted(event) == ["data", "id", "type"]
                    json.dumps(event)
                    charge = event["data"].object
                    if "payment_method" in charge:
                        charge.get("amount")
                    for refund in charge["refunds"]:
                        refund["id"]
                    charge.setdefault("currency", "usd")
                    charge.pop("id")
                """,
        },
    )

    [run] = _run(repo, [_job("handle")])

    assert run.error is None, run.error
    assert run.phase is None
    assert run.reads == [
        "/~*",  # sorted() and json.dumps() enumerate the root
        "/data",
        "/data/object",
        "/data/object/payment_method",
        "/data/object/amount",
        "/data/object/refunds",
        "/data/object/refunds/0/id",
        "/data/object/refunds/1/id",
        "/data/object/currency",
        "/data/object/id",
    ]


COPIES = {
    "comprehension": "snap = {k: obj[k] for k in obj}",
    "dict_call": "snap = dict(obj)",
    "splat": "snap = {**obj}",
    "union": "snap = obj | {}",
    "items": "snap = {k: v for k, v in obj.items()}",
    "keys": "snap = {k: obj[k] for k in obj.keys()}",
}


@pytest.mark.parametrize("copy_line", COPIES.values(), ids=list(COPIES))
def test_stale_read_on_an_enumerated_copy_is_a_problem(tmp_path: Path, copy_line: str) -> None:
    repo = _repo(
        tmp_path,
        {
            "hooks.py": f"""
                def handle(event):
                    obj = event["data"]["object"]
                    {copy_line}
                    return snap.get("source")
                """
        },
    )

    [run] = _run(repo, [_job("handle", module="hooks")])

    assert run.error is None
    assert "/data/object/~*" in run.reads
    # the items() copy never subscripts, so it may also never read NEW; either way it fails
    assert "enumerates /data/object; a stale read on a copy cannot be ruled out" in (
        handler_problems(run, old_path=OLD, new_path=NEW)
    )


def test_copies_stay_watched_and_are_not_enumerations(tmp_path: Path) -> None:
    repo = _repo(
        tmp_path,
        {
            "hooks.py": """
                import copy

                def handle(event):
                    obj = event["data"]["object"]
                    copy.deepcopy(obj).get("source")
                    copy.copy(obj).get("source")
                    obj.copy()["payment_method"]
                    data = {k: v for k, v in event["data"].items()}  # a higher level
                    data["object"].get("source")
                """
        },
    )

    [run] = _run(repo, [_job("handle", module="hooks")])

    assert run.error is None
    assert "/data/object/~*" not in run.reads
    assert handler_problems(run, old_path=OLD, new_path=NEW) == [f"still reads {OLD}"]


def test_json_dumps_of_a_watched_payload_is_not_an_enumeration(tmp_path: Path) -> None:
    repo = _repo(
        tmp_path,
        {
            "hooks.py": """
                import json

                def handle(event):
                    obj = event["data"]["object"]
                    json.dumps(event)
                    json.dumps(obj)
                    return obj["payment_method"]
                """
        },
    )

    [run] = _run(repo, [_job("handle", module="hooks")])

    assert run.reads == ["/data", "/data/object", NEW]
    assert handler_problems(run, old_path=OLD, new_path=NEW) == []


def test_reads_hold_pointers_never_payload_values(tmp_path: Path) -> None:
    repo = _repo(
        tmp_path,
        {"hooks.py": "def handle(event):\n    return event['data']['object']['payment_method']\n"},
    )

    [run] = _run(repo, [_job("handle", module="hooks")])

    assert "pm_1" not in run.model_dump_json()
    assert run.reads == ["/data", "/data/object", NEW]


def test_get_of_the_old_key_is_a_stale_read(tmp_path: Path) -> None:
    repo = _repo(
        tmp_path,
        {
            "hooks.py": """
                def handle(event, verbose=False):
                    charge = event["data"]["object"]
                    return charge.get("source") or charge.get("payment_method")
                """
        },
    )

    [run] = _run(repo, [_job("handle", module="hooks")])

    assert run.error is None
    assert OLD in run.reads
    assert handler_problems(run, old_path=OLD, new_path=NEW) == [f"still reads {OLD}"]


def test_raising_handler(tmp_path: Path) -> None:
    repo = _repo(
        tmp_path,
        {"hooks.py": "def handle(event):\n    return event['data']['object']['source']\n"},
    )

    [run] = _run(repo, [_job("handle", module="hooks")])

    assert run.error == "KeyError: 'source'"
    assert run.phase == "call"
    assert run.reads == ["/data", "/data/object", OLD]


def test_long_error_messages_are_truncated(tmp_path: Path) -> None:
    repo = _repo(tmp_path, {"hooks.py": "def handle(event):\n    raise ValueError('x' * 500)\n"})

    [run] = _run(repo, [_job("handle", module="hooks")])

    assert run.error == "ValueError: " + "x" * 200


def test_async_handler(tmp_path: Path) -> None:
    repo = _repo(
        tmp_path,
        {
            "hooks.py": """
                import asyncio

                async def handle(event):
                    await asyncio.sleep(0)
                    return event["data"]["object"]["payment_method"]

                async def broken(event):
                    await asyncio.sleep(0)
                    raise RuntimeError("async boom")
                """
        },
    )

    ok, broken = _run(
        repo, [_job("handle", module="hooks"), _job("broken", module="hooks", id="j2")]
    )

    assert ok.error is None
    assert ok.reads == ["/data", "/data/object", NEW]
    assert broken.error == "RuntimeError: async boom"
    assert broken.phase == "call"


def test_import_error_is_reported_per_job(tmp_path: Path) -> None:
    repo = _repo(
        tmp_path,
        {
            "broken.py": "import sys\nraise RuntimeError('cannot import')\n",
            "exits.py": "import sys\nsys.exit(3)\n",
            "hooks.py": HANDLES_NEW,
        },
    )
    jobs = [
        _job("handle", module="broken", id="a"),
        _job("handle", module="missing_module", id="b"),
        _job("nope", module="hooks", id="c"),
        _job("handle", module="exits", id="d"),
        _job("handle", module="hooks", id="e"),
    ]

    runs = _run(repo, jobs)

    assert [r.id for r in runs] == ["a", "b", "c", "d", "e"]
    assert runs[0].error == "RuntimeError: cannot import"
    assert str(runs[1].error).startswith("ModuleNotFoundError: ")
    assert str(runs[2].error).startswith("AttributeError: ")
    assert runs[3].error == "SystemExit: 3"
    assert all(r.phase == "import" and r.reads == [] for r in runs[:4])
    assert runs[4].error is None
    assert runs[4].reads == ["/data", "/data/object", NEW]
    assert all(handler_problems(r, old_path=OLD, new_path=NEW) == [] for r in runs)


def test_a_real_key_named_star_is_escaped_apart_from_the_marker(tmp_path: Path) -> None:
    repo = _repo(tmp_path, {"hooks.py": "def handle(event):\n    return event.get('*')\n"})

    [run] = _run(repo, [_job("handle", module="hooks")])

    assert run.reads == ["/*"]


def test_src_layout_is_importable(tmp_path: Path) -> None:
    repo = _repo(
        tmp_path,
        {
            "src/pkg/__init__.py": "",
            "src/pkg/hooks.py": "def handle(event):\n    return event['type']\n",
        },
    )

    [run] = _run(repo, [_job("handle", module="pkg.hooks")])

    assert run.error is None
    assert run.reads == ["/type"]


def test_timeout_raises_tool_error(tmp_path: Path) -> None:
    repo = _repo(tmp_path, {"hooks.py": "def handle(event):\n    while True:\n        pass\n"})

    with pytest.raises(ToolError, match="timed out after 2s"):
        _run(repo, [_job("handle", module="hooks")], timeout=2)


def test_missing_results_raise_tool_error(tmp_path: Path) -> None:
    repo = _repo(tmp_path, {"hooks.py": "import os\n\ndef handle(event):\n    os._exit(0)\n"})

    with pytest.raises(ToolError, match="results"):
        _run(repo, [_job("handle", module="hooks")])


def test_non_zero_exit_raises_tool_error(tmp_path: Path) -> None:
    repo = _repo(tmp_path, {"hooks.py": "import os\n\ndef handle(event):\n    os._exit(7)\n"})

    with pytest.raises(ToolError, match="exited with 7"):
        _run(repo, [_job("handle", module="hooks")])


def test_no_jobs_runs_nothing(tmp_path: Path) -> None:
    assert _run(tmp_path, []) == []


def test_duplicate_job_ids_are_refused(tmp_path: Path) -> None:
    with pytest.raises(ToolError, match="duplicate"):
        _run(tmp_path, [_job("a"), _job("b")])


def test_module_for() -> None:
    assert module_for("acme_shop/webhooks.py") == "acme_shop.webhooks"
    assert module_for("src/pkg/a.py") == "pkg.a"
    assert module_for("pkg/__init__.py") == "pkg"
    assert module_for("hooks.py") == "hooks"
    assert module_for("my-shop/webhooks.py") is None
    assert module_for("shop/class.py") is None
    assert module_for("shop/webhooks.txt") is None
    assert module_for("__init__.py") is None
    assert module_for("src/__init__.py") is None


def test_handler_problems() -> None:
    clean = WebhookRun(id="a", reads=["/data", "/data/object", NEW])
    stale = WebhookRun(id="b", reads=["/data", "/data/object", OLD, f"{OLD}/id"])
    raised = WebhookRun(
        id="c", reads=["/data", "/data/object", OLD], error="KeyError: 'source'", phase="call"
    )
    unimportable = WebhookRun(id="d", reads=[], error="ImportError: x", phase="import")

    assert handler_problems(clean, old_path=OLD, new_path=NEW) == []
    assert handler_problems(stale, old_path=OLD, new_path=NEW) == [
        f"still reads {OLD}",
        f"never read {NEW}",
    ]
    assert handler_problems(raised, old_path=OLD, new_path=NEW) == [
        "raised KeyError: 'source'",
        f"still reads {OLD}",
        f"never read {NEW}",
    ]
    assert handler_problems(unimportable, old_path=OLD, new_path=NEW) == []
    # a sibling key that merely shares the prefix is not the old field
    sibling = WebhookRun(id="e", reads=[f"{OLD}_type", NEW])
    assert handler_problems(sibling, old_path=OLD, new_path=NEW) == []
    # enumerating the old field's parent is a problem; the marker is never a read of NEW
    enumerated = WebhookRun(id="f", reads=["/data", "/data/object", "/data/object/~*"])
    assert handler_problems(enumerated, old_path=OLD, new_path=NEW) == [
        "enumerates /data/object; a stale read on a copy cannot be ruled out",
        f"never read {NEW}",
    ]
    # marker under the new field itself is not a read of it either
    under_new = WebhookRun(id="g", reads=[f"{NEW}/~*"])
    assert f"never read {NEW}" in handler_problems(under_new, old_path=OLD, new_path=NEW)
    # enumerating the root or another level is fine
    elsewhere = WebhookRun(id="h", reads=["/~*", "/data/~*", NEW])
    assert handler_problems(elsewhere, old_path=OLD, new_path=NEW) == []
    # a real key named "*" reads as "/*": it neither fakes nor hides the marker
    star_key = WebhookRun(id="i", reads=["/data/object/*", NEW])
    assert handler_problems(star_key, old_path=OLD, new_path=NEW) == []
    top_level = WebhookRun(id="j", reads=["/~*", "/payment_method"])
    assert handler_problems(top_level, old_path="/source", new_path="/payment_method") == [
        "enumerates the payload root; a stale read on a copy cannot be ruled out"
    ]


def test_harness_is_stdlib_only_and_python_3_9_syntax() -> None:
    import apimend.tools as tools_pkg

    source = (Path(tools_pkg.__file__).parent / "_webhook_harness.py").read_text()
    tree = ast.parse(source, feature_version=(3, 9))
    imported = {
        alias.name.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    } | {
        (node.module or "").split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
    }
    assert imported <= {
        "__future__",
        "asyncio",
        "collections",
        "copy",
        "importlib",
        "inspect",
        "json",
        "os",
        "sys",
        "typing",
    }
    assert imported - {"__future__"} <= sys.stdlib_module_names
