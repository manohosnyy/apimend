from __future__ import annotations

import pytest

from apimend.errors import SecretGuardError
from apimend.tools.secret_guard import ensure_safe, find_violations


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
