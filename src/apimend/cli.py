"""Command-line entry point: `apimend scan | fix`."""

from __future__ import annotations

import asyncio
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated

import typer

from apimend import __version__
from apimend.errors import ApimendError, NotImplementedYetError
from apimend.log import configure_logging
from apimend.models import RunState
from apimend.orchestrator.pipeline import scan as run_scan
from apimend.registry.loader import load_manifest
from apimend.tools.openapi_spec import load_spec

app = typer.Typer(
    name="apimend",
    help="Dependabot for APIs: turn API changes into verified pull requests.",
    no_args_is_help=True,
    add_completion=False,
    pretty_exceptions_enable=False,
)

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
    Path,
    typer.Option(
        "--manifest",
        exists=True,
        file_okay=True,
        dir_okay=False,
        resolve_path=True,
        help="Migration manifest (YAML) describing the API release.",
    ),
]
SpecOpt = Annotated[
    Path,
    typer.Option(
        "--spec",
        exists=True,
        file_okay=True,
        dir_okay=False,
        resolve_path=True,
        help="OpenAPI spec (JSON or YAML) of the manifest's from_version.",
    ),
]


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
        if not sites:
            lines.append("  (no affected call sites)")
        locations = [f"{s.file}:{s.line}:{s.column}" for s in sites]
        loc_width = max(map(len, locations), default=0)
        client_width = max((len(s.client) for s in sites), default=0)
        for location, site in zip(locations, sites, strict=True):
            lines.append(
                f"  {location:<{loc_width}}  {site.client:<{client_width}}  {site.operation}"
            )
    noun = "change" if len(state.events) == 1 else "changes"
    site_noun = "call site" if total == 1 else "call sites"
    lines.append(f"{total} affected {site_noun} across {len(state.events)} {noun}.")
    return "\n".join(lines)


@app.command()
def scan(
    repo: RepoArg,
    manifest: ManifestOpt,
    spec: SpecOpt,
    json_output: Annotated[
        bool, typer.Option("--json", help="Print the run state as JSON instead of a table.")
    ] = False,
) -> None:
    """Find call sites affected by API changes. Makes no edits."""
    with _user_errors():
        state = asyncio.run(run_scan(repo, load_manifest(manifest), load_spec(spec)))
        typer.echo(state.model_dump_json(indent=2) if json_output else _render_table(state))


@app.command()
def fix(repo: RepoArg) -> None:
    """Run the full pipeline: find, fix and verify affected call sites."""
    with _user_errors():
        raise NotImplementedYetError("fix", planned_in="S2")
