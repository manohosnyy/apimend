"""Command-line entry point: `apimend scan | fix | run | registry draft | registry check`."""

from __future__ import annotations

import asyncio
import json
import os
import re
from collections.abc import Generator
from contextlib import contextmanager, suppress
from datetime import date
from pathlib import Path
from typing import Annotated, Any, Literal

import httpx
import typer

from apimend import __version__
from apimend.agents.analyst import LLMAnalyst
from apimend.agents.base import RunBudget, build_model, resolve_model
from apimend.agents.repo_tools import sanitize
from apimend.agents.watcher import LLMWatcher
from apimend.config import CONFIG_FILE, ApimendConfig, find_config, load_config
from apimend.errors import ApimendError, ConfigError, MemoryStoreError
from apimend.log import configure_logging
from apimend.memory.local_store import LocalStore
from apimend.models import LearnedRule, RunState
from apimend.orchestrator.drafting import (
    draft_path,
    draft_release,
    refuse_existing,
    write_manifest,
)
from apimend.orchestrator.github_run import GitHubTarget, RunResult, run_github
from apimend.orchestrator.interface import Analyst
from apimend.orchestrator.pipeline import FixResult
from apimend.orchestrator.pipeline import fix as run_fix
from apimend.orchestrator.pipeline import scan as run_scan
from apimend.orchestrator.policy import unfollowed_in
from apimend.orchestrator.respond import RespondResult, respond_github, screen_event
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
from apimend.report import render_report, render_summary
from apimend.tools.checks import find_python
from apimend.tools.openapi_spec import SpecIndex, load_spec_document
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
                budget = RunBudget(limit)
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
        unfollowed = unfollowed_in(state)
        if unfollowed:  # not an all-clear: a person checks what the resolver couldn't
            return (
                "Not fixed: no call sites found, but "
                f"{_plural(len(unfollowed), 'handler reference')} could not be followed. "
                f"No branch created. Report: {report}",
                1,
            )
        return f"No affected call sites; nothing to fix. Report: {report}", 0
    if state.verification is None or state.patch is None:
        return (
            "Not fixed: no call site could be rewritten automatically. "
            f"No branch created. Report: {report}",
            1,
        )
    outcomes = state.patch.outcomes
    applied = sum(o.status == "applied" for o in outcomes)
    manual = sum(o.status == "unresolved" for o in outcomes)
    if state.verification.passed and result.commit_error:
        return (
            f"Verified, but the branch was not created: {result.commit_error}. Report: {report}",
            1,
        )
    if not state.verification.passed or result.branch is None or result.commit is None:
        failed = [c.name for c in state.verification.checks if c.status in ("failed", "error")]
        return (
            f"Not verified: {', '.join(failed) or 'incomplete checks'}. "
            f"No branch created. Report: {report}",
            1,
        )
    line = (
        f"Verified: {_plural(applied, 'call site')} rewritten in "
        f"{_plural(len(state.patch.files), 'file')}."
    )
    if manual:
        line += f" {_plural(manual, 'call site')} need a manual fix."
    line += f" Branch {result.branch} ({result.commit[:12]}). Report: {report}"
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


def _run_summary(result: RunResult) -> str:
    lines: list[str] = []
    for delivery, item in result.opened:
        kind = "issue"
        if delivery.kind == "pull_request":
            kind = "draft PR" if delivery.draft else "PR"
        lines.append(f"Opened {kind} {item.url}")
    handled = len(result.duplicates)
    other = sum(1 for d in result.state.decisions if d.change_id not in result.duplicates)
    parts = [f"{handled} already handled"] if handled else []
    if other:
        parts.append(f"{other} not delivered (see the summary)")
    if not lines and parts:
        lines.append("Nothing opened: " + ", ".join(parts) + ".")
    # The digest issue the run opened or kept up to date (a closed one is in the notes).
    if result.digest is not None and result.digest.state == "open":
        lines.append(f"Digest issue {result.digest.url}")
    return "\n".join(lines) or "Nothing opened: no changes for this repository."


@app.command()
def run(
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
            help="Repository to open PRs and issues in (default: $GITHUB_REPOSITORY).",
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
    summary: Annotated[
        Path | None,
        typer.Option(help="Append a Markdown summary here (default: $GITHUB_STEP_SUMMARY)."),
    ] = None,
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
        summary_path = summary or (
            Path(os.environ["GITHUB_STEP_SUMMARY"])
            if os.environ.get("GITHUB_STEP_SUMMARY")
            else None
        )
        if summary_path is not None:
            try:
                with summary_path.open("a", encoding="utf-8") as fh:
                    fh.write(render_summary(result) + "\n")
            except OSError as exc:
                raise ConfigError(f"cannot write summary {summary_path}: {exc}") from exc
        typer.echo(_run_summary(result))
        if result.notes:
            typer.echo("Memory:")
            for note in result.notes:
                typer.echo(f"- {sanitize(note, _NOTE_CHARS)}")
        if result.budget is not None:
            typer.echo(_cost_line(result.budget))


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
        # Most comments are ignored: decide that before any manifest or spec fetch, so an
        # ignored event costs no network and can't fail on it.
        screened = screen_event(payload)
        if isinstance(screened, RespondResult):
            typer.echo(f"{screened.action}: {sanitize(screened.reason, _NOTE_CHARS)}")
            return
        manifest_doc = load_manifest(resolve_manifest(manifest))
        from_document = _spec_document(manifest_doc, spec, "from")
        to_document = _spec_document(manifest_doc, to_spec, "to")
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
            budget = RunBudget(limit)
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
def registry_list() -> None:
    """List the manifests bundled with apimend: usable as `--manifest <id>`."""
    with _user_errors():
        for manifest_id, path in sorted(registry_ids().items()):
            manifest = load_manifest(path)
            release = manifest.release
            typer.echo(
                f"{manifest_id}  {release.from_version} -> {release.to_version}  "
                f"{release.provenance}  {_plural(len(manifest.changes), 'change')}"
            )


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
