"""What the Liaison does with each change, and the policy vocabulary it is routed by."""

from __future__ import annotations

from typing import Literal

# The repo's `autonomy` setting: an upper bound on what any change can produce.
Autonomy = Literal["report", "issue", "draft_pr", "pr"]
# What one change gets, least to most autonomous. `pr` is ready for review, never merged.
Action = Literal["skip", "report", "issue", "draft_pr", "pr"]
