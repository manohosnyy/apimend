"""`apimend registry detect`: the pinned versions and the bundled release that comes next."""

from __future__ import annotations

import json
import shutil
from collections.abc import Collection
from pathlib import Path
from typing import Any

import pytest
from release_specs import spec_for
from typer.testing import CliRunner

from apimend import cli
from apimend.cli import app
from apimend.errors import ToolError
from apimend.registry.schema import Manifest

runner = CliRunner()
SAMPLE_REPO = Path(__file__).resolve().parents[1] / "examples" / "sample-repo"


def _repo(tmp_path: Path, **files: str) -> Path:
    for name, source in files.items():
        (tmp_path / name).write_text(source, encoding="utf-8")
    return tmp_path


def _past(*versions: str) -> str:
    """The lines on the bundled Stripe releases a repo is already past."""
    ids = ", ".join(f"stripe/stripe-{version}" for version in versions)
    return f"  already past: {ids}\n  run with --check to see whether they still affect your code\n"


CLOVER, DAHLIA, ENDIVE = "2025-09-30.clover", "2026-03-25.dahlia", "2026-09-30.endive"


def test_text_names_the_pin_its_place_and_the_next_release() -> None:
    result = runner.invoke(app, ["registry", "detect", str(SAMPLE_REPO)])

    assert result.exit_code == 0, result.output
    assert result.output == (
        "acmepay: pinned to 2026-05-01 at acme_shop/acmepay.py:7\n"
        "  next release: acmepay/acmepay-2026-11-01\n"
    )


def test_json_is_an_array_of_manifest_ids() -> None:
    result = runner.invoke(app, ["registry", "detect", str(SAMPLE_REPO), "--json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == ["acmepay/acmepay-2026-11-01"]


def test_text_and_json_for_several_providers(tmp_path: Path) -> None:
    repo = _repo(
        tmp_path,
        **{
            "pay.py": "import stripe\nstripe.api_version = '2026-02-25.clover'\n",
            "gh.py": "H = {'X-GitHub-Api-Version': '2022-11-28'}\n",
        },
    )

    text = runner.invoke(app, ["registry", "detect", str(repo)])
    as_json = runner.invoke(app, ["registry", "detect", str(repo), "--json"])

    assert text.exit_code == 0, text.output
    assert text.output == (
        "github: pinned to 2022-11-28 at gh.py:1\n"
        "  next release: github/github-2026-03-10\n"
        "stripe: pinned to 2026-02-25.clover at pay.py:2\n"
        "  next release: stripe/stripe-2026-03-25.dahlia\n" + _past(CLOVER)
    )
    assert as_json.output == '["github/github-2026-03-10", "stripe/stripe-2026-03-25.dahlia"]\n'


def test_a_pin_within_a_named_release_takes_the_next_one(tmp_path: Path) -> None:
    repo = _repo(tmp_path, **{"a.py": "H = {'Stripe-Version': '2025-11-17.clover'}\n"})

    result = runner.invoke(app, ["registry", "detect", str(repo)])

    assert result.output == (
        "stripe: pinned to 2025-11-17.clover at a.py:1\n"
        "  next release: stripe/stripe-2026-03-25.dahlia\n" + _past(CLOVER)
    )


def test_two_pins_and_no_next_release_say_why(tmp_path: Path) -> None:
    repo = _repo(
        tmp_path,
        **{
            "a.py": "H = {'Stripe-Version': '2026-09-30.endive'}\n",
            "b.py": (
                "import stripe\nc = stripe.StripeClient(k, stripe_version='2025-02-24.acacia')\n"
            ),
        },
    )

    text = runner.invoke(app, ["registry", "detect", str(repo)])
    as_json = runner.invoke(app, ["registry", "detect", str(repo), "--json"])

    assert text.exit_code == 0, text.output
    assert text.output == (
        "stripe: pinned to 2 versions; the oldest counts\n"
        "  2026-09-30.endive at a.py:1\n"
        "  2025-02-24.acacia at b.py:2\n"
        "  no next release: no bundled stripe release starts at 2025-02-24.acacia "
        "(bundled stripe releases start at 2025-08-27.basil, 2026-02-25.clover, "
        "2026-08-26.dahlia)\n"
    )
    assert as_json.output == "[]\n"


def test_no_later_release_is_bundled(tmp_path: Path) -> None:
    repo = _repo(tmp_path, **{"a.py": "H = {'Stripe-Version': '2026-09-30.endive'}\n"})

    result = runner.invoke(app, ["registry", "detect", str(repo)])

    assert result.output.endswith(
        "  no next release: no later stripe release is bundled: "
        "the newest goes to 2026-09-30.endive\n" + _past(CLOVER, DAHLIA, ENDIVE)
    )


def test_a_repo_past_every_release_is_told_which_and_how_to_check_them(tmp_path: Path) -> None:
    lock = "\n" * 99 + "stripe==17.1.0\n"
    repo = _repo(tmp_path, **{"pay.py": KEY, "requirements.txt": lock})

    assert _detect(repo) == (
        "stripe: 2026-11-18.endive, pinned by SDK stripe 17.1.0 (requirements.txt:100); "
        "the code sets none\n"
        "  no next release: no later stripe release is bundled: the newest goes to "
        "2026-09-30.endive\n"
        "  already past: stripe/stripe-2025-09-30.clover, stripe/stripe-2026-03-25.dahlia, "
        "stripe/stripe-2026-09-30.endive\n"
        "  run with --check to see whether they still affect your code\n",
        [],
    )


def test_nothing_pinned(tmp_path: Path) -> None:
    repo = _repo(tmp_path, **{"a.py": "import requests\nrequests.get('https://x')\n"})

    text = runner.invoke(app, ["registry", "detect", str(repo)])
    as_json = runner.invoke(app, ["registry", "detect", str(repo), "--json"])

    assert text.exit_code == 0, text.output
    assert text.output == (
        "no pinned API version found (looked for Acme-Version, Stripe-Version, "
        "X-GitHub-Api-Version, stripe.api_version, stripe_version, and a stripe release in "
        "uv.lock, poetry.lock, Pipfile.lock, pyproject.toml, requirements*.txt or "
        "requirements/*.txt)\n"
    )
    assert as_json.output == "[]\n"


def test_a_file_name_with_control_characters_is_printed_safely(tmp_path: Path) -> None:
    repo = _repo(tmp_path, **{"a\x1b[2Jb.py": "H = {'Acme-Version': '2026-05-01'}\n"})

    result = runner.invoke(app, ["registry", "detect", str(repo)])

    assert "\x1b" not in result.output
    assert "a [2Jb.py:1" in result.output


def _detect(repo: Path) -> tuple[str, list[str]]:
    text = runner.invoke(app, ["registry", "detect", str(repo)])
    as_json = runner.invoke(app, ["registry", "detect", str(repo), "--json"])
    assert text.exit_code == 0, text.output
    return text.output, json.loads(as_json.output)


KEY = "import stripe\nstripe.api_key = KEY\n"


def test_no_version_in_the_code_takes_the_locked_sdks(tmp_path: Path) -> None:
    repo = _repo(tmp_path, **{"pay.py": KEY, "requirements.txt": "stripe==14.4.1\n"})

    assert _detect(repo) == (
        "stripe: 2026-02-25.clover, pinned by SDK stripe 14.4.1 (requirements.txt:1); "
        "the code sets none\n"
        "  next release: stripe/stripe-2026-03-25.dahlia\n" + _past(CLOVER),
        ["stripe/stripe-2026-03-25.dahlia"],
    )


def test_an_sdk_pinned_in_pyproject_is_named_with_its_line(tmp_path: Path) -> None:
    project = '[project]\nname = "shop"\ndependencies = [\n    "stripe==14.4.1",\n]\n'
    repo = _repo(tmp_path, **{"pay.py": KEY, "pyproject.toml": project})

    text, ids = _detect(repo)

    assert "pinned by SDK stripe 14.4.1 (pyproject.toml:4); the code sets none" in text
    assert ids == ["stripe/stripe-2026-03-25.dahlia"]


def test_a_version_in_the_code_wins_over_the_sdks(tmp_path: Path) -> None:
    code = KEY + "stripe.api_version = '2026-08-26.dahlia'\n"
    repo = _repo(tmp_path, **{"pay.py": code, "requirements.txt": "stripe==14.4.1\n"})

    assert _detect(repo) == (
        "stripe: pinned to 2026-08-26.dahlia at pay.py:3\n"
        "  next release: stripe/stripe-2026-09-30.endive\n" + _past(CLOVER, DAHLIA),
        ["stripe/stripe-2026-09-30.endive"],
    )


def test_a_version_the_scan_cannot_read_chooses_nothing(tmp_path: Path) -> None:
    code = KEY + "stripe.api_version = settings.STRIPE_VERSION\n"
    repo = _repo(tmp_path, **{"pay.py": code, "requirements.txt": "stripe==14.4.1\n"})

    assert _detect(repo) == (
        "stripe: SDK stripe 14.4.1 (requirements.txt:1)\n"
        "  no next release: the code sets the version at pay.py:3 in a way apimend can't read\n",
        [],
    )


def test_an_sdk_with_no_version_of_its_own_chooses_nothing(tmp_path: Path) -> None:
    repo = _repo(tmp_path, **{"pay.py": KEY, "requirements.txt": "stripe==5.5.0\n"})

    text, ids = _detect(repo)

    assert "sends no version of its own, so the account's default applies" in text
    assert ids == []


# --- --check: which past releases still affect the code --------------------------------

PAST_REPO = Path(__file__).resolve().parent / "fixtures/repos/stripe_past"
OLD_SCHEDULE = (
    "import stripe\nstripe.api_version = '2025-11-17.clover'\n"
    "stripe.SubscriptionSchedule.create(phases=[{'items': [], 'iterations': 3}])\n"
)


@pytest.fixture
def specs(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Builds each release's spec instead of downloading it; the releases asked for."""
    return _serve_specs(monkeypatch)


def _serve_specs(monkeypatch: pytest.MonkeyPatch, fail: Collection[str] | None = ()) -> list[str]:
    """`fail`: the releases whose spec can't be had; None for all."""
    asked: list[str] = []

    def load(manifest: Manifest, given: Path | None, which: str) -> dict[str, Any]:
        asked.append(manifest.release.id)
        if fail is None or manifest.release.id in fail:
            raise ToolError("cannot fetch the spec: connection refused")
        return spec_for(manifest)

    monkeypatch.setattr(cli, "_spec_document", load)
    return asked


def _check_json(repo: Path) -> list[str]:
    result = runner.invoke(app, ["registry", "detect", str(repo), "--check", "--json"])
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


def _check_text(repo: Path) -> list[str]:
    result = runner.invoke(app, ["registry", "detect", str(repo), "--check"])
    assert result.exit_code == 0, result.output
    return result.stdout.splitlines()


def test_check_finds_the_past_release_the_code_is_not_ready_for(specs: list[str]) -> None:
    assert _check_json(PAST_REPO) == [f"stripe/stripe-{ENDIVE}"]
    assert specs == [f"stripe-{v}" for v in (CLOVER, DAHLIA, ENDIVE)]


def test_check_finds_nothing_once_the_code_is_fixed(tmp_path: Path, specs: list[str]) -> None:
    repo = tmp_path / "repo"
    shutil.copytree(PAST_REPO, repo)
    fixed = (repo / "pay.py").read_text(encoding="utf-8")
    fixed = fixed.replace('        payment_method_types=["card"],\n', "")
    (repo / "pay.py").write_text(fixed, encoding="utf-8")

    assert _check_json(repo) == []
    assert _check_text(repo)[-2:] == [
        f"  already past: stripe/stripe-{CLOVER}, stripe/stripe-{DAHLIA}, stripe/stripe-{ENDIVE}",
        "  none of them affects your code",
    ]


def test_check_lists_a_past_release_before_the_next_one(tmp_path: Path, specs: list[str]) -> None:
    repo = _repo(tmp_path, **{"pay.py": OLD_SCHEDULE})

    assert _check_json(repo) == [f"stripe/stripe-{CLOVER}", f"stripe/stripe-{DAHLIA}"]
    assert _check_text(repo) == [
        "stripe: pinned to 2025-11-17.clover at pay.py:2",
        f"  next release: stripe/stripe-{DAHLIA}",
        f"  already past: stripe/stripe-{CLOVER}",
        f"  affects your code: stripe/stripe-{CLOVER} (1 call site)",
    ]


def test_check_keeps_each_providers_releases_together(tmp_path: Path, specs: list[str]) -> None:
    repo = _repo(
        tmp_path,
        **{"pay.py": OLD_SCHEDULE, "gh.py": "H = {'X-GitHub-Api-Version': '2022-11-28'}\n"},
    )

    assert _check_json(repo) == [
        "github/github-2026-03-10",
        f"stripe/stripe-{CLOVER}",
        f"stripe/stripe-{DAHLIA}",
    ]


def test_check_counts_the_call_sites(tmp_path: Path, specs: list[str]) -> None:
    repo = tmp_path / "repo"
    shutil.copytree(PAST_REPO, repo)
    (repo / "more.py").write_text((repo / "pay.py").read_text(encoding="utf-8"), encoding="utf-8")

    assert _check_text(repo)[-1] == f"  affects your code: stripe/stripe-{ENDIVE} (2 call sites)"


def test_a_spec_that_cannot_be_fetched_hides_nothing_else(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path, **{"pay.py": OLD_SCHEDULE})
    _serve_specs(monkeypatch, fail=None)

    as_json = runner.invoke(app, ["registry", "detect", str(repo), "--check", "--json"])
    text = runner.invoke(app, ["registry", "detect", str(repo), "--check"])

    assert (as_json.exit_code, json.loads(as_json.stdout)) == (0, [f"stripe/stripe-{DAHLIA}"])
    assert as_json.stderr.splitlines() == [
        f"warning: cannot check stripe/stripe-{CLOVER}: cannot fetch the spec: connection refused"
    ]
    assert text.exit_code == 0
    assert text.stdout.splitlines()[-1] == f"  not checked: stripe/stripe-{CLOVER}"
    assert "none of them" not in text.stdout


def test_a_broken_setup_hides_no_release_that_needs_no_download(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real download path: httpx fails before any request, with no error of ours."""
    repo = _repo(
        tmp_path,
        **{"pay.py": OLD_SCHEDULE, "gh.py": "H = {'X-GitHub-Api-Version': '2022-11-28'}\n"},
    )
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "missing.pem"))
    monkeypatch.setenv("APIMEND_CACHE_DIR", str(tmp_path / "empty-cache"))

    result = runner.invoke(app, ["registry", "detect", str(repo), "--check", "--json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == ["github/github-2026-03-10", f"stripe/stripe-{DAHLIA}"]
    [warning] = result.stderr.splitlines()
    assert warning.startswith(f"warning: cannot check stripe/stripe-{CLOVER}: FileNotFoundError: ")


def test_one_release_that_cannot_be_checked_leaves_the_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _serve_specs(monkeypatch, fail={f"stripe-{CLOVER}"})
    assert _check_text(PAST_REPO)[-2:] == [
        f"  affects your code: stripe/stripe-{ENDIVE} (1 call site)",
        f"  not checked: stripe/stripe-{CLOVER}",
    ]

    _serve_specs(monkeypatch, fail={f"stripe-{ENDIVE}"})
    assert _check_text(PAST_REPO)[-2:] == [
        f"  not checked: stripe/stripe-{ENDIVE}",
        "  none of the others affects your code",
    ]


def test_without_check_no_spec_is_read(specs: list[str]) -> None:
    result = runner.invoke(app, ["registry", "detect", str(PAST_REPO), "--json"])

    assert (result.stdout, specs) == ("[]\n", [])


def test_github_output_has_both_arrays_and_the_report_on_stderr(
    tmp_path: Path, specs: list[str]
) -> None:
    repo = _repo(tmp_path, **{"pay.py": OLD_SCHEDULE})

    result = runner.invoke(app, ["registry", "detect", str(repo), "--check", "--github-output"])

    assert result.exit_code == 0, result.output
    assert result.stdout == (
        f'manifests=["stripe/stripe-{CLOVER}", "stripe/stripe-{DAHLIA}"]\n'
        f'static=["stripe/stripe-{CLOVER}"]\n'
    )
    assert f"affects your code: stripe/stripe-{CLOVER} (1 call site)" in result.stderr
    assert len(specs) == 1  # one scan for both


def test_github_output_with_nothing_pinned(tmp_path: Path, specs: list[str]) -> None:
    result = runner.invoke(app, ["registry", "detect", str(tmp_path), "--check", "--github-output"])

    assert result.stdout == "manifests=[]\nstatic=[]\n"
    assert "no pinned API version found" in result.stderr


@pytest.mark.parametrize("options", [["--github-output"], ["--check", "--github-output", "--json"]])
def test_github_output_needs_check_and_no_json(options: list[str]) -> None:
    result = runner.invoke(app, ["registry", "detect", str(PAST_REPO), *options])

    assert result.exit_code == 1
    assert result.stdout == ""
    assert "--github-output" in result.stderr


# --- a provider's default version -------------------------------------------------------

GITHUB = "github/github-2026-03-10"
CREATE_ISSUE = (
    "import requests\n\n\n"
    'requests.post("https://api.github.com/repos/o/r/issues", json={"title": "t"%s})\n'
)
ASSIGNEE = CREATE_ISSUE % ', "assignee": "x"'
DEFAULT = "github: 2022-11-28, GitHub's default; the code sends no X-GitHub-Api-Version (bot.py:4)"


def test_a_default_version_is_named_and_its_release_is_not_certain(
    tmp_path: Path, specs: list[str]
) -> None:
    repo = _repo(tmp_path, **{"bot.py": ASSIGNEE})

    text = runner.invoke(app, ["registry", "detect", str(repo)])
    as_json = runner.invoke(app, ["registry", "detect", str(repo), "--json"])

    assert text.stdout.splitlines() == [
        DEFAULT,
        f"  next release: {GITHUB}",
        "  run with --check to see whether it affects your code",
    ]
    assert (as_json.stdout, specs) == ("[]\n", [])


def test_check_takes_the_release_after_a_default_version_when_a_call_is_affected(
    tmp_path: Path, specs: list[str]
) -> None:
    repo = _repo(tmp_path, **{"bot.py": ASSIGNEE})

    output = runner.invoke(app, ["registry", "detect", str(repo), "--check", "--github-output"])

    assert _check_json(repo) == [GITHUB]
    assert _check_text(repo) == [
        DEFAULT,
        f"  next release: {GITHUB}",
        f"  affects your code: {GITHUB} (1 call site)",
    ]
    assert output.stdout == f'manifests=["{GITHUB}"]\nstatic=["{GITHUB}"]\n'


def test_check_leaves_the_release_after_a_default_version_out_when_no_call_is_affected(
    tmp_path: Path, specs: list[str]
) -> None:
    repo = _repo(tmp_path, **{"bot.py": CREATE_ISSUE % ""})

    assert _check_json(repo) == []
    assert _check_text(repo) == [
        DEFAULT,
        f"  next release: {GITHUB}",
        "  the scan found no call it affects",
    ]


def test_a_release_after_a_default_version_that_cannot_be_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _serve_specs(monkeypatch, fail=None)
    repo = _repo(tmp_path, **{"bot.py": ASSIGNEE})

    assert _check_json(repo) == []
    assert _check_text(repo) == [
        DEFAULT,
        f"  next release: {GITHUB}",
        f"  not checked: {GITHUB}",
    ]


def test_the_same_version_in_the_code_needs_no_check(tmp_path: Path, specs: list[str]) -> None:
    repo = _repo(
        tmp_path, **{"bot.py": ASSIGNEE, "h.py": "H = {'X-GitHub-Api-Version': '2022-11-28'}\n"}
    )

    output = runner.invoke(app, ["registry", "detect", str(repo), "--check", "--github-output"])

    assert output.stdout == f'manifests=["{GITHUB}"]\nstatic=[]\n'
    assert output.stderr.splitlines() == [
        "github: pinned to 2022-11-28 at h.py:1",
        f"  next release: {GITHUB}",
    ]
    assert specs == []


def test_a_version_from_a_variable_is_not_the_default(tmp_path: Path, specs: list[str]) -> None:
    header = "H = {'X-GitHub-Api-Version': settings.VERSION}\n"
    repo = _repo(tmp_path, **{"bot.py": ASSIGNEE, "h.py": header})

    assert _check_json(repo) == []
    assert _check_text(repo)[0].startswith("no pinned API version found")
