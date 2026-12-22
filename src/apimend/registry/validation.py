"""Registry CI (manifest spec §9): every check a manifest must pass beyond its schema.

Checks return problem lines (`"<change id>: <problem>"`) and never stop at the first,
so `apimend registry check` can report a whole manifest at once.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from collections.abc import Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from apimend.models import AnyOperation, Fixability, Location, OperationRef
from apimend.registry.kinds import KindRegistry
from apimend.registry.schema import (
    AddOptionalHeaderTransform,
    AddRequiredFieldTransform,
    BumpVersionTransform,
    Change,
    ChangeDefaultTransform,
    ChangeEnumTransform,
    ChangeTypeTransform,
    Manifest,
    ManualTransform,
    MoveFieldTransform,
    OperationTarget,
    PayloadShapeChangeTransform,
    RemoveFieldTransform,
    RenameFieldTransform,
    ReplaceOperation,
    ReplaceOperationTransform,
    SdkTarget,
    WebhookTarget,
)
from apimend.tools.openapi_spec import (
    SpecIndex,
    normalize_pointer,
    request_fields,
    webhook_payload_fields,
)
from apimend.tools.pinned_versions import version_date

MAX_FREE_TEXT_CHARS = 500

# Manifest free text reaches the Fixer's prompt and PR bodies, so it must stay plain prose.
_TEXT_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)\b(?:https?|ftp)://|\bwww\."), "contains a URL (put links in evidence)"),
    (re.compile(r"```|~~~"), "contains a code fence"),
    (re.compile(r"(?<![\w.])@[A-Za-z0-9][\w-]*"), "contains an @-mention"),
    (
        re.compile(
            r"(?i)\b(?:ignore|disregard|forget)\s+(?:\S+\s+){0,4}(?:instructions|prompts?)\b"
            r"|\b(?:ignore|disregard|forget)\s+(?:(?:all|any|the|your|of)\s+){0,3}"
            r"(?:(?:previous|prior|above|earlier)\s+)?rules\b"
            r"|\byou are (?:an? )?(?:ai|assistant|language model|llm)\b"
            r"|\bas an ai\b"
        ),
        "is addressed to an AI model",
    ),
)
# Control and format characters (terminal escapes, bidi overrides, zero-width ones).
_CONTROL_CATEGORIES = frozenset({"Cc", "Cf"})

FIXABILITY_RANK: Mapping[Fixability, int] = {"report_only": 0, "assisted": 1, "auto": 2}


@dataclass(frozen=True)
class SpecPair:
    """The parsed from_version and to_version specs a manifest's targets point into."""

    from_document: Mapping[str, Any]
    to_document: Mapping[str, Any]


def _missing_from(change: Change, operations: Collection[OperationRef]) -> list[str]:
    target = change.target
    if not isinstance(target, OperationTarget) or isinstance(target.ref, AnyOperation):
        return []
    if target.ref in operations:
        return []
    return [f"{change.id}: {target.ref} not in spec"]


def _missing_webhook(change: Change, webhooks: frozenset[str] | None) -> list[str]:
    target = change.target
    if webhooks is None or not isinstance(target, WebhookTarget) or target.event in webhooks:
        return []
    return [f"{change.id}: webhook {target.event} not in spec"]


def missing_webhook_targets(manifest: Manifest, webhooks: frozenset[str] | None) -> list[str]:
    """One message per webhook target absent from a spec that has a `webhooks` object;
    nothing when `webhooks` is None (an OpenAPI 3.0 spec cannot describe them)."""
    return [line for change in manifest.changes for line in _missing_webhook(change, webhooks)]


def _webhook_problems(change: Change, target: WebhookTarget, specs: SpecPair) -> list[str]:
    from_webhooks = SpecIndex.from_document(specs.from_document).webhooks
    if from_webhooks is None:
        problems: list[str] = []
        prefix = f"{change.id}: the spec has no webhooks object"
        if not change.evidence:
            problems.append(f"{prefix}: webhook changes need evidence")
        if change.fixability == "auto":
            problems.append(f"{prefix}: fixability is capped at assisted")
        return problems
    problems = _missing_webhook(change, from_webhooks)
    if problems:
        return problems
    event = target.event
    from_fields = webhook_payload_fields(specs.from_document, event)
    to_fields = webhook_payload_fields(specs.to_document, event)
    for transform in change.migration.transforms:
        if not isinstance(transform, PayloadShapeChangeTransform):
            continue
        shape = transform.payload_shape_change
        for label, suffix, fields, which in (
            ("from", shape.from_, from_fields, "from_version"),
            ("to", shape.to, to_fields, "to_version"),
        ):
            path = shape.pointer + suffix
            if fields is not None and path not in fields:
                problems.append(
                    f"{change.id}: payload_shape_change.{label} {path} is not a payload "
                    f"field of webhook {event} in the {which} spec"
                )
    return problems


def _replacements(change: Change) -> list[ReplaceOperation]:
    return [
        t.replace_operation
        for t in change.migration.transforms
        if isinstance(t, ReplaceOperationTransform)
    ]


def _missing_to(change: Change, operations: Collection[OperationRef]) -> list[str]:
    return [
        f"{change.id}: {r.to_ref} not in spec"
        for r in _replacements(change)
        if r.to_ref not in operations
    ]


def removed_targets(manifest: Manifest, operations: Collection[OperationRef]) -> set[str]:
    """Ids of changes whose own operation is gone from to_version and not moved by a
    `replace_operation`: a removal, which no code edit can migrate."""
    return {
        change.id
        for change in manifest.changes
        if isinstance(change.target, OperationTarget)
        and not isinstance(change.target.ref, AnyOperation)
        and change.target.ref not in operations
        and not any(r.from_ref == change.target.ref for r in _replacements(change))
    }


def missing_operation_targets(
    manifest: Manifest, operations: Collection[OperationRef]
) -> list[str]:
    """One message per change whose target operation is not among `operations`."""
    return [line for change in manifest.changes for line in _missing_from(change, operations)]


def missing_to_version_targets(
    manifest: Manifest, operations: Collection[OperationRef]
) -> list[str]:
    """One message per `replace_operation` whose replacement is not among the to_version
    spec's `operations`. A change's own target may be gone (see `removed_targets`)."""
    return [line for change in manifest.changes for line in _missing_to(change, operations)]


def _kind_problems(change: Change, kinds: KindRegistry) -> list[str]:
    if not kinds.is_known(change.kind):
        return [f"{change.id}: unknown kind {change.kind!r}"]
    kind = kinds.registry_kind(change.kind)
    if kind is None:
        return []  # oasdiff kinds carry no fixability limit
    if kind.max_fixability is None:
        if change.category != "feature" or change.adoption is None:
            return [
                f"{change.id}: {change.kind} is adoption-only: "
                "it needs category feature and an adoption block"
            ]
        return []
    if FIXABILITY_RANK[change.fixability] > FIXABILITY_RANK[kind.max_fixability]:
        return [
            f"{change.id}: fixability {change.fixability} is above the maximum "
            f"{kind.max_fixability} for kind {change.kind}"
        ]
    return []


def _target_problems(change: Change, specs: SpecPair) -> list[str]:
    """Operation targets (from- and to-spec) and field-level transform targets."""
    # Manifest spec §9: the target exists in from_version; only replacement operations
    # must exist in to_version (a removed operation is a valid, unfixable change).
    target = change.target
    if isinstance(target, SdkTarget):
        return []
    if isinstance(target, WebhookTarget):
        return _webhook_problems(change, target, specs)
    problems = _missing_from(change, _operations(specs.from_document))
    to_operations = _operations(specs.to_document)
    problems += [
        f"{change.id}: {t.replace_operation.to_ref} not in spec"
        for t in change.migration.transforms
        if isinstance(t, ReplaceOperationTransform)
        and t.replace_operation.to_ref not in to_operations
    ]
    location = target.location
    op = target.ref
    if location.startswith("response.") or isinstance(op, AnyOperation):
        return problems
    from_fields = request_fields(specs.from_document, op, location)
    to_fields = request_fields(specs.to_document, op, location)

    def check(
        label: str,
        pointer: str,
        fields: frozenset[str] | None,
        which: str,
        at: Location = location,
    ) -> None:
        if fields is not None and normalize_pointer(pointer, at) not in fields:
            problems.append(
                f"{change.id}: {label} {pointer} is not a {at} field of {op} in the {which} spec"
            )

    for transform in change.migration.transforms:
        if isinstance(transform, RenameFieldTransform):
            check("rename_field.from", transform.rename_field.from_, from_fields, "from_version")
            check("rename_field.to", transform.rename_field.to, to_fields, "to_version")
        elif isinstance(transform, AddRequiredFieldTransform):
            pointer = transform.add_required_field.pointer
            check("add_required_field.pointer", pointer, to_fields, "to_version")
        elif isinstance(transform, ChangeDefaultTransform):
            pointer = transform.change_default.pointer
            check("change_default.pointer", pointer, from_fields, "from_version")
            check("change_default.pointer", pointer, to_fields, "to_version")
        elif isinstance(transform, ChangeEnumTransform):
            pointer = transform.change_enum.pointer
            check("change_enum.pointer", pointer, from_fields, "from_version")
            check("change_enum.pointer", pointer, to_fields, "to_version")
        elif isinstance(transform, ChangeTypeTransform):
            pointer = transform.change_type.pointer
            check("change_type.pointer", pointer, from_fields, "from_version")
            check("change_type.pointer", pointer, to_fields, "to_version")
        elif isinstance(transform, RemoveFieldTransform):
            pointer = transform.remove_field.pointer
            check("remove_field.pointer", pointer, from_fields, "from_version")
        elif isinstance(transform, MoveFieldTransform):
            src, dst = transform.move_field.from_, transform.move_field.to
            check(
                "move_field.from",
                src.pointer,
                request_fields(specs.from_document, op, src.location),
                "from_version",
                src.location,
            )
            check(
                "move_field.to",
                dst.pointer,
                request_fields(specs.to_document, op, dst.location),
                "to_version",
                dst.location,
            )
        elif isinstance(transform, AddOptionalHeaderTransform):
            check(
                "add_optional_header.name",
                transform.add_optional_header.name,
                request_fields(specs.to_document, op, "request.header"),
                "to_version",
                "request.header",
            )
    return problems


def _operations(document: Mapping[str, Any]) -> frozenset[OperationRef]:
    return SpecIndex.from_document(document).operations


def _free_text(change: Change) -> Iterator[tuple[str, str | None]]:
    yield "summary", change.summary
    yield "migration.guidance", change.migration.guidance
    for transform in change.migration.transforms:
        if isinstance(transform, ManualTransform):
            yield "manual.guidance", transform.manual.guidance
        elif isinstance(transform, RemoveFieldTransform):
            yield "remove_field.replacement_note", transform.remove_field.replacement_note
        elif isinstance(transform, ChangeTypeTransform):
            yield "change_type.convert", transform.change_type.convert
    if change.adoption is not None:
        yield "adoption.suggest_when", change.adoption.suggest_when
        yield "adoption.benefit", change.adoption.benefit


def free_text_problem(text: str) -> str | None:
    """Why `text` can't be manifest free text (`"contains a URL ..."`), or None: at most
    `MAX_FREE_TEXT_CHARS` characters, no control or format characters but newlines, no
    URLs, code fences or @-mentions, and nothing addressed to an AI."""
    if len(text) > MAX_FREE_TEXT_CHARS:
        return f"is over {MAX_FREE_TEXT_CHARS} characters"
    if any(ch != "\n" and unicodedata.category(ch) in _CONTROL_CATEGORIES for ch in text):
        return "contains a control character"
    for pattern, reason in _TEXT_RULES:
        if pattern.search(text):
            return reason
    return None


def _text_problems(change: Change) -> list[str]:
    """Free text must be short plain prose: it reaches the Fixer's prompt and PR bodies."""
    problems: list[str] = []
    for field, text in _free_text(change):
        reason = free_text_problem(text) if text is not None else None
        if reason is not None:
            problems.append(f"{change.id}: {field} {reason}")
    return problems


VERSION_BUMP_KIND = "api-version-released"


def _star_bump_problems(change: Change, target: OperationTarget, manifest: Manifest) -> list[str]:
    """A `"*"` version bump moves the provider's version header from the release's
    `from_version` to its `to_version`, and does nothing else."""
    transforms = change.migration.transforms
    bumps = [t.bump_version for t in transforms if isinstance(t, BumpVersionTransform)]
    if not bumps or len(bumps) != len(transforms) or any(b.header is None for b in bumps):
        return [f'{change.id}: a "*" version bump takes only header bump_version transforms']
    problems: list[str] = []
    versioning = manifest.provider.versioning
    release = manifest.release
    for bump in bumps:
        header = bump.header or ""
        if header.lower() != target.pointer.lower():
            problems.append(
                f"{change.id}: bump_version header {header} is not the target's pointer "
                f"{target.pointer}"
            )
        if versioning.scheme != "header" or header.lower() != (versioning.header or "").lower():
            problems.append(
                f"{change.id}: bump_version header {header} is not the provider's version header"
            )
        if (bump.from_, bump.to) != (release.from_version, release.to_version):
            problems.append(
                f'{change.id}: a "*" bump_version goes from the release\'s from_version '
                f"{release.from_version} to its to_version {release.to_version}"
            )
    return problems


def change_problems(
    change: Change,
    manifest: Manifest,
    *,
    kinds: KindRegistry,
    specs: SpecPair | None,
    known_change_ids: Collection[str],
) -> list[str]:
    """Every problem with one change of `manifest`, each `"<change id>: <problem>"`.
    Spec checks are skipped when `specs` is None."""
    problems = _kind_problems(change, kinds)
    problems += _text_problems(change)
    target = change.target
    if isinstance(target, OperationTarget) and target.operation == "*":
        kind = kinds.registry_kind(change.kind)
        if change.kind == VERSION_BUMP_KIND:
            problems += _star_bump_problems(change, target, manifest)
        elif kind is None or kind.group != "auth":
            problems.append(
                f'{change.id}: operation "*" is only for auth kinds and {VERSION_BUMP_KIND}'
            )
    registry_kind = kinds.registry_kind(change.kind)
    in_sdk_group = registry_kind is not None and registry_kind.group == "sdk"
    if isinstance(target, SdkTarget) and not in_sdk_group:
        problems.append(f"{change.id}: an sdk target is only for sdk kinds")
    if in_sdk_group and not isinstance(target, SdkTarget):
        problems.append(f"{change.id}: sdk kinds need an sdk target")
    replaces = change.adoption.replaces if change.adoption else None
    own_ids = {c.id for c in manifest.changes}
    if replaces and replaces not in own_ids and replaces not in known_change_ids:
        problems.append(f"{change.id}: adoption.replaces {replaces!r} is not a known change id")
    if manifest.release.provenance == "generated" and not change.evidence:
        problems.append(f"{change.id}: generated changes need at least one evidence URL")
    if change.target.location.startswith("response."):
        for transform in change.migration.transforms:
            if isinstance(transform, RenameFieldTransform | AddRequiredFieldTransform):
                name = next(iter(type(transform).model_fields))
                problems.append(f"{change.id}: {name} cannot apply to {change.target.location}")
    if specs is not None:
        problems += _target_problems(change, specs)
    return problems


def validate_manifest(
    manifest: Manifest,
    *,
    kinds: KindRegistry,
    specs: SpecPair | None,
    known_change_ids: Collection[str],
) -> list[str]:
    """Every problem in `manifest` (spec checks skipped when `specs` is None; the caller
    reports a missing spec)."""
    problems: list[str] = []
    for change in manifest.changes:
        problems += change_problems(
            change, manifest, kinds=kinds, specs=specs, known_change_ids=known_change_ids
        )
    return problems


def release_problems(manifest: Manifest, bundled: Sequence[Manifest]) -> list[str]:
    """What is wrong with the release's `also_from`: each entry must be an older version, and
    no release in `bundled` of the same provider may end between it and `from_version`, or a
    repo on it would skip that release's breaking changes."""
    release = manifest.release
    if not release.also_from:
        return []
    start = version_date(release.from_version)
    if start is None:
        return [f"{release.id}: also_from needs a from_version that starts with a YYYY-MM-DD date"]
    ends = [
        (version_date(other.release.to_version), other.release.id)
        for other in bundled
        if other.provider.id == manifest.provider.id
    ]
    problems: list[str] = []
    for entry, count in Counter(release.also_from).items():
        date = version_date(entry)
        if count > 1:
            problems.append(f"also_from lists {entry} more than once")
        if entry == release.from_version:
            problems.append(f"also_from repeats from_version {entry}")
        elif date is None:
            problems.append(f"also_from {entry} doesn't start with a YYYY-MM-DD date")
        elif date >= start:
            problems.append(
                f"also_from {entry} is not older than from_version {release.from_version}"
            )
        else:
            skipped = sorted({i for end, i in ends if end is not None and date < end <= start})
            problems += [f"also_from {entry} would skip {other}" for other in skipped]
    return [f"{release.id}: {problem}" for problem in problems]


def layout_problems(path: Path, manifest: Manifest) -> list[str]:
    """A manifest lives at `<provider id>/<release id>.yaml`."""
    problems: list[str] = []
    if path.stem != manifest.release.id:
        problems.append(f"{path}: file name must be {manifest.release.id}{path.suffix}")
    if path.parent.name != manifest.provider.id:
        problems.append(f"{path}: must be in a directory named {manifest.provider.id}")
    return problems
