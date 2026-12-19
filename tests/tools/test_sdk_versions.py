"""`tools/sdk_versions.py`: the locked SDK release, and the API version it sends."""

from __future__ import annotations

import time
from pathlib import Path

import pytest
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


@pytest.mark.parametrize("text", ["not toml [[", "package = 3\n", 'package = ["stripe"]\n', ""])
def test_a_broken_lock_has_no_version(tmp_path: Path, text: str) -> None:
    assert _locked(tmp_path, "uv.lock", text) == []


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
