"""Package layout and the CLAUDE.md hard rules that can be checked statically.

These tests read source files with `ast`; they never import the modules they inspect,
so they keep guarding the rules as the packages fill up in later slices.
"""

from __future__ import annotations

import ast
import importlib
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src" / "apimend"

# Top-level subpackages from docs/design-doc.md §7.
SUBPACKAGES = ["models", "agents", "tools", "orchestrator", "registry", "memory"]


def _imports_in_source(source: str, package_parts: list[str]) -> set[str]:
    """Absolute module names imported by `source`, resolving relative imports against
    `package_parts` (the dotted package the source lives in, split on dots)."""
    tree = ast.parse(source)
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package_parts[: len(package_parts) - (node.level - 1)]
                names.add(".".join([*base, node.module] if node.module else base))
            elif node.module:
                names.add(node.module)
    return names


def _imported_modules(path: Path) -> set[str]:
    package_parts = ["apimend", *path.relative_to(SRC).parent.parts]
    return _imports_in_source(path.read_text(encoding="utf-8"), package_parts)


def _py_files(subdir: str) -> list[Path]:
    return sorted((SRC / subdir).rglob("*.py"))


@pytest.mark.parametrize("name", SUBPACKAGES)
def test_design_doc_subpackage_is_importable(name: str) -> None:
    module = importlib.import_module(f"apimend.{name}")
    assert module.__file__ is not None
    assert Path(module.__file__).name == "__init__.py"


def test_prompts_and_providers_directories_exist() -> None:
    assert (SRC / "agents" / "prompts").is_dir()
    assert (SRC / "registry" / "providers").is_dir()


def test_models_import_nothing_from_the_package() -> None:
    """Hard rule 1."""
    offenders = {
        str(path.relative_to(SRC)): sorted(
            m for m in _imported_modules(path) if m == "apimend" or m.startswith("apimend.")
        )
        for path in _py_files("models")
    }
    assert {k: v for k, v in offenders.items() if v} == {}


def test_tools_never_reach_an_llm() -> None:
    """Hard rule 2: tools import neither pydantic_ai nor apimend.agents."""
    forbidden = ("pydantic_ai", "apimend.agents")
    offenders = {
        str(path.relative_to(SRC)): sorted(
            m for m in _imported_modules(path) if m.startswith(forbidden)
        )
        for path in _py_files("tools")
    }
    assert {k: v for k, v in offenders.items() if v} == {}


def test_only_the_sandbox_tool_shells_out() -> None:
    """Code conventions: subprocess only in tools/sandbox.py."""
    allowed = SRC / "tools" / "sandbox.py"
    offenders = sorted(
        str(path.relative_to(SRC))
        for path in SRC.rglob("*.py")
        if path != allowed and "subprocess" in _imported_modules(path)
    )
    assert offenders == []


def test_import_scanner_resolves_relative_and_absolute_imports() -> None:
    """Guards the guard: the scanner must see every import style the rules depend on."""
    source = (
        "import subprocess\n"
        "import pydantic_ai.models\n"
        "from apimend import errors\n"
        "from .. import tools\n"
        "from ..agents import base\n"
        "from .sibling import thing\n"
    )
    assert _imports_in_source(source, ["apimend", "models"]) == {
        "subprocess",
        "pydantic_ai.models",
        "apimend",
        "apimend.agents",
        "apimend.models.sibling",
    }
