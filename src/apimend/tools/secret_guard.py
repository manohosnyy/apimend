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
from fnmatch import fnmatch
from pathlib import PurePosixPath
from typing import Literal

from pydantic import BaseModel, ConfigDict

from apimend.errors import SecretGuardError

SecretRule = Literal["literal_credential", "secret_reference_changed", "secret_config_touched"]

SECRET_CONFIG_PATTERNS = (
    ".env",
    ".env.*",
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
_REFERENCE = re.compile(
    r"""environ\s*\[\s*['"](?P<a>[^'"]+)['"]\s*\]"""
    r"""|environ\.get\(\s*['"](?P<b>[^'"]+)['"]"""
    r"""|getenv\(\s*['"](?P<c>[^'"]+)['"]"""
    r"""|\bsecrets\.(?P<d>[A-Za-z_][A-Za-z0-9_]*)"""
)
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


class SecretViolation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    file: str
    rule: SecretRule
    detail: str


@dataclass
class _FileDiff:
    path: str
    added: list[tuple[int, str]] = field(default_factory=list[tuple[int, str]])
    removed: list[str] = field(default_factory=list[str])


def _strip_prefix(path: str) -> str | None:
    path = path.split("\t", 1)[0]
    if path == "/dev/null":
        return None
    return path[2:] if path.startswith(("a/", "b/")) else path


def _parse(diff: str) -> list[_FileDiff]:
    files: list[_FileDiff] = []
    current: _FileDiff | None = None
    old_path: str | None = None
    new_line = 0
    for line in diff.splitlines():
        if line.startswith("--- "):
            old_path = _strip_prefix(line[4:])
        elif line.startswith("+++ "):
            path = _strip_prefix(line[4:]) or old_path or "<unknown>"
            current = _FileDiff(path=path)
            files.append(current)
        elif line.startswith("@@"):
            match = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)", line)
            new_line = int(match.group(1)) if match else 0
        elif current is None:
            continue
        elif line.startswith("+"):
            current.added.append((new_line, line[1:]))
            new_line += 1
        elif line.startswith("-"):
            current.removed.append(line[1:])
        elif line.startswith(" "):
            new_line += 1
    return files


def _references(lines: list[str]) -> Counter[str]:
    names: Counter[str] = Counter()
    for line in lines:
        for match in _REFERENCE.finditer(line):
            names[next(g for g in match.groups() if g is not None)] += 1
    return names


def _is_secret_config(file: _FileDiff) -> bool:
    path = PurePosixPath(file.path)
    if any(fnmatch(path.name, pattern) for pattern in SECRET_CONFIG_PATTERNS):
        return True
    in_workflows = path.parts[:2] == (".github", "workflows")
    changed = [text for _, text in file.added] + file.removed
    return in_workflows and any("secrets." in text for text in changed)


def find_violations(diff: str) -> list[SecretViolation]:
    violations: list[SecretViolation] = []
    for file in _parse(diff):
        if _is_secret_config(file):
            violations.append(
                SecretViolation(
                    file=file.path,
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
