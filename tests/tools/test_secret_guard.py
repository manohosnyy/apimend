from __future__ import annotations

import asyncio
from pathlib import Path
from textwrap import dedent

import pytest

from apimend.errors import SecretGuardError
from apimend.tools.secret_guard import (
    SecretViolation,
    ensure_safe,
    find_python_violations,
    find_violations,
)


def _diff(path: str, removed: list[str], added: list[str], *, old: str | None = None) -> str:
    old_path = "/dev/null" if old == "/dev/null" else f"a/{old or path}"
    lines = [
        f"diff --git a/{path} b/{path}",
        f"--- {old_path}",
        f"+++ b/{path}",
        f"@@ -1,{len(removed)} +1,{len(added)} @@",
        *(f"-{line}" for line in removed),
        *(f"+{line}" for line in added),
    ]
    return "\n".join(lines) + "\n"


def test_payload_rename_diff_is_safe() -> None:
    diff = _diff(
        "acme_shop/billing.py",
        ['            "source": source,'],
        ['            "payment_method": source,'],
    )

    assert find_violations(diff) == []


def test_changing_the_api_key_env_var_is_blocked() -> None:
    diff = _diff(
        "acme_shop/acmepay.py",
        ['        "Authorization": f"token {os.environ[\'ACMEPAY_API_KEY\']}",'],
        ['        "Authorization": f"token {os.environ[\'ACMEPAY_SECRET\']}",'],
    )

    [violation] = find_violations(diff)

    assert violation.file == "acme_shop/acmepay.py"
    assert violation.rule == "secret_reference_changed"
    assert "ACMEPAY_API_KEY" in violation.detail
    assert "ACMEPAY_SECRET" in violation.detail


def test_moving_an_unchanged_reference_is_allowed() -> None:
    diff = _diff(
        "acme_shop/acmepay.py",
        ['        "Authorization": f"token {os.environ[\'ACMEPAY_API_KEY\']}",'],
        ['        "Authorization": f"Bearer {os.environ[\'ACMEPAY_API_KEY\']}",'],
    )

    assert find_violations(diff) == []


def test_removing_a_reference_is_blocked() -> None:
    diff = _diff("app.py", ['key = os.environ["API_KEY"]'], ['key = "placeholder"'])

    rules = {v.rule for v in find_violations(diff)}

    assert "secret_reference_changed" in rules


@pytest.mark.parametrize(
    "line",
    [
        'key = os.getenv("API_KEY")',
        "key = os.environ.get('API_KEY', '')",
        'key = environ["API_KEY"]',
        "key: ${{ secrets.API_KEY }}",
    ],
)
def test_reference_styles_are_tracked(line: str) -> None:
    [violation] = find_violations(_diff("app.py", [], [line]))

    assert violation.rule == "secret_reference_changed"
    assert "API_KEY" in violation.detail


def test_literal_key_is_blocked_without_echoing_it() -> None:
    diff = _diff("app.py", [], ['API_KEY = "sk_live_abcdefghijklmnop"'])

    violations = find_violations(diff)

    assert {v.rule for v in violations} == {"literal_credential"}
    assert all("sk_live_abc" not in v.detail for v in violations)


@pytest.mark.parametrize(
    "line",
    [
        'token = "ghp_' + "a" * 36 + '"',
        'aws = "AKIA' + "B" * 16 + '"',
        'headers = {"Authorization": "Bearer abcdefghijklmnopqrstuvwx"}',
        "-----BEGIN RSA PRIVATE KEY-----",
        'client = OpenAI(api_key="sk-' + "c" * 30 + '")',
        'password = "hunter2hunter2"',
    ],
)
def test_literal_credential_patterns(line: str) -> None:
    rules = {v.rule for v in find_violations(_diff("app.py", [], [line]))}

    assert rules == {"literal_credential"}


def test_removed_literal_is_not_a_new_credential() -> None:
    diff = _diff("app.py", ['API_KEY = "sk_live_abcdefghijklmnop"'], ["API_KEY = load_key()"])

    assert find_violations(diff) == []


def test_reference_inside_fstring_placeholder_is_not_a_literal() -> None:
    line = 'headers = {"Authorization": f"Bearer {os.environ[\'K\']}"}'
    diff = _diff("app.py", [line.replace("Bearer", "token")], [line])

    assert find_violations(diff) == []


@pytest.mark.parametrize(
    "path", [".env", "config/.env.production", "certs/server.pem", ".npmrc", "app/secrets.py"]
)
def test_touching_secret_config_is_blocked(path: str) -> None:
    [violation] = find_violations(_diff(path, ["A=1"], ["A=2"]))

    assert violation.rule == "secret_config_touched"
    assert violation.file == path


def test_new_secret_file_is_blocked() -> None:
    violations = find_violations(_diff(".env", [], ["A=1"], old="/dev/null"))

    assert [v.rule for v in violations] == ["secret_config_touched"]


def test_workflow_secret_change_is_blocked() -> None:
    diff = _diff(
        ".github/workflows/ci.yml",
        ["      TOKEN: ${{ secrets.DEPLOY_TOKEN }}"],
        ["      TOKEN: ${{ secrets.OTHER_TOKEN }}"],
    )

    rules = {v.rule for v in find_violations(diff)}

    assert "secret_config_touched" in rules


def test_workflow_change_without_secrets_is_allowed() -> None:
    diff = _diff(".github/workflows/ci.yml", ["    runs-on: ubuntu-22.04"], ["    runs-on: x"])

    assert find_violations(diff) == []


def test_ensure_safe_raises_secret_guard_error() -> None:
    diff = _diff("app.py", [], ['API_KEY = "sk_live_abcdefghijklmnop"'])

    with pytest.raises(SecretGuardError, match=r"app\.py: literal_credential") as info:
        ensure_safe(diff)
    assert "sk_live_abc" not in str(info.value)


def test_ensure_safe_accepts_a_clean_diff() -> None:
    ensure_safe(_diff("app.py", ["x = 1"], ["x = 2"]))


def test_rename_of_a_secret_file_is_blocked_by_its_old_path() -> None:
    diff = (
        "diff --git a/.env b/notes.txt\n"
        "similarity index 100%\n"
        "rename from .env\n"
        "rename to notes.txt\n"
    )

    [violation] = find_violations(diff)

    assert (violation.file, violation.rule) == (".env", "secret_config_touched")


def test_renamed_file_with_edits_checks_the_old_path() -> None:
    diff = _diff("notes.txt", ["A=1"], ["A=2"], old=".env")

    assert [v.rule for v in find_violations(diff)] == ["secret_config_touched"]


def test_hunk_lines_that_look_like_headers_stay_content() -> None:
    diff = (
        "diff --git a/app.py b/app.py\n"
        "--- a/app.py\n"
        "+++ b/app.py\n"
        "@@ -1,2 +1,2 @@\n"
        "--- old note\n"
        "+++ b/.env\n"
        " x = 1\n"
    )

    assert find_violations(diff) == []


def test_binary_changes_fail_closed() -> None:
    diff = "diff --git a/logo.png b/logo.png\nBinary files a/logo.png and b/logo.png differ\n"

    [violation] = find_violations(diff)

    assert (violation.file, violation.rule) == ("logo.png", "uninspectable_change")


def test_inconsistent_hunk_counts_fail_closed() -> None:
    diff = "--- a/app.py\n+++ b/app.py\n@@ -1,3 +1,3 @@\n-x = 1\n+x = 2\n"

    assert [v.rule for v in find_violations(diff)] == ["uninspectable_change"]


@pytest.mark.parametrize(
    "line", ["key = os.environ[name]", "env = dict(os.environ)", "os.getenv(KEY_NAME)"]
)
def test_new_non_literal_environment_access_is_blocked(line: str) -> None:
    [violation] = find_violations(_diff("app.py", [], [line]))

    assert violation.rule == "secret_reference_changed"


def test_moving_unchanged_non_literal_access_is_allowed() -> None:
    diff = _diff("app.py", ["    key = os.environ[name]"], ["        key = os.environ[name]"])

    assert find_violations(diff) == []


@pytest.mark.parametrize("path", [".ENV", "certs/Server.PEM", "app/My_Secrets.py"])
def test_secret_config_patterns_ignore_case(path: str) -> None:
    [violation] = find_violations(_diff(path, ["A=1"], ["A=2"]))

    assert violation.rule == "secret_config_touched"


def test_quoted_non_ascii_paths_are_decoded() -> None:
    quoted_a, quoted_b = '"a/d\\303\\274/server.pem"', '"b/d\\303\\274/server.pem"'
    diff = (
        f"diff --git {quoted_a} {quoted_b}\n--- {quoted_a}\n+++ {quoted_b}\n@@ -1 +1 @@\n-A\n+B\n"
    )

    [violation] = find_violations(diff)

    assert (violation.file, violation.rule) == ("dü/server.pem", "secret_config_touched")


def test_unparseable_diff_git_line_fails_closed() -> None:
    diff = 'diff --git "a/unterminated b/x\n'

    assert [v.rule for v in find_violations(diff)] == ["uninspectable_change"]


def test_workflow_directory_match_ignores_case() -> None:
    diff = _diff(".GitHub/Workflows/ci.yml", ["  T: ${{ secrets.A }}"], ["  T: ${{ secrets.A }}"])

    assert "secret_config_touched" in {v.rule for v in find_violations(diff)}


@pytest.mark.parametrize(
    "line",
    [
        "key = os.environ.get('API_KEY' + suffix)",
        "key = os.getenv('API_' + 'KEY')",
        "key = os.environb[b'API_KEY']",
        "key = os.getenvb(b'API_KEY')",
    ],
)
def test_partially_literal_env_access_is_non_literal(line: str) -> None:
    [violation] = find_violations(_diff("app.py", [], [line]))

    assert violation.rule == "secret_reference_changed"
    assert "non-literal" in violation.detail


def test_decoy_literal_cannot_cancel_a_dynamic_access() -> None:
    line = "x = myenviron['K']; key = os.environ[name]"

    violations = find_violations(_diff("app.py", [], [line]))

    assert any("non-literal" in v.detail for v in violations)


def test_touching_envrc_is_blocked() -> None:
    [violation] = find_violations(_diff(".envrc", ["export A=1"], ["export A=2"]))

    assert violation.rule == "secret_config_touched"


@pytest.mark.parametrize("ref", ["secrets['OTHER']", 'secrets["OTHER"]'])
def test_workflow_bracket_secret_change_is_blocked(ref: str) -> None:
    diff = _diff(
        ".github/workflows/ci.yml",
        ["      TOKEN: ${{ secrets['DEPLOY'] }}"],
        ["      TOKEN: ${{ " + ref + " }}"],
    )

    rules = {v.rule for v in find_violations(diff)}

    assert rules == {"secret_config_touched", "secret_reference_changed"}


def test_workflow_exposing_the_whole_secrets_context_is_blocked() -> None:
    diff = _diff(".github/workflows/ci.yml", [], ["      ALL: ${{ toJSON(secrets) }}"])

    assert {v.rule for v in find_violations(diff)} == {"secret_config_touched"}


# AST comparison of whole Python files (closes the per-line gaps of the diff guard).


def _py(text: str) -> str:
    return dedent(text).lstrip("\n")


def test_ast_guard_catches_rename_in_middle_of_multiline_call() -> None:
    before = _py(
        """
        import os
        KEY = os.environ.get(
            "ACME_KEY",
            "",
        )
        """
    )
    after = before.replace('"ACME_KEY"', '"ACME_KEY_V2"')

    [violation] = find_python_violations("app.py", before, after)

    assert violation.rule == "secret_reference_changed"
    assert "ACME_KEY" in violation.detail
    assert "ACME_KEY_V2" in violation.detail


def test_ast_guard_follows_environ_alias() -> None:
    before = _py(
        """
        import os
        E = os.environ
        key = E["A"]
        """
    )
    after = before.replace('E["A"]', 'E["B"]')

    [violation] = find_python_violations("app.py", before, after)

    assert violation.rule == "secret_reference_changed"


def test_ast_guard_follows_from_import_alias() -> None:
    before = "from os import getenv as g\nkey = g('A')\n"
    after = "from os import getenv as g\nkey = g('B')\n"

    assert len(find_python_violations("app.py", before, after)) == 1


def test_ast_guard_catches_settings_attribute_swap() -> None:
    before = "from app import settings\nkey = settings.ACME_API_KEY\n"
    after = "from app import settings\nkey = settings.OTHER_API_KEY\n"

    [violation] = find_python_violations("app.py", before, after)

    assert "ACME_API_KEY" in violation.detail


def test_ast_guard_catches_config_call_swap() -> None:
    before = "key = config('ACME_TOKEN')\n"
    after = "key = config('ACME_TOKEN_2')\n"

    assert len(find_python_violations("app.py", before, after)) == 1


def test_ast_guard_allows_moving_unchanged_reference() -> None:
    before = "import os\nh = f\"token {os.environ['K']}\"\n"
    after = "import os\nh = f\"Bearer {os.environ['K']}\"\n"

    assert find_python_violations("app.py", before, after) == []


def test_ast_guard_ignores_non_secret_settings() -> None:
    before = "from app import settings\nurl = settings.BASE_URL\n"
    after = "from app import settings\nurl = settings.API_URL\n"

    assert find_python_violations("app.py", before, after) == []


def test_ast_guard_counts_dynamic_access_separately() -> None:
    before = "import os\nk = os.environ['A']\n"
    after = "import os\ndef k(name):\n    return os.environ[name]\n"

    [violation] = find_python_violations("app.py", before, after)

    assert "non-literal" in violation.detail


def test_ast_guard_unparseable_after_is_uninspectable() -> None:
    [violation] = find_python_violations("app.py", "x = 1\n", "x = (\n")

    assert violation.rule == "uninspectable_change"


def test_ast_guard_new_file_with_env_access() -> None:
    [violation] = find_python_violations("new.py", None, "import os\nk = os.getenv('K')\n")

    assert violation.rule == "secret_reference_changed"


def test_ast_guard_resolves_constant_fed_env_key() -> None:
    before = "import os\nNAME = 'ACME_KEY'\nk = os.environ[NAME]\n"
    after = "import os\nNAME = 'OTHER_KEY'\nk = os.environ[NAME]\n"

    [violation] = find_python_violations("app.py", before, after)

    assert "ACME_KEY" in violation.detail
    assert "OTHER_KEY" in violation.detail


def test_ast_guard_fails_closed_on_env_name_change_with_dynamic_access() -> None:
    before = "import os\ndef k(p):\n    return os.environ[p + 'KEY']\nk('ACME_')\n"
    after = "import os\ndef k(p):\n    return os.environ[p + 'KEY']\nk('OTHER_')\n"

    [violation] = find_python_violations("app.py", before, after)

    assert violation.rule == "secret_reference_changed"


def test_ast_guard_catches_getattr_on_settings() -> None:
    before = "key = getattr(settings, 'ACME_API_KEY')\n"
    after = "key = getattr(settings, 'OTHER_API_KEY')\n"

    assert len(find_python_violations("app.py", before, after)) == 1


def test_ast_guard_follows_settings_alias() -> None:
    before = "from app.config import settings as s\nkey = s.ACME_API_KEY\n"
    after = "from app.config import settings as s\nkey = s.OTHER_API_KEY\n"

    assert len(find_python_violations("app.py", before, after)) == 1


def test_ast_guard_catches_swapped_references() -> None:
    before = "import os\nlive = os.environ['LIVE_KEY']\ntest = os.environ['TEST_KEY']\n"
    after = "import os\nlive = os.environ['TEST_KEY']\ntest = os.environ['LIVE_KEY']\n"

    [violation] = find_python_violations("app.py", before, after)

    assert "flow elsewhere" in violation.detail


def test_ast_guard_does_not_resolve_a_rebound_name() -> None:
    before = (
        "import os\nNAME = 'ACME_KEY'\ndef k(NAME):\n    return os.environ[NAME]\nk('ACME_KEY')\n"
    )
    after = before.replace("k('ACME_KEY')", "k('acme_other')")

    assert len(find_python_violations("app.py", before, after)) == 1


def test_ast_guard_dynamic_file_fails_closed_on_any_string_change() -> None:
    before = "import os\ndef k(p):\n    return os.environ[p]\nk('acme_key')\n"
    after = before.replace("'acme_key'", "'acme_other'")

    assert len(find_python_violations("app.py", before, after)) == 1


def test_ast_guard_counts_other_uses_of_a_store_as_dynamic() -> None:
    before = "x = 1\nv = vars(settings)['ACME_API_KEY']\n"
    after = "x = 1\nv = vars(settings)['OTHER_API_KEY']\n"

    assert len(find_python_violations("app.py", before, after)) == 1


def test_ast_guard_catches_reads_swapped_between_destinations() -> None:
    before = (
        "import os\nheaders = {\n"
        "    'X-Live': os.environ['LIVE_KEY'],\n    'X-Test': os.environ['TEST_KEY'],\n}\n"
    )
    after = (
        "import os\nheaders = {\n"
        "    'X-Test': os.environ['LIVE_KEY'],\n    'X-Live': os.environ['TEST_KEY'],\n}\n"
    )

    assert len(find_python_violations("app.py", before, after)) == 1


def test_ast_guard_allows_header_format_change_around_same_read() -> None:
    before = "import os\nh = {'Authorization': f\"token {os.environ['K']}\", 'V': '1'}\n"
    after = "import os\nh = {'Authorization': f\"Bearer {os.environ['K']}\", 'V': '2'}\n"

    assert find_python_violations("app.py", before, after) == []


def test_ast_guard_catches_swapped_positional_arguments() -> None:
    before = "import os\nconnect(os.environ['LIVE_KEY'], os.environ['TEST_KEY'])\n"
    after = "import os\nconnect(os.environ['TEST_KEY'], os.environ['LIVE_KEY'])\n"

    assert len(find_python_violations("app.py", before, after)) == 1


def test_ast_guard_counts_bulk_store_access_as_dynamic() -> None:
    before = "k = settings.__dict__['ACME_API_KEY']\n"
    after = "k = settings.__dict__['OTHER_API_KEY']\n"

    assert len(find_python_violations("app.py", before, after)) == 1


def test_ast_guard_env_alias_named_like_a_store_stays_an_env_object() -> None:
    before = "import os\nenv = os.environ\nk = env.copy()['A']\n"
    after = "import os\nenv = os.environ\nk = env.copy()['B']\n"

    assert len(find_python_violations("app.py", before, after)) == 1


def test_ast_guard_records_secret_named_private_store_attribute() -> None:
    before = "k = settings._live_api_key\n"
    after = "k = settings._test_api_key\n"

    assert len(find_python_violations("app.py", before, after)) == 1


def test_ast_guard_dynamic_file_fails_closed_on_renamed_attribute() -> None:
    before = "import os\nenv = os.environ\nk = cfg.live_key\n"
    after = "import os\nenv = os.environ\nk = cfg.test_key\n"

    assert len(find_python_violations("app.py", before, after)) == 1


def test_ast_guard_dynamic_file_fails_closed_on_any_ast_change() -> None:
    before = "import os\ndef k(p, n=1):\n    return os.environ[p * n]\nk('A_', n=1)\n"
    after = before.replace("n=1)\n", "n=2)\n")

    assert len(find_python_violations("app.py", before, after)) == 1


# --- review C1: stores, helpers and constants whose names don't look secret ------------


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ('key = config("STRIPE_KEY")\n', 'key = config("STRIPE_LIVE_KEY")\n'),
        ("key = settings.STRIPE_KEY\n", "key = settings.STRIPE_LIVE_KEY\n"),
        ("key = settings.ACME_SK\n", "key = settings.ACME_LIVE_SK\n"),
        ("auth = settings.ACME_AUTH\n", "auth = settings.ACME_AUTH_PROD\n"),
        ('key = get_secret("ACME_TEST_KEY")\n', 'key = get_secret("ACME_LIVE_KEY")\n'),
        (
            'from acme.keys import ACME_KEY\nh = f"Bearer {ACME_KEY}"\n',
            'from acme.keys import ACME_KEY, ACME_LIVE_KEY\nh = f"Bearer {ACME_LIVE_KEY}"\n',
        ),
    ],
)
def test_python_guard_blocks_swapped_keys_whose_names_do_not_look_secret(
    before: str, after: str
) -> None:
    [violation] = find_python_violations("app.py", before, after)

    assert violation.rule == "secret_reference_changed"


def test_python_guard_allows_unrelated_edits_next_to_store_reads() -> None:
    before = 'key = config("STRIPE_KEY")\nr = requests.request("GET", f"{API}/v1/charges")\n'
    after = 'key = config("STRIPE_KEY")\nr = requests.request("GET", f"{API}/v2/charges")\n'

    assert find_python_violations("app.py", before, after) == []


def test_python_guard_allows_a_renamed_url_setting_read_by_name() -> None:
    before = 'url = config("BASE_URL")\n'
    after = 'url = config("API_URL")\n'

    assert find_python_violations("app.py", before, after) == []


def test_worktree_guard_compares_changed_python_files_with_head(tmp_path: Path) -> None:
    from apimend.tools.sandbox import run_git
    from apimend.tools.secret_guard import find_worktree_violations

    (tmp_path / "app.py").write_text('import os\nk = os.environ["ACME_KEY"]\n', encoding="utf-8")
    (tmp_path / "notes.txt").write_text("x\n", encoding="utf-8")

    async def scenario() -> list[str]:
        await run_git(["init", "-q"], cwd=tmp_path)
        await run_git(["add", "-A"], cwd=tmp_path)
        await run_git(
            ["-c", "user.name=t", "-c", "user.email=t@e.com", "commit", "-q", "-m", "i"],
            cwd=tmp_path,
        )
        (tmp_path / "app.py").write_text(
            'import os\nk = os.environ["ACME_LIVE_KEY"]\n', encoding="utf-8"
        )
        (tmp_path / "bad.py").write_bytes(b"\xff\xfe")
        found = await find_worktree_violations(tmp_path, ["app.py", "bad.py", "notes.txt"])
        return [f"{v.file}:{v.rule}" for v in found]

    assert asyncio.run(scenario()) == [
        "app.py:secret_reference_changed",
        "bad.py:uninspectable_change",
    ]


def test_secret_guard_blocks_an_auth_header_diff_that_swaps_the_secret() -> None:
    swapped = _diff(
        "acme_shop/acmepay.py",
        ['        "Authorization": f"token {os.environ[\'ACMEPAY_API_KEY\']}",'],
        ['        "Authorization": f"Bearer {os.environ[\'OTHER_KEY\']}",'],
    )
    literal = _diff(
        "acme_shop/acmepay.py",
        ['        "Authorization": f"token {os.environ[\'ACMEPAY_API_KEY\']}",'],
        ['        "Authorization": "Bearer sk_live_abcdefghijklmnop",'],
    )

    assert "secret_reference_changed" in {v.rule for v in find_violations(swapped)}
    assert "literal_credential" in {v.rule for v in find_violations(literal)}


# --- A credential literal that only moved within one file ------------------------------

PINNED = '    assert sent.headers["Authorization"] == "token test-key-not-a-secret"'
REPINNED = '    assert sent.headers["Authorization"] == "Bearer test-key-not-a-secret"'
LIVE_KEY = "sk_live_abcdefghijklmnop"


def _files(*diffs: str) -> str:
    return "".join(diffs)


def test_scheme_rewritten_in_place_is_not_a_violation() -> None:
    scheme = _diff("tests/test_billing.py", [PINNED], [REPINNED])
    other = _diff("tests/test_other.py", ["x = 1"], ["x = 2"])

    assert find_violations(scheme) == []
    assert find_violations(_files(scheme, other)) == []


def test_a_literal_moved_to_another_line_is_flagged() -> None:
    """The exemption pairs lines in place; a credential that moved is a new one."""
    moved = _diff(
        "tests/test_keys.py",
        [f'KEY = "{LIVE_KEY}"', "other = 1"],
        ["other = 1", f'KEY = "{LIVE_KEY}"'],
    )

    assert [v.detail for v in find_violations(moved)] == [
        "line 2: looks like a Stripe-style secret key"
    ]


def test_cross_file_move_and_extra_copy_are_still_flagged() -> None:
    """Review Focus 4: the exemption is per file and counts each copy."""
    cross_file = _files(
        _diff("tests/test_a.py", [PINNED], []),
        _diff("tests/test_b.py", [], [REPINNED]),
    )
    extra_copy = _diff("tests/test_billing.py", [PINNED], [REPINNED, REPINNED])

    assert [(v.file, v.rule) for v in find_violations(cross_file)] == [
        ("tests/test_b.py", "literal_credential")
    ]
    [extra] = find_violations(extra_copy)
    assert (extra.file, extra.rule) == ("tests/test_billing.py", "literal_credential")
    assert extra.detail == "line 2: looks like a literal Authorization value"


def test_moved_within_a_file_and_also_added_to_a_second_file_is_flagged() -> None:
    diff = _files(
        _diff("tests/test_a.py", [PINNED], [REPINNED]),
        _diff("tests/test_b.py", [], [REPINNED]),
    )

    assert [(v.file, v.rule) for v in find_violations(diff)] == [
        ("tests/test_b.py", "literal_credential")
    ]


def test_a_different_credential_after_the_scheme_is_flagged() -> None:
    swapped = _diff(
        "tests/test_billing.py",
        ['    "Authorization": "token AAAAAAAAAAAAAAAAAAAA",'],
        ['    "Authorization": "Bearer BBBBBBBBBBBBBBBBBBBB",'],
    )
    longer = _diff(
        "tests/test_billing.py",
        ['    "Authorization": "token AAAAAAAAAAAAAAAAAAAA",'],
        ['    "Authorization": "Bearer AAAAAAAAAAAAAAAAAAAAB",'],
    )

    assert [v.rule for v in find_violations(swapped)] == ["literal_credential"]
    assert [v.rule for v in find_violations(longer)] == ["literal_credential"]


def test_a_moved_key_is_exempt_only_when_removed_from_the_same_file() -> None:
    same_file = _diff(
        "app/keys.py",
        [f'    "Authorization": "token {LIVE_KEY}",'],
        [f'    "Authorization": "Bearer {LIVE_KEY}",'],
    )
    from_elsewhere = _files(
        _diff("app/old.py", [f'KEY = "{LIVE_KEY}"'], []),
        _diff("app/keys.py", [], [f'    "Authorization": "Bearer {LIVE_KEY}",']),
    )
    # The key was in the file once (as the scheme's credential): adding it bare as well
    # is a new copy, even though the removed line matched two patterns.
    copied = _diff(
        "app/keys.py",
        [f'    "Authorization": "token {LIVE_KEY}",'],
        [f'    "Authorization": "Bearer {LIVE_KEY}",', f'print("{LIVE_KEY}")'],
    )

    assert find_violations(same_file) == []
    assert [(v.file, v.rule) for v in find_violations(from_elsewhere)] == [
        ("app/keys.py", "literal_credential")
    ]
    assert [v.detail for v in find_violations(copied)] == [
        "line 2: looks like a Stripe-style secret key"
    ]


def test_a_literal_removed_from_another_file_section_does_not_count() -> None:
    """Two sections for different files: only the file's own removed lines are its budget."""
    diff = _files(
        _diff("tests/test_billing.py", [PINNED], []),
        _diff("tests/test_billing_copy.py", [], [PINNED]),
    )

    assert [(v.file, v.rule) for v in find_violations(diff)] == [
        ("tests/test_billing_copy.py", "literal_credential")
    ]


KEY_LINE = "AAAAAAAAAAAAAAAAAAAAAAAA"


def _one_section(header: list[str]) -> str:
    """One file section moving a key from `a.py` to `b.py` under `header`."""
    lines = [
        *header,
        "@@ -1,1 +1,1 @@",
        f'-H = "token {KEY_LINE}"',
        f'+H = "Bearer {KEY_LINE}"',
    ]
    return "\n".join(lines) + "\n"


@pytest.mark.parametrize(
    "header",
    [
        [
            "diff --git a/a.py b/b.py",
            "similarity index 90%",
            "copy from a.py",
            "copy to b.py",
            "--- a/a.py",
            "+++ b/b.py",
        ],
        [
            "diff --git a/a.py b/b.py",
            "similarity index 90%",
            "rename from a.py",
            "rename to b.py",
            "--- a/a.py",
            "+++ b/b.py",
        ],
        ["--- a/a.py", "+++ b/b.py"],
        ["diff --git a/x.py b/x.py", "--- a/a.py", "+++ b/b.py"],
    ],
    ids=["copy", "rename", "plain", "mismatched-headers"],
)
def test_no_exemption_across_file_names_within_one_section(header: list[str]) -> None:
    """Review Focus 4: a copy keeps the key in `a.py` and adds it to `b.py`."""
    violations = find_violations(_one_section(header))

    assert [(v.file, v.rule, v.detail) for v in violations] == [
        ("b.py", "literal_credential", "line 1: looks like a literal Authorization value")
    ]


def test_same_path_on_both_sides_keeps_the_exemption() -> None:
    header = ["diff --git a/a.py b/a.py", "--- a/a.py", "+++ b/a.py"]

    assert find_violations(_one_section(header)) == []


# --- The exemption pairs lines: one removed line, one added line, one scheme word -------

K = "AAAAAAAAAAAAAAAAAAAA"
K2 = "BBBBBBBBBBBBBBBBBBBB"


def _raw(*body: str, path: str = "app/pay.py") -> str:
    """One file section of `path` with a hand-written hunk body (context included)."""
    removed = sum(1 for line in body if not line.startswith("+"))
    added = sum(1 for line in body if not line.startswith("-"))
    header = [
        f"diff --git a/{path} b/{path}",
        f"--- a/{path}",
        f"+++ b/{path}",
        f"@@ -1,{removed} +1,{added} @@",
    ]
    return "\n".join([*header, *body]) + "\n"


def _rules(diff: str) -> list[str]:
    return [v.rule for v in find_violations(diff)]


def test_an_env_value_swapped_for_a_literal_is_flagged() -> None:
    """Probe a: a dead example's key replaces the env-sourced value of a call."""
    diff = _raw(
        f'-EXAMPLE = "Bearer {K}"',
        ' key = os.environ["ACMEPAY_API_KEY"]',
        '-requests.get(URL, headers={"Authorization": f"Bearer {key}"})',
        f'+requests.get(URL, headers={{"Authorization": "Bearer {K}"}})',
    )

    assert _rules(diff) == ["literal_credential"]


def test_literal_credentials_swapped_between_call_sites_are_flagged() -> None:
    """Probe b: each key moves to the other call."""
    diff = _raw(
        f'-a = get(A_URL, headers={{"Authorization": "token {K}"}})',
        f'-b = get(B_URL, headers={{"Authorization": "token {K2}"}})',
        f'+a = get(A_URL, headers={{"Authorization": "Bearer {K2}"}})',
        f'+b = get(B_URL, headers={{"Authorization": "Bearer {K}"}})',
    )

    assert _rules(diff) == ["literal_credential", "literal_credential"]


def test_text_appended_to_an_authorization_value_is_flagged() -> None:
    """Probe c: `!evil` is outside the credential's regex class."""
    diff = _raw(
        f'-H = {{"Authorization": "token {K}"}}', f'+H = {{"Authorization": "Bearer {K}!evil"}}'
    )

    assert _rules(diff) == ["literal_credential"]


def test_text_appended_to_a_whole_match_key_is_flagged() -> None:
    """Probe d: `-x.y` is outside the Stripe key's regex class."""
    diff = _raw(f'-KEY = "sk_test_{K}"', f'+KEY = "sk_test_{K}-x.y"')

    assert _rules(diff) == ["literal_credential"]


def test_a_credential_line_moved_to_another_place_in_one_block_is_flagged() -> None:
    """Pairing is positional: the line moved into another dict, scheme change or not."""
    for new_scheme in ("token", "Bearer"):
        diff = _raw(
            "-STRIPE = {",
            f'-    "Authorization": "token {K}",',
            "-}",
            "-GITHUB = {",
            "+STRIPE = {",
            "+}",
            "+GITHUB = {",
            f'+    "Authorization": "{new_scheme} {K}",',
            " }",
        )

        assert _rules(diff) == ["literal_credential"]


def test_a_credential_line_moved_to_another_block_is_flagged() -> None:
    diff = _raw(
        f'-    "Authorization": "token {K}",',
        " }",
        " OTHER = {",
        f'+    "Authorization": "Bearer {K}",',
    )

    assert _rules(diff) == ["literal_credential"]


def test_two_scheme_words_changed_on_one_line_are_flagged() -> None:
    diff = _raw(
        f'-H = ("token {K}", "token {K2}")',
        f'+H = ("Bearer {K}", "Bearer {K2}")',
    )

    assert _rules(diff) == ["literal_credential"]


def test_a_scheme_word_outside_the_known_ones_is_flagged() -> None:
    diff = _raw(f'-H = "Bot sk_test_{K}"', f'+H = "Bearer sk_test_{K}"')

    assert _rules(diff) == ["literal_credential"]


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (
            f'    assert sent.headers["Authorization"] == "token {K}"',
            f'    assert sent.headers["X-Api-Key"] == "Bearer {K}"',
        ),
        (
            f'    assert "token {K}" == sent.headers.get("Authorization")',
            f'    assert "Bearer {K}" == sent.headers.get("X-Api-Key")',
        ),
        (
            f'    headers = {{"Authorization": "token {K}"}}',
            f'    headers = {{"X-Api-Key": "Bearer {K}"}}',
        ),
        (
            f'    headers = {{"Authorization": "Bearer {K}"}}',
            f'    headers = {{"X-Api-Key": "Bearer {K}"}}',
        ),
        (
            f'    s.headers["Authorization"] = f"token {K}"',
            f'    s.headers["Authorization"] = f"Bearer {K}"',
        ),
    ],
    ids=["subscript", "get-reversed", "dict-both", "dict-key-only", "store-fstring"],
)
def test_a_scheme_word_and_header_key_change_in_place_is_exempt(before: str, after: str) -> None:
    """The shapes `with_scheme` and `renamed_string` write, on one line."""
    assert find_violations(_raw(" def test():", f"-{before}", f"+{after}")) == []


def test_a_header_key_change_that_adds_a_credential_is_flagged() -> None:
    slack = "xoxb-0123456789abcdef"
    diff = _raw(
        f'-H = {{"Authorization": "token {K}"}}',
        f'+H = {{"{slack}": "Bearer {K}"}}',
    )

    assert _rules(diff) == ["literal_credential"]


def test_two_header_keys_changed_on_one_line_are_flagged() -> None:
    diff = _raw(
        f'-H = {{"A": "token {K}", "B": 1}}',
        f'+H = {{"C": "Bearer {K}", "D": 1}}',
    )

    assert _rules(diff) == ["literal_credential"]


# --- Quoted paths decode strictly; renamed or copied sections never get the exemption ---


def test_a_rename_between_paths_that_are_not_utf8_is_uninspectable() -> None:
    diff = (
        'diff --git "a/\\377.py" "b/\\376.py"\n'
        "similarity index 90%\n"
        'rename from "\\377.py"\n'
        'rename to "\\376.py"\n'
        '--- "a/\\377.py"\n'
        '+++ "b/\\376.py"\n'
        "@@ -1 +1 @@\n"
        f'-H = "token {K}"\n'
        f'+H = "Bearer {K}"\n'
    )

    violations = find_violations(diff)

    assert "uninspectable_change" in {v.rule for v in violations}
    for violation in violations:  # no lone surrogates: the violation serializes
        assert SecretViolation.model_validate_json(violation.model_dump_json()) == violation


@pytest.mark.parametrize(
    "extra",
    [
        ["similarity index 100%"],
        ["dissimilarity index 10%"],
        ["rename from a.py", "rename to a.py"],
        ["copy from a.py", "copy to a.py"],
    ],
    ids=["similarity", "dissimilarity", "rename", "copy"],
)
def test_a_renamed_or_copied_section_never_gets_the_exemption(extra: list[str]) -> None:
    header = ["diff --git a/a.py b/a.py", *extra, "--- a/a.py", "+++ b/a.py"]

    assert [v.rule for v in find_violations(_one_section(header))] == ["literal_credential"]


# --- removed credential assignments ---------------------------------------------------


def _removed(before: str | None, after: str | None) -> list[SecretViolation]:
    return find_python_violations("m.py", before, after)


def test_removed_override_of_a_credential_is_a_violation() -> None:
    before = 'key = "sk_test_x"\nenv_key = os.environ["ACME_KEY"]\nkey = env_key\n'
    after = 'key = "sk_test_x"\nenv_key = os.environ["ACME_KEY"]\n'
    [violation] = _removed(before, after)
    assert violation.rule == "secret_reference_changed"
    assert "assignments removed" in violation.detail
    assert "key" in violation.detail


def test_removed_credential_assignment_from_a_helper_is_a_violation() -> None:
    before = 'ACME_TOKEN = "dev"\nACME_TOKEN = keyring.get_password("acme", "u")\n'
    after = 'ACME_TOKEN = "dev"\n'
    [violation] = _removed(before, after)
    assert violation.rule == "secret_reference_changed"
    assert "ACME_TOKEN" in violation.detail


def test_removed_assignment_to_a_name_bound_to_a_literal_elsewhere_is_a_violation() -> None:
    before = 'client_id = "abc"\nclient_id = load()\n'
    after = 'client_id = "abc"\n'
    [violation] = _removed(before, after)
    assert violation.rule == "secret_reference_changed"
    assert "client_id" in violation.detail


def test_renaming_a_non_credential_variable_passes() -> None:
    before = 'base = "https://a"\nurl = base + "/v1"\n'
    after = 'base = "https://a"\nurl = base + "/v2"\n'
    assert _removed(before, after) == []


def test_a_scheme_rewrite_next_to_a_credential_assignment_passes() -> None:
    before = 'key = os.environ["ACME_KEY"]\nheaders = {"Authorization": f"token {key}"}\n'
    after = 'key = os.environ["ACME_KEY"]\nheaders = {"Authorization": f"Bearer {key}"}\n'
    assert _removed(before, after) == []


def test_adding_a_credential_assignment_is_not_this_rule() -> None:
    before = 'key = os.environ["ACME_KEY"]\n'
    after = 'key = os.environ["ACME_KEY"]\ntimeout = 5\n'
    assert _removed(before, after) == []


def test_new_and_deleted_files_skip_the_deletion_rule() -> None:
    for before, after in ((None, "key = 'x'\n"), ("key = 'x'\nkey = load()\n", None)):
        details = [v.detail for v in _removed(before, after)]
        assert not any("assignments removed" in d for d in details)


def test_swapping_an_imported_credential_name_is_a_violation() -> None:
    before = "from creds import stripe_test_key\nk = stripe_test_key\n"
    after = "from creds import stripe_live_key\nk = stripe_live_key\n"
    [violation] = find_python_violations("m.py", before, after)
    assert violation.rule == "secret_reference_changed"
    assert "import creds.stripe_live_key" in violation.detail


def test_swapping_a_module_attribute_credential_is_a_violation() -> None:
    before = "import creds\nk = creds.stripe_test_key\n"
    after = "import creds\nk = creds.stripe_live_key\n"
    [violation] = find_python_violations("m.py", before, after)
    assert violation.rule == "secret_reference_changed"
    assert "attribute creds.stripe_live_key" in violation.detail


def test_self_attributes_and_non_credential_imports_pass() -> None:
    before = "from urls import BASE\nclass C:\n    def f(self):\n        return self.api_key\n"
    after = (
        "from urls import BASE_V2\n"
        "class C:\n    def f(self):\n        a = self.api_key\n        return self.api_key\n"
    )
    assert find_python_violations("m.py", before, after) == []


def test_moving_an_imported_credential_read_within_its_statement_passes() -> None:
    before = 'import creds\nh = f"token {creds.key}"\n'
    after = 'import creds\nh = f"Bearer {creds.key}"\n'
    assert find_python_violations("m.py", before, after) == []


def test_dropping_a_namespace_attribute_of_an_import_passes() -> None:
    before = "import requests\nr = requests.get(u, auth=requests.auth.HTTPBasicAuth(a, b))\n"
    after = "import requests\nr = requests.get(u, headers=h)\n"
    assert find_python_violations("m.py", before, after) == []


def test_dropping_an_imported_auth_namespace_passes() -> None:
    before = "from requests import auth\nr = get(u, auth=auth.HTTPBasicAuth(a, b))\n"
    after = "r = get(u, headers=h)\n"
    assert find_python_violations("m.py", before, after) == []


def test_dropping_an_imported_auth_callable_passes() -> None:
    before = "from httpx import BasicAuth\nc = Client(auth=BasicAuth(a, b))\n"
    after = "c = Client(headers=h)\n"
    assert find_python_violations("m.py", before, after) == []


def test_swapping_a_credential_attribute_that_is_then_called_is_a_violation() -> None:
    before = "import creds\nk = creds.test_key.reveal()\n"
    after = "import creds\nk = creds.live_key.reveal()\n"
    [violation] = find_python_violations("m.py", before, after)
    assert "attribute creds.live_key" in violation.detail


def test_swapping_an_imported_credential_that_is_then_called_is_a_violation() -> None:
    before = "from creds import test_key\nk = test_key.reveal()\n"
    after = "from creds import live_key\nk = live_key.reveal()\n"
    [violation] = find_python_violations("m.py", before, after)
    assert "import creds.live_key" in violation.detail


def test_swapping_the_module_an_auth_value_is_imported_from_is_a_violation() -> None:
    before = 'from a import auth\nh = {"Authorization": auth}\n'
    after = 'from b import auth\nh = {"Authorization": auth}\n'
    [violation] = find_python_violations("m.py", before, after)
    assert "import b.auth" in violation.detail


def test_swapping_the_module_of_an_auth_attribute_value_is_a_violation() -> None:
    before = 'import x, y\nh = {"Authorization": x.auth}\n'
    after = 'import x, y\nh = {"Authorization": y.auth}\n'
    [violation] = find_python_violations("m.py", before, after)
    assert "attribute y.auth" in violation.detail


def test_taking_an_auth_namespace_from_another_module_is_a_violation() -> None:
    before = "from a import auth\nr = auth.Helper(k)\n"
    after = "from b import auth\nr = auth.Helper(k)\n"
    [violation] = find_python_violations("m.py", before, after)
    assert violation.rule == "secret_reference_changed"
    assert violation.detail == "new auth helper source: b"


def test_hanging_an_auth_namespace_off_another_import_is_a_violation() -> None:
    before = "import x, y\nr = x.auth.Helper(k)\n"
    after = "import x, y\nr = y.auth.Helper(k)\n"
    [violation] = find_python_violations("m.py", before, after)
    assert violation.detail == "new auth helper source: y"


def test_an_unchanged_auth_namespace_with_an_unrelated_edit_passes() -> None:
    before = "import requests\nT = 5\nr = requests.get(u, auth=requests.auth.HTTPBasicAuth(a, b))\n"
    after = "import requests\nT = 10\nr = requests.get(u, auth=requests.auth.HTTPBasicAuth(a, b))\n"
    assert find_python_violations("m.py", before, after) == []


@pytest.mark.parametrize(
    ("before", "after", "source"),
    [
        (
            "import requests.auth\nr = requests.auth.HTTPBasicAuth(a, b)\n",
            "import other.auth\nr = other.auth.HTTPBasicAuth(a, b)\n",
            "other",
        ),
        (
            "from requests.auth import HTTPBasicAuth\nr = HTTPBasicAuth(a, b)\n",
            "from .vendor.auth import HTTPBasicAuth\nr = HTTPBasicAuth(a, b)\n",
            ".vendor",
        ),
        (
            "from requests import auth\nr = auth.HTTPBasicAuth(a, b)\n",
            "from . import auth\nr = auth.HTTPBasicAuth(a, b)\n",
            ".",
        ),
    ],
)
def test_every_import_form_of_an_auth_helper_names_its_source(
    before: str, after: str, source: str
) -> None:
    [violation] = find_python_violations("m.py", before, after)
    assert violation.detail == f"new auth helper source: {source}"


def test_switching_between_auth_import_styles_of_one_module_passes() -> None:
    before = "from requests import auth\nr = get(u, auth=auth.HTTPBasicAuth(a, b))\n"
    after = "import requests\nr = get(u, auth=requests.auth.HTTPBasicAuth(a, b))\n"
    assert find_python_violations("m.py", before, after) == []


def test_rebinding_an_auth_namespace_alias_to_another_module_is_a_violation() -> None:
    before = "import test_creds as x\nr = x.auth.Helper(k)\n"
    after = "import live_creds as x\nr = x.auth.Helper(k)\n"
    [violation] = find_python_violations("m.py", before, after)
    assert violation.detail == "new auth helper source: live_creds"


def test_aliasing_the_module_of_an_auth_namespace_passes() -> None:
    before = "import requests\nr = requests.auth.HTTPBasicAuth(a, b)\n"
    after = "import requests as rq\nr = rq.auth.HTTPBasicAuth(a, b)\n"
    assert find_python_violations("m.py", before, after) == []


@pytest.mark.parametrize(
    ("before", "after", "source"),
    [
        (
            "import a.b as x\nr = x.sub.auth.Y(k)\n",
            "import c.b as x\nr = x.sub.auth.Y(k)\n",
            "c.b.sub",
        ),
        (
            "from p import m as x\nr = x.auth.Y(k)\n",
            "from .q import m as x\nr = x.auth.Y(k)\n",
            ".q.m",
        ),
    ],
)
def test_an_auth_namespace_source_is_the_module_path_its_alias_names(
    before: str, after: str, source: str
) -> None:
    [violation] = find_python_violations("m.py", before, after)
    assert violation.detail == f"new auth helper source: {source}"


def test_importing_auth_and_hopping_through_an_alias_of_its_module_agree() -> None:
    before = "from requests import auth\nr = auth.HTTPBasicAuth(a, b)\n"
    after = "import requests as r\nx = r.auth.HTTPBasicAuth(a, b)\n"
    assert find_python_violations("m.py", before, after) == []


# --- final review: attribute and plain-name targets, auth namespaces, aliases ---------


def test_switching_basic_auth_to_a_bearer_header_passes() -> None:
    before = (
        'import os\nimport requests\nkey = os.environ["ACME_KEY"]\n'
        's = requests.Session()\ns.auth = (key, "")\n'
    )
    after = (
        'import os\nimport requests\nkey = os.environ["ACME_KEY"]\n'
        's = requests.Session()\ns.headers["Authorization"] = f"Bearer {key}"\n'
    )
    assert find_python_violations("m.py", before, after) == []


def test_a_wrapper_class_that_stops_keeping_its_credential_passes() -> None:
    before = (
        "class Client:\n"
        "    def __init__(self, token):\n"
        "        self.token = token\n"
        '        self.headers = {"Authorization": f"Bearer {token}"}\n'
    )
    after = (
        "class Client:\n"
        "    def __init__(self, token):\n"
        '        self.headers = {"Authorization": f"Bearer {token}"}\n'
    )
    assert find_python_violations("m.py", before, after) == []


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (
            "max_tokens = 100\nr = create(max_tokens=max_tokens)\n",
            "max_completion_tokens = 100\n"
            "r = create(max_completion_tokens=max_completion_tokens)\n",
        ),
        (
            'params = {}\npage_token = data.get("next")\nparams["page_token"] = page_token\n',
            'params = {}\nparams["starting_after"] = data.get("last_id")\n',
        ),
        (
            'idempotency_key = str(uuid4())\nh = {"Idempotency-Key": idempotency_key}\n',
            "h = {}\n",
        ),
        ("obj.pk = 5\nobj.save()\n", "obj.save()\n"),
    ],
)
def test_dropping_a_credential_named_assignment_that_is_no_longer_used_passes(
    before: str, after: str
) -> None:
    assert find_python_violations("m.py", before, after) == []


def test_a_dropped_augmented_assignment_to_a_live_credential_is_a_violation() -> None:
    before = 'token = "dev"\ntoken += load()\nuse(token)\n'
    after = 'token = "dev"\nuse(token)\n'
    [violation] = find_python_violations("m.py", before, after)
    assert violation.detail == "assignments removed from: token"


def test_a_dropped_annotated_assignment_to_a_live_credential_is_a_violation() -> None:
    before = 'api_key: str = "dev"\napi_key: str = load()\nuse(api_key)\n'
    after = 'api_key: str = "dev"\nuse(api_key)\n'
    [violation] = find_python_violations("m.py", before, after)
    assert violation.detail == "assignments removed from: api_key"


def test_a_dropped_attribute_assignment_still_assigned_elsewhere_is_a_violation() -> None:
    before = (
        "class C:\n    def __init__(self):\n"
        '        self.token = "dev"\n        self.token = load()\n'
    )
    after = 'class C:\n    def __init__(self):\n        self.token = "dev"\n'
    [violation] = find_python_violations("m.py", before, after)
    assert violation.detail == "assignments removed from: self.token"


def test_a_dropped_attribute_assignment_still_read_is_a_violation() -> None:
    before = (
        'class C:\n    token = "dev"\n'
        "    def __init__(self):\n        self.token = load()\n"
        "    def h(self):\n        return self.token\n"
    )
    after = (
        'class C:\n    token = "dev"\n'
        "    def __init__(self):\n        pass\n"
        "    def h(self):\n        return self.token\n"
    )
    [violation] = find_python_violations("m.py", before, after)
    assert violation.detail == "assignments removed from: self.token"


def test_an_attribute_target_is_not_the_plain_name() -> None:
    before = 'token = "dev"\ns.token = load()\nuse(token)\n'
    after = 'token = "dev"\nuse(token)\n'
    assert find_python_violations("m.py", before, after) == []


def test_a_dropped_tuple_assignment_to_a_live_credential_is_a_violation() -> None:
    before = 'api_key = "dev"\napi_key, region = load()\nuse(api_key, region)\n'
    after = 'api_key = "dev"\nregion = "eu"\nuse(api_key, region)\n'
    [violation] = find_python_violations("m.py", before, after)
    assert violation.detail == "assignments removed from: api_key"


def test_moving_to_the_pygithub_auth_helper_passes() -> None:
    before = "from github import Github\ng = Github(token)\n"
    after = "from github import Github, Auth\ng = Github(auth=Auth.Token(token))\n"
    assert find_python_violations("m.py", before, after) == []


def test_adding_an_auth_helper_to_a_file_without_one_passes() -> None:
    before = "import requests\nr = requests.get(u)\n"
    after = "import requests\nr = requests.get(u, auth=requests.auth.HTTPBasicAuth(user, key))\n"
    assert find_python_violations("m.py", before, after) == []


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (
            "from . import auth\nr = auth.Helper(k)\n",
            "from .. import auth\nr = auth.Helper(k)\n",
        ),
        (
            "import test_creds as x\nr = x.auth.Helper(k)\n",
            "import live_creds as x\nr = x.auth.Helper(k)\n",
        ),
    ],
)
def test_swapping_where_an_auth_helper_comes_from_is_still_a_violation(
    before: str, after: str
) -> None:
    [violation] = find_python_violations("m.py", before, after)
    assert violation.detail.startswith("new auth helper source: ")


def test_a_credential_attribute_of_an_auth_namespace_is_not_a_secret_read() -> None:
    before = "import requests.auth as ra\nr = ra.Helper(k)\n"
    after = "import requests.auth as ra\nr = ra.TokenAuth(k)\n"
    assert find_python_violations("m.py", before, after) == []


@pytest.mark.parametrize(
    ("before", "after", "added"),
    [
        (
            "import creds.test as c\nk = c.api_key\n",
            "import creds.live as c\nk = c.api_key\n",
            "attribute creds.live.api_key",
        ),
        (
            "from creds import test as c\nk = c.api_key\n",
            "from creds import live as c\nk = c.api_key\n",
            "attribute creds.live.api_key",
        ),
    ],
)
def test_a_credential_attribute_is_named_by_the_module_its_alias_binds(
    before: str, after: str, added: str
) -> None:
    [violation] = find_python_violations("m.py", before, after)
    assert violation.rule == "secret_reference_changed"
    assert f"added: {added}" in violation.detail


def test_renaming_the_alias_of_a_credential_module_passes() -> None:
    before = "import creds\nk = creds.key\n"
    after = "import creds as c\nk = c.key\n"
    assert find_python_violations("m.py", before, after) == []


def test_a_relative_import_reference_reads_with_its_leading_dots() -> None:
    before = "from creds import key\nh = key\n"
    after = "from . import key\nh = key\n"
    [violation] = find_python_violations("m.py", before, after)
    assert "added: import .key" in violation.detail


def test_a_value_read_off_an_auth_namespace_is_still_a_secret_read() -> None:
    before = "from x import auth\nk = auth.STRIPE_KEY\n"
    after = "from x import auth\nk = auth.LIVE_KEY\n"
    [violation] = find_python_violations("m.py", before, after)
    assert violation.rule == "secret_reference_changed"
    assert "attribute x.auth.LIVE_KEY" in violation.detail


def test_a_value_read_off_an_aliased_auth_module_is_still_a_secret_read() -> None:
    before = "import requests.auth as ra\nk = ra.test_api_key\n"
    after = "import requests.auth as ra\nk = ra.live_api_key\n"
    [violation] = find_python_violations("m.py", before, after)
    assert "attribute requests.auth.live_api_key" in violation.detail


def test_an_unchanged_member_read_off_an_auth_namespace_passes() -> None:
    before = "import requests.auth as ra\nr = ra.tokens.Basic(k)\n"
    after = "import requests.auth as ra\nr = ra.tokens.Bearer(k)\n"
    assert find_python_violations("m.py", before, after) == []


def test_adding_an_auth_helper_from_an_unknown_module_to_a_file_without_one_is_a_violation() -> (
    None
):
    before = "r = get(u)\n"
    after = "from mycreds import auth\nr = get(u, auth=auth.Helper(k))\n"
    [violation] = find_python_violations("m.py", before, after)
    assert violation.detail == "new auth helper source: mycreds"


def test_adding_an_httpx_auth_helper_to_a_file_without_one_passes() -> None:
    before = "import httpx\nc = httpx.Client()\n"
    after = "import httpx\nc = httpx.Client(auth=httpx.auth.BasicAuth(user, key))\n"
    assert find_python_violations("m.py", before, after) == []


def test_a_dropped_attribute_assignment_read_under_another_object_is_a_violation() -> None:
    before = (
        'class Client:\n    token = "dev"\n'
        "    def __init__(self, token):\n        self.token = token\n"
        "def headers(client):\n"
        '    return {"Authorization": f"Bearer {client.token}"}\n'
    )
    after = (
        'class Client:\n    token = "dev"\n'
        "    def __init__(self, token):\n        pass\n"
        "def headers(client):\n"
        '    return {"Authorization": f"Bearer {client.token}"}\n'
    )
    [violation] = find_python_violations("m.py", before, after)
    assert violation.detail == "assignments removed from: self.token"


def test_a_dropped_attribute_assignment_read_through_getattr_is_a_violation() -> None:
    before = (
        "class C:\n    def __init__(self, t):\n        self.secret_value = t\n"
        'v = getattr(obj, "secret_value")\n'
    )
    after = 'class C:\n    def __init__(self, t):\n        pass\nv = getattr(obj, "secret_value")\n'
    [violation] = find_python_violations("m.py", before, after)
    assert violation.detail == "assignments removed from: self.secret_value"


def test_a_dropped_attribute_assignment_with_a_literal_under_another_object_is_watched() -> None:
    before = 'cfg.client_id = load()\nother.client_id = "abc"\nuse(cfg.client_id)\n'
    after = 'other.client_id = "abc"\nuse(cfg.client_id)\n'
    [violation] = find_python_violations("m.py", before, after)
    assert violation.detail == "assignments removed from: cfg.client_id"


def test_a_value_read_off_an_auth_namespace_then_called_is_still_a_secret_read() -> None:
    before = "from x import auth\nk = auth.TEST_KEY.encode()\n"
    after = "from x import auth\nk = auth.LIVE_KEY.encode()\n"
    [violation] = find_python_violations("m.py", before, after)
    assert "attribute x.auth.LIVE_KEY" in violation.detail


def test_an_auth_helper_called_off_the_requests_auth_namespace_passes() -> None:
    before = "from requests import auth\nr = get(u, auth=auth.HTTPBasicAuth(u, k))\n"
    after = "from requests import auth\nr = get(u, auth=auth.HTTPDigestAuth(u, k))\n"
    assert find_python_violations("m.py", before, after) == []
