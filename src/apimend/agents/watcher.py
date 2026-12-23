"""Watcher: decides which API changes are real and relevant, and drafts manifests.

`StaticWatcher` turns every change of a manifest into a `ChangeEvent`. It implements
the `Watcher` protocol from `apimend.orchestrator.interface` structurally (agents never
import the orchestrator).

Drafting (design §9): `draft_skeleton` builds a `generated` manifest from oasdiff's
facts alone; `LLMWatcher` may only enrich it, and everything it adds is re-validated.
"""

from __future__ import annotations

import keyword
import re
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from pydantic_ai import ModelRetry, RunContext, Tool

from apimend.agents.base import ModelSpec, RunBudget, load_prompt, make_agent, run_structured
from apimend.agents.repo_tools import sanitize
from apimend.errors import AgentError, BudgetExceededError, ManifestError
from apimend.log import get_logger
from apimend.models import (
    AUTH_SCHEME_MAX,
    AUTH_SCHEME_PATTERN,
    HEADER_NAME_MAX,
    HEADER_NAME_PATTERN,
    SYMBOL_MAX,
    SYMBOL_PATTERN,
    AddOptionalHeaderSpec,
    AddRequiredFieldSpec,
    AnyOperation,
    BumpVersionSpec,
    Category,
    ChangeAuthHeaderSpec,
    ChangeDefaultSpec,
    ChangeEnumSpec,
    ChangeEvent,
    ChangeTypeSpec,
    DefaultVersion,
    ErrorContractChangeSpec,
    Fixability,
    Location,
    ManualSpec,
    MoveFieldSpec,
    OperationRef,
    PayloadShapeChangeSpec,
    RemoveFieldSpec,
    RenameFieldSpec,
    RenameSymbolSpec,
    ReplaceOperationSpec,
    RunState,
    Severity,
    TransformSpec,
)
from apimend.registry.digest import change_digest
from apimend.registry.kinds import KindRegistry
from apimend.registry.schema import (
    AddOptionalHeaderTransform,
    AddRequiredFieldTransform,
    BumpVersionTransform,
    Change,
    ChangeAuthHeaderTransform,
    ChangeDefaultTransform,
    ChangeEnumTransform,
    ChangeTypeTransform,
    ErrorContractChangeTransform,
    Manifest,
    Manual,
    ManualTransform,
    Migration,
    MoveFieldTransform,
    OperationTarget,
    PayloadShapeChangeTransform,
    Provider,
    Release,
    RemoveFieldTransform,
    RenameFieldTransform,
    RenameSymbolTransform,
    ReplaceOperationTransform,
    SpecPin,
    Transform,
    Versioning,
)
from apimend.registry.validation import (
    MAX_FREE_TEXT_CHARS,
    SpecPair,
    change_problems,
    free_text_problem,
)
from apimend.tools.openapi_diff import MappedChange, OasdiffChange, map_change
from apimend.tools.openapi_spec import SpecIndex, operation_excerpt
from apimend.tools.sources import ProviderSource, ResolvedSpec

_log = get_logger("apimend.agents.watcher")


class StaticWatcher:
    def __init__(self, manifest: Manifest) -> None:
        self._manifest = manifest

    async def watch(self, state: RunState) -> list[ChangeEvent]:
        return [event_for(self._manifest, change) for change in self._manifest.changes]


def event_for(manifest: Manifest, change: Change) -> ChangeEvent:
    """The pipeline's `ChangeEvent` for one change of `manifest`."""
    lifecycle = change.lifecycle
    # Only a release-wide bump starts from the older versions: one of a single operation
    # says which version it replaces there.
    release_wide = isinstance(change.target.ref, AnyOperation)
    also_from = tuple(manifest.release.also_from) if release_wide else ()
    versioning = manifest.provider.versioning
    default = (
        DefaultVersion(
            provider_name=manifest.provider.name,
            header=versioning.header,
            version=versioning.default_version,
            hosts=tuple(versioning.hosts),
        )
        if versioning.default_version is not None and versioning.header is not None
        else None
    )
    return ChangeEvent(
        change_id=change.id,
        provider=manifest.provider.id,
        release=manifest.release.id,
        from_version=manifest.release.from_version,
        to_version=manifest.release.to_version,
        kind=change.kind,
        category=change.category,
        severity=change.severity,
        operation=change.target.ref,
        location=change.target.location,
        pointer=change.target.pointer,
        sdk_symbols=list(change.target.sdk_symbols.get("python", [])),
        fixability=change.fixability,
        provenance=manifest.release.provenance,
        summary=change.summary,
        deprecated_at=lifecycle.deprecated_at if lifecycle else None,
        sunset_at=lifecycle.sunset_at if lifecycle else None,
        evidence=list(change.evidence),
        transforms=[_spec(t, also_from) for t in change.migration.transforms],
        guidance=change.migration.guidance,
        content_digest=change_digest(change),
        default_version=default,
    )


def _spec(transform: Transform, also_from: tuple[str, ...] = ()) -> TransformSpec:
    """The pipeline's form of one manifest transform. `also_from`: the older versions a
    version bump moves too."""
    if isinstance(transform, RenameFieldTransform):
        t = transform.rename_field
        return RenameFieldSpec(from_pointer=t.from_, to_pointer=t.to)
    if isinstance(transform, AddRequiredFieldTransform):
        a = transform.add_required_field
        return AddRequiredFieldSpec(pointer=a.pointer, type=a.type, value_hint=a.value_hint)
    if isinstance(transform, ReplaceOperationTransform):
        r = transform.replace_operation
        return ReplaceOperationSpec(
            from_operation=r.from_ref, to_operation=r.to_ref, param_mapping=dict(r.param_mapping)
        )
    if isinstance(transform, BumpVersionTransform):
        b = transform.bump_version
        return BumpVersionSpec(
            header=b.header,
            path=b.path,
            from_version=b.from_,
            to_version=b.to,
            also_from=also_from,
        )
    if isinstance(transform, PayloadShapeChangeTransform):
        p = transform.payload_shape_change
        return PayloadShapeChangeSpec(
            transform="payload_shape_change",
            pointer=p.pointer,
            from_pointer=p.from_,
            to_pointer=p.to,
        )
    if isinstance(transform, ChangeDefaultTransform):
        d = transform.change_default
        return ChangeDefaultSpec(
            pointer=_json_pointer(d.pointer),
            from_value=d.from_,
            to_value=d.to,
            preserve=d.preserve,
        )
    if isinstance(transform, ChangeEnumTransform):
        e = transform.change_enum
        return ChangeEnumSpec(pointer=_json_pointer(e.pointer), mapping=dict(e.mapping))
    if isinstance(transform, RemoveFieldTransform):
        rf = transform.remove_field
        return RemoveFieldSpec(
            pointer=_json_pointer(rf.pointer), replacement_note=rf.replacement_note
        )
    if isinstance(transform, MoveFieldTransform):
        m = transform.move_field
        return MoveFieldSpec(
            from_location=m.from_.location,
            from_pointer=_json_pointer(m.from_.pointer),
            to_location=m.to.location,
            to_pointer=_json_pointer(m.to.pointer),
        )
    if isinstance(transform, ChangeTypeTransform):
        c = transform.change_type
        return ChangeTypeSpec(
            pointer=_json_pointer(c.pointer),
            from_type=c.from_,
            to_type=c.to,
            convert=c.convert,
        )
    if isinstance(transform, AddOptionalHeaderTransform):
        h = transform.add_optional_header
        return AddOptionalHeaderSpec(name=h.name, value_hint=h.value_hint)
    if isinstance(transform, ChangeAuthHeaderTransform):
        a = transform.change_auth_header
        return ChangeAuthHeaderSpec(
            header=a.header,
            from_scheme=a.from_scheme,
            to_scheme=a.to_scheme,
            to_header=a.to_header,
        )
    if isinstance(transform, RenameSymbolTransform):
        r = transform.rename_symbol
        return RenameSymbolSpec(from_symbol=r.from_, to_symbol=r.to)
    if isinstance(transform, ErrorContractChangeTransform):
        x = transform.error_contract_change
        return ErrorContractChangeSpec(
            status=x.status,
            added_codes=list(x.added_codes),
            removed_codes=list(x.removed_codes),
            related=list(x.related),
        )
    return ManualSpec(guidance=transform.manual.guidance)


def _json_pointer(pointer: str) -> str:
    """Manifests may omit the leading `/` (spec §5); specs always carry it."""
    return pointer if pointer.startswith("/") else "/" + pointer


# --- drafting: the deterministic skeleton ------------------------------------------

MAX_DRAFT_CHANGES = 200
SUMMARY_CHARS = 300
MANIFEST_VERSION = "0.3.2"
_SLUG_CHARS = 60


@dataclass(frozen=True)
class DraftInputs:
    source: ProviderSource
    from_spec: ResolvedSpec
    to_spec: ResolvedSpec
    changelog_urls: tuple[str, ...]  # the pages that were fetched
    published: date
    only: tuple[str, ...]  # path prefixes; empty = every path


def slug(kind: str, path: str, pointer: str) -> str:
    """A change id's last segment: lowercase, `[a-z0-9-]`, at most 60 characters."""
    raw = re.sub(r"[^a-z0-9]+", "-", f"{kind}-{path}-{pointer}".lower()).strip("-")
    if len(raw) > _SLUG_CHARS:
        cut = raw[:_SLUG_CHARS]
        raw = cut.rsplit("-", 1)[0] if "-" in cut else cut
    return raw.strip("-") or "change"


def _in_scope(path: str | None, only: Sequence[str]) -> bool:
    return not only or (path is not None and any(path.startswith(p) for p in only))


def _oasdiff_text(text: str, limit: int, fallback: str, label: str, notes: list[str]) -> str:
    """oasdiff text as manifest free text: sanitized and cut to `limit`. Text the
    registry's free-text lint rejects (a URL, an @-mention, ...) is replaced by
    `fallback`, with a note, so the draft still passes registry checks."""
    clean = sanitize(text, limit)
    problem = free_text_problem(clean)
    if problem is None:
        return clean
    notes.append(f"{label}: oasdiff text replaced ({problem})")
    return fallback


def _change(
    inputs: DraftInputs,
    mapped: MappedChange,
    change_slug: str,
    kinds: KindRegistry,
    notes: list[str],
) -> Change:
    kind = kinds.registry_kind(mapped.kind)
    fixability = "report_only" if kind and kind.max_fixability == "report_only" else "assisted"
    change_id = f"{inputs.source.id}/{inputs.to_spec.version}/{change_slug}"
    fallback = f"oasdiff reports a {mapped.kind} change; see the spec diff."
    summary = _oasdiff_text(mapped.text, SUMMARY_CHARS, fallback, f"{change_id} summary", notes)
    guidance = _oasdiff_text(
        mapped.text, MAX_FREE_TEXT_CHARS, fallback, f"{change_id} manual.guidance", notes
    )
    return Change(
        id=change_id,
        kind=mapped.kind,
        category=mapped.category,
        severity=mapped.severity,
        target=OperationTarget(
            type="operation",
            operation=str(mapped.operation),
            operation_id=mapped.operation_id,
            location=mapped.location,
            pointer=mapped.pointer,
        ),
        fixability=fixability,
        summary=summary,
        migration=Migration(transforms=[ManualTransform(manual=Manual(guidance=guidance))]),
        evidence=[inputs.to_spec.url],
    )


def versioning_of(source: ProviderSource) -> Versioning:
    """The `provider.versioning` of a manifest drafted from `source`."""
    return Versioning(
        scheme=source.versioning_scheme,
        header=source.versioning_header,
        default_version=source.default_version,
        hosts=list(source.api_hosts),
    )


def draft_skeleton(
    inputs: DraftInputs, entries: Sequence[OasdiffChange], kinds: KindRegistry
) -> tuple[Manifest, list[str]]:
    """A `generated` manifest from oasdiff's breaking and deprecation entries (level >= 2)
    under `inputs.only`, one change per (kind, operation, pointer), plus notes on what
    was left out. Raises `ManifestError` when the draft would be empty or too large."""
    skipped: Counter[tuple[str, str]] = Counter()
    unknown: Counter[str] = Counter()
    merged = 0
    seen: set[tuple[str, str, str]] = set()
    mapped_changes: list[MappedChange] = []
    for entry in entries:
        if entry.level < 2 or not _in_scope(entry.path, inputs.only):
            continue
        mapped = map_change(entry)
        if not isinstance(mapped, MappedChange):
            skipped[(mapped.kind, mapped.reason)] += 1
            continue
        if not kinds.is_known(mapped.kind):
            unknown[mapped.kind] += 1
            continue
        key = (mapped.kind, str(mapped.operation), mapped.pointer)
        if key in seen:
            merged += 1
            continue
        seen.add(key)
        mapped_changes.append(mapped)

    from_version, to_version = inputs.from_spec.version, inputs.to_spec.version
    if not mapped_changes:
        raise ManifestError(
            f"no breaking or deprecation changes between {from_version} and {to_version}"
            + (f" under {', '.join(inputs.only)}" if inputs.only else "")
            + " that a manifest can target"
        )
    if len(mapped_changes) > MAX_DRAFT_CHANGES:
        raise ManifestError(
            f"the draft would hold {len(mapped_changes)} changes (at most {MAX_DRAFT_CHANGES}); "
            "narrow it with --only <path-prefix>"
        )

    used: Counter[str] = Counter()
    changes: list[Change] = []
    text_notes: list[str] = []
    for mapped in mapped_changes:
        base = slug(mapped.kind, mapped.operation.path, mapped.pointer)
        used[base] += 1
        change_slug = base if used[base] == 1 else f"{base}-{used[base]}"
        changes.append(_change(inputs, mapped, change_slug, kinds, text_notes))

    source = inputs.source
    manifest = Manifest(
        manifest=MANIFEST_VERSION,
        provider=Provider(
            id=source.id,
            name=source.name,
            spec=source.spec_home,
            versioning=versioning_of(source),
        ),
        release=Release(
            id=f"{source.id}-{to_version}",
            from_version=from_version,
            to_version=to_version,
            published=inputs.published,
            provenance="generated",
            reviewed_by=[],
            sources=list(inputs.changelog_urls),
            from_spec=SpecPin(url=inputs.from_spec.url, sha256=inputs.from_spec.sha256),
            to_spec=SpecPin(url=inputs.to_spec.url, sha256=inputs.to_spec.sha256),
        ),
        changes=changes,
    )
    notes = [f"skipped {n} x {kind} ({reason})" for (kind, reason), n in skipped.items()]
    notes += [
        f"skipped {n} x {kind} (not in the pinned oasdiff {kinds.oasdiff_version} check list)"
        for kind, n in unknown.items()
    ]
    if merged:
        notes.append(f"merged {merged} duplicate oasdiff entries (same kind, operation, pointer)")
    return manifest, notes + text_notes


# --- drafting: LLM enrichment --------------------------------------------------------

BATCH_SIZE = 20
MAX_ENRICHED = 100
CHANGELOG_CHARS = 60_000
SCHEMA_CHARS = 6_000
WATCHER_REQUEST_LIMIT = 15
_OPERATION = r"^(GET|PUT|POST|DELETE|OPTIONS|HEAD|PATCH|TRACE) /[!-~]*$"
_NOTE_ID_CHARS = 120


class Enrichment(BaseModel):
    """The model's improvement of one draft change, before validation."""

    change_id: str = Field(description="Exact id of a draft change in this batch")
    summary: str
    transforms: list[Transform] = Field(min_length=1)
    guidance: str | None = None
    fixability: Fixability
    confidence_hint: Literal["low", "medium", "high"] | None = None
    evidence: list[str] = Field(description="URLs from the evidence list only")


class AddedChange(BaseModel):
    """A change the changelog states and the spec diff cannot show."""

    slug: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,59}$")
    kind: str = Field(description="A registry kind from the list given")
    category: Category
    severity: Severity
    operation: str = Field(pattern=_OPERATION, description='e.g. "POST /v1/charges"')
    location: Location
    pointer: str
    fixability: Fixability
    summary: str
    transforms: list[Transform] = Field(min_length=1)
    guidance: str | None = None
    evidence: list[str] = Field(min_length=1, description="Changelog URLs only")


class WatcherOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enrichments: list[Enrichment] = Field(default_factory=list[Enrichment])
    added: list[AddedChange] = Field(default_factory=list[AddedChange])


@dataclass(frozen=True)
class WatcherDeps:
    specs: SpecPair


_OPERATION_RE = re.compile(_OPERATION)
_CLOSING_TAG = re.compile(r"<(?=\s*/\s*provider-data)", re.IGNORECASE)


def provider_data(text: str) -> str:
    """Provider text for a prompt: it must not be able to close the data block."""
    return _CLOSING_TAG.sub("<\\\\", text)


def operation_schema(
    ctx: RunContext[WatcherDeps], spec: Literal["from", "to"], operation: str
) -> str:
    """Parameters and request body of `operation` (e.g. "POST /v1/charges") in the old
    (`from`) or new (`to`) spec, `$ref`s inlined."""
    if not _OPERATION_RE.match(operation):
        raise ModelRetry('operation must look like "POST /v1/charges"')
    method, path = operation.split(" ", 1)
    document = ctx.deps.specs.from_document if spec == "from" else ctx.deps.specs.to_document
    excerpt = operation_excerpt(
        document, OperationRef(method=method, path=path), limit=SCHEMA_CHARS
    )
    if not excerpt:
        raise ModelRetry(f"{operation} is not in the {spec} spec")
    return f"<provider-data>{provider_data(excerpt)}</provider-data>"


def _deterministic(transform: Transform) -> bool:
    if isinstance(transform, RenameFieldTransform | ReplaceOperationTransform):
        return True
    if isinstance(
        transform,
        ChangeDefaultTransform
        | ChangeEnumTransform
        | RemoveFieldTransform
        | MoveFieldTransform
        | ChangeAuthHeaderTransform
        | RenameSymbolTransform,
    ):
        return True
    return isinstance(transform, BumpVersionTransform) and transform.bump_version.header is not None


def _clean_scalar(value: bool | int | float | str | None) -> bool | int | float | str | None:
    return sanitize(value, SUMMARY_CHARS) if isinstance(value, str) else value


def _valid_auth_header(transform: ChangeAuthHeaderTransform) -> bool:
    """Defense in depth: a scheme or header name that is not a plain token never reaches a
    codemod, whatever the schema let through (the credential must not be reachable)."""
    a = transform.change_auth_header
    names = [a.header] + ([a.to_header] if a.to_header is not None else [])
    schemes = [a.from_scheme, a.to_scheme]
    return all(
        len(n) <= HEADER_NAME_MAX and re.fullmatch(HEADER_NAME_PATTERN, n) for n in names
    ) and all(len(x) <= AUTH_SCHEME_MAX and re.fullmatch(AUTH_SCHEME_PATTERN, x) for x in schemes)


def _valid_symbols(transform: RenameSymbolTransform) -> bool:
    """Defense in depth: a symbol path that is not a plain dotted Python path, or a rename
    into another top-level package, never reaches a codemod, whatever the schema let through."""
    r = transform.rename_symbol
    return r.from_.split(".")[0] == r.to.split(".")[0] and all(
        len(p) <= SYMBOL_MAX
        and re.fullmatch(SYMBOL_PATTERN, p)
        and not any(keyword.iskeyword(x) or x == "__debug__" for x in p.split("."))
        for p in (r.from_, r.to)
    )


def _clean_transform(transform: Transform) -> dict[str, Any] | None:
    """A transform as manifest data, or None when it must not be kept."""
    if isinstance(transform, RenameSymbolTransform) and not _valid_symbols(transform):
        return None
    if isinstance(transform, ChangeAuthHeaderTransform) and not _valid_auth_header(transform):
        return None
    data = transform.model_dump(mode="json", by_alias=True, exclude_none=True)
    if isinstance(transform, ManualTransform):
        data["manual"]["guidance"] = sanitize(transform.manual.guidance, MAX_FREE_TEXT_CHARS)
    elif isinstance(transform, AddRequiredFieldTransform):
        data["add_required_field"]["type"] = sanitize(transform.add_required_field.type, 40)
        data["add_required_field"]["value_hint"] = sanitize(
            transform.add_required_field.value_hint, SUMMARY_CHARS
        )
    elif isinstance(transform, ChangeDefaultTransform):
        # exclude_none must not drop an explicit null `from` / `to`
        d = transform.change_default
        data["change_default"]["from"] = _clean_scalar(d.from_)
        data["change_default"]["to"] = _clean_scalar(d.to)
    elif isinstance(transform, ChangeEnumTransform):
        data["change_enum"]["mapping"] = {
            sanitize(k, SUMMARY_CHARS): sanitize(v, SUMMARY_CHARS)
            for k, v in transform.change_enum.mapping.items()
        }
    elif isinstance(transform, ErrorContractChangeTransform):
        for name in ("added_codes", "removed_codes", "related"):
            data["error_contract_change"][name] = [
                sanitize(c, SUMMARY_CHARS) for c in getattr(transform.error_contract_change, name)
            ]
    elif isinstance(transform, AddOptionalHeaderTransform):
        data["add_optional_header"]["value_hint"] = sanitize(
            transform.add_optional_header.value_hint, SUMMARY_CHARS
        )
    elif isinstance(transform, ChangeTypeTransform) and transform.change_type.convert:
        data["change_type"]["convert"] = sanitize(transform.change_type.convert, SUMMARY_CHARS)
    elif isinstance(transform, RemoveFieldTransform) and transform.remove_field.replacement_note:
        data["remove_field"]["replacement_note"] = sanitize(
            transform.remove_field.replacement_note, SUMMARY_CHARS
        )
    return data


def _migration(
    transforms: Sequence[Transform], guidance: str | None, hint: str | None
) -> dict[str, Any]:
    clean = sanitize(guidance, MAX_FREE_TEXT_CHARS) if guidance else None
    cleaned = [_clean_transform(t) for t in transforms]
    kept = [c for c in cleaned if c is not None]
    # One unusable transform voids the migration: the change fails validation and the
    # manual skeleton stays, rather than a half-applied migration.
    return {
        "transforms": kept if len(kept) == len(cleaned) else [],
        "guidance": clean or None,
        "confidence_hint": hint,
    }


def _fixability(
    wanted: Fixability, transforms: Sequence[Transform], label: str, notes: list[str]
) -> Fixability:
    if wanted == "auto" and not all(_deterministic(t) for t in transforms):
        notes.append(f"{label}: fixability clamped to assisted (a transform is not deterministic)")
        return "assisted"
    return wanted


def _label(text: str) -> str:
    return sanitize(text, _NOTE_ID_CHARS)


_PATH_PARAM = re.compile(r"\{([^{}]+)\}")


def _fact_problems(change: Change, manifest: Manifest) -> list[str]:
    """Facts a model may write into deterministic transforms, checked against the
    manifest: a version bump is this release's, an operation move starts at this change's
    operation and maps only path parameters. Anything else is a guess (spec anti-goal)."""
    problems: list[str] = []
    versioning, release = manifest.provider.versioning, manifest.release
    for transform in change.migration.transforms:
        if isinstance(transform, BumpVersionTransform):
            bump = transform.bump_version
            header = versioning.header
            if (
                bump.header is None
                or header is None
                or bump.header.lower() != header.lower()
                or bump.from_ != release.from_version
                or bump.to != release.to_version
            ):
                problems.append(
                    f"bump_version must set {header or 'the version header'} "
                    f"from {release.from_version} to {release.to_version}"
                )
        elif isinstance(transform, ReplaceOperationTransform):
            move = transform.replace_operation
            if (
                not isinstance(change.target, OperationTarget)
                or move.from_ != change.target.operation
            ):
                problems.append("replace_operation must start at the change's own operation")
                continue
            old = set(_PATH_PARAM.findall(move.from_ref.path))
            new = set(_PATH_PARAM.findall(move.to_ref.path))
            mapping = move.param_mapping
            if not set(mapping) <= old or not set(mapping.values()) <= new:
                problems.append("replace_operation.param_mapping must map path parameters")
    return problems


def _validated(
    data: dict[str, Any],
    manifest: Manifest,
    label: str,
    *,
    kinds: KindRegistry,
    specs: SpecPair,
    notes: list[str],
) -> Change | None:
    try:
        change = Change.model_validate(data)
    except ValidationError as exc:
        notes.append(f"{label}: dropped, invalid change ({exc.errors()[0]['msg']})")
        return None
    problems = _fact_problems(change, manifest) + change_problems(
        change, manifest, kinds=kinds, specs=specs, known_change_ids=()
    )
    if problems:
        shown = "; ".join(p.split(": ", 1)[-1] for p in problems[:2])
        notes.append(f"{label}: dropped ({shown})")
        return None
    return change


def apply_output(
    manifest: Manifest,
    output: WatcherOutput,
    *,
    kinds: KindRegistry,
    specs: SpecPair,
    changelog_urls: Collection[str],
    only: Sequence[str],
    batch_ids: Collection[str],
) -> tuple[Manifest, list[str]]:
    """`manifest` with every enrichment and added change that passes validation; the
    rest are dropped with a note and the skeleton change stays (design §9)."""
    notes: list[str] = []
    pins = [pin.url for pin in (manifest.release.from_spec, manifest.release.to_spec) if pin]
    allowed = set(changelog_urls) | set(pins)
    changes = {change.id: change for change in manifest.changes}
    done: set[str] = set()

    for item in output.enrichments:
        label = f"enrichment for {_label(item.change_id)}"
        if item.change_id not in batch_ids or item.change_id not in changes:
            notes.append(f"{label}: dropped, not a draft change of this batch")
            continue
        if item.change_id in done:
            notes.append(f"{label}: dropped, duplicate")
            continue
        if not item.evidence or not set(item.evidence) <= allowed:
            notes.append(f"{label}: dropped, evidence must be fetched changelog or spec URLs")
            continue
        skeleton = changes[item.change_id]
        data = skeleton.model_dump(mode="json", by_alias=True, exclude_none=True)
        data.update(
            summary=sanitize(item.summary, SUMMARY_CHARS) or skeleton.summary,
            fixability=_fixability(item.fixability, item.transforms, label, notes),
            migration=_migration(item.transforms, item.guidance, item.confidence_hint),
            evidence=list(dict.fromkeys(item.evidence)),
        )
        change = _validated(data, manifest, label, kinds=kinds, specs=specs, notes=notes)
        if change is not None:
            changes[item.change_id] = change
            done.add(item.change_id)

    from_operations = SpecIndex.from_document(specs.from_document).operations
    provider, release = manifest.provider.id, manifest.release.to_version
    for added in output.added:
        change_id = f"{provider}/{release}/{added.slug}"
        label = f"added change {_label(change_id)}"
        kind = kinds.registry_kind(added.kind)
        method, path = added.operation.split(" ", 1)
        if kind is None:
            reason = (
                "oasdiff kinds come only from the spec diff"
                if kinds.is_known(added.kind)
                else f"unknown kind {_label(added.kind)}"
            )
            notes.append(f"{label}: dropped, {reason}")
        elif kind.deprecated:
            notes.append(f"{label}: dropped, kind {added.kind} is deprecated")
        elif OperationRef(method=method, path=path) not in from_operations:
            notes.append(
                f"{label}: dropped, {_label(added.operation)} is not in the from_version spec"
            )
        elif only and not any(path.startswith(prefix) for prefix in only):
            notes.append(f"{label}: dropped, {_label(added.operation)} is outside --only")
        elif change_id in changes:
            notes.append(f"{label}: dropped, the id is taken")
        elif not set(added.evidence) <= set(changelog_urls):
            notes.append(f"{label}: dropped, evidence must be fetched changelog URLs")
        else:
            data = {
                "id": change_id,
                "kind": added.kind,
                "category": added.category,
                "severity": added.severity,
                "target": {
                    "type": "operation",
                    "operation": added.operation,
                    "location": added.location,
                    "pointer": added.pointer,
                },
                "fixability": _fixability(added.fixability, added.transforms, label, notes),
                "summary": sanitize(added.summary, SUMMARY_CHARS),
                "migration": _migration(added.transforms, added.guidance, "low"),
                "evidence": list(dict.fromkeys(added.evidence)),
            }
            change = _validated(data, manifest, label, kinds=kinds, specs=specs, notes=notes)
            if change is not None:
                changes[change_id] = change

    updated = Manifest.model_validate(
        {
            **manifest.model_dump(mode="json", by_alias=True, exclude_none=True),
            "changes": [
                c.model_dump(mode="json", by_alias=True, exclude_none=True)
                for c in changes.values()
            ],
        }
    )
    return updated, notes


def build_prompt(
    batch: Sequence[Change],
    changelogs: Mapping[str, str],
    evidence_urls: Sequence[str],
    kinds: KindRegistry,
    *,
    allow_added: bool,
) -> str:
    """The prompt for one batch: draft changes, the registry kinds, the URLs the model
    may cite, and every changelog page, provider text inside `<provider-data>`."""
    changes = "\n".join(
        f"- change_id: {c.id}\n  kind: {c.kind}\n  operation: {c.target.operation}\n"
        f"  location: {c.target.location}\n  pointer: {c.target.pointer or '(whole operation)'}\n"
        f"  diff: {c.summary}"
        for c in batch
        if isinstance(c.target, OperationTarget)
    )
    registry = "\n".join(
        f"- {k.kind} (max fixability: {k.max_fixability or 'adoption only'}): {k.description}"
        for k in kinds.registry_kinds.values()
        if not k.deprecated and k.max_fixability is not None
    )
    share = CHANGELOG_CHARS // max(1, len(changelogs))
    pages = "\n\n".join(
        f'<provider-data source="{url}">\n{provider_data(text[:share])}\n</provider-data>'
        for url, text in changelogs.items()
    )
    added = (
        "You may also return changelog-only changes in `added` (see the instructions)."
        if allow_added
        else "Return no `added` changes for this batch."
    )
    return (
        f"## Draft changes ({len(batch)})\n\n<provider-data>\n{provider_data(changes)}\n"
        f"</provider-data>\n\n## Evidence URLs you may cite\n\n"
        + "\n".join(f"- {u}" for u in evidence_urls)
        + f"\n\n## Registry kinds (for added changes)\n\n{registry}\n\n## {added}\n\n"
        f"## Changelog\n\n{pages or '(no changelog page could be fetched)'}\n"
    )


class LLMWatcher:
    """Enriches a draft skeleton within facts it can verify (design §9)."""

    def __init__(self, *, model: ModelSpec, budget: RunBudget, kinds: KindRegistry) -> None:
        self._budget = budget
        self._kinds = kinds
        self._agent = make_agent(
            role="watcher",
            model=model,
            output_type=WatcherOutput,
            deps_type=WatcherDeps,
            instructions=load_prompt("watcher"),
            tools=[Tool(operation_schema, takes_ctx=True)],
        )

    async def enrich(
        self,
        manifest: Manifest,
        *,
        specs: SpecPair,
        changelogs: Mapping[str, str],
        only: Sequence[str],
    ) -> tuple[Manifest, list[str]]:
        """The first `MAX_ENRICHED` changes in batches of `BATCH_SIZE`; a failed batch
        keeps its skeleton changes, an exhausted budget stops the run."""
        notes: list[str] = []
        todo = manifest.changes[:MAX_ENRICHED]
        left_out = len(manifest.changes) - len(todo)
        pins = [p.url for p in (manifest.release.from_spec, manifest.release.to_spec) if p]
        evidence_urls = [*changelogs, *pins]
        batches = [todo[i : i + BATCH_SIZE] for i in range(0, len(todo), BATCH_SIZE)]
        for number, batch in enumerate(batches, start=1):
            first = number == 1
            prompt = build_prompt(batch, changelogs, evidence_urls, self._kinds, allow_added=first)
            try:
                output = await run_structured(
                    self._agent,
                    prompt,
                    deps=WatcherDeps(specs),
                    budget=self._budget,
                    request_limit=WATCHER_REQUEST_LIMIT,
                    about=f"batch {number} of {len(batches)}",
                )
            except BudgetExceededError as exc:
                notes.append(f"batch {number}: stopped, {exc}; the rest stays as drafted")
                break
            except AgentError as exc:
                _log.warning("watcher.batch_failed", batch=number, error=type(exc).__name__)
                notes.append(f"batch {number}: the model failed ({exc}); kept as drafted")
                continue
            if not first and output.added:
                notes.append(f"batch {number}: ignored {len(output.added)} added changes")
                output = output.model_copy(update={"added": []})
            manifest, batch_notes = apply_output(
                manifest,
                output,
                kinds=self._kinds,
                specs=specs,
                changelog_urls=list(changelogs),
                only=only,
                batch_ids={c.id for c in batch},
            )
            notes += batch_notes
        if left_out:
            notes.append(f"{left_out} changes were not enriched (limit {MAX_ENRICHED})")
        return manifest, notes
