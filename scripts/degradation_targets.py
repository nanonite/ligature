"""Locating a degradation record's `affected_edges` in real artifacts
(chainlink #253).

`affected_edges` is the field that makes a degradation a claim about a
*located* shortfall rather than an unfalsifiable statement about a whole
cluster (plan.md §4).  Before chainlink #253 the schema accepted any
non-empty string and nothing cross-referenced it: a record could name an
invented id, an obligation where a boundary belongs, or a cluster-local
CG3 gap with no boundary/bridge artifact at all, and every consumer
treated the string as a located edge.

This module is the single semantic vocabulary for that field:

  * a *boundary* target is a real, canonically filed boundary contract's
    ``boundary_id``;
  * a *bridge* target is a real, canonically filed bridge specification's
    ``bridge_id``; and
  * an *obligation* target is an ``obligation_id`` declared by a
    work-package manifest.  This is the representation a cluster-local
    CG3 shortfall uses when the cluster has no boundary or bridge
    artifact: the bounded obligations are the real objects the gap lands
    on, not an edge invented to satisfy a non-empty array.

Canonical spelling is ``kind:id`` (``boundary:...``, ``bridge:...``,
``obligation:...``).  A bare id remains accepted for compatibility with
records written before this contract, but only when it resolves to
exactly one kind.  A bare id that names nothing, or names more than one
kind, fails closed with the same kind of message as a typed reference:
the schema can only check the shape, the semantic gate must check that
the target exists.  Unknown ``kind:`` prefixes are rejected outright so
a typo cannot silently become a legacy bare id.

The module deliberately does not validate the artifacts themselves:
callers that have a workspace (``validate_closure``) build a structural
index, and gate-g14 builds the stricter one -- real valid boundaries and
bridges, plus obligations in the cluster's own closure scope.  It also
owns the one ceiling rule this contract adds: a CG3 record's ceiling is
``per-instantiation``, while ``harness-tested`` is CG1's ceiling and is
not a synonym for it.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

TARGET_KINDS: tuple[str, ...] = ("boundary", "bridge", "obligation")
SUPPORTED_PREFIXES = ", ".join(TARGET_KINDS)
_PREFIXED = re.compile(r"^(boundary|bridge|obligation):(.*)$")

MANIFEST_DIR = ("ci", "manifest")


@dataclass(frozen=True)
class ParsedTarget:
    """One `affected_edges` entry, split into its optional explicit kind
    and the id it names.  ``problem`` is non-None when the entry itself
    is not a supported spelling; that is a structural refusal, distinct
    from an id that does not resolve."""

    raw: str
    kind: str | None
    target_id: str
    problem: str | None = None


def parse_target(raw: object) -> ParsedTarget:
    """Split ``raw`` into ``(kind, id)`` without consulting any artifact.

    The schema enforces a string, but this function is also reached by
    the semantic checks and must not crash on a malformed record it is
    about to refuse."""
    if not isinstance(raw, str):
        return ParsedTarget(str(raw), None, "", "must be a string target id")
    if not raw.strip():
        return ParsedTarget(raw, None, "", "must be a non-empty target id")
    if raw != raw.strip():
        return ParsedTarget(raw, None, raw.strip(), "must not carry leading or trailing whitespace")
    match = _PREFIXED.match(raw)
    if match is not None:
        kind, target_id = match.group(1), match.group(2)
        if not target_id:
            return ParsedTarget(raw, kind, target_id, "names no id after its target-kind prefix")
        return ParsedTarget(raw, kind, target_id)
    if ":" in raw:
        prefix = raw.split(":", 1)[0]
        return ParsedTarget(
            raw,
            None,
            raw,
            f"uses unsupported target kind {prefix!r}; supported kinds are {SUPPORTED_PREFIXES}",
        )
    return ParsedTarget(raw, None, raw)


@dataclass(frozen=True)
class TargetIndex:
    """The real target ids a workspace currently provides.

    ``boundary_ids`` and ``bridge_ids`` are workspace-wide; an obligation
    id is only meaningful relative to the manifests that declare it, so
    gate-g14 passes the cluster-scoped subset while validate-closure
    passes every declared obligation for its structural check."""

    boundary_ids: frozenset[str] = field(default_factory=frozenset)
    bridge_ids: frozenset[str] = field(default_factory=frozenset)
    obligation_ids: frozenset[str] = field(default_factory=frozenset)

    def ids_for(self, kind: str) -> frozenset[str]:
        return {
            "boundary": self.boundary_ids,
            "bridge": self.bridge_ids,
            "obligation": self.obligation_ids,
        }[kind]

    def kinds_for_id(self, target_id: str) -> tuple[str, ...]:
        return tuple(kind for kind in TARGET_KINDS if target_id in self.ids_for(kind))


def _load_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _canonical_ids(workspace: Path, directory_name: str, id_field: str) -> frozenset[str]:
    """Ids declared by files directly inside a canonical ``_<kind>``
    directory, with the artifact's own id equal to its filename stem.

    This is intentionally structural: a caller that can run the full
    validator (gate-g14's ``load_bridges``/``load_boundaries_by_id``)
    supplies that stricter set instead.  What it must never do is accept
    a name that is not even present in a canonical artifact directory."""
    found: set[str] = set()
    if not workspace.is_dir():
        return frozenset()
    for path in workspace.glob(f"**/{directory_name}/*.json"):
        if path.name.endswith(".draft"):
            continue
        if not path.is_file() or path.parent.name != directory_name:
            continue
        data = _load_json(path)
        if data is None or data.get(id_field) != path.stem:
            continue
        found.add(path.stem)
    return frozenset(found)


def discover_boundary_identity_collisions(workspace: Path) -> dict[str, tuple[str, ...]]:
    """Boundary ids declared by more than one canonical contract.

    The structural counterpart of gate-g14's per-crate collision check: it
    is used when no descriptor (and therefore no per-crate boundary
    lookup) is available. Two canonical files whose ``boundary_id`` is
    their own stem still identify a single id, so a record naming it
    cannot say which artifact it means and must fail closed rather than
    let the gate pick one. Values are workspace-relative paths, sorted,
    for the diagnostic.
    """
    locations: dict[str, set[str]] = {}
    if not workspace.is_dir():
        return {}
    for path in workspace.glob("**/_boundaries/*.json"):
        if path.name.endswith(".draft") or not path.is_file():
            continue
        data = _load_json(path)
        if data is None or data.get("boundary_id") != path.stem:
            continue
        try:
            location = path.relative_to(workspace).as_posix()
        except ValueError:
            location = path.as_posix()
        locations.setdefault(path.stem, set()).add(location)
    return {
        boundary_id: tuple(sorted(paths))
        for boundary_id, paths in sorted(locations.items())
        if len(paths) > 1
    }


def _manifest_obligation_ids(workspace: Path, work_packages: set[str] | None = None) -> frozenset[str]:
    """Obligation ids declared by work-package manifests.

    ``work_packages=None`` means every manifest in the workspace (the
    structural check validate-closure can make without computing a
    closure).  A caller with a closure passes its own scope so an
    obligation in a sibling cluster cannot locate this cluster's gap."""
    directory = workspace.joinpath(*MANIFEST_DIR)
    found: set[str] = set()
    if not directory.is_dir():
        return frozenset()
    for path in sorted(p for p in directory.glob("*.json") if p.is_file()):
        data = _load_json(path)
        if data is None:
            continue
        work_package = data.get("work_package")
        if work_packages is not None and work_package not in work_packages:
            continue
        done = data.get("definition_of_done")
        if not isinstance(done, dict):
            continue
        for field_name in ("provided_guarantees", "required_guarantees"):
            entries = done.get(field_name)
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if isinstance(entry, dict) and isinstance(entry.get("obligation_id"), str):
                    found.add(entry["obligation_id"])
    return frozenset(found)


def discover_target_index(
    workspace: Path,
    work_packages: set[str] | None = None,
) -> TargetIndex:
    """The workspace's real boundary, bridge and manifest-declared
    obligation ids, without running the artifact validators.

    Used by ``validate_closure`` (structural) and by gate-g14 as the
    fallback when no project descriptor is available.  Gate-g14's normal
    path passes its own already-validated boundary/bridge lookups and its
    cluster-scoped obligations instead."""
    return TargetIndex(
        boundary_ids=_canonical_ids(workspace, "_boundaries", "boundary_id"),
        bridge_ids=_canonical_ids(workspace, "_bridges", "bridge_id"),
        obligation_ids=_manifest_obligation_ids(workspace, work_packages),
    )


def _kind_label(kind: str) -> str:
    return {
        "boundary": "a boundary contract",
        "bridge": "a bridge specification",
        "obligation": "an obligation declared by a work-package manifest",
    }[kind]


def _out_of_scope_message(
    raw: str,
    kind: str,
    target_id: str,
    scope_label: str | None,
) -> str:
    scope = scope_label or "this cluster"
    return (
        f"affected_edges entry {raw!r} names a real {_kind_label(kind)} in this workspace, "
        f"but it is not part of the closure or dependency-reached scope of {scope} -- a "
        "sibling cluster's target cannot locate this cluster's shortfall, and the "
        "association is not transitive through an id alone. Reach it from an in-scope "
        "work package (required_preconditions_to_establish[] for a bridge, "
        "trusted_assumptions[] or that bridge's own boundary_id for a boundary) and "
        "re-review the record, or target a real in-scope artifact"
    )


def resolve_affected_edges(
    raw_edges: object,
    index: TargetIndex,
    *,
    allow_legacy_bare: bool = True,
    workspace_index: TargetIndex | None = None,
    scope_label: str | None = None,
    association_gaps: dict[str, str] | None = None,
    ambiguous_targets: dict[str, str] | None = None,
) -> tuple[dict[str, str], list[str]]:
    """Resolve every entry in ``raw_edges`` against ``index``.

    Returns ``(resolved, findings)`` where ``resolved`` maps the raw
    string to the kind it resolved as.  Any finding means at least one
    entry is not a real located target; callers must refuse the record
    (or, for gate-g14, refuse to act on it) rather than release on it.
    The findings name the entry and the exact correction, never a vague
    "invalid edge".

    ``workspace_index`` is optional and only used for diagnostics: when
    a target is real workspace-wide but absent from the (possibly
    cluster-scoped) ``index``, the finding can say that it belongs to a
    sibling scope instead of claiming the artifact does not exist.
    ``association_gaps`` maps a ``kind:id`` identity to why an in-scope
    work package's own cross-reference does not resolve to a valid
    artifact; ``ambiguous_targets`` maps one to why the id cannot be
    tied to exactly one artifact.  Neither invents a target or an edge.
    """
    if not isinstance(raw_edges, list):
        return {}, [
            (
                "affected_edges must be an array of located target ids, found "
                f"{type(raw_edges).__name__}"
            )
        ]

    resolved: dict[str, str] = {}
    findings: list[str] = []
    seen: dict[str, str] = {}
    gaps = association_gaps or {}
    ambiguous = ambiguous_targets or {}
    for raw in raw_edges:
        parsed = parse_target(raw)
        if parsed.problem is not None:
            findings.append(f"affected_edges entry {raw!r} {parsed.problem}")
            continue

        if parsed.kind is not None:
            identity = f"{parsed.kind}:{parsed.target_id}"
            if identity in ambiguous:
                findings.append(
                    f"affected_edges entry {raw!r} is ambiguous -- {ambiguous[identity]}"
                )
                continue
            if parsed.target_id not in index.ids_for(parsed.kind):
                other_kinds = index.kinds_for_id(parsed.target_id)
                if other_kinds:
                    alternatives = ", ".join(f"{kind}:{parsed.target_id}" for kind in other_kinds)
                    findings.append(
                        f"affected_edges entry {raw!r} names "
                        f"{' or '.join(_kind_label(kind) for kind in other_kinds)}, not "
                        f"{_kind_label(parsed.kind)} -- write {alternatives!r} instead"
                    )
                elif identity in gaps:
                    findings.append(
                        f"affected_edges entry {raw!r} cannot locate a target: {gaps[identity]}"
                    )
                else:
                    workspace_kinds = (
                        workspace_index.kinds_for_id(parsed.target_id)
                        if workspace_index is not None
                        else ()
                    )
                    if parsed.kind in workspace_kinds:
                        findings.append(
                            _out_of_scope_message(raw, parsed.kind, parsed.target_id, scope_label)
                        )
                    elif workspace_kinds:
                        alternatives = ", ".join(
                            f"{kind}:{parsed.target_id}" for kind in workspace_kinds
                        )
                        findings.append(
                            f"affected_edges entry {raw!r} names "
                            f"{' or '.join(_kind_label(kind) for kind in workspace_kinds)}, not "
                            f"{_kind_label(parsed.kind)} -- write {alternatives!r} instead"
                        )
                    else:
                        findings.append(
                            f"affected_edges entry {raw!r} does not resolve to any real "
                            f"{parsed.kind} target in this workspace -- a degradation must "
                            "locate its shortfall in a real artifact, never an invented id"
                        )
                continue
            kind = parsed.kind
        else:
            if not allow_legacy_bare:
                findings.append(
                    f"affected_edges entry {raw!r} uses the legacy bare-id form -- write "
                    f"'<kind>:{raw}' with one of {SUPPORTED_PREFIXES}"
                )
                continue
            matches = index.kinds_for_id(parsed.target_id)
            if not matches:
                identity_gap = next(
                    (gaps[f"{kind}:{parsed.target_id}"] for kind in TARGET_KINDS
                     if f"{kind}:{parsed.target_id}" in gaps),
                    None,
                )
                if identity_gap is not None:
                    findings.append(
                        f"affected_edges entry {raw!r} cannot locate a target: {identity_gap}"
                    )
                    continue
                identity_ambiguous = next(
                    (ambiguous[f"{kind}:{parsed.target_id}"] for kind in TARGET_KINDS
                     if f"{kind}:{parsed.target_id}" in ambiguous),
                    None,
                )
                if identity_ambiguous is not None:
                    findings.append(
                        f"affected_edges entry {raw!r} is ambiguous -- {identity_ambiguous}"
                    )
                    continue
                workspace_matches = (
                    workspace_index.kinds_for_id(parsed.target_id)
                    if workspace_index is not None
                    else ()
                )
                if len(workspace_matches) == 1:
                    findings.append(
                        _out_of_scope_message(
                            raw, workspace_matches[0], parsed.target_id, scope_label
                        )
                    )
                elif len(workspace_matches) > 1:
                    alternatives = ", ".join(
                        f"{kind}:{parsed.target_id}" for kind in workspace_matches
                    )
                    findings.append(
                        f"affected_edges entry {raw!r} is ambiguous -- it names more than one "
                        f"real target kind in this workspace; write one of {alternatives!r}"
                    )
                else:
                    findings.append(
                        f"affected_edges entry {raw!r} does not name a real boundary, bridge or "
                        "obligation in this workspace -- a degradation must locate its shortfall "
                        "in a real artifact, never an invented id"
                    )
                continue
            if len(matches) > 1:
                alternatives = ", ".join(f"{kind}:{parsed.target_id}" for kind in matches)
                findings.append(
                    f"affected_edges entry {raw!r} is ambiguous -- it names more than one real "
                    f"target kind; write one of {alternatives!r}"
                )
                continue
            kind = matches[0]
            identity = f"{kind}:{parsed.target_id}"
            if identity in ambiguous:
                findings.append(
                    f"affected_edges entry {raw!r} is ambiguous -- {ambiguous[identity]}"
                )
                continue

        if identity in seen:
            findings.append(
                f"affected_edges entry {raw!r} repeats target {identity!r}, already named by "
                f"{seen[identity]!r} -- list each located target once"
            )
            continue
        seen[identity] = str(raw)
        resolved[str(raw)] = kind
    return resolved, findings


CG3_CONDITION = "generic_callees_type_universal_or_creusot_owned"
CG3_CEILING = "per-instantiation"
CG1_CEILING = "harness-tested"


def check_ceiling_for_capability_gap(
    ceiling: object,
    failed_conditions: object,
    capability_gap: object,
) -> list[str]:
    """CG3's ceiling is ``per-instantiation``; it is not interchangeable
    with CG1's ``harness-tested``.

    ``per-instantiation`` states the exact limit plan.md §3 names: a
    Kani result holds for the enumerated monomorphizations, not for
    every type parameter.  ``harness-tested`` states that a bounded set
    of harnesses backs the claim -- fine for CG1's cross-verifier
    composition, but it does not say the type-quantification limit is
    what remains, and a CG3 record written with it overstates or at
    least misnames what remains.  A record that names the CG3 condition
    while declaring some other capability gap is also contradictory:
    the condition is *the* CG3 condition.

    This deliberately does not enforce a full CG-to-ceiling table.  The
    ceiling is still "the strongest thing the evidence supports" for
    every other gap; only the one documented mapping this issue exists
    to settle is fixed here."""
    conditions = failed_conditions if isinstance(failed_conditions, list) else []
    names_cg3 = CG3_CONDITION in conditions
    claims_cg3 = capability_gap == "CG3"

    findings: list[str] = []
    if claims_cg3 and not names_cg3:
        findings.append(
            f"capability_gap is 'CG3' but failed_conditions does not name {CG3_CONDITION!r} -- "
            "a CG3 record must name the condition it excuses"
        )
    if claims_cg3 or names_cg3:
        if capability_gap not in (None, "CG3"):
            findings.append(
                f"capability_gap is {capability_gap!r} but failed_conditions names "
                f"{CG3_CONDITION!r}, which is CG3 -- declare capability_gap 'CG3' or omit it"
            )
        if ceiling != CG3_CEILING:
            findings.append(
                f"a CG3 record must use ceiling {CG3_CEILING!r}, found {ceiling!r} -- "
                f"{CG1_CEILING!r} is CG1's ceiling and does not name CG3's "
                "type-quantification limit; a human must re-review and re-ratify the corrected "
                "record because the ruling is pinned to its exact bytes"
            )
    elif ceiling == CG3_CEILING:
        findings.append(
            f"ceiling {CG3_CEILING!r} is reserved for CG3 (generic callees under Kani), but this "
            "record names no CG3 condition and does not declare capability_gap 'CG3'"
        )
    return findings


def targets_by_kind(resolved: dict[str, str]) -> dict[str, list[str]]:
    """Group the resolved raw targets by kind, for diagnostics that want
    to say *what* a record located rather than only that it resolved."""
    grouped: dict[str, list[str]] = {kind: [] for kind in TARGET_KINDS}
    for raw, kind in resolved.items():
        grouped[kind].append(raw)
    return {kind: values for kind, values in grouped.items() if values}
