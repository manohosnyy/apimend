"""Command-line entry point: `apimend scan | fix | run | registry draft | check | detect`."""

from __future__ import annotations

import asyncio
import json
import os
import re
import tempfile
from collections import Counter
from collections.abc import Generator, Mapping, Sequence
from contextlib import contextmanager, suppress
from datetime import date
from pathlib import Path
from typing import Annotated, Any, Literal

import httpx
import typer
from pydantic import ValidationError

from apimend import __version__
from apimend.agents.analyst import LLMAnalyst
from apimend.agents.base import RunBudget, build_model, resolve_model
from apimend.agents.repo_tools import sanitize
from apimend.agents.watcher import LLMWatcher
from apimend.config import CONFIG_FILE, ApimendConfig, find_config, load_config
from apimend.errors import ApimendError, ConfigError, ManifestError, MemoryStoreError, PlanRefused
from apimend.log import configure_logging
from apimend.memory.local_store import LocalStore
from apimend.models import LearnedRule, RunState, WritePlan
from apimend.models.write_plan import RespondPlan, parse_plan
from apimend.orchestrator import demo as demo_run
from apimend.orchestrator.drafting import (
    draft_path,
    draft_release,
    refuse_existing,
    write_manifest,
)
from apimend.orchestrator.github_run import (
    GitHubTarget,
    RunResult,
    checkout_location,
    prepare_run,
    run_github,
)
from apimend.orchestrator.interface import Analyst
from apimend.orchestrator.pipeline import FixResult
from apimend.orchestrator.pipeline import fix as run_fix
from apimend.orchestrator.pipeline import scan as run_scan
from apimend.orchestrator.policy import unfollowed_in
from apimend.orchestrator.publish import PublishContext, publish_plan
from apimend.orchestrator.release_check import affected_sites
from apimend.orchestrator.respond import no_reply_plan, prepare_respond, respond_github
from apimend.orchestrator.respond_checks import RespondResult, screen_event
from apimend.orchestrator.respond_publish import RespondContext, publish_respond
from apimend.orchestrator.run_types import AnalysisMode
from apimend.orchestrator.stages import build_stages
from apimend.registry.ci import check_registry
from apimend.registry.json_schema import schema_text
from apimend.registry.kinds import load_kinds
from apimend.registry.loader import (
    load_manifest,
    registry_ids,
    registry_manifests,
    resolve_manifest,
)
from apimend.registry.schema import Manifest
from apimend.registry.sdk_pins import load_sdk_pins
from apimend.report import (
    not_an_all_clear,
    render_opened,
    render_report,
    render_summary,
    unfinished_check,
)
from apimend.tools import sandbox
from apimend.tools.checks import find_python
from apimend.tools.github import GitHubClient
from apimend.tools.openapi_spec import SpecIndex, load_spec_document
from apimend.tools.pinned_versions import BundledRelease, Detection
from apimend.tools.pinned_versions import detect as detect_releases
from apimend.tools.sandbox import ENV_ALLOWLIST
from apimend.tools.sources import (
    Fetcher,
    fetch_pinned_spec,
    parse_version_arg,
    provider_source,
)

app = typer.Typer(
    name="apimend",
    help="Dependabot for APIs: turn API changes into verified pull requests.",
    no_args_is_help=True,
    add_completion=False,
    pretty_exceptions_enable=False,
)

registry_app = typer.Typer(no_args_is_help=True, help="Draft and check migration manifests.")
app.add_typer(registry_app, name="registry")

RepoArg = Annotated[
    Path,
    typer.Argument(
        exists=True,
        file_okay=False,
        dir_okay=True,
        resolve_path=True,
        help="Path to the consumer repository.",
    ),
]

ManifestOpt = Annotated[
    str,
    typer.Option(
        "--manifest",
        help=(
            "Migration manifest: a YAML file, or a registry id such as "
            "github/github-2026-03-10 (see apimend registry list)."
        ),
    ),
]
SpecOpt = Annotated[
    Path | None,
    typer.Option(
        "--spec",
        exists=True,
        file_okay=True,
        dir_okay=False,
        resolve_path=True,
        help="OpenAPI spec (JSON or YAML) of the manifest's from_version "
        "(default: the spec the manifest pins).",
    ),
]
ToSpecOpt = Annotated[
    Path | None,
    typer.Option(
        "--to-spec",
        exists=True,
        file_okay=True,
        dir_okay=False,
        resolve_path=True,
        help="OpenAPI spec (JSON or YAML) of the manifest's to_version "
        "(default: the spec the manifest pins).",
    ),
]


def _spec_document(
    manifest: Manifest, given: Path | None, which: Literal["from", "to"]
) -> dict[str, Any]:
    """The spec file if given; else the spec the manifest pins, fetched (cached and
    sha256-checked); else a `ConfigError` naming the flag to pass."""
    if given is not None:
        return load_spec_document(given)
    release = manifest.release
    pin, version = (
        (release.from_spec, release.from_version)
        if which == "from"
        else (release.to_spec, release.to_version)
    )
    if pin is None:
        flag = "--spec" if which == "from" else "--to-spec"
        raise ConfigError(f"{flag} is required: the manifest does not pin its {which}_version spec")
    fetcher = Fetcher(transport=_sources_transport())
    path = asyncio.run(
        fetch_pinned_spec(
            fetcher, pin.url, pin.sha256, provider=manifest.provider.id, version=version
        )
    )
    return load_spec_document(path)


@contextmanager
def _user_errors() -> Generator[None, None, None]:
    """Turn apimend errors into a one-line message on stderr and exit code 1."""
    try:
        yield
    except ApimendError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from exc


def _print_version(value: bool) -> None:
    if value:
        typer.echo(f"apimend {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    version: Annotated[
        bool,
        typer.Option(
            "--version",
            callback=_print_version,
            is_eager=True,
            help="Show the version and exit.",
        ),
    ] = False,
    log_level: Annotated[
        str, typer.Option(help="Log level: debug, info, warning or error.")
    ] = "warning",
    log_json: Annotated[bool, typer.Option(help="Write logs to stderr as JSON lines.")] = False,
) -> None:
    """Dependabot for APIs: turn API changes into verified pull requests."""
    # pydantic-ai prints a promotional banner on a terminal; keep stderr for apimend.
    os.environ.setdefault("PYDANTIC_AI_NO_BANNER", "1")
    with _user_errors():
        configure_logging(log_level, json_output=log_json)


def _render_table(state: RunState) -> str:
    impacts = {report.change_id: report for report in state.impacts}
    lines: list[str] = []
    total = 0
    for event in state.events:
        header = f"{event.change_id}  {event.operation}  fixability={event.fixability}"
        if event.sunset_at:
            header += f"  sunset={event.sunset_at.isoformat()}"
        lines.append(header)
        report = impacts.get(event.change_id)
        sites = report.call_sites if report else []
        total += len(sites)
        lines.extend(f"  note: {note}" for note in (report.notes if report else []))
        if not sites:
            lines.append("  (no affected call sites)")
        locations = [f"{s.file}:{s.line}:{s.column}" for s in sites]
        loc_width = max(map(len, locations), default=0)
        client_width = max((len(s.client) for s in sites), default=0)
        for location, site in zip(locations, sites, strict=True):
            row = f"  {location:<{loc_width}}  {site.client:<{client_width}}  {site.operation}"
            if site.found_by == "llm":
                lines.append(f"{row}  confidence={site.confidence:.2f} (llm)")
                if site.reasoning:
                    lines.append(f"    why: {site.reasoning}")
            else:
                lines.append(row)
    noun = "change" if len(state.events) == 1 else "changes"
    site_noun = "call site" if total == 1 else "call sites"
    lines.append(f"{total} affected {site_noun} across {len(state.events)} {noun}.")
    return "\n".join(lines)


def _llm_off_note(repo: Path, command: str = "scan") -> str:
    what, whose = ("analysis", "scanned") if command == "scan" else ("fixes", "fixed")
    if (repo / CONFIG_FILE).is_file():
        return (
            f"note: LLM {what} off: {command} never takes a model or budget from the {whose} "
            f"repo's {CONFIG_FILE}; pass --model or --config"
        )
    return f"note: LLM {what} off: no model chosen; pass --model or --config"


def _cost_line(budget: RunBudget) -> str:
    cost = f"LLM cost: ${budget.spent:.4f}"
    if budget.unpriced_runs:
        cost += f" ({_plural(budget.unpriced_runs, 'unpriced run')})"
    return cost


@app.command()
def scan(
    repo: RepoArg,
    manifest: ManifestOpt,
    spec: SpecOpt = None,
    json_output: Annotated[
        bool, typer.Option("--json", help="Print the run state as JSON instead of a table.")
    ] = False,
    model: Annotated[
        str | None,
        typer.Option(
            "--model",
            metavar="PROVIDER:MODEL",
            help="Model for the LLM Analyst (default: models.analyst or models.default).",
        ),
    ] = None,
    static: Annotated[
        bool, typer.Option("--static", help="Use only the deterministic analysis, no model.")
    ] = False,
    config: Annotated[
        Path | None,
        typer.Option(help="Your config file for models.analyst / models.default and budget."),
    ] = None,
    max_cost: Annotated[
        float | None,
        typer.Option(
            "--max-cost", min=0, help="LLM budget in USD (default: the config's, else 2.00)."
        ),
    ] = None,
) -> None:
    """Find call sites affected by API changes. Makes no edits.

    The LLM Analyst runs only with --model or --config: the scanned repo's own
    .apimend.yml never chooses a model or a budget, so it can't spend your credits.
    """
    with _user_errors():
        if model is not None and static:
            raise ConfigError("--model and --static cannot be used together")
        manifest_doc = load_manifest(resolve_manifest(manifest))
        spec_index = SpecIndex.from_document(_spec_document(manifest_doc, spec, "from"))
        analyst: Analyst | None = None
        budget: RunBudget | None = None
        if not static:
            settings = find_config(repo, config) if config is not None else ApimendConfig()
            chosen = resolve_model("analyst", settings, override=model)
            if chosen is None:
                typer.echo(_llm_off_note(repo), err=True)
            else:
                limit = settings.budget.max_llm_cost_per_run if max_cost is None else max_cost
                budget = RunBudget(limit, settings.budget.max_llm_minutes_per_run)
                analyst = LLMAnalyst(spec_index, model=build_model(chosen), budget=budget)
        state = asyncio.run(run_scan(repo, manifest_doc, spec_index, analyst=analyst))
        if json_output:
            typer.echo(state.model_dump_json(indent=2))
            return
        typer.echo(_render_table(state))
        if budget is not None:
            typer.echo(_cost_line(budget))


_OWN_CREDENTIALS = frozenset({"GITHUB_TOKEN", "GH_TOKEN"})
_OWN_PREFIXES = ("ACTIONS_", "APIMEND_GITHUB_")
# Names that would send apimend's GitHub or network traffic somewhere else.
_REDIRECT_PREFIXES = ("GITHUB_", "RUNNER_")
# Names that would change which code git or the dynamic loader runs for apimend itself.
_LOADER_PREFIXES = ("GIT_", "LD_", "DYLD_")
_REDIRECT_NAMES = frozenset(
    {
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
    }
)


_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _load_model_env() -> frozenset[str]:
    """`APIMEND_MODEL_ENV_FILE` (the Action's `model-env` input): `NAME=value` lines, read
    and deleted before any test of the repo runs, then set in this process only. The repo's
    tests can read their parent's starting environment (/proc/<ppid>/environ) but not
    what it set later, and the sandbox gives them only `ENV_ALLOWLIST`. Blank lines and
    `#` comments are skipped. Returns the names loaded. Errors never quote a value."""
    path_text = os.environ.get("APIMEND_MODEL_ENV_FILE")
    if not path_text:
        return frozenset()
    path = Path(path_text)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"cannot read APIMEND_MODEL_ENV_FILE {path}: {exc.strerror}") from exc
    finally:
        with suppress(OSError):
            path.unlink()
    loaded: dict[str, str] = {}
    for number, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        name, sep, value = line.partition("=")
        name = name.strip()
        if not sep or not _ENV_NAME.fullmatch(name):
            raise ConfigError(f"model-env: line {number} is not NAME=value")
        if name in ENV_ALLOWLIST:
            raise ConfigError(f"model-env: {name} reaches the repo's tests")
        # A secret spanning lines yields name-shaped fragments: messages quote only names
        # from fixed lists, else the line number.
        if name in _OWN_CREDENTIALS:
            raise ConfigError(f"model-env: {name} holds apimend's own credentials")
        if name.startswith("APIMEND_"):
            raise ConfigError(f"model-env: line {number} names an APIMEND_ setting")
        if name.startswith(_OWN_PREFIXES):
            raise ConfigError(f"model-env: line {number} names an ACTIONS_ variable")
        if name.upper() in _REDIRECT_NAMES or name.startswith(_REDIRECT_PREFIXES):
            raise ConfigError(
                f"model-env: line {number} names a variable that would redirect "
                "apimend's GitHub or network traffic"
            )
        if name.upper().startswith(_LOADER_PREFIXES):
            raise ConfigError(f"model-env: line {number} names a GIT_, LD_ or DYLD_ variable")
        if not value:
            raise ConfigError(
                f"model-env: line {number} has an empty value (is the secret or variable set?)"
            )
        loaded[name] = value
    os.environ.update(loaded)
    return frozenset(loaded)


def _passed_env(names: list[str] | None, model_env: frozenset[str] = frozenset()) -> dict[str, str]:
    test_env: dict[str, str] = {}
    for name in names or []:
        if name in _OWN_CREDENTIALS or name.startswith(_OWN_PREFIXES) or name in model_env:
            raise ConfigError(f"--pass-env: {name} holds apimend's own credentials")
        if name not in os.environ:
            raise ConfigError(f"--pass-env: environment variable {name} is not set")
        test_env[name] = os.environ[name]
    return test_env


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def _fix_summary(result: FixResult, report: Path) -> tuple[str, int]:
    state = result.state
    if not state.plans:
        handlers = _plural(len(unfollowed_in(state)), "handler reference")
        if why := not_an_all_clear(state, handlers):  # a person has to look
            return (
                f"Not fixed: no call sites found, but {why}. No branch created. Report: {report}",
                1,
            )
        return f"No affected call sites; nothing to fix. Report: {report}", 0
    unfinished = unfinished_check(state).capitalize()
    missing = f" {unfinished}, so an affected call may be missing." if unfinished else ""
    if state.verification is None or state.patch is None:
        return (
            f"Not fixed: no call site could be rewritten automatically.{missing} "
            f"No branch created. Report: {report}",
            1,
        )
    outcomes = state.patch.outcomes
    applied = sum(o.status == "applied" for o in outcomes)
    manual = sum(o.status == "unresolved" for o in outcomes)
    if state.verification.passed and result.commit_error:
        return (
            f"Verified, but the branch was not created: {result.commit_error}.{missing} "
            f"Report: {report}",
            1,
        )
    if not state.verification.passed or result.branch is None or result.commit is None:
        failed = [c.name for c in state.verification.checks if c.status in ("failed", "error")]
        return (
            f"Not verified: {', '.join(failed) or 'incomplete checks'}.{missing} "
            f"No branch created. Report: {report}",
            1,
        )
    line = (
        f"Verified: {_plural(applied, 'call site')} rewritten in "
        f"{_plural(len(state.patch.files), 'file')}."
    )
    if manual:
        line += f" {_plural(manual, 'call site')} need a manual fix."
    line += f"{missing} Branch {result.branch} ({result.commit[:12]}). Report: {report}"
    return line, 0


@app.command()
def fix(
    repo: RepoArg,
    manifest: ManifestOpt,
    spec: SpecOpt = None,
    to_spec: ToSpecOpt = None,
    local: Annotated[
        bool, typer.Option("--local", help="Commit a local branch instead of opening a PR.")
    ] = False,
    python: Annotated[
        Path | None,
        typer.Option(help="Interpreter for the repo's tests (default: <repo>/.venv)."),
    ] = None,
    branch: Annotated[
        str | None, typer.Option(help="Branch name (default: apimend/<release-id>).")
    ] = None,
    report: Annotated[Path, typer.Option(help="Where to write the Markdown report.")] = Path(
        "apimend-report.md"
    ),
    pass_env: Annotated[
        list[str] | None,
        typer.Option(
            "--pass-env",
            metavar="NAME",
            help="Pass this environment variable to the repo's tests (repeatable).",
        ),
    ] = None,
    model: Annotated[
        str | None,
        typer.Option(
            "--model",
            metavar="PROVIDER:MODEL",
            help="Model for every LLM role (default: models.<role> or models.default).",
        ),
    ] = None,
    static: Annotated[
        bool, typer.Option("--static", help="Use only the deterministic pipeline, no model.")
    ] = False,
    config: Annotated[
        Path | None,
        typer.Option(help="Your config file for models, budget and conventions."),
    ] = None,
    max_cost: Annotated[
        float | None,
        typer.Option(
            "--max-cost", min=0, help="LLM budget in USD (default: the config's, else 2.00)."
        ),
    ] = None,
) -> None:
    """Fix affected call sites, verify them against the new spec, commit a branch.

    LLM fixes run only with --model or --config: the fixed repo's own .apimend.yml
    never chooses a model or a budget, so it can't spend your credits.
    """
    with _user_errors():
        if not local:
            raise ConfigError("GitHub mode is `apimend run`; use `fix --local` for a local branch")
        if model is not None and static:
            raise ConfigError("--model and --static cannot be used together")
        test_env = _passed_env(pass_env)
        settings = find_config(repo, config) if config is not None else ApimendConfig()
        if not static and resolve_model("fixer", settings, override=model) is None:
            typer.echo(_llm_off_note(repo, "fix"), err=True)
        manifest_doc = load_manifest(resolve_manifest(manifest))
        from_document = _spec_document(manifest_doc, spec, "from")
        from_index = SpecIndex.from_document(from_document)
        to_document = _spec_document(manifest_doc, to_spec, "to")
        interpreter = find_python(repo, python)
        stages = build_stages(
            settings,
            from_spec=from_index,
            to_spec=to_document,
            python=interpreter,
            test_env=test_env,
            from_document=from_document,
            model_override=model,
            max_cost=max_cost,
            use_llm=not static,
        )
        result = asyncio.run(
            run_fix(
                repo,
                manifest_doc,
                from_index,
                to_document,
                python=interpreter,
                branch=branch,
                test_env=test_env,
                from_document=from_document,
                stages=stages,
                learned_rules=_local_learned_rules(repo, settings),
            )
        )
        try:
            report.write_text(render_report(result), encoding="utf-8")
        except OSError as exc:
            raise ConfigError(f"cannot write report {report}: {exc}") from exc
        line, code = _fix_summary(result, report)
        typer.echo(line)
        for note in unfollowed_in(result.state):
            typer.echo(f"note: {sanitize(note, _NOTE_CHARS)}")
        if stages.budget is not None:
            typer.echo(_cost_line(stages.budget))
        if code:
            raise typer.Exit(code=code)


def _diff_lines(diff: str) -> list[str]:
    """A unified diff as file names and its changed lines, indentation dropped."""
    lines: list[str] = []
    for line in diff.splitlines():
        if line.startswith("+++ "):
            lines.append(line[4:].removeprefix("b/"))
        elif line.startswith(("---", "@@", "diff ", "index ")):
            continue
        elif line.startswith(("-", "+")):
            sign = typer.style(line[0], fg="red" if line[0] == "-" else "green")
            lines.append(f"  {sign} {line[1:].strip()}")
    return lines


@app.command()
def demo(
    directory: Annotated[
        Path | None,
        typer.Option(
            "--dir", help="Where to put the demo shop (absent or empty; default: a temp dir)."
        ),
    ] = None,
) -> None:
    """Fix a bundled demo shop for an API change, with no model and no API key.

    Copies a small app that calls AcmePay (a fictional payments API) into a new git
    repository, rewrites its calls for AcmePay 2026-11-01, runs its tests and checks every
    request against the new OpenAPI spec, then commits a branch.
    """
    with _user_errors():
        missing = demo_run.missing_tools()
        if missing:
            raise ConfigError(
                f"the demo runs the shop's tests, which need {' and '.join(missing)}: "
                "install apimend with its demo extra, e.g. "
                "`uvx --from 'apimend[demo]' apimend demo`"
            )
        dest = directory or Path(tempfile.mkdtemp(prefix="apimend-demo-"))
        result = asyncio.run(demo_run.run_demo(dest))
        report = dest / "apimend-report.md"
        try:
            report.write_text(render_report(result.fix), encoding="utf-8")
        except OSError as exc:
            raise ConfigError(f"cannot write report {report}: {exc}") from exc
        line, code = _fix_summary(result.fix, report)
        state = result.fix.state
        if code or state.patch is None:
            typer.echo(line)
            raise typer.Exit(code=code or 1)
        applied = sum(o.status == "applied" for o in state.patch.outcomes)
        mark = typer.style("✓", fg="green", bold=True)
        typer.echo(
            f"{mark} Verified: {_plural(applied, 'call site')} rewritten in "
            f"{_plural(len(state.patch.files), 'file')}, no model, no API key."
        )
        for change in result.changes:
            typer.echo(f"  AcmePay {result.fix.to_version}: {change.summary}")
        typer.echo("")
        for diff_line in _diff_lines(state.patch.diff):
            typer.echo(diff_line)
        typer.echo("")
        typer.echo(
            "The shop's tests pass, and every request they send matches the "
            f"{result.fix.to_version} spec."
        )
        typer.echo(f"Branch {result.fix.branch} in {result.shop}")
        typer.echo(f"Report: {report}")
        typer.echo("Your code: apimend scan . --manifest <id>  (ids: apimend registry list)")


def _local_learned_rules(repo: Path, settings: ApimendConfig) -> list[LearnedRule]:
    """Rules in `<repo>/.apimend/state.json`, read-only; none if off, absent or unreadable."""
    path = repo / ".apimend" / "state.json"
    if not settings.conventions.learn:
        return []
    if path.is_symlink():
        typer.echo("warning: ignoring .apimend/state.json (symlink)", err=True)
        return []
    if not path.is_file():
        return []
    try:
        snapshot = asyncio.run(LocalStore(path).load())
    except MemoryStoreError as exc:
        typer.echo(
            f"warning: ignoring .apimend/state.json ({sanitize(str(exc), _NOTE_CHARS)})", err=True
        )
        return []
    return snapshot.memory.learned_rules() if snapshot is not None else []


def _github_token() -> str:
    """`APIMEND_GITHUB_TOKEN_FILE` (read, then deleted before any test runs: the Action
    uses it so the token is never in the environment the repo's tests start from),
    else `GITHUB_TOKEN`."""
    token_file = os.environ.get("APIMEND_GITHUB_TOKEN_FILE")
    if token_file:
        path = Path(token_file)
        try:
            token = path.read_text(encoding="utf-8").strip()
            path.unlink()
        except OSError as exc:
            raise ConfigError(
                f"cannot read APIMEND_GITHUB_TOKEN_FILE {path}: {exc.strerror}"
            ) from exc
        if not token:
            raise ConfigError(f"APIMEND_GITHUB_TOKEN_FILE {path} is empty")
        return token
    token = os.environ.get("GITHUB_TOKEN", "")
    if not token:
        raise ConfigError("GITHUB_TOKEN is not set")
    return token


def _github_transport() -> httpx.AsyncBaseTransport | None:
    """The HTTP transport for GitHub: the default one. Tests swap in a fake."""
    return None


def _github_target(github_repo: str | None) -> GitHubTarget:
    """The repository, token and API endpoints for GitHub mode (`run` and `respond`)."""
    token = _github_token()
    repo_name = github_repo or os.environ.get("GITHUB_REPOSITORY", "")
    if not repo_name:
        raise ConfigError("no repository: pass --github-repo or set GITHUB_REPOSITORY")
    return GitHubTarget(
        repo=repo_name,
        token=token,
        # On GitHub Enterprise Server the runner sets GITHUB_API_URL / GITHUB_SERVER_URL:
        # the token must never go to github.com instead.
        api_url=os.environ.get("APIMEND_GITHUB_API_URL")
        or os.environ.get("GITHUB_API_URL")
        or "https://api.github.com",
        server_url=os.environ.get("APIMEND_GITHUB_SERVER_URL")
        or os.environ.get("GITHUB_SERVER_URL")
        or "https://github.com",
        transport=_github_transport(),
    )


def _why_nothing(result: RunResult) -> str | None:
    """Why a run delivered nothing, when it had changes: some already handled by an open,
    merged or closed apimend PR or issue, others not delivered."""
    handled = len(result.duplicates)
    other = sum(1 for d in result.state.decisions if d.change_id not in result.duplicates)
    parts = [f"{handled} already handled"] if handled else []
    if other:
        parts.append(f"{other} not delivered (see the summary)")
    return ", ".join(parts) or None


def _run_summary(result: RunResult) -> str:
    lines: list[str] = []
    for delivery, item in result.opened:
        kind = "issue"
        if delivery.kind == "pull_request":
            kind = "draft PR" if delivery.draft else "PR"
        lines.append(f"Opened {kind} {item.url}")
    why = _why_nothing(result)
    if not lines and why is not None:
        lines.append(f"Nothing opened: {why}.")
    # The digest issue the run opened or kept up to date (a closed one is in the notes).
    if result.digest is not None and result.digest.state == "open":
        lines.append(f"Digest issue {result.digest.url}")
    return "\n".join(lines) or "Nothing opened: no changes for this repository."


ConfigOpt = Annotated[
    Path | None,
    typer.Option(help="Config file (default: <repo>/.apimend.yml if present)."),
]
GitHubRepoOpt = Annotated[
    str | None,
    typer.Option(
        "--github-repo",
        metavar="OWNER/NAME",
        help="Repository to open PRs and issues in (default: $GITHUB_REPOSITORY).",
    ),
]
PythonOpt = Annotated[
    Path | None,
    typer.Option(help="Interpreter for the repo's tests (default: <repo>/.venv)."),
]
PassEnvOpt = Annotated[
    list[str] | None,
    typer.Option(
        "--pass-env",
        metavar="NAME",
        help="Pass this environment variable to the repo's tests (repeatable).",
    ),
]
SummaryOpt = Annotated[
    Path | None,
    typer.Option(help="Append a Markdown summary here (default: $GITHUB_STEP_SUMMARY)."),
]


def _append_summary(summary: Path | None, text: str) -> None:
    """Append `text` to `--summary`, else to $GITHUB_STEP_SUMMARY when it is set."""
    summary_path = summary or (
        Path(os.environ["GITHUB_STEP_SUMMARY"]) if os.environ.get("GITHUB_STEP_SUMMARY") else None
    )
    if summary_path is None:
        return
    try:
        with summary_path.open("a", encoding="utf-8") as fh:
            fh.write(text + "\n")
    except OSError as exc:
        raise ConfigError(f"cannot write summary {summary_path}: {exc}") from exc


def _echo_run_tail(result: RunResult) -> None:
    if result.notes:
        typer.echo("Memory:")
        for note in result.notes:
            typer.echo(f"- {sanitize(note, _NOTE_CHARS)}")
    if result.budget is not None:
        typer.echo(_cost_line(result.budget))


@app.command()
def run(
    repo: RepoArg,
    manifest: ManifestOpt,
    spec: SpecOpt = None,
    to_spec: ToSpecOpt = None,
    config: ConfigOpt = None,
    github_repo: GitHubRepoOpt = None,
    python: PythonOpt = None,
    pass_env: PassEnvOpt = None,
    summary: SummaryOpt = None,
) -> None:
    """GitHub mode: fix and verify, then open a draft PR or an issue, or only report.

    The token is read from $APIMEND_GITHUB_TOKEN_FILE (then deleted) or $GITHUB_TOKEN;
    it is never passed to the repo's tests.
    """
    with _user_errors():
        model_env = _load_model_env()
        target = _github_target(github_repo)
        test_env = _passed_env(pass_env, model_env)
        manifest_doc = load_manifest(resolve_manifest(manifest))
        from_document = _spec_document(manifest_doc, spec, "from")
        to_document = _spec_document(manifest_doc, to_spec, "to")
        result = asyncio.run(
            run_github(
                repo,
                manifest_doc,
                SpecIndex.from_document(from_document),
                to_document,
                config=find_config(repo, config),
                target=target,
                python=python,
                test_env=test_env,
                from_document=from_document,
                # In GitHub mode the repository's own config is the user's: it may
                # choose models.
                use_llm=True,
            )
        )
        _append_summary(summary, render_summary(result))
        typer.echo(_run_summary(result))
        _echo_run_tail(result)


def _inside_top_level(path: Path, top: Path, what: str) -> str:
    """`path` relative to the git top level `top`, POSIX style; the repo must contain it."""
    try:
        return path.resolve().relative_to(top).as_posix()
    except ValueError as exc:
        raise ConfigError(f"{what} {path} is outside the git checkout {top}") from exc


def _manifest_ref(value: str, resolved: Path, top: Path, working_directory: str) -> str:
    """What publish loads the manifest by: the registry id as given, or (when `value`
    names a file, as `resolve_manifest` decides) the file's path relative to
    `<top>/<working_directory>`, where publish resolves a path from."""
    if not (Path.cwd() / value).is_file():
        return value
    _inside_top_level(resolved, top, "manifest")
    return Path(os.path.relpath(resolved, (top / working_directory).resolve())).as_posix()


async def _require_default_tip(target: GitHubTarget, head: str) -> None:
    """Refuse unless `head` is the default branch's tip as GitHub reports it (GETs only)."""
    async with GitHubClient(
        target.repo, target.token, api_url=target.api_url, transport=target.transport
    ) as gh:
        tip = await gh.get_ref(await gh.default_branch())
    if tip != head:
        raise ConfigError(
            f"apimend prepare runs on the default branch's latest commit; this run is on {head}"
        )


_WORKSPACE_ROOT = (
    "apimend prepare in the Action needs the repository checked out at the workspace root, "
    "with working-directory and config relative to it"
)


def _require_workspace_root(config: Path | None, top: Path) -> None:
    """In GitHub Actions, refuse (before any work) unless the checkout is the workspace
    and the config path is relative: publish takes the same working-directory and config
    inputs relative to its own checkout of the run's commit, so prepare must mean the
    same paths by them. (The entrypoint refuses an absolute working-directory: the repo
    argument arrives here resolved.)"""
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return
    workspace = os.environ.get("GITHUB_WORKSPACE", "")
    if (
        not workspace
        or Path(workspace).resolve() != top
        or (config is not None and config.is_absolute())
    ):
        raise ConfigError(_WORKSPACE_ROOT)


def _write_plan(plan: WritePlan | RespondPlan, path: Path) -> None:
    """The plan as JSON, mode 0600, replacing any file there."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            os.fchmod(fh.fileno(), 0o600)
            fh.write(plan.model_dump_json(indent=2) + "\n")
    except OSError as exc:
        raise ConfigError(f"cannot write plan {path}: {exc.strerror}") from exc


def _prepare_summary(plan: WritePlan, result: RunResult) -> str:
    lines = [
        f"Planned PR {pr.branch} (draft)" if pr.draft else f"Planned PR {pr.branch}"
        for pr in plan.pull_requests
    ]
    lines += [f"Planned issue {sanitize(i.title, _NOTE_CHARS)}" for i in plan.issues]
    if not lines:
        why = _why_nothing(result) or "no changes for this repository"
        lines.append(f"Nothing to open: {why}.")
    # A digest with no entries adds nothing to the digest issue: no line for it.
    if plan.digest is not None and plan.digest.entries:
        count = len(plan.digest.entries)
        lines.append(
            f"Planned digest issue update ({count} {'entry' if count == 1 else 'entries'})"
        )
    return "\n".join(lines)


@app.command()
def prepare(
    repo: RepoArg,
    manifest: ManifestOpt,
    plan_out: Annotated[
        Path,
        typer.Option("--plan-out", help="Write the plan (JSON, mode 0600) here."),
    ],
    spec: SpecOpt = None,
    to_spec: ToSpecOpt = None,
    config: ConfigOpt = None,
    github_repo: GitHubRepoOpt = None,
    python: PythonOpt = None,
    pass_env: PassEnvOpt = None,
    summary: SummaryOpt = None,
    analysis: Annotated[
        AnalysisMode,
        typer.Option(
            help="static: find call sites without a model. The Planner, Fixer and Critic "
            "still use theirs.",
        ),
    ] = "full",
) -> None:
    """Two-job mode, first job: fix and verify, then write the plan for `publish`.

    Runs with a read-only token (read like `run`'s) and the model keys, on the default
    branch's latest commit. Nothing is opened, pushed or written to GitHub.
    """
    with _user_errors():
        # The token and model-key files are read (and deleted) first, as in `run`.
        model_env = _load_model_env()
        target = _github_target(github_repo)
        test_env = _passed_env(pass_env, model_env)
        top, working_directory = asyncio.run(checkout_location(repo))
        _require_workspace_root(config, top)
        manifest_path = resolve_manifest(manifest)
        manifest_doc = load_manifest(manifest_path)
        from_document = _spec_document(manifest_doc, spec, "from")
        to_document = _spec_document(manifest_doc, to_spec, "to")
        head = asyncio.run(sandbox.resolve_commit(top, "HEAD"))
        asyncio.run(_require_default_tip(target, head))
        config_path = None if config is None else _inside_top_level(config, top, "config")
        prepared = asyncio.run(
            prepare_run(
                repo,
                manifest_doc,
                SpecIndex.from_document(from_document),
                to_document,
                config=find_config(repo, config),
                target=target,
                manifest_ref=_manifest_ref(manifest, manifest_path, top, working_directory),
                config_path=config_path,
                working_directory=working_directory,
                workflow_run_id=os.environ.get("GITHUB_RUN_ID") or None,
                workflow_run_attempt=os.environ.get("GITHUB_RUN_ATTEMPT") or None,
                python=python,
                test_env=test_env,
                from_document=from_document,
                use_llm=True,
                analysis=analysis,
            )
        )
        _write_plan(prepared.plan, plan_out)
        result = RunResult(
            state=prepared.state,
            release_id=prepared.plan.release_id,
            duplicates=prepared.duplicates,
            budget=prepared.budget,
            notes=prepared.notes,
            feature_decisions=prepared.feature_decisions,
        )
        _append_summary(summary, render_summary(result, planned=prepared.plan))
        typer.echo(_prepare_summary(prepared.plan, result))
        _echo_run_tail(result)


_PLAN_BYTES = 64 * 1024 * 1024


def _load_plan(path: Path) -> WritePlan | RespondPlan:
    """The plan file, validated; anything wrong is a `PlanRefused` that names the problem
    without quoting the file."""
    try:
        if path.stat().st_size > _PLAN_BYTES:
            raise PlanRefused(
                f"plan refused (plan file): {path} is larger than {_PLAN_BYTES} bytes"
            )
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise PlanRefused(f"plan refused (plan file): cannot read {path}: {exc}") from exc
    try:
        return parse_plan(text)
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in e['loc']) or 'plan'}: {e['msg']}" for e in exc.errors()[:3]
        )
        raise PlanRefused(f"plan refused (plan file): {sanitize(problems, 400)}") from exc


def _publish_env() -> tuple[str, str, str, str]:
    """GITHUB_REPOSITORY, GITHUB_RUN_ID, GITHUB_RUN_ATTEMPT, GITHUB_SHA and
    GITHUB_EVENT_NAME must all be set."""
    names = (
        "GITHUB_REPOSITORY",
        "GITHUB_RUN_ID",
        "GITHUB_RUN_ATTEMPT",
        "GITHUB_SHA",
        "GITHUB_EVENT_NAME",
    )
    values = [os.environ.get(n, "") for n in names]
    if not all(values):
        raise ConfigError("apimend publish runs in GitHub Actions; use apimend run locally")
    return values[1], values[2], values[3], values[4]


# The events a respond plan answers (`parse_event`); any other event publishes a run plan.
_COMMENT_EVENTS = frozenset({"issue_comment", "pull_request_review"})


def _check_kind(plan: WritePlan | RespondPlan, event_name: str) -> None:
    """The plan's kind is the plan's own claim: which kind this job publishes comes from
    its own event, so a comment run never publishes a run plan, nor a scheduled run a
    respond plan."""
    kind = "respond" if isinstance(plan, RespondPlan) else "run"
    expected = "respond" if event_name in _COMMENT_EVENTS else "run"
    if kind != expected:
        raise PlanRefused(
            f"plan refused (kind): a {kind} plan in a {event_name} run, "
            f"which publishes a {expected} plan"
        )


def _refuse_model_keys() -> None:
    """Publish holds the write token: it takes no model keys, and never loads any."""
    path_text = os.environ.get("APIMEND_MODEL_ENV_FILE")
    if not path_text:
        return
    try:
        size = Path(path_text).stat().st_size
    except OSError:
        return  # no such file: no keys
    if size:
        raise ConfigError("publish takes no model keys")


@app.command()
def publish(
    plan_file: Annotated[Path, typer.Argument(metavar="PLAN", help="The plan `prepare` wrote.")],
    checkout: Annotated[
        Path | None,
        typer.Option(
            "--checkout",
            help="The git checkout at the plan's base commit (required unless --base-only).",
        ),
    ] = None,
    working_directory: Annotated[
        str,
        typer.Option("--working-directory", help="The repo, relative to the checkout root."),
    ] = ".",
    config: Annotated[
        str | None,
        typer.Option(help="Config file, relative to the checkout root (default: .apimend.yml)."),
    ] = None,
    manifest: Annotated[
        str | None,
        typer.Option(
            "--manifest",
            help="The manifest prepare used: a file relative to the checkout root, or a "
            "registry id (required unless --base-only). The plan must name the same one.",
        ),
    ] = None,
    github_repo: GitHubRepoOpt = None,
    summary: SummaryOpt = None,
    base_only: Annotated[
        bool,
        typer.Option(
            "--base-only",
            help="Validate the plan and print base=<sha> for the checkout step; send nothing.",
        ),
    ] = False,
) -> None:
    """Two-job mode, second job: re-check the plan, then open its PRs and issues.

    Runs with the write token and no model keys. The token is read like `run`'s.
    """
    with _user_errors():
        run_id, attempt, expected_base, event_name = _publish_env()
        _refuse_model_keys()
        plan = _load_plan(plan_file)
        _check_kind(plan, event_name)
        if isinstance(plan, RespondPlan):
            # A respond plan names no base commit: publish works from its own fetch of
            # the PR, so there is nothing to check out and nothing for GITHUB_SHA to match.
            if base_only:
                typer.echo("kind=respond")
                return
            _publish_respond_plan(plan, github_repo, run_id, attempt, working_directory)
            return
        if base_only:
            if plan.base_sha != expected_base:
                raise PlanRefused(
                    f"plan refused (base commit): the plan is based on {plan.base_sha}, "
                    f"this job expects {expected_base}"
                )
            typer.echo(f"base={plan.base_sha}\nkind=run")
            return
        if checkout is None:
            raise ConfigError("apimend publish needs --checkout (the base commit's checkout)")
        if not manifest:
            raise ConfigError("apimend publish needs --manifest (the manifest prepare used)")
        target = _github_target(github_repo)
        ctx = PublishContext(
            repo=target.repo,
            checkout=checkout,
            strict=True,
            workflow_run_id=run_id,
            workflow_run_attempt=attempt,
            working_directory=working_directory,
            config_path=config,
            manifest_input=manifest,
            expected_base=expected_base,
        )
        result = asyncio.run(publish_plan(plan, target=target, ctx=ctx))
        _append_summary(summary, render_opened(result))
        typer.echo(_run_summary(result))
        _echo_run_tail(result)


def _publish_respond_plan(
    plan: RespondPlan, github_repo: str | None, run_id: str, attempt: str, working_directory: str
) -> None:
    """Send a respond plan: this job's event (GITHUB_EVENT_PATH) and `--working-directory`
    are what publish re-checks it against; `--checkout`, `--manifest` and `--config` are
    not used."""
    target = _github_target(github_repo)
    ctx = RespondContext(
        repo=target.repo,
        strict=True,
        workflow_run_id=run_id,
        workflow_run_attempt=attempt,
        working_directory=working_directory,
        event=_read_event(None),
    )
    result = asyncio.run(publish_respond(plan, target=target, ctx=ctx))
    typer.echo(f"{result.action}: {sanitize(result.reason, _NOTE_CHARS)}")


def _read_event(given: Path | None) -> dict[str, Any]:
    """The GitHub Actions event payload: `--event`, else $GITHUB_EVENT_PATH."""
    path = given or (
        Path(os.environ["GITHUB_EVENT_PATH"]) if os.environ.get("GITHUB_EVENT_PATH") else None
    )
    if path is None:
        raise ConfigError("no event: pass --event or set GITHUB_EVENT_PATH")
    try:
        data: object = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ConfigError(f"cannot read event file {path}: {exc.strerror}") from exc
    except ValueError as exc:
        raise ConfigError(f"event file {path} is not valid JSON") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"event file {path} is not a JSON object")
    return {str(k): v for k, v in data.items()}  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]


@app.command()
def respond(
    repo: RepoArg,
    manifest: ManifestOpt,
    spec: SpecOpt = None,
    to_spec: ToSpecOpt = None,
    config: Annotated[
        Path | None,
        typer.Option(help="Config file (default: <repo>/.apimend.yml if present)."),
    ] = None,
    github_repo: Annotated[
        str | None,
        typer.Option(
            "--github-repo",
            metavar="OWNER/NAME",
            help="Repository the PR is in (default: $GITHUB_REPOSITORY).",
        ),
    ] = None,
    python: Annotated[
        Path | None,
        typer.Option(help="Interpreter for the repo's tests (default: <repo>/.venv)."),
    ] = None,
    pass_env: Annotated[
        list[str] | None,
        typer.Option(
            "--pass-env",
            metavar="NAME",
            help="Pass this environment variable to the repo's tests (repeatable).",
        ),
    ] = None,
    event: Annotated[
        Path | None,
        typer.Option(
            "--event",
            help="GitHub event payload (JSON) of the comment or review "
            "(default: $GITHUB_EVENT_PATH).",
        ),
    ] = None,
    plan_out: Annotated[
        Path | None,
        typer.Option(
            "--plan-out",
            help="Two-job mode: plan only (no GitHub write, no push) and write the plan "
            "(JSON, mode 0600) here for `apimend publish`.",
        ),
    ] = None,
) -> None:
    """Answer a collaborator's comment on an apimend PR: one verified revision, one reply.

    Exits 0 when the event was ignored, had nothing to answer, or was answered; exits 1
    on an error before a reply could be posted. The token is read as for `run`.
    """
    with _user_errors():
        model_env = _load_model_env()
        target = _github_target(github_repo)
        test_env = _passed_env(pass_env, model_env)
        payload = _read_event(event)
        working_directory = "."
        if plan_out is not None:
            top, working_directory = asyncio.run(checkout_location(repo))
            _require_workspace_root(config, top)
        # Most comments are ignored: decide that before any manifest or spec fetch, so an
        # ignored event costs no network and can't fail on it.
        screened = screen_event(payload)
        if isinstance(screened, RespondResult):
            if plan_out is not None:
                empty = no_reply_plan(
                    target.repo,
                    run_id=RunState(repo=repo).run_id,
                    working_directory=working_directory,
                    workflow_run_id=os.environ.get("GITHUB_RUN_ID") or None,
                    workflow_run_attempt=os.environ.get("GITHUB_RUN_ATTEMPT") or None,
                )
                _write_plan(empty, plan_out)
            typer.echo(f"{screened.action}: {sanitize(screened.reason, _NOTE_CHARS)}")
            return
        manifest_doc = load_manifest(resolve_manifest(manifest))
        from_document = _spec_document(manifest_doc, spec, "from")
        to_document = _spec_document(manifest_doc, to_spec, "to")
        if plan_out is not None:
            prepared = asyncio.run(
                prepare_respond(
                    repo,
                    manifest_doc,
                    SpecIndex.from_document(from_document),
                    to_document,
                    event=payload,
                    config=find_config(repo, config),
                    target=target,
                    working_directory=working_directory,
                    workflow_run_id=os.environ.get("GITHUB_RUN_ID") or None,
                    workflow_run_attempt=os.environ.get("GITHUB_RUN_ATTEMPT") or None,
                    python=python,
                    test_env=test_env,
                    from_document=from_document,
                    use_llm=True,
                )
            )
            _write_plan(prepared.plan, plan_out)
            result = prepared.result
        else:
            result = asyncio.run(
                respond_github(
                    repo,
                    manifest_doc,
                    SpecIndex.from_document(from_document),
                    to_document,
                    event=payload,
                    config=find_config(repo, config),
                    target=target,
                    python=python,
                    test_env=test_env,
                    from_document=from_document,
                    use_llm=True,
                )
            )
        typer.echo(f"{result.action}: {sanitize(result.reason, _NOTE_CHARS)}")
        if result.budget is not None:
            typer.echo(_cost_line(result.budget))


def _sources_transport() -> httpx.AsyncBaseTransport | None:
    """The HTTP transport for spec and changelog fetching: the default one. Tests swap
    in a fake."""
    return None


_NOTE_CHARS = 500


@registry_app.command("draft")
def registry_draft(
    provider: Annotated[str, typer.Argument(help="Provider id: stripe, github or openai.")],
    from_version: Annotated[
        str,
        typer.Option("--from", metavar="VERSION[@REF]", help="API version to migrate from."),
    ],
    to_version: Annotated[
        str, typer.Option("--to", metavar="VERSION[@REF]", help="API version to migrate to.")
    ],
    out: Annotated[
        Path, typer.Option(help="Directory to write <provider>/<release>.yaml into.")
    ] = Path("registry-drafts"),
    only: Annotated[
        list[str] | None,
        typer.Option(
            "--only", metavar="PATH_PREFIX", help="Draft only operations under this path."
        ),
    ] = None,
    changelog: Annotated[
        list[str] | None,
        typer.Option("--changelog", metavar="URL", help="Another https changelog page to read."),
    ] = None,
    published: Annotated[
        str | None, typer.Option(metavar="YYYY-MM-DD", help="Release date (default: today).")
    ] = None,
    refresh: Annotated[
        bool, typer.Option("--refresh", help="Fetch specs and changelogs again.")
    ] = False,
    model: Annotated[
        str | None,
        typer.Option(
            "--model",
            metavar="PROVIDER:MODEL",
            help="Model for the Watcher (default: models.watcher or models.default).",
        ),
    ] = None,
    config: Annotated[
        Path | None,
        typer.Option(help="Your config file for models.watcher / models.default and budget."),
    ] = None,
    max_cost: Annotated[
        float | None,
        typer.Option(
            "--max-cost", min=0, help="LLM budget in USD (default: the config's, else 2.00)."
        ),
    ] = None,
) -> None:
    """Draft a `generated` manifest from two real spec versions and the changelog.

    Without a model (--model or --config) the draft holds the oasdiff facts only.
    """
    with _user_errors():
        source = provider_source(provider)
        to_plain, _ = parse_version_arg(to_version)
        refuse_existing(draft_path(out, source.id, to_plain))
        extra = list(changelog or [])
        for url in extra:
            if not url.startswith("https://") or not httpx.URL(url).host:
                raise ConfigError(f"--changelog {url!r} must be an https URL")
        try:
            day = date.fromisoformat(published) if published else date.today()
        except ValueError:
            raise ConfigError(f"--published {published!r} must be YYYY-MM-DD") from None
        settings = load_config(config) if config is not None else ApimendConfig()
        chosen = resolve_model("watcher", settings, override=model)
        kinds = load_kinds()
        budget: RunBudget | None = None
        watcher: LLMWatcher | None = None
        if chosen is not None:
            limit = settings.budget.max_llm_cost_per_run if max_cost is None else max_cost
            budget = RunBudget(limit, settings.budget.max_llm_minutes_per_run)
            watcher = LLMWatcher(model=build_model(chosen), budget=budget, kinds=kinds)
        hosts = source.changelog_hosts | {httpx.URL(url).host for url in extra}
        fetcher = Fetcher(extra_hosts=hosts, transport=_sources_transport())
        result = asyncio.run(
            draft_release(
                source,
                from_version,
                to_version,
                fetcher=fetcher,
                kinds=kinds,
                watcher=watcher,
                only=list(only or []),
                extra_changelogs=extra,
                published=day,
                refresh=refresh,
            )
        )
        path = write_manifest(result.manifest, out)
        typer.echo(str(path))
        for note in result.notes:
            typer.echo(f"note: {sanitize(note, _NOTE_CHARS)}", err=True)
        if budget is not None:
            typer.echo(_cost_line(budget))


@registry_app.command("check")
def registry_check(
    paths: Annotated[
        list[Path] | None,
        typer.Argument(help="Manifests to check (default: every manifest in the package)."),
    ] = None,
    spec_dir: Annotated[
        Path | None,
        typer.Option(
            "--spec-dir",
            file_okay=False,
            help="Specs for unpinned manifests: <dir>/<provider>/openapi-<version>.json.",
        ),
    ] = None,
    refresh: Annotated[bool, typer.Option("--refresh", help="Fetch pinned specs again.")] = False,
) -> None:
    """Run registry CI (manifest spec §9) on manifests; exit 1 on any problem."""
    with _user_errors():
        targets = list(paths or registry_manifests())
        fetcher = Fetcher(transport=_sources_transport())
        problems = asyncio.run(
            check_registry(targets, fetcher=fetcher, spec_dir=spec_dir, refresh=refresh)
        )
        for problem in problems:
            typer.echo(sanitize(problem, _NOTE_CHARS))
        if problems:
            raise typer.Exit(code=1)
        typer.echo(f"{_plural(len(targets), 'manifest')} OK")


@registry_app.command("list")
def registry_list(
    provider: Annotated[
        str | None, typer.Argument(help="Filter by exact provider id (case-sensitive).")
    ] = None,
    json_output: Annotated[
        bool, typer.Option("--json", help="Print manifest summaries as JSON.")
    ] = False,
) -> None:
    """List the manifests bundled with apimend: usable as `--manifest <id>`."""
    with _user_errors():
        manifests = registry_ids()
        if provider is not None:
            matches = {
                key: path for key, path in manifests.items() if key.partition("/")[0] == provider
            }
            if not matches:
                providers = sorted({key.partition("/")[0] for key in manifests})
                raise ConfigError(
                    f"unknown provider {provider!r}. Available providers: {', '.join(providers)}"
                )
            manifests = matches
        summaries: list[dict[str, str | int | dict[str, int]]] = []
        for manifest_id, path in sorted(manifests.items()):
            manifest = load_manifest(path)
            release = manifest.release
            counts = Counter(change.fixability for change in manifest.changes)
            if json_output:
                summaries.append(
                    {
                        "id": manifest_id,
                        "provider": manifest.provider.id,
                        "from_version": release.from_version,
                        "to_version": release.to_version,
                        "provenance": release.provenance,
                        "changes": len(manifest.changes),
                        "fixability": {
                            level: counts[level] for level in ("auto", "assisted", "report_only")
                        },
                    }
                )
                continue
            breakdown = ", ".join(
                f"{counts[level]} {level}"
                for level in ("auto", "assisted", "report_only")
                if counts[level]
            )
            typer.echo(
                f"{manifest_id}  {release.from_version} -> {release.to_version}  "
                f"{release.provenance}  {_plural(len(manifest.changes), 'change')} ({breakdown})"
            )
        if json_output:
            typer.echo(json.dumps(summaries, indent=2))


@registry_app.command("show")
def registry_show(manifest_id: Annotated[str, typer.Argument(metavar="ID")]) -> None:
    """List changes in a bundled manifest."""
    with _user_errors():
        path = registry_ids().get(manifest_id)
        if path is None:
            raise ManifestError(f"unknown manifest {manifest_id!r} (see apimend registry list)")
        manifest = load_manifest(path)
        for change in manifest.changes:
            typer.echo(f"{change.id}  {change.target.ref}  {change.fixability}")
        typer.echo(_plural(len(manifest.changes), "change"))


def _bundled_header_releases() -> list[BundledRelease]:
    """The bundled manifests of providers versioned by a header (`detect` reads only
    those: OpenAI's has no version to pin)."""
    releases: list[BundledRelease] = []
    for manifest_id, path in sorted(registry_ids().items()):
        manifest = load_manifest(path)
        versioning = manifest.provider.versioning
        if versioning.scheme != "header" or versioning.header is None:
            continue
        releases.append(
            BundledRelease(
                id=manifest_id,
                provider=manifest.provider.id,
                provider_name=manifest.provider.name,
                header=versioning.header,
                from_version=manifest.release.from_version,
                also_from=tuple(manifest.release.also_from),
                to_version=manifest.release.to_version,
                default_version=versioning.default_version,
                hosts=tuple(versioning.hosts),
            )
        )
    return releases


def _check_unsure(repo: Path, detections: Sequence[Detection]) -> dict[str, int | None]:
    """For each release that may not matter (`Detection.unsure`), how many places in `repo` it
    may affect, or None when that can't be told: a warning says why, and the others are still
    checked."""
    paths = registry_ids()
    found: dict[str, int | None] = {}
    for release_id in (r for d in detections for r in d.unsure):
        try:
            manifest = load_manifest(paths[release_id])
            spec = SpecIndex.from_document(_spec_document(manifest, None, "from"))
            found[release_id] = asyncio.run(affected_sites(repo, manifest, spec))
        except Exception as exc:
            # Whatever stops one check (a bad certificate path or cache directory raises no
            # `ApimendError`) must not hide the releases that need none.
            found[release_id] = None
            why = str(exc) if isinstance(exc, ApimendError) else f"{type(exc).__name__}: {exc}"
            typer.echo(f"warning: cannot check {release_id}: {sanitize(why, 1000)}", err=True)
    return found


def _unsure_lines(detection: Detection, checked: Mapping[str, int | None] | None) -> list[str]:
    """What `detect` says of the releases that may not matter. `checked`: `_check_unsure`'s
    answer, None without `--check`."""
    past, unsure = detection.past, detection.unsure
    if not unsure:
        return []
    lines = [f"  already past: {', '.join(past)}"] if past else []
    if checked is None:
        whether = "they still affect" if past else "it affects"
        return [*lines, f"  run with --check to see whether {whether} your code"]
    affected = [(r, n) for r in unsure if (n := checked[r])]
    unknown = [r for r in unsure if checked[r] is None]
    lines += [f"  affects your code: {r} ({_plural(n, 'call site')})" for r, n in affected]
    if unknown:
        lines.append(f"  not checked: {', '.join(unknown)}")
    if not affected and len(unknown) < len(unsure):
        # A call the scan can't follow is not ruled out, and a default version is a guess.
        lines.append(
            f"  none of {'the others' if unknown else 'them'} affects your code"
            if past
            else "  the scan found no call it affects"
        )
    return lines


def _detection_lines(
    detection: Detection,
    provider: BundledRelease,
    checked: Mapping[str, int | None] | None = None,
) -> list[str]:
    """What `detect` says of one provider. `provider`: any bundled release of it."""
    where = [f"{sanitize(p.file, 200)}:{p.line}" for p in detection.pins]
    versions = sorted({p.version for p in detection.pins})
    if (sdk := detection.sdk) is not None:
        locked = f"SDK {sdk.package} {sdk.locked.version} "
        locked += f"({sanitize(sdk.locked.file, 200)}:{sdk.locked.line})"
        lines = (
            [f"{detection.provider}: {sdk.api_version}, pinned by {locked}; the code sets none"]
            if sdk.api_version is not None
            else [f"{detection.provider}: {locked}"]
        )
    elif (assumed := detection.assumed) is not None:
        lines = [
            f"{detection.provider}: {assumed.version}, {provider.provider_name}'s default; "
            f"the code sends no {provider.header} "
            f"({sanitize(assumed.file, 200)}:{assumed.line})"
        ]
    elif len(versions) == 1:
        lines = [f"{detection.provider}: pinned to {versions[0]} at {', '.join(where)}"]
    else:
        lines = [f"{detection.provider}: pinned to {len(versions)} versions; the oldest counts"]
        lines += [f"  {p.version} at {w}" for p, w in zip(detection.pins, where, strict=True)]
    if detection.next_release is not None:
        lines.append(f"  next release: {detection.next_release}")
    else:
        lines.append(f"  no next release: {sanitize(detection.reason or '', 1000)}")
    return [*lines, *_unsure_lines(detection, checked)]


@registry_app.command("detect")
def registry_detect(
    repo: Annotated[
        Path,
        typer.Argument(
            exists=True,
            file_okay=False,
            dir_okay=True,
            resolve_path=True,
            help="Path to the consumer repository (default: the current directory).",
        ),
    ] = Path("."),
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Print only a JSON array of the manifest ids to run."),
    ] = False,
    check: Annotated[
        bool,
        typer.Option(
            "--check",
            help="Also scan the code for the bundled releases it is already past, and for the "
            "one after a provider's default version, and pick those that may affect it. "
            "Downloads their specs; uses no model.",
        ),
    ] = False,
    github_output: Annotated[
        bool,
        typer.Option(
            "--github-output",
            help="With --check: print `manifests=` (all ids to run) and `static=` (those the "
            "scan picked) for $GITHUB_OUTPUT, and the report on stderr.",
        ),
    ] = False,
) -> None:
    """Find the API versions a repo pins and the bundled release that comes next for each.

    Reads the repo's Python files (never runs them). When they set no Stripe version, reads
    the exact stripe-python release in a lock file, pyproject.toml or a requirements file,
    and takes the version that release sends. When they call GitHub and never name its
    version header, takes the version GitHub uses then. One release per provider: the one
    that starts at that version or lists it in its `also_from`, or none.

    A version can move without the code, for example with an SDK upgrade. --check runs the
    static scan for every bundled release the version is already past, and picks those with
    an affected call. It does the same for the release that comes after a version the code
    doesn't name. Only --check uses the network.
    """
    with _user_errors():
        if github_output and (json_output or not check):
            raise ConfigError("--github-output needs --check, and can't be used with --json")
        releases = _bundled_header_releases()
        detections = detect_releases(repo, releases, load_sdk_pins())
        checked = _check_unsure(repo, detections) if check else None
        static: list[str] = []
        ids: list[str] = []
        for detection in detections:
            affected = [r for r in detection.unsure if checked is not None and checked[r]]
            static += affected
            ids += affected  # before the provider's next release: they are older
            if detection.certain is not None:
                ids.append(detection.certain)
        if json_output:
            typer.echo(json.dumps(ids))
            return
        if github_output:
            typer.echo(f"manifests={json.dumps(ids)}\nstatic={json.dumps(static)}")
        if not detections:
            headers = ", ".join(sorted({r.header for r in releases}))
            typer.echo(
                f"no pinned API version found (looked for {headers}, "
                "stripe.api_version, stripe_version, and a stripe release in uv.lock, "
                "poetry.lock, Pipfile.lock, pyproject.toml, requirements*.txt or "
                "requirements/*.txt)",
                err=github_output,
            )
            return
        providers = {r.provider: r for r in releases}
        for detection in detections:
            for line in _detection_lines(detection, providers[detection.provider], checked):
                typer.echo(line, err=github_output)


@registry_app.command("schema")
def registry_schema(
    out: Annotated[
        Path | None,
        typer.Option("--out", dir_okay=False, help="Write the schema here instead of stdout."),
    ] = None,
) -> None:
    """Print the manifest JSON Schema (generated from the Pydantic model)."""
    with _user_errors():
        text = schema_text()
        if out is None:
            typer.echo(text, nl=False)
            return
        try:
            out.write_text(text, encoding="utf-8")
        except OSError as exc:
            raise ConfigError(f"cannot write {out}: {exc}") from exc
        typer.echo(str(out))
