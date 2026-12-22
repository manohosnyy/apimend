"""Whether a bundled release may still affect a repo's code (`registry detect --check`).

`tools/pinned_versions.py` lists the releases a repo's version is already past. The version
says nothing of the code: an SDK upgrade moves it without touching a call. So the static
scan runs on each of them, and one that finds a call is a release to run. The scan can't
always tell a call that is already right (it sends the new enum value, or reads the new
response field). No model: a past release never stops being past, so a model would be asked
about it on every run. The release after a version the code doesn't send (the provider's
default) is checked the same way.
"""

from __future__ import annotations

from pathlib import Path

from apimend.orchestrator.pipeline import scan
from apimend.orchestrator.policy import is_version_bump
from apimend.registry.schema import Manifest
from apimend.tools.openapi_spec import SpecIndex


async def affected_sites(repo: Path, manifest: Manifest, spec: SpecIndex) -> int:
    """How many places in `repo` the changes of `manifest` affect, by static analysis with
    `spec` (its `from_version`). The version bump doesn't count: its sites are where the
    version is set, or every call. Raises `ApimendError` when the scan can't run."""
    state = await scan(repo, manifest, spec)
    bumps = {event.change_id for event in state.events if is_version_bump(event)}
    return len(
        {
            (site.file, site.line, site.column)
            for report in state.impacts
            if report.change_id not in bumps
            for site in report.call_sites
        }
    )
