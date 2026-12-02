"""Command-line entry point: `apimend scan | fix`."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated

import typer

from apimend import __version__
from apimend.errors import ApimendError, NotImplementedYetError
from apimend.log import configure_logging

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


@app.command()
def scan(repo: RepoArg) -> None:
    """Find call sites affected by API changes. Makes no edits."""
    with _user_errors():
        raise NotImplementedYetError("scan", planned_in="S1")


@app.command()
def fix(repo: RepoArg) -> None:
    """Run the full pipeline: find, fix and verify affected call sites."""
    with _user_errors():
        raise NotImplementedYetError("fix", planned_in="S2")
