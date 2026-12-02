"""Blocks diffs that touch secrets (design principle 6, manifest spec §11).

Code may change *how* a credential is sent, never its value or where it comes from.
The guard reads a unified diff and rejects one that:
- adds a literal credential (`literal_credential`),
- changes which env var / secret is referenced (`secret_reference_changed`): per file,
  the names referenced on removed lines must equal those on added lines, so moving an
  unchanged `os.environ["K"]` into a new header format is fine,
- touches secret configuration (`secret_config_touched`).

Violation details name files, line numbers, rules and env-var *names*; never a value.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import PurePosixPath
from typing import Literal

from pydantic import BaseModel, ConfigDict

from apimend.errors import SecretGuardError

SecretRule = Literal[
    "literal_credential",
    "secret_reference_changed",
    "secret_config_touched",
    "uninspectable_change",  # binary or malformed diff: fail closed
]

SECRET_CONFIG_PATTERNS = (
    ".env",
    ".env.*",
    ".envrc",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "id_rsa*",
    "id_ed25519*",
    ".npmrc",
    ".pypirc",
    ".netrc",
    "credentials*",
    "*secret*",
)
# A literal env reference, matched only at an `_ENV_ACCESS` token's own offset.
_LITERAL_ENV = re.compile(
    r"""environ\s*\[\s*['"](?P<a>[^'"]+)['"]\s*\]"""
    r"""|environ\.get\(\s*['"](?P<b>[^'"]+)['"]\s*[,)]"""
    r"""|getenv\(\s*['"](?P<c>[^'"]+)['"]\s*[,)]"""
)
_SECRETS_REF = re.compile(
    r"""\bsecrets(?:\.([A-Za-z_][A-Za-z0-9_-]*)|\[\s*['"]([^'"]+)['"]\s*\])"""
)
_SECRETS_CONTEXT = re.compile(r"\bsecrets\b")
_CREDENTIALS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (name, re.compile(pattern))
    for name, pattern in (
        ("Stripe-style secret key", r"\b[sr]k_(?:live|test)_[0-9A-Za-z]{10,}"),
        ("GitHub token", r"\bgh[pousr]_[0-9A-Za-z]{30,}"),
        ("GitHub fine-grained token", r"\bgithub_pat_[0-9A-Za-z_]{20,}"),
        ("AWS access key id", r"\bAKIA[0-9A-Z]{16}\b"),
        ("Slack token", r"\bxox[abposr]-[0-9A-Za-z-]{10,}"),
        ("OpenAI-style key", r"\bsk-[A-Za-z0-9_-]{20,}"),
        ("private key", r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
        ("literal Authorization value", r"""["'](?:Bearer|token|Basic) [A-Za-z0-9._~+/=-]{16,}"""),
        (
            "credential assigned a literal",
            r"""(?i)(?:api_?key|secret|password|token)["']?\s*[:=]\s*["'][^"'{}\s]{8,}["']""",
        ),
    )
)


_ENV_ACCESS = re.compile(r"\b(?:environb?|getenvb?)\b")
_NON_LITERAL = "<non-literal environment access>"
_HUNK = re.compile(r"@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_DIFF_GIT = re.compile(r"a/(.*) b/(.*)$")
_C_ESCAPES = {"a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13, '"': 34, "\\": 92}


class SecretViolation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    file: str
    rule: SecretRule
    detail: str


@dataclass
class _FileDiff:
    paths: list[str] = field(default_factory=list[str])  # every name the file had (old, new)
    added: list[tuple[int, str]] = field(default_factory=list[tuple[int, str]])
    removed: list[str] = field(default_factory=list[str])
    hunks: int = 0
    uninspectable: str | None = None

    @property
    def path(self) -> str:
        return self.paths[-1] if self.paths else "<unknown>"

    def add_path(self, path: str | None) -> None:
        if path is not None and path not in self.paths:
            self.paths.append(path)


class _Unparseable(Exception):
    pass


def _read_quoted(text: str) -> tuple[str, str]:
    """Decode git's C-quoted path at the start of `text`; return (path, rest)."""
    raw = bytearray()
    i = 1
    while i < len(text):
        char = text[i]
        if char == '"':
            return raw.decode("utf-8", errors="replace"), text[i + 1 :]
        if char != "\\":
            raw += char.encode("utf-8")
            i += 1
            continue
        escape = text[i + 1 : i + 2]
        if escape in _C_ESCAPES:
            raw.append(_C_ESCAPES[escape])
            i += 2
        elif re.fullmatch(r"[0-7]{3}", text[i + 1 : i + 4]):
            raw.append(int(text[i + 1 : i + 4], 8))
            i += 4
        else:
            raise _Unparseable(text)
    raise _Unparseable(text)


def _path_token(text: str) -> str:
    """A `---` / `+++` / `rename` path: C-quoted, or plain up to a tab."""
    if text.startswith('"'):
        return _read_quoted(text)[0]
    return text.split("\t", 1)[0]


def _strip_prefix(path: str) -> str | None:
    if path == "/dev/null":
        return None
    return path[2:] if path.startswith(("a/", "b/")) else path


def _diff_git_paths(rest: str) -> tuple[str, str]:
    """The two paths of `diff --git <a> <b>`, quoted or not."""
    if '"' not in rest:
        match = _DIFF_GIT.match(rest)
        if match is None:
            raise _Unparseable(rest)
        return match.group(1), match.group(2)
    if rest.startswith('"'):
        first, rest = _read_quoted(rest)
        rest = rest.removeprefix(" ")
    else:
        first, _, rest = rest.partition(' "')
        rest = '"' + rest
    second = _read_quoted(rest)[0] if rest.startswith('"') else rest
    if not first.startswith("a/") or not second.startswith("b/"):
        raise _Unparseable(rest)
    return first[2:], second[2:]


class _Parser:
    """Unified diff -> per-file changes. Lines inside a hunk are content, never headers:
    hunk line counts decide where a hunk ends."""

    def __init__(self) -> None:
        self.files: list[_FileDiff] = []
        self._file: _FileDiff | None = None
        self._old = self._new = 0  # lines left in the open hunk
        self._line = 0  # next line number on the new side

    def _start_file(self) -> _FileDiff:
        self._file = _FileDiff()
        self.files.append(self._file)
        return self._file

    def _current(self) -> _FileDiff:
        return self._file or self._start_file()

    def feed(self, line: str) -> None:
        if self._old > 0 or self._new > 0:
            self._hunk_line(line)
            return
        try:
            self._header_line(line)
        except _Unparseable:
            self._current().uninspectable = "unparseable diff header"

    def finish(self) -> list[_FileDiff]:
        if (self._old > 0 or self._new > 0) and self._file is not None:
            self._file.uninspectable = "a hunk is shorter than its header says"
        return self.files

    def _hunk_line(self, line: str) -> None:
        file = self._current()
        marker, text = line[:1], line[1:]
        if marker in (" ", ""):
            self._old, self._new, self._line = self._old - 1, self._new - 1, self._line + 1
        elif marker == "-":
            self._old -= 1
            file.removed.append(text)
        elif marker == "+":
            self._new -= 1
            file.added.append((self._line, text))
            self._line += 1
        elif marker == "\\":
            return  # "\ No newline at end of file"
        else:
            file.uninspectable = "unexpected line inside a hunk"
            self._old = self._new = 0
            return
        if self._old < 0 or self._new < 0:
            file.uninspectable = "a hunk is longer than its header says"
            self._old = self._new = 0

    def _header_line(self, line: str) -> None:
        if line.startswith("diff --git "):
            file = self._start_file()
            old, new = _diff_git_paths(line[len("diff --git ") :])
            file.add_path(old)
            file.add_path(new)
        elif line.startswith("--- "):
            # Reuse the file a `diff --git` line opened; a plain diff starts a new one.
            current = self._file
            file = current if current is not None and not current.hunks else self._start_file()
            file.add_path(_strip_prefix(_path_token(line[4:])))
        elif line.startswith("+++ "):
            self._current().add_path(_strip_prefix(_path_token(line[4:])))
        elif line.startswith(("rename from ", "rename to ", "copy from ", "copy to ")):
            self._current().add_path(_path_token(line.split(" ", 2)[2]))
        elif line.startswith(("Binary files ", "GIT binary patch")):
            self._current().uninspectable = "binary change"
        elif line.startswith("@@"):
            match = _HUNK.match(line)
            file = self._current()
            if match is None:
                file.uninspectable = "malformed hunk header"
                return
            old, start, new = match.groups()
            self._old = 1 if old is None else int(old)
            self._new = 1 if new is None else int(new)
            self._line = int(start)
            file.hunks += 1


def _parse(diff: str) -> list[_FileDiff]:
    parser = _Parser()
    for line in diff.splitlines():
        parser.feed(line)
    return parser.finish()


def _references(lines: list[str]) -> Counter[str]:
    """Secret names referenced, plus a count of environment accesses with no literal name.

    Each `environ` / `getenv` token is classified at its own offset, so a literal
    reference elsewhere on the line can never stand in for a dynamic one."""
    names: Counter[str] = Counter()
    for line in lines:
        for match in _SECRETS_REF.finditer(line):
            names[match.group(1) or match.group(2)] += 1
        for access in _ENV_ACCESS.finditer(line):
            literal = _LITERAL_ENV.match(line, access.start())
            if literal is None:
                names[_NON_LITERAL] += 1
            else:
                names[next(g for g in literal.groups() if g is not None)] += 1
    return names


def _secret_config_path(file: _FileDiff) -> str | None:
    """The first of the file's names (old or new) that is secret configuration."""
    changed = [text for _, text in file.added] + file.removed
    for name in file.paths:
        path = PurePosixPath(name)
        if any(fnmatchcase(path.name.lower(), p) for p in SECRET_CONFIG_PATTERNS):
            return name
        in_workflows = tuple(p.lower() for p in path.parts[:2]) == (".github", "workflows")
        # Any mention of the `secrets` context, including `toJSON(secrets)`.
        if in_workflows and any(_SECRETS_CONTEXT.search(text) for text in changed):
            return name
    return None


def find_violations(diff: str) -> list[SecretViolation]:
    violations: list[SecretViolation] = []
    for file in _parse(diff):
        if file.uninspectable is not None:
            violations.append(
                SecretViolation(
                    file=file.path, rule="uninspectable_change", detail=file.uninspectable
                )
            )
        if (secret_path := _secret_config_path(file)) is not None:
            violations.append(
                SecretViolation(
                    file=secret_path,
                    rule="secret_config_touched",
                    detail="changes to secret configuration need a human",
                )
            )
        before, after = _references(file.removed), _references([t for _, t in file.added])
        if before != after:
            gone = ", ".join(sorted((before - after).elements())) or "none"
            new = ", ".join(sorted((after - before).elements())) or "none"
            violations.append(
                SecretViolation(
                    file=file.path,
                    rule="secret_reference_changed",
                    detail=f"secret references removed: {gone}; added: {new}",
                )
            )
        for number, text in file.added:
            for name, pattern in _CREDENTIALS:
                if pattern.search(text):
                    violations.append(
                        SecretViolation(
                            file=file.path,
                            rule="literal_credential",
                            detail=f"line {number}: looks like a {name}",
                        )
                    )
                    break
    return violations


def ensure_safe(diff: str) -> None:
    """Raise `SecretGuardError` listing every violation in `diff`."""
    violations = find_violations(diff)
    if violations:
        raise SecretGuardError(
            "diff touches secrets: "
            + "; ".join(f"{v.file}: {v.rule}: {v.detail}" for v in violations)
        )
