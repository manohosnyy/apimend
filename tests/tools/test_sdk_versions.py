"""`tools/sdk_versions.py`: the locked SDK release, and the API version it sends."""

from __future__ import annotations

import time
from pathlib import Path

import pytest
import structlog
from pydantic import ValidationError

from apimend.tools.sdk_versions import LockedVersion, SdkPin, SdkPins, locked_versions

SDK = SdkPins(
    provider="stripe",
    package="stripe",
    through="14.4.2",
    pins=(
        SdkPin(since="6.0.0", api_version="2023-08-16"),
        SdkPin(since="14.0.0", api_version="2025-11-17.clover"),
        SdkPin(since="14.4.0", api_version="2026-02-25.clover"),
    ),
)
UV = """\
version = 1

[[package]]
name = "certifi"
version = "2026.1.4"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "stripe"
version = "14.4.1"
source = { registry = "https://pypi.org/simple" }
dependencies = [
    { name = "requests" },
]

[[package]]
name = "shop"
version = "0.1.0"
source = { virtual = "." }
dependencies = [
    { name = "stripe" },
]
"""
POETRY = """\
[[package]]
name = "stripe"
version = "12.5.1"
description = "Python bindings for the Stripe API"
optional = false

[metadata]
lock-version = "2.1"
"""
PIPFILE = """\
{
    "_meta": {"sources": [{"name": "pypi", "url": "https://pypi.org/simple"}]},
    "default": {
        "requests": {
            "version": "==2.32.0"
        },
        "stripe": {
            "hashes": ["sha256:aa"],
            "index": "pypi",
            "version": "==12.5.0"
        }
    },
    "develop": {}
}
"""
PROJECT = """\
[project]
name = "shop"
dependencies = [
    "requests>=2",
    "stripe==12.5.0",
]
"""


def _locked(tmp_path: Path, name: str, text: str) -> list[tuple[str, str, int]]:
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return [(v.version, v.file, v.line) for v in locked_versions(tmp_path, "stripe")]


@pytest.mark.parametrize(
    ("version", "sent"),
    [
        ("6.0.0", "2023-08-16"),
        ("13.2.1", "2023-08-16"),  # a release that kept the version of the one before
        ("14.3", "2025-11-17.clover"),
        ("14.4.0", "2026-02-25.clover"),
        ("14.4.2", "2026-02-25.clover"),
    ],
)
def test_a_release_sends_the_version_of_the_last_row_up_to_it(version: str, sent: str) -> None:
    assert SDK.api_version(version) == (sent, None)


@pytest.mark.parametrize(
    ("version", "reason"),
    [
        ("5.5.0", "sends no version of its own"),
        ("14.4.3", "newer than 14.4.2"),
        ("14.4.0b1", "pre-release"),
        ("14.4.0.post1", "pre-release"),
    ],
)
def test_a_version_that_is_not_known_says_why(version: str, reason: str) -> None:
    sent, why = SDK.api_version(version)

    assert sent is None
    assert why is not None
    assert reason in why


@pytest.mark.parametrize(
    ("since", "through"),
    [
        (["7.0.0", "6.0.0"], "8.0.0"),
        (["6.0.0", "6.0.0"], "8.0.0"),
        (["6.0.0"], "5.0.0"),
        (["6.0.0b1"], "8.0.0"),
        ([], "8.0.0"),
    ],
)
def test_a_table_out_of_order_is_refused(since: list[str], through: str) -> None:
    pins = tuple(SdkPin(since=s, api_version="2026-01-01") for s in since)
    with pytest.raises(ValidationError):
        SdkPins(provider="stripe", package="stripe", through=through, pins=pins)


def test_uv_lock(tmp_path: Path) -> None:
    assert _locked(tmp_path, "uv.lock", UV) == [("14.4.1", "uv.lock", 9)]


def test_poetry_lock_in_a_subdirectory(tmp_path: Path) -> None:
    assert _locked(tmp_path, "api/poetry.lock", POETRY) == [("12.5.1", "api/poetry.lock", 2)]


@pytest.mark.parametrize(
    "source",
    [
        'source = { git = "https://github.com/acme/stripe-python" }',
        'source = { editable = "vendor/stripe" }',
        'source = { url = "https://example.com/stripe.whl" }',
    ],
)
def test_a_fork_is_not_the_published_release(tmp_path: Path, source: str) -> None:
    lock = f'[[package]]\nname = "stripe"\nversion = "14.4.1"\n{source}\n'
    assert _locked(tmp_path, "uv.lock", lock) == []


def test_poetry_sources(tmp_path: Path) -> None:
    source = '\n[package.source]\ntype = "{}"\nurl = "https://example.com"\n'
    entry = '[[package]]\nname = "stripe"\nversion = "14.4.1"\n'
    assert _locked(tmp_path, "poetry.lock", entry + source.format("git")) == []
    assert len(_locked(tmp_path, "poetry.lock", entry + source.format("legacy"))) == 1


def test_every_fork_of_a_uv_resolution_is_listed(tmp_path: Path) -> None:
    second = UV.replace("14.4.1", "12.5.0").split("\n", 2)[2]
    assert [v for v, _, _ in _locked(tmp_path, "uv.lock", UV + "\n" + second)] == [
        "14.4.1",
        "12.5.0",
    ]


@pytest.mark.parametrize(
    ("line", "version"),
    [
        ("stripe==14.4.1", "14.4.1"),
        ("Stripe == 14.4.1  # payments", "14.4.1"),
        ("stripe[async]==14.4.1 ; python_version >= '3.9'", "14.4.1"),
        ("stripe==14.4.1 \\", "14.4.1"),
        ("stripe==14.4.1 --hash=sha256:aa", "14.4.1"),
        ("stripe===14.4.1", "14.4.1"),
        ("stripe>=14.4.1", None),
        ("stripe~=14.4", None),
        ("stripe==14.*", None),
        ("stripe==14.4.1,<15", None),
        ("stripe", None),
        ("# stripe==14.4.1", None),
        ("dj-stripe==2.9.0", None),
        ("stripe-mock==1.0.0", None),
    ],
)
def test_requirements_lines(tmp_path: Path, line: str, version: str | None) -> None:
    found = _locked(tmp_path, "requirements-prod.txt", f"requests==2.32.0\n{line}\n")

    assert found == ([(version, "requirements-prod.txt", 2)] if version else [])


def test_other_files_and_skipped_directories_are_not_read(tmp_path: Path) -> None:
    for name in ("notes.txt", ".venv/uv.lock", "node_modules/x/uv.lock", "build/uv.lock"):
        assert _locked(tmp_path, name, UV if name.endswith("lock") else "stripe==14.4.1\n") == []


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("uv.lock", "not toml [["),
        ("uv.lock", "package = 3\n"),
        ("uv.lock", 'package = ["stripe"]\n'),
        ("uv.lock", ""),
        ("uv.lock", "a = " + "[" * 100_000),
        ("uv.lock", "a = " + "9" * 5000),
        ("Pipfile.lock", "not json"),
        ("Pipfile.lock", '["stripe"]'),
        ("Pipfile.lock", '{"default": ["stripe"]}'),
        ("Pipfile.lock", '{"default": {"stripe": "==12.5.0"}}'),
        ("Pipfile.lock", '{"default": {"stripe": {"version": 12}}}'),
        ("Pipfile.lock", "[" * 100_000),
        ("Pipfile.lock", '{"a": ' + "9" * 5000 + "}"),
        ("pyproject.toml", "not toml [["),
        ("pyproject.toml", "project = 3\ndependency-groups = 3\n"),
        ("pyproject.toml", '[project]\ndependencies = "stripe==12.5.0"\n'),
        ("pyproject.toml", '[project]\noptional-dependencies = ["stripe==12.5.0"]\n'),
        ("pyproject.toml", '[dependency-groups]\ndev = "stripe==12.5.0"\n'),
        ("pyproject.toml", PROJECT + "[tool]\nuv = 3\n[x]\na = " + "[" * 100_000),
        ("pyproject.toml", PROJECT + "[x]\na = " + "9" * 5000),
    ],
)
def test_a_broken_file_has_no_version(tmp_path: Path, name: str, text: str) -> None:
    """Neither does it stop the run: each parser raises its own errors."""
    assert _locked(tmp_path, name, text) == []


@pytest.mark.parametrize(
    ("name", "reason"),
    [
        ("uv.lock", "TOMLDecodeError"),
        ("pyproject.toml", "TOMLDecodeError"),
        ("Pipfile.lock", "JSONDecodeError"),
    ],
)
def test_a_file_that_cannot_be_parsed_is_logged(tmp_path: Path, name: str, reason: str) -> None:
    """Such as one with a merge conflict in it: its pin is missing for a reason."""
    with structlog.testing.capture_logs() as logs:
        assert _locked(tmp_path, name, "<<<<<<< HEAD\n") == []

    assert [(e["event"], e["file"], e["reason"]) for e in logs] == [
        ("sdk_versions.skipped_file", name, reason)
    ]


LONG = ".".join("a" * 2_000)


@pytest.mark.parametrize("name", ["uv.lock", "pyproject.toml"])
@pytest.mark.parametrize(
    "slow",
    [
        f"[{LONG}]\n" + "".join(f"b{i} = 1\n" for i in range(20_000)),
        "[x]\n" + ".".join("a" * 20_000) + " = 1\n",
        # A line end inside a quoted part is no line end.
        "[x]\n" + ".".join(['"\u2028"', *("a" * 50)] * 400) + " = 1\n",
    ],
    ids=["header", "key", "quoted"],
)
def test_a_file_that_is_slow_to_parse_is_skipped(tmp_path: Path, name: str, slow: str) -> None:
    start = time.perf_counter()

    with structlog.testing.capture_logs() as logs:
        assert _locked(tmp_path, name, (UV if name == "uv.lock" else PROJECT) + slow) == []
    assert [(e["file"], e["reason"]) for e in logs] == [(name, "too_slow_to_parse")]
    assert time.perf_counter() - start < 1


def test_a_long_line_in_a_large_lock_is_read(tmp_path: Path) -> None:
    others = "".join(
        f'\n[[package]]\nname = "p{i}"\nversion = "1.2.{i}"\n'
        f'wheels = [{{ url = "https://files.example.com/p{i}-1.2.{i}-py3-none-any.whl" }}]\n'
        for i in range(2_000)
    )
    many = ", ".join(f"'python_version == \"3.{i}\"'" for i in range(300))

    found = _locked(tmp_path, "uv.lock", f"{UV}{others}\n[tool]\nmarkers = [{many}]\n")

    assert found == [("14.4.1", "uv.lock", 9)]


def test_pipfile_lock(tmp_path: Path) -> None:
    assert _locked(tmp_path, "Pipfile.lock", PIPFILE) == [("12.5.0", "Pipfile.lock", 7)]


def test_pipfile_lock_in_both_sections(tmp_path: Path) -> None:
    second = (
        '"develop": {\n        "stripe": {\n            "version": "==14.4.1"\n        }\n    }'
    )
    text = PIPFILE.replace('"develop": {}', second)

    assert _locked(tmp_path, "Pipfile.lock", text) == [
        ("12.5.0", "Pipfile.lock", 7),
        ("14.4.1", "Pipfile.lock", 14),
    ]


def test_pipfile_lock_on_one_line(tmp_path: Path) -> None:
    text = '{"default": {"stripe": {"version": "==12.5.0"}}}'
    assert _locked(tmp_path, "Pipfile.lock", text) == [("12.5.0", "Pipfile.lock", 1)]


@pytest.mark.parametrize(
    "entry",
    [
        '{"version": ">=12.5.0"}',
        '{"version": "==12.*"}',
        '{"version": "*"}',
        '{"version": "==12.5.0", "git": "https://github.com/acme/stripe-python"}',
        '{"version": "==12.5.0", "path": "./vendor/stripe"}',
        '{"version": "==12.5.0", "file": "https://example.com/stripe.whl"}',
    ],
)
def test_pipfile_lock_entries_that_name_no_published_release(tmp_path: Path, entry: str) -> None:
    text = f'{{"default": {{"stripe": {entry}}}}}'
    assert _locked(tmp_path, "Pipfile.lock", text) == []


def test_pyproject_dependencies(tmp_path: Path) -> None:
    assert _locked(tmp_path, "pyproject.toml", PROJECT) == [("12.5.0", "pyproject.toml", 5)]


@pytest.mark.parametrize(
    ("text", "line"),
    [
        ("[project.optional-dependencies]\npay = ['stripe[async] == 12.5.0 ; extra']\n", 2),
        ('[dependency-groups]\nall = [{include-group = "pay"}]\npay = ["stripe==12.5.0"]\n', 3),
    ],
)
def test_pyproject_extras_and_groups(tmp_path: Path, text: str, line: int) -> None:
    assert _locked(tmp_path, "pyproject.toml", text) == [("12.5.0", "pyproject.toml", line)]


def test_pyproject_lists_each_place(tmp_path: Path) -> None:
    text = PROJECT + '\n[dependency-groups]\ndev = [\n    "stripe==14.4.1",\n]\n'
    assert _locked(tmp_path, "pyproject.toml", text) == [
        ("12.5.0", "pyproject.toml", 5),
        ("14.4.1", "pyproject.toml", 10),
    ]


def test_pyproject_with_a_pin_that_is_no_dependency(tmp_path: Path) -> None:
    """The line can't be told from the text, so the file is enough."""
    text = PROJECT + '\n[tool.other]\nnote = "stripe==12.5.0"\n'
    assert _locked(tmp_path, "pyproject.toml", text) == [("12.5.0", "pyproject.toml", 1)]


@pytest.mark.parametrize(
    "text",
    [
        PROJECT.replace("==12.5.0", ">=12.5.0"),
        PROJECT.replace("==12.5.0", "==12.*"),
        PROJECT.replace("==12.5.0", "==12.5.0,<13"),
        PROJECT.replace("==12.5.0", " @ git+https://github.com/acme/stripe-python"),
        '[tool.poetry.dependencies]\nstripe = "==12.5.0"\n',
        '[tool.uv]\ndev-dependencies = ["stripe==12.5.0"]\n',
    ],
)
def test_pyproject_entries_that_are_not_read(tmp_path: Path, text: str) -> None:
    assert _locked(tmp_path, "pyproject.toml", text) == []


@pytest.mark.parametrize(
    ("source", "read"),
    [
        ('{ git = "https://github.com/acme/stripe-python" }', False),
        ('{ path = "../stripe" }', False),
        ('{ url = "https://example.com/stripe.whl" }', False),
        ("{ workspace = true }", False),
        ('{ index = "internal" }', True),
        ('[{ index = "internal" }, { path = "../stripe", marker = "x" }]', False),
    ],
)
def test_a_uv_source_decides_what_is_installed(tmp_path: Path, source: str, read: bool) -> None:
    """With one, uv installs the source and not the release the pin names."""
    text = f"{PROJECT}\n[tool.uv.sources]\nstripe = {source}\n"
    assert len(_locked(tmp_path, "pyproject.toml", text)) == read


GIT_SOURCE = '{ git = "https://github.com/acme/stripe-python" }'


def test_a_workspace_source_covers_the_members(tmp_path: Path) -> None:
    """uv applies the root's `[tool.uv.sources]` to every member below it."""
    root = f'[project]\nname = "root"\n\n[tool.uv.sources]\nstripe = {GIT_SOURCE}\n'
    assert _locked(tmp_path, "pyproject.toml", root) == []

    assert _locked(tmp_path, "api/pyproject.toml", PROJECT) == []


@pytest.mark.parametrize(
    ("lock", "source"),
    [
        ("uv.lock", f"source = {GIT_SOURCE}"),
        ("poetry.lock", '\n[package.source]\ntype = "git"\nurl = "https://example.com"'),
    ],
)
def test_a_lock_that_took_the_package_from_git_covers_the_pin(
    tmp_path: Path, lock: str, source: str
) -> None:
    entry = f'[[package]]\nname = "stripe"\nversion = "12.5.0"\n{source}\n'
    assert _locked(tmp_path, lock, entry) == []

    assert _locked(tmp_path, "pyproject.toml", PROJECT) == []


def test_a_source_in_another_project_does_not_count(tmp_path: Path) -> None:
    other = f"{PROJECT}\n[tool.uv.sources]\nstripe = {GIT_SOURCE}\n"
    assert _locked(tmp_path, "worker/pyproject.toml", other) == []

    assert _locked(tmp_path, "api/pyproject.toml", PROJECT) == [("12.5.0", "api/pyproject.toml", 5)]


def test_a_requirements_directory(tmp_path: Path) -> None:
    line = "stripe==12.5.0\n"
    assert _locked(tmp_path, "docs/base.txt", line) == []
    assert _locked(tmp_path, "requirements/old/base.txt", line) == []
    assert _locked(tmp_path, "requirements/base.in", line) == []
    assert _locked(tmp_path, "api/requirements/base.txt", line) == [
        ("12.5.0", "api/requirements/base.txt", 1)
    ]


def test_a_root_named_requirements_is_no_requirements_directory(tmp_path: Path) -> None:
    """What the checkout is called says nothing about the files in it."""
    assert _locked(tmp_path / "requirements", "notes.txt", "stripe==12.5.0\n") == []


@pytest.mark.parametrize("name", ["Pipfile.lock", "pyproject.toml", "requirements/base.txt"])
def test_a_file_over_the_size_cap_is_skipped(
    tmp_path: Path, name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = {"Pipfile.lock": PIPFILE, "pyproject.toml": PROJECT}.get(name, "stripe==12.5.0\n")
    assert len(_locked(tmp_path, name, text)) == 1
    monkeypatch.setattr("apimend.tools.sdk_versions.MAX_LOCK_BYTES", 10)

    with structlog.testing.capture_logs() as logs:
        assert _locked(tmp_path, name, text) == []
    assert [(e["file"], e["reason"]) for e in logs] == [(name, "too_large")]


def test_a_lock_that_is_not_utf8_is_skipped(tmp_path: Path) -> None:
    (tmp_path / "uv.lock").write_bytes(b"\xff\xfe\x00")
    (tmp_path / "requirements.txt").write_bytes(b"\xef\xbb\xbfstripe==14.4.1\r\n")

    assert locked_versions(tmp_path, "stripe") == [
        LockedVersion(version="14.4.1", file="requirements.txt", line=1)
    ]


@pytest.mark.parametrize("line", ["stripe" + " " * 200_000 + "x", "stripe[" + " " * 200_000])
def test_a_hostile_requirements_line_is_read_in_linear_time(tmp_path: Path, line: str) -> None:
    start = time.perf_counter()

    assert _locked(tmp_path, "requirements.txt", f"{line}\nstripe==14.4.1\n") == [
        ("14.4.1", "requirements.txt", 2)
    ]
    assert time.perf_counter() - start < 5  # quadratic: minutes
