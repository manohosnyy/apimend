"""Before/after tests for `update_auth_test_expectations` (manifest spec §6).

Only the scheme word of an expectation that pins the old scheme (and, with `to_header`,
its header key) may change: the rest of every literal, test credential included, is kept
byte-for-byte.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from textwrap import dedent

import pytest

from apimend.errors import ToolError
from apimend.tools.auth_tests import update_auth_test_expectations

ROOT = Path(__file__).resolve().parents[2]
SAMPLE_TESTS = ROOT / "examples/sample-repo/tests"


def _write(repo: Path, file: str, text: str) -> Path:
    path = repo / file
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(dedent(text).lstrip("\n"), encoding="utf-8")
    return path


def _update(repo: Path, *, to_header: str | None = None) -> list[tuple[str, int]]:
    return update_auth_test_expectations(
        repo, header="Authorization", from_scheme="token", to_scheme="Bearer", to_header=to_header
    )


def test_rewrites_a_pinned_scheme_in_a_test_assertion(tmp_path: Path) -> None:
    shutil.copytree(SAMPLE_TESTS, tmp_path / "tests", ignore=shutil.ignore_patterns("__pycache__"))
    path = tmp_path / "tests" / "test_billing.py"
    before = path.read_text(encoding="utf-8")
    line = before.splitlines().index(
        '    assert sent.headers["Authorization"] == "token test-key-not-a-secret"'
    )

    assert _update(tmp_path) == [("tests/test_billing.py", line + 1)]

    after = path.read_text(encoding="utf-8")
    assert after == before.replace(
        '== "token test-key-not-a-secret"', '== "Bearer test-key-not-a-secret"'
    )
    # conftest.py sets the test key; it is never edited.
    assert (tmp_path / "tests" / "conftest.py").read_text(encoding="utf-8") == (
        SAMPLE_TESTS / "conftest.py"
    ).read_text(encoding="utf-8")


def test_rewrites_equality_gets_f_strings_and_in_but_not_inequality(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "test_client.py",
        """
        def test_auth(sent, key):
            assert "TOKEN abcdefabcdefabcdef" != sent.headers["authorization"]
            assert sent.headers.get("Authorization") == f"token {key}"
            assert "token " in sent.headers["Authorization"]
            assert sent.headers["Acme-Version"] == "token 1"
        """,
    )

    assert _update(tmp_path) == [("test_client.py", n) for n in (3, 4)]

    # A negative assertion is left alone: rewriting it can't make a test pass.
    assert path.read_text(encoding="utf-8") == dedent(
        """\
        def test_auth(sent, key):
            assert "TOKEN abcdefabcdefabcdef" != sent.headers["authorization"]
            assert sent.headers.get("Authorization") == f"Bearer {key}"
            assert "Bearer " in sent.headers["Authorization"]
            assert sent.headers["Acme-Version"] == "token 1"
        """
    )


def test_rewrites_a_dict_expectation_and_to_header(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "pkg/client_test.py",
        """
        EXPECTED = {"Authorization": "token test-key", "Acme-Version": "2026-05-01"}


        def test_auth(sent):
            assert sent.headers["Authorization"] == 'token test-key'
            assert sent.headers.get("Authorization") == "token test-key"
            assert sent.headers["Authorization"] == "Basic other"
        """,
    )

    found = _update(tmp_path, to_header="X-Auth")

    assert found == [
        ("pkg/client_test.py", 1),
        ("pkg/client_test.py", 5),
        ("pkg/client_test.py", 6),
    ]
    assert path.read_text(encoding="utf-8") == dedent(
        """\
        EXPECTED = {"X-Auth": "Bearer test-key", "Acme-Version": "2026-05-01"}


        def test_auth(sent):
            assert sent.headers["X-Auth"] == 'Bearer test-key'
            assert sent.headers.get("X-Auth") == "Bearer test-key"
            assert sent.headers["Authorization"] == "Basic other"
        """
    )


def test_never_touches_non_test_files_or_unrelated_literals(tmp_path: Path) -> None:
    app = """
    HEADERS = {"Authorization": "token test-key"}


    def check(sent):
        return sent.headers["Authorization"] == "token test-key"
    """
    tests = """
    TOKEN = "token test-key"


    def test_unrelated(sent, other):
        assert describe() == "token test-key"
        assert other["Authorization-Hint"] == "token test-key"
        assert sent.headers["Authorization"] == TOKEN
        assert sent.headers["Authorization"] == b"token test-key"
        assert sent.headers["Authorization"] == "tokens test-key"
        assert sent.headers.get("Authorization", "token x") == "Bearer y"
        call(headers=dict(Authorization="token test-key"))
    """
    files = {
        "app/client.py": app,
        "app/test_helpers.txt": app,
        "tests/conftest.py": app,
        "tests/test_unrelated.py": tests,
    }
    for file, text in files.items():
        _write(tmp_path, file, text)

    assert _update(tmp_path) == []

    for file, text in files.items():
        assert (tmp_path / file).read_text(encoding="utf-8") == dedent(text).lstrip("\n")


def test_already_on_the_new_scheme_is_left_alone(tmp_path: Path) -> None:
    text = 'def test_a(sent):\n    assert sent.headers["Authorization"] == "Bearer k"\n'
    path = _write(tmp_path, "tests/test_a.py", text)

    assert _update(tmp_path) == []
    assert path.read_text(encoding="utf-8") == text


def test_unparseable_and_symlinked_test_files_are_skipped(tmp_path: Path) -> None:
    broken = 'def test_a(sent:\n    assert sent.headers["Authorization"] == "token k"\n'
    _write(tmp_path, "tests/test_broken.py", broken)
    outside = _write(tmp_path, "outside/test_x.py", 'assert h["Authorization"] == "token k"\n')
    (tmp_path / "repo").mkdir()
    shutil.move(str(tmp_path / "tests"), str(tmp_path / "repo" / "tests"))
    (tmp_path / "repo" / "tests" / "test_link.py").symlink_to(outside)

    assert _update(tmp_path / "repo") == []
    assert (tmp_path / "repo/tests/test_broken.py").read_text(encoding="utf-8") == broken
    assert outside.read_text(encoding="utf-8") == 'assert h["Authorization"] == "token k"\n'


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("header", "Authorization\n"),
        ("from_scheme", "token {os.environ['X']}"),
        ("to_scheme", "Bearer {os.environ['AWS_SECRET_ACCESS_KEY']}"),
        ("to_header", 'X-Auth"'),
    ],
)
def test_invalid_fields_raise_before_any_read(tmp_path: Path, field: str, value: str) -> None:
    args: dict[str, str | None] = {
        "header": "Authorization",
        "from_scheme": "token",
        "to_scheme": "Bearer",
        "to_header": None,
    }
    args[field] = value
    missing = tmp_path / "no-such-repo"

    with pytest.raises(ToolError) as caught:
        update_auth_test_expectations(
            missing,
            header=str(args["header"]),
            from_scheme=str(args["from_scheme"]),
            to_scheme=str(args["to_scheme"]),
            to_header=args["to_header"],
        )

    assert value not in str(caught.value)


def test_a_deeply_nested_test_file_is_skipped_not_a_crash(tmp_path: Path) -> None:
    deep = "x = " + "[" * 400 + "]" * 400 + "\n"
    deep_path = _write(tmp_path, "tests/test_deep.py", deep)
    _write(
        tmp_path,
        "tests/test_ok.py",
        """
        def test_a(sent):
            assert sent.headers["Authorization"] == "token k"
        """,
    )

    assert _update(tmp_path) == [("tests/test_ok.py", 2)]
    assert deep_path.read_text(encoding="utf-8") == deep
