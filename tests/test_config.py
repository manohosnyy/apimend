from __future__ import annotations

from pathlib import Path

import pytest

from apimend.config import CONFIG_FILE, ApimendConfig, find_config, load_config
from apimend.errors import ConfigError

DESIGN_DOC_EXAMPLE = """\
version: 1
providers: [stripe, github, openai]
autonomy: draft_pr
adoption: digest
schedule: daily
models:
  default: openai:gpt-5
  fixer: anthropic:claude-opus-5-5
budget:
  max_llm_cost_per_run: 2.00
  max_repair_rounds: 3
conventions:
  http_client: app.clients.http.session
  test_style: pytest
  notes:
    - "Money amounts are Decimal, never float."
"""


def _write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / CONFIG_FILE
    path.write_text(text, encoding="utf-8")
    return path


def test_design_doc_example_config_loads(tmp_path: Path) -> None:
    config = load_config(_write(tmp_path, DESIGN_DOC_EXAMPLE))

    assert config.providers == ["stripe", "github", "openai"]
    assert config.autonomy == "draft_pr"
    assert config.models["fixer"] == "anthropic:claude-opus-5-5"
    assert config.budget.max_repair_rounds == 3
    assert config.conventions.notes == ["Money amounts are Decimal, never float."]


def test_missing_file_uses_defaults(tmp_path: Path) -> None:
    config = find_config(tmp_path)

    assert config == ApimendConfig()
    assert config.autonomy == "draft_pr"
    assert config.adoption == "digest"


def test_find_config_reads_the_repo_file(tmp_path: Path) -> None:
    _write(tmp_path, "autonomy: issue\n")

    assert find_config(tmp_path).autonomy == "issue"


def test_empty_file_uses_defaults(tmp_path: Path) -> None:
    assert load_config(_write(tmp_path, "")) == ApimendConfig()


def test_unknown_key_is_a_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="autonmy"):
        load_config(_write(tmp_path, "autonmy: pr\n"))


def test_bad_autonomy_is_a_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="autonomy"):
        load_config(_write(tmp_path, "autonomy: merge\n"))


def test_model_string_must_be_provider_colon_model(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="models"):
        load_config(_write(tmp_path, "models:\n  default: gpt-5\n"))


def test_invalid_yaml_is_a_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="YAML"):
        load_config(_write(tmp_path, "autonomy: [unclosed\n"))


def test_non_mapping_top_level_is_a_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="mapping"):
        load_config(_write(tmp_path, "- autonomy\n"))


def test_explicit_missing_config_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not found"):
        find_config(tmp_path, tmp_path / "nope.yml")


def test_conventions_learn_defaults_true() -> None:
    assert ApimendConfig().conventions.learn is True
