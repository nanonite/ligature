#!/usr/bin/env python3
"""Work-package manifest validation (plan.md §10/§10.1, chainlink #14).

The artifact boundary between this pipeline and the orchestrator that
implements the Rust code -- this schema IS the interface spec for
"outputs to pass to an orchestrator." G1a (schema) first, then the
§10.1 validator rules that are genuinely mechanical today:

  - gate_integrity hashes match the real files on disk BEFORE any gate
    runs (G13 pre-flight) -- computed and compared, not just structurally
    shaped, and the resolved path must stay inside workspace_root (an
    external review found gate_integrity accepted an absolute path or a
    ../ traversal that escaped the workspace entirely).
  - allowed_write_set and protected_write_set patterns are workspace-
    relative (check_write_set_anchoring rejects an absolute pattern or a
    literal ".." segment anywhere -- an external review found
    allowed_write_set: ["../outside-worktree/**"] passed with zero errors,
    the write-policy equivalent of the gate_integrity path escape fixed
    below) and don't overlap with each other, using real glob-pattern
    intersection (_glob_language_overlap): a product-automaton BFS
    reachability check, exact for the literal/*/** grammar this schema
    uses, applied at both the path-segment level ("**") and, within one
    segment, the character level ("*"/"?", so "docs/*-schema.json" is
    handled correctly too, not just whole-segment wildcards). Two review
    rounds found real gaps in the overlap check itself: literal-string-only
    comparison first (allowed=scripts/dummy_gate.py vs protected=scripts/**
    reported clean), then a missing "consume a token while remaining on
    the star" transition in the very first fix (scripts/subdir/tool.py vs
    scripts/** still reported clean, since ** only ever matched zero or
    exactly one segment).
  - every trusted_assumptions[].assumption_ref resolves to EXACTLY one
    real, CANONICAL boundary contract: matched by that contract's own
    declared boundary_id field (not a filename glob built from untrusted
    input -- an earlier version let boundary_id: "*" resolve successfully),
    required to pass both naming/layout (#8's check) and full G1a schema
    validation (an earlier version trusted any JSON file with a matching
    field anywhere under a directory named _boundaries -- reproduced with
    junk/not-a-crate/_boundaries/anything.json), and restricted to exactly
    the canonical crate boundary directories the caller supplies. This is
    always enforced from pipeline.py (which derives the directories from
    the project descriptor automatically); the standalone CLI below
    requires the invoker to explicitly choose --descriptor or
    --allowed-boundary-dir -- an external review found this file's own
    main() always passed allowed_boundary_dirs=None, silently
    reintroducing the "any directory named _boundaries, anywhere" gap
    outside pipeline.py even after the library-level fix landed. A first
    attempt at fixing that added a third, named opt-out flag
    (--allow-any-crate-boundary); a second review round found that flag
    was the identical trust gap behind an explicit switch (reproduced end
    to end) and it was removed rather than kept as a documented escape
    hatch -- the same call already made for review_checkpoint.py's
    standalone `approve` (#39: removed outright, not offered with
    --skip-validation). There is no way to skip this restriction from the
    standalone CLI, only ways to supply it. Missing specs_search_root entirely when
    trusted_assumptions is non-empty is a hard error, not an optional
    enrichment that degrades to a footnote -- this is one of this
    validator's three claimed mechanical guarantees.
  - provided-guarantee harnesses classify their assurance verifier:
    ``creusot`` / ``verus`` are verifier identities, while Kani uses the
    exact Rust function name prefixed with ``kani_``. The evidence kind
    must match that declaration.
  - the witness renderer implementation (scripts/witness_renderer.py,
    plus scripts/xml_escape.py -- a direct helper it imports for its
    own text escaping, closing the transitive gap) has its own
    gate_integrity entry, is covered by protected_write_set, and is
    NOT covered by allowed_write_set (plan.md §16.5, chainlink #35):
    check_witness_renderer_integrity, unconditional for every manifest
    and project-agnostic (these are this pipeline's own fixed
    implementation paths, the same role scripts/closure_gate.py etc.
    already play in plan.md §10's own worked example -- never a
    project's concept/cluster/crate/witness_id). Reuses
    check_gate_integrity for hash/containment (already runs against
    every present entry) and _patterns_can_overlap for write-set
    coverage (the same product-automaton engine, not a second matcher)
    -- this adds only "the renderer's own entries must be present and
    correctly covered," nothing new to the underlying machinery.
    chainlink #84: `ligature init` installs both files (managed,
    byte-identical to the product's own implementation), so a workspace
    the shipped binary initialized can satisfy this requirement at all
    -- before that, no pilot root had a scripts/ directory and this
    check could only ever report "runner not found".
  - a witness-kind mitigation is rejected unless its assumption's risk is
    low, even alongside a stronger mitigation on the same entry, and a
    low-risk witness still requires its own human-risk-acceptance
    mitigation beside it (plan.md §12/§16.5, chainlink #36):
    check_witness_mitigation_risk_tier, gate G6. witness is already a
    schema-valid mitigation kind (docs/work-package-manifest-schema.json);
    this is the missing cross-field composition rule G1a's per-item
    schema cannot express on its own.
  - the rest of plan.md §12's risk-tier composition is compared too
    (chainlink #210(c), check_assumption_risk_tiers): critical/high need
    human-risk-acceptance plus at least one technical mitigation, and low
    needs explicit human acceptance. The fixed table is stated in
    docs/reliance-policy.template.md; medium's "issue + plan" half is the
    schema-required tracking_issue plus a declared mitigation.

Accepts both .json and .yaml/.yml manifests -- plan.md §10's own worked
example is `ci/manifest/WP-MCMC-004.yaml`.

NOT implemented, and not silently skipped either -- both report a visible
info finding instead of passing or failing silently:
  - provenance.promotion_id resolving against a real promotion receipt:
    chainlink #15 (detached promotion receipt) doesn't exist yet, so
    there is nothing to resolve against.
  - "every owned function's source path is covered by allowed_write_set":
    functions[] are Rust module paths (e.g. scheduler::TaskQueue::pop_ready)
    with no schema-computable mapping to a file path without actually
    searching real crate source, which doesn't exist in this workspace.
    Reported as a known gap, not faked as either a pass or a fail.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator

sys.path.insert(0, str(Path(__file__).resolve().parent))
import next_action  # noqa: E402
import resources  # noqa: E402
from external_evidence import (
    external_kinds,
    external_kinds_for_claim,
    is_external_evidence_kind,
)
from manifest_input import (
    ManifestInputError,  # noqa: E402
    ensure_manifest_path,  # noqa: E402
    read_manifest_text,  # noqa: E402
)
from project_descriptor import (
    ProjectDescriptorError,  # noqa: E402
    crate_directories_by_identifier,  # noqa: E402
    unresolved_manifest_crate_identifiers,  # noqa: E402
    boundary_dirs_for_descriptor,  # noqa: E402
    load_project_descriptor,  # noqa: E402
)
from schema_utils import make_validator  # noqa: E402
from verifier_policy import (  # noqa: E402
    VERIFIER_FREE_CLAIM,
    VERIFIER_FREE_OWNER,
    policy_for_cluster,
)
from validate_boundary_contracts import (
    load_validator as load_boundary_validator,  # noqa: E402
)
from validate_boundary_naming import check_file as check_boundary_naming  # noqa: E402
from validate_boundary_naming import find_boundary_files  # noqa: E402

SCHEMA_PATH = resources.resource_path("docs", "work-package-manifest-schema.json")
_KANI_HARNESS_RE = re.compile(r"^kani_[A-Za-z_][A-Za-z0-9_]*$")
_TARGET_TRIPLE_SUFFIX = re.compile(
    r"-(?:x86_64|aarch64|i686|armv7|riscv64|powerpc64|s390x|wasm32|loongarch64)-.+$"
)


@dataclass
class Finding:
    gate: str
    path: Path
    reason: str
    severity: str = "error"

    def __str__(self) -> str:
        return f"[{self.gate}/{self.severity}] {self.path}: {self.reason}"


def load_schema() -> dict:
    return json.loads(SCHEMA_PATH.read_text())


def load_validator() -> Draft202012Validator:
    return make_validator(load_schema())


def format_manifest_schema_error(data: dict, error) -> str:
    """Render schema errors with a correction for unsupported verifier names.

    JSON Schema's ``oneOf`` diagnostic says only that a custom name such
    as ``counter_capacity`` matched no alternative. Both G1a and assurance
    intake use this formatter so callers learn that the name belongs in
    ``--verus-function`` while the manifest declares ``verus``.
    """
    path = list(error.absolute_path)
    field = "/".join(str(part) for part in path) or "<root>"
    if (
        len(path) == 4
        and path[:2] == ["definition_of_done", "provided_guarantees"]
        and path[3] == "harness"
    ):
        try:
            harness = data["definition_of_done"]["provided_guarantees"][path[2]]["harness"]
        except (KeyError, IndexError, TypeError):
            harness = None
        if not (
            harness in ("creusot", "verus")
            or isinstance(harness, str)
            and _KANI_HARNESS_RE.fullmatch(harness)
        ):
            return (
                f"manifest field {field}: unsupported verifier/harness {harness!r}; use "
                "'creusot' or 'verus', or the exact Kani function name prefixed with "
                "'kani_'. For Verus, put the exact function key in --verus-function"
            )
    return f"manifest field {field}: {error.message}"


def gate_g1a(path: Path, data: dict, validator: Draft202012Validator) -> list[Finding]:
    findings = []
    for error in validator.iter_errors(data):
        findings.append(Finding("G1a", path, format_manifest_schema_error(data, error)))
    return findings


# ---------------------------------------------------------------------------
# Glob-pattern intersection for write-set overlap (finding 1, and its
# follow-up review round).
#
# A naive "does A match B" check is wrong in both directions: literal
# strings need to be tested against the OTHER side's pattern, and two
# wildcarded patterns need real intersection, not a substring/prefix
# guess -- a plain "shared static prefix" heuristic would falsely flag
# "crates/*/src/**" against "crates/*/specs/**" as overlapping (same
# prefix "crates/", genuinely disjoint subtrees).
#
# _glob_language_overlap is BFS reachability over the product automaton of
# two simple glob patterns: `star` matches zero or more arbitrary tokens
# (a Kleene star with a self-loop AND an epsilon exit -- the first review
# round's recursion only modeled the epsilon exit, so "scripts/**" never
# matched more than one segment past "scripts/"; a second, unrelated-looking
# review round caught the same missing self-loop transition), `any_one`
# matches exactly one arbitrary token, anything else must match exactly.
# This one function is reused at two levels of the same restricted glob
# grammar: path segments (star="**", any_one=None -- a bare "*" segment is
# just delegated to the character level below, where its meaning as "any
# run of characters" falls out naturally) and, within a single segment,
# characters (star="*", any_one="?"), so "docs/*-schema.json" -- an inline
# wildcard mixed with literal text inside one segment, not a whole-segment
# "*" -- is handled by the exact same mechanism instead of a second,
# separately-buggy special case.
# ---------------------------------------------------------------------------


def _glob_language_overlap(a_tokens: list, b_tokens: list, star, any_one=None) -> bool:
    from collections import deque

    target = (len(a_tokens), len(b_tokens))
    if target == (0, 0):
        return True

    def compatible(x, y) -> bool:
        if x == star or y == star or x == any_one or y == any_one:
            return True
        return x == y

    seen = {(0, 0)}
    queue = deque([(0, 0)])
    while queue:
        i, j = queue.popleft()
        successors = []
        if i < len(a_tokens) and a_tokens[i] == star:
            successors.append((i + 1, j))  # ** matches zero segments -- skip it
        if j < len(b_tokens) and b_tokens[j] == star:
            successors.append((i, j + 1))
        if i < len(a_tokens) and j < len(b_tokens) and compatible(a_tokens[i], b_tokens[j]):
            # One shared token consumed. A `star` token consumes via its
            # self-loop and stays put (it may consume more later); anything
            # else consumes exactly once and advances.
            a_next = i if a_tokens[i] == star else i + 1
            b_next = j if b_tokens[j] == star else j + 1
            successors.append((a_next, b_next))
        for s in successors:
            if s == target:
                return True
            if s not in seen:
                seen.add(s)
                queue.append(s)
    return False


def _segments_overlap(seg_a: str, seg_b: str) -> bool:
    """Character-level intersection within a single path segment -- "*"
    here means "any run of characters" (including zero, so a bare "*"
    segment correctly reduces to "matches any segment content" with no
    special-casing needed), "?" means exactly one arbitrary character."""
    if seg_a == seg_b:
        return True
    return _glob_language_overlap(list(seg_a), list(seg_b), star="*", any_one="?")


def _segments(pattern: str) -> list[str]:
    """A trailing "/" means "this directory and everything under it" --
    every allowed/protected example throughout plan.md uses that
    convention for directories (vs. an explicit "**" or a bare filename)."""
    is_dir_prefix = pattern.endswith("/")
    segs = [s for s in pattern.split("/") if s != ""]
    if is_dir_prefix:
        segs.append("**")
    return segs


def _patterns_can_overlap(a: str, b: str) -> bool:
    a_segs, b_segs = _segments(a), _segments(b)

    def path_level_compatible(seg_a: str, seg_b: str) -> bool:
        if seg_a == "**" or seg_b == "**":
            return True
        return _segments_overlap(seg_a, seg_b)

    # Path-segment level reuses the same automaton, with "**" as the
    # segment-level star and per-segment compatibility delegated to the
    # character-level check above instead of a fixed any_one token.
    target = (len(a_segs), len(b_segs))
    if target == (0, 0):
        return True
    from collections import deque

    seen = {(0, 0)}
    queue = deque([(0, 0)])
    while queue:
        i, j = queue.popleft()
        successors = []
        if i < len(a_segs) and a_segs[i] == "**":
            successors.append((i + 1, j))
        if j < len(b_segs) and b_segs[j] == "**":
            successors.append((i, j + 1))
        if i < len(a_segs) and j < len(b_segs) and path_level_compatible(a_segs[i], b_segs[j]):
            a_next = i if a_segs[i] == "**" else i + 1
            b_next = j if b_segs[j] == "**" else j + 1
            successors.append((a_next, b_next))
        for s in successors:
            if s == target:
                return True
            if s not in seen:
                seen.add(s)
                queue.append(s)
    return False


def _pattern_escapes_workspace(pattern: str) -> bool:
    """Syntactic, not filesystem resolution -- these are glob patterns
    (may contain */**), so Path.resolve() doesn't mean anything useful
    for one. An absolute pattern or a literal ".." segment anywhere is
    the write-set-pattern equivalent of the gate_integrity path escape
    (external review, high severity): "../outside-worktree/**" in
    allowed_write_set reported zero findings before this check existed."""
    if pattern.startswith("/"):
        return True
    return ".." in pattern.split("/")


def check_write_set_anchoring(path: Path, data: dict) -> list[Finding]:
    findings: list[Finding] = []
    for field in ("allowed_write_set", "protected_write_set"):
        for pattern in data["write_policy"][field]:
            if _pattern_escapes_workspace(pattern):
                findings.append(
                    Finding(
                        "G13", path,
                        f"{field}: {pattern!r} is not workspace-relative -- absolute paths "
                        "and .. segments are refused, not resolved",
                    )
                )
    return findings


def check_write_set_disjointness(path: Path, data: dict) -> list[Finding]:
    allowed = data["write_policy"]["allowed_write_set"]
    protected = data["write_policy"]["protected_write_set"]
    conflicts = [
        (a, p) for a in allowed for p in protected if _patterns_can_overlap(a, p)
    ]
    if not conflicts:
        return []
    detail = "; ".join(f"{a!r} overlaps protected {p!r}" for a, p in conflicts)
    return [
        Finding("G13", path, f"allowed_write_set overlaps protected_write_set: {detail}")
    ]


def _sha256(file_path: Path) -> str:
    return "sha256:" + hashlib.sha256(file_path.read_bytes()).hexdigest()


def check_gate_integrity(path: Path, data: dict, workspace_root: Path) -> list[Finding]:
    """G13 pre-flight: every gate implementation hash must match before
    any gate runs. An implementing agent that can edit scripts/ can
    otherwise make a wrong feature look right -- and a gate_integrity
    entry that resolves outside the workspace (absolute path, or a ../
    traversal) is checking someone else's file, not this project's, which
    is just as dangerous as not checking at all."""
    findings: list[Finding] = []
    workspace_resolved = workspace_root.resolve()
    for entry in data["gate_integrity"]:
        runner_path = (workspace_root / entry["runner"]).resolve()
        try:
            runner_path.relative_to(workspace_resolved)
        except ValueError:
            findings.append(
                Finding(
                    "G13", path,
                    f"gate_integrity runner escapes the workspace: {entry['runner']!r} "
                    f"resolves to {runner_path}, outside {workspace_resolved}",
                )
            )
            continue
        if not runner_path.is_file():
            findings.append(
                Finding("G13", path, f"gate_integrity runner not found: {entry['runner']}")
            )
            continue
        actual = _sha256(runner_path)
        if actual != entry["hash"]:
            findings.append(
                Finding(
                    "G13",
                    path,
                    f"gate_integrity hash mismatch for {entry['runner']}: "
                    f"declared {entry['hash']}, actual {actual}",
                )
            )
    return findings


WITNESS_RENDERER_INTEGRITY_PATHS = ("scripts/witness_renderer.py", "scripts/xml_escape.py")


def _pattern_covers_path(pattern: str, concrete_path: str) -> bool:
    """Whether a workspace-relative glob PATTERN (allowed_write_set's or
    protected_write_set's own grammar) covers a concrete, literal path
    -- reuses _patterns_can_overlap's own product-automaton engine
    rather than a second matcher: a literal path's own "language" is the
    singleton set containing itself, so pattern/literal coverage is
    exactly pattern/pattern overlap with the literal side unable to
    wildcard. This is the same engine chainlink #14's own review chain
    hardened to correctly match "scripts/**" against something nested
    more than one segment deep -- reused here, not re-derived, so a
    broad pattern's coverage claim is proven, not assumed."""
    return _patterns_can_overlap(pattern, concrete_path)


def check_witness_renderer_integrity(path: Path, data: dict, workspace_root: Path) -> list[Finding]:
    """plan.md §16.5 (chainlink #35): the witness renderer is
    gate-adjacent code -- an implementing agent able to edit it
    unchecked could make a wrong feature's evidence look right, the
    same reasoning every other pinned gate implementation in this
    schema's own gate_integrity worked example (plan.md §10) already
    gets. Project-agnostic: WITNESS_RENDERER_INTEGRITY_PATHS names THIS
    PIPELINE's own fixed implementation files (the same role
    scripts/closure_gate.py etc. already play there), never a
    downstream project's own concept/cluster/crate/witness_id.
    scripts/xml_escape.py is included alongside scripts/witness_renderer.py
    because witness_renderer.py imports it directly for its own text
    escaping -- a modification there can change rendered evidence just
    as surely as one to witness_renderer.py itself, closing the
    transitive integrity gap rather than pinning only the entrypoint.

    Three independent, unconditional requirements, all G13 pre-flight,
    for EVERY work-package manifest (not conditional on whether this
    particular package's own obligations happen to touch witnesses --
    the other pinned gate implementations aren't conditional on package
    scope either):
      1. Each path has its own gate_integrity entry. Hash correctness
         and workspace/symlink containment for whatever IS present are
         already checked for real by check_gate_integrity, which runs
         against every present entry regardless of runner name -- this
         adds only the "must be present at all" half, which nothing
         else in this schema enforces for ANY runner today.
      2. Each path is covered by protected_write_set -- a real
         glob-overlap check (_pattern_covers_path), not merely "some
         pattern looks broad enough."
      3. Neither path is covered by allowed_write_set -- gate-adjacent
         code must never be writable by the implementing agent,
         regardless of whether protected_write_set also covers it."""
    findings: list[Finding] = []
    integrity_runners = {entry["runner"] for entry in data["gate_integrity"]}
    allowed = data["write_policy"]["allowed_write_set"]
    protected = data["write_policy"]["protected_write_set"]

    for runner in WITNESS_RENDERER_INTEGRITY_PATHS:
        if runner not in integrity_runners:
            findings.append(
                Finding(
                    "G13", path,
                    f"gate_integrity is missing a required entry for the witness renderer "
                    f"implementation {runner!r}",
                )
            )
        if not any(_pattern_covers_path(pattern, runner) for pattern in protected):
            findings.append(
                Finding(
                    "G13", path,
                    f"{runner!r} (witness renderer implementation) is not covered by "
                    "protected_write_set -- gate-adjacent code must be protected, not merely "
                    "hash-pinned",
                )
            )
        overlapping_allowed = [pattern for pattern in allowed if _pattern_covers_path(pattern, runner)]
        if overlapping_allowed:
            findings.append(
                Finding(
                    "G13", path,
                    f"{runner!r} (witness renderer implementation) is covered by allowed_write_set "
                    f"({', '.join(sorted(overlapping_allowed))}) -- gate-adjacent code must never be "
                    "writable by the implementing agent",
                )
            )
    return findings


def check_trusted_assumptions(
    path: Path,
    data: dict,
    specs_search_root: Path | None,
    allowed_boundary_dirs: list[Path] | None = None,
    workspace_root: Path | None = None,
) -> list[Finding]:
    """§10.1: every assumption_ref resolves to a real boundary + tracking
    issue + hash. Resolution is by the boundary contract's own declared
    boundary_id field, matched exactly -- never by interpolating
    untrusted boundary_id text into a glob pattern (an earlier version
    did exactly that; a boundary_id of "*" matched every boundary file in
    the tree). Requires exactly one match: zero is dangling, more than
    one is ambiguous, neither is a pass.

    A candidate file only counts as "a real boundary contract" if it
    passes naming/layout (#8's check_boundary_naming: flat, __to__,
    boundary_id == filename stem) AND full G1a schema validation -- an
    external review placed a schema-shaped-enough JSON file at
    junk/not-a-crate/_boundaries/anything.json and it resolved
    successfully, because the only prior requirement was "some JSON file
    under some directory literally named _boundaries, anywhere in the
    tree" (deliberately broad for #8's own naming-violation-detection
    purpose, but wrong to inherit here where the goal is trusting the
    content). When allowed_boundary_dirs is given (pipeline.py supplies
    the project descriptor's declared <crate_dir>/specs/_boundaries
    directories), candidates are further restricted to exactly those
    directories -- the same anchoring discipline as the boundary-contract
    approval dispatcher.

    Missing specs_search_root while trusted_assumptions is non-empty is a
    hard error, not an info-severity footnote -- this check is one of
    this validator's three claimed mechanical guarantees, not a
    best-effort enrichment like the boundary applies_to check elsewhere
    in this pipeline. An earlier version degraded it to non-blocking,
    which let `validate-work-package` print OK without ever performing
    the check it claims to perform."""
    assumptions = data["definition_of_done"]["trusted_assumptions"]
    if not assumptions:
        return []

    if specs_search_root is None:
        return [
            Finding(
                "10.1", path,
                f"{len(assumptions)} trusted_assumptions present but no specs_search_root "
                "given -- assumption_ref resolution cannot be skipped, it is one of this "
                "validator's core guarantees",
            )
        ]

    try:
        boundary_files = find_boundary_files(specs_search_root)
    except FileNotFoundError as e:
        return [Finding("10.1", path, f"specs_search_root: {e}")]

    allowed_dirs_resolved = (
        {d.resolve() for d in allowed_boundary_dirs} if allowed_boundary_dirs is not None else None
    )
    boundary_validator = load_boundary_validator()

    boundaries_by_id: dict[str, list[Path]] = {}
    for bpath in boundary_files:
        if bpath.suffix != ".json":
            continue
        if allowed_dirs_resolved is not None and bpath.resolve().parent not in allowed_dirs_resolved:
            continue
        if check_boundary_naming(bpath):  # non-empty violations -> not canonical
            continue
        try:
            bdata = json.loads(bpath.read_text())
        except json.JSONDecodeError:
            continue
        if list(boundary_validator.iter_errors(bdata)):  # fails G1a -> not trustworthy content
            continue
        bid = bdata.get("boundary_id")
        if isinstance(bid, str):
            boundaries_by_id.setdefault(bid, []).append(bpath)

    findings: list[Finding] = []
    for entry in assumptions:
        ref = entry["assumption_ref"]
        # Chainlink #59 phase B: a registry-form reference
        # ({"assumption_id": "ASM-..."}) resolves against
        # docs/assumption-registry-schema.json rather than a boundary
        # contract. chainlink #210: resolve it HERE too, at the point the
        # manifest is validated, instead of accepting any well-shaped id and
        # leaving a dangling reference for a later workspace-wide gate.
        if "assumption_id" in ref:
            if workspace_root is not None:
                import assumption_registry  # local: keeps this module's import graph small

                for finding in assumption_registry.resolve_reference_findings(
                    workspace_root, ref, source=path, label=f"{path.name} trusted_assumptions[]"
                ):
                    findings.append(Finding("10.1", path, finding.reason))
            continue
        boundary_id = ref["boundary_id"]
        matches = boundaries_by_id.get(boundary_id, [])

        if not matches:
            findings.append(
                Finding(
                    "10.1", path,
                    f"assumption_ref {boundary_id!r} does not resolve to any boundary contract",
                )
            )
            continue
        if len(matches) > 1:
            findings.append(
                Finding(
                    "10.1", path,
                    f"assumption_ref {boundary_id!r} resolves ambiguously to "
                    f"{len(matches)} boundary contracts declaring the same boundary_id: "
                    f"{[str(m) for m in sorted(matches)]}",
                )
            )
            continue

        boundary = json.loads(matches[0].read_text())
        boundary_assumptions = boundary.get("assumptions", [])
        match = next(
            (
                a for a in boundary_assumptions
                if a.get("tracking_issue") == ref["tracking_issue"]
                and a.get("assumption_hash") == ref["assumption_hash"]
            ),
            None,
        )
        if match is None:
            findings.append(
                Finding(
                    "10.1", path,
                    f"assumption_ref {boundary_id!r} resolves, but no assumption in it matches "
                    f"tracking_issue={ref['tracking_issue']!r} assumption_hash={ref['assumption_hash']!r}",
                )
            )
    return findings


def check_witness_mitigation_risk_tier(path: Path, data: dict) -> list[Finding]:
    """plan.md §12/§16.5 (chainlink #36): `witness` is a typed mitigation
    kind acceptable at risk tier low only -- an example, one fixture
    wide, strictly weaker than an example-test, property test, or proof.
    Reject a witness-kind mitigation on any assumption whose risk is
    medium, high, or critical, even when a stronger mitigation (test,
    proof, human-risk-acceptance, ...) is also present on the same
    entry -- an inappropriate-tier witness is itself the defect; a
    stronger sibling mitigation does not excuse it.

    At risk low, this section's own requirement is "issue + explicit
    acceptance": the issue half is already structurally required via
    assumption_ref.tracking_issue, and the explicit-acceptance half is
    the existing human-risk-acceptance mitigation kind. A witness never
    stands in for that acceptance by itself -- it augments, it does not
    replace, so a low-risk witness mitigation still requires its own
    human-risk-acceptance mitigation alongside it on the same entry.
    This reuses the existing field rather than inventing a new authority
    mechanism."""
    findings: list[Finding] = []
    for entry in data["definition_of_done"]["trusted_assumptions"]:
        kinds = [m["kind"] for m in entry["mitigations"]]
        if "witness" not in kinds:
            continue
        risk = entry["risk"]
        ref = entry["assumption_ref"]
        boundary_id = ref.get("boundary_id") or ref.get("assumption_id") or "(unknown)"
        if risk != "low":
            findings.append(
                Finding(
                    "G6", path,
                    f"assumption_ref {boundary_id!r} has a witness-kind mitigation but risk "
                    f"{risk!r} -- witness is acceptable at risk tier low only (plan.md "
                    "§12/§16.5); a stronger mitigation present alongside it does not excuse this",
                )
            )
            continue
        if "human-risk-acceptance" not in kinds:
            findings.append(
                Finding(
                    "G6", path,
                    f"assumption_ref {boundary_id!r} has a witness-kind mitigation at risk low "
                    "but no human-risk-acceptance mitigation -- a witness does not by itself "
                    "satisfy this risk tier's explicit-acceptance requirement (plan.md §12)",
                )
            )
    return findings


TECHNICAL_MITIGATION_KINDS = frozenset(
    {"test", "proof", "static-analysis", "monitor", "environment-control"}
)

ASSUMPTION_TIER_REQUIREMENTS = {
    # plan.md §12's typed-mitigation table, stated as the fixed section of
    # docs/reliance-policy.template.md so the policy and the gate name the
    # same rule. "issue" is already structural: assumption_ref.tracking_issue
    # is required by the manifest schema.
    "critical": (frozenset({"human-risk-acceptance"}), TECHNICAL_MITIGATION_KINDS),
    "high": (frozenset({"human-risk-acceptance"}), TECHNICAL_MITIGATION_KINDS),
    "medium": (frozenset(), frozenset()),
    "low": (frozenset({"human-risk-acceptance"}), frozenset()),
}


def check_assumption_risk_tiers(path: Path, data: dict) -> list[Finding]:
    """plan.md §12's risk/mitigation composition, chainlink #210(c): a
    typed mitigation list is not evidence that the entry meets its own
    risk tier. Before this check only the witness-specific slice was
    compared, so a `critical` assumption carrying a single
    human-risk-acceptance (or a `high` one with no technical mitigation)
    validated cleanly.

    The fixed table lives in docs/reliance-policy.template.md, the same
    document an operator reviews. This gate compares every
    ``trusted_assumptions[]`` entry against it; the tracking issue half of
    medium/low is already enforced by the schema's required
    ``assumption_ref.tracking_issue``."""
    findings: list[Finding] = []
    for entry in data["definition_of_done"]["trusted_assumptions"]:
        risk = entry["risk"]
        required_kinds, any_technical = ASSUMPTION_TIER_REQUIREMENTS[risk]
        kinds = {mitigation["kind"] for mitigation in entry["mitigations"]}
        ref = entry["assumption_ref"]
        label = ref.get("assumption_id") or ref.get("boundary_id") or "(unknown)"
        missing = sorted(required_kinds - kinds)
        if missing:
            findings.append(
                Finding(
                    "G6", path,
                    f"assumption_ref {label!r} is risk {risk!r} but lacks required "
                    f"mitigation kind(s) {missing!r} -- plan.md §12's fixed risk-tier "
                    "table (docs/reliance-policy.template.md) requires explicit human "
                    "risk acceptance at this tier",
                )
            )
        if any_technical and not (kinds & any_technical):
            findings.append(
                Finding(
                    "G6", path,
                    f"assumption_ref {label!r} is risk {risk!r} but has no technical "
                    f"mitigation ({sorted(any_technical)!r}) -- plan.md §12's fixed "
                    "risk-tier table (docs/reliance-policy.template.md) requires at least "
                    "one at this tier; human acceptance alone is not a technical control",
                )
            )
    return findings


def check_promotion_reference(path: Path, data: dict) -> list[Finding]:
    return [
        Finding(
            "10.1", path,
            f"provenance.promotion_id {data['provenance']['promotion_id']!r} cannot be resolved "
            "against a real promotion receipt yet -- chainlink #15 (detached promotion receipt) "
            "is not implemented",
            severity="info",
        )
    ]


def check_write_set_coverage_of_functions(path: Path, data: dict) -> list[Finding]:
    return [
        Finding(
            "10.1", path,
            "\"every owned function's source path is covered by allowed_write_set\" is not "
            "checked -- functions[] are Rust module paths with no schema-computable mapping to "
            "a file path without searching real crate source, which this workspace doesn't have",
            severity="info",
        )
    ]


def check_function_crate_identifiers(
    path: Path, data: dict, descriptor: dict | None
) -> list[Finding]:
    """Every ``functions[]`` entry must name a descriptor crate directory.

    ``run-verifier`` resolves the first path segment against each
    ``crates[].crate_dir`` basename with Cargo's ``-`` -> ``_`` normalisation.
    A manifest written from concept/type names (the swisstable-verus
    ``ControlBytes::is_empty`` case, chainlink #222) cannot be run at all, so
    the manifest check reports it with the exact fix instead of leaving it to
    be discovered at Stage 8. A single root crate (``crate_dir`` ``"."``) is
    exempt because its identifiers name the package/target.
    """
    if descriptor is None:
        return []
    unresolved = unresolved_manifest_crate_identifiers(data, descriptor)
    if not unresolved:
        return []
    declared = ", ".join(sorted(crate_directories_by_identifier(descriptor))) or "none"
    findings: list[Finding] = []
    for function, identifier in unresolved:
        findings.append(
            Finding(
                "10.1",
                path,
                f"functions[] entry {function!r} names crate identifier {identifier!r}, "
                f"but no project-descriptor crates[].crate_dir normalizes to it "
                f"(declared identifiers: {declared}); prefix the function with the "
                "crate/package identifier (for example "
                "'swisstable_verus_core::ControlBytes::is_empty' for crate_dir "
                "'rust/swisstable-verus-core') or declare the crate in "
                "project-descriptor.json and regenerate the manifest with "
                "generate-work-package",
            )
        )
    return findings


def check_toolchain_compatibility(
    path: Path, data: dict, workspace_root: Path, descriptor: dict | None
) -> list[Finding]:
    """Reject manifest toolchains that run-verifier cannot execute."""
    provenance = data.get("provenance") or {}
    toolchain = provenance.get("toolchain")
    if not isinstance(toolchain, str) or not toolchain:
        return []

    crate_dirs = crate_directories_by_identifier(descriptor) if descriptor is not None else {}
    selected_crate_dirs = {
        crate_dir
        for function in data.get("functions") or []
        if isinstance(function, str)
        for crate_dir in crate_dirs.get(function.split("::", 1)[0], ())
    }
    # run-verifier checks each selected crate's file before the workspace
    # file; the root file applies only to crates without a local pin.
    selected_files = {
        workspace_root / crate_dir / "rust-toolchain.toml"
        for crate_dir in selected_crate_dirs
    }
    root_file = workspace_root / "rust-toolchain.toml"
    checked_files = {
        local_file if local_file.is_file() else root_file
        for local_file in selected_files
    }
    if not selected_files:
        checked_files.add(root_file)
    findings: list[Finding] = []
    for toolchain_file in sorted(file for file in checked_files if file.is_file()):
        try:
            toolchain_data = tomllib.loads(toolchain_file.read_text())
        except (OSError, tomllib.TOMLDecodeError) as exc:
            findings.append(
                Finding(
                    "10.1",
                    path,
                    f"{toolchain_file} is not a readable rust-toolchain.toml: {exc}",
                )
            )
            continue
        entry = toolchain_data.get("toolchain")
        channel = entry.get("channel") if isinstance(entry, dict) else None
        if not isinstance(channel, str) or not channel:
            continue
        if _TARGET_TRIPLE_SUFFIX.sub("", toolchain.strip()) == _TARGET_TRIPLE_SUFFIX.sub(
            "", channel.strip()
        ):
            continue
        findings.append(
            Finding(
                "10.1",
                path,
                f"manifest provenance pins toolchain {toolchain!r}, but {toolchain_file} "
                f"names channel {channel!r}; regenerate via "
                "`generate-work-package --regenerate` to align the manifest with the crate toolchain",
            )
        )
    return findings


def check_external_evidence_declarations(
    path: Path,
    data: dict,
    descriptor: dict | None,
    workspace_root: Path | None = None,
) -> list[Finding]:
    """Resolve every external-<name> kind against the project descriptor.

    The manifest schema deliberately keeps the external namespace open so a
    project can add a tool without a Ligature release.  With descriptor
    context, this check makes the reference real: an undeclared kind, a
    guarantee whose harness is external but whose required assurance does
    not accept that exact kind, or a reliance accepting an undeclared kind
    is refused before Stage 8.  Without descriptor context the check is
    skipped rather than guessed (the standalone CLI already requires a
    descriptor).
    """
    if descriptor is None:
        return []
    declared = external_kinds(descriptor)
    findings: list[Finding] = []
    none_owned = _manifest_is_none_owned(path, data, descriptor, workspace_root)

    def check_assurance(
        subject: str, assurance: dict, *, verifier_free: bool = False
    ) -> None:
        for kind in assurance.get("accepted_evidence_kinds") or []:
            if is_external_evidence_kind(kind) and kind not in declared:
                findings.append(
                    Finding(
                        "10.1",
                        path,
                        f"{subject} accepts external evidence kind {kind!r}, but the project "
                        f"descriptor declares no external_evidence entry for it "
                        f"(declared: {sorted(declared) or 'none'}); declare the tool identity, "
                        "pinned version/hash, command, result format, claims and closure ceiling first",
                    )
                )
            if verifier_free and not is_external_evidence_kind(kind):
                findings.append(
                    Finding(
                        "10.1",
                        path,
                        f"{subject} accepts evidence kind {kind!r}, but a verifier-free cluster "
                        f"(owning_verifier={VERIFIER_FREE_OWNER!r}) may accept only declared "
                        "external-* replay evidence",
                    )
                )
            if (
                verifier_free
                and is_external_evidence_kind(kind)
                and kind not in external_kinds_for_claim(descriptor, VERIFIER_FREE_CLAIM)
            ):
                findings.append(
                    Finding(
                        "10.1",
                        path,
                        f"{subject} accepts external evidence kind {kind!r}, but its descriptor "
                        f"declaration does not permit {VERIFIER_FREE_CLAIM!r}",
                    )
                )
        if verifier_free:
            claims = list(assurance.get("required_claims") or ())
            if VERIFIER_FREE_CLAIM not in claims:
                findings.append(
                    Finding(
                        "10.1",
                        path,
                        f"{subject} lacks required claim {VERIFIER_FREE_CLAIM!r}; a "
                        "verifier-free partial/tested guarantee requires behavioural-parity "
                        "replay evidence",
                    )
                )
            unsupported = sorted({claim for claim in claims if claim != VERIFIER_FREE_CLAIM})
            if unsupported:
                findings.append(
                    Finding(
                        "10.1",
                        path,
                        f"{subject} requires unsupported claim(s) {unsupported} for a "
                        f"verifier-free cluster; only {VERIFIER_FREE_CLAIM!r} is permitted",
                    )
                )

    done = data.get("definition_of_done") or {}
    for entry in done.get("provided_guarantees") or []:
        obligation = entry.get("obligation_id", "(unknown obligation)")
        harness = entry.get("harness")
        if is_external_evidence_kind(harness) and harness not in declared:
            findings.append(
                Finding(
                    "10.1",
                    path,
                    f"provided guarantee {obligation!r} names external evidence harness "
                    f"{harness!r}, but the project descriptor declares no external_evidence entry "
                    f"for it (declared: {sorted(declared) or 'none'})",
                )
            )
        if none_owned and not is_external_evidence_kind(harness):
            findings.append(
                Finding(
                    "10.1",
                    path,
                    f"provided guarantee {obligation!r} uses harness {harness!r}, but a "
                    f"verifier-free cluster (owning_verifier={VERIFIER_FREE_OWNER!r}) requires "
                    "a descriptor-declared external-* replay harness; built-in verifier harnesses "
                    "are refused",
                )
            )
        if none_owned and is_external_evidence_kind(harness) and harness not in (
            external_kinds_for_claim(descriptor, VERIFIER_FREE_CLAIM)
        ):
            findings.append(
                Finding(
                    "10.1",
                    path,
                    f"provided guarantee {obligation!r} uses external harness {harness!r}, but "
                    f"its descriptor declaration does not permit {VERIFIER_FREE_CLAIM!r}",
                )
            )
        assurance = entry.get("required_assurance") or {}
        check_assurance(
            f"provided guarantee {obligation!r}", assurance, verifier_free=none_owned
        )
        if is_external_evidence_kind(harness) and harness not in (
            assurance.get("accepted_evidence_kinds") or ()
        ):
            findings.append(
                Finding(
                    "10.1",
                    path,
                    f"provided guarantee {obligation!r} names external evidence harness "
                    f"{harness!r}, but its required_assurance.accepted_evidence_kinds does not "
                    "accept that exact kind -- the result record could never satisfy it",
                )
            )
    for entry in done.get("required_preconditions_to_establish") or []:
        check_assurance(
            f"required bridge {entry.get('bridge_id', '(unknown bridge)')!r}",
            entry.get("required_assurance") or {},
        )
    for entry in done.get("required_guarantees") or []:
        check_assurance(
            f"required guarantee {entry.get('obligation_id', '(unknown obligation)')!r}",
            entry.get("required_assurance") or {},
            verifier_free=none_owned,
        )
    return findings


def _manifest_is_none_owned(
    path: Path,
    data: dict,
    descriptor: dict,
    workspace_root: Path | None,
) -> bool:
    """Whether the manifest belongs to a descriptor cluster owned by 'none'.

    A manifest has no cluster field of its own; when a workspace closure
    profile maps its work package to a cluster, that profile's cluster is
    resolved through the descriptor policy. Without one, only an unambiguous
    all-none descriptor policy is treated as verifier-free (fail closed,
    never guess a real cluster's policy).
    """
    policy = descriptor.get("verifier_policy") or {}
    work_package = data.get("work_package")
    roots: list[Path] = []
    if workspace_root is not None:
        roots.append(workspace_root)
    roots.append(path.resolve().parent.parent.parent)
    for root in roots:
        closure_dir = root / "specs" / "_closure"
        if not closure_dir.is_dir():
            continue
        for profile_path in sorted(closure_dir.glob("*.json")):
            if profile_path.name.endswith(".degradation.json"):
                continue
            try:
                profile = json.loads(profile_path.read_text())
            except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                continue
            if not isinstance(profile, dict):
                continue
            if work_package not in (profile.get("work_packages") or []):
                continue
            cluster = profile.get("cluster") or profile_path.stem
            return (
                policy_for_cluster(descriptor, cluster).get("owning")
                == VERIFIER_FREE_OWNER
            )
    owners = {policy.get("default"), *(policy.get("clusters") or {}).values()}
    return bool(owners) and owners == {VERIFIER_FREE_OWNER}


def validate_data(
    path: Path,
    data: dict,
    validator: Draft202012Validator,
    workspace_root: Path,
    specs_search_root: Path | None = None,
    allowed_boundary_dirs: list[Path] | None = None,
    descriptor: dict | None = None,
) -> list[Finding]:
    g1a = gate_g1a(path, data, validator)
    if g1a:
        return g1a

    findings: list[Finding] = []
    findings.extend(check_write_set_anchoring(path, data))
    findings.extend(check_write_set_disjointness(path, data))
    findings.extend(check_gate_integrity(path, data, workspace_root))
    findings.extend(check_witness_renderer_integrity(path, data, workspace_root))
    findings.extend(check_trusted_assumptions(
        path, data, specs_search_root, allowed_boundary_dirs, workspace_root
    ))
    findings.extend(check_witness_mitigation_risk_tier(path, data))
    findings.extend(check_assumption_risk_tiers(path, data))
    findings.extend(check_promotion_reference(path, data))
    findings.extend(check_write_set_coverage_of_functions(path, data))
    findings.extend(check_function_crate_identifiers(path, data, descriptor))
    findings.extend(check_toolchain_compatibility(path, data, workspace_root, descriptor))
    findings.extend(check_external_evidence_declarations(path, data, descriptor, workspace_root))
    return findings


def _load_manifest(path: Path) -> dict:
    # Read through the shared path guard (chainlink #83): a missing path
    # or a directory reached pathlib here and escaped as a raw traceback.
    text = read_manifest_text(path, "manifest")
    if path.suffix in (".yaml", ".yml"):
        return yaml.safe_load(text)
    return json.loads(text)


def validate_file(
    path: Path,
    validator: Draft202012Validator,
    workspace_root: Path,
    specs_search_root: Path | None = None,
    allowed_boundary_dirs: list[Path] | None = None,
    descriptor: dict | None = None,
) -> list[Finding]:
    # A bad path argument raises ManifestInputError (chainlink #83)
    # instead of being turned into a Finding: there is no artifact here
    # to have an opinion about yet, and the CLI reports it as
    # `error: ...` with exit 1 rather than as a FAIL/found-n-findings
    # line about a file that was never read.
    try:
        data = _load_manifest(path)
    except (json.JSONDecodeError, yaml.YAMLError) as e:
        return [Finding("G1a", path, f"invalid {path.suffix or 'JSON'}: {e}")]
    return validate_data(path, data, validator, workspace_root, specs_search_root, allowed_boundary_dirs, descriptor)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("manifest", type=Path, help="Path to a work-package manifest .json or .yaml file")
    parser.add_argument("--workspace-root", type=Path, default=Path("."))
    parser.add_argument(
        "--specs-search-root",
        type=Path,
        default=None,
        help="Defaults to --workspace-root if not given -- omitting this never silently "
        "disables assumption-ref resolution when trusted_assumptions is non-empty.",
    )
    parser.add_argument(
        "--descriptor",
        type=Path,
        default=None,
        help="Project descriptor to derive canonical <crate_dir>/specs/_boundaries "
        "directories from -- mutually exclusive with --allowed-boundary-dir.",
    )
    parser.add_argument(
        "--allowed-boundary-dir",
        action="append",
        default=[],
        help="A canonical boundary directory to trust for assumption-ref resolution "
        "(repeatable). Mutually exclusive with --descriptor.",
    )
    args = parser.parse_args(argv)

    # Checked before anything else (chainlink #83): a missing manifest
    # path or a directory must report the argument the user actually got
    # wrong -- `error: manifest not found: <path>`, exit 1 -- instead of
    # a raw FileNotFoundError/IsADirectoryError traceback from pathlib,
    # or an unrelated flag error standing in front of the bad path.
    try:
        ensure_manifest_path(args.manifest, "manifest")
    except ManifestInputError as e:
        print(f"error: {e}", file=sys.stderr)
        if not args.manifest.exists() and not args.manifest.is_dir():
            sys.stderr.write(
                next_action.render_next_action_text(
                    next_action.work_package_manifest_next_action(
                        work_package=args.manifest.stem or None,
                        manifest_path=str(args.manifest),
                    )
                )
            )
        return 1

    if args.descriptor is not None and args.allowed_boundary_dir:
        print("error: --descriptor and --allowed-boundary-dir are mutually exclusive", file=sys.stderr)
        return 2

    if args.descriptor is not None:
        try:
            descriptor = load_project_descriptor(args.descriptor)
        except ProjectDescriptorError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
        except OSError as e:
            # Same defect class as the manifest check above (chainlink
            # #83): a --descriptor naming a missing path or a directory
            # used to escape as a raw traceback; the promotion receipt's
            # standalone CLI already reports this cleanly.
            print(f"error: cannot read project descriptor {args.descriptor}: {e}", file=sys.stderr)
            return 2
        allowed_boundary_dirs = boundary_dirs_for_descriptor(descriptor, args.workspace_root)
    elif args.allowed_boundary_dir:
        descriptor = None
        allowed_boundary_dirs = [Path(d) for d in args.allowed_boundary_dir]
    else:
        # No --allow-any-crate-boundary escape hatch here on purpose: a
        # second review round found the first version's opt-out was the
        # same trust gap behind a flag, reproduced it end to end, and
        # invoked the same call already made for review_checkpoint.py's
        # standalone `approve` (removed outright, not offered with
        # --skip-validation) -- an explicit bypass is still a bypass.
        # --descriptor and --allowed-boundary-dir cover every legitimate
        # standalone use; there is no third option.
        print(
            "error: one of --descriptor or --allowed-boundary-dir (repeatable) is "
            "required -- there is no way to skip canonical-crate restriction from this "
            "CLI, only a way to supply it (external review, medium severity: an earlier "
            "--allow-any-crate-boundary opt-out was found to be the same trust gap behind "
            "an explicit flag, and was removed rather than hardened)",
            file=sys.stderr,
        )
        return 2

    specs_search_root = args.specs_search_root if args.specs_search_root is not None else args.workspace_root

    validator = load_validator()
    try:
        findings = validate_file(args.manifest, validator, args.workspace_root, specs_search_root, allowed_boundary_dirs, descriptor)
    except ManifestInputError as e:
        # The pre-flight above already caught the ordinary shapes; this
        # is the read-time remainder (a path removed or replaced between
        # the two checks, a permission denial), reported identically.
        print(f"error: {e}", file=sys.stderr)
        return 1
    errors = [f for f in findings if f.severity == "error"]
    infos = [f for f in findings if f.severity == "info"]

    if infos:
        print(f"INFO: {len(infos)} non-blocking finding(s)")
        for f in infos:
            print(f"  - {f}")

    if not errors:
        print("OK: work package manifest passes G1a and §10.1 checks")
        return 0

    print(f"FAIL: {len(errors)} finding(s)")
    for f in errors:
        print(f"  - {f}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
