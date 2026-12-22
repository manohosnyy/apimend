"""Which API version a locked SDK release sends when the code sets none.

Deterministic: no LLM, no network. The table (`SdkPins`) is data the caller passes in
(`registry/sdk-pins.yaml`). The SDK's version comes from the files that name one exactly:
`uv.lock`, `poetry.lock`, `Pipfile.lock`, and `stripe==X` in `pyproject.toml`,
`requirements*.txt` and `requirements/*.txt`. A range (`stripe>=12`) names none, and a
package taken from git, a path or a URL may send anything, so neither is read. Files are
looked for in the directories a scan reads.

A pre-release, and a release newer than the table covers, map to nothing: their version
is not known, and no version is better than a guessed one.
"""

from __future__ import annotations

import json
import re
import tomllib
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Sequence
from pathlib import Path
from typing import Any, Self, cast

from pydantic import BaseModel, ConfigDict, model_validator

from apimend.log import get_logger
from apimend.tools.code_search import iter_files

_log = get_logger("apimend.tools.sdk_versions")

# Scanned repos may be untrusted: a lock file larger than this is not read.
MAX_LOCK_BYTES = 20 * 1024 * 1024
_RELEASE = re.compile(r"(\d{1,6})\.(\d{1,6})(?:\.(\d{1,6}))?")
_VERSION = r"[0-9][A-Za-z0-9.!+_-]{0,63}"
_QUOTED = re.compile(r"""\"([^"]*)"|'([^']*)'""")


def release_key(version: str) -> tuple[int, int, int] | None:
    """`14.4.1` as numbers, or None when it is no final release (`15.0.0b1`)."""
    match = _RELEASE.fullmatch(version)
    if match is None:
        return None
    major, minor, patch = match.groups(default="0")
    return int(major), int(minor), int(patch)


class SdkPin(BaseModel):
    """The first release of an SDK that sends `api_version` by default."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    since: str
    api_version: str


class SdkPins(BaseModel):
    """Every default API version of one SDK, oldest first."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    provider: str
    package: str
    through: str  # the newest release the table covers
    pins: tuple[SdkPin, ...]

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        keys = [release_key(v) for v in (*(p.since for p in self.pins), self.through)]
        known = [k for k in keys if k is not None]
        if not self.pins or len(known) != len(keys):
            raise ValueError(f"{self.package}: pins need final release versions")
        if known[:-1] != sorted(set(known[:-1])) or known[-1] < known[-2]:
            raise ValueError(f"{self.package}: pins must be in release order, up to `through`")
        return self

    def api_version(self, version: str) -> tuple[str | None, str | None]:
        """(the API version this release sends, None), or (None, why it isn't known)."""
        key = release_key(version)
        if key is None:
            return None, f"{self.package} {version} is a pre-release apimend has no version for"
        if key > (release_key(self.through) or key):
            return None, (
                f"{self.package} {version} is newer than {self.through}, the newest apimend knows"
            )
        sent = [p.api_version for p in self.pins if (release_key(p.since) or key) <= key]
        if not sent:
            return None, (
                f"{self.package} {version} sends no version of its own, so the account's "
                "default applies"
            )
        return sent[-1], None


class LockedVersion(BaseModel):
    """One exact version of a package, and where it is written."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    version: str
    file: str  # POSIX path relative to the scanned root
    line: int  # 1-based


def _table(value: object) -> dict[str, Any]:
    return cast("dict[str, Any]", value) if isinstance(value, dict) else {}


def _strings(value: object) -> Iterator[str]:
    if isinstance(value, list):
        yield from (v for v in cast("list[object]", value) if isinstance(v, str))


def _document(loads: Callable[[str], object], text: str) -> dict[str, Any]:
    """The parsed file, empty when it can't be parsed. A hostile file makes a parser raise
    more than its own error: deep nesting, or a number too long to convert."""
    try:
        return _table(loads(text))
    except (ValueError, RecursionError):
        return {}


def _published(package: dict[str, Any]) -> bool:
    """Whether a lock entry is the published release, not a git, path or URL source:
    no `source`, uv's `{ registry = ... }`, or Poetry's `legacy` (a private index)."""
    source: object = package.get("source")
    if not isinstance(source, dict):
        return source is None
    table = cast("dict[str, object]", source)
    return "registry" in table or table.get("type") == "legacy"


def _toml_versions(text: str, package: str) -> Iterator[tuple[str, int]]:
    entries: object = _document(tomllib.loads, text).get("package")
    if not isinstance(entries, list):
        return
    tables = [
        cast("dict[str, Any]", e) for e in cast("list[object]", entries) if isinstance(e, dict)
    ]
    named = [e for e in tables if e.get("name") == package]
    lines = text.splitlines()
    name = f'name = "{package}"'
    places = [
        n + 1
        for n in range(1, len(lines))
        if lines[n].strip() == name and lines[n - 1].strip() == "[[package]]"
    ]
    if len(places) != len(named):  # not written by the tool itself: the file is enough
        places = [1] * len(named)
    for entry, line in zip(named, places, strict=True):
        version: object = entry.get("version")
        if isinstance(version, str) and re.fullmatch(_VERSION, version) and _published(entry):
            yield version, line


def _exact(package: str) -> re.Pattern[str]:
    """A requirement for one exact version of `package`, which is group 1."""
    return re.compile(
        # One way to match each run of spaces, so a hostile line takes linear time.
        rf"\s*{re.escape(package)}\s*(?:\[[^\]]*\]\s*)?={{2,3}}\s*({_VERSION})\s*(?:$|[;#\\]|--)",
        re.IGNORECASE,
    )


def _requirement_versions(text: str, package: str) -> Iterator[tuple[str, int]]:
    exact = _exact(package)
    for number, line in enumerate(text.splitlines(), 1):
        if match := exact.match(line):
            yield match.group(1), number


def _pipfile_versions(text: str, package: str) -> Iterator[tuple[str, int]]:
    data = _document(json.loads, text)
    sections = [_table(data[s]) for s in data if s in ("default", "develop")]
    entries = [_table(s[package]) for s in sections if package in s]
    key = re.compile(rf'\s*"{re.escape(package)}"\s*:')
    places = [n for n, line in enumerate(text.splitlines(), 1) if key.match(line)]
    if len(places) != len(entries):  # not written by pipenv itself: the file is enough
        places = [1] * len(entries)
    for entry, line in zip(entries, places, strict=True):
        version: object = entry.get("version")
        if (
            isinstance(version, str)
            and (match := re.fullmatch(f"==({_VERSION})", version))
            and not entry.keys() & {"git", "path", "file"}
        ):
            yield match.group(1), line


def _from_an_index(project: dict[str, Any], package: str) -> bool:
    """Whether uv installs the release a dependency names: `[tool.uv.sources]` can put a
    git, path, URL or workspace source in its place."""
    sources = _table(_table(_table(project.get("tool")).get("uv")).get("sources"))
    for name, source in sources.items():
        if name.lower() == package:
            each = cast("list[object]", source) if isinstance(source, list) else [source]
            return all("index" in _table(s) for s in each)
    return True


def _pyproject_versions(text: str, package: str) -> Iterator[tuple[str, int]]:
    data = _document(tomllib.loads, text)
    if not _from_an_index(data, package):
        return
    project = _table(data.get("project"))
    lists: Iterable[object] = (
        project.get("dependencies"),
        *_table(project.get("optional-dependencies")).values(),
        *_table(data.get("dependency-groups")).values(),
    )
    exact = _exact(package)
    found = [(m.group(1), r) for each in lists for r in _strings(each) if (m := exact.match(r))]
    places: dict[str, list[int]] = {requirement: [] for _, requirement in found}
    for number, line in enumerate(text.splitlines(), 1):
        for quoted in _QUOTED.finditer(line):
            requirement = quoted.group(1) or quoted.group(2)
            if requirement in places:
                places[requirement].append(number)
    counts = Counter(requirement for _, requirement in found)
    # Written elsewhere too (a comment, another tool's table): the file is enough.
    lines = {
        r: iter(places[r] if len(places[r]) == count else [1] * count)
        for r, count in counts.items()
    }
    for version, requirement in found:
        yield version, next(lines[requirement])


_READERS: dict[str, Callable[[str, str], Iterator[tuple[str, int]]]] = {
    "uv.lock": _toml_versions,
    "poetry.lock": _toml_versions,
    "Pipfile.lock": _pipfile_versions,
    "pyproject.toml": _pyproject_versions,
}


def _is_read(path: Path) -> bool:
    """`path` is relative to the scanned root, whose own name says nothing."""
    if path.name in _READERS:
        return True
    in_directory = path.parent.name == "requirements"
    return path.suffix == ".txt" and (in_directory or path.name.startswith("requirements"))


def locked_versions(root: Path, package: str) -> list[LockedVersion]:
    """Every exact version of `package` under `root`, sorted by file and line."""
    found: list[LockedVersion] = []
    for path in iter_files(root, lambda name: name in _READERS or name.endswith(".txt")):
        relative = path.relative_to(root)
        if not _is_read(relative):
            continue
        file = relative.as_posix()
        try:
            if path.stat().st_size > MAX_LOCK_BYTES:
                _log.warning("sdk_versions.skipped_file", file=file, reason="too_large")
                continue
            text = path.read_bytes().decode("utf-8-sig")
        except (OSError, UnicodeDecodeError) as exc:
            _log.warning("sdk_versions.skipped_file", file=file, reason=type(exc).__name__)
            continue
        read = _READERS.get(path.name, _requirement_versions)
        versions = sorted(read(text, package), key=lambda found: found[1])
        found += [LockedVersion(version=v, file=file, line=n) for v, n in versions]
    return found


def sdk_for(sdks: Sequence[SdkPins], provider: str) -> SdkPins | None:
    return next((s for s in sdks if s.provider == provider), None)
