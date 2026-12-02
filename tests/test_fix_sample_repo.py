"""S2 acceptance: `apimend fix --local` on a git copy of the sample repo."""

from __future__ import annotations

import asyncio
from pathlib import Path

from typer.testing import CliRunner, Result

from apimend.cli import app
from apimend.tools.sandbox import run_git

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "src/apimend/registry/providers/acmepay/acmepay-2026-11-01.yaml"
OLD_SPEC = ROOT / "tests/fixtures/acmepay/openapi-2026-05-01.json"
NEW_SPEC = ROOT / "tests/fixtures/acmepay/openapi-2026-11-01.json"
BRANCH = "apimend/acmepay-2026-11-01"

runner = CliRunner()


def _fix(repo: Path, python: Path, report: Path, *, manifest: Path = MANIFEST) -> Result:
    return runner.invoke(
        app,
        [
            "fix",
            str(repo),
            "--local",
            "--manifest",
            str(manifest),
            "--spec",
            str(OLD_SPEC),
            "--to-spec",
            str(NEW_SPEC),
            "--python",
            str(python),
            "--report",
            str(report),
        ],
    )


def _git(repo: Path, *args: str) -> str:
    return asyncio.run(run_git(list(args), cwd=repo))


def test_fix_rewrites_all_sites_and_verifies_against_the_new_spec(
    sample_git_repo: Path, sample_python: Path, tmp_path: Path
) -> None:
    report = tmp_path / "apimend-report.md"

    result = _fix(sample_git_repo, sample_python, report)

    assert result.exit_code == 0, result.stderr + result.stdout
    assert result.stdout.startswith("Verified: 3 call sites rewritten in 2 files.")
    assert BRANCH in result.stdout
    changed = _git(sample_git_repo, "diff", "--name-only", "main", BRANCH).split()
    assert changed == ["acme_shop/billing.py", "acme_shop/checkout.py"]
    diff = _git(sample_git_repo, "diff", "main", BRANCH)
    assert diff.count('+            "payment_method": source,') == 1
    assert '"source":' not in "".join(ln for ln in diff.splitlines() if ln.startswith("+"))
    text = report.read_text(encoding="utf-8")
    assert "| tests | passed |" in text
    assert "| contract | passed |" in text
    worktrees = _git(sample_git_repo, "worktree", "list").strip().splitlines()
    assert len(worktrees) == 1


def test_fix_with_a_wrong_rename_is_not_verified(
    sample_git_repo: Path, sample_python: Path, tmp_path: Path
) -> None:
    manifest = tmp_path / "wrong.yaml"
    manifest.write_text(
        MANIFEST.read_text().replace("to: /payment_method", "to: /payment_methods"),
        encoding="utf-8",
    )
    report = tmp_path / "apimend-report.md"

    result = _fix(sample_git_repo, sample_python, report, manifest=manifest)

    assert result.exit_code == 1
    assert result.stdout.startswith("Not verified: contract. No branch created.")
    assert _git(sample_git_repo, "branch", "--list", BRANCH).strip() == ""
    text = report.read_text(encoding="utf-8")
    assert "'payment_methods' was unexpected" in text
    assert "| tests | passed |" in text


def test_fix_leaves_the_users_working_tree_alone(
    sample_git_repo: Path, sample_python: Path, tmp_path: Path
) -> None:
    readme = sample_git_repo / "README.md"
    readme.write_text(readme.read_text() + "\nlocal edit\n", encoding="utf-8")

    result = _fix(sample_git_repo, sample_python, tmp_path / "r.md")

    assert result.exit_code == 0, result.stderr + result.stdout
    assert readme.read_text().endswith("\nlocal edit\n")
    assert _git(sample_git_repo, "rev-parse", "--abbrev-ref", "HEAD").strip() == "main"
    assert '"source": source' in (sample_git_repo / "acme_shop" / "billing.py").read_text()
    assert "README.md" not in _git(sample_git_repo, "diff", "--name-only", "main", BRANCH)


def test_fix_refuses_to_overwrite_an_existing_branch(
    sample_git_repo: Path, sample_python: Path, tmp_path: Path
) -> None:
    _git(sample_git_repo, "branch", BRANCH)
    before = _git(sample_git_repo, "rev-parse", BRANCH)

    result = _fix(sample_git_repo, sample_python, tmp_path / "r.md")

    assert result.exit_code == 1
    assert "already exists" in result.stderr
    assert _git(sample_git_repo, "rev-parse", BRANCH) == before


def test_fix_with_no_affected_sites_does_nothing(tmp_path: Path, sample_python: Path) -> None:
    repo = tmp_path / "empty"
    repo.mkdir()
    (repo / "app.py").write_text("X = 1\n", encoding="utf-8")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "i")
    report = tmp_path / "r.md"

    result = _fix(repo, sample_python, report)

    assert result.exit_code == 0, result.stderr
    assert result.stdout.startswith("No affected call sites; nothing to fix.")
    assert "Nothing to fix" in report.read_text(encoding="utf-8")
