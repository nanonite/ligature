#!/usr/bin/env python3
"""G14: release closure over the TRANSITIVE assurance dependency graph,
with the CG6 well-foundedness discharge.

plan.md §8.5, §4 and §12's G14/G17 rows, chainlink #25. Stage 8C, the
last gate.

plan.md §8.5's own six steps, in order, and where each one lives here:

  1. Load all required-guarantee dependencies      load_manifests / build_provider_index
  2. Compute the TRANSITIVE dependency closure     compute_closure
  3. Detect cycles                                 strongly_connected_components
  4. Evaluate each requirement with satisfies()    check_requirements
  5. Apply trust policy to EVERY assumption
     in the closure                                check_transitive_assumptions
  6. Fail if any required dependency is
     unsupported or below policy                   both of the above

The opening case that motivates all of it: "Direct A->B checking passes
while a C-level assumption sits below policy." Step 5 is therefore NOT
the same thing as running satisfies() on each edge -- each edge's own
trust_policy is checked by step 4, and step 5 additionally holds every
assumption anywhere in the closure against the CLUSTER'S OWN entry
requirements. An assumption three hops down that the cluster's entry
policy would never have allowed fails here even though every individual
edge passed.

CG3 (chainlink #86, derivation made sound in chainlink #93), the one
condition with no artifact behind it that can ALWAYS settle it:
`generic_callees_type_universal_or_creusot_owned`. Which callees are
generic is type information nothing in this pipeline carries, so the
condition is never taken on its declaration alone. It is computed from
the CLUSTER'S OWN closure whenever that closure's artifacts determine it
-- see generic_callees_verification(), which reads the transitive
`required_guarantees` closure AND its declared `depends_on` dependencies
per obligation, and positively classifies every manifest and assurance
ledger IN THAT SCOPE (chainlink #213: a sibling cluster's verifier in the
same workspace never enters the verdict). Complete Creusot or Verus
deductive evidence establishes the type-universal disjunct; Kani's
bounded evidence does not. The manifests must likewise positively
classify every guarantee in scope as Creusot or Verus
(chainlink #172/#93) -- and when they do not (a bounded or unknown result
or harness in scope, an unrecorded obligation, a
declared dependency that resolves to no manifest), it is a declared
capability gap: an error the gate refuses to pass silently, excused only
by a degradation record that names the condition and carries a tracking
issue, which reports the cluster as degraded under that ceiling rather
than closed. A tracking record the artifacts have outgrown is rejected as
stale, the same two-direction discipline G17 applies to profile and
record where no closure evidence is visible.

The closure's call-site conditions follow the same per-cluster boundary
(chainlink #213). C_static is observed per crate, so the gate first
selects the reports for the crates this cluster's closure owns, then
attributes each unresolved call site inside them to the work package
whose manifest `functions[]` path names its caller role. Two independent
clusters can share a crate, and their one report is not one observation:
a sibling package's unresolved sites are excluded by attribution rather
than by crate. A caller claimed on both sides of that boundary is
ambiguous, and one no manifest declares is unattributable whenever a
sibling package exists in the same crate; both withhold the observation
and name the reason instead of silently dropping or counting the site.

For cycles (CG6): mutual satisfaction is not soundness. An O-SCC closes
only with all of -- every body meets its provided contracts, every bridge
requirement passes, every assumption satisfies policy, AND an explicit
well-foundedness discharge naming that exact SCC (step index, decreasing
measure, or temporal stratification). The discharge is prose this gate
cannot check the correctness of; what it checks is that one exists, that
it covers the SCC actually computed, and that it was reviewed. A
discharge naming an SCC that does not exist is rejected as stale rather
than ignored.

Outcome, per cluster and never globally (plan.md §4: "Never a global
pipeline guarantee"):

  closes    every check passes; the profile's closure_kind is reported
            with it, because two clusters with identical condition bits
            carry different guarantees.
  degraded  a declared degradation record whose OWN acceptance is
            provenanced and ruled on (chainlink #97) covers exactly the
            closure conditions that failed; the cluster does NOT close,
            it is released under a named ceiling with a tracking issue.
            Exit 0 -- "a declared state, not a failure" (plan.md §4) --
            and the wording never says closed.
  blocked   anything else. Note what a degradation record can never
            excuse: its failed_conditions vocabulary is the closure
            CONDITION keys only, so an unsatisfied requirement, an
            unsupported dependency, a missing achieved record, a failed
            bridge, or a mis-declared condition bit keeps blocking with
            a record present. Those are absences of evidence, not
            ceilings a human can accept.

And, chainlink #97, a record that cannot prove its OWN acceptance
excuses nothing either, so the cluster stays blocked rather than being
released under a "degradation" nobody authorized: the record's `review`
block must match an entry the sanctioned approve path appended to this
workspace's ci/results/review_log.jsonl, and a `ratified` human ruling
must cover the record's EXACT current bytes in
ci/results/human_rulings.jsonl (both shared with `accept-promotion` via
degradation_review.py, so ratify-then-edit-one-byte stops covering the
record exactly as it already does for a promotion's artifact set). The
word "accepted" in the degraded summary is load-bearing: a hand-written
review block is indistinguishable on disk from an approved one, so
before this check nothing in this pipeline could tell the two apart.

And, chainlink #100, this gate reads records ONLY through
validate_closure.load_degradation_records() -- chainlink #99's one
validated discovery-and-validation path -- never through the raw
artifact index it scans closure profiles from. The two halves of that
result are both load-bearing here, and neither is a convenience:

  * `valid` is the ONLY source of a record this gate may act on. Before
    #100 the gate took whatever `load_cluster_artifacts_with_invalid()`
    returned in a cluster's "degradation" slot -- per-file validation
    alone, with none of the cross-artifact G17 pass -- so a record
    validate-closure REFUSED was still accepted here: one naming a stale
    excuse beside its own profile downgraded findings and printed
    `released under an accepted degradation record` at exit 0 while
    `validate-closure` failed the same workspace at exit 1, and a record
    mislocated out of specs/_closure/ was not merely refused but never
    looked at, on a workspace whose only record was in the wrong place.
  * `invalid` is what this gate reports, one error per refused record,
    so the two commands' exit status agrees on every one of these
    conditions instead of disagreeing by accident of parsing.

Exactly one refusal is NOT reported, and it is the documented CG3
exception (chainlink #86) rather than an omission: a
generic_callees_type_universal_or_creusot_owned record beside a `true`
declaration is the tracking record plan.md §3 demands of a capability
gap, so the loader keeps it valid and only THIS gate can call it stale,
from closure evidence no profile/record comparison can see. That is the
one condition on which gate-g14 may refuse where validate-closure
accepts; the reverse never happens.

`satisfies(required_profile, achieved_record, context)`'s third parameter
is defined here (chainlink #23 left it accepted-but-unused, naming #25 as
the issue that would define it): see closure_context(). It carries the
cluster-level facts a verifier-ceiling policy would need -- which cluster,
which declared kind, which work package required this of which other, and
how deep in the closure the edge sits. satisfies() still ignores it; what
matters is that callers now pass one well-defined shape, and every
finding this gate emits can name the closure path an edge failed on.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

sys.path.insert(0, str(Path(__file__).resolve().parent))
import resources  # noqa: E402
import assumption_registry  # noqa: E402
import input_domain_spec  # noqa: E402
import next_action  # noqa: E402
import scope_analysis  # noqa: E402
import scope_reduction  # noqa: E402
from bridge_harness import (
    EVIDENCE_KIND_BY_VERIFIER,  # noqa: E402
    verifier_for_manifest_harness,  # noqa: E402
)
from degradation_targets import (  # noqa: E402
    CG3_CONDITION,
    TargetIndex,
    discover_boundary_identity_collisions,
    discover_target_index,
    resolve_affected_edges,
)
from external_evidence import declaration_for, is_external_evidence_kind  # noqa: E402
from gate_r1_g16 import RISK_TIER_ORDER, callsite_at_or_above_medium  # noqa: E402
from project_descriptor import boundary_dir_for, bridge_dir_for  # noqa: E402
from review_checkpoint import review_log_path  # noqa: E402
from satisfies import satisfies  # noqa: E402
from schema_utils import make_validator  # noqa: E402
from validate_boundary_contracts import load_boundaries_by_id  # noqa: E402
from validate_bridge import find_bridge_files  # noqa: E402
from validate_bridge import load_validator as load_bridge_validator  # noqa: E402
from validate_bridge import validate_data as validate_bridge_data  # noqa: E402
from validate_callsites import callsite_report_dir_for  # noqa: E402
from validate_callsites import load_reports as load_callsite_reports  # noqa: E402
from validate_callsites import (
    validate_workspace as validate_callsite_reports,  # noqa: E402
)
from validate_closure import (
    CONDITION_KEYS,  # noqa: E402
    DegradationRecords,  # noqa: E402
    closure_dir_for,  # noqa: E402
    is_degradation_path,  # noqa: E402
    load_cluster_artifacts_with_invalid,  # noqa: E402
    load_degradation_records,  # noqa: E402
)
from validate_work_package import (
    load_validator as load_work_package_validator,  # noqa: E402
)
from verifier_policy import (  # noqa: E402
    VERIFIER_FREE_CLAIM,
    VERIFIER_FREE_OWNER,
)

DOCS = resources.resource_path("docs")
ASSURANCE_REPORT_SCHEMA_PATH = DOCS / "assurance-report-schema.json"

MANIFEST_DIR = ("ci", "manifest")

DEDUCTIVE_EVIDENCE_KINDS = {"creusot-deductive-check", "verus-deductive-check"}
BOUNDED_EVIDENCE_KINDS = {"kani-bounded-model-check"}
VERIFIER_BY_EVIDENCE_KIND = {
    "creusot-deductive-check": "creusot",
    "verus-deductive-check": "verus",
    "kani-bounded-model-check": "kani",
}


def assurance_record_command(work_package: str, guarantee: dict) -> str:
    obligation = guarantee["obligation_id"]
    harness = guarantee["harness"]
    verifier = verifier_for_manifest_harness(harness)
    if verifier == "kani":
        return (
            f"ligature record-assurance {work_package} --kani-crate <package-directory> "
            f"--kani-harness {obligation}={harness}"
        )
    if verifier == "verus":
        command = (
            f"ligature record-assurance {work_package} --verus-json <output.json> "
            f"--verus-function {obligation}=<func-details-key>"
        )
        requirement = guarantee.get("required_assurance") or {}
        if (requirement.get("minimum_scope") or {}).get("input_domain") is not None:
            command += (
                f" --verus-input-domain '{obligation}=<domain>' "
                "--verus-input-domain-declared-by <identity>"
            )
        return command
    if is_external_evidence_kind(harness):
        return (
            f"ligature record-assurance {work_package} "
            f"--external-result {obligation}=<result.json>"
        )
    return f"ligature record-assurance {work_package} --proof {obligation}=<path>"

GENERIC_CALLEES_CONDITION = "generic_callees_type_universal_or_creusot_owned"

PER_CLUSTER_NOTE = (
    "closure is a per-cluster property with a kind; this gate never asserts a pipeline-wide "
    "guarantee (plan.md §4)"
)

EXIT_OK = 0
EXIT_BLOCKED = 1
EXIT_INPUT_ERROR = 2


UNSUPPORTED_DEPENDENCY_MARK = "an unsupported dependency (plan.md §8.5 step 6)"


@dataclass
class Finding:
    gate: str
    subject: str
    reason: str
    severity: str = "error"  # "error" | "degraded" | "info"
    condition: str | None = None

    def __str__(self) -> str:
        tag = f" [{self.condition}]" if self.condition else ""
        return f"[{self.gate}/{self.severity}]{tag} {self.subject}: {self.reason}"


@dataclass
class Closure:
    """The transitive result: which work packages were reached, which
    requirement edges were evaluated, and the obligation-level graph the
    SCC detection runs over."""
    work_packages: list[str] = field(default_factory=list)
    obligation_edges: dict[str, set[str]] = field(default_factory=dict)
    requirement_edges: list[tuple[str, str, dict, int]] = field(default_factory=list)
    unsupported: list[tuple[str, str]] = field(default_factory=list)
    depth_by_obligation: dict[str, int] = field(default_factory=dict)


def work_package_manifest_dir_for(workspace: Path) -> Path:
    """ci/manifest/<work_package>.json -- the layout the work-package
    manifest fixture and plan.md §10.1's own `protected_write_set`
    (`ci/manifest/**`) already use. Not crate-scoped: a work package is
    an orchestration unit, and §10's own unit is one issue / one owner /
    one worktree / one PR, not one crate."""
    return (workspace.joinpath(*MANIFEST_DIR)).resolve()


def load_assurance_report_validator():
    return make_validator(json.loads(ASSURANCE_REPORT_SCHEMA_PATH.read_text()))


def looks_like_work_package_manifest(data: object) -> bool:
    """Discriminator between a work-package manifest and the other,
    unrelated files that share ci/manifest/ -- in particular the ownership
    manifest `ligature init` installs at ci/manifest/installation.json
    (chainlink #66), whose top-level keys are manifest_schema_version,
    adjudicator, files, gate_hashes and installed_product_version.

    A work-package manifest always carries at least one of these
    top-level keys; the ownership manifest carries none. Discriminating
    on shape rather than on the reserved filename means a future second
    reserved file in the same directory cannot be misread either -- and
    because `definition_of_done` is checked as well as `work_package`, a
    genuinely malformed manifest that has lost the `schema` key (the one
    installation.json also lacks) is still validated, not silently
    skipped."""
    return isinstance(data, dict) and ("work_package" in data or "definition_of_done" in data)


def load_manifests(workspace: Path) -> tuple[dict[str, dict], list[Finding]]:
    """Every schema-valid work-package manifest in ci/manifest.

    Schema validity only: the full §10.1 rule set (gate-integrity
    hashing, write-set anchoring, assumption resolution) is
    `validate-work-package`'s job and needs inputs this gate has no
    business re-deriving. A manifest that fails G1a is skipped WITH a
    finding, never silently -- a closure computed over a manifest this
    gate could not read is a closure over a graph nobody has seen."""
    findings: list[Finding] = []
    manifests: dict[str, dict] = {}
    directory = work_package_manifest_dir_for(workspace)
    if not directory.is_dir():
        return manifests, findings

    validator = load_work_package_validator()
    for path in sorted(p for p in directory.iterdir() if p.is_file() and p.suffix == ".json"):
        try:
            data = json.loads(path.read_text())
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            findings.append(Finding("G14", str(path), f"manifest is not readable JSON: {e}"))
            continue
        if not looks_like_work_package_manifest(data):
            continue
        errors = list(validator.iter_errors(data))
        if errors:
            findings.append(
                Finding(
                    "G14", str(path),
                    f"manifest is not schema-valid ({errors[0].message}) -- run "
                    "`pipeline.py validate-work-package` on it; it takes no part in any closure "
                    "until it passes",
                )
            )
            continue
        work_package = data["work_package"]
        if work_package != path.stem:
            findings.append(
                Finding(
                    "G14", str(path),
                    f"manifest declares work_package {work_package!r} but its filename says "
                    f"{path.stem!r} -- the id a closure profile names must identify one file",
                )
            )
            continue
        if work_package in manifests:
            findings.append(Finding("G14", work_package, "duplicate work-package manifest id"))
            continue
        manifests[work_package] = data
    return manifests, findings


def build_provider_index(manifests: dict[str, dict]) -> tuple[dict[str, str], list[Finding]]:
    """obligation_id -> the work package that provides it.

    Two work packages providing the same obligation is a hard error, not
    a first-wins pick: which body actually meets the contract would then
    depend on directory iteration order, and the closure would be over a
    graph that isn't the one on disk."""
    providers: dict[str, str] = {}
    findings: list[Finding] = []
    for work_package in sorted(manifests):
        for entry in manifests[work_package]["definition_of_done"]["provided_guarantees"]:
            obligation = entry["obligation_id"]
            if obligation in providers:
                findings.append(
                    Finding(
                        "G14", obligation,
                        f"provided by more than one work package ({providers[obligation]} and "
                        f"{work_package}) -- an ambiguous provider makes the closure graph "
                        "depend on file order",
                    )
                )
                continue
            providers[obligation] = work_package
    return providers, findings


def compute_closure(
    seed_work_packages: list[str], manifests: dict[str, dict], providers: dict[str, str]
) -> Closure:
    """plan.md §8.5 steps 1-2. Breadth-first from the cluster's own work
    packages along required_guarantees, following each required
    obligation to the work package that provides it -- INCLUDING work
    packages outside the declared cluster, which is the entire point of
    a transitive closure: a dependency's dependency's assumption is
    still this cluster's problem."""
    closure = Closure()
    seen: set[str] = set()
    frontier: list[tuple[str, int]] = [(wp, 0) for wp in seed_work_packages if wp in manifests]

    while frontier:
        work_package, depth = frontier.pop(0)
        if work_package in seen:
            continue
        seen.add(work_package)
        closure.work_packages.append(work_package)
        done = manifests[work_package]["definition_of_done"]
        provided = [entry["obligation_id"] for entry in done["provided_guarantees"]]
        for entry in done["required_guarantees"]:
            required = entry["obligation_id"]
            closure.requirement_edges.append((work_package, required, entry["required_assurance"], depth))
            for own in provided:
                closure.obligation_edges.setdefault(own, set()).add(required)
            closure.depth_by_obligation[required] = min(
                closure.depth_by_obligation.get(required, depth + 1), depth + 1
            )
            provider = providers.get(required)
            if provider is None:
                closure.unsupported.append((work_package, required))
                continue
            if provider not in seen:
                frontier.append((provider, depth + 1))
    return closure


def strongly_connected_components(edges: dict[str, set[str]]) -> list[list[str]]:
    """Tarjan, iterative (a deep obligation chain must not blow the Python
    stack in a release gate). Returns every component; callers decide
    what counts as a cycle -- a single-node component IS one when the
    node depends on itself."""
    index_of: dict[str, int] = {}
    low: dict[str, int] = {}
    on_stack: dict[str, bool] = {}
    stack: list[str] = []
    result: list[list[str]] = []
    counter = 0

    nodes = sorted(set(edges) | {t for targets in edges.values() for t in targets})
    for root in nodes:
        if root in index_of:
            continue
        work: list[tuple[str, list[str]]] = [(root, sorted(edges.get(root, ())))]
        index_of[root] = low[root] = counter
        counter += 1
        stack.append(root)
        on_stack[root] = True
        while work:
            node, successors = work[-1]
            if successors:
                child = successors.pop(0)
                if child not in index_of:
                    index_of[child] = low[child] = counter
                    counter += 1
                    stack.append(child)
                    on_stack[child] = True
                    work.append((child, sorted(edges.get(child, ()))))
                elif on_stack.get(child):
                    low[node] = min(low[node], index_of[child])
                continue
            work.pop()
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[node])
            if low[node] == index_of[node]:
                component: list[str] = []
                while True:
                    member = stack.pop()
                    on_stack[member] = False
                    component.append(member)
                    if member == node:
                        break
                result.append(sorted(component))
    return result


def cycles(closure: Closure) -> list[list[str]]:
    """The non-trivial strongly-connected components: size > 1, or a
    single obligation that depends on itself. Anything else is an
    ordinary DAG node and needs no discharge."""
    found: list[list[str]] = []
    for component in strongly_connected_components(closure.obligation_edges):
        if len(component) > 1:
            found.append(component)
        elif component and component[0] in closure.obligation_edges.get(component[0], set()):
            found.append(component)
    return sorted(found)


def closure_context(
    cluster: str,
    profile: dict,
    requiring_work_package: str,
    providing_work_package: str | None,
    obligation_id: str,
    depth: int,
) -> dict:
    """The `context` argument of satisfies(required_profile,
    achieved_record, context) -- defined here, as chainlink #23's own
    docstring said it would be by #25.

    What belongs in it is what a CLUSTER-level policy would need and a
    single edge cannot know: which cluster this edge is being evaluated
    for, the closure kind that cluster claims (a Kani result inside a
    cluster claiming `deductive` is a cluster-level contradiction, not an
    edge-level one -- CG1/CG3), who required this of whom, and how far
    down the closure the edge sits (plan.md §8.5's motivating case is a
    depth-2 assumption, invisible to any depth-1 check).

    satisfies() still ignores it by design: a required_profile is
    authored governance, and silently strengthening or weakening it from
    ambient cluster facts would move a risk decision out of the reviewed
    artifact that owns it. The context exists so that policy can be
    applied HERE, in the gate, with the edge's own provenance attached to
    every finding."""
    return {
        "cluster": cluster,
        "declared_closure_kind": profile["closure_kind"],
        "declared_owning_verifier": profile["conditions"]["owning_verifier"],
        "requiring_work_package": requiring_work_package,
        "providing_work_package": providing_work_package,
        "obligation_id": obligation_id,
        "closure_depth": depth,
    }


def load_assurance_reports(
    workspace: Path, closure: Closure, manifests: dict[str, dict]
) -> tuple[dict[str, dict], list[Finding]]:
    """The achieved side, one report per work package handed in (the
    closure, plus every work package the cluster declares as a
    `depends_on` dependency -- chainlink #93), at the path that work
    package's own manifest declares (report.emit).
    Missing, unreadable, schema-invalid, or belonging to a different work
    package are all hard errors: an obligation with no achieved record is
    not "not yet checked", it is a requirement with nothing behind it."""
    findings: list[Finding] = []
    reports: dict[str, dict] = {}
    validator = load_assurance_report_validator()

    for work_package in closure.work_packages:
        manifest = manifests[work_package]
        emit = manifest["report"]["emit"]
        path = (workspace / emit).resolve()
        if not path.is_file():
            guarantees = manifest["definition_of_done"]["provided_guarantees"]
            if guarantees:
                remediation = assurance_record_command(work_package, guarantees[0])
            elif manifest["definition_of_done"]["required_preconditions_to_establish"]:
                remediation = f"ligature record-assurance {work_package} --bridges-only"
            else:
                remediation = f"ligature record-assurance {work_package} <verifier evidence>"
            findings.append(
                Finding(
                    "G14", work_package,
                    f"no assurance report at its manifest's own report.emit path ({emit}) -- "
                    "nothing achieved has been recorded for this work package; record one from "
                    f"the verifier's own result with `{remediation}` (docs/cli-contract.md §1)",
                )
            )
            continue
        try:
            data = json.loads(path.read_text())
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            findings.append(Finding("G14", work_package, f"assurance report {emit} is not readable JSON: {e}"))
            continue
        errors = list(validator.iter_errors(data))
        if errors:
            findings.append(
                Finding("G14", work_package, f"assurance report {emit} is not schema-valid: {errors[0].message}")
            )
            continue
        if data["work_package"] != work_package:
            findings.append(
                Finding(
                    "G14", work_package,
                    f"assurance report {emit} declares work_package {data['work_package']!r} -- "
                    "a report from another work package cannot satisfy this one's obligations",
                )
            )
            continue
        reports[work_package] = data
    return reports, findings


def _obligation_record(report: dict | None, obligation_id: str) -> dict | None:
    if report is None:
        return None
    for entry in report["obligation_records"]:
        if entry["obligation_id"] == obligation_id:
            return entry["record"]
    return None


def _bridge_record(report: dict | None, bridge_id: str) -> dict | None:
    if report is None:
        return None
    for entry in report["bridge_records"]:
        if entry["bridge_id"] == bridge_id:
            return entry["record"]
    return None


def _report_record_entry(report: dict | None, key: str, identifier: str) -> dict | None:
    if report is None:
        return None
    collection = "obligation_records" if key == "obligation_id" else "bridge_records"
    return next((item for item in report[collection] if item.get(key) == identifier), None)


def _record_consumption(
    work_package: str,
    key: str,
    identifier: str,
    report_path: str,
    entry: dict,
    used_by: list[dict] | None = None,
) -> dict:
    record = entry.get("record") if isinstance(entry, dict) else None
    evidence = record.get("evidence") if isinstance(record, dict) else None
    evidence = evidence if isinstance(evidence, dict) else {}
    evidence_scope = evidence.get("scope")
    evidence_scope = evidence_scope if isinstance(evidence_scope, dict) else {}
    targets = evidence_scope.get("proof_targets")
    if isinstance(targets, str):
        proof_refs = [target for target in targets.split(",") if target]
    elif isinstance(targets, list):
        proof_refs = [target for target in targets if isinstance(target, str)]
    else:
        proof_refs = []
    return {
        "work_package": work_package,
        key: identifier,
        "report_path": report_path,
        "evidence": {
            "kind": evidence.get("kind"),
            "verifier": evidence.get("verifier"),
            "harness": evidence.get("harness"),
            "scope": evidence_scope,
        },
        "proof_artifact_references": proof_refs,
        "used_by": list(used_by or []),
        "record": record if isinstance(record, dict) else {},
    }


def check_input_domain_bindings(
    workspace: Path, manifests: dict[str, dict]
) -> list[Finding]:
    """Re-derive every generated Verus input-domain spec (#249).

    An input-domain predicate is a reviewed human declaration; the value
    this gate adds is that the manifest's bound source file really is the
    deterministic projection of that declaration. The check mirrors the
    Kani harness hash rule: regenerate from the manifest, then require the
    file on disk to be byte-identical, so a hand edit or a stale predicate
    blocks closure instead of passing as an unexamined generated file."""

    findings: list[Finding] = []
    for work_package in sorted(manifests):
        manifest = manifests[work_package]
        for problem in input_domain_spec.manifest_binding_errors(
            workspace, work_package, manifest
        ):
            findings.append(Finding("G14", work_package, problem))
    return findings


def check_provided_guarantees(
    cluster: str, profile: dict, closure: Closure, manifests: dict[str, dict], reports: dict[str, dict]
) -> list[Finding]:
    """"Every body meets its provided contracts" (plan.md §8.5's cycle
    clause, but required of every node, cyclic or not): a work package's
    own provided_guarantees carry their own required_assurance, and the
    record it emitted for each has to satisfy it."""
    findings: list[Finding] = []
    for work_package in closure.work_packages:
        report = reports.get(work_package)
        for entry in manifests[work_package]["definition_of_done"]["provided_guarantees"]:
            obligation = entry["obligation_id"]
            record = _obligation_record(report, obligation)
            if record is None:
                findings.append(
                    Finding(
                        "G14", obligation,
                        f"{work_package} provides this obligation but recorded no achieved "
                        f"assurance for it -- record one from this work package's verifier result "
                        f"with `{assurance_record_command(work_package, entry)}`",
                    )
                )
                continue
            context = closure_context(cluster, profile, work_package, work_package, obligation, 0)
            result = satisfies(entry["required_assurance"], record, context)
            if not result:
                findings.append(
                    Finding(
                        "G14", obligation,
                        f"{work_package}'s own provided guarantee is not met by what it achieved: "
                        + "; ".join(result.reasons),
                    )
                )
    return findings


def check_requirements(
    cluster: str,
    profile: dict,
    closure: Closure,
    providers: dict[str, str],
    reports: dict[str, dict],
    manifests: dict[str, dict] | None = None,
) -> list[Finding]:
    """plan.md §8.5 steps 4 and 6, over every edge in the TRANSITIVE
    closure rather than the cluster's direct edges only."""
    findings: list[Finding] = []

    for work_package, obligation in closure.unsupported:
        findings.append(
            Finding(
                "G14", obligation,
                f"required by {work_package} but provided by no work package in this workspace -- "
                + UNSUPPORTED_DEPENDENCY_MARK,
            )
        )

    for work_package, obligation, required_assurance, depth in closure.requirement_edges:
        provider = providers.get(obligation)
        if provider is None:
            continue  # already reported as unsupported
        record = _obligation_record(reports.get(provider), obligation)
        if record is None:
            provider_guarantee = None
            if manifests is not None and provider in manifests:
                provider_guarantee = next(
                    item
                    for item in manifests[provider]["definition_of_done"]["provided_guarantees"]
                    if item["obligation_id"] == obligation
                )
            remediation = (
                assurance_record_command(provider, provider_guarantee)
                if provider_guarantee is not None
                else f"ligature record-assurance {provider} --proof {obligation}=<path>"
            )
            findings.append(
                Finding(
                    "G14", obligation,
                    f"required by {work_package} at closure depth {depth}, provided by {provider}, "
                    "which recorded no achieved assurance for it -- the providing work package "
                    f"records its own evidence with `{remediation}`",
                )
            )
            continue
        context = closure_context(cluster, profile, work_package, provider, obligation, depth)
        result = satisfies(required_assurance, record, context)
        if not result:
            findings.append(
                Finding(
                    "G14", obligation,
                    f"{work_package} -> {obligation} (provided by {provider}, closure depth "
                    f"{depth}) does not satisfy the requirement: " + "; ".join(result.reasons),
                )
            )
    return findings


def check_record_certificates(
    workspace: Path,
    closure: Closure,
    reports: dict[str, dict],
    manifests: dict[str, dict] | None = None,
    *,
    revalidate_kani: bool = True,
    descriptor: dict | None = None,
) -> list[Finding]:
    """chainlink #92: every obligation record's proof certificate is
    RE-OPENED here, the same way record-assurance checked it before
    recording it -- so "VERIFIED from artifact data" can never mean "a
    JSON file says so".

    `record-assurance` derives each record from the verifier's own
    why3find certificate: it resolves the declared path, requires it to
    sit under a directory named for the obligation's concept, and reads
    the certificate itself (a non-empty `proofs` section, every subgoal
    proved, nothing stale). But nothing on the READ side ever re-opened
    it: the gate took the record's own `evidence.scope.proof_targets` at
    face value, so any schema-valid edit -- a path that does not exist,
    a certificate with `"proofs": {}` -- still closed the cluster while
    write-set-check called the edit clean. A record is a claim ABOUT a
    certificate; only re-checking the certificate turns the claim back
    into evidence.

    Verus results also bind the current Rust source snapshot covered by
    the manifest's allowed write set. A source edit after the recorded
    result makes the report stale even when the Verus JSON itself has not
    changed.

    So each obligation record in the closure's reports must name at
    least one certificate (`record-assurance` never writes one without
    `proof_targets` -- an absent field is a record nothing can re-open,
    which fails closed rather than being skipped), and each named
    certificate has to survive record-assurance's own reader again:
    containment, existence, the concept anchor, and a real why3find
    certificate that establishes the obligation. Bridge records are
    deliberately out of scope: they carry no `proof_targets` -- their
    evidence is the generated harness check, which `gate_g9` already
    cross-checks against the harness it recompiles to (gate_g9's own
    recorded-check comparison, not this gate's).

    The findings carry no `condition` tag: a degradation record's
    `failed_conditions` vocabulary is closure CONDITION keys only, so a
    record whose certificate cannot be re-checked keeps blocking with a
    degradation record present -- an absence of evidence, never a
    ceiling (see this module's docstring)."""
    # Local import: record_assurance imports this module at load time
    # (for the report validator), so the dependency has to be resolved
    # after both modules are initialized -- the same direction
    # record_assurance uses for gate_g9's bridge half.
    from record_assurance import (  # noqa: E402
        EXTERNAL_RESULT_PREFIX,
        RecordAssuranceError,
        external_result_path_for,
        parse_external_target,
        read_external_result,
        read_proof_target,
        rust_source_snapshot,
    )

    if manifests is None:
        manifests, _manifest_findings = load_manifests(workspace)

    findings: list[Finding] = []
    for work_package in closure.work_packages:
        report = reports.get(work_package)
        if report is None:
            continue
        for entry in report["obligation_records"]:
            obligation = entry["obligation_id"]
            record_ref = f"{work_package}:{obligation}"
            record = entry["record"]
            evidence = record.get("evidence") if isinstance(record, dict) else None
            scope = evidence.get("scope") if isinstance(evidence, dict) else None
            targets = scope.get("proof_targets") if isinstance(scope, dict) else None
            harness = evidence.get("harness") if isinstance(evidence, dict) else None
            verifier = verifier_for_manifest_harness(harness) if isinstance(harness, str) else None
            verus_hash = scope.get("verus_output_sha256") if isinstance(scope, dict) else None
            verus_version = scope.get("verus_version") if isinstance(scope, dict) else None
            verifier_version = (
                scope.get("verifier_version") if isinstance(scope, dict) else None
            )
            verus_source_hash = scope.get("verus_source_sha256") if isinstance(scope, dict) else None
            verus_binary_hash = (
                scope.get("verus_binary_sha256") if isinstance(scope, dict) else None
            )
            kani_source_hash = scope.get("kani_source_sha256") if isinstance(scope, dict) else None
            kani_harness_hash = scope.get("kani_harness_sha256") if isinstance(scope, dict) else None
            kani_version = scope.get("kani_version") if isinstance(scope, dict) else None
            kani_result_summary = (
                scope.get("kani_result_summary") if isinstance(scope, dict) else None
            )
            external_result_hash = (
                scope.get("external_result_sha256") if isinstance(scope, dict) else None
            )
            external_tool = scope.get("external_tool") if isinstance(scope, dict) else None
            external_tool_version = (
                scope.get("external_tool_version") if isinstance(scope, dict) else None
            )
            external_tool_sha256 = (
                scope.get("external_tool_sha256") if isinstance(scope, dict) else None
            )
            external_source_hash = (
                scope.get("external_source_sha256") if isinstance(scope, dict) else None
            )
            external_claim = (
                scope.get("external_claim") if isinstance(scope, dict) else None
            )
            external_ceiling = (
                scope.get("closure_ceiling") if isinstance(scope, dict) else None
            )
            if is_external_evidence_kind(harness):
                declaration = declaration_for(descriptor, harness)
                missing = [
                    key
                    for key, value in (
                        ("external_result_sha256", external_result_hash),
                        ("external_tool", external_tool),
                        ("external_tool_version", external_tool_version),
                        ("external_tool_sha256", external_tool_sha256),
                        ("external_source_sha256", external_source_hash),
                        ("external_claim", external_claim),
                        ("closure_ceiling", external_ceiling),
                    )
                    if not isinstance(value, str) or not value
                ]
                if declaration is None:
                    findings.append(
                        Finding(
                            "G14", record_ref,
                            f"the recorded achievement names external evidence kind {harness!r}, "
                            "but the project descriptor declares no external_evidence entry for "
                            "it -- the tool identity, pinned version/hash and closure ceiling "
                            "that bound this result are gone; restore the declaration or "
                            "re-record with the tool the descriptor now declares",
                        )
                    )
                    continue
                if missing:
                    findings.append(
                        Finding(
                            "G14", record_ref,
                            "the recorded external achievement has no complete binding in "
                            f"evidence.scope (missing: {missing}); G14 cannot re-read the result "
                            "and re-bind it to the declared tool, source bytes and closure ceiling "
                            f"-- re-record with `ligature record-assurance {work_package} "
                            f"--external-result {obligation}=<result.json>`",
                        )
                    )
                    continue
                if not isinstance(targets, str) or not targets.strip():
                    findings.append(
                        Finding(
                            "G14", record_ref,
                            "the recorded external achievement names no external result "
                            "(evidence.scope.proof_targets is absent or empty) -- there is "
                            "nothing for G14 to re-read or re-bind; re-record with "
                            f"`ligature record-assurance {work_package} --external-result "
                            f"{obligation}=<result.json>`",
                        )
                    )
                    continue
                for target in targets.split(","):
                    target = target.strip()
                    if not target.startswith(EXTERNAL_RESULT_PREFIX):
                        findings.append(
                            Finding(
                                "G14", record_ref,
                                f"the recorded external achievement names {target!r}, which is "
                                f"not an {EXTERNAL_RESULT_PREFIX}<path> target -- re-record with "
                                f"`ligature record-assurance {work_package} --external-result "
                                f"{obligation}=<result.json>`",
                            )
                        )
                        continue
                    try:
                        source_manifest = manifests.get(work_package)
                        if source_manifest is None:
                            raise RecordAssuranceError(
                                f"no valid work-package manifest is available to re-check "
                                f"external source freshness for {work_package}"
                            )
                        read_external_result(
                            external_result_path_for(
                                workspace, parse_external_target(target)
                            ),
                            workspace,
                            obligation,
                            declaration,
                            rust_source_snapshot(workspace, source_manifest),
                            expected_result_hash=external_result_hash,
                            expected_claim_kind=external_claim,
                            expected_closure_ceiling=external_ceiling,
                        )
                    except RecordAssuranceError as e:
                        findings.append(
                            Finding(
                                "G14", record_ref,
                                f"the recorded external achievement names result {target!r}, "
                                f"which does not re-establish {obligation} when re-read: {e}. "
                                "record-assurance re-reads the result, re-hashes it, and re-binds "
                                "it to the declared tool identity, pinned tool hash and current "
                                "Rust source snapshot; G14 applies the same reader and fails "
                                "closed when the tool declaration, result bytes or source bytes "
                                "changed (chainlink #171). Re-record with "
                                f"`ligature record-assurance {work_package} --external-result "
                                f"{obligation}=<result.json>`",
                            )
                        )
                continue
            if verifier == "verus" and (not isinstance(verus_hash, str) or not verus_hash):
                findings.append(
                    Finding(
                        "G14", record_ref,
                        "the recorded Verus achievement has no `verus_output_sha256` in "
                        "evidence.scope, so G14 cannot confirm it is re-reading the same official "
                        "Verus JSON that record-assurance checked; re-record from "
                        f"`verus --output-json` with `ligature record-assurance {work_package}`",
                    )
                )
                continue
            if verifier == "verus" and (
                not isinstance(verus_source_hash, str) or not verus_source_hash
            ):
                findings.append(
                    Finding(
                        "G14", record_ref,
                        "the recorded Verus achievement has no `verus_source_sha256` in "
                        "evidence.scope, so G14 cannot confirm the result still matches the "
                        "manifest's Rust source files; re-run Verus and record assurance again",
                    )
                )
                continue
            if verifier == "kani" and any(
                not isinstance(value, str) or not value
                for value in (
                    kani_source_hash,
                    kani_harness_hash,
                    kani_version,
                )
            ):
                findings.append(
                    Finding(
                        "G14", record_ref,
                        "the recorded Kani achievement has no complete source, harness, and "
                        "tool-version hashes in evidence.scope; G14 cannot rerun the exact "
                        "manifest harness against the source that was recorded",
                    )
                )
                continue
            if not isinstance(targets, str) or not targets.strip():
                if verifier == "verus":
                    remediation = (
                        f"Re-record it from Verus JSON with `ligature record-assurance "
                        f"{work_package} --verus-json <output.json> --verus-function "
                        f"{obligation}=<func-details-key>`"
                    )
                elif verifier == "kani":
                    remediation = (
                        f"Re-record Kani evidence with `ligature record-assurance {work_package} "
                        f"--kani-crate <package-directory> --kani-harness {obligation}={harness}`"
                    )
                else:
                    remediation = (
                        f"Re-record it from verifier evidence with `ligature record-assurance "
                        f"{work_package} --proof {obligation}=<path>`"
                    )
                findings.append(
                    Finding(
                        "G14", record_ref,
                        "the recorded achievement names no proof evidence "
                        "(evidence.scope.proof_targets is absent or empty) -- record-assurance "
                        "always writes it, so this record points at nothing this gate could "
                        "re-open, and an achievement nothing can be re-checked against is a JSON "
                        "file saying so, not achieved assurance (chainlink #92). " + remediation,
                    )
                )
                continue
            for target in targets.split(","):
                target = target.strip()
                if not target:
                    if verifier == "verus":
                        remediation = (
                            f"Re-record it from Verus JSON with `ligature record-assurance "
                            f"{work_package} --verus-json <output.json> --verus-function "
                            f"{obligation}=<func-details-key>`"
                        )
                    elif verifier == "kani":
                        remediation = (
                            f"Re-record Kani evidence with `ligature record-assurance {work_package} "
                            f"--kani-crate <package-directory> --kani-harness "
                            f"{obligation}={harness}`"
                        )
                    else:
                        remediation = (
                            f"Re-record it from verifier evidence with `ligature record-assurance "
                            f"{work_package} --proof {obligation}=<path>`"
                        )
                    findings.append(
                        Finding(
                            "G14", record_ref,
                            "the recorded achievement's evidence.scope.proof_targets carries an "
                            "empty proof target between its commas -- record-assurance never "
                            "joins one that way, so part of this record names nothing to re-open "
                            "(chainlink #92). " + remediation,
                        )
                    )
                    continue
                try:
                    source_manifest = manifests.get(work_package)
                    if source_manifest is None and verifier in ("verus", "kani"):
                        raise RecordAssuranceError(
                            f"no valid work-package manifest is available to re-check {verifier} "
                            f"source freshness for {work_package}"
                        )
                    read_proof_target(
                        workspace,
                        target,
                        obligation,
                        expected_verus_hash=verus_hash if isinstance(verus_hash, str) else None,
                        expected_harness=harness if isinstance(harness, str) else None,
                        expected_verus_version=(
                            verus_version if isinstance(verus_version, str) else None
                        ),
                        expected_verifier_version=(
                            verifier_version
                            if isinstance(verifier_version, str)
                            else None
                        ),
                        expected_verus_source_hash=(
                            verus_source_hash if isinstance(verus_source_hash, str) else None
                        ),
                        expected_verus_binary_hash=(
                            verus_binary_hash if isinstance(verus_binary_hash, str) else None
                        ),
                        expected_kani_source_hash=(
                            kani_source_hash if isinstance(kani_source_hash, str) else None
                        ),
                        expected_kani_harness_hash=(
                            kani_harness_hash if isinstance(kani_harness_hash, str) else None
                        ),
                        expected_kani_version=(
                            kani_version if isinstance(kani_version, str) else None
                        ),
                        expected_kani_result_summary=(
                            kani_result_summary if isinstance(kani_result_summary, str) else None
                        ),
                        source_manifest=source_manifest,
                        revalidate_kani=revalidate_kani,
                    )
                except RecordAssuranceError as e:
                    if target.startswith("verus-json:"):
                        remediation = (
                            f"Re-run Verus and record assurance with `ligature record-assurance "
                            f"{work_package} --verus-json <output.json> --verus-function "
                            f"{obligation}=<func-details-key>`."
                        )
                    elif target.startswith("kani-run:"):
                        crate_spec, separator, kani_harness = target[
                            len("kani-run:"):].rpartition("#")
                        if not separator or not crate_spec or not kani_harness:
                            crate_spec = "<package-directory>"
                            kani_harness = harness if isinstance(harness, str) else "<harness>"
                        remediation = (
                            f"Rerun Kani and record assurance with `ligature record-assurance "
                            f"{work_package} --kani-crate {crate_spec} --kani-harness "
                            f"{obligation}={kani_harness}`."
                        )
                    else:
                        remediation = (
                            f"Re-run the verifier and record assurance for {work_package} with "
                            f"`--proof {obligation}=<path>`."
                        )
                    findings.append(
                        Finding(
                            "G14", record_ref,
                            f"the recorded achievement names proof evidence {target!r}, which "
                            f"does not re-establish {obligation} when re-read: {e}. "
                            "record-assurance re-checks each Creusot proof certificate, Verus "
                            "per-function JSON result, or Kani 0.68 exact-harness rerun before "
                            "recording; G14 applies the same reader and fails closed if that "
                            "evidence changed or no longer binds the named obligation "
                            "(chainlink #92/#129/#132/#140). " + remediation,
                        )
                    )
    return findings


def check_record_derivation(
    closure: Closure,
    manifests: dict[str, dict],
    reports: dict[str, dict],
    descriptor: dict | None = None,
) -> list[Finding]:
    """chainlink #92, the rest of the record: record-assurance doesn't
    copy the certificate, it DERIVES the record -- evidence kind,
    verifier and harness from the manifest's own `harness` for that
    guarantee (bridge_harness.EVIDENCE_KIND_BY_VERIFIER's single
    mapping, never a name the record makes up), config from the
    manifest's `provenance`. The gate took those derivations at face
    value the way it took the certificate: flipping evidence.verifier
    creusot->kani, evidence.harness creusot->kani, or config.toolchain
    to "handwritten" still closed as "VERIFIED from artifact data, not
    taken on declaration". So each derived field is RE-derived from the
    same source record-assurance used, and the record has to agree: a
    record naming a verifier its manifest never declared, an evidence
    kind its declared harness does not produce, or a config that is not
    the provenance of the run that supposedly produced it is a claim
    the artifacts contradict -- the same cross-check gate_g9 already
    applies to a report's bridge_records against the harness it
    recompiles to, pointed here at the obligation half.

    A record for an obligation this manifest does NOT provide is
    deliberately left to the certificate check alone: record-assurance
    preserves such entries when a guarantee is dropped and re-recording
    cannot remove them, so there is no manifest value to re-derive from
    and refusing on absence would be a block with no remediation. Every
    record this manifest does provide is held to the manifest.

    No `condition` tag, same as the certificate findings: a degradation
    record excuses closure conditions, never a record its own manifest
    contradicts."""
    findings: list[Finding] = []
    for work_package in closure.work_packages:
        report = reports.get(work_package)
        if report is None:
            continue
        manifest = manifests[work_package]
        guarantees = {
            entry["obligation_id"]: entry
            for entry in manifest["definition_of_done"]["provided_guarantees"]
        }
        provenance = manifest["provenance"]
        expected_config = {
            "toolchain": provenance["toolchain"],
            "target": provenance["target"],
            "features": list(provenance["features"]),
        }
        for entry in report["obligation_records"]:
            obligation = entry["obligation_id"]
            guarantee = guarantees.get(obligation)
            if guarantee is None:
                continue  # nothing to derive from; the certificate check still ran
            record_ref = f"{work_package}:{obligation}"
            record = entry["record"]
            harness = guarantee["harness"]
            external = is_external_evidence_kind(harness)
            declaration = declaration_for(descriptor, harness) if external else None
            if external:
                expected_verifier = declaration.get("tool") if declaration else None
            else:
                expected_verifier = verifier_for_manifest_harness(harness)
            evidence = record.get("evidence") if isinstance(record, dict) else None
            evidence = evidence if isinstance(evidence, dict) else {}
            config = record.get("config") if isinstance(record, dict) else None

            mismatches: list[str] = []
            domain_warnings: list[Finding] = []
            recorded_scope = evidence.get("scope")
            recorded_scope = recorded_scope if isinstance(recorded_scope, dict) else {}
            observed_verifier = evidence.get("verifier")
            if observed_verifier != expected_verifier:
                mismatches.append(
                    f"evidence.verifier is {observed_verifier!r}, but this manifest declares "
                    f"harness {harness!r} (verifier {expected_verifier!r}) for {obligation} -- "
                    "record-assurance derives the verifier from exactly that field"
                )
            observed_harness = evidence.get("harness")
            if observed_harness != harness:
                mismatches.append(
                    f"evidence.harness is {observed_harness!r}, but the manifest's own harness "
                    f"for {obligation} is {harness!r}"
                )
            if expected_verifier == "kani":
                scope = evidence.get("scope")
                observed_domain = scope.get("input_domain") if isinstance(scope, dict) else None
                expected_domain = f"the bounded model encoded by Kani harness {harness}"
                if observed_domain != expected_domain:
                    mismatches.append(
                        f"evidence.scope.input_domain is {observed_domain!r}, but Kani only "
                        f"records the bounded model encoded by its exact manifest harness "
                        f"{harness!r}"
                    )
            if expected_verifier == "verus":
                # chainlink #248: a Verus input domain is the one declared
                # (human-stated) fact in an otherwise machine-derived record.
                # A legacy record from chainlink #246 is still valid and is
                # flagged non-blockingly for re-recording; a record that
                # claims the provenance but contradicts it is an error.
                requirement = guarantee.get("required_assurance") or {}
                required_domain = (requirement.get("minimum_scope") or {}).get("input_domain")
                observed_domain = recorded_scope.get("input_domain")
                provenance = recorded_scope.get("input_domain_provenance")
                declared_by = recorded_scope.get("input_domain_declared_by")
                recorded_hash = recorded_scope.get("input_domain_sha256")
                if observed_domain is None:
                    if required_domain is not None:
                        mismatches.append(
                            f"the manifest requires minimum_scope.input_domain "
                            f"{required_domain!r}, but the record carries no declared "
                            "evidence.scope.input_domain"
                        )
                elif not isinstance(observed_domain, str):
                    mismatches.append(
                        f"evidence.scope.input_domain is {observed_domain!r}, not text"
                    )
                else:
                    if required_domain is not None and observed_domain != required_domain:
                        mismatches.append(
                            f"evidence.scope.input_domain is {observed_domain!r}, but the "
                            f"manifest requires minimum_scope.input_domain {required_domain!r} "
                            "-- record-assurance compares them exactly"
                        )
                    if required_domain is None:
                        mismatches.append(
                            f"evidence.scope.input_domain is the declared human claim "
                            f"{observed_domain!r}, but this manifest declares no "
                            "minimum_scope.input_domain for it to answer -- record-assurance "
                            "refuses such a declaration"
                        )
                    if provenance != "declared":
                        domain_warnings.append(
                            Finding(
                                "G14",
                                record_ref,
                                f"the Verus input domain {observed_domain!r} is declared "
                                "(a human claim, not machine-verified) but carries no "
                                "input_domain_provenance/input_domain_declared_by/"
                                "input_domain_sha256 marker (chainlink #248). The record still "
                                "loads, is not contradicted, and keeps its previous closure "
                                "status; re-record it with "
                                f"`ligature record-assurance {work_package} --verus-json "
                                f"<output.json> --verus-function {obligation}=<func-details-key> "
                                f"--verus-input-domain {obligation}=<domain> "
                                "--verus-input-domain-declared-by <identity>` to make the "
                                "human claim auditable",
                                severity="info",
                            )
                        )
                    else:
                        if not isinstance(declared_by, str) or not declared_by.strip():
                            mismatches.append(
                                "evidence.scope.input_domain_provenance is 'declared', but "
                                "input_domain_declared_by names no human -- the declaration's "
                                "provenance cannot be audited"
                            )
                        expected_hash = "sha256:" + hashlib.sha256(
                            observed_domain.encode("utf-8")
                        ).hexdigest()
                        if recorded_hash != expected_hash:
                            mismatches.append(
                                f"evidence.scope.input_domain_sha256 is {recorded_hash!r}, "
                                f"but the recorded declared text hashes to {expected_hash!r} -- "
                                "the recorded provenance does not match the claimed domain"
                            )
            if external:
                expected_kind = harness
                scope = evidence.get("scope")
                scope = scope if isinstance(scope, dict) else {}
                if declaration is None:
                    mismatches.append(
                        f"the manifest declares external evidence harness {harness!r}, but the "
                        "project descriptor no longer declares that external_evidence kind"
                    )
                else:
                    for key, expected_value in (
                        ("external_tool", declaration.get("tool")),
                        ("external_tool_version", declaration.get("tool_version")),
                        ("external_tool_sha256", declaration.get("tool_sha256")),
                        ("closure_ceiling", declaration.get("closure_ceiling")),
                    ):
                        if scope.get(key) != expected_value:
                            mismatches.append(
                                f"evidence.scope.{key} is {scope.get(key)!r}, but the descriptor's "
                                f"{harness!r} declaration pins {expected_value!r}"
                            )
                    claim = record.get("claim") if isinstance(record, dict) else {}
                    claim_kind = claim.get("kind") if isinstance(claim, dict) else None
                    if claim_kind not in (declaration.get("claims") or ()):
                        mismatches.append(
                            f"claim.kind is {claim_kind!r}, but the descriptor's {harness!r} "
                            f"declaration permits only {list(declaration.get('claims') or ())!r}"
                        )
                    if scope.get("external_claim") != claim_kind:
                        mismatches.append(
                            f"evidence.scope.external_claim is {scope.get('external_claim')!r}, "
                            f"but the record's own claim.kind is {claim_kind!r}"
                        )
            else:
                expected_kind = EVIDENCE_KIND_BY_VERIFIER.get(expected_verifier)
            observed_kind = evidence.get("kind")
            if expected_kind is None:
                mismatches.append(
                    f"the manifest's own harness {harness!r} maps to no evidence kind "
                    f"({sorted(EVIDENCE_KIND_BY_VERIFIER)}) -- record-assurance refuses a harness "
                    "with no reader, so no record could have been derived from it"
                )
            elif observed_kind != expected_kind:
                mismatches.append(
                    f"evidence.kind is {observed_kind!r}, but harness {harness!r} produces "
                    f"{expected_kind!r} -- an evidence kind is derived from the verifier, never "
                    "asserted beside it"
                )
            if config != expected_config:
                mismatches.append(
                    f"config is {config!r}, not the manifest's own provenance "
                    f"(toolchain={expected_config['toolchain']!r}, "
                    f"target={expected_config['target']!r}, "
                    f"features={expected_config['features']!r}) -- record-assurance takes config "
                    "from the provenance block of the run that produced the proof"
                )
            if mismatches:
                if external:
                    remediation = (
                        f"Re-record it with `ligature record-assurance {work_package} "
                        f"--external-result {obligation}=<result.json>` so the external kind, "
                        "tool identity and closure ceiling come from the descriptor and current "
                        "result again"
                    )
                elif expected_verifier == "verus":
                    remediation = (
                        f"Re-record it with `ligature record-assurance {work_package} "
                        f"--verus-json <output.json> --verus-function "
                        f"{obligation}=<func-details-key>` so the fields come from the "
                        "manifest and Verus result again"
                    )
                elif expected_verifier == "kani":
                    remediation = (
                        f"Re-record it with `ligature record-assurance {work_package} "
                        f"--kani-crate <package-directory> --kani-harness "
                        f"{obligation}={harness}` so the fields come from the manifest "
                        "and fresh Kani run again"
                    )
                else:
                    remediation = (
                        f"Re-record it with `ligature record-assurance {work_package} "
                        f"--proof {obligation}=<path>` so the fields come from the manifest "
                        "and certificate again"
                    )
                findings.append(
                    Finding(
                        "G14", record_ref,
                        "the recorded achievement disagrees with the manifest it would have "
                        "been derived from: " + "; ".join(mismatches)
                        + " (chainlink #92). " + remediation,
                    )
                )
            findings.extend(domain_warnings)
    return findings


def entry_trust_policies(closure: Closure, manifests: dict[str, dict], seed: list[str]) -> list[tuple[str, set[str]]]:
    """The cluster's OWN entry requirements' allow-lists -- what step 5
    holds the whole closure to. A missing trust_policy means no
    assumption is allowed, matching satisfies()'s own fail-closed reading
    of an absent allow-list."""
    policies: list[tuple[str, set[str]]] = []
    for work_package in seed:
        manifest = manifests.get(work_package)
        if manifest is None:
            continue
        done = manifest["definition_of_done"]
        for entry in done["provided_guarantees"] + done["required_guarantees"]:
            allowed = ((entry["required_assurance"].get("trust_policy") or {}).get("assumptions_allowed")) or []
            policies.append((entry["obligation_id"], set(allowed)))
    return policies


def _assumption_identity(
    ref: dict, registry: assumption_registry.RegistryIndex | None
) -> str | None:
    """The identity a trust policy compares against.

    A registry reference already carries its stable id. A legacy composite
    is resolved through the registry when exactly one entry matches its
    (tracking_issue, recomputed content hash), so adopting the registry
    does not silently keep the composite spelling and pass nothing; without
    a matching registry entry the composite's own three-part spelling is
    retained, which fails closed unless the entry policy names it too."""
    if not isinstance(ref, dict):
        return None
    assumption_id = ref.get("assumption_id")
    if isinstance(assumption_id, str) and assumption_id:
        return assumption_id
    boundary_id = ref.get("boundary_id")
    tracking_issue = ref.get("tracking_issue")
    assumption_hash = ref.get("assumption_hash")
    if not all(isinstance(value, str) and value for value in (boundary_id, tracking_issue, assumption_hash)):
        return None
    if registry is not None:
        matches = []
        for entries in registry.entries_by_id.values():
            for entry in entries:
                text = entry.get("canonical_text")
                if (
                    entry.get("tracking_issue") == tracking_issue
                    and isinstance(text, str)
                    and assumption_registry.canonical_assumption_hash(text) == assumption_hash
                ):
                    matches.append(entry)
        if len(matches) == 1:
            matched_id = matches[0].get("assumption_id")
            if isinstance(matched_id, str):
                return matched_id
    return f"{boundary_id}:{tracking_issue}:{assumption_hash}"


def _boundary_contracts_for(
    workspace: Path, descriptor: dict | None
) -> dict[str, dict]:
    """Every genuinely valid boundary contract, keyed by boundary_id.

    The same ``load_boundaries_by_id`` bar every other cross-reference uses
    (canonical directory, full G1a, no duplicate id). Boundaries are only
    read to fold their own reviewed ``assumptions[]`` into the closure;
    an invalid one is not allowed to contribute trust declarations."""
    if descriptor is None:
        return {}
    contracts: dict[str, dict] = {}
    for crate in descriptor.get("crates", []):
        specs_search_root = workspace / crate.get("specs_search_root", "")
        try:
            lookup = load_boundaries_by_id(
                boundary_dir_for(crate, workspace), specs_search_root, workspace
            )
        except (OSError, ValueError):
            continue
        for boundary_id, data in lookup.items():
            contracts.setdefault(boundary_id, data)
    return contracts


def declared_assumption_locations(
    workspace: Path | None,
    closure: Closure,
    manifests: dict[str, dict],
    bridges: dict[str, dict],
    descriptor: dict | None,
) -> tuple[dict[str, list[str]], assumption_registry.RegistryIndex | None]:
    """Assumptions DECLARED by the closure's own manifests and by the
    boundary contracts its bridges require, with the site that declared
    each one.

    This is the missing half of plan.md §8.5 step 5. ``record_assurance``
    writes ``trust.assumptions`` empty because no verifier output names an
    assumption a proof relied on; the reviewed declarations that DO name
    them live in a work package's ``trusted_assumptions[]`` and in the
    boundary contract a relied-on call is recorded against. Reading only
    the achieved records therefore made the transitive sweep vacuously
    true for every mixed Creusot+Verus project whose assumptions were
    registered, hash-bound and human-accepted but never restated inside a
    verifier record."""
    registry = (
        assumption_registry.load_registry(workspace)
        if workspace is not None
        else assumption_registry.RegistryIndex()
    )
    locations: dict[str, list[str]] = {}
    boundary_ids: set[str] = set()

    def record(ref: object, location: str) -> None:
        if not isinstance(ref, dict):
            return
        identity = _assumption_identity(ref, registry if registry.present else None)
        if identity:
            locations.setdefault(identity, []).append(location)

    for work_package in closure.work_packages:
        manifest = manifests.get(work_package)
        if manifest is None:
            continue
        done = manifest["definition_of_done"]
        for entry in done.get("trusted_assumptions", []) or []:
            if not isinstance(entry, dict):
                continue
            ref = entry.get("assumption_ref")
            record(ref, f"{work_package}:trusted_assumptions[]")
            if isinstance(ref, dict) and isinstance(ref.get("boundary_id"), str):
                boundary_ids.add(ref["boundary_id"])
        for requirement in done.get("required_preconditions_to_establish", []) or []:
            if not isinstance(requirement, dict):
                continue
            bridge = bridges.get(requirement.get("bridge_id"))
            if isinstance(bridge, dict) and isinstance(bridge.get("boundary_id"), str):
                boundary_ids.add(bridge["boundary_id"])

    if boundary_ids and workspace is not None:
        for boundary_id, data in _boundary_contracts_for(workspace, descriptor).items():
            if boundary_id not in boundary_ids:
                continue
            for assumption in data.get("assumptions", []) or []:
                record(assumption, f"boundary {boundary_id!r} assumptions[]")

    return locations, registry if registry.present else None


def check_transitive_assumptions(
    closure: Closure,
    manifests: dict[str, dict],
    reports: dict[str, dict],
    seed: list[str],
    *,
    workspace: Path | None = None,
    bridges: dict[str, dict] | None = None,
    descriptor: dict | None = None,
) -> list[Finding]:
    """plan.md §8.5 step 5, and the section's motivating failure: "Direct
    A->B checking passes while a C-level assumption sits below policy."

    Every assumption appearing in any achieved record anywhere in the
    closure -- and every assumption the closure's manifests or relied-on
    boundary contracts declare -- is held against every entry requirement's
    allow-list, not against the allow-list of the edge it happens to sit on,
    which step 4 already did."""
    findings: list[Finding] = []
    policies = entry_trust_policies(closure, manifests, seed)

    assumptions: dict[str, list[str]] = {}
    declared, _registry = declared_assumption_locations(
        workspace, closure, manifests, bridges or {}, descriptor
    )
    for assumption_id, locations in declared.items():
        assumptions.setdefault(assumption_id, []).extend(locations)
    for work_package in closure.work_packages:
        report = reports.get(work_package)
        if report is None:
            continue
        for entry in report["obligation_records"] + report["bridge_records"]:
            record = entry["record"]
            record_ref = f"{work_package}:{entry.get('obligation_id') or entry.get('bridge_id')}"

            # chainlink #91: the report schema types each `record` only as an
            # object (docs/assurance-report-schema.json defers the achieved
            # shape to satisfies()), so nothing upstream of this sweep has
            # yet required trust.assumptions to be an id list. Hashing it
            # blindly is a TypeError -- a traceback where the operator
            # needs a finding -- so every shape this field can take is
            # answered with a finding that names it, and the sweep then
            # fails closed: an assumption this gate cannot even read is an
            # assumption it cannot hold against any trust policy.
            trust = record.get("trust")
            if not isinstance(trust, dict):
                findings.append(
                    Finding(
                        "G14", record_ref,
                        f"achieved record's trust is {trust!r}, not an object holding an "
                        "assumptions id list -- the transitive trust sweep cannot hold a value "
                        "of this shape against any entry requirement's trust policy, so it "
                        "fails closed (docs/achieved-assurance-schema.json types trust as an "
                        "object with trust.assumptions: string ids)",
                        condition="transitive_assumptions_within_policy",
                    )
                )
                continue
            raw = trust.get("assumptions")
            if not isinstance(raw, list):
                findings.append(
                    Finding(
                        "G14", record_ref,
                        f"achieved record's trust.assumptions is {raw!r}, not a list of "
                        "assumption ids -- the transitive trust sweep cannot hold a value of "
                        "this shape against any entry requirement's trust policy, so it fails "
                        "closed (docs/achieved-assurance-schema.json types trust.assumptions "
                        "as an id list)",
                        condition="transitive_assumptions_within_policy",
                    )
                )
                continue
            for index, assumption in enumerate(raw):
                if not isinstance(assumption, str):
                    findings.append(
                        Finding(
                            "G14", record_ref,
                            f"achieved record's trust.assumptions[{index}] is {assumption!r}, "
                            "not an assumption id string -- an entry of this shape cannot be "
                            "compared with any trust policy's assumptions_allowed, so the "
                            "transitive sweep fails closed on it instead ("
                            "docs/achieved-assurance-schema.json types each entry as a string)",
                            condition="transitive_assumptions_within_policy",
                        )
                    )
                    continue
                assumptions.setdefault(assumption, []).append(record_ref)

    for assumption in assumptions:
        assumptions[assumption] = sorted(set(assumptions[assumption]))

    for assumption in sorted(assumptions):
        for obligation_id, allowed in policies:
            if assumption not in allowed:
                findings.append(
                    Finding(
                        "G14", assumption,
                        f"assumption is relied on at {', '.join(sorted(assumptions[assumption]))} "
                        f"but is not in the trust policy of this cluster's entry requirement "
                        f"{obligation_id} ({sorted(allowed)!r}) -- trust policy applies across the "
                        "whole closure, not only the edge that carries it",
                        condition="transitive_assumptions_within_policy",
                    )
                )
                break
    return findings


def load_bridges(workspace: Path, descriptor: dict) -> tuple[dict[str, dict], list[Finding]]:
    """Every fully valid bridge specification in the workspace, by
    bridge_id -- the "genuinely valid, not just present" bar, INCLUDING
    G2: `boundary_id` must resolve to a real, valid, promoted boundary
    contract in the bridge's own crate.

    An earlier version scanned the whole workspace in one pass and called
    `validate_bridge_data(path, data, validator)` with no
    `boundaries_by_id` argument, which defaults to `None` --
    `check_boundary_cross_reference`'s own documented behavior for `None`
    is "not checked", a visible info note, never a blocking finding
    (external review, high severity: a cluster was reproduced closing
    successfully even though its bridge's `boundary_id` resolved
    nowhere). "Every bridge must pass before closure" is meaningless if
    the boundary half of a bridge's own G2 check never ran.

    Fixed by scanning CRATE BY CRATE, the same way
    `pipeline.py`'s `cmd_validate_bridge` does: each crate's boundaries
    are loaded once via `load_boundaries_by_id`, and only bridges
    directly under that crate are validated against them -- preserving
    `validate_bridge.py`'s own "must be in the same crate" scoping rather
    than merging every crate's boundaries into one dict, which would let
    a bridge's `boundary_id` resolve against a DIFFERENT crate's boundary
    of the same name and silently defeat that scoping instead of fixing
    the original gap.

    A SECOND review pass found that fix was incomplete: per-crate
    VALIDATION was correctly scoped, but the RESULT was still merged into
    one flat `bridges: dict[str, dict]` keyed only by `bridge_id`, with
    `setdefault` -- first-crate-wins. That reintroduces cross-crate
    substitution one step later: if crate A's own bridge fails validation
    (e.g. its boundary contract is removed) while crate B happens to
    supply a DIFFERENT, independently valid bridge under the SAME
    bridge_id, crate A's requirement resolves to crate B's bridge, and a
    cluster built entirely from crate A's own work packages was
    reproduced closing successfully over crate B's substitute. Work
    packages carry no explicit crate association today (`functions[]` are
    Rust module paths, not a crate pointer), so true crate-qualified
    resolution through a work package's own requirement is not available
    without a larger schema change. What IS available now: `bridge_id` is
    supposed to be a workspace-wide identifier naming exactly one bridge,
    the same way `boundary_id`/`interaction_id` are -- so a bridge_id
    DISCOVERED (a real file whose `bridge_id` field names it, regardless
    of whether that particular copy is itself individually valid) under
    more than one crate is not "the first valid one wins," it is an
    identity collision, and is refused everywhere rather than resolved
    from whichever crate happened to validate. This is the same choice
    #14 already made for a work package providing an obligation twice:
    ambiguous, never first-wins.

    A THIRD review pass found a bridge stored at a noncanonical path
    (e.g. `crates/scheduler/not_specs/_bridges/BR-SCHED-TQ-001.json`)
    still resolved and closed a cluster with no finding at all --
    `find_bridge_files` discovers `**/_bridges/**/*` recursively, with
    no anchor to the crate's actual declared layout, and nothing here
    ever checked one. `validate_bridge.py`'s own `validate_crate`
    already draws this exact line (its docstring: discover crate-wide so
    a mislocated artifact is actually found, then reject it by location
    alone, rather than anchoring the scan itself and reproducing the
    same zero-findings outcome by omission) -- `load_bridges` just never
    applied it. Fixed by requiring `path.resolve().parent` equal the
    crate's `bridge_dir_for()` exactly before a discovered file is
    treated as a candidate at all: a mislocated file is reported (G1b)
    and excluded from both the ambiguity tracking above and the
    resolvable set, the same as `validate_crate` already does for the
    standalone CLI."""
    bridges: dict[str, dict] = {}
    discovered_in: dict[str, set[str]] = {}
    findings: list[Finding] = []
    if not workspace.is_dir():
        return bridges, findings
    validator = load_bridge_validator()
    for crate in descriptor["crates"]:
        crate_root = (workspace / crate["crate_dir"]).resolve()
        if not crate_root.is_dir():
            continue
        specs_search_root = workspace / crate["specs_search_root"]
        boundaries_by_id = load_boundaries_by_id(
            boundary_dir_for(crate, workspace), specs_search_root, workspace
        )
        canonical_bridge_dir = bridge_dir_for(crate, workspace)
        for path in sorted(find_bridge_files(crate_root)):
            if path.resolve().parent != canonical_bridge_dir:
                findings.append(
                    Finding(
                        "G1b", path,
                        "bridge artifact is not directly under the canonical directory "
                        f"{canonical_bridge_dir} -- found under {path.resolve().parent}",
                    )
                )
                continue
            try:
                data = json.loads(path.read_text())
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
            if not isinstance(data, dict) or not isinstance(data.get("bridge_id"), str):
                continue
            bridge_id = data["bridge_id"]
            discovered_in.setdefault(bridge_id, set()).add(crate["crate_dir"])
            if any(
                f.severity == "error"
                for f in validate_bridge_data(path, data, validator, boundaries_by_id)
            ):
                continue
            bridges.setdefault(bridge_id, data)

    for bridge_id in sorted(discovered_in):
        crates = sorted(discovered_in[bridge_id])
        if len(crates) > 1:
            findings.append(
                Finding(
                    "G14", bridge_id,
                    f"discovered under more than one crate ({', '.join(crates)}) -- bridge_id is a "
                    "workspace-wide identifier naming exactly one bridge, so this is an identity "
                    "collision, not a choice between them; resolving it from either crate would let "
                    "one crate's bridge silently stand in for a different crate's requirement of the "
                    "same id",
                )
            )
            bridges.pop(bridge_id, None)
    return bridges, findings


def check_bridges(
    cluster: str,
    profile: dict,
    closure: Closure,
    manifests: dict[str, dict],
    reports: dict[str, dict],
    bridges: dict[str, dict],
    callsite_unresolved: int | None,
    callsite_problem: str = "",
) -> list[Finding]:
    """"Every bridge requirement passes" (plan.md §8.5's cycle clause,
    required of the whole closure here). Three separate things, kept
    separate because they fail for different reasons:

      * the bridge spec resolves and is valid;
      * its achieved record satisfies the manifest's required_assurance
        for it;
      * `callsite_requirement: all-discovered-resolved` actually holds
        against the C_static observation (chainlink #24). That is
        STRICTER than the closure condition
        unresolved_indirect_calls_at_or_above_medium == 0: a low-tier
        unresolved call site is an accepted limitation for G16 and still
        breaks a manifest's demand that every discovered call site be
        resolved. Both are honest; neither implies the other."""
    findings: list[Finding] = []
    for work_package in closure.work_packages:
        report = reports.get(work_package)
        for entry in manifests[work_package]["definition_of_done"]["required_preconditions_to_establish"]:
            bridge_id = entry["bridge_id"]
            spec = bridges.get(bridge_id)
            if spec is None:
                findings.append(
                    Finding(
                        "G14", bridge_id,
                        f"required by {work_package} but resolves to no valid bridge specification "
                        "in this workspace",
                    )
                )
            elif spec["protocol_class"] != "pairwise":
                findings.append(
                    Finding(
                        "G14", bridge_id,
                        f"protocol_class is {spec['protocol_class']!r}: a non-pairwise protocol is "
                        "not closed over by a pairwise bridge argument",
                        condition="protocol_class_all_pairwise",
                    )
                )

            record = _bridge_record(report, bridge_id)
            if record is None:
                findings.append(
                    Finding(
                        "G14", bridge_id,
                        f"{work_package} must establish this bridge but recorded no achieved "
                        "assurance for it",
                    )
                )
            else:
                context = closure_context(cluster, profile, work_package, work_package, bridge_id, 0)
                result = satisfies(entry["required_assurance"], record, context)
                if not result:
                    findings.append(
                        Finding(
                            "G14", bridge_id,
                            f"{work_package}'s bridge requirement is not met: " + "; ".join(result.reasons),
                        )
                    )

            if entry["callsite_requirement"] == "all-discovered-resolved":
                if callsite_unresolved is None:
                    findings.append(
                        Finding(
                            "G14", bridge_id,
                            f"{work_package} requires all discovered call sites resolved, but no "
                            "C_static observation exists to check that against"
                            + (f": {callsite_problem}" if callsite_problem else "")
                            + " -- run `ligature extract-c-static --target <target-triple>`; "
                            "an unobserved call graph is not a "
                            "resolved one",
                        )
                    )
                elif callsite_unresolved > 0:
                    findings.append(
                        Finding(
                            "G14", bridge_id,
                            f"{work_package} requires all discovered call sites resolved, but the "
                            f"C_static observation reports {callsite_unresolved} unresolved "
                            "(chainlink #24; note this is stricter than the cluster's "
                            "at-or-above-medium condition)",
                        )
                    )
    return findings


def check_cycles(profile: dict, closure: Closure) -> tuple[list[Finding], list[list[str]]]:
    """CG6. Every non-trivial SCC needs a discharge naming exactly its
    members; every discharge needs an SCC to belong to."""
    findings: list[Finding] = []
    found = cycles(closure)
    discharges = profile.get("scc_discharges") or []
    discharged = [frozenset(d["members"]) for d in discharges]

    for component in found:
        if frozenset(component) not in discharged:
            findings.append(
                Finding(
                    "G14", " <-> ".join(component),
                    "obligations form a cycle with no well-foundedness discharge naming exactly "
                    "these members -- mutual satisfaction is not soundness (CG6): an SCC closes "
                    "only with a step index, a decreasing measure, or a temporal stratification "
                    "showing no instantaneous circular dependence",
                    condition="scc_wellfoundedness_discharged",
                )
            )

    computed = [frozenset(component) for component in found]
    for discharge in discharges:
        if frozenset(discharge["members"]) not in computed:
            findings.append(
                Finding(
                    "G14", " <-> ".join(sorted(discharge["members"])),
                    f"scc_discharges names a {discharge['kind']} discharge for a cycle that does "
                    "not exist in the computed closure -- a stale discharge asserts something "
                    "about a graph that has since changed",
                )
            )
    return findings, found


def observed_verifiers(closure: Closure, reports: dict[str, dict]) -> tuple[set[str], set[str]]:
    """(evidence kinds, verifier systems) actually present in the closure's
    achieved records -- the ground truth `single_verifier_system`,
    `owning_verifier` and `closure_kind` are recomputed against."""
    kinds: set[str] = set()
    for work_package in closure.work_packages:
        report = reports.get(work_package)
        if report is None:
            continue
        for entry in report["obligation_records"] + report["bridge_records"]:
            kind = ((entry["record"].get("evidence") or {}).get("kind"))
            if isinstance(kind, str):
                kinds.add(kind)
    return kinds, {VERIFIER_BY_EVIDENCE_KIND[k] for k in kinds if k in VERIFIER_BY_EVIDENCE_KIND}


def depends_on_scope(closure: Closure, manifests: dict[str, dict]) -> tuple[list[str], list[str]]:
    """chainlink #93: the OTHER edge a work-package manifest declares.
    `compute_closure` follows required_guarantees (obligation edges);
    plan.md §10 generates a work-package-level `depends_on` list beside
    them, and nothing used to read it -- so a Kani-owned work package the
    cluster explicitly declared a dependency on was "ruled out" by never
    being looked at. CG3's claim is about every generic callee the
    cluster rests on, so it has to walk both edges, resolved against the
    whole project's manifests rather than only the closure profile's
    `work_packages` list.

    Returns `(reached, unresolved)`: every work package transitively
    named through `depends_on` from the closure's own work packages and
    NOT already in the closure itself, and every named target that
    resolves to no schema-valid work-package manifest. An unresolved
    target is never silently skipped: a declared dependency the gate
    cannot read is exactly where a Kani-owned generic callee could sit,
    so it fails closed -- generic_callees_verification refuses the
    verdict -- rather than falling out of scope."""
    reached: list[str] = []
    unresolved: list[str] = []
    seen = set(closure.work_packages)
    frontier = list(closure.work_packages)
    while frontier:
        work_package = frontier.pop(0)
        for dependency in manifests[work_package].get("depends_on") or []:
            if dependency in seen:
                continue
            seen.add(dependency)
            if dependency in manifests:
                reached.append(dependency)
                frontier.append(dependency)
            elif dependency not in unresolved:
                unresolved.append(dependency)
    return reached, unresolved


def canonical_crate_directory(crate_dir: object) -> str | None:
    """A workspace-relative crate directory in its comparable form.

    The descriptor's `crates[].crate_dir` and a C_static report's own
    `crate_dir` are both workspace-relative POSIX paths. They are compared
    as paths, not by their final segment: `crates/shared` and
    `other/shared` are different crates even though both normalize to the
    Rust crate identifier `shared`, and a report for one is not an
    observation of the other (chainlink #213's latest review). Collapsing
    empty and `.` segments keeps `crates/shared`, `crates//shared` and
    `./crates/shared` the same directory without collapsing distinct
    meanings such as `..`."""
    if not isinstance(crate_dir, str) or not crate_dir.strip():
        return None
    canonical = PurePosixPath(crate_dir.strip()).as_posix()
    if canonical in ("", "."):
        return None
    return canonical


def callsite_crate_identifier(crate_dir: object) -> str | None:
    """The Rust crate identifier a descriptor `crate_dir` (or a C_static
    report's own `crate_dir`) names.

    Cargo package names may use hyphens while Rust function paths use
    underscores; `work_package_manifest._derive_functions` already applies
    exactly this normalization when it checks that a manifest function is
    owned by a declared crate (chainlink #213), so the gate and the manifest
    generator cannot disagree about which crate a function belongs to.

    An identifier is NOT unique by construction: two descriptor crates may
    have the same basename (`crates/shared`, `other/shared`) or basenames
    that differ only by hyphen/underscore (`crates/a-b`, `crates/a_b`).
    Callers that need a crate DIRECTORY must resolve the identifier through
    the descriptor and fail closed on a collision; matching reports by this
    value alone is exactly the sibling-substitution defect this helper must
    not be used for."""
    canonical = canonical_crate_directory(crate_dir)
    if canonical is None:
        return None
    identifier = canonical.rsplit("/", 1)[-1].replace("-", "_")
    return identifier or None


def callsite_crate_dir_from_report_path(path: Path) -> str | None:
    """The canonical crate directory an unreadable/invalid C_static report
    names, if its own bytes still say. A report that cannot be parsed has no
    crate, and the caller must treat that as unattributable rather than
    assume it is somebody else's: an unreadable observation could be this
    cluster's."""
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    return canonical_crate_directory(data.get("crate_dir"))


def declared_crate_directories(descriptor: dict | None) -> tuple[str, ...]:
    """Every crate directory the project descriptor declares, in canonical
    form, deduplicated and sorted. A descriptor is required: without one
    there is no artifact-level contract tying a manifest's function path to
    a crate directory."""
    if not isinstance(descriptor, dict):
        return ()
    directories: list[str] = []
    for crate in descriptor.get("crates") or []:
        if not isinstance(crate, dict):
            continue
        directory = canonical_crate_directory(crate.get("crate_dir"))
        if directory is not None and directory not in directories:
            directories.append(directory)
    return tuple(sorted(directories))


def crate_directories_by_identifier(descriptor: dict | None) -> dict[str, tuple[str, ...]]:
    """Map each normalized Rust crate identifier to the descriptor crate
    directories that spell it.

    A one-element tuple is unambiguous ownership. A longer tuple is a real
    collision (`crates/shared` plus `other/shared`, or `crates/a-b` plus
    `crates/a_b`), and no manifest function path can distinguish the two:
    the first segment is only the identifier. The caller must fail closed
    rather than pick one directory or silently fall back to basename
    matching."""
    by_identifier: dict[str, list[str]] = {}
    for directory in declared_crate_directories(descriptor):
        identifier = callsite_crate_identifier(directory)
        if identifier is not None:
            by_identifier.setdefault(identifier, []).append(directory)
    return {
        identifier: tuple(sorted(directories))
        for identifier, directories in by_identifier.items()
    }


def cluster_callsite_crates(
    closure: Closure, manifests: dict[str, dict], descriptor: dict | None
) -> tuple[set[str], list[str], list[str]]:
    """The crate DIRECTORIES THIS CLUSTER'S closure owns call sites in, plus
    every work package whose ownership cannot be established.

    A work-package manifest's `functions` are Rust paths whose first segment
    is the crate identifier (`tinyxml2_creusot::scan::parse_name`), and the
    schema requires at least one. The descriptor's `crates[].crate_dir`
    basename (with the same hyphen/underscore normalization
    `work_package_manifest._derive_functions` applies) is what turns that
    identifier into an actual directory. The closure passed here is the
    cluster's own closure plus its declared `depends_on` dependencies, never
    every work package in the workspace (chainlink #213), so a sibling
    cluster's crate cannot contribute.

    Returns `(crate_dirs, unattributed, ambiguous)` as human-readable
    problems in the latter two. Both must fail closed: a function that names
    no declared crate cannot be tied to a report, and a function identifier
    two declared crates share cannot be tied to ONE report. Falling back to
    the identifier alone here is what let a clean `other/shared` report
    stand in for a missing `crates/shared` observation."""
    declared = crate_directories_by_identifier(descriptor)
    if not declared:
        return set(), [], [
            (
                "the project descriptor declares no crates, so no manifest function can be "
                "tied to a crate directory and no C_static report can be attributed to this "
                "closure"
            )
        ]

    crates: set[str] = set()
    unattributed: list[str] = []
    ambiguous: list[str] = []
    for work_package in closure.work_packages:
        owned: set[str] = set()
        for function in manifests[work_package].get("functions") or []:
            if not isinstance(function, str):
                continue
            crate = function.split("::", 1)[0]
            if crate:
                owned.add(crate)
        if not owned:
            unattributed.append(
                f"{work_package} declares no crate-owned function, so the crate its C_static "
                "observation belongs to cannot be established"
            )
            continue
        for identifier in sorted(owned):
            directories = declared.get(identifier)
            if not directories:
                unattributed.append(
                    f"{work_package} names crate identifier {identifier!r}, which no declared "
                    "crate directory normalizes to"
                )
            elif len(directories) > 1:
                ambiguous.append(
                    f"{work_package} names crate identifier {identifier!r}, but the descriptor "
                    f"crates {', '.join(directories)} all normalize to that identifier -- a "
                    "manifest function path cannot distinguish them, so a C_static report for "
                    "one of those directories cannot be established as this closure's"
                )
            else:
                crates.add(directories[0])
    return crates, unattributed, ambiguous


_FUNCTION_CONCEPT = re.compile(r"^[A-Z][A-Za-z0-9]*$")
_FUNCTION_METHOD = re.compile(r"^[a-z][a-z0-9_]*$")


def callsite_function_identity(function: object) -> tuple[str, tuple[str, str]] | None:
    """The `(crate, (concept, method))` a manifest `functions[]` path names.

    Work-package functions are Rust paths (`shared::Alpha::run`,
    `tinyxml2_creusot::scan::parse_name`), while a C_static call site names
    its caller as a `{concept, method}` role. The crate is the first
    segment and the concept/method are the last two; module segments in
    between are intentionally ignored, because C_static observes the
    method identity rather than the source file path. A path whose last two
    segments are not concept/method shaped (`scheduler::x`, a free
    function) names no C_static caller and returns `None`; the caller must
    stay honest about that rather than match it to something else.

    This is the same function-path vocabulary `work_package_manifest.
    _derive_functions` already normalizes for crate ownership (chainlink
    #213), extended one level down so two work packages in the SAME crate
    can be told apart."""
    if not isinstance(function, str):
        return None
    segments = function.split("::")
    if len(segments) < 3:
        return None
    crate, concept, method = segments[0].strip(), segments[-2], segments[-1]
    if not crate or not _FUNCTION_CONCEPT.fullmatch(concept) or not _FUNCTION_METHOD.fullmatch(method):
        return None
    return crate, (concept, method)


def callsite_caller_identity(callsite: object) -> tuple[str, str] | None:
    """The `(concept, method)` a valid C_static call site names as its
    caller, or `None` when the record does not carry a readable role.

    A valid report always has one (docs/callsite-schema.json requires
    `caller`), but this helper is also reached from attribution code that
    must fail closed instead of raising on an unforeseen shape."""
    if not isinstance(callsite, dict):
        return None
    caller = callsite.get("caller")
    if not isinstance(caller, dict):
        return None
    concept, method = caller.get("concept"), caller.get("method")
    if (
        not isinstance(concept, str)
        or not isinstance(method, str)
        or not _FUNCTION_CONCEPT.fullmatch(concept)
        or not _FUNCTION_METHOD.fullmatch(method)
    ):
        return None
    return concept, method


def callsite_is_unresolved(callsite: dict) -> bool:
    """plan.md §9's two unresolved classes. `definite-direct-call` is the
    only resolved class; anything else (including an unreadable class in
    an invalid report) is not silently treated as resolved."""
    return callsite.get("call_class") != "definite-direct-call"


def callsite_risk_at_or_above_medium(callsite: dict) -> bool | None:
    """Whether an unresolved call site carries G16's at-or-above-medium
    tier, or `None` when its `risk_tier` is absent/unrecognized. The
    caller turns `None` into a failed attribution rather than guessing,
    exactly as the whole-report reader did. The tier vocabulary and its
    ordering come from gate_r1_g16, which owns plan.md §4's condition."""
    tier = callsite.get("risk_tier")
    if not isinstance(tier, str) or tier not in RISK_TIER_ORDER:
        return None
    return callsite_at_or_above_medium(callsite)


def callsite_owners_by_caller(
    crate: str, manifests: dict[str, dict]
) -> dict[tuple[str, str], set[str]]:
    """Every work package in the workspace that declares a `functions[]`
    path in `crate`, keyed by the C_static caller role it owns.

    Built from ALL schema-valid manifests, not only the cluster's, because
    a call site's caller must be distinguishable from an independent
    sibling cluster's package in the same crate. An empty owner set is
    "nobody declared this caller", which is different from "a sibling
    declared it"."""
    owners: dict[tuple[str, str], set[str]] = {}
    for work_package, manifest in manifests.items():
        for function in manifest.get("functions") or []:
            identity = callsite_function_identity(function)
            if identity is None or identity[0] != crate:
                continue
            owners.setdefault(identity[1], set()).add(work_package)
    return owners


def callsite_work_packages_in_crate(
    crate: str, manifests: dict[str, dict]
) -> set[str]:
    """Every work package the workspace manifests place in `crate`, by the
    first segment of any `functions[]` path.

    Used only to decide whether an unattributable unresolved site could
    belong to a sibling cluster in the same crate. If no other package
    declares anything in the crate, this cluster's packages are the crate's
    only owners and counting an unmapped caller is conservative rather
    than a guess about somebody else."""
    owners: set[str] = set()
    for work_package, manifest in manifests.items():
        for function in manifest.get("functions") or []:
            if isinstance(function, str) and function.split("::", 1)[0] == crate:
                owners.add(work_package)
                break
    return owners


def callsite_observation_for_closure(
    closure: Closure,
    manifests: dict[str, dict],
    reports: list[tuple[Path, dict]],
    invalid_crate_dirs: set[str],
    unattributable_invalid: bool,
    descriptor: dict | None,
    *,
    collected: list[dict] | None = None,
    check_risk: bool = True,
) -> tuple[int | None, int | None, str]:
    """The cluster's own `(unresolved, at-or-above-medium, problem)` from the
    C_static reports its closure owns, or `(None, None, reason)` when that
    cannot be established.

    C_static is a per-crate observation (docs/callsite-schema.json), while a
    closure is per cluster and may span crates. The reports that belong to a
    cluster are therefore those whose crate DIRECTORY its own work packages
    own. The aggregate of every report in the workspace is NOT that set: it
    lets a sibling cluster's unresolved sites block this one (issue #213's
    defect) and makes a bridge's `all-discovered-resolved` demand refer to
    calls it never reaches.

    Crate ownership is path-based, not identifier-based (the latest #213
    review). A manifest's function path only carries the normalized Rust
    identifier, so the descriptor turns that identifier into exactly one
    `crates[].crate_dir`; a report is this cluster's only when its own
    `crate_dir` is that same directory. `crates/shared` and `other/shared`
    both normalize to `shared`, but a clean `other/shared` report is not,
    and can never stand in for, a missing `crates/shared` observation.
    When the descriptor maps one identifier to more than one directory
    (`crates/shared` plus `other/shared`, or `crates/a-b` plus
    `crates/a_b`) the manifest cannot say which crate it belongs to, so
    the observation fails closed instead of choosing by basename.

    Crate ownership is not enough by itself either: two independent clusters
    can place their work packages in the SAME crate, in which case that
    crate's one report contains call sites belonging to both. Every
    unresolved call site is therefore attributed to the work package whose
    manifest `functions[]` names its caller role. A site whose caller
    belongs to this closure counts; one owned only by a sibling package in
    the same crate does not; one claimed on both sides of the boundary is
    ambiguous and fails closed; and one no package declares is attributed
    to this cluster only when no sibling package declares anything at all
    in that crate. In that last case counting is the conservative choice
    (the crate is this cluster's only observed scope, so the unresolved
    site cannot be silently dropped), never a claim that a specific package
    owns it.

    Anything this cannot attribute fails closed. That is deliberate, and
    distinct from "no report exists for this crate": both leave the counts
    unreadable and the caller blocks with the reason, but neither is ever
    silently read as zero or widened to the workspace to make a verdict
    appear."""
    crates, unattributed, ambiguous = cluster_callsite_crates(
        closure, manifests, descriptor
    )
    if ambiguous:
        return None, None, (
            "the closure's crate ownership is ambiguous: " + "; ".join(ambiguous)
        )
    if unattributed:
        return None, None, (
            "the closure's crate ownership cannot be established: "
            + "; ".join(unattributed)
        )
    if not crates:
        return None, None, (
            "the closure names no work package with a crate-owned function, so no C_static "
            "report can be attributed to this cluster"
        )
    if unattributable_invalid:
        return None, None, (
            "a C_static report that cannot be read does not name a crate, so it cannot be "
            "ruled out of this cluster's scope"
        )
    unreadable = sorted(crates & invalid_crate_dirs)
    if unreadable:
        return None, None, (
            "the C_static report(s) for this cluster's crate(s) "
            + ", ".join(unreadable)
            + " cannot be read safely"
        )

    report_dirs = {
        path: canonical_crate_directory(report.get("crate_dir"))
        for path, report in reports
    }
    relevant = [
        (path, report)
        for path, report in reports
        if report_dirs[path] in crates
    ]
    observed = {
        directory for directory in report_dirs.values() if directory is not None
    }
    missing = sorted(crates - observed)
    if missing or not relevant:
        # Name the collision explicitly when a report for a DIFFERENT
        # directory spells the same normalized identifier. That is the
        # review's exact case: a clean `other/shared` report exists, so
        # the basename-based reader returned zero for `crates/shared`
        # instead of noticing that this cluster has no observation.
        colliding = sorted({
            directory
            for directory in observed
            if directory is not None
            and directory not in crates
            and any(
                callsite_crate_identifier(directory) == callsite_crate_identifier(crate)
                for crate in crates
            )
        })
        reason = (
            "no C_static report covers this cluster's crate(s) "
            + ", ".join(missing or sorted(crates))
        )
        if colliding:
            reason += (
                "; the report(s) for " + ", ".join(colliding) + " name the same normalized "
                "crate identifier but a different crate directory, so a sibling crate's "
                "observation is not this cluster's observation"
            )
        else:
            reason += "; an observation of a sibling crate is not an observation of this one"
        return None, None, reason

    scope = set(closure.work_packages)
    unresolved = 0
    medium_plus = 0
    for crate in sorted(crates):
        identifier = callsite_crate_identifier(crate)
        if identifier is None:
            return None, None, (
                f"the crate directory {crate!r} has no usable Rust crate identifier"
            )
        owners_by_caller = callsite_owners_by_caller(identifier, manifests)
        packages_in_crate = callsite_work_packages_in_crate(identifier, manifests)
        sibling_packages = packages_in_crate - scope
        for _path, report in relevant:
            if report_dirs[_path] != crate:
                continue
            for callsite in report.get("callsites") or []:
                if not isinstance(callsite, dict) or not callsite_is_unresolved(callsite):
                    continue
                identity = callsite_caller_identity(callsite)
                label = (
                    f"{identity[0]}::{identity[1]}"
                    if identity is not None
                    else "<no readable caller role>"
                )
                if identity is None:
                    return None, None, (
                        f"a C_static unresolved call site in crate {crate!r} carries no readable "
                        "caller concept/method, so it can be attributed neither to this cluster nor "
                        "to a sibling in the same crate"
                    )
                owners = owners_by_caller.get(identity, set())
                in_scope = owners & scope
                out_of_scope = owners - scope
                if in_scope and out_of_scope:
                    return None, None, (
                        f"the unresolved caller {label} in crate {crate!r} is declared by this "
                        f"cluster's work package(s) {', '.join(sorted(in_scope))} AND by work "
                        f"package(s) {', '.join(sorted(out_of_scope))} outside it -- ownership is "
                        "ambiguous, so the call site cannot be attributed to either side"
                    )
                if out_of_scope:
                    # A sibling cluster's own unresolved site in the same
                    # crate. It is attributed, just not to this closure.
                    continue
                if not in_scope and sibling_packages:
                    return None, None, (
                        f"the unresolved caller {label} in crate {crate!r} matches no function "
                        "declared by any work package, and the crate also contains work "
                        f"package(s) {', '.join(sorted(sibling_packages))} outside this cluster -- "
                        "the call site cannot be attributed to this cluster or ruled out of its "
                        "scope"
                    )
                # `in_scope`, or the crate has no sibling package to
                # attribute it to. Count the site; never drop it.
                if collected is not None:
                    collected.append(
                        {
                            "crate_dir": crate,
                            "callsite": callsite,
                            "identity": identity,
                            "label": label,
                        }
                    )
                unresolved += 1
                if check_risk:
                    above = callsite_risk_at_or_above_medium(callsite)
                    if above is None:
                        return None, None, (
                            f"the unresolved caller {label} in crate {crate!r} has no readable "
                            "risk_tier, so its at-or-above-medium classification cannot be established"
                        )
                    if above:
                        medium_plus += 1
    return unresolved, medium_plus, ""


@dataclass
class CallsiteScopeObservation:
    """The cluster's unresolved C_static sites after a validated scope result
    has classified their callers.

    ``state`` is ``absent`` for a legacy workspace with no stored result,
    ``invalid`` when a result exists but cannot be reproduced, and
    ``validated`` when the result was recomputed from the current declaration,
    source and build. Only ``validated`` changes the count G14 applies; an
    invalid result is an error and a absent one keeps the pre-#220 conservative
    crate-wide count."""

    state: str
    unresolved: int | None
    medium_plus: int | None
    problem: str
    result_path: str | None = None
    result_sha256: str | None = None
    observations: list[dict] = field(default_factory=list)
    counts: dict = field(
        default_factory=lambda: {"in_scope": 0, "excluded": 0, "indeterminate": 0}
    )
    indeterminate: list[dict] = field(default_factory=list)
    uncertainty: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "state": self.state,
            "result": (
                {"path": self.result_path, "sha256": self.result_sha256}
                if self.result_path is not None
                else None
            ),
            "counts": dict(self.counts),
            "observations": [dict(record) for record in self.observations],
            "uncertainty": list(self.uncertainty),
        }


def _scope_display_path(workspace: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(workspace.resolve()).as_posix()
    except (OSError, ValueError):
        return str(path)


def load_cluster_scope_result(
    workspace: Path,
    cluster: str,
    descriptor: dict | None,
) -> tuple[dict | None, list[Finding], str, str | None, str | None]:
    """Load and RECOMPUTE a cluster's stored call-site scope result.

    A stored result is an observation, not an authority: its classifications
    are accepted only when ``scope_analysis.validate_scope_result`` reproduces
    them from the current promoted declaration, source and pinned build. The
    return value is ``(result, findings, state, path, sha256)``.

    ``state`` is ``absent`` when the cluster has no result at all -- legacy
    workspaces keep the conservative crate-wide C_static count. A present but
    unreadable, stale or altered result is ``invalid`` and produces an error:
    it is not silently ignored, because a result that cannot be trusted is
    missing evidence, not an absent optional file."""
    path = scope_analysis.result_path_for(workspace, cluster)
    if not path.is_file():
        return None, [], "absent", None, None
    display = _scope_display_path(workspace, path)
    try:
        digest = scope_analysis.sha256_file(path)
    except OSError as exc:
        return None, [
            Finding(
                "G14",
                cluster,
                f"the stored call-site scope result {display} cannot be read for hashing: {exc}",
            )
        ], "invalid", None, None
    try:
        result = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        return None, [
            Finding(
                "G14",
                cluster,
                f"the stored call-site scope result {display} is not readable JSON: {exc}",
            )
        ], "invalid", display, digest
    if not isinstance(result, dict):
        return None, [
            Finding(
                "G14",
                cluster,
                f"the stored call-site scope result {display} is not a JSON object",
            )
        ], "invalid", display, digest
    try:
        findings = scope_analysis.validate_scope_result(
            workspace, cluster, path, descriptor=descriptor
        )
    except Exception as exc:  # noqa: BLE001 -- a gate must report, not traceback
        return None, [
            Finding(
                "G14",
                cluster,
                f"the stored call-site scope result {display} could not be revalidated: {exc}",
            )
        ], "invalid", display, digest
    if findings:
        reasons = "; ".join(str(finding) for finding in findings)
        return None, [
            Finding(
                "G14",
                cluster,
                f"the stored call-site scope result {display} is not usable and cannot "
                f"establish any exclusion: {reasons}",
            )
        ], "invalid", display, digest
    return result, [], "validated", display, digest


def _scope_packages_by_crate(result: dict) -> dict[str, set[str]]:
    packages: dict[str, set[str]] = {}
    for package in result.get("packages") or []:
        if not isinstance(package, dict):
            continue
        crate_dir = canonical_crate_directory(package.get("crate_dir"))
        name = package.get("package")
        if crate_dir is not None and isinstance(name, str) and name:
            packages.setdefault(crate_dir, set()).add(name)
    return packages


def _scope_callers_by_role(result: dict) -> dict[tuple[str, str, str], list[dict]]:
    callers: dict[tuple[str, str, str], list[dict]] = {}
    for record in result.get("callers") or []:
        if not isinstance(record, dict):
            continue
        item = record.get("item")
        if not isinstance(item, dict):
            continue
        role = item.get("role")
        package = item.get("package")
        if not isinstance(role, dict) or not isinstance(package, str):
            continue
        concept, method = role.get("concept"), role.get("method")
        if not isinstance(concept, str) or not isinstance(method, str):
            continue
        callers.setdefault((package, concept, method), []).append(record)
    return callers


def _scope_caller_classification(
    crate_dir: str,
    identity: tuple[str, str],
    packages_by_crate: dict[str, set[str]],
    callers_by_role: dict[tuple[str, str, str], list[dict]],
) -> tuple[str, str, dict | None]:
    """Classify one C_static caller role against the validated scope result.

    A missing package mapping or caller record is ``indeterminate``, never
    ``outside``: the scope result covering a crate is not the same thing as
    the result having observed every item in it. Conflicting classifications
    across a crate's targets are likewise indeterminate rather than first-wins.
    """
    concept, method = identity
    label = f"{concept}::{method}"
    packages = packages_by_crate.get(crate_dir)
    if not packages:
        return (
            "indeterminate",
            f"the scope result covers no Cargo package in crate directory {crate_dir!r}",
            None,
        )
    records: list[dict] = []
    for package in sorted(packages):
        records.extend(callers_by_role.get((package, concept, method), []))
    if not records:
        return (
            "indeterminate",
            f"the scope result has no caller record for {label} in crate directory "
            f"{crate_dir!r}",
            None,
        )
    classifications = {
        record.get("classification") for record in records if isinstance(record, dict)
    }
    if len(classifications) != 1:
        return (
            "indeterminate",
            f"the scope result classifies caller {label} in crate directory {crate_dir!r} "
            f"differently across Cargo targets: {sorted(str(c) for c in classifications)}",
            None,
        )
    classification = classifications.pop()
    if classification not in scope_analysis.CLASSIFICATIONS:
        return (
            "indeterminate",
            f"the scope result has an unrecognized classification {classification!r} for "
            f"caller {label} in crate directory {crate_dir!r}",
            None,
        )
    record = records[0]
    reason = record.get("reason")
    evidence = record.get("evidence")
    return (
        str(classification),
        str(reason) if isinstance(reason, str) and reason else "no reason recorded",
        evidence if isinstance(evidence, dict) else None,
    )


def callsite_observation_with_scope(
    closure: Closure,
    manifests: dict[str, dict],
    reports: list[tuple[Path, dict]],
    invalid_crate_dirs: set[str],
    unattributable_invalid: bool,
    descriptor: dict | None,
    scope_result: dict,
    *,
    result_path: str | None,
    result_sha256: str | None,
) -> CallsiteScopeObservation:
    """Apply a validated scope result to the cluster's unresolved C_static
    sites (plan.md §8.6 step 4, chainlink #220).

    The crate-wide attribution from ``callsite_observation_for_closure`` is
    reused as the honest observation of which sites belong to this closure.
    The scope result then decides each caller: ``outside`` sites are justified
    exclusions, ``reachable`` sites stay subject to R1/G16's risk policy, and
    ``indeterminate`` sites are retained as their own blocker. A site whose
    caller the result never observed is indeterminate, not excluded.
    """
    collected: list[dict] = []
    _unresolved, _medium, problem = callsite_observation_for_closure(
        closure,
        manifests,
        reports,
        invalid_crate_dirs,
        unattributable_invalid,
        descriptor,
        collected=collected,
        check_risk=False,
    )
    observation = CallsiteScopeObservation(
        state="validated",
        unresolved=None if problem else 0,
        medium_plus=None if problem else 0,
        problem=problem,
        result_path=result_path,
        result_sha256=result_sha256,
        uncertainty=[
            str(reason)
            for reason in (scope_result.get("uncertainty") or [])
            if isinstance(reason, str)
        ],
    )
    if problem:
        return observation

    packages_by_crate = _scope_packages_by_crate(scope_result)
    callers_by_role = _scope_callers_by_role(scope_result)
    for entry in collected:
        crate_dir = entry["crate_dir"]
        identity = entry["identity"]
        callsite = entry["callsite"]
        classification, reason, evidence = _scope_caller_classification(
            crate_dir, identity, packages_by_crate, callers_by_role
        )
        record = {
            "callsite_id": callsite.get("callsite_id"),
            "caller": f"{identity[0]}::{identity[1]}",
            "crate_dir": crate_dir,
            "risk_tier": callsite.get("risk_tier"),
            "classification": classification,
            "reason": reason,
            "evidence": evidence,
        }
        observation.observations.append(record)
        if classification == scope_analysis.OUTSIDE:
            observation.counts["excluded"] += 1
            continue
        if classification == scope_analysis.INDETERMINATE:
            observation.counts["indeterminate"] += 1
            observation.indeterminate.append(record)
            continue
        observation.counts["in_scope"] += 1
        observation.unresolved += 1
        above = callsite_risk_at_or_above_medium(callsite)
        if above is None:
            observation.unresolved = None
            observation.medium_plus = None
            observation.problem = (
                f"the unresolved caller {identity[0]}::{identity[1]} in crate {crate_dir!r} "
                "is in scope but has no readable risk_tier, so its at-or-above-medium "
                "classification cannot be established"
            )
            return observation
        if above:
            observation.medium_plus += 1
    return observation


def generic_callees_verification(
    closure: Closure,
    reports: dict[str, dict],
    manifests: dict[str, dict],
    workspace: Path,
) -> tuple[bool, str]:
    """CG3's own question, answered from the artifact data or refused
    honestly (chainlink #86, derivation made sound in chainlink #93,
    scoped per cluster in chainlink #213): (verifiable, the reason it is
    not).

    `generic_callees_type_universal_or_creusot_owned` is not inferred
    from source call-site type information, which this pipeline does not
    carry (CG3, plan.md §3). Instead, artifacts establish either
    disjunct positively: Creusot ownership or type-universal deductive
    evidence from Creusot or Verus. Kani remains bounded per
    monomorphization. The pilot report behind #93 showed the 1.1.1 form
    establishing the condition from a proxy that read less than the claim:

      * the claim covers every generic callee the cluster can REACH, so
        the scan walks BOTH dependency edges: the obligation closure
        compute_closure follows, and every `depends_on` the manifests
        declare (depends_on_scope) -- not only the records of the work
        packages the closure profile's `work_packages` list happened to
        seed (issue legs C5: a Kani-owned work package reached only
        through `depends_on` used to read VERIFIED without its manifest
        or ledger ever being opened);
      * premise (a) is evaluated PER OBLIGATION, not per work package:
        every obligation and bridge in that scope has its own achieved
        record, and the verdict is withheld while any does not (issue
        leg B2 printed VERIFIED at the same moment the gate blocked the
        cluster for "recorded no achieved assurance"); and
      * verifier capability is a POSITIVE test, never "not visibly
        Kani": every achieved record in that scope's ledgers must be a
        Creusot or Verus deductive result, and every declared guarantee
        harness in that scope's manifests must map to one of those
        verifiers. Verus establishes the type-universal disjunct; Kani
        or an unknown verifier establishes neither.

    The scope is the CLUSTER'S OWN closure -- its work packages, the
    work packages their required guarantees reach, and what they declare
    in `depends_on` -- never every manifest in the workspace. Closure is
    a per-cluster property (plan.md §4), and a sibling cluster owned by
    another verifier in the same workspace is not evidence about this
    cluster's generic callees (chainlink #213: the workspace-wide scan
    forced every Creusot-only cluster in a mixed-verifier workspace down
    to harness-tested beside a Kani cluster it did not depend on). A
    `single_verifier_system: true` profile is honoured by evaluating
    exactly this closure; if the closure itself spans verifiers, the
    existing computed-vs-declared check reports the contract violation.

    Anything else -- a Kani or unknown result or harness in scope, an
    unrecorded obligation, a report that cannot be read, a declared
    `depends_on` resolving to no manifest -- is NOT verified and must
    never read as checked: the returned reason is exactly what the gate
    prints beside the gap it then requires a tracking record for. The
    claim stays relative to the artifacts this cluster's closure can
    name, never a workspace-wide or pipeline-wide one (plan.md §4)."""
    if not closure.work_packages:
        return False, "the closure itself contains no work package at all"

    reached, unresolved = depends_on_scope(closure, manifests)
    if unresolved:
        return False, (
            "a declared depends_on names "
            + ", ".join(sorted(unresolved))
            + ", which resolves to no schema-valid work-package manifest in this workspace -- a "
            "declared dependency the gate cannot read could hide bounded or unsupported evidence, "
            "so it fails closed rather than out of scope (CG3, chainlink #93/#172)"
        )

    scope = [*closure.work_packages, *reached]
    missing_reports = sorted(work_package for work_package in scope if work_package not in reports)
    if missing_reports:
        return False, (
            "no readable assurance report for "
            + ", ".join(missing_reports)
            + " (this verdict's scope is the closure AND its declared depends_on dependencies) -- "
            "evidence nobody wrote down cannot be ruled out as bounded or unsupported "
            "(CG3, chainlink #93/#172)"
        )

    # Premise (a), per obligation (chainlink #93): the closure used to
    # need only >=1 record PER WORK PACKAGE, so one surviving record
    # carried a verdict about obligations nothing was written down for.
    unrecorded: list[str] = []
    for work_package in scope:
        report = reports[work_package]
        done = manifests[work_package]["definition_of_done"]
        recorded = {entry["obligation_id"] for entry in report["obligation_records"]}
        for entry in done["provided_guarantees"]:
            if entry["obligation_id"] not in recorded:
                unrecorded.append(f"{work_package}:{entry['obligation_id']}")
        recorded_bridges = {entry["bridge_id"] for entry in report["bridge_records"]}
        for entry in done["required_preconditions_to_establish"]:
            if entry["bridge_id"] not in recorded_bridges:
                unrecorded.append(f"{work_package}:{entry['bridge_id']} (bridge)")
        if not (report["obligation_records"] or report["bridge_records"]):
            unrecorded.append(f"{work_package} (no achieved assurance record at all)")
    unrecorded.extend(
        f"{obligation} (required by {work_package}, provided by no work package in this workspace)"
        for work_package, obligation in closure.unsupported
    )
    if unrecorded:
        return False, (
            "no achieved assurance record for "
            + ", ".join(unrecorded)
            + " -- premise (a) is evaluated per obligation, not per work package (chainlink #93): "
            "until every obligation and bridge the closure and its declared dependencies cover has "
            "a recorded achievement, a Kani result nobody wrote down cannot be ruled out (CG3)"
        )

    # Ownership, read positively from every work-package artifact IN
    # THIS CLUSTER'S CLOSURE SCOPE -- manifests and ledgers alike.
    # chainlink #213: the scope is the closure plus its declared
    # depends_on dependencies, NOT every manifest in the workspace. A
    # sibling cluster owned by another verifier is a separate closure
    # (plan.md §4), and letting it decide this cluster's CG3 verdict made
    # any mixed-verifier workspace force a deductive single-verifier
    # cluster down to harness-tested. Anything this cluster actually
    # reaches is still here through compute_closure's required-guarantee
    # walk or depends_on_scope's declared edges, so #93's soundness legs
    # are preserved.
    validator = load_assurance_report_validator()
    kinds: set[str] = set()
    offending: list[str] = []
    unreadable: list[str] = []
    for work_package in sorted(scope):
        report = reports.get(work_package)
        if report is None:
            emit = manifests[work_package]["report"]["emit"]
            path = (workspace / emit).resolve()
            if not path.is_file():
                continue  # nothing recorded; the declared harness below still speaks for it
            try:
                data = json.loads(path.read_text())
            except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                unreadable.append(work_package)
                continue
            if (
                not isinstance(data, dict)
                or list(validator.iter_errors(data))
                or data.get("work_package") != work_package
            ):
                unreadable.append(work_package)
                continue
            report = data
        for entry in report["obligation_records"] + report["bridge_records"]:
            label = entry.get("obligation_id") or entry.get("bridge_id", "?")
            record = entry.get("record")
            evidence = record.get("evidence") if isinstance(record, dict) else None
            kind = evidence.get("kind") if isinstance(evidence, dict) else None
            kind = kind if isinstance(kind, str) else f"<unreadable kind {kind!r}>"
            kinds.add(kind)
            if kind not in DEDUCTIVE_EVIDENCE_KINDS:
                offending.append(f"{work_package}:{label} ({kind})")
    if unreadable:
        return False, (
            "the assurance report of "
            + ", ".join(sorted(unreadable))
            + " sits at its manifest's own report.emit path but cannot be read as a schema-valid "
            "report -- records this gate cannot read cannot be ruled out Kani-owned "
            "(CG3, chainlink #93)"
        )
    if offending:
        return False, (
            "the closure's own achieved records include bounded or unsupported "
            "results "
            f"{sorted(k for k in kinds if k not in DEDUCTIVE_EVIDENCE_KINDS)!r} at "
            + ", ".join(offending)
            + " -- CG3 is established positively by Creusot or Verus deductive evidence; Kani "
            "verifies generics per monomorphization and cannot establish either disjunct "
            "(CG3, plan.md §3, chainlink #93/#213)"
        )

    non_deductive_harnesses = [
        f"{work_package}:{entry['obligation_id']} (harness {entry.get('harness')!r})"
        for work_package in sorted(scope)
        for entry in manifests[work_package]["definition_of_done"]["provided_guarantees"]
        if not isinstance(entry.get("harness"), str)
        or verifier_for_manifest_harness(entry["harness"]) not in ("creusot", "verus")
    ]
    if non_deductive_harnesses:
        return False, (
            "the closure scope's work-package manifests declare a bounded or unsupported "
            "guarantee harness at "
            + ", ".join(non_deductive_harnesses)
            + " -- only positively classified Creusot or Verus guarantees establish CG3; Kani "
            "is per-monomorphization and an unmapped name establishes no verifier capability "
            "(CG3, plan.md §3, chainlink #93/#172)"
        )
    return True, ""


def recompute_conditions(
    closure: Closure,
    reports: dict[str, dict],
    bridges_pairwise: bool,
    assumptions_within_policy: bool,
    unresolved_at_or_above_medium_count: int | None,
    has_cycle: bool,
    all_cycles_discharged: bool,
    *,
    manifests: dict[str, dict],
    workspace: Path,
) -> dict[str, object]:
    """Every condition this gate can compute, computed.

    The other six conditions are computed from the closure and its
    observations exactly as before. The seventh,
    generic_callees_type_universal_or_creusot_owned (CG3), is computed
    only when THIS CLUSTER'S closure artifacts determine it --
    generic_callees_verification walks the closure AND its declared
    `depends_on` dependencies per obligation, and every manifest and
    assurance ledger in that scope for Creusot/Verus deductive evidence
    and harnesses
    (chainlink #93, scoped per cluster in chainlink #213) -- and
    otherwise stays OUT of this dict with its
    refusal reason under `_cg3_unverified`: an unverifiable condition is
    a capability gap gate_cluster reports and demands a tracking record
    for (chainlink #86), never a checked one -- and
    check_declared_conditions skips keys that are absent, so a
    declaration the artifacts cannot speak to is never refuted by
    silence either. Silence accepted a false `true` before #86; it must
    not start rejecting an honest one now."""
    kinds, verifiers = observed_verifiers(closure, reports)
    computed: dict[str, object] = {
        "single_verifier_system": len(verifiers) <= 1,
        "protocol_class_all_pairwise": bridges_pairwise,
        "transitive_assumptions_within_policy": assumptions_within_policy,
        "scc_wellfoundedness_discharged": (all_cycles_discharged if has_cycle else "not-applicable"),
    }
    if len(verifiers) == 1:
        computed["owning_verifier"] = next(iter(verifiers))
    elif not verifiers and kinds:
        computed["owning_verifier"] = VERIFIER_FREE_OWNER
    if unresolved_at_or_above_medium_count is not None:
        computed["unresolved_indirect_calls_at_or_above_medium"] = unresolved_at_or_above_medium_count
    verifiable, reason = generic_callees_verification(closure, reports, manifests, workspace)
    if verifiable:
        computed[GENERIC_CALLEES_CONDITION] = True
    else:
        computed["_cg3_unverified"] = reason
    computed["_evidence_kinds"] = sorted(kinds)
    return computed


def check_declared_conditions(profile: dict, computed: dict) -> list[Finding]:
    """Declared bits are claims to check, not inputs to trust -- the same
    discipline G1b applies to computed eligibility in I, and a
    disagreement is rejected in both directions.

    A mis-declared bit is NEVER excusable by a degradation record: the
    record excuses a condition that genuinely fails, and a profile
    asserting something untrue of its own closure is a different kind of
    wrong."""
    findings: list[Finding] = []
    declared = profile["conditions"]
    for key in CONDITION_KEYS:
        if key not in computed:
            continue
        if declared[key] != computed[key]:
            findings.append(
                Finding(
                    "G17", profile["cluster"],
                    f"conditions.{key} is declared as {declared[key]!r} but the computed closure "
                    f"says {computed[key]!r} -- conditions are recomputed, never stored-and-trusted",
                )
            )
    return findings


def check_closure_kind(profile: dict, computed: dict) -> list[Finding]:
    """G17's first clause against the CLOSURE, not just the profile's own
    two fields (validate_closure.py already checks those against each
    other): a profile may declare owning_verifier: creusot and
    closure_kind: deductive perfectly consistently while its closure
    contains a Kani result three hops down.

    `partial` (chainlink #85) deliberately has no branch here. The two
    uniform kinds are claims about EVERY obligation in the closure, so
    evidence kinds can refute one (a Kani result anywhere makes
    `deductive` false) or under-claim the other (`bounded` over an
    all-deductive closure hides that it could close deductively).
    `partial` is the opposite declaration -- only part of the closure is
    verified -- so it claims strictly less than either uniform kind and
    no evidence-kind combination can over-claim through it; and whether
    it is justified is a coverage question (which obligations lack
    records), which this function cannot answer from kinds and whose
    answer is already emitted by the missing-record findings that own
    it. A `partial` profile is therefore reported as declared
    (ClusterOutcome.summary()) and policed everywhere else exactly like
    any other kind."""
    kinds = set(computed.get("_evidence_kinds") or [])
    external_kinds = sorted(kind for kind in kinds if is_external_evidence_kind(kind))
    findings: list[Finding] = []
    declared_owner = (profile.get("conditions") or {}).get("owning_verifier")
    if declared_owner == VERIFIER_FREE_OWNER and profile["closure_kind"] != "partial":
        findings.append(
            Finding(
                "G17", profile["cluster"],
                f"conditions.owning_verifier is 'none' but closure_kind is "
                f"{profile['closure_kind']!r} -- a verifier-free closure is only ever partial "
                "(deductive/bounded require a verifier owner)",
            )
        )
    non_external_kinds = sorted(
        kind for kind in kinds if not is_external_evidence_kind(kind)
    )
    if declared_owner == VERIFIER_FREE_OWNER and non_external_kinds:
        findings.append(
            Finding(
                "G17", profile["cluster"],
                f"closure profile declares owning_verifier 'none' but the closure contains "
                f"verifier evidence {non_external_kinds!r} -- a verifier-free profile cannot "
                "rest on verifier-owned records",
            )
        )
    if external_kinds and profile["closure_kind"] in ("deductive", "bounded"):
        findings.append(
            Finding(
                "G17", profile["cluster"],
                f"closure_kind is {profile['closure_kind']!r} but the transitive closure contains "
                f"external evidence {external_kinds!r} -- external observations are statistical "
                "or observational, neither deductive nor bounded-exhaustive, so a uniform "
                "deductive/bounded claim over this closure is not supported; declare "
                "closure_kind 'partial' instead (chainlink #171)",
            )
        )
    if profile["closure_kind"] == "deductive" and (kinds & BOUNDED_EVIDENCE_KINDS):
        findings.append(
            Finding(
                "G17", profile["cluster"],
                f"closure_kind is 'deductive' but the transitive closure contains "
                f"{sorted(kinds & BOUNDED_EVIDENCE_KINDS)!r} -- a bounded result anywhere in the "
                "closure makes the cluster's guarantee bounded (plan.md §4)",
            )
        )
    if (
        profile["closure_kind"] == "bounded"
        and kinds
        and not (kinds & BOUNDED_EVIDENCE_KINDS)
        and not external_kinds
    ):
        findings.append(
            Finding(
                "G17", profile["cluster"],
                f"closure_kind is 'bounded' but every result in the closure is deductive "
                f"({sorted(kinds)!r}) -- under-claiming is still a mis-declared profile, and hides "
                "that the cluster could close deductively",
                severity="info",
            )
        )
    return findings


@dataclass
class ClusterOutcome:
    cluster: str
    status: str  # "closes" | "degraded" | "blocked"
    closure_kind: str
    work_packages: int
    obligations: int
    provided_obligation_count: int
    required_obligation_count: int
    evaluated_obligation_count: int
    required_bridge_count: int
    evaluated_bridge_record_count: int
    cycles: list[list[str]]
    findings: list[Finding]
    work_package_ids: list[str] = field(default_factory=list)
    provided_obligation_scope: list[dict] = field(default_factory=list)
    required_obligation_scope: list[dict] = field(default_factory=list)
    evaluated_obligation_records: list[dict] = field(default_factory=list)
    required_bridge_scope: list[dict] = field(default_factory=list)
    evaluated_bridge_records: list[dict] = field(default_factory=list)
    rechecked_proof_artifacts: list[dict] = field(default_factory=list)
    expected_obligations: list[str] | None = None
    missing_expected_obligations: list[str] = field(default_factory=list)
    unexpected_obligations: list[str] = field(default_factory=list)
    scope_reductions: list[dict] = field(default_factory=list)
    scope_reduced_obligations: list[str] = field(default_factory=list)
    scope_reduced_functions: list[str] = field(default_factory=list)
    degradation_ceiling: str | None = None
    degraded_conditions: tuple[str, ...] = ()
    degradation_targets: tuple[str, ...] = ()
    callsite_scope: dict = field(
        default_factory=lambda: {
            "state": "absent",
            "result": None,
            "counts": {"in_scope": 0, "excluded": 0, "indeterminate": 0},
            "observations": [],
            "uncertainty": [],
        }
    )

    def _callsite_scope_note(self) -> str:
        state = self.callsite_scope.get("state")
        if state == "validated":
            counts = self.callsite_scope.get("counts") or {}
            return (
                f"; call-site scope: {counts.get('in_scope', 0)} in scope, "
                f"{counts.get('excluded', 0)} excluded with evidence, "
                f"{counts.get('indeterminate', 0)} indeterminate"
            )
        if state == "invalid":
            return "; call-site scope evidence is present but not usable"
        return ""

    def scope_reduction_members(self) -> list[str]:
        """The named members of every active region this cluster sees.

        A region may name a function or an obligation; both are kept (and
        counted) so a function-only reduction cannot silently read as
        zero. They are never assurance records."""
        return sorted(
            set(self.scope_reduced_obligations) | set(self.scope_reduced_functions)
        )

    def _scope_reduction_note(self, *, released: bool) -> str:
        members = self.scope_reduction_members()
        if not members:
            return ""
        details = "; ".join(
            f"{item['reduction_id']}: verifier={item['verifier']} "
            f"tool_version={item['tool_version']} "
            f"capability_gap={item['capability_gap']}"
            for item in self.scope_reductions
        )
        count = len(members)
        label = "obligation" if count == 1 else "obligations"
        prefix = (
            f"closed with {count} scope-reduced {label}"
            if released
            else f"{count} scope-reduced {label} {'remains' if count == 1 else 'remain'}"
        )
        return (
            f"; {prefix} ({', '.join(members)}) under {details}"
        )

    def summary(self) -> str:
        scope_note = (
            "; no obligation or bridge scope declared"
            if self.obligations == 0 and self.required_bridge_count == 0
            else ""
        )
        counts = (
            f"{self.obligations} unique scoped obligation(s) "
            f"(provided={self.provided_obligation_count}, required={self.required_obligation_count}, "
            f"evaluated={self.evaluated_obligation_count}), "
            f"{self.required_bridge_count} required bridge(s), "
            f"{self.evaluated_bridge_record_count} bridge record(s) evaluated"
        )
        scope_pin_note = (
            "expected obligation scope=not declared"
            if self.expected_obligations is None
            else f"expected obligation scope={len(self.expected_obligations)} ID(s) declared"
        )
        if self.status == "closes":
            return (
                f"cluster {self.cluster!r} closes: closure_kind={self.closure_kind}, "
                f"{self.work_packages} work package(s), {counts}, "
                f"{len(self.cycles)} cycle(s) discharged; {scope_pin_note}{scope_note}"
                f"{self._callsite_scope_note()}"
            )
        if self.status == "degraded":
            ceiling = (
                f" under accepted ceiling={self.degradation_ceiling!r}"
                if self.degradation_ceiling is not None
                else " under an accepted degradation record"
            )
            conditions = (
                f" for {', '.join(self.degraded_conditions)}"
                if self.degraded_conditions
                else ""
            )
            return (
                f"cluster {self.cluster!r} does NOT close: degraded{ceiling}{conditions} "
                f"(declared closure_kind={self.closure_kind!r}); {counts}; "
                f"{scope_pin_note}{scope_note}"
                f"{self._scope_reduction_note(released=True)}"
                f"{self._callsite_scope_note()}"
            )
        return (
            f"cluster {self.cluster!r} is BLOCKED: closure not established; "
            f"{counts}; {scope_pin_note}{scope_note}"
            f"{self._scope_reduction_note(released=False)}"
            f"{self._callsite_scope_note()}"
        )

    def as_dict(self) -> dict:
        """Versioned-data ingredients for the public `gate-g14 --json`
        result. IDs and records come only from this cluster's manifest and
        report scope; the output never scans proof directories for
        additional expected obligations."""
        if self.expected_obligations is None:
            expected_scope = {"state": "unpinned", "obligation_ids": [], "missing": [], "unexpected": []}
        else:
            expected_scope = {
                "state": "matched" if not (self.missing_expected_obligations or self.unexpected_obligations) else "mismatch",
                "obligation_ids": list(self.expected_obligations),
                "missing": list(self.missing_expected_obligations),
                "unexpected": list(self.unexpected_obligations),
            }
        if self.obligations == 0:
            scope_kind = "bridge-only" if self.required_bridge_count else "empty"
        elif self.required_bridge_count:
            scope_kind = "obligations-and-bridges"
        else:
            scope_kind = "obligations-only"
        return {
            "cluster": self.cluster,
            "status": self.status,
            "closure_kind": self.closure_kind,
            "work_packages": list(self.work_package_ids),
            "scope": {
                "kind": scope_kind,
                "counts": {
                    "work_packages": self.work_packages,
                    "unique_obligations": self.obligations,
                    "provided_obligations": self.provided_obligation_count,
                    "required_obligations": self.required_obligation_count,
                    "evaluated_obligations": self.evaluated_obligation_count,
                    "required_bridges": self.required_bridge_count,
                    "evaluated_bridge_records": self.evaluated_bridge_record_count,
                },
                "provided_obligations": list(self.provided_obligation_scope),
                "required_obligations": list(self.required_obligation_scope),
                "expected_obligations": expected_scope,
                "scope_reduced_obligations": list(self.scope_reduced_obligations),
                "scope_reduced_functions": list(self.scope_reduced_functions),
            },
            "scope_reductions": [dict(item) for item in self.scope_reductions],
            "callsite_scope": {
                "state": self.callsite_scope.get("state", "absent"),
                "result": self.callsite_scope.get("result"),
                "counts": dict(self.callsite_scope.get("counts") or {}),
                "observations": list(self.callsite_scope.get("observations") or []),
                "uncertainty": list(self.callsite_scope.get("uncertainty") or []),
            },
            "evaluated_obligation_records": list(self.evaluated_obligation_records),
            "required_bridges": list(self.required_bridge_scope),
            "evaluated_bridge_records": list(self.evaluated_bridge_records),
            "rechecked_proof_artifacts": list(self.rechecked_proof_artifacts),
            "cycles": [list(component) for component in self.cycles],
            "degradation": {
                "ceiling": self.degradation_ceiling,
                "conditions": list(self.degraded_conditions),
                "affected_edges": list(self.degradation_targets),
            },
            "findings": [
                {
                    "gate": finding.gate,
                    "subject": finding.subject,
                    "reason": finding.reason,
                    "severity": finding.severity,
                    "condition": finding.condition,
                }
                for finding in self.findings
            ],
        }


def check_degradation_provenance(
    workspace: Path,
    cluster: str,
    degradation: tuple[Path, dict] | None,
    descriptor: dict | None,
) -> tuple[list[Finding], dict | None]:
    """chainlink #97, the gate side of #96: a degradation record may
    excuse a closure condition only once its own acceptance is
    provenanced and ruled on.

    #94's pilot finding was that this gate's release route --
    "released under an accepted degradation record" -- consulted
    neither the approval audit log nor a human-ruling log, so a
    hand-written record whose `review` block named a reviewer who never
    reviewed anything released a cluster exactly as a genuinely
    reviewed one would, at exit 0, calling it *accepted*. The two
    shared checks that close that are chainlink #96's
    (degradation_review.degradation_record_gaps): the record's review
    block must match an entry the sanctioned approve path appended to
    this workspace's ci/results/review_log.jsonl, and a `ratified`
    human ruling must cover the record's EXACT current bytes in
    ci/results/human_rulings.jsonl. Both are reused rather than
    re-derived, which is also what keeps the two gates agreeing: the
    ruling's hash is compute_artifact_manifest()'s, the same routine
    `record-ruling` writes with, so ratify-then-edit-one-byte stops
    covering the record exactly as it already does for a promotion's
    artifact set (chainlink #82).

    Returns (findings, accepted_record). `accepted_record` is the
    record itself when it passes BOTH checks and `None` when it does
    not -- and the caller passes that `None` to apply_degradation(), so
    a record that cannot prove its own acceptance excuses nothing at
    all. That is deliberately stronger than merely appending an error:
    an unprovenanced record would otherwise still downgrade the very
    findings it names to "degraded", and the gate would print a
    cluster as released under an accepted degradation record while also
    printing that the record was never accepted. Every finding here is
    UNTAGGED (`condition=None`) for the same reason -- a record cannot
    name its own provenance gap in `failed_conditions`, whose vocabulary
    is closure CONDITION keys only, and must not be able to excuse it.

    A workspace with no degradation record returns ([], None) and is
    entirely unaffected: there is nothing to release under. Both log
    paths are workspace-scoped and shared with the writers
    (review_checkpoint.review_log_path / ruling_log_path), so the gate
    can never be pointed at a different log than `approve` and
    `record-ruling` write to -- the cwd-relative lesson #45 and #82
    already learned twice in this pipeline."""
    if degradation is None:
        return [], None
    record_path, record = degradation

    # Local import, and NOT the acyclic graph chainlink #96 predicted for
    # this edge: generate_promotion_receipt imports validate_promotion_
    # receipt, which imports generate_feature_ledger, which imports THIS
    # module for load_assurance_report_validator -- so reaching
    # degradation_review from gate_g14's top level closes a real cycle
    # (gate_g14 -> degradation_review -> generate_promotion_receipt ->
    # validate_promotion_receipt -> generate_feature_ledger -> gate_g14)
    # and raises ImportError on a partially initialized module. Resolved
    # here, after both modules are initialized, exactly as
    # check_record_certificates() above resolves its record_assurance
    # half for the same reason.
    from degradation_review import degradation_record_gaps  # noqa: E402
    from generate_promotion_receipt import ruling_log_path  # noqa: E402

    gaps = degradation_record_gaps(
        workspace,
        record_path,
        record,
        review_log_path(workspace),
        ruling_log_path(workspace),
        descriptor,
    )
    if not gaps:
        return [], record

    relative = record_path
    try:
        relative = record_path.resolve().relative_to(workspace.resolve())
    except ValueError:
        pass  # outside the workspace: print the absolute path rather than a wrong relative one
    # ONE finding carrying every gap, not one per gap: both checks have to
    # be fixed before the record counts, and repeating the shared "why" and
    # the shared remedy paragraph once per gap buried the cluster's actual
    # closure findings under the same paragraph three times.
    listed = "; ".join(gaps)
    return [
        Finding(
            "G14",
            f"{cluster} ({relative})",
            "this cluster's degradation record cannot be acted on, so it excuses nothing and the "
            f"cluster stays blocked: {listed}. Nothing about a `review` block distinguishes one the "
            "sanctioned approve path wrote from one typed into the file by hand, and a record no "
            "human ruled on covers no ceiling -- `accept-promotion` already gates both of these on "
            "the artifacts it promotes (chainlink #82), and this gate now gates them on the record "
            "that releases a cluster (chainlink #96/#97). Stage the record first -- `ligature draft` "
            "writes the `<target>.json.draft` that `approve` promotes (chainlink #98); writing the "
            "target path directly leaves no draft to approve, so there is nothing for `approve` to "
            "attach its review block to -- then record the review through `ligature approve` and "
            "the ruling through `ligature record-ruling --reviewer <name> --verdict ratified "
            "--artifact <path>`. Re-run the ruling after ANY edit to the record: it is pinned to "
            "the record's exact bytes.",
        )
    ], None


@dataclass
class ScopedTargetEligibility:
    """The targets a cluster's own cross-references actually reach.

    ``workspace_index`` is the full set of real artifacts, kept only so a
    diagnostic can distinguish "does not exist" from "exists, but belongs
    to a sibling cluster". ``gaps`` names an in-scope reference that does
    not resolve to a valid artifact, and ``ambiguous`` names an id that
    cannot be tied to exactly one artifact. None of these invent a target
    or an edge; a finding is the whole response to any of them."""

    index: TargetIndex
    workspace_index: TargetIndex
    associations: dict[str, str] = field(default_factory=dict)
    gaps: dict[str, str] = field(default_factory=dict)
    ambiguous: dict[str, str] = field(default_factory=dict)


def _declared_obligation_ids(
    manifests: dict[str, dict], work_packages: set[str] | None = None
) -> frozenset[str]:
    """Obligation ids declared by the given (or every) validated
    work-package manifest. Kept separate from the structural loader in
    degradation_targets so the gate reuses the manifests it already
    validated rather than re-reading ci/manifest."""
    found: set[str] = set()
    for work_package, manifest in manifests.items():
        if work_packages is not None and work_package not in work_packages:
            continue
        done = manifest.get("definition_of_done")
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


def _scope_obligation_ids(scope: Closure, manifests: dict[str, dict]) -> frozenset[str]:
    """The obligation ids declared by the manifests a cluster's scope
    actually reaches -- the set a cluster-local degradation may locate
    its shortfall on."""
    return _declared_obligation_ids(manifests, set(scope.work_packages))


def _boundary_identity_collisions(
    workspace: Path, descriptor: dict | None
) -> tuple[set[str], dict[str, set[str]]]:
    """Boundary ids that cannot identify exactly one contract.

    ``load_boundaries_by_id`` already refuses duplicate candidates inside
    one canonical _boundaries directory, but it is called once per crate;
    the gate's own ``_boundary_contracts_for`` then merges crates with
    first-wins. For a degradation target that is not good enough: the
    record is a human's claim about one located artifact, so an id two
    crates both declare cannot be associated with either. Reported, never
    silently resolved from whichever crate happened to load first."""
    duplicates: set[str] = set()
    crates_by_id: dict[str, set[str]] = {}
    if descriptor is None:
        return duplicates, crates_by_id
    for crate in descriptor.get("crates", []):
        specs_search_root = workspace / crate.get("specs_search_root", "")
        try:
            lookup = load_boundaries_by_id(
                boundary_dir_for(crate, workspace), specs_search_root, workspace
            )
        except (OSError, ValueError):
            continue
        duplicates.update(lookup.duplicate_ids)
        crate_dir = crate.get("crate_dir")
        label = crate_dir if isinstance(crate_dir, str) else "<unnamed crate>"
        for boundary_id in lookup:
            crates_by_id.setdefault(boundary_id, set()).add(label)
    return duplicates, crates_by_id


def _scoped_target_eligibility(
    workspace: Path,
    scope: Closure,
    manifests: dict[str, dict],
    bridges: dict[str, dict],
    descriptor: dict | None,
) -> ScopedTargetEligibility:
    """Derive boundary and bridge targets from THIS cluster's own
    cross-references, not from every artifact in the workspace.

    The association rules are the ones the rest of the gate already uses:

      * a **bridge** belongs to the scope when an in-scope work package's
        ``required_preconditions_to_establish[].bridge_id`` names it --
        the manifest's own dependency edge, the same one
        ``check_bridges`` evaluates;
      * a **boundary** belongs when such a bridge names it as its own
        ``boundary_id`` (G2's cross-reference), or when an in-scope
        manifest's ``trusted_assumptions[].assumption_ref.boundary_id``
        names it (the same link ``declared_assumption_locations`` reads);
      * an **obligation** belongs when an in-scope manifest declares it.

    The scope already includes both dependency edges -- the transitive
    required-guarantee closure and the manifests reached through
    ``depends_on`` -- so a legitimate dependency's bridge/boundary stays
    eligible while a sibling cluster's does not. A reference that points
    at no valid artifact, or an id declared by more than one crate, is
    recorded as a gap/ambiguity and fails closed at resolution time."""
    ambiguous: dict[str, str] = {}
    if descriptor is not None:
        contracts = _boundary_contracts_for(workspace, descriptor)
        valid_boundary_ids = frozenset(contracts)
        duplicate_ids, crates_by_id = _boundary_identity_collisions(workspace, descriptor)
        for boundary_id in sorted(duplicate_ids):
            ambiguous[f"boundary:{boundary_id}"] = (
                f"boundary {boundary_id!r} has more than one candidate contract in one "
                "canonical _boundaries/ directory, so a degradation cannot identify which "
                "artifact it means"
            )
        for boundary_id, crates in sorted(crates_by_id.items()):
            if len(crates) > 1:
                ambiguous[f"boundary:{boundary_id}"] = (
                    f"boundary {boundary_id!r} is declared by valid contracts in more than one "
                    f"crate ({', '.join(sorted(crates))}); boundary_id is not unique here, so a "
                    "degradation cannot associate the target with exactly one artifact"
                )
    else:
        # No descriptor means no per-crate validated lookup, but that is
        # not a licence to fall back to every artifact in the workspace:
        # the cluster-scoped association below is what stops a sibling
        # target releasing this cluster. The structural index supplies
        # existence, and duplicate canonical files still fail closed.
        structural_index = discover_target_index(workspace)
        valid_boundary_ids = structural_index.boundary_ids
        duplicate_ids = set()
        crates_by_id: dict[str, set[str]] = {}
        for boundary_id, paths in discover_boundary_identity_collisions(workspace).items():
            ambiguous[f"boundary:{boundary_id}"] = (
                f"boundary {boundary_id!r} is declared by more than one canonical boundary "
                f"contract ({', '.join(paths)}); boundary_id does not identify exactly one "
                "artifact, so a degradation cannot associate the target"
            )

    eligible_boundaries: set[str] = set()
    eligible_bridges: set[str] = set()
    associations: dict[str, str] = {}
    gaps: dict[str, str] = {}

    for work_package in sorted(set(scope.work_packages)):
        manifest = manifests.get(work_package)
        if not isinstance(manifest, dict):
            continue
        done = manifest.get("definition_of_done")
        if not isinstance(done, dict):
            continue

        for requirement in done.get("required_preconditions_to_establish") or []:
            if not isinstance(requirement, dict):
                continue
            bridge_id = requirement.get("bridge_id")
            if not isinstance(bridge_id, str) or not bridge_id:
                continue
            bridge_identity = f"bridge:{bridge_id}"
            spec = bridges.get(bridge_id)
            if not isinstance(spec, dict):
                gaps.setdefault(
                    bridge_identity,
                    f"{work_package}.definition_of_done.required_preconditions_to_establish[] "
                    f"names bridge {bridge_id!r}, but no valid bridge specification resolves it "
                    "in this workspace",
                )
                continue
            eligible_bridges.add(bridge_id)
            associations.setdefault(
                bridge_identity,
                f"{work_package}.required_preconditions_to_establish[]",
            )
            boundary_id = spec.get("boundary_id")
            if not isinstance(boundary_id, str) or not boundary_id:
                continue
            boundary_identity = f"boundary:{boundary_id}"
            if boundary_identity in ambiguous:
                continue
            if boundary_id in valid_boundary_ids:
                eligible_boundaries.add(boundary_id)
                associations.setdefault(
                    boundary_identity,
                    f"{work_package}.required_preconditions_to_establish[] -> bridge:{bridge_id}",
                )
            else:
                gaps.setdefault(
                    boundary_identity,
                    f"{work_package}.definition_of_done.required_preconditions_to_establish[] "
                    f"-> bridge {bridge_id!r} names boundary {boundary_id!r}, but no valid "
                    "boundary contract resolves it in this workspace",
                )

        for entry in done.get("trusted_assumptions") or []:
            if not isinstance(entry, dict):
                continue
            ref = entry.get("assumption_ref")
            if not isinstance(ref, dict):
                continue
            boundary_id = ref.get("boundary_id")
            if not isinstance(boundary_id, str) or not boundary_id:
                continue
            boundary_identity = f"boundary:{boundary_id}"
            if boundary_identity in ambiguous:
                continue
            if boundary_id in valid_boundary_ids:
                eligible_boundaries.add(boundary_id)
                associations.setdefault(
                    boundary_identity,
                    f"{work_package}.trusted_assumptions[]",
                )
            else:
                gaps.setdefault(
                    boundary_identity,
                    f"{work_package}.definition_of_done.trusted_assumptions[] names boundary "
                    f"{boundary_id!r}, but no valid boundary contract resolves it in this "
                    "workspace",
                )

    if descriptor is not None:
        workspace_boundary_ids = frozenset(
            set(contracts) | duplicate_ids | set(crates_by_id)
        )
        workspace_bridge_ids = frozenset(bridges)
    else:
        structural_index = discover_target_index(workspace)
        workspace_boundary_ids = frozenset(
            set(structural_index.boundary_ids) | duplicate_ids
        )
        # The caller's validated bridge map is the resolvable set; the
        # structural scan is only for diagnostics ("real but invalid"
        # rather than "does not exist").
        workspace_bridge_ids = frozenset(
            set(structural_index.bridge_ids) | set(bridges)
        )
    workspace_index = TargetIndex(
        boundary_ids=workspace_boundary_ids,
        bridge_ids=workspace_bridge_ids,
        obligation_ids=_declared_obligation_ids(manifests),
    )
    index = TargetIndex(
        boundary_ids=frozenset(eligible_boundaries),
        bridge_ids=frozenset(eligible_bridges),
        obligation_ids=_scope_obligation_ids(scope, manifests),
    )
    return ScopedTargetEligibility(
        index=index,
        workspace_index=workspace_index,
        associations=associations,
        gaps=gaps,
        ambiguous=ambiguous,
    )


def check_degradation_targets(
    workspace: Path,
    cluster: str,
    record: dict | None,
    scope: Closure,
    manifests: dict[str, dict],
    bridges: dict[str, dict],
    descriptor: dict | None,
) -> list[Finding]:
    """chainlink #253/#254: every `affected_edges` entry must resolve to a
    real, usable target that THIS cluster actually reaches.

    The canonical loader already refuses an id that names no artifact at
    all. This gate-side pass is stricter: boundaries and bridges come
    from the same validated lookups the gate uses for every other
    cross-reference, and -- chainlink #254 -- they must be tied to this
    cluster's closure and dependency-reached scope by an established
    cross-reference. A valid boundary or bridge that belongs only to a
    sibling cluster is not a located target here, however real it is;
    obligations are likewise limited to manifests in scope. Without a
    descriptor the structural index only establishes that an artifact
    exists: the same association rules still decide eligibility, so a
    sibling target is refused on that path too (chainlink #255). That is
    the representation a cluster-local CG3 gap with no boundary or bridge
    uses instead of an invented edge.

    The findings are untagged. A target defect is not a closure
    condition, so no `failed_conditions` entry can excuse it; the caller
    passes `None` to apply_degradation() when these fire, exactly as it
    does for an unprovenanced record."""
    if record is None:
        return []

    # The scoping rule is the same with or without a descriptor. A
    # descriptor supplies the validated per-crate boundary/bridge lookup;
    # without one, the structural index supplies existence and the same
    # manifest/cluster cross-references still decide association, so a
    # sibling-only target is refused either way.
    eligibility = _scoped_target_eligibility(
        workspace, scope, manifests, bridges, descriptor
    )
    index = eligibility.index
    workspace_index = eligibility.workspace_index
    gaps = eligibility.gaps
    ambiguous = eligibility.ambiguous

    _, problems = resolve_affected_edges(
        record.get("affected_edges"),
        index,
        workspace_index=workspace_index,
        scope_label=f"cluster {cluster!r}",
        association_gaps=gaps,
        ambiguous_targets=ambiguous,
    )
    return [
        Finding(
            "G14",
            cluster,
            "this cluster's degradation record does not locate its shortfall in a real target in "
            f"this cluster's own scope, so it excuses nothing and the cluster stays blocked: "
            f"{problem}. A cluster-local gap with no boundary or bridge uses an obligation "
            "declared by a work package in its own closure scope (for example "
            "'obligation:BoundedScanners.C001'); never invent an edge (chainlink #253/#254).",
        )
        for problem in problems
    ]


def apply_degradation(findings: list[Finding], degradation: dict | None) -> list[Finding]:
    """A degradation record downgrades exactly the findings tagged with a
    condition it names -- and nothing else. Untagged findings (an
    unsatisfied requirement, an unsupported dependency, a missing
    record, a mis-declared bit) keep their severity with a record
    present, because `failed_conditions` can only name closure
    conditions: there is no vocabulary in which a human accepts "the
    proof is missing" as a ceiling.

    `degradation` here is the ACCEPTED record -- check_degradation_
    provenance()'s second return value, which is None unless the
    record's review block is provenanced AND a ratified human ruling
    covers its current bytes (chainlink #97). A record that fails
    either check reaches this function as None, so it downgrades
    nothing."""
    if degradation is None:
        return findings
    excused = set(degradation["failed_conditions"])
    result: list[Finding] = []
    for finding in findings:
        if finding.severity == "error" and finding.condition in excused:
            result.append(
                Finding(
                    finding.gate, finding.subject,
                    finding.reason + f" -- accepted as degradation under ceiling "
                    f"{degradation['ceiling']!r} ({degradation['tracking_issue']})",
                    "degraded", finding.condition,
                )
            )
        else:
            result.append(finding)
    return result


def check_profile_manifest_membership(
    workspace: Path,
    cluster: str,
    profile: dict,
    manifests: dict[str, dict],
    descriptor: dict | None,
) -> list[Finding]:
    """Require a closure profile to name exactly the packages tied to its
    accepted promotion receipt.

    A profile-first workflow can seed membership from approved plans, while
    a manifest-first workflow can generate packages before a profile exists.
    The promotion receipt is the durable cluster key shared by both paths.
    When a receipt is present, omission and cross-cluster additions are
    blocking G14 findings; the profile cannot silently shrink the set that
    the gate checks. Workspaces with older hand-authored manifests and no
    receipt retain their existing validation path.
    """
    receipt_dir = workspace / "specs" / "_promotions"
    if not receipt_dir.is_dir():
        return []
    suffixes = {".json", ".yaml", ".yml"}
    try:
        receipts = sorted(
            path
            for path in receipt_dir.iterdir()
            if path.is_file() and path.stem == cluster and path.suffix.lower() in suffixes
        )
    except OSError as exc:
        return [
            Finding(
                "G14",
                cluster,
                f"cannot inspect promotion receipts in {receipt_dir}: {exc}",
            )
        ]
    if not receipts:
        return []
    if len(receipts) != 1:
        return [
            Finding(
                "G14",
                cluster,
                f"cannot verify profile membership: {len(receipts)} promotion receipts name this cluster; "
                "keep exactly one canonical receipt",
            )
        ]

    # Local imports keep the G14 -> promotion validator -> feature ledger ->
    # G14 dependency out of module initialization.
    import validate_promotion_receipt  # noqa: E402

    receipt_path = receipts[0]
    try:
        receipt_findings = validate_promotion_receipt.validate_file(
            receipt_path,
            validate_promotion_receipt.load_validator(),
            workspace,
            descriptor,
        )
    except Exception as exc:
        return [
            Finding(
                "G14",
                cluster,
                f"cannot verify profile membership because promotion receipt {receipt_path} "
                f"could not be validated: {exc}",
            )
        ]
    errors = [finding for finding in receipt_findings if finding.severity == "error"]
    if errors:
        return [
            Finding(
                "G14",
                cluster,
                f"cannot verify profile membership because promotion receipt {receipt_path} is invalid: "
                f"{errors[0]}",
            )
        ]
    try:
        receipt = validate_promotion_receipt._load_receipt(receipt_path)
    except Exception as exc:
        return [
            Finding(
                "G14",
                cluster,
                f"cannot read promotion receipt {receipt_path} to verify profile membership: {exc}",
            )
        ]
    promotion_id = receipt.get("promotion_id") if isinstance(receipt, dict) else None
    if not isinstance(promotion_id, str):
        return [
            Finding("G14", cluster, f"promotion receipt {receipt_path} has no valid promotion_id")
        ]

    receipt_members = {
        work_package
        for work_package, manifest in manifests.items()
        if manifest.get("provenance", {}).get("promotion_id") == promotion_id
    }
    declared_members = set(profile.get("work_packages", ()))
    omitted = sorted(receipt_members - declared_members)
    foreign = sorted(
        work_package
        for work_package in declared_members & manifests.keys()
        if manifests[work_package].get("provenance", {}).get("promotion_id") != promotion_id
    )
    if not omitted and not foreign:
        return []

    details = []
    if omitted:
        details.append("omits generated package(s) " + ", ".join(omitted))
    if foreign:
        details.append(
            "includes package(s) tied to another promotion " + ", ".join(foreign)
        )
    return [
        Finding(
            "G14",
            cluster,
            f"closure-profile work_packages do not match manifests tied to promotion "
            f"{promotion_id!r}: {'; '.join(details)}",
        )
    ]


def gate_cluster(
    workspace: Path,
    cluster: str,
    profile: dict,
    degradation: tuple[Path, dict] | None,
    manifests: dict[str, dict],
    providers: dict[str, str],
    bridges: dict[str, dict],
    callsite_reports: list[tuple[Path, dict]],
    invalid_callsite_crate_dirs: set[str],
    unattributable_callsite_invalid: bool,
    descriptor: dict | None = None,
    revalidate_kani: bool = True,
    scope_result: dict | None = None,
    scope_state: str = "absent",
    scope_result_path: str | None = None,
    scope_result_sha256: str | None = None,
    scope_findings: list[Finding] | None = None,
    active_scope_reductions: list[dict] | None = None,
) -> ClusterOutcome:
    """Gate one cluster. `degradation` is the (path, record) pair
    validate_closure's own load_cluster_artifacts_with_invalid() returns
    for this cluster's record, or None -- the path is part of the
    contract, not decoration: chainlink #97's provenance gate hashes the
    record's own bytes at that path to check its human ruling, and a
    record dict with no path could only ever be checked by trusting the
    dict."""

    findings: list[Finding] = []
    findings.extend(scope_findings or [])

    # chainlink #97: establish whether this cluster's degradation record
    # is ACCEPTED at all before anything downstream consults it. The
    # second return value is the only form of `degradation` the rest of
    # this function may use -- an unprovenanced or unruled record reaches
    # the CG3 staleness check and apply_degradation() as the record data
    # (so its own stale-record diagnostic still fires) but never as a
    # release. Placed first so the reason a cluster cannot be released is
    # the first thing an operator reading the findings sees.
    degradation_findings, accepted_degradation = check_degradation_provenance(
        workspace, cluster, degradation, descriptor
    )
    findings.extend(degradation_findings)
    findings.extend(
        check_profile_manifest_membership(
            workspace, cluster, profile, manifests, descriptor
        )
    )
    degradation_record = degradation[1] if degradation is not None else None

    missing = [wp for wp in profile["work_packages"] if wp not in manifests]
    for work_package in missing:
        findings.append(
            Finding(
                "G14", work_package,
                f"cluster {cluster!r} names this work package, but no valid manifest for it was "
                f"found in {work_package_manifest_dir_for(workspace)}",
            )
        )
    seed = [wp for wp in profile["work_packages"] if wp in manifests]

    closure = compute_closure(seed, manifests, providers)
    # chainlink #93: the achieved side is loaded for everything the
    # cluster DECLARES it depends on, not just the obligation closure --
    # `depends_on` is a manifest's own dependency edge, and a report at a
    # declared dependency's report.emit path is evidence CG3 reads (a
    # missing one blocks here, exactly like any closure work package's).
    dependency_reached, _ = depends_on_scope(closure, manifests)
    scope = Closure(work_packages=[*closure.work_packages, *dependency_reached])

    # chainlink #253: a record whose `affected_edges` does not resolve to
    # a real target in THIS cluster's scope excuses nothing. The canonical
    # loader already refuses an unknown id structurally; this is the
    # gate's stricter, scope-aware pass (valid boundaries/bridges and the
    # cluster's own manifest obligations). Untagged finding, and accepted
    # degradation dropped, so no `failed_conditions` vocabulary can excuse
    # an invented or wrong-kind edge.
    target_findings = check_degradation_targets(
        workspace, cluster, degradation_record, scope, manifests, bridges, descriptor
    )
    if target_findings:
        findings.extend(target_findings)
        accepted_degradation = None

    if scope_result is not None:
        scheduling_only = sorted(
            set(dependency_reached) - set(closure.work_packages)
        )
        if scheduling_only:
            findings.append(
                Finding(
                    "G14",
                    cluster,
                    "depends_on is scheduling metadata for the scoped model, but "
                    + ", ".join(scheduling_only)
                    + " are reached only through it and are still traversed conservatively "
                    "by CG3; migrate any semantic dependency to an explicit required "
                    "guarantee before changing that traversal",
                    severity="info",
                )
            )
    reports, report_findings = load_assurance_reports(workspace, scope, manifests)
    findings.extend(report_findings)

    # chainlink #213: C_static is observed per crate, so the cluster's own
    # unresolved counts come from the reports its OWN closure owns -- never
    # every report in the workspace. Crate scope is not enough when two
    # independent clusters share a crate: each unresolved site is attributed
    # to the work package whose manifest `functions[]` names its caller
    # role, with ambiguity and unknown owners failing closed. This covers
    # both the closure condition and a bridge's stricter
    # all-discovered-resolved demand. An unattributable or missing
    # observation stays None and fails closed; see
    # callsite_observation_for_closure().
    #
    # chainlink #220: when a fresh, recomputed scope result exists, it
    # classifies those same attributable callers. `outside` sites are
    # justified exclusions; `reachable` sites stay subject to R1/G16's risk
    # policy; `indeterminate` sites remain a separate blocker. A legacy
    # workspace with no result keeps the conservative crate-wide count.
    if scope_result is None:
        (
            callsite_unresolved,
            unresolved_medium_plus,
            callsite_problem,
        ) = callsite_observation_for_closure(
            scope,
            manifests,
            callsite_reports,
            invalid_callsite_crate_dirs,
            unattributable_callsite_invalid,
            descriptor,
        )
        scope_observation = CallsiteScopeObservation(
            state=scope_state,
            unresolved=callsite_unresolved,
            medium_plus=unresolved_medium_plus,
            problem=callsite_problem,
            result_path=scope_result_path,
            result_sha256=scope_result_sha256,
        )
    else:
        scope_observation = callsite_observation_with_scope(
            scope,
            manifests,
            callsite_reports,
            invalid_callsite_crate_dirs,
            unattributable_callsite_invalid,
            descriptor,
            scope_result,
            result_path=scope_result_path,
            result_sha256=scope_result_sha256,
        )
        callsite_unresolved = scope_observation.unresolved
        unresolved_medium_plus = scope_observation.medium_plus
        callsite_problem = scope_observation.problem
        if scope_observation.indeterminate:
            grouped: dict[tuple[str, str, str], int] = {}
            for record in scope_observation.indeterminate:
                key = (
                    str(record.get("crate_dir")),
                    str(record.get("caller")),
                    str(record.get("reason")),
                )
                grouped[key] = grouped.get(key, 0) + 1
            for (crate_dir, caller, reason), count in sorted(grouped.items()):
                findings.append(
                    Finding(
                        "G14",
                        f"{cluster} ({caller} in {crate_dir})",
                        f"call-site scope is indeterminate for {count} unresolved call "
                        f"site(s): {reason}. The reviewed scope result cannot establish "
                        "that this caller is outside the cluster, so G14 cannot apply the "
                        "risk policy or claim all discovered sites resolved.",
                    )
                )
    bridge_callsite_unresolved = callsite_unresolved
    bridge_callsite_problem = callsite_problem
    if scope_observation.indeterminate:
        bridge_callsite_unresolved = None
        bridge_callsite_problem = (
            "the reviewed scope result leaves "
            f"{len(scope_observation.indeterminate)} unresolved call site(s) indeterminate, "
            "so it cannot establish that every discovered call site is resolved"
        )

    # chainlink #92: re-open every certificate a record points at, and
    # re-derive every field record-assurance derives from the manifest,
    # before any of the record's claims are evaluated -- satisfies() can
    # only compare the record's own words against a requirement's words.
    findings.extend(
        check_record_certificates(
            workspace, closure, reports, manifests, revalidate_kani=revalidate_kani,
            descriptor=descriptor,
        )
    )
    findings.extend(check_record_derivation(closure, manifests, reports, descriptor))

    findings.extend(check_provided_guarantees(cluster, profile, closure, manifests, reports))
    findings.extend(check_requirements(cluster, profile, closure, providers, reports, manifests))

    assumption_findings = check_transitive_assumptions(
        closure,
        manifests,
        reports,
        seed,
        workspace=workspace,
        bridges=bridges,
        descriptor=descriptor,
    )
    findings.extend(assumption_findings)

    bridge_findings = check_bridges(
        cluster,
        profile,
        closure,
        manifests,
        reports,
        bridges,
        bridge_callsite_unresolved,
        bridge_callsite_problem,
    )
    findings.extend(bridge_findings)

    cycle_findings, found_cycles = check_cycles(profile, closure)
    findings.extend(cycle_findings)

    computed = recompute_conditions(
        closure,
        reports,
        bridges_pairwise=not any(f.condition == "protocol_class_all_pairwise" for f in bridge_findings),
        assumptions_within_policy=not assumption_findings,
        unresolved_at_or_above_medium_count=unresolved_medium_plus,
        has_cycle=bool(found_cycles),
        all_cycles_discharged=not any(
            f.condition == "scc_wellfoundedness_discharged" for f in cycle_findings
        ),
        manifests=manifests,
        workspace=workspace,
    )
    findings.extend(check_declared_conditions(profile, computed))
    findings.extend(check_closure_kind(profile, computed))
    if profile["conditions"].get("owning_verifier") == VERIFIER_FREE_OWNER:
        for work_package in closure.work_packages:
            report = reports.get(work_package)
            if report is None:
                continue
            for bridge_entry in report["bridge_records"]:
                bridge_id = bridge_entry.get("bridge_id") or "?"
                findings.append(
                    Finding(
                        "G14", f"{work_package}:{bridge_id}",
                        "verifier-free partial/tested closure cannot accept unverified "
                        "bridge_records; external replay evidence must be bound through "
                        "obligation_records",
                    )
                )
            for entry in report["obligation_records"]:
                label = entry.get("obligation_id") or "?"
                record = entry.get("record")
                claim = (
                    ((record.get("claim") or {}).get("kind"))
                    if isinstance(record, dict)
                    else None
                )
                if claim != VERIFIER_FREE_CLAIM:
                    findings.append(
                        Finding(
                            "G14", f"{work_package}:{label}",
                            f"claimed {claim!r}, but a verifier-free partial/tested closure "
                            f"requires {VERIFIER_FREE_CLAIM!r} replay evidence; deductive, "
                            "timing or other claims cannot stand in for tested behavioural parity",
                        )
                    )

    # The conditions the gate could not compute, and the ones that
    # compute to a failing value, become their own findings -- tagged, so
    # a degradation record can excuse exactly these and nothing else.
    if computed.get("single_verifier_system") is False:
        findings.append(
            Finding(
                "G14", cluster,
                "the transitive closure spans more than one verifier system "
                f"({computed['_evidence_kinds']!r}) -- cross-verifier composition has no soundness "
                "theorem (CG1)",
                condition="single_verifier_system",
            )
        )
    if unresolved_medium_plus is None:
        findings.append(
            Finding(
                "G14", cluster,
                "no usable C_static observation exists for this cluster's own closure, so "
                "unresolved_indirect_calls_at_or_above_medium "
                "could not be read from the R1/G16 gate"
                + (f": {callsite_problem}" if callsite_problem else "")
                + " -- run "
                "`ligature extract-c-static --target <target-triple>`",
            )
        )
    elif unresolved_medium_plus > 0:
        findings.append(
            Finding(
                "G14", cluster,
                f"{unresolved_medium_plus} unresolved call site(s) at or above medium risk "
                "(chainlink #24's tier policy from gate_r1_g16, attributed to this cluster's "
                "own closure)",
                condition="unresolved_indirect_calls_at_or_above_medium",
            )
        )

    # chainlink #86: the CG3 condition is never accepted on its
    # declaration alone. Three outcomes, in the order the evidence
    # allows them: THIS CLUSTER'S closure artifacts determine it -- the
    # closure AND its declared depends_on dependencies, per obligation,
    # with every Creusot/Verus deductive evidence and harness WITHIN THAT
    # SCOPE (chainlink #93/#172; scoped per cluster in chainlink #213 so
    # a sibling verifier's work packages cannot decide this cluster's
    # condition),
    # reported as verified from artifact data, and a profile bit
    # disagreeing with it is already refused by check_declared_conditions
    # above, in both directions; the artifacts do not determine it and
    # the profile declares it false (a stated gap -- the pre-existing,
    # excusable finding); the artifacts do not determine it and the
    # profile declares it true (THE false declaration #86 names: an
    # error, so a false `true` can never pass silently, excused only by
    # a degradation record naming the condition -- with one the cluster
    # is released as a declared gap under a tracked ceiling, without one
    # it stays BLOCKED). The fourth direction lives here rather than in
    # G17: a tracking record the artifacts have outgrown is stale, and
    # only this gate can see that, because profile and record alone can
    # never tell an unverifiable declaration from a verified one.
    generic_declared = profile["conditions"][GENERIC_CALLEES_CONDITION]
    verifier_free = profile["conditions"].get("owning_verifier") == VERIFIER_FREE_OWNER
    if verifier_free:
        # Verifier-free partial closure: ownership is the tracked gap. The
        # closure makes no CG3 claim, so the CG3 verification/requirement
        # block is skipped entirely and a degradation record naming CG3
        # beside this profile is stale.
        if not computed.get("_evidence_kinds"):
            findings.append(
                Finding(
                    "G14", cluster,
                    "verifier-free closure has no recorded replay/external evidence -- a tested "
                    "partial profile requires evidence records whose results G14 can re-read",
                )
            )
        if degradation_record is not None and GENERIC_CALLEES_CONDITION in degradation_record["failed_conditions"]:
            findings.append(
                Finding(
                    "G14", cluster,
                    "a verifier-free closure makes no CG3 claim, but its degradation record "
                    f"names {GENERIC_CALLEES_CONDITION!r} in failed_conditions -- remove the "
                    "stale CG3 condition and re-ratify the record",
                )
            )
        findings.append(
            Finding(
                "G14", cluster,
                "the closure has no owning verifier (owning_verifier='none') -- a verifier-free "
                "partial closure may claim only replay/external tested evidence, never deductive "
                "or bounded closure, and is released only under an accepted degradation record "
                "whose ceiling is tested, documented or assumed",
                condition="owning_verifier",
            )
        )
    elif GENERIC_CALLEES_CONDITION in computed:
        if generic_declared is True:
            findings.append(
                Finding(
                    "G14", cluster,
                    "generic_callees_type_universal_or_creusot_owned is VERIFIED from artifact "
                    "data, not taken on declaration: every obligation and bridge in the closure "
                    "AND its declared depends_on dependencies has a recorded achievement, the "
                    f"closure's own records are {computed['_evidence_kinds']}, and every other "
                    "achieved record and declared guarantee harness WITHIN THIS CLUSTER'S "
                    "CLOSURE SCOPE is positively classified as Creusot or Verus deductive "
                    "assurance -- with no bounded Kani assurance anywhere that scope reaches, "
                    "its generic callees satisfy CG3's type-universal or Creusot-owned condition "
                    "(CG3, plan.md §3, chainlink #93; per-cluster scope, chainlink #213)",
                    severity="info",
                    condition=GENERIC_CALLEES_CONDITION,
                )
            )
        if degradation_record is not None and GENERIC_CALLEES_CONDITION in degradation_record["failed_conditions"]:
            findings.append(
                Finding(
                    "G14", cluster,
                    "the cluster's degradation record still names "
                    f"{GENERIC_CALLEES_CONDITION!r} in failed_conditions, but this cluster's "
                    "closure artifacts verify the condition -- a stale tracking record keeps a "
                    "closed gap "
                    "reading as degraded; remove it and shut the tracking issue "
                    f"({degradation_record['tracking_issue']})",
                )
            )
    elif generic_declared is not True:
        findings.append(
            Finding(
                "G14", cluster,
                "generic_callees_type_universal_or_creusot_owned is declared as not holding (CG3: "
                "Kani verifies generics per monomorphization)",
                condition=GENERIC_CALLEES_CONDITION,
            )
        )
    else:
        findings.append(
            Finding(
                "G14", cluster,
                "generic_callees_type_universal_or_creusot_owned is declared as true, but this "
                f"cluster's closure artifacts cannot verify it: {computed['_cg3_unverified']}. "
                "That is a "
                "capability gap, not a checked condition (plan.md §3): an unverifiable declaration "
                "is never a free pass, and releasing this cluster needs a degradation record "
                "naming this condition with a tracking issue",
                condition=GENERIC_CALLEES_CONDITION,
            )
        )

    # Scope is derived from reached manifests, independently of dependency
    # edges. Preserve declaration owners for JSON output so duplicate IDs
    # remain inspectable even though build_provider_index blocks ambiguity.
    provided_scope = [
        {"work_package": work_package, "obligation_id": entry["obligation_id"]}
        for work_package in closure.work_packages
        for entry in manifests[work_package]["definition_of_done"]["provided_guarantees"]
    ]
    required_scope = [
        {"work_package": work_package, "obligation_id": entry["obligation_id"]}
        for work_package in closure.work_packages
        for entry in manifests[work_package]["definition_of_done"]["required_guarantees"]
    ]
    provided_ids = {entry["obligation_id"] for entry in provided_scope}
    required_ids = {entry["obligation_id"] for entry in required_scope}
    scoped_obligations = provided_ids | required_ids

    # chainlink #232/#240: an active unverifiable region is reported here,
    # never counted as covered. A cluster whose own work package owns a
    # region sees it as scope-reduced; a DOWNSTREAM cluster that requires a
    # guarantee in a region owned by another cluster is blocked as well --
    # its own accepted degradation record is the only release route for
    # either case. `scope_reduction_views` is kept for the JSON report and
    # the status/check surfaces.
    active_scope_reductions = list(active_scope_reductions or [])
    own_scope_reductions = [
        reduction
        for reduction in active_scope_reductions
        if reduction.get("cluster") == cluster
    ]
    downstream_scope_reductions: list[tuple[dict, list[str]]] = []
    for reduction in active_scope_reductions:
        if reduction.get("cluster") == cluster:
            continue
        affected = sorted(set(reduction["obligation_ids"]) & required_ids)
        if affected:
            downstream_scope_reductions.append((reduction, affected))
    scope_reduction_views = [
        scope_reduction.describe_reduction(reduction)
        for reduction in own_scope_reductions
    ]
    scope_reduction_views.extend(
        scope_reduction.describe_reduction(
            reduction, relation="downstream", affected_obligations=affected
        )
        for reduction, affected in downstream_scope_reductions
    )
    scope_reduced_obligation_ids = {
        obligation
        for reduction in own_scope_reductions
        for obligation in reduction["obligation_ids"]
    }
    scope_reduced_obligation_ids.update(
        obligation
        for _reduction, affected in downstream_scope_reductions
        for obligation in affected
    )
    scope_reduced_functions = {
        function
        for reduction in own_scope_reductions
        for function in reduction["functions"]
    }
    scope_region_findings: list[Finding] = []
    for reduction in own_scope_reductions:
        members = sorted(
            set(reduction["obligation_ids"]) | set(reduction["functions"])
        )
        scope_region_findings.append(
            Finding(
                "G14",
                cluster,
                f"active unverifiable region {reduction['reduction_id']} is "
                f"scope-reduced: {reduction['verifier']} {reduction['tool_version']} "
                f"cannot handle {', '.join(members)} (capability gap: "
                f"{reduction['capability_gap']}; work package {reduction['work_package']}; "
                f"reviewed by {reduction['reviewer']}: {reduction['reason']}). "
                "This cluster cannot be reported as fully closed; releasing it needs "
                "an accepted degradation record.",
            )
        )
    for reduction, affected in downstream_scope_reductions:
        scope_region_findings.append(
            Finding(
                "G14",
                f"{cluster} ({', '.join(affected)})",
                f"required guarantee(s) {', '.join(affected)} are in the active "
                f"unverifiable region {reduction['reduction_id']} of cluster "
                f"{reduction['cluster']!r} (work package {reduction['work_package']}, "
                f"verifier {reduction['verifier']} {reduction['tool_version']}, "
                f"capability gap: {reduction['capability_gap']}). A downstream cluster "
                "that needs a scope-reduced guarantee is BLOCKED until it has its own "
                "accepted degradation record.",
            )
        )
    findings.extend(scope_region_findings)
    if scope_reduced_obligation_ids:
        # A required guarantee that now resolves nowhere because #239
        # subtracted the provider's provided entry is exactly the region
        # named above, not a separate "unsupported dependency" failure. The
        # scope finding is the one that names the reduction, and the
        # cluster's own accepted degradation record is the release route for
        # it. Keeping the generic finding here would leave a downstream
        # cluster blocked even after that record was accepted.
        findings = [
            finding
            for finding in findings
            if not (
                finding.subject in scope_reduced_obligation_ids
                and finding.reason.endswith(UNSUPPORTED_DEPENDENCY_MARK)
            )
        ]

    expected_obligations = profile.get("expected_obligations")
    missing_expected_obligations: list[str] = []
    unexpected_obligations: list[str] = []
    if expected_obligations is not None:
        expected_ids = set(expected_obligations)
        # chainlink #240: compare the pin with the post-reduction scope PLUS
        # the recorded reduced set. A reduction explains a member missing
        # from the regenerated manifest; a member missing from both is still
        # a silent drop and still fails. Conversely, a reduction of an
        # obligation the reviewed pin never named remains an unexpected
        # scope change.
        comparison_obligations = set(scoped_obligations) | scope_reduced_obligation_ids
        missing_expected_obligations = sorted(expected_ids - comparison_obligations)
        unexpected_obligations = sorted(comparison_obligations - expected_ids)
        if missing_expected_obligations or unexpected_obligations:
            detail = []
            if missing_expected_obligations:
                detail.append("missing " + ", ".join(missing_expected_obligations))
            if unexpected_obligations:
                detail.append("unexpected " + ", ".join(unexpected_obligations))
            findings.append(
                Finding(
                    "G14", cluster,
                    "the transitive manifest obligation IDs do not match the profile's reviewed "
                    "expected_obligations pin: " + "; ".join(detail)
                    + "; G14 compares manifest declarations and does not infer scope from verifier files",
                )
            )

    obligation_record_uses: dict[tuple[str, str], list[dict]] = {}
    obligation_record_entries: dict[tuple[str, str], dict] = {}
    for item in provided_scope:
        work_package, obligation = item["work_package"], item["obligation_id"]
        entry = _report_record_entry(reports.get(work_package), "obligation_id", obligation)
        if entry is not None:
            key = (work_package, obligation)
            obligation_record_entries[key] = entry
            obligation_record_uses.setdefault(key, []).append(
                {"kind": "provided-guarantee", "work_package": work_package}
            )
    for item in required_scope:
        requiring_package, obligation = item["work_package"], item["obligation_id"]
        provider = providers.get(obligation)
        if provider is None:
            continue
        entry = _report_record_entry(reports.get(provider), "obligation_id", obligation)
        if entry is not None:
            key = (provider, obligation)
            obligation_record_entries[key] = entry
            obligation_record_uses.setdefault(key, []).append(
                {"kind": "required-guarantee", "work_package": requiring_package}
            )
    evaluated_obligation_records = [
        _record_consumption(
            work_package,
            "obligation_id",
            obligation,
            manifests[work_package]["report"]["emit"],
            obligation_record_entries[(work_package, obligation)],
            obligation_record_uses[(work_package, obligation)],
        )
        for work_package, obligation in sorted(obligation_record_entries)
        # A reduced obligation is never evaluated as covered evidence, even
        # if a stale report still carries a record for it.
        if obligation not in scope_reduced_obligation_ids
    ]
    evaluated_ids = {item["obligation_id"] for item in evaluated_obligation_records}

    bridge_requirements = [
        {"work_package": work_package, "bridge_id": entry["bridge_id"]}
        for work_package in closure.work_packages
        for entry in manifests[work_package]["definition_of_done"]["required_preconditions_to_establish"]
    ]
    evaluated_bridge_records = []
    for item in bridge_requirements:
        work_package, bridge_id = item["work_package"], item["bridge_id"]
        entry = _report_record_entry(reports.get(work_package), "bridge_id", bridge_id)
        if entry is not None:
            evaluated_bridge_records.append(
                _record_consumption(
                    work_package,
                    "bridge_id",
                    bridge_id,
                    manifests[work_package]["report"]["emit"],
                    entry,
                    [{"kind": "required-bridge", "work_package": work_package}],
                )
            )

    rechecked_proof_artifacts = []
    for work_package in closure.work_packages:
        report = reports.get(work_package)
        if report is None:
            continue
        for entry in report["obligation_records"]:
            if entry["obligation_id"] in scope_reduced_obligation_ids:
                continue
            rechecked_proof_artifacts.append(
                _record_consumption(
                    work_package,
                    "obligation_id",
                    entry["obligation_id"],
                    manifests[work_package]["report"]["emit"],
                    entry,
                    [{"kind": "G14-proof-recheck", "work_package": work_package}],
                )
            )

    # Counts and artifact references above are based on the reports G14
    # loaded and the manifest entries its satisfaction checks evaluate.
    # They do not imply that every proof artifact passed; failures remain
    # in the findings list and determine the cluster status.

    # chainlink #97: `accepted_degradation`, never the raw record -- a
    # record whose review block is unprovenanced or whose bytes no
    # ratified ruling covers downgrades nothing here, so the cluster it
    # was supposed to release stays BLOCKED with both reasons visible
    # (the provenance gap above, and the unexcused condition finding).
    findings = apply_degradation(findings, accepted_degradation)

    # chainlink #240: a region is not a closure CONDITION and is never
    # excused by `failed_conditions`, but the same accepted degradation path
    # -- a provenanced, human-ratified record with a ceiling and tracking
    # issue -- is what may release a cluster carrying one. Without that
    # record the scope finding keeps its error severity and the cluster
    # stays blocked; with it the cluster is degraded, and the region stays
    # named in the summary and JSON. This deliberately does not borrow the
    # owner's record for a downstream cluster: only this cluster's own
    # caller-supplied record reaches here.
    scope_member_count = len(scope_reduced_obligation_ids) + len(scope_reduced_functions)
    if scope_region_findings and accepted_degradation is not None:
        scope_finding_ids = {id(finding) for finding in scope_region_findings}
        released: list[Finding] = []
        for finding in findings:
            if id(finding) in scope_finding_ids and finding.severity == "error":
                released.append(
                    Finding(
                        finding.gate,
                        finding.subject,
                        finding.reason
                        + f" -- released as degraded with {scope_member_count} "
                        f"scope-reduced obligation(s) under accepted ceiling "
                        f"{accepted_degradation['ceiling']!r} "
                        f"({accepted_degradation['tracking_issue']})",
                        "degraded",
                    )
                )
            else:
                released.append(finding)
        findings = released

    errors = [f for f in findings if f.severity == "error"]
    degraded = [f for f in findings if f.severity == "degraded"]
    if errors:
        status = "blocked"
    elif degraded:
        status = "degraded"
    else:
        status = "closes"

    # Counts describe manifest-declared assurance scope, not graph edges.
    # A package may provide a standalone contract that no other package
    # requires; G14 still evaluates its own achieved record. Dependency
    # edges remain the input to SCC detection only.

    return ClusterOutcome(
        cluster=cluster,
        status=status,
        closure_kind=profile["closure_kind"],
        work_packages=len(closure.work_packages),
        obligations=len(scoped_obligations),
        provided_obligation_count=len(provided_ids),
        required_obligation_count=len(required_ids),
        evaluated_obligation_count=len(evaluated_ids),
        required_bridge_count=len(bridge_requirements),
        evaluated_bridge_record_count=len(evaluated_bridge_records),
        cycles=found_cycles,
        findings=findings,
        work_package_ids=list(closure.work_packages),
        provided_obligation_scope=provided_scope,
        required_obligation_scope=required_scope,
        evaluated_obligation_records=evaluated_obligation_records,
        required_bridge_scope=bridge_requirements,
        evaluated_bridge_records=evaluated_bridge_records,
        rechecked_proof_artifacts=rechecked_proof_artifacts,
        expected_obligations=(
            list(expected_obligations) if expected_obligations is not None else None
        ),
        missing_expected_obligations=missing_expected_obligations,
        unexpected_obligations=unexpected_obligations,
        scope_reductions=scope_reduction_views,
        scope_reduced_obligations=sorted(scope_reduced_obligation_ids),
        scope_reduced_functions=sorted(scope_reduced_functions),
        degradation_ceiling=(
            accepted_degradation["ceiling"]
            if accepted_degradation is not None and degraded
            else None
        ),
        degraded_conditions=tuple(
            sorted({finding.condition for finding in degraded if finding.condition is not None})
        ),
        degradation_targets=(
            tuple(str(target) for target in (accepted_degradation.get("affected_edges") or ()))
            if accepted_degradation is not None and degraded
            else ()
        ),
        callsite_scope=scope_observation.as_dict(),
    )


def check_degradation_record_validity(
    workspace: Path,
    records: DegradationRecords,
    already_named: set[Path],
) -> list[Finding]:
    """chainlink #100: every degradation record chainlink #99's canonical
    loader REFUSED, as an error-severity workspace finding carrying the
    loader's own reasons.

    `already_named` is the set of record paths this gate has already
    emitted a finding for, and every refusal is filtered through it so a
    record is named ONCE. Two of #49's diagnostics predate the loader
    and are kept rather than replaced, because both say something the
    loader's reasons do not:

      * a record whose own file did not validate is already named as
        `ignored as invalid and excluded from closure computation`, and
        the loader's reasons for it are the same G1a/G1b findings
        `validate-closure` prints -- restating them here would print one
        refusal twice;
      * a valid record beside a cluster with no valid profile is already
        named against the CLUSTER (`has a degradation record but no valid
        closure profile`), which is the fact that matters here: there is
        no closure to release, so the record's own refusal is a detail
        under it rather than a second reason.

    Everything else the loader refused gets this finding. Two conditions
    reach it that no other diagnostic in this module covered, and both
    used to be silent or actively wrong:

      * a record naming a STALE excuse beside its own profile (G17's
        record-side direction). validate-closure fails the workspace;
        before #100 this gate never ran that check, so the record
        downgraded the very findings it named and the cluster was
        reported as released under an accepted degradation record at exit
        0. The finding is UNCONDITIONAL -- not one tagged with a
        condition -- because `failed_conditions` is a closed vocabulary
        of closure-condition keys and a record must not be able to excuse
        the fact that it is stale;
      * a record filed OUTSIDE specs/_closure/. validate-closure
        discovers workspace-wide and rejects it by location; this gate's
        own scan only ever read the canonical directory, so on a
        workspace whose only record was mislocated the gate reported
        `OK: 1 cluster(s) close` at exit 0 -- reading "no degradation is
        declared" off a workspace that declares one. The record is named
        here with the path it was found at, so the two commands' exit
        status agrees.

    Every finding is error-severity and untagged, which is what makes
    report_outcomes() return EXIT_BLOCKED: a refused record excuses
    nothing, so the conditions it would have covered come back unexcused
    as their own errors and the cluster stays blocked regardless. That
    is the fail-closed reading, and it is the whole point -- the record
    is reported as present-and-unusable rather than quietly treated as
    absent."""
    findings: list[Finding] = []
    for path, reasons in sorted(records.invalid.items()):
        if path in already_named:
            continue
        try:
            subject = path.resolve().relative_to(workspace.resolve())
        except ValueError:
            subject = path  # outside the workspace: name the real path rather than a wrong relative one
        listed = "; ".join(str(r) for r in reasons)
        findings.append(
            Finding(
                "G14", str(subject),
                "this degradation record is refused by `pipeline.py validate-closure`, so it "
                f"excuses nothing and every closure condition it names comes back unexcused: "
                f"{listed}. Run `pipeline.py validate-closure` for the full report; fix the "
                "record (or the profile beside it) and re-run this gate. A record this workspace "
                "holds but may not act on is never the same as a workspace that declares no "
                "degradation at all (chainlink #49, #99, #100).",
            )
        )
    return findings


def gate_workspace(
    workspace: Path,
    descriptor: dict,
    *,
    revalidate_kani: bool = True,
) -> tuple[list[ClusterOutcome], list[Finding]]:
    """Every cluster with a valid closure profile. Workspace-level
    findings (unreadable manifests, ambiguous providers) are returned
    separately: they are not any one cluster's fault, and attributing
    them to whichever cluster happened to be first would be arbitrary.

    chainlink #49: a closure artifact excluded by
    load_cluster_artifacts_with_invalid() because its own validation
    produced an error-severity finding still gets a workspace finding
    naming it -- fail-closed exclusion from closure computation is
    correct (validate_closure.py's own "genuinely valid, not just
    present" bar), but dropping the reason on the floor is not. Reuses
    validate_closure.py's own single validation pass rather than
    re-validating each artifact here to recover the diagnostic.

    chainlink #100: degradation RECORDS come from #99's canonical
    validated loader, not from this scan's artifact index, and that is
    the only difference in where a record is read from. Closure
    PROFILES still come from load_cluster_artifacts_with_invalid(),
    which #99 left with its exact prior signature and behavior and which
    no record-side rule depends on.

    Two scans, deliberately, rather than one function returning both.
    They share validate_closure's `_scan_closure_dir()` underneath, so
    the RULES are still applied once by one module; what is duplicated is
    a directory walk of a handful of JSON files, and the alternative
    would be widening #99's loader -- whose shape chainlink #101 also
    consumes from `project_state` -- to carry profiles it has no
    business validating. Correctness of the shared verdict does not
    depend on the walk being shared, only on the rules being."""
    workspace_findings: list[Finding] = []

    manifests, manifest_findings = load_manifests(workspace)
    workspace_findings.extend(manifest_findings)
    workspace_findings.extend(check_input_domain_bindings(workspace, manifests))
    providers, provider_findings = build_provider_index(manifests)
    workspace_findings.extend(provider_findings)
    bridges, bridge_findings = load_bridges(workspace, descriptor)
    workspace_findings.extend(bridge_findings)

    # chainlink #240: the unverifiable-region ledger is read once here and
    # passed to every cluster. A ledger that cannot be verified proves
    # nothing, so it fails closed as a workspace finding rather than being
    # treated as an empty (fully-covered) scope.
    try:
        active_scope_reductions = scope_reduction.active_scope_reductions(workspace)
    except scope_reduction.ScopeReductionError as exc:
        active_scope_reductions = []
        workspace_findings.append(
            Finding(
                "G14",
                str(scope_reduction.ledger_path(workspace)),
                f"scope-reduction ledger is not usable: {exc}",
            )
        )

    callsite_findings = validate_callsite_reports(
        workspace, callsite_report_dir_for(workspace)
    )
    invalid_callsite_crate_dirs: set[str] = set()
    unattributable_callsite_invalid = False
    for callsite_finding in callsite_findings:
        workspace_findings.append(Finding(
            "G14", str(callsite_finding.path),
            f"C_static report is not safe to consume: {callsite_finding.reason}",
        ))
        # chainlink #213: an invalid report is still scoped to its crate when
        # its own bytes name one, so it withholds only that crate's
        # observation. The scope is the crate DIRECTORY, not the normalized
        # basename: an invalid `other/shared` report cannot withhold a valid
        # `crates/shared` observation. A report whose crate cannot be read
        # could belong to any cluster, so it fails closed for all of them.
        crate_dir = callsite_crate_dir_from_report_path(callsite_finding.path)
        if crate_dir is None:
            unattributable_callsite_invalid = True
        else:
            invalid_callsite_crate_dirs.add(crate_dir)
    callsite_reports = load_callsite_reports(workspace)

    outcomes: list[ClusterOutcome] = []
    artifacts, invalid_artifacts = load_cluster_artifacts_with_invalid(workspace)
    # chainlink #100: the ONE validated record result. `records.valid` is
    # what a cluster's degradation may come from below -- the raw
    # `entry["degradation"]` this gate used to read is deliberately never
    # consulted, because it carries per-file validation only and would
    # re-admit exactly the records the loader refuses.
    records = load_degradation_records(workspace)

    already_named: set[Path] = set()
    for path in invalid_artifacts:
        if is_degradation_path(path):
            # #49's diagnostic, kept verbatim for a record whose own file
            # did not validate; the loader's reasons for it are the same
            # findings validate-closure prints, so naming it again would
            # print the refusal twice.
            already_named.add(path)
        workspace_findings.append(
            Finding(
                "G14", str(path),
                "ignored as invalid and excluded from closure computation -- run "
                "`pipeline.py validate-closure` for the detailed finding(s) that invalidated it",
            )
        )
    for cluster in sorted(artifacts):
        entry = artifacts[cluster]
        if "profile" not in entry:
            if "degradation" in entry:
                already_named.add(entry["degradation"][0])
            workspace_findings.append(
                Finding(
                    "G14", cluster,
                    "has a degradation record but no valid closure profile -- there is nothing for "
                    "the degradation to be a departure from",
                )
            )
            continue
        _, profile = entry["profile"]
        # chainlink #97: the WHOLE (path, record) pair, not just the
        # record -- the provenance gate needs the record's real path to
        # hash the bytes its human ruling must cover. The descriptor
        # travels with it for compute_artifact_manifest()'s own
        # witness-aware hashing (a no-op for a degradation record, which
        # is never a witness spec, but keeps the two gates hashing by one
        # routine rather than two).
        #
        # chainlink #100: read from the loader's `valid` half. Absent
        # from it means the record is either absent, or present and
        # refused -- and the refused case is reported by
        # check_degradation_record_validity() below, so neither can read
        # as the other.
        degradation = records.valid.get(cluster)
        # chainlink #220: a stored scope result is an observation and must be
        # recomputed here before G14 applies any exclusion. A present but
        # stale/altered result becomes an error; an absent one keeps the
        # legacy conservative C_static count.
        (
            scope_result,
            scope_findings,
            scope_state,
            scope_path,
            scope_sha256,
        ) = load_cluster_scope_result(workspace, cluster, descriptor)
        outcomes.append(
            gate_cluster(
                workspace,
                cluster,
                profile,
                degradation,
                manifests,
                providers,
                bridges,
                callsite_reports,
                invalid_callsite_crate_dirs,
                unattributable_callsite_invalid,
                descriptor,
                revalidate_kani,
                scope_result=scope_result,
                scope_state=scope_state,
                scope_result_path=scope_path,
                scope_result_sha256=scope_sha256,
                scope_findings=scope_findings,
                active_scope_reductions=active_scope_reductions,
            )
        )
    workspace_findings.extend(
        check_degradation_record_validity(workspace, records, already_named)
    )
    return outcomes, workspace_findings


def report_outcomes(
    outcomes: list[ClusterOutcome], workspace_findings: list[Finding], as_json: bool = False
) -> int:
    """Per-cluster reporting only. There is deliberately no aggregate
    "everything closed" line: closure is a per-cluster property with a
    kind (plan.md §4), and a summary sentence over several clusters is
    exactly the global guarantee this pipeline refuses to make."""
    blocked = [o for o in outcomes if o.status == "blocked"]
    has_workspace_errors = any(f.severity == "error" for f in workspace_findings)
    if not outcomes or blocked or has_workspace_errors:
        exit_code = EXIT_BLOCKED
    else:
        exit_code = EXIT_OK

    if as_json:
        payload = {
            "format": "ligature.g14-report.v1",
            "exit_code": exit_code,
            "clusters": [outcome.as_dict() for outcome in sorted(outcomes, key=lambda o: o.cluster)],
            "workspace_findings": [
                {
                    "gate": finding.gate,
                    "subject": finding.subject,
                    "reason": finding.reason,
                    "severity": finding.severity,
                    "condition": finding.condition,
                }
                for finding in workspace_findings
            ],
        }
        print(json.dumps(payload, indent=2, sort_keys=True))
        return exit_code

    for finding in workspace_findings:
        print(f"  - {finding}")

    if not outcomes:
        print(
            "FAIL: no closure profile discovered -- there is no cluster to close, and an empty "
            "closure is not a release (run `pipeline.py validate-closure` if you expected one)"
        )
        return EXIT_BLOCKED

    for outcome in sorted(outcomes, key=lambda o: o.cluster):
        print(outcome.summary())
        for finding in outcome.findings:
            print(f"  - {finding}")

    print(PER_CLUSTER_NOTE)

    if blocked or has_workspace_errors:
        print(f"FAIL: {len(blocked)} cluster(s) blocked, {len(outcomes) - len(blocked)} not blocked")
        return EXIT_BLOCKED

    degraded = [o for o in outcomes if o.status == "degraded"]
    closed = [o for o in outcomes if o.status == "closes"]
    reduced_members = sum(len(o.scope_reduction_members()) for o in degraded)
    scope_note = (
        f"; {reduced_members} scope-reduced obligation(s) remain visible"
        if reduced_members
        else ""
    )
    print(
        f"OK: {len(closed)} cluster(s) close under their declared profile, "
        f"{len(degraded)} released under an accepted degradation record{scope_note}"
    )
    return EXIT_OK


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("workspace", type=Path, help="Workspace root holding specs/_closure/ and ci/manifest/")
    parser.add_argument("--descriptor", type=Path, default=None)
    args = parser.parse_args(argv)

    if not args.workspace.is_dir():
        print(f"error: workspace root does not exist or is not a directory: {args.workspace}", file=sys.stderr)
        return EXIT_INPUT_ERROR
    if not closure_dir_for(args.workspace).is_dir():
        print(
            f"error: no closure directory at {closure_dir_for(args.workspace)} -- "
            "a release gate with nothing to close is not a pass; draft a "
            "closure profile per cluster with "
            "`ligature draft 3 closure-profile-drafting <target> --var work_packages=<JSON array of WP ids>`, then have a human "
            "approve it with `ligature approve <target> --reviewer <human>`",
            file=sys.stderr,
        )
        sys.stderr.write(
            next_action.render_next_action_text(next_action.closure_profile_next_action())
        )
        return EXIT_INPUT_ERROR
    descriptor_path = args.descriptor or (args.workspace / "project-descriptor.json")
    try:
        descriptor = json.loads(descriptor_path.read_text())
    except (OSError, json.JSONDecodeError) as e:
        print(f"error: cannot read project descriptor {descriptor_path}: {e}", file=sys.stderr)
        return EXIT_INPUT_ERROR

    outcomes, workspace_findings = gate_workspace(args.workspace, descriptor)
    return report_outcomes(outcomes, workspace_findings)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
