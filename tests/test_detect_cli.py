"""`apimend registry detect`: the pinned versions and the bundled release that comes next."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from apimend.cli import app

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
