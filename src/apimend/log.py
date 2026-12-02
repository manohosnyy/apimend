"""structlog setup.

Logs go to stderr so stdout stays clean for command output (`--json`). A redaction
processor runs on every event: request bodies, headers, credentials and tokens are
never written, even if a caller passes them by mistake (CLAUDE.md, Code conventions).
"""

from __future__ import annotations

import io
import logging
import sys
from collections.abc import Mapping, MutableMapping
from typing import Any, TextIO, cast

import structlog

from apimend.errors import ConfigError

REDACTED = "[redacted]"

_SENSITIVE_EXACT = frozenset(
    {
        "authorization",
        "proxy_authorization",
        "cookie",
        "set_cookie",
        "headers",
        "body",
        "json",
        "data",
        "content",
        "payload",
        "password",
        "passwd",
        "credentials",
        "api_key",
        "apikey",
    }
)
_SENSITIVE_FRAGMENTS = ("token", "secret", "password")

_LEVELS = {
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "warning": logging.WARNING,
    "error": logging.ERROR,
}


def _is_sensitive(key: str) -> bool:
    normalized = key.lower().replace("-", "_")
    return (
        normalized in _SENSITIVE_EXACT
        or normalized.endswith("_key")
        or any(fragment in normalized for fragment in _SENSITIVE_FRAGMENTS)
    )


def _redact(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            k: REDACTED if isinstance(k, str) and _is_sensitive(k) else _redact(v)
            for k, v in value.items()  # pyright: ignore[reportUnknownVariableType]
        }
    if isinstance(value, list | tuple):
        return [_redact(item) for item in value]  # pyright: ignore[reportUnknownVariableType]
    return value


class _CurrentStderr(io.TextIOBase):
    """Writes to whatever `sys.stderr` is at write time, not at configure time, so a
    swapped-out stream (test runners, CliRunner) is never written to after it closes."""

    def write(self, s: str, /) -> int:
        return sys.stderr.write(s)

    def flush(self) -> None:
        sys.stderr.flush()


def redact_sensitive(
    _logger: Any, _method_name: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    """structlog processor: replace sensitive values, including inside nested mappings."""
    for key, value in list(event_dict.items()):
        event_dict[key] = REDACTED if _is_sensitive(key) else _redact(value)
    return event_dict


def configure_logging(
    level: str = "info", *, json_output: bool = False, stream: TextIO | None = None
) -> None:
    """Configure structlog for the process. Call once, at CLI start-up."""
    try:
        numeric_level = _LEVELS[level.lower()]
    except KeyError:
        valid = ", ".join(_LEVELS)
        raise ConfigError(f"unknown log level {level!r}; expected one of: {valid}") from None

    # Tracebacks are plain text without local variables: locals routinely hold headers
    # and tokens, and they are rendered after `redact_sensitive` has run.
    processors: list[structlog.typing.Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        redact_sensitive,
    ]
    if json_output:
        processors += [structlog.processors.format_exc_info, structlog.processors.JSONRenderer()]
    else:
        processors.append(
            structlog.dev.ConsoleRenderer(exception_formatter=structlog.dev.plain_traceback)
        )
    structlog.configure(
        processors=processors,
        wrapper_class=structlog.make_filtering_bound_logger(numeric_level),
        logger_factory=structlog.PrintLoggerFactory(file=stream or cast(TextIO, _CurrentStderr())),
        cache_logger_on_first_use=False,
    )


class _NamedLogger:
    """Resolves the structlog logger on every call, never at creation time.

    Modules create loggers at import time, before the CLI calls `configure_logging`.
    `structlog.get_logger().bind()` would freeze structlog's defaults (stdout, debug
    level) into such a logger and pollute `--json` output on stdout.
    """

    def __init__(self, name: str) -> None:
        self._name = name

    def __getattr__(self, attr: str) -> Any:
        # Bind after creation: `get_logger(logger=...)` collides with wrap_logger's parameter.
        return getattr(structlog.get_logger().bind(logger=self._name), attr)


def get_logger(name: str) -> structlog.typing.FilteringBoundLogger:
    """Return a logger tagged with `logger=<name>` that follows the current configuration."""
    return cast(structlog.typing.FilteringBoundLogger, _NamedLogger(name))
