"""Blocks diffs that touch secrets (design principle 6, manifest spec §11).

Code may change *how* a credential is sent, never its value or where it comes from.
The guard reads a unified diff and rejects one that:
- adds a literal credential (`literal_credential`). One exemption, for the scheme
  rewrite of `change_auth_header` and its test updater: an added line is not new when it
  replaces, in place, a removed line that is the same text except for the known scheme
  word before the credential (`token` / `Bearer` / `Basic`) and one header-name string
  literal, with the same credentials on both (see `_rewritten_in_place`). In place means
  the same change block (the `-` / `+` lines between two context lines) and the same
  offset in it. Any other added credential is flagged: a literal moved to another line,
  block or file, a value with text appended, keys swapped between lines. A file section
  that names more than one path, or carries a rename / copy / similarity header, gets no
  exemption; a quoted path that is not valid UTF-8 makes its section uninspectable,
- changes which env var / secret is referenced (`secret_reference_changed`): per file,
  the names referenced on removed lines must equal those on added lines, so moving an
  unchanged `os.environ["K"]` into a new header format is fine,
- touches secret configuration (`secret_config_touched`).

The diff is compared per line, so it misses a name changed on the middle line of a
multi-line call, through an alias (`E = os.environ`), or via `settings.X` / `config(...)`.
`find_python_violations` closes those gaps for Python files by comparing the secret
references of the whole file before and after, read from its AST. A removed assignment to
a credential-like name or attribute (`token`, `self.token`: attributes are keyed by their
whole target), or to one bound to a string literal elsewhere in the file, is a change too
when the new file still uses it (a name bound or read; an attribute name used on any
object): the code may fall back to an older value. So is an `auth` helper taken from a
module other than the one it came from before (`from b import auth`, `y.auth.X`), or a
file's first one taken from a module outside `requests`, `httpx` and `github`; dropping
one passes.

Violation details name files, line numbers, rules and env-var *names*; never a value.
"""

from __future__ import annotations

import ast
import re
from collections import Counter
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
from typing import Literal, cast

from pydantic import BaseModel, ConfigDict

from apimend.errors import SecretGuardError
from apimend.tools import sandbox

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
        (
            "literal Authorization value",
            r"""["'](?:Bearer|token|Basic) (?P<credential>[A-Za-z0-9._~+/=-]{16,})""",
        ),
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
    # Where each added line sits, and each removed line's text by place: (change block,
    # offset in the block's `+` / `-` lines). Only lines at the same place pair up.
    added_at: list[tuple[int, int]] = field(default_factory=list[tuple[int, int]])
    removed_at: dict[tuple[int, int], str] = field(default_factory=dict[tuple[int, int], str])
    renamed_or_copied: bool = False
    hunks: int = 0
    uninspectable: str | None = None

    @property
    def path(self) -> str:
        return self.paths[-1] if self.paths else "<unknown>"

    def add_path(self, path: str | None) -> None:
        if path is not None and path not in self.paths:
            self.paths.append(path)


class _Unparseable(Exception):
    def __init__(self, text: str, reason: str = "unparseable diff header") -> None:
        super().__init__(text)
        self.reason = reason


def _read_quoted(text: str) -> tuple[str, str]:
    """Decode git's C-quoted path at the start of `text`; return (path, rest)."""
    raw = bytearray()
    i = 1
    while i < len(text):
        char = text[i]
        if char == '"':
            # Strict: a lossy decode could make two different names look the same.
            try:
                return raw.decode("utf-8"), text[i + 1 :]
            except UnicodeDecodeError:
                raise _Unparseable(text, "a quoted path is not valid UTF-8") from None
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
        self._block = 0  # change block: a run of `-` / `+` lines between context lines
        self._block_removed = self._block_added = 0  # lines of each kind in the block

    def _next_block(self) -> None:
        self._block += 1
        self._block_removed = self._block_added = 0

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
        except _Unparseable as exc:
            self._current().uninspectable = exc.reason

    def finish(self) -> list[_FileDiff]:
        if (self._old > 0 or self._new > 0) and self._file is not None:
            self._file.uninspectable = "a hunk is shorter than its header says"
        return self.files

    def _hunk_line(self, line: str) -> None:
        file = self._current()
        marker, text = line[:1], line[1:]
        if marker in (" ", ""):
            self._old, self._new, self._line = self._old - 1, self._new - 1, self._line + 1
            self._next_block()
        elif marker == "-":
            self._old -= 1
            file.removed.append(text)
            file.removed_at[(self._block, self._block_removed)] = text
            self._block_removed += 1
        elif marker == "+":
            self._new -= 1
            file.added.append((self._line, text))
            file.added_at.append((self._block, self._block_added))
            self._block_added += 1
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
            file = self._current()
            file.renamed_or_copied = True
            file.add_path(_path_token(line.split(" ", 2)[2]))
        elif line.startswith(("similarity index ", "dissimilarity index ")):
            self._current().renamed_or_copied = True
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
            self._next_block()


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
        violations += _added_credentials(file)
    return violations


def _credentials(text: str) -> list[tuple[str, str]]:
    """Each credential match on a line as `(pattern name, credential text)`: the part
    after the scheme word for a literal `Authorization` value, else the whole match."""
    found: list[tuple[str, str]] = []
    for name, pattern in _CREDENTIALS:
        for match in pattern.finditer(text):
            credential = "credential" in pattern.groupindex
            found.append((name, match.group("credential") if credential else match.group(0)))
    return found


# The parts of a line `_rewritten_in_place` lets differ: a known scheme word right after
# a quote and before a space (`"token <k>"`), and a quoted header-name literal.
_SLOTS = re.compile(
    r"""(?P<header>(["'])[A-Za-z0-9-]{1,100}\2)"""
    r"""|(?<=["'])(?P<scheme>Bearer|token|Basic)(?= )"""
)


def _slots(text: str) -> tuple[list[str], list[tuple[str, str]]]:
    """`text` split into its fixed parts and its `_SLOTS` as `(kind, text)`."""
    fixed: list[str] = []
    slots: list[tuple[str, str]] = []
    end = 0
    for match in _SLOTS.finditer(text):
        fixed.append(text[end : match.start()])
        kind = "header" if match.group("header") is not None else "scheme"
        slots.append((kind, match.group(0)))
        end = match.end()
    fixed.append(text[end:])
    return fixed, slots


def _rewritten_in_place(removed: str, added: str) -> bool:
    """Whether `added` is `removed` with at most one scheme word and at most one
    header-name literal changed, and the very same credentials. This is all the auth
    scheme rewrite does to a line; it never changes, moves or adds a credential."""
    if Counter(_credentials(removed)) != Counter(_credentials(added)):
        return False
    old_fixed, old_slots = _slots(removed)
    new_fixed, new_slots = _slots(added)
    if old_fixed != new_fixed or [k for k, _ in old_slots] != [k for k, _ in new_slots]:
        return False
    changed = Counter(
        k for (k, old), (_, new) in zip(old_slots, new_slots, strict=True) if old != new
    )
    return changed["scheme"] <= 1 and changed["header"] <= 1


def _added_credentials(file: _FileDiff) -> list[SecretViolation]:
    """`literal_credential` for each added line with a credential, unless it is the
    removed line at the same place rewritten in place (`_rewritten_in_place`). A section
    naming more than one path (a rename, a copy, or `---` / `+++` naming different
    files), or with a rename / copy / similarity header, gets no exemption: a copy keeps
    the old file and adds the new one."""
    exempt = len(file.paths) == 1 and not file.renamed_or_copied
    violations: list[SecretViolation] = []
    for (number, text), place in zip(file.added, file.added_at, strict=True):
        found = _credentials(text)
        if not found:
            continue
        removed = file.removed_at.get(place)
        if exempt and removed is not None and _rewritten_in_place(removed, text):
            continue
        violations.append(
            SecretViolation(
                file=file.path,
                rule="literal_credential",
                detail=f"line {number}: looks like a {found[0][0]}",
            )
        )
    return violations


def ensure_safe(diff: str) -> None:
    """Raise `SecretGuardError` listing every violation in `diff`."""
    violations = find_violations(diff)
    if violations:
        raise SecretGuardError(
            "diff touches secrets: "
            + "; ".join(f"{v.file}: {v.rule}: {v.detail}" for v in violations)
        )


# --- Python files, compared on their ASTs ---------------------------------------------

_SECRET_STORES = re.compile(r"(?i)^(settings|config|conf|secrets|vault|env)$")
_SECRET_NAME = re.compile(r"(?i)(api_?key|secret|password|passwd|token|credential|private_?key)")
# Names that don't look secret still often are: `config("STRIPE_KEY")`, `ACME_SK`.
_UPPER_SNAKE = re.compile(r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+")
_CREDENTIAL_PARTS = frozenset(
    {"KEY", "KEYS", "SK", "PK", "SECRET", "SECRETS", "TOKEN", "TOKENS", "PASSWORD", "PASSWD",
     "PWD", "AUTH", "CREDENTIAL", "CREDENTIALS", "APIKEY", "PAT", "BEARER"}
)  # fmt: skip
_ENV_OBJECTS = frozenset({"environ", "environb"})
_ENV_GETTERS = frozenset({"getenv", "getenvb"})
_ENV_OBJECT_METHODS = frozenset({"get", "setdefault", "pop"})
_NON_LITERAL_STORE = "<non-literal settings access>"
_BULK_STORE_ACCESS = frozenset(
    {"items", "values", "keys", "copy", "dict", "model_dump", "to_dict", "as_dict", "get"}
)


def _credential_like(name: str) -> bool:
    """Secret-named (`api_key`, `token`), or with a credential part (`STRIPE_KEY`,
    `ACME_SK`, `ACME_AUTH`). `BASE_URL` is not: migrations change URLs."""
    parts = set(re.split(r"[_\W]+", name.upper()))
    return _SECRET_NAME.search(name) is not None or bool(_CREDENTIAL_PARTS & parts)


def _last_name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _dotted(node: ast.expr) -> str | None:
    """`a.b.c` for a chain of names and attributes, else None."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return None if base is None else f"{base}.{node.attr}"
    return None


_TOP_LEVEL = "<top level>"
# Where a file's first auth helper may come from without review.
_KNOWN_AUTH_PACKAGES = frozenset({"requests", "httpx", "github"})


def _auth_base(dotted: str) -> str | None:
    """The part of a dotted module path before its first `auth` component (any case):
    `requests.auth.x` -> `requests`, `auth` -> `""`; None without one."""
    parts = dotted.split(".")
    for i, part in enumerate(parts):
        if part.lower() == "auth":
            return ".".join(parts[:i])
    return None


def _string(node: ast.expr | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


_NAMED_BINDINGS = (
    ast.ExceptHandler,
    ast.FunctionDef,
    ast.AsyncFunctionDef,
    ast.ClassDef,
    ast.MatchAs,
    ast.MatchStar,
    ast.MatchMapping,
)


def _bound_names(tree: ast.Module) -> Counter[str]:
    """How often each name is bound anywhere in the module, in any way."""
    bound: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store | ast.Del):
            bound.append(node.id)
        elif isinstance(node, ast.arg):
            bound.append(node.arg)
        elif isinstance(node, ast.alias):
            bound.append((node.asname or node.name).split(".")[0])
        elif isinstance(node, ast.Global | ast.Nonlocal):
            bound += node.names
        elif isinstance(node, _NAMED_BINDINGS):
            name: object = getattr(node, "name", None) or getattr(node, "rest", None)
            if isinstance(name, str):
                bound.append(name)
    return Counter(bound)


def _module_constants(tree: ast.Module) -> dict[str, str]:
    """Module-level names bound exactly once, to a string, and nowhere else."""
    bound = _bound_names(tree)
    constants: dict[str, str] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            target, value = stmt.targets[0], stmt.value
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            target, value = stmt.target, stmt.value
        else:
            continue
        text = _string(value)
        if isinstance(target, ast.Name) and text is not None and bound[target.id] == 1:
            constants[target.id] = text
    return constants


def _parents(tree: ast.Module) -> dict[int, ast.AST]:
    return {id(child): node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}


def _assignments(tree: ast.Module) -> list[tuple[str, ast.expr]]:
    pairs: list[tuple[str, ast.expr]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            pairs += [(t.id, node.value) for t in node.targets if isinstance(t, ast.Name)]
        elif (
            isinstance(node, ast.AnnAssign)
            and node.value is not None
            and isinstance(node.target, ast.Name)
        ):
            pairs.append((node.target.id, node.value))
    return pairs


def _target_keys(target: ast.expr) -> list[str]:
    """The keys an assignment target binds: a plain name by its name, an attribute by its
    whole target (`self.token`, never the bare `token`), tuple and starred targets by each
    element. Subscripts bind no key."""
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, ast.Attribute):
        return [ast.unparse(target)]
    if isinstance(target, ast.Tuple | ast.List):
        return [key for element in target.elts for key in _target_keys(element)]
    if isinstance(target, ast.Starred):
        return _target_keys(target.value)
    return []


def _assigned_keys(tree: ast.Module) -> list[tuple[str, ast.expr | None]]:
    """Every key assigned in the module, with the value when it is assigned whole (not
    through `+=` or a tuple)."""
    pairs: list[tuple[str, ast.expr | None]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                keys = _target_keys(target)
                whole = node.value if isinstance(target, ast.Name | ast.Attribute) else None
                pairs += [(key, whole) for key in keys]
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            pairs += [(key, node.value) for key in _target_keys(node.target)]
        elif isinstance(node, ast.AugAssign):
            pairs += [(key, None) for key in _target_keys(node.target)]
    return pairs


_ATTRIBUTE_FUNCTIONS = frozenset({"getattr", "setattr", "hasattr", "delattr"})


def _live_keys(tree: ast.Module) -> tuple[set[str], set[str]]:
    """Plain names bound or read anywhere in the module, and attribute names used on any
    object (`client.token`, `getattr(obj, "token")`): an attribute dropped from one
    object may still be read off another."""
    names = {name for name, count in _bound_names(tree).items() if count}
    attributes: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            attributes.add(node.attr)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in _ATTRIBUTE_FUNCTIONS
            and len(node.args) > 1
            and (attribute := _string(node.args[1])) is not None
        ):
            attributes.add(attribute)
    return names, attributes


def _attribute_name(key: str) -> str | None:
    """`token` for an attribute key (`self.token`), None for a plain name."""
    return key.rsplit(".", 1)[-1] if "." in key else None


def _removed_assignments(old: ast.Module, new: ast.Module) -> list[str]:
    """Watched keys with fewer assignments after the change than before, that the new
    file still uses: its value now comes from what is left, maybe an older one. A plain
    name is used when the new file binds or reads it; an attribute when the new file
    uses that attribute name on any object. Watched are credential-like names and keys
    bound to a string literal in the new file (an attribute by its name, on any object).
    A key the change stops using at all is a rename or a dropped feature."""
    before = Counter(key for key, _ in _assigned_keys(old))
    after_pairs = _assigned_keys(new)
    after = Counter(key for key, _ in after_pairs)
    literal = {
        _attribute_name(key) or key for key, value in after_pairs if _string(value) is not None
    }
    names, attributes = _live_keys(new)

    def watched(key: str) -> bool:
        attribute = _attribute_name(key)
        live = attribute in attributes if attribute is not None else key in names
        word = attribute or key
        return live and (_credential_like(word) or word in literal)

    return sorted(key for key, count in before.items() if after[key] < count and watched(key))


class _SecretReferences:
    """Secret references in one module, in source order: environment accesses (by name,
    or `_NON_LITERAL`), credential-like keys read from a settings-like store, UPPER_SNAKE
    credential-like string arguments of any call (`get_secret("ACME_KEY")`) and reads of
    credential-like UPPER_SNAKE names (`ACME_SK`), and credential-like names imported or
    read from an imported module (`from creds import key`, `creds.key`); the name
    `auth` is not tracked where it is used as a namespace or called.

    `auth_sources` holds every module an `auth` comes from, in any use: the importing
    module of `from requests import auth`, and the part before `.auth` of
    `import requests.auth`, `from requests.auth import X` or `requests.auth.X`. A chain's
    root must be bound by an import and is resolved to the module path it names
    (`import requests as rq; rq.auth.X` -> `requests`), so a local alias neither hides nor
    invents a source. A new source is a change when the file already had one (a swap),
    or when it is the file's first and comes from outside `_KNOWN_AUTH_PACKAGES`; a
    dropped one is not."""

    def __init__(self, tree: ast.Module) -> None:
        self._found: list[tuple[int, int, str, str]] = []
        self._os = {"os"}
        self._env_objects = set(_ENV_OBJECTS)
        self._env_getters = set(_ENV_GETTERS)
        self._stores: set[str] = set()
        self._imported: set[str] = set()
        # Each import-bound name with the module paths it is bound to.
        self._import_paths: dict[str, set[str]] = {}
        self._consumed: set[int] = set()
        self.auth_sources: set[str] = set()
        self._parents = _parents(tree)
        assigned = _assignments(tree)
        # `NAME = "ACME_KEY"; os.environ[NAME]`, when NAME is bound nowhere else.
        self._constants = _module_constants(tree)
        self._aliases(tree, assigned)
        self._collect(tree)
        self._found.sort()
        self.sequence = [name for _, _, name, _ in self._found]
        self.names = Counter(self.sequence)
        # Each read with where its value goes, so swapping two reads is a change.
        self.flows = Counter(f"{name} -> {flow}" for _, _, name, flow in self._found)
        # Only compared when an access can't be named: then any change to the code counts.
        self.dump = ast.dump(tree, include_attributes=False)

    def _aliases(self, tree: ast.Module, assigned: list[tuple[str, ast.expr]]) -> None:
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                self._os |= {a.asname for a in node.names if a.name == "os" and a.asname}
                self._imported |= {(a.asname or a.name).split(".")[0] for a in node.names}
                for a in node.names:
                    # `import a.b as x` binds `x` to `a.b`; `import a.b` binds `a` to `a`.
                    path = a.name if a.asname else a.name.split(".")[0]
                    self._import_paths.setdefault(a.asname or path, set()).add(path)
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    bound = alias.asname or alias.name
                    self._imported.add(bound)
                    # `from p import m as x` binds `x` to `p.m`, a module or an attribute.
                    prefix = "." * node.level + (node.module or "")
                    separator = "." if node.module else ""
                    self._import_paths.setdefault(bound, set()).add(prefix + separator + alias.name)
                    if node.module == "os" and alias.name in _ENV_OBJECTS:
                        self._env_objects.add(bound)
                    elif node.module == "os" and alias.name in _ENV_GETTERS:
                        self._env_getters.add(bound)
                    elif _SECRET_STORES.match(alias.name):
                        self._stores.add(bound)
        # Repeat until stable, so `E = os.environ; get = E.get` resolves in any order.
        changed = True
        while changed:
            changed = False
            for name, value in assigned:
                if self._is_env_object(value):
                    pool = self._env_objects
                elif self._is_env_getter(value):
                    pool = self._env_getters
                elif self._is_store(value):
                    pool = self._stores
                else:
                    continue
                if name not in pool:
                    pool.add(name)
                    changed = True

    def _is_env_object(self, node: ast.expr) -> bool:
        if isinstance(node, ast.Name):
            return node.id in self._env_objects
        return (
            isinstance(node, ast.Attribute)
            and node.attr in _ENV_OBJECTS
            and isinstance(node.value, ast.Name)
            and node.value.id in self._os
        )

    def _is_env_getter(self, node: ast.expr) -> bool:
        if isinstance(node, ast.Name):
            return node.id in self._env_getters
        if not isinstance(node, ast.Attribute):
            return False
        if node.attr in _ENV_GETTERS and isinstance(node.value, ast.Name):
            return node.value.id in self._os
        return node.attr in _ENV_OBJECT_METHODS and self._is_env_object(node.value)

    def _is_store(self, node: ast.expr) -> bool:
        if isinstance(node, ast.Name) and node.id in self._stores:
            return True
        name = _last_name(node)
        return name is not None and _SECRET_STORES.match(name) is not None

    def _add(self, node: ast.AST, name: str) -> None:
        position = (getattr(node, "lineno", 0), getattr(node, "col_offset", 0))
        self._found.append((*position, name, self._flow(node)))

    def _flow(self, node: ast.AST) -> str:
        """Where a read's value goes: the keyword, dict key or assignment target it
        ends up in, within its enclosing function."""
        child, parent = node, self._parents.get(id(node))
        destination = "expression"
        while parent is not None:
            if isinstance(parent, ast.keyword):
                destination = f"keyword {parent.arg}"
                break
            if isinstance(parent, ast.Dict) and child in parent.values:
                key = parent.keys[parent.values.index(cast(ast.expr, child))]
                destination = f"key {ast.unparse(key) if key is not None else '**'}"
                break
            if isinstance(parent, ast.Assign | ast.AugAssign | ast.AnnAssign):
                targets = parent.targets if isinstance(parent, ast.Assign) else [parent.target]
                destination = "assign " + ", ".join(ast.unparse(t) for t in targets)
                break
            if isinstance(parent, ast.Return):
                destination = "return"
                break
            if isinstance(parent, ast.stmt):
                destination = type(parent).__name__
                break
            child, parent = parent, self._parents.get(id(parent))
        scope = ""
        while parent is not None:
            if isinstance(parent, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                scope = parent.name + "." + scope
            parent = self._parents.get(id(parent))
        return scope + destination

    def _env(self, node: ast.AST, key: ast.expr | None) -> None:
        literal = _string(key)
        if literal is None and isinstance(key, ast.Name):
            literal = self._constants.get(key.id)
        self._add(node, literal if literal is not None else _NON_LITERAL)

    def _store(self, node: ast.AST, base: ast.expr, key: ast.expr | str | None, form: str) -> None:
        if self._is_env_object(base) or not self._is_store(base):
            return
        self._consumed.add(id(base))
        if isinstance(key, str) and (key.startswith("_") or key in _BULK_STORE_ACCESS):
            # `settings.__dict__[...]`, `settings.model_dump()`: names can't be known.
            self._add(node, _NON_LITERAL_STORE)
            if _SECRET_NAME.search(key):
                self._add(node, form.format(store=_last_name(base) or "?", key=key))
            return
        text = key if isinstance(key, str) else _string(key)
        if text is None and isinstance(key, ast.Name):
            text = self._constants.get(key.id)
        if text is None and key is not None:
            self._add(node, _NON_LITERAL_STORE)
        elif text is not None and _credential_like(text):
            self._add(node, form.format(store=_last_name(base) or "?", key=text))

    def _namespace_use(self, node: ast.AST) -> bool:
        """Used as a helper namespace or called: `requests.auth.X`, `auth(...)`."""
        parent = self._parents.get(id(node))
        return (isinstance(parent, ast.Attribute) and parent.value is node) or (
            isinstance(parent, ast.Call) and parent.func is node
        )

    def _helper_use(self, node: ast.Attribute) -> bool:
        """Called, or the base of a chain of attributes that is called:
        `Auth.Token(...)`, `ra.tokens.Basic(...)`."""
        child: ast.AST = node
        parent = self._parents.get(id(node))
        while isinstance(parent, ast.Attribute) and parent.value is child:
            child, parent = parent, self._parents.get(id(parent))
        return isinstance(parent, ast.Call) and parent.func is child

    def _auth_namespace(self, name: str) -> bool:
        """`auth` / `Auth` itself, or a name an import binds to a path ending in it
        (`import requests.auth as ra`)."""
        paths = self._import_paths.get(name, set())
        return name.lower() == "auth" or any(p.rsplit(".", 1)[-1].lower() == "auth" for p in paths)

    def _imported_attribute(self, node: ast.Attribute) -> None:
        """`creds.stripe_key`: a credential-like attribute of an imported module, named by
        the module path the import binds (`import creds.test as c; c.key` ->
        `creds.test.key`), so rebinding an alias is a change and renaming one is not.
        Settings-like stores, the environment object and the members of an auth helper
        namespace used as a helper (`Auth.Token(t)`) are not secret reads here; a value
        read off one (`auth.STRIPE_KEY`) is."""
        base = node.value
        if (
            isinstance(node.ctx, ast.Load)
            and isinstance(base, ast.Name)
            and base.id in self._imported
            and not self._is_store(base)
            and not self._is_env_object(base)
            and not (self._auth_namespace(base.id) and self._helper_use(node))
            and _credential_like(node.attr)
            and not (node.attr.lower() == "auth" and self._namespace_use(node))
        ):
            module = "|".join(sorted(self._import_paths.get(base.id, {base.id})))
            self._add(node, f"attribute {module}.{node.attr}")

    def _auth_attribute_source(self, node: ast.Attribute) -> None:
        """`requests.auth.X`: the dotted base before `.auth`, with its root resolved to the
        module path its import binds (`rq.sub.auth` after `import requests as rq` ->
        `requests.sub`). A root no import binds is not recorded."""
        base = _dotted(node.value)
        if not isinstance(node.ctx, ast.Load) or node.attr.lower() != "auth" or base is None:
            return
        root, _, rest = base.partition(".")
        for path in self._import_paths.get(root, set()):
            self.auth_sources.add(f"{path}.{rest}" if rest else path)

    def _auth_import_sources(self, node: ast.Import | ast.ImportFrom) -> None:
        """`import requests.auth`, `from requests.auth import X` -> `requests`;
        `from requests import auth` -> `requests` (relative modules keep their dots)."""
        if isinstance(node, ast.Import):
            for alias in node.names:
                base = _auth_base(alias.name)
                if base is not None:
                    self.auth_sources.add(base or _TOP_LEVEL)
            return
        dots, module = "." * node.level, node.module or ""
        base = _auth_base(module)
        if base is not None:
            self.auth_sources.add(dots + base or _TOP_LEVEL)
        if any(alias.name.lower() == "auth" for alias in node.names):
            self.auth_sources.add(dots + module)

    def _collect(self, tree: ast.Module) -> None:
        nodes = list(ast.walk(tree))
        # Imported names used other than as a namespace or callable (`auth` is exempt then).
        value_uses: dict[str, bool] = {}
        for n in nodes:
            if isinstance(n, ast.Name) and not self._namespace_use(n):
                value_uses[n.id] = True
        for node in nodes:
            if isinstance(node, ast.Subscript) and self._is_env_object(node.value):
                self._consumed.add(id(node.value))
                self._env(node, node.slice)
            elif isinstance(node, ast.Call) and self._is_env_getter(node.func):
                self._consumed.add(id(node.func))
                if isinstance(node.func, ast.Attribute):
                    self._consumed.add(id(node.func.value))
                self._env(node, node.args[0] if node.args else None)
            elif isinstance(node, ast.Subscript):
                self._store(node, node.value, node.slice, "{store}[{key}]")
            elif isinstance(node, ast.Attribute):
                self._store(node, node.value, node.attr, "{store}.{key}")
                self._imported_attribute(node)
                self._auth_attribute_source(node)
            elif isinstance(node, ast.Import):
                self._auth_import_sources(node)
            elif isinstance(node, ast.ImportFrom):
                self._auth_import_sources(node)
                # `from . import key` reads `.key`, `from creds import key` `creds.key`.
                module = "." * node.level + (f"{node.module}." if node.module else "")
                for alias in node.names:
                    if _credential_like(alias.name) and not (
                        alias.name.lower() == "auth"
                        and not value_uses.get(alias.asname or alias.name)
                    ):
                        # `from creds import stripe_key`: a credential name taken by import.
                        self._add(node, f"import {module}{alias.name}")
            if (
                isinstance(node, ast.Name)
                and isinstance(node.ctx, ast.Load)
                and _UPPER_SNAKE.fullmatch(node.id)
                and _credential_like(node.id)
            ):
                # `f"Bearer {ACME_KEY}"` -> `{ACME_LIVE_KEY}`: a swapped key constant.
                self._add(node, f"constant {node.id}")
            if not isinstance(node, ast.Call):
                continue
            for value in [*node.args, *(k.value for k in node.keywords)]:
                literal = _string(value)
                if (
                    literal is not None
                    and _UPPER_SNAKE.fullmatch(literal)
                    and _credential_like(literal)
                ):
                    # `get_secret("ACME_TEST_KEY")`: a helper reading a named secret.
                    self._add(value, f"argument {literal}")
            if isinstance(node.func, ast.Name) and node.func.id == "getattr" and node.args:
                key = node.args[1] if len(node.args) > 1 else None
                self._store(node, node.args[0], key, "{store}.{key}")
            elif node.args:
                if isinstance(node.func, ast.Attribute):
                    self._store(node, node.func.value, node.args[0], "{store}(" + "{key})")
                self._store(node, node.func, node.args[0], "{store}(" + "{key})")
        # Any other use of the environment object (`dict(os.environ)`, `E = os.environ`)
        # or of a settings-like store (`vars(settings)`, passing it on) is an access
        # whose names can't be known.
        for node in nodes:
            if not isinstance(node, ast.Name | ast.Attribute) or id(node) in self._consumed:
                continue
            if self._is_env_object(node):
                self._add(node, _NON_LITERAL)
            elif (
                isinstance(node, ast.Name)
                and isinstance(node.ctx, ast.Load)
                and self._is_store(node)
            ):
                self._add(node, _NON_LITERAL_STORE)


def find_python_violations(
    file: str, before: str | None, after: str | None
) -> list[SecretViolation]:
    """Compare the secret references of a whole Python file before and after a change.
    `None` stands for a file that doesn't exist on that side.

    Fails closed: a read whose value now goes elsewhere (another keyword, dict key or
    variable) or that changes place with another read counts as a change, and when
    either side has an access whose name can't be resolved, any change to the file's
    code counts too."""
    try:
        old_tree = ast.parse(before) if before is not None else None
        new_tree = ast.parse(after) if after is not None else None
    except (SyntaxError, ValueError) as exc:
        detail = cast(str, getattr(exc, "msg", None) or "cannot parse the file")
        return [
            SecretViolation(
                file=file, rule="uninspectable_change", detail=f"not valid Python: {detail}"
            )
        ]
    old = _SecretReferences(old_tree) if old_tree is not None else None
    new = _SecretReferences(new_tree) if new_tree is not None else None
    old_names = old.names if old else Counter[str]()
    new_names = new.names if new else Counter[str]()

    def violation(detail: str) -> list[SecretViolation]:
        return [SecretViolation(file=file, rule="secret_reference_changed", detail=detail)]

    if old_names != new_names:
        gone = ", ".join(sorted((old_names - new_names).elements())) or "none"
        added = ", ".join(sorted((new_names - old_names).elements())) or "none"
        return violation(f"secret references removed: {gone}; added: {added}")
    if old and new and old.flows != new.flows:
        moved = ", ".join(sorted((new.flows - old.flows).elements()))
        return violation(f"secret references now flow elsewhere: {moved}")
    if old and new and old.sequence != new.sequence:
        return violation("secret references changed order: " + ", ".join(new.sequence))
    dynamic = {_NON_LITERAL, _NON_LITERAL_STORE} & (old_names.keys() | new_names.keys())
    if dynamic and (old.dump if old else None) != (new.dump if new else None):
        return violation(
            "the file reads secrets by computed names and its code changed; "
            "a human must check which secret is read"
        )
    if old and new:
        sources = new.auth_sources - old.auth_sources
        if not old.auth_sources:
            # The file's first auth helper is a scheme migration when it comes from a
            # known HTTP client (`Github(auth=Auth.Token(t))`); from any other module, or
            # swapped for another source, it is not.
            sources = {s for s in sources if s.split(".")[0] not in _KNOWN_AUTH_PACKAGES}
        if sources:
            return violation("new auth helper source: " + ", ".join(sorted(sources)))
    if old_tree is not None and new_tree is not None:
        removed = _removed_assignments(old_tree, new_tree)
        if removed:
            return violation("assignments removed from: " + ", ".join(removed))
    return []


async def find_worktree_violations(root: Path, files: list[str]) -> list[SecretViolation]:
    """`find_python_violations` for every changed Python file of the worktree at `root`,
    against its version at `HEAD`. A file that can't be read as UTF-8 fails closed."""
    violations: list[SecretViolation] = []
    for file in files:
        if not file.endswith(".py"):
            continue
        before = await sandbox.file_at_head(root, file)
        path = root / file
        try:
            after = path.read_bytes().decode("utf-8") if path.is_file() else None
        except (OSError, UnicodeDecodeError):
            violations.append(
                SecretViolation(
                    file=file, rule="uninspectable_change", detail="cannot read the file as UTF-8"
                )
            )
            continue
        violations += find_python_violations(file, before, after)
    return violations
