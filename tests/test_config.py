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
  max_llm_minutes_per_run: 30
  max_repair_rounds: 3
conventions:
  http_client: app.clients.http.session
  test_style: pytest
  notes:
    - "Money amounts are Decimal, never float."
tests:
  paths: [tests/test_payments.py]
  args: ["-n", "auto"]
  timeout: 1200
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
    assert config.tests.paths == ["tests/test_payments.py"]
    assert config.tests.args == ["-n", "auto"]
    assert config.tests.timeout == 1200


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


def test_a_run_waits_for_models_for_30_minutes_by_default(tmp_path: Path) -> None:
    text = "budget:\n  max_llm_minutes_per_run: 90\n"

    assert ApimendConfig().budget.max_llm_minutes_per_run == 30
    assert load_config(_write(tmp_path, text)).budget.max_llm_minutes_per_run == 90


@pytest.mark.parametrize("minutes", ["0", "-1", ".inf", ".nan"])
def test_the_time_limit_is_a_number_of_minutes_above_zero(tmp_path: Path, minutes: str) -> None:
    """0 could mean no time or no limit, so it means neither."""
    with pytest.raises(ConfigError, match=r"budget\.max_llm_minutes_per_run: "):
        load_config(_write(tmp_path, f"budget:\n  max_llm_minutes_per_run: {minutes}\n"))


def test_conventions_learn_defaults_true() -> None:
    assert ApimendConfig().conventions.learn is True


def test_tests_default_to_the_whole_suite_in_600_seconds() -> None:
    tests = ApimendConfig().tests

    assert (tests.paths, tests.args, tests.timeout) == ([], [], 600)


@pytest.mark.parametrize("timeout", [59, 3601])
def test_tests_timeout_is_bounded(tmp_path: Path, timeout: int) -> None:
    with pytest.raises(ConfigError, match=r"tests\.timeout: "):
        load_config(_write(tmp_path, f"tests:\n  timeout: {timeout}\n"))


@pytest.mark.parametrize("path", ["/etc/tests", "../other/tests", "tests/../../x", "-x", ""])
def test_tests_paths_stay_inside_the_repo(tmp_path: Path, path: str) -> None:
    with pytest.raises(ConfigError, match=r"tests\.paths\.0: "):
        load_config(_write(tmp_path, f"tests:\n  paths: ['{path}']\n"))
