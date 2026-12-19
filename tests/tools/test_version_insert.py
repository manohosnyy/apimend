"""`tools/version_insert.py`: setting Stripe's version in code that sets none."""

from __future__ import annotations

from pathlib import Path

import pytest

from apimend.errors import ToolError
from apimend.tools.pinned_versions import version_places_in_source
from apimend.tools.version_insert import insert_version, insert_version_in_source, moved_line

NEW = "2026-03-25.dahlia"
CASES = {
    "module": (
        "import stripe\n\nstripe.api_key = KEY  # live\nstripe.max_network_retries = 2\n",
        "import stripe\n\nstripe.api_key = KEY  # live\n"
        f'stripe.api_version = "{NEW}"\nstripe.max_network_retries = 2\n',
    ),
    "alias in a function": (
        "def setup():\n    import stripe as s\n\n    s.api_key = key()\n    return s\n",
        "def setup():\n    import stripe as s\n\n    s.api_key = key()\n"
        f'    s.api_version = "{NEW}"\n    return s\n',
    ),
    "each branch": (
        "import stripe\nif LIVE:\n    stripe.api_key = A\nelse:\n    stripe.api_key = B\n",
        f'import stripe\nif LIVE:\n    stripe.api_key = A\n    stripe.api_version = "{NEW}"\n'
        f'else:\n    stripe.api_key = B\n    stripe.api_version = "{NEW}"\n',
    ),
    "one line": (
        "import stripe\nif LIVE: stripe.api_key = A\n",
        f'import stripe\nif LIVE: stripe.api_key = A; stripe.api_version = "{NEW}"\n',
    ),
    "no newline at the end": (
        "import stripe\nstripe.api_key = KEY",
        f'import stripe\nstripe.api_key = KEY\nstripe.api_version = "{NEW}"',
    ),
    "crlf": (
        "import stripe\r\nstripe.api_key = KEY\r\n",
        f'import stripe\r\nstripe.api_key = KEY\r\nstripe.api_version = "{NEW}"\r\n',
    ),
    "client": (
        "from stripe import StripeClient\n\nclient = StripeClient(KEY)\n",
        f'from stripe import StripeClient\n\nclient = StripeClient(KEY, stripe_version="{NEW}")\n',
    ),
    "client, one argument per line": (
        "import stripe\nc = stripe.StripeClient(\n    KEY,\n    http_client=h,\n)\n",
        "import stripe\nc = stripe.StripeClient(\n    KEY,\n    http_client=h,\n"
        f'    stripe_version="{NEW}",\n)\n',
    ),
    "client, no trailing comma": (
        "from stripe import StripeClient as C\nc = C(\n    KEY\n)\n",
        f'from stripe import StripeClient as C\nc = C(\n    KEY,\n    stripe_version="{NEW}"\n)\n',
    ),
}


@pytest.mark.parametrize(("before", "after"), CASES.values(), ids=CASES.keys())
def test_the_version_is_set_next_to_the_key(before: str, after: str) -> None:
    new, added_after = insert_version_in_source(before, NEW)

    assert new == after
    assert len(added_after) == after.count("\n") - before.count("\n")
    # The reader that finds the places agrees: it had some, and has none left.
    assert version_places_in_source(before, "a.py")
    assert version_places_in_source(after, "a.py") == []


@pytest.mark.parametrize(("before", "after"), CASES.values(), ids=CASES.keys())
def test_moved_line_follows_every_line(before: str, after: str) -> None:
    _, added_after = insert_version_in_source(before, NEW)
    old, new = before.splitlines(), after.splitlines()

    for number, line in enumerate(old, 1):
        # A line that got the option or a comma still starts the same way.
        assert new[moved_line(number, added_after) - 1].startswith(line.rstrip(")"))


@pytest.mark.parametrize(
    "source",
    [
        "import stripe\nstripe.api_key = None\n",
        "import openai\nopenai.api_key = KEY\n",
        "import stripe\nself.stripe.api_key = KEY\n",
        "from shop import StripeClient\nc = StripeClient(KEY)\n",
        "import stripe\nprint(stripe.api_key)\n",
        '"""stripe.api_key = KEY"""\nimport stripe\n',
    ],
)
def test_nothing_else_is_touched(source: str) -> None:
    assert insert_version_in_source(source, NEW) == (source, [])
    assert version_places_in_source(source, "a.py") == []


def test_a_repo_edits_only_the_files_with_a_place(tmp_path: Path) -> None:
    (tmp_path / "pay.py").write_text(CASES["module"][0], encoding="utf-8")
    (tmp_path / "other.py").write_text("x = 1\n", encoding="utf-8")

    assert insert_version(tmp_path, NEW) == {"pay.py": [3]}
    assert (tmp_path / "pay.py").read_text(encoding="utf-8") == CASES["module"][1]
    assert insert_version(tmp_path, NEW) == {}  # the version is set now


def test_a_value_that_is_no_version_is_never_written() -> None:
    with pytest.raises(ToolError):
        insert_version_in_source("import stripe\nstripe.api_key = K\n", '"; import os; "')
