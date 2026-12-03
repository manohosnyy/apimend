"""Package layout and the CLAUDE.md hard rules that can be checked statically.

These tests read source files with `ast`; they never import the modules they inspect,
so they keep guarding the rules as the packages fill up in later slices.
"""

from __future__ import annotations

import ast
import importlib
import re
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


def _outside_models(module: str) -> bool:
    """True for apimend modules other than `apimend.models` and its submodules."""
    in_package = module == "apimend" or module.startswith("apimend.")
    in_models = module == "apimend.models" or module.startswith("apimend.models.")
    return in_package and not in_models


def test_models_import_nothing_from_the_package() -> None:
    """Hard rule 1: models may import each other, nothing else from apimend."""
    offenders = {
        str(path.relative_to(SRC)): sorted(filter(_outside_models, _imported_modules(path)))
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


def test_models_rule_allows_sibling_models_and_rejects_the_rest() -> None:
    source = (
        "from .change import ChangeEvent\n"
        "from apimend.models.impact import ImpactReport\n"
        "from apimend import errors\n"
        "from ..tools import sandbox\n"
    )
    imported = _imports_in_source(source, ["apimend", "models"])
    assert sorted(filter(_outside_models, imported)) == ["apimend", "apimend.tools"]


_PROVIDER_SDKS = ("openai", "anthropic", "google", "groq", "mistralai", "cohere")
_MODEL_LAYER = ("pydantic_ai.models", "pydantic_ai.providers")


def _calls_infer_model(source: str) -> bool:
    for node in ast.walk(ast.parse(source)):
        if (isinstance(node, ast.Name) and node.id == "infer_model") or (
            isinstance(node, ast.Attribute) and node.attr == "infer_model"
        ):
            return True
    return False


def _selects_models(path: Path) -> bool:
    imported = _imported_modules(path)
    return any(m == p or m.startswith(p + ".") for m in imported for p in _MODEL_LAYER) or (
        _calls_infer_model(path.read_text(encoding="utf-8"))
    )


def test_model_selection_only_in_agents_base() -> None:
    """Hard rule 5: only agents/base.py turns a provider:model string into a model."""
    allowed = SRC / "agents" / "base.py"
    offenders = sorted(
        str(path.relative_to(SRC))
        for path in SRC.rglob("*.py")
        if path != allowed and _selects_models(path)
    )
    assert offenders == []
    assert _selects_models(allowed)  # guards the guard


def test_no_provider_sdk_imports() -> None:
    """Hard rule 5: no provider-specific SDKs anywhere in the package."""
    offenders = {
        str(path.relative_to(SRC)): sorted(
            m for m in _imported_modules(path) if m.split(".")[0] in _PROVIDER_SDKS
        )
        for path in SRC.rglob("*.py")
    }
    assert {k: v for k, v in offenders.items() if v} == {}


def test_model_rule_scanner_sees_imports_and_calls() -> None:
    assert _calls_infer_model("from x import y\nm = pydantic_ai.models.infer_model('a:b')\n")
    assert not _calls_infer_model("infer = 1\n")
    imported = _imports_in_source("from pydantic_ai.providers.openai import P\n", ["apimend"])
    assert any(m.startswith("pydantic_ai.providers") for m in imported)


_FILE_ACCESS = re.compile(
    r"\.(read_bytes|read_text|write_bytes|write_text|is_file|exists|iterdir|glob|unlink)\(|"
    r"(?<![\w.])open\("
)


def test_agents_touch_files_only_through_tools() -> None:
    """CLAUDE.md rule 3. The one exception: `base.py` reads its own prompt resources."""
    offenders = [
        f"{path.name}:{number}"
        for path in _py_files("agents")
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if _FILE_ACCESS.search(line) and not (path.name == "base.py" and "resources." in line)
    ]

    assert offenders == []
