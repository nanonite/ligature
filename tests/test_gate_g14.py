"""G14 closure gate (chainlink #25).

Each scenario is built as a real workspace on disk -- manifests in
ci/manifest/, achieved assurance in the report.emit path each manifest
declares, bridges under a crate's _bridges/, a C_static report, and a
closure profile in specs/_closure/ -- because every one of those
locations is part of what the gate is asserting, and a test that handed
the gate pre-loaded dicts would not be testing the gate anyone runs.
"""
import copy
import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from gate_g14 import (  # noqa: E402
    Closure,
    EXIT_BLOCKED,
    EXIT_INPUT_ERROR,
    EXIT_OK,
    PER_CLUSTER_NOTE,
    build_provider_index,
    callsite_observation_for_closure,
    check_closure_kind,
    check_degradation_targets,
    closure_context,
    compute_closure,
    cycles,
    gate_workspace,
    load_assurance_reports,
    load_bridges,
    load_manifests,
    looks_like_work_package_manifest,
    main,
    report_outcomes,
    review_log_path,
    strongly_connected_components,
    work_package_manifest_dir_for,
)
import assumption_registry  # noqa: E402
import callsite_decisions  # noqa: E402
import pipeline  # noqa: E402
import project_state  # noqa: E402
import record_assurance as record_assurance_module  # noqa: E402
import review_checkpoint  # noqa: E402
import scope_analysis  # noqa: E402
import scope_reduction  # noqa: E402
import validate_closure  # noqa: E402
from schema_utils import make_validator  # noqa: E402
from generate_promotion_receipt import compute_artifact_manifest  # noqa: E402
from validate_closure import load_degradation_records  # noqa: E402
from generate_promotion_receipt import record_ruling  # noqa: E402
from generate_promotion_receipt import ruling_log_path  # noqa: E402
from record_assurance import concept_segment  # noqa: E402
from extract_c_static import EXTRACTOR_VERSION, compute_source_binding  # noqa: E402
from validate_callsites import load_reports as load_callsite_reports  # noqa: E402

sys.path.insert(0, str(ROOT / "tests"))
from test_validate_closure import valid_degradation, valid_profile  # noqa: E402

REVIEW = {"reviewer": "alice", "reviewed_at": "2026-09-04"}


def kani_fixture_summary(harness: str) -> record_assurance_module.KaniResultSummary:
    assertion = f"{harness}.assertion.1"
    return record_assurance_module.KaniResultSummary(
        checks=(record_assurance_module.KaniCheckResult(
            number=1,
            name=assertion,
            status="SUCCESS",
            description="assertion failed: fixture claim",
        ),),
        successful_claim_assertions=(assertion,),
    )


def default_descriptor() -> dict:
    """A minimal, schema-valid descriptor naming the single crate every
    fixture in this module lives under. Built locally rather than
    imported from test_gate_g9.py's own descriptor_with(), which imports
    FROM this module -- importing it back would be circular."""
    descriptor = json.loads(
        (ROOT / "schemas" / "examples" / "project-descriptor.greenfield.example.json").read_text()
    )
    descriptor["crates"] = [
        {"crate_dir": "crates/scheduler", "contracts_crate": "contracts", "specs_search_root": "crates"}
    ]
    return descriptor


def boundary_contract() -> dict:
    """The boundary BR-SCHED-TQ-001 (see bridge_spec() below) declares as
    its own boundary_id, with callee_guarantees covering that bridge's
    callee_requirement -- without this, load_bridges' own G2 check
    (chainlink #25's fix) rejects the bridge as a dangling reference and
    every "happy path" fixture in this module would fail closed instead
    of closing."""
    return {
        "schema_version": "1.0",
        "boundary_id": "scheduler_dispatch__to__task_queue_pop_ready",
        "caller": {"concept": "Scheduler", "method": "dispatch"},
        "callee": {"concept": "TaskQueue", "method": "pop_ready"},
        "callee_guarantees": ["TaskQueue.C001"],
        "review": dict(REVIEW),
    }


def required_assurance(
    claims=("postcondition-holds",),
    kinds=("creusot-deductive-check",),
    scope=None,
    allowed=(),
) -> dict:
    profile = {
        "required_claims": list(claims),
        "accepted_evidence_kinds": list(kinds),
        "trust_policy": {"assumptions_allowed": list(allowed)},
    }
    if scope:
        profile["minimum_scope"] = scope
    return profile


def certificate_path(obligation: str) -> str:
    """Where this fixture keeps the why3find certificate for an
    obligation: `verif/<concept>/proof.json`, under a directory named
    for the obligation's concept -- exactly the anchor
    record-assurance's `certificate_path_for` requires before recording
    and gate-g14 re-checks on every run (chainlink #92)."""
    return f"verif/{concept_segment(obligation)}/proof.json"


def achieved(
    kind="creusot-deductive-check", claim="postcondition-holds", assumptions=(), scope=None,
    proof_targets=None,
) -> dict:
    verifier = {
        "creusot-deductive-check": "creusot",
        "kani-bounded-model-check": "kani",
        "verus-deductive-check": "verus",
    }[kind]
    if not scope:
        # An obligation record is backed by a certificate (chainlink
        # #92): gate-g14 re-opens every proof_targets before trusting
        # the record, so the fixture records one the same way
        # record-assurance always does. Callers with no certificate to
        # name (a pure satisfies() unit test, a bridge record) keep the
        # inert scope -- those never pass through gate_cluster.
        scope = {"proof_targets": proof_targets} if proof_targets else {"input_domain": "all"}
    return {
        "schema_version": "1.0",
        "claim": {"kind": claim, "result": "pass"},
        "evidence": {
            "kind": kind,
            "verifier": verifier,
            # record-assurance derives harness (like verifier and kind)
            # from the manifest's own harness -- gate-g14 re-derives it
            # the same way (chainlink #92).
            "harness": verifier,
            "scope": scope,
        },
        "trust": {"assumptions": list(assumptions)},
        "support": {"status": "supported"},
        "config": {
            "toolchain": "nightly-2026-05-01",
            "target": "x86_64-unknown-linux-gnu",
            "features": ["default"],
        },
    }


def manifest(
    work_package,
    provided=(),
    required=(),
    bridges=(),
    promotion_id="PROM-SCHEDULER-CORE-001",
    functions=None,
) -> dict:
    return {
        "schema": "work-package-manifest/1.0",
        "work_package": work_package,
        "issue": "chainlink:900",
        "depends_on": [],
        "coupling_notes": [],
        "scheduling_rule": "reverse-dependency-order",
        "functions": list(functions) if functions is not None else ["scheduler::x"],
        "obligations": [obligation for obligation, _ in provided],
        "provenance": {
            "base_commit": "a1b2c3d",
            "promotion_id": promotion_id,
            "artifact_set_hash": "sha256:" + "2" * 64,
            "toolchain": "nightly-2026-05-01",
            "target": "x86_64-unknown-linux-gnu",
            "features": ["default"],
        },
        "gate_integrity": [{"runner": "scripts/gate_g14.py", "hash": "sha256:" + "3" * 64}],
        "write_policy": {
            "allowed_write_set": ["crates/scheduler/src/"],
            "protected_write_set": ["crates/*/specs/**"],
            "on_conflict": "raise_change_request",
        },
        "definition_of_done": {
            "provided_guarantees": [
                {
                    "obligation_id": obligation,
                    "required_assurance": assurance,
                    # The verifier this work package records its evidence
                    # with -- record-assurance derives evidence.kind,
                    # verifier and harness from exactly this field, and
                    # gate-g14 re-derives them against it (chainlink #92).
                    "harness": "creusot",
                }
                for obligation, assurance in provided
            ],
            "required_preconditions_to_establish": [
                {
                    "bridge_id": bridge_id,
                    "required_assurance": required_assurance(("callee-precondition-established",)),
                    "callsite_requirement": "all-discovered-resolved",
                }
                for bridge_id in bridges
            ],
            "required_guarantees": [
                {"obligation_id": obligation, "assume_during_check": True, "required_assurance": assurance}
                for obligation, assurance in required
            ],
            "trusted_assumptions": [],
        },
        "gates": [{"id": "prove", "runner": "cargo", "args": ["creusot"]}],
        "failure_policy": {
            "verifier_timeout": "raise_change_request(kind=budget_or_assumption)",
            "obligation_unprovable": "raise_change_request(kind=contract_revision)",
            "missing_callee_guarantee": "raise_change_request(kind=missing_contract)",
            "unintended_call_edge": "raise_change_request(kind=interaction_revision)",
            "unresolved_callsite": "raise_change_request(kind=callsite_unresolved)",
            "forbidden": ["weaken_or_delete_contract"],
        },
        "report": {"emit": f"ci/results/{work_package}.json", "per_obligation_assurance_record": True},
    }


def bridge_spec(
    bridge_id="BR-SCHED-TQ-001",
    protocol_class="pairwise",
    boundary_id="scheduler_dispatch__to__task_queue_pop_ready",
    callee_requirement="TaskQueue.C001",
    caller="Scheduler",
) -> dict:
    return {
        "schema_version": "1.0",
        "bridge_id": bridge_id,
        "boundary_id": boundary_id,
        "callee_requirement": callee_requirement,
        "available_contract_facts": [{"obligation_id": f"{caller}.C010", "role": "caller-precondition"}],
        "target_expression": f"{callee_requirement}(args, callee_state)",
        "protocol_class": protocol_class,
        "bridge_logic": {
            # `args` is declared because the premise below uses it: #47's
            # compiler is total-or-rejecting, so an under-declared binding
            # set is a compile error, not a shrug.
            "bindings": {"caller_self": caller, "args": {"now": "Time"}},
            "premises": ["caller_self.ready(args.now)"],
            "conclusion": {"obligation_id": callee_requirement},
        },
        "review": dict(REVIEW),
    }


def unresolved_callsites(
    concept="Scheduler",
    method="dispatch",
    count=0,
    risk_tier="medium",
    path="crates/scheduler/src/lib.rs",
) -> list[dict]:
    callsites = []
    for index in range(count):
        callsites.append({
            "callsite_id": f"CS-{concept.upper()}-{method.upper().replace('_', '-')}-{index + 1:03d}",
            "call_class": "unresolved-indirect-call",
            "caller": {"concept": concept, "method": method},
            "unresolved_expression": "hook(...)",
            "source": {
                "path": path,
                "symbol": f"{concept}::{method}",
                "line": 10 + index,
                "syntax_hash": "sha256:" + "a" * 64,
            },
            "risk_tier": risk_tier,
            "risk_tier_source": "extractor-default" if risk_tier == "medium" else "human",
            **(
                {}
                if risk_tier == "medium"
                else {"risk_review": dict(REVIEW)}
            ),
        })
    return callsites


def callsite_report(unresolved=0, risk_tier="medium") -> dict:
    callsites = unresolved_callsites(
        concept="Scheduler",
        method="dispatch",
        count=unresolved,
        risk_tier=risk_tier,
    )
    return {
        "schema_version": "1.1",
        "report_id": "crates_scheduler",
        "crate_dir": "crates/scheduler",
        "source_binding": {
            "algorithm": "sha256",
            "digest": "sha256:" + "a" * 64,
            "file_count": 1,
        },
        "coverage_scope": {
            "extractor": "coarse-syntactic-callgraph",
            "extractor_version": EXTRACTOR_VERSION,
            "extractor_backing": "syntactic",
            "supported_call_forms": ["associated-path-call"],
            "unsupported_call_forms": ["macro-expanded-call"],
            "completeness_claim": "discovered-lower-bound",
        },
        "config_scope": {"target": "x86_64-unknown-linux-gnu", "features": [], "cfg": []},
        "attribution_scope": {
            "scanned_item_kinds": ["inherent-impl-method", "trait-impl-method"],
            "local_concepts": ["Scheduler", "TaskQueue"],
            "unattributed_call_sites": 0,
            "out_of_scope_call_sites": 0,
            "macro_invocations": 0,
        },
        "callsites": callsites,
        "callsite_coverage": {"discovered": len(callsites), "resolved": 0, "unresolved": len(callsites)},
    }


class Workspace:
    """A three-work-package chain: WP-A -> WP-B -> WP-C, so every test
    below is exercising a genuinely TRANSITIVE closure (the cluster names
    WP-A only; WP-C is two hops away and still fully checked)."""

    def __init__(self, root: Path):
        self.root = root
        self.descriptor = default_descriptor()
        self.write("project-descriptor.json", self.descriptor)
        source = self.root / "crates" / "scheduler" / "src" / "lib.rs"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(
            "pub struct Scheduler; pub struct TaskQueue; "
            "impl Scheduler { pub fn dispatch(&self) {} }\n"
        )
        self.write(
            "crates/scheduler/specs/_boundaries/scheduler_dispatch__to__task_queue_pop_ready.json",
            boundary_contract(),
        )
        self.write("ci/manifest/WP-A.json", manifest(
            "WP-A",
            provided=[("Scheduler.C001", required_assurance())],
            required=[("TaskQueue.C003", required_assurance())],
            bridges=["BR-SCHED-TQ-001"],
            # The default C_static fixture's caller is Scheduler::dispatch.
            # chainlink #213's same-crate attribution needs the work package
            # that owns it to say so, exactly as a generated manifest does.
            functions=["scheduler::Scheduler::dispatch"],
        ))
        self.write("ci/manifest/WP-B.json", manifest(
            "WP-B",
            provided=[("TaskQueue.C003", required_assurance())],
            required=[("Clock.C007", required_assurance())],
            promotion_id="PROM-DEPENDENCIES-001",
        ))
        self.write("ci/manifest/WP-C.json", manifest(
            "WP-C",
            provided=[("Clock.C007", required_assurance())],
            promotion_id="PROM-DEPENDENCIES-001",
        ))
        self.write("ci/results/WP-A.json", {
            "schema_version": "1.0",
            "work_package": "WP-A",
            "obligation_records": [
                {
                    "obligation_id": "Scheduler.C001",
                    "record": achieved(proof_targets=certificate_path("Scheduler.C001")),
                }
            ],
            "bridge_records": [
                {
                    "bridge_id": "BR-SCHED-TQ-001",
                    "record": achieved(claim="callee-precondition-established"),
                }
            ],
        })
        self.write("ci/results/WP-B.json", {
            "schema_version": "1.0",
            "work_package": "WP-B",
            "obligation_records": [
                {
                    "obligation_id": "TaskQueue.C003",
                    "record": achieved(proof_targets=certificate_path("TaskQueue.C003")),
                }
            ],
            "bridge_records": [],
        })
        self.write("ci/results/WP-C.json", {
            "schema_version": "1.0",
            "work_package": "WP-C",
            "obligation_records": [
                {
                    "obligation_id": "Clock.C007",
                    "record": achieved(proof_targets=certificate_path("Clock.C007")),
                }
            ],
            "bridge_records": [],
        })
        self.write("crates/scheduler/specs/_bridges/BR-SCHED-TQ-001.json", bridge_spec())
        self.write("ci/results/c_static/crates_scheduler.json", callsite_report())
        profile = valid_profile()
        profile["work_packages"] = ["WP-A"]
        self.write("specs/_closure/scheduler-core.json", profile)
        # The certificates the records above name: gate-g14 re-opens
        # every proof_targets (chainlink #92), so the fixture needs the
        # real why3find files on disk, under each obligation's concept
        # directory, or the happy path would fail closed.
        for obligation in ("Scheduler.C001", "TaskQueue.C003", "Clock.C007"):
            self.write_certificate(obligation)

    def add_sibling_cluster(
        self,
        cluster: str = "other-core",
        work_package: str = "WP-OTHER",
        crate_dir: str = "crates/other",
        obligation: str = "Other.C001",
        unresolved: int = 0,
        risk_tier: str = "medium",
    ) -> None:
        """A second, independent Creusot-owned cluster in its OWN crate.

        chainlink #213's sibling-isolation tests need two complete clusters
        whose C_static observations are per-crate artifacts. Giving the
        sibling its own crate (and manifest functions in it) is what makes
        "this cluster's own report" a meaningful distinction; the older
        WP-KANI helper deliberately reuses the scheduler crate because its
        CG3 tests are about verifier capability, not call-site scope."""
        crate_identifier = Path(crate_dir).name.replace("-", "_")
        if not any(crate["crate_dir"] == crate_dir for crate in self.descriptor["crates"]):
            self.descriptor["crates"].append(
                {
                    "crate_dir": crate_dir,
                    "contracts_crate": "contracts",
                    "specs_search_root": "crates",
                }
            )
            self.write("project-descriptor.json", self.descriptor)

        source = self.root / crate_dir / "src" / "lib.rs"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(
            "pub struct Other; impl Other { pub fn run(&self) {} }\n"
        )

        sibling_manifest = manifest(
            work_package,
            provided=[(obligation, required_assurance())],
            promotion_id="PROM-OTHER-CORE-001",
        )
        sibling_manifest["functions"] = [f"{crate_identifier}::Other::run"]
        sibling_manifest["write_policy"]["allowed_write_set"] = [f"{crate_dir}/src/"]
        self.write(f"ci/manifest/{work_package}.json", sibling_manifest)
        self.write(f"ci/results/{work_package}.json", {
            "schema_version": "1.0",
            "work_package": work_package,
            "obligation_records": [
                {
                    "obligation_id": obligation,
                    "record": achieved(proof_targets=certificate_path(obligation)),
                }
            ],
            "bridge_records": [],
        })
        self.write_certificate(obligation)

        profile = valid_profile()
        profile["cluster"] = cluster
        profile["work_packages"] = [work_package]
        self.write(f"specs/_closure/{cluster}.json", profile)

        report = callsite_report(unresolved=unresolved, risk_tier=risk_tier)
        # Derive the file stem from the whole crate directory, not the
        # normalized identifier: two declared crates may share an identifier
        # (`crates/shared` and `other/shared`) and still need two reports on
        # disk for the collision tests to be meaningful.
        report["report_id"] = crate_dir.replace("/", "_")
        report["crate_dir"] = crate_dir
        report["attribution_scope"]["local_concepts"] = ["Other"]
        for index, callsite in enumerate(report["callsites"]):
            callsite["callsite_id"] = f"CS-OTHER-RUN-{index + 1:03d}"
            callsite["caller"] = {"concept": "Other", "method": "run"}
            callsite["source"] = {
                **callsite["source"],
                "path": f"{crate_dir}/src/lib.rs",
                "symbol": "Other::run",
            }
        self.write(f"ci/results/c_static/{report['report_id']}.json", report)

    def add_same_crate_sibling_cluster(
        self,
        cluster: str = "same-crate-core",
        work_package: str = "WP-OTHER-SAME",
        obligation: str = "Other.C001",
        unresolved: int = 0,
        risk_tier: str = "medium",
        own_unresolved: int = 0,
        own_risk_tier: str = "medium",
        functions=None,
    ) -> None:
        """A complete sibling cluster whose work package lives in the
        SAME crate as scheduler-core.

        C_static is observed per crate, so both clusters share one report.
        The report therefore carries the two clusters' unresolved call
        sites side by side -- Scheduler::dispatch for the scheduler
        closure and Other::run for this sibling -- and attribution has to
        separate them by the caller each manifest `functions[]` path
        names. The earlier per-crate fix could not: it summed the whole
        report for whoever owned the crate.
        """
        crate_dir = "crates/scheduler"
        source = self.root / crate_dir / "src" / "lib.rs"
        source.parent.mkdir(parents=True, exist_ok=True)
        text = source.read_text() if source.is_file() else ""
        if "struct Other" not in text:
            source.write_text(
                text + "pub struct Other; impl Other { pub fn run(&self) {} }\n"
            )

        sibling_manifest = manifest(
            work_package,
            provided=[(obligation, required_assurance())],
            promotion_id="PROM-SAME-CRATE-001",
            functions=functions or ["scheduler::Other::run"],
        )
        sibling_manifest["write_policy"]["allowed_write_set"] = [f"{crate_dir}/src/"]
        self.write(f"ci/manifest/{work_package}.json", sibling_manifest)
        self.write(f"ci/results/{work_package}.json", {
            "schema_version": "1.0",
            "work_package": work_package,
            "obligation_records": [
                {
                    "obligation_id": obligation,
                    "record": achieved(proof_targets=certificate_path(obligation)),
                }
            ],
            "bridge_records": [],
        })
        self.write_certificate(obligation)

        sibling_medium = unresolved if risk_tier == "medium" or risk_tier in ("high", "critical") else 0
        profile = valid_profile()
        profile["cluster"] = cluster
        profile["work_packages"] = [work_package]
        profile["conditions"]["unresolved_indirect_calls_at_or_above_medium"] = sibling_medium
        self.write(f"specs/_closure/{cluster}.json", profile)

        report = callsite_report(unresolved=own_unresolved, risk_tier=own_risk_tier)
        report["attribution_scope"]["local_concepts"] = ["Scheduler", "TaskQueue", "Other"]
        report["callsites"].extend(unresolved_callsites(
            concept="Other",
            method="run",
            count=unresolved,
            risk_tier=risk_tier,
            path=f"{crate_dir}/src/lib.rs",
        ))
        report["callsite_coverage"] = {
            "discovered": len(report["callsites"]),
            "resolved": 0,
            "unresolved": len(report["callsites"]),
        }
        self.write("ci/results/c_static/crates_scheduler.json", report)
        human_tiers = [
            callsite for callsite in report["callsites"]
            if callsite.get("risk_tier_source") == "human"
        ]
        if human_tiers:
            # A low tier is a recorded human decision (chainlink #211), so
            # the fixture records one instead of leaving a hand-edited tier
            # that G1b would refuse before attribution was ever reached.
            callsite_decisions.apply_decisions(
                self.root,
                load_callsite_reports(self.root, require_decision_provenance=False),
                [
                    {
                        "callsite_id": callsite["callsite_id"],
                        "risk_tier": callsite["risk_tier"],
                        "rationale": "fixture: reviewed same-crate call-site tier",
                    }
                    for callsite in human_tiers
                ],
                reviewer="alice",
                decided_at="2026-11-18",
            )

    def write(self, relative: str, data: dict) -> Path:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if relative.startswith("ci/results/c_static/") and isinstance(data, dict):
            data["schema_version"] = "1.1"
            data["coverage_scope"]["extractor_version"] = EXTRACTOR_VERSION
            crate_root = self.root / data["crate_dir"]
            data["source_binding"] = compute_source_binding(
                crate_root, data["crate_dir"], data["config_scope"]
            )
        path.write_text(json.dumps(data, indent=2))
        return path

    def read(self, relative: str) -> dict:
        return json.loads((self.root / relative).read_text())

    def patch(self, relative: str, mutate) -> None:
        data = self.read(relative)
        mutate(data)
        self.write(relative, data)

    def write_assumption_registry(self, assumption_id="ASM-clock-monotonic", text="The clock is monotonic.") -> None:
        self.write("specs/_assumptions/registry.json", {
            "schema_version": "1.0",
            "entries": [{
                "assumption_id": assumption_id,
                "canonical_text": text,
                "content_hash": assumption_registry.canonical_assumption_hash(text),
                "tracking_issue": "chainlink:713",
                "provenance": [{"action": "added", "actor": "alice", "at": "2026-09-18"}],
            }],
        })

    def write_certificate(self, obligation: str) -> Path:
        """A why3find proof certificate for an obligation at
        `verif/<concept>/proof.json`, in the shape `cargo creusot` leaves
        behind (a proved goal carries a prover result) -- the artifact
        record-assurance reads before recording and gate-g14 re-opens on
        every run (chainlink #92)."""
        path = self.root / certificate_path(obligation)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "profile": [],
            "proofs": {"Coma": {"vc_default": {"prover": "z3", "time": 0.01}}},
        }))
        return path

    def add_kani_harness(self, work_package: str, obligation: str, harness: str) -> None:
        """Give a Kani fixture a named, source-pinned harness definition."""
        manifest_path = self.root / f"ci/manifest/{work_package}.json"
        manifest_data = json.loads(manifest_path.read_text())
        guarantee_entry = next(
            entry
            for entry in manifest_data["definition_of_done"]["provided_guarantees"]
            if entry["obligation_id"] == obligation
        )
        guarantee_entry["harness"] = harness
        self.write(f"ci/manifest/{work_package}.json", manifest_data)

        crate_root = self.root / "crates/scheduler"
        source_root = crate_root / "src"
        source_root.mkdir(parents=True, exist_ok=True)
        (source_root / f"{harness}.rs").write_text(
            f"#[kani::proof]\nfn {harness}() {{ assert!(1u8 == 1u8); }}\n"
        )
        (crate_root / "Cargo.toml").write_text(
            '[package]\nname = "scheduler"\nversion = "0.1.0"\nedition = "2021"\n'
        )
        (crate_root / "Cargo.lock").write_text(
            '# generated fixture lockfile\nversion = 4\n'
        )
        self.rebind_c_static()

    def rebind_c_static(self) -> None:
        report_path = self.root / "ci/results/c_static/crates_scheduler.json"
        if not report_path.is_file():
            return
        report = json.loads(report_path.read_text())
        report["source_binding"] = compute_source_binding(
            self.root / report["crate_dir"], report["crate_dir"], report["config_scope"]
        )
        report_path.write_text(json.dumps(report, indent=2))

    def bind_kani_record(self, work_package: str, obligation: str, harness: str) -> None:
        """Bind the fixture ledger to its exact named Kani rerun target."""
        manifest_data = self.read(f"ci/manifest/{work_package}.json")
        record_path = f"ci/results/{work_package}.json"
        report = self.read(record_path)
        entry = next(item for item in report["obligation_records"] if item["obligation_id"] == obligation)
        record = entry["record"]
        source_hash, _mtime, _newest = record_assurance_module.rust_source_snapshot(
            self.root, manifest_data
        )
        _source, harness_hash = record_assurance_module.kani_harness_source(
            self.root, self.root / "crates/scheduler", manifest_data, harness
        )
        record["evidence"].update(
            {
                "kind": "kani-bounded-model-check",
                "verifier": "kani",
                "harness": harness,
                "scope": {
                    "proof_targets": record_assurance_module.kani_target(
                        self.root, self.root / "crates/scheduler", harness
                    ),
                    "input_domain": f"the bounded model encoded by Kani harness {harness}",
                    "kani_source_sha256": source_hash,
                    "kani_harness_sha256": harness_hash,
                    "kani_version": record_assurance_module.KANI_VERSION,
                    "kani_result_summary": kani_fixture_summary(harness).as_scope_value(),
                },
            }
        )
        self.write(record_path, report)

    DEGRADATION_RECORD = "specs/_closure/scheduler-core.degradation.json"

    def add_scope_reduction(
        self,
        *,
        cluster="scheduler-core",
        work_package="WP-B",
        obligation_ids=("TaskQueue.C003",),
        functions=(),
        verifier="kani",
        tool_version="0.67.0",
        capability_gap="kani-ssse3-intrinsic-lowering",
    ):
        """Record a real reviewed reduction through the #238 ledger API.

        The evidence file and the manifest region are real, so the gate
        reads exactly the ledger a pilot would have written."""
        self.write(
            "analysis/kani-attempt.log",
            "16 harnesses verify; 1 fails on the pshufb intrinsic\n",
        )
        # The verb requires the cluster's profile to own the work package. This
        # fixture reduces a package reached only transitively from the profile,
        # so list it for the duration of the call and restore the profile.
        profile_path = self.root / "specs" / "_closure" / f"{cluster}.json"
        original = profile_path.read_text()
        profile = json.loads(original)
        if work_package not in profile.get("work_packages", []):
            profile["work_packages"] = [*profile.get("work_packages", []), work_package]
            profile_path.write_text(json.dumps(profile))
        try:
            return scope_reduction.reduce_scope(
                workspace_root=self.root,
                cluster=cluster,
                work_package=work_package,
                functions=list(functions),
                obligation_ids=list(obligation_ids),
                reason="the pinned verifier cannot lower this region",
                capability_gap=capability_gap,
                evidence_path="analysis/kani-attempt.log",
                verifier=verifier,
                tool_version=tool_version,
                reviewer="alice",
            )
        finally:
            profile_path.write_text(original)

    def approve_record(self, relative=None, review=None) -> None:
        """Append the audit entry review_checkpoint.approve() would have
        written for a degradation record, so the record's own `review`
        block is PROVENANCED (chainlink #97).

        The log is workspace-scoped (review_checkpoint.review_log_path),
        which is the whole point of approve_record living here rather
        than in a shared tmpdir: a gate reading a different log than the
        one approve() appends to is the cwd-relative bug this pipeline has
        already paid for twice."""
        relative = relative or self.DEGRADATION_RECORD
        review = review or REVIEW
        log = self.root / "ci" / "results" / "review_log.jsonl"
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a") as stream:
            stream.write(json.dumps({
                "target_path": str(self.root / relative),
                "classification": "new",
                "reviewer": review["reviewer"],
                "reviewed_at": review["reviewed_at"],
                "validation": "checked",
                "logged_at": "2026-09-04T12:00:00+00:00",
            }) + "\n")

    def rule_on_record(self, relative=None, verdict="ratified") -> None:
        """Append the human ruling generate_promotion_receipt.
        record_ruling() would have written over the record's CURRENT
        bytes -- its `artifacts[].hash` comes from the same
        compute_artifact_manifest() the gate re-computes with, so
        ratify-then-edit stops covering the record (chainlink #82's
        hash-pinning, now load-bearing for a degradation record too)."""
        relative = relative or self.DEGRADATION_RECORD
        log = self.root / "ci" / "results" / "human_rulings.jsonl"
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a") as stream:
            stream.write(json.dumps({
                "artifacts": compute_artifact_manifest(self.root, [relative]),
                "verdict": verdict,
                "reviewer": "alice",
                "ruled_at": "2026-09-05",
                "logged_at": "2026-09-05T12:00:00+00:00",
            }) + "\n")

    def write_accepted_record(self, record, relative=None, verdict="ratified") -> Path:
        """A degradation record that may actually RELEASE a cluster
        under chainlink #97: written, then provenanced against the
        approval log, then ratified over its exact bytes. Every test
        below that expects a `degraded` outcome goes through here, so
        the release route those tests exercise is the real one -- a
        plain `write()` of a record is now, correctly, not enough."""
        relative = relative or self.DEGRADATION_RECORD
        path = self.write(relative, record)
        self.approve_record(relative)
        self.rule_on_record(relative, verdict)
        return path

    def outcomes(self):
        kani_harnesses = []
        for path in (self.root / "ci/manifest").glob("*.json"):
            try:
                data = json.loads(path.read_text())
            except (OSError, json.JSONDecodeError):
                continue  # Let gate_workspace report the bad manifest itself.
            kani_harnesses.extend(
                entry["harness"]
                for entry in data.get("definition_of_done", {}).get("provided_guarantees", [])
                if isinstance(entry, dict)
                and isinstance(entry.get("harness"), str)
                and entry["harness"].startswith("kani_")
            )
        if kani_harnesses:
            with patch(
                "record_assurance.run_kani",
                side_effect=lambda _crate_root, _manifest, harness: kani_fixture_summary(harness),
            ):
                return gate_workspace(self.root, self.descriptor)
        return gate_workspace(self.root, self.descriptor)

    def cluster(self, name="scheduler-core"):
        outcomes, workspace_findings = self.outcomes()
        found = next(o for o in outcomes if o.cluster == name)
        return found, workspace_findings

    def run(self) -> tuple[int, str]:
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            outcomes, workspace_findings = self.outcomes()
            code = report_outcomes(outcomes, workspace_findings)
        return code, buffer.getvalue()


def make_closure_kani_only(ws: Workspace) -> None:
    """Every achieved record in the closure -- obligation and bridge
    alike -- a Kani result, with the profile agreeing that Kani owns the
    cluster and the kind is `bounded`. This is the shape where CG3's
    question is live and the artifacts cannot answer it: which callees
    are generic is type information nothing here carries.

    Module level rather than a method on `DeclaredConditionTest` so the
    CG3 exception's own test class (chainlink #100) builds the same
    workspace the declared-bit tests do, instead of a second,
    drifting copy of this rewrite."""
    harnesses = {
        "WP-A": ("Scheduler.C001", "kani_wp_a"),
        "WP-B": ("TaskQueue.C003", "kani_wp_b"),
        "WP-C": ("Clock.C007", "kani_wp_c"),
    }
    for name, (obligation, harness) in harnesses.items():
        ws.patch(f"ci/manifest/{name}.json", lambda d: [
            entry["required_assurance"].update(
                {"accepted_evidence_kinds": ["kani-bounded-model-check"]}
            )
            for entry in (
                d["definition_of_done"]["provided_guarantees"]
                + d["definition_of_done"]["required_guarantees"]
                + d["definition_of_done"]["required_preconditions_to_establish"]
            )
        ])
        # G14 now requires Kani's manifest-named harness and reruns it.
        ws.add_kani_harness(name, obligation, harness)
    for name, (obligation, harness) in harnesses.items():
        ws.patch(f"ci/results/{name}.json", lambda d: [
            entry["record"]["evidence"].update(
                {"kind": "kani-bounded-model-check", "verifier": "kani", "harness": harness}
            )
            for entry in d["obligation_records"] + d["bridge_records"]
        ])
        ws.bind_kani_record(name, obligation, harness)
    ws.patch(
        "specs/_closure/scheduler-core.json",
        lambda d: (
            d.update({"closure_kind": "bounded"}),
            d["conditions"].update({"owning_verifier": "kani"}),
        ),
    )


class GateTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Workspace(Path(self._tmp.name))

    def tearDown(self):
        self._tmp.cleanup()

    def errors(self, outcome) -> list[str]:
        return [str(f) for f in outcome.findings if f.severity == "error"]

    def degraded(self, outcome) -> list[str]:
        return [str(f) for f in outcome.findings if f.severity == "degraded"]


class DegradationTargetTest(GateTestCase):
    """chainlink #253: a degradation record must locate its shortfall on
    a real target, and a cluster-local CG3 gap with no boundary or bridge
    uses its own obligations rather than an invented edge."""

    CG3 = "generic_callees_type_universal_or_creusot_owned"
    BRIDGE = "crates/scheduler/specs/_bridges/BR-SCHED-TQ-001.json"
    BOUNDARY = (
        "crates/scheduler/specs/_boundaries/"
        "scheduler_dispatch__to__task_queue_pop_ready.json"
    )
    LOCAL_BOUNDARY_ID = "scheduler_dispatch__to__task_queue_pop_ready"
    LOCAL_BRIDGE_ID = "BR-SCHED-TQ-001"
    SIBLING_CRATE = "crates/other"
    SIBLING_BOUNDARY_ID = "other_run__to__sibling_pop"
    SIBLING_BRIDGE_ID = "BR-OTHER-TQ-001"

    def add_sibling_edge_artifacts(self, protocol_class="pairwise") -> None:
        """A second, independent crate with a genuinely valid boundary and
        bridge that a sibling work package requires. No sibling closure
        profile is written, so this workspace's only gated cluster stays
        scheduler-core and a CLI exit code can be read without a blocked
        sibling outcome masking it."""
        if not any(
            crate["crate_dir"] == self.SIBLING_CRATE
            for crate in self.ws.descriptor["crates"]
        ):
            self.ws.descriptor["crates"].append(
                {
                    "crate_dir": self.SIBLING_CRATE,
                    "contracts_crate": "contracts",
                    "specs_search_root": "crates",
                }
            )
            self.ws.write("project-descriptor.json", self.ws.descriptor)
        source = self.ws.root / self.SIBLING_CRATE / "src" / "lib.rs"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(
            "pub struct Other; pub struct Sibling; "
            "impl Other { pub fn run(&self) {} }\n"
        )
        self.ws.write(
            f"{self.SIBLING_CRATE}/specs/_boundaries/{self.SIBLING_BOUNDARY_ID}.json",
            {
                "schema_version": "1.0",
                "boundary_id": self.SIBLING_BOUNDARY_ID,
                "caller": {"concept": "Other", "method": "run"},
                "callee": {"concept": "Sibling", "method": "pop"},
                "callee_guarantees": ["Sibling.C001"],
                "review": dict(REVIEW),
            },
        )
        self.ws.write(
            f"{self.SIBLING_CRATE}/specs/_bridges/{self.SIBLING_BRIDGE_ID}.json",
            bridge_spec(
                bridge_id=self.SIBLING_BRIDGE_ID,
                protocol_class=protocol_class,
                boundary_id=self.SIBLING_BOUNDARY_ID,
                callee_requirement="Sibling.C001",
                caller="Other",
            ),
        )
        sibling = manifest(
            "WP-OTHER",
            provided=[("Other.C001", required_assurance())],
            bridges=[self.SIBLING_BRIDGE_ID],
            promotion_id="PROM-OTHER-CORE-001",
            functions=["other::Other::run"],
        )
        sibling["write_policy"]["allowed_write_set"] = [f"{self.SIBLING_CRATE}/src/"]
        self.ws.write("ci/manifest/WP-OTHER.json", sibling)

    def add_dependency_edge_artifacts(
        self, work_package="WP-C", bridge_id="BR-CLOCK-TQ-001",
        boundary_id="clock_tick__to__clock_reset", protocol_class="non-pairwise",
    ) -> None:
        """Give an in-closure dependency (WP-C, reached through WP-A's
        required guarantee to WP-B and WP-B's to WP-C) its own valid
        bridge and boundary, so a target reached only through the
        dependency closure can be exercised."""
        self.ws.write(
            f"crates/scheduler/specs/_boundaries/{boundary_id}.json",
            {
                "schema_version": "1.0",
                "boundary_id": boundary_id,
                "caller": {"concept": "Clock", "method": "tick"},
                "callee": {"concept": "Clock", "method": "reset"},
                "callee_guarantees": ["Clock.C002"],
                "review": dict(REVIEW),
            },
        )
        self.ws.write(
            f"crates/scheduler/specs/_bridges/{bridge_id}.json",
            bridge_spec(
                bridge_id=bridge_id,
                protocol_class=protocol_class,
                boundary_id=boundary_id,
                callee_requirement="Clock.C002",
                caller="Clock",
            ),
        )
        self.ws.patch(
            f"ci/manifest/{work_package}.json",
            lambda data: data["definition_of_done"][
                "required_preconditions_to_establish"
            ].append({
                "bridge_id": bridge_id,
                "required_assurance": required_assurance(
                    ("callee-precondition-established",)
                ),
                "callsite_requirement": "all-discovered-resolved",
            }),
        )
        self.ws.patch(
            f"ci/results/{work_package}.json",
            lambda data: data["bridge_records"].append({
                "bridge_id": bridge_id,
                "record": achieved(claim="callee-precondition-established"),
            }),
        )

    def fail_pairwise_and_accept(self, affected_edges) -> dict:
        condition = "protocol_class_all_pairwise"
        self.ws.write(self.BRIDGE, bridge_spec(protocol_class="non-pairwise"))
        self.ws.patch(
            "specs/_closure/scheduler-core.json",
            lambda data: data["conditions"].update({condition: False}),
        )
        record = valid_degradation()
        record["failed_conditions"] = [condition]
        record["affected_edges"] = list(affected_edges)
        self.ws.write_accepted_record(record)
        return record

    def no_edge_kani_cluster(self) -> None:
        """The pilot's shape: a Kani-owned CG3 cluster with no boundary
        or bridge artifact. Remove the fixture's edge artifacts and the
        bridge requirement/record so nothing but the CG3 gap remains."""
        make_closure_kani_only(self.ws)
        shutil.rmtree(self.ws.root / "crates/scheduler/specs/_bridges", ignore_errors=True)
        shutil.rmtree(self.ws.root / "crates/scheduler/specs/_boundaries", ignore_errors=True)
        self.ws.patch(
            "ci/manifest/WP-A.json",
            lambda data: data["definition_of_done"].__setitem__(
                "required_preconditions_to_establish", []
            ),
        )
        self.ws.patch("ci/results/WP-A.json", lambda data: data["bridge_records"].clear())

    def cg3_obligation_record(self, target="obligation:Scheduler.C001", ceiling="per-instantiation") -> dict:
        record = valid_degradation()
        record["failed_conditions"] = [self.CG3]
        record["capability_gap"] = "CG3"
        record["ceiling"] = ceiling
        record["tracking_issue"] = "chainlink:253"
        record["affected_edges"] = [target]
        return record

    def test_a_no_edge_local_cg3_cluster_releases_on_its_own_obligation(self):
        """Obligations are supported targets precisely so this cluster
        can release honestly without inventing an edge."""
        self.no_edge_kani_cluster()
        record = self.cg3_obligation_record()
        self.ws.write_accepted_record(record)

        outcome, _ = self.ws.cluster()
        self.assertEqual(self.errors(outcome), [])
        self.assertEqual(outcome.status, "degraded")
        self.assertEqual(outcome.degraded_conditions, (self.CG3,))
        self.assertEqual(
            outcome.as_dict()["degradation"]["affected_edges"],
            ["obligation:Scheduler.C001"],
        )
        code, printed = self.ws.run()
        self.assertEqual(code, EXIT_OK, printed)
        self.assertIn("released under an accepted degradation record", printed)
        self.assertIn("obligation:Scheduler.C001", outcome.as_dict()["degradation"]["affected_edges"])

    def test_an_obligation_outside_the_cluster_scope_blocks(self):
        """The canonical loader only knows the obligation exists; the
        gate requires it to be in THIS cluster's closure scope. A
        sibling's obligation cannot locate this cluster's gap."""
        condition = "protocol_class_all_pairwise"
        self.ws.write(self.BRIDGE, bridge_spec(protocol_class="non-pairwise"))
        self.ws.patch(
            "specs/_closure/scheduler-core.json",
            lambda d: d["conditions"].update({condition: False}),
        )
        self.ws.write(
            "ci/manifest/WP-OTHER.json",
            manifest("WP-OTHER", provided=[("Other.C001", required_assurance())]),
        )
        record = valid_degradation()
        record["failed_conditions"] = [condition]
        record["affected_edges"] = ["obligation:Other.C001"]
        self.ws.write_accepted_record(record)

        outcome, _ = self.ws.cluster()
        self.assertEqual(outcome.status, "blocked")
        self.assertTrue(
            any(
                "does not locate its shortfall in a real target" in error
                and "Other.C001" in error
                for error in self.errors(outcome)
            ),
            self.errors(outcome),
        )
        self.assertEqual(self.degraded(outcome), [], "the record must excuse nothing")
        code, printed = self.ws.run()
        self.assertEqual(code, EXIT_BLOCKED)
        self.assertNotIn("released under an accepted degradation record", printed)
        self.assertIn("Other.C001", printed)

    def test_cg3_harness_tested_is_schema_valid_but_refused_by_the_gate(self):
        """Distinguish structural schema acceptance from the semantic
        release outcome: the schema accepts the enum value, but a CG3
        record must state CG3's ceiling."""
        record = self.cg3_obligation_record(ceiling="harness-tested")
        self.assertTrue(
            validate_closure.load_degradation_validator().is_valid(
                {**record, "review": REVIEW}
            ),
            "the JSON Schema is structural and accepts the enum value",
        )
        self.no_edge_kani_cluster()
        self.ws.write_accepted_record(record)

        outcome, _ = self.ws.cluster()
        self.assertEqual(outcome.status, "blocked")
        self.assertEqual(self.degraded(outcome), [], "the record must excuse nothing")
        code, printed = self.ws.run()
        self.assertEqual(code, EXIT_BLOCKED)
        # The gate reaches the validator through the canonical loader and
        # names the invalid record; the exact ceiling reason is the
        # validate-closure CLI's to print, and this is the reproducible
        # command an operator runs next.
        self.assertIn("ignored as invalid", printed)
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            self.assertEqual(validate_closure.main([str(self.ws.root)]), 1)
        self.assertIn("CG3 record must use ceiling 'per-instantiation'", buffer.getvalue())

    def test_an_invented_bare_target_blocks_through_the_cli(self):
        condition = "protocol_class_all_pairwise"
        self.ws.write(self.BRIDGE, bridge_spec(protocol_class="non-pairwise"))
        self.ws.patch(
            "specs/_closure/scheduler-core.json",
            lambda d: d["conditions"].update({condition: False}),
        )
        record = valid_degradation()
        record["failed_conditions"] = [condition]
        record["affected_edges"] = ["invented-edge-that-does-not-exist"]
        self.ws.write_accepted_record(record)

        outcome, _ = self.ws.cluster()
        self.assertEqual(outcome.status, "blocked")
        code, printed = self.ws.run()
        self.assertEqual(code, EXIT_BLOCKED)
        self.assertNotIn("released under an accepted degradation record", printed)
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            self.assertEqual(validate_closure.main([str(self.ws.root)]), 1)
        self.assertIn("invented-edge-that-does-not-exist", buffer.getvalue())

    def test_a_sibling_boundary_target_cannot_ratify_this_cluster_through_the_cli(self):
        """chainlink #254 reproduction: the target is a REAL boundary in
        the workspace, owned only by a sibling cluster. Before this fix
        the gate's workspace-wide boundary lookup resolved it and the
        ratified record released scheduler-core."""
        self.add_sibling_edge_artifacts()
        self.fail_pairwise_and_accept([f"boundary:{self.SIBLING_BOUNDARY_ID}"])

        outcome, _ = self.ws.cluster()
        self.assertEqual(outcome.status, "blocked")
        self.assertEqual(self.degraded(outcome), [], "the record must excuse nothing")
        errors = self.errors(outcome)
        self.assertTrue(
            any(
                self.SIBLING_BOUNDARY_ID in error
                and "not part of the closure or dependency-reached scope" in error
                for error in errors
            ),
            errors,
        )
        code, printed = self.ws.run()
        self.assertEqual(code, EXIT_BLOCKED)
        self.assertNotIn("released under an accepted degradation record", printed)
        self.assertIn(self.SIBLING_BOUNDARY_ID, printed)

    def test_a_sibling_bridge_target_cannot_ratify_this_cluster_through_the_cli(self):
        self.add_sibling_edge_artifacts()
        self.fail_pairwise_and_accept([f"bridge:{self.SIBLING_BRIDGE_ID}"])

        outcome, _ = self.ws.cluster()
        self.assertEqual(outcome.status, "blocked")
        self.assertEqual(self.degraded(outcome), [])
        self.assertTrue(
            any(
                self.SIBLING_BRIDGE_ID in error
                and "not part of the closure or dependency-reached scope" in error
                for error in self.errors(outcome)
            ),
            self.errors(outcome),
        )
        code, printed = self.ws.run()
        self.assertEqual(code, EXIT_BLOCKED)
        self.assertNotIn("released under an accepted degradation record", printed)
        self.assertIn(self.SIBLING_BRIDGE_ID, printed)

    def test_a_sibling_target_cannot_ratify_this_cluster_without_a_descriptor(self):
        """The descriptor-less fallback is still cluster-scoped.

        Before #255 it fell back to a workspace-wide structural index, so
        a real sibling boundary or bridge resolved and could release this
        cluster whenever the gate was called without a descriptor. The
        structural index may establish that an artifact exists; only the
        cluster's own cross-references may make it eligible.
        """
        self.add_sibling_edge_artifacts()
        manifests, _ = load_manifests(self.ws.root)
        providers, _ = build_provider_index(manifests)
        closure = compute_closure(["WP-A"], manifests, providers)
        bridges, _ = load_bridges(self.ws.root, self.ws.descriptor)

        for target in (
            f"boundary:{self.SIBLING_BOUNDARY_ID}",
            f"bridge:{self.SIBLING_BRIDGE_ID}",
        ):
            record = valid_degradation()
            record["affected_edges"] = [target]
            findings = check_degradation_targets(
                self.ws.root, "scheduler-core", record, closure, manifests,
                bridges, None,
            )
            self.assertTrue(
                any(
                    target in str(finding)
                    and "not part of the closure or dependency-reached scope" in str(finding)
                    for finding in findings
                ),
                [str(finding) for finding in findings],
            )

        local = valid_degradation()
        local["affected_edges"] = [
            f"boundary:{self.LOCAL_BOUNDARY_ID}",
            f"bridge:{self.LOCAL_BRIDGE_ID}",
        ]
        self.assertEqual(
            check_degradation_targets(
                self.ws.root, "scheduler-core", local, closure, manifests,
                bridges, None,
            ),
            [],
        )

    def test_a_same_crate_sibling_boundary_and_bridge_are_not_in_scope(self):
        """A sibling is defined by the closure, not by the crate it lives in.

        Two clusters can share a crate (chainlink #213 already established
        that for C_static). A boundary and bridge required only by the
        sibling work package are therefore still out of this cluster's
        scope even though both artifacts live under the same crate.
        """
        self.ws.add_same_crate_sibling_cluster()
        boundary_id = "other_run__to__sibling_pop"
        bridge_id = "BR-SAME-CRATE-001"
        self.ws.write(
            f"crates/scheduler/specs/_boundaries/{boundary_id}.json",
            {
                "schema_version": "1.0",
                "boundary_id": boundary_id,
                "caller": {"concept": "Other", "method": "run"},
                "callee": {"concept": "Sibling", "method": "pop"},
                "callee_guarantees": ["Sibling.C001"],
                "review": dict(REVIEW),
            },
        )
        self.ws.write(
            f"crates/scheduler/specs/_bridges/{bridge_id}.json",
            bridge_spec(
                bridge_id=bridge_id,
                protocol_class="pairwise",
                boundary_id=boundary_id,
                callee_requirement="Sibling.C001",
                caller="Other",
            ),
        )
        self.ws.patch(
            "ci/manifest/WP-OTHER-SAME.json",
            lambda data: data["definition_of_done"][
                "required_preconditions_to_establish"
            ].append({
                "bridge_id": bridge_id,
                "required_assurance": required_assurance(
                    ("callee-precondition-established",)
                ),
                "callsite_requirement": "all-discovered-resolved",
            }),
        )

        manifests, _ = load_manifests(self.ws.root)
        providers, _ = build_provider_index(manifests)
        closure = compute_closure(["WP-A"], manifests, providers)
        bridges, _ = load_bridges(self.ws.root, self.ws.descriptor)
        for target in (f"boundary:{boundary_id}", f"bridge:{bridge_id}"):
            record = valid_degradation()
            record["affected_edges"] = [target]
            findings = check_degradation_targets(
                self.ws.root, "scheduler-core", record, closure, manifests,
                bridges, self.ws.descriptor,
            )
            self.assertTrue(
                any(
                    target in str(finding)
                    and "not part of the closure or dependency-reached scope" in str(finding)
                    for finding in findings
                ),
                [str(finding) for finding in findings],
            )

    def test_local_boundary_and_bridge_targets_still_release(self):
        """The scoping must not reject legitimate in-cluster targets:
        the local bridge is required by WP-A, and its boundary is the
        G2 reference that bridge proves."""
        self.fail_pairwise_and_accept([
            f"boundary:{self.LOCAL_BOUNDARY_ID}",
            f"bridge:{self.LOCAL_BRIDGE_ID}",
        ])
        outcome, _ = self.ws.cluster()
        self.assertEqual(self.errors(outcome), [])
        self.assertEqual(outcome.status, "degraded")
        self.assertEqual(outcome.degraded_conditions, ("protocol_class_all_pairwise",))

    def test_a_legacy_bare_local_target_still_resolves(self):
        """A record written before the typed spelling remains valid when
        the bare id resolves to exactly one in-scope kind."""
        self.fail_pairwise_and_accept([self.LOCAL_BOUNDARY_ID])
        outcome, _ = self.ws.cluster()
        self.assertEqual(self.errors(outcome), [])
        self.assertEqual(outcome.status, "degraded")

    def test_a_dependency_reached_boundary_target_releases(self):
        """A bridge/boundary owned by a package reached through the
        required-guarantee closure (WP-A -> WP-B -> WP-C) is part of this
        cluster's scope, even though the profile names only WP-A."""
        self.add_dependency_edge_artifacts(work_package="WP-C")
        self.fail_pairwise_and_accept(["boundary:clock_tick__to__clock_reset"])

        outcome, _ = self.ws.cluster()
        self.assertEqual(self.errors(outcome), [])
        self.assertEqual(outcome.status, "degraded")
        self.assertEqual(outcome.degraded_conditions, ("protocol_class_all_pairwise",))

    def test_a_depends_on_reached_bridge_target_releases(self):
        """`depends_on` is the other manifest dependency edge the scope
        walks. A bridge on a package reached only through it is a
        legitimate target; a sibling with no such edge is not."""
        self.ws.write("ci/manifest/WP-D.json", manifest(
            "WP-D",
            provided=[("Extra.C001", required_assurance())],
            bridges=["BR-EXTRA-TQ-001"],
            promotion_id="PROM-EXTRA-001",
        ))
        self.ws.write("ci/results/WP-D.json", {
            "schema_version": "1.0",
            "work_package": "WP-D",
            "obligation_records": [{
                "obligation_id": "Extra.C001",
                "record": achieved(proof_targets=certificate_path("Extra.C001")),
            }],
            "bridge_records": [{
                "bridge_id": "BR-EXTRA-TQ-001",
                "record": achieved(claim="callee-precondition-established"),
            }],
        })
        self.ws.write_certificate("Extra.C001")
        self.ws.write(
            "crates/scheduler/specs/_boundaries/extra_run__to__extra_check.json",
            {
                "schema_version": "1.0",
                "boundary_id": "extra_run__to__extra_check",
                "caller": {"concept": "Extra", "method": "run"},
                "callee": {"concept": "Extra", "method": "check"},
                "callee_guarantees": ["Extra.C002"],
                "review": dict(REVIEW),
            },
        )
        self.ws.write(
            "crates/scheduler/specs/_bridges/BR-EXTRA-TQ-001.json",
            bridge_spec(
                bridge_id="BR-EXTRA-TQ-001",
                boundary_id="extra_run__to__extra_check",
                callee_requirement="Extra.C002",
                caller="Extra",
            ),
        )
        self.ws.patch(
            "ci/manifest/WP-C.json",
            lambda data: data.update({"depends_on": ["WP-D"]}),
        )
        self.fail_pairwise_and_accept(["boundary:extra_run__to__extra_check"])

        outcome, _ = self.ws.cluster()
        self.assertEqual(self.errors(outcome), [])
        self.assertEqual(outcome.status, "degraded")

    def test_an_in_scope_reference_to_an_unresolvable_bridge_blocks(self):
        """An id the cluster requires but no valid artifact provides is
        not a located target: the diagnostic names the in-scope
        reference and the missing artifact, rather than inventing one.

        Called directly on the gate function because the canonical
        loader refuses an unknown id before a record reaches G14; this is
        the semantic refusal G14 itself must still give if it is handed
        such a record, and the reason its diagnostic is not just
        'unknown id'."""
        self.ws.patch(
            "ci/manifest/WP-A.json",
            lambda data: data["definition_of_done"][
                "required_preconditions_to_establish"
            ].append({
                "bridge_id": "BR-MISSING-001",
                "required_assurance": required_assurance(
                    ("callee-precondition-established",)
                ),
                "callsite_requirement": "all-discovered-resolved",
            }),
        )
        manifests, _ = load_manifests(self.ws.root)
        providers, _ = build_provider_index(manifests)
        closure = compute_closure(["WP-A"], manifests, providers)
        bridges, _ = load_bridges(self.ws.root, self.ws.descriptor)
        record = valid_degradation()
        record["affected_edges"] = ["bridge:BR-MISSING-001"]

        findings = check_degradation_targets(
            self.ws.root, "scheduler-core", record, closure, manifests, bridges,
            self.ws.descriptor,
        )
        self.assertTrue(
            any(
                "cannot locate a target" in str(finding)
                and "BR-MISSING-001" in str(finding)
                and "WP-A" in str(finding)
                for finding in findings
            ),
            [str(finding) for finding in findings],
        )

    def test_a_boundary_id_shared_by_two_crates_is_ambiguous(self):
        """The id is real and even locally required, but it identifies
        no single artifact: the same boundary_id is declared in a sibling
        crate. A record cannot locate one contract through an ambiguous
        id, so it fails closed with the collision named."""
        self.add_sibling_edge_artifacts()
        self.ws.write(
            f"{self.SIBLING_CRATE}/specs/_boundaries/{self.LOCAL_BOUNDARY_ID}.json",
            {**boundary_contract(), "boundary_id": self.LOCAL_BOUNDARY_ID},
        )
        self.fail_pairwise_and_accept([f"boundary:{self.LOCAL_BOUNDARY_ID}"])

        outcome, _ = self.ws.cluster()
        self.assertEqual(outcome.status, "blocked")
        self.assertEqual(self.degraded(outcome), [])
        self.assertTrue(
            any(
                self.LOCAL_BOUNDARY_ID in error
                and "is ambiguous" in error
                and "more than one crate" in error
                for error in self.errors(outcome)
            ),
            self.errors(outcome),
        )


class CStaticFreshnessGateTest(GateTestCase):
    def test_stale_report_is_a_g14_blocker_with_reextraction_guidance(self):
        source = self.ws.root / "crates/scheduler/src/lib.rs"
        source.write_text(source.read_text() + "\nimpl Scheduler { pub fn changed(&self) {} }\n")
        exit_code, printed = self.ws.run()
        self.assertEqual(exit_code, EXIT_BLOCKED)
        self.assertIn("C_static source binding is stale", printed)
        self.assertIn("ligature extract-c-static --target x86_64-unknown-linux-gnu", printed)

    def test_empty_report_is_suspect_when_a_manifest_owns_crate_functions(self):
        report = callsite_report()
        report["attribution_scope"]["local_concepts"] = []
        report["callsites"] = []
        report["callsite_coverage"] = {"discovered": 0, "resolved": 0, "unresolved": 0}
        self.ws.write("ci/results/c_static/crates_scheduler.json", report)
        exit_code, printed = self.ws.run()
        self.assertEqual(exit_code, EXIT_BLOCKED)
        self.assertIn("reports no local concepts or call sites", printed)
        self.assertIn("assigns functions to this crate", printed)
        self.assertIn("ligature extract-c-static --target x86_64-unknown-linux-gnu", printed)


class HappyPathTest(GateTestCase):
    def test_a_complete_chain_closes(self):
        outcome, workspace_findings = self.ws.cluster()
        self.assertEqual(self.errors(outcome), [])
        self.assertEqual([str(f) for f in workspace_findings], [])
        self.assertEqual(outcome.status, "closes")

    def test_the_closure_is_transitive_not_direct(self):
        # The profile names WP-A only; WP-C is reached through WP-B.
        outcome, _ = self.ws.cluster()
        self.assertEqual(outcome.work_packages, 3)
        self.assertEqual(outcome.obligations, 3)
        self.assertEqual(outcome.provided_obligation_count, 3)
        self.assertEqual(outcome.required_obligation_count, 2)
        self.assertEqual(outcome.evaluated_obligation_count, 3)

    def test_the_closure_kind_is_reported_with_the_outcome(self):
        outcome, _ = self.ws.cluster()
        self.assertIn("closure_kind=deductive", outcome.summary())


class ScopedObligationCountsTest(GateTestCase):
    """Chainlink #158: scope counts come from reached manifest declarations
    and consumed report records, not the dependency-edge graph."""

    def test_an_isolated_provided_contract_counts_without_a_dependency_edge(self):
        self.ws.patch(
            "ci/manifest/WP-A.json",
            lambda d: d["definition_of_done"].update({
                "required_guarantees": [],
                "required_preconditions_to_establish": [],
            }),
        )
        self.ws.patch("ci/results/WP-A.json", lambda d: d["bridge_records"].clear())

        outcome, _ = self.ws.cluster()

        self.assertEqual(outcome.work_packages, 1)
        self.assertEqual(outcome.obligations, 1)
        self.assertEqual(outcome.provided_obligation_count, 1)
        self.assertEqual(outcome.required_obligation_count, 0)
        self.assertEqual(outcome.evaluated_obligation_count, 1)
        self.assertIn("provided=1, required=0, evaluated=1", outcome.summary())

    def test_a_transitive_dependency_chain_counts_provided_required_and_evaluated(self):
        outcome, _ = self.ws.cluster()
        self.assertEqual(
            (outcome.provided_obligation_count, outcome.required_obligation_count, outcome.evaluated_obligation_count),
            (3, 2, 3),
        )

    def test_a_bridge_only_scope_does_not_claim_an_obligation_was_evaluated(self):
        self.ws.patch(
            "ci/manifest/WP-A.json",
            lambda d: d["definition_of_done"].update({
                "provided_guarantees": [],
                "required_guarantees": [],
            }),
        )
        self.ws.patch("ci/results/WP-A.json", lambda d: d["obligation_records"].clear())

        outcome, _ = self.ws.cluster()

        self.assertEqual(outcome.obligations, 0)
        self.assertEqual(outcome.provided_obligation_count, 0)
        self.assertEqual(outcome.required_obligation_count, 0)
        self.assertEqual(outcome.evaluated_obligation_count, 0)
        self.assertEqual(outcome.required_bridge_count, 1)
        self.assertEqual(outcome.evaluated_bridge_record_count, 1)
        self.assertIn("provided=0, required=0, evaluated=0", outcome.summary())
        self.assertIn("1 required bridge(s), 1 bridge record(s) evaluated", outcome.summary())
        self.assertEqual(outcome.as_dict()["scope"]["kind"], "bridge-only")

    def test_a_genuinely_empty_scope_is_reported_as_empty(self):
        self.ws.patch(
            "ci/manifest/WP-A.json",
            lambda d: d["definition_of_done"].update({
                "provided_guarantees": [],
                "required_guarantees": [],
                "required_preconditions_to_establish": [],
            }),
        )
        self.ws.patch(
            "ci/results/WP-A.json",
            lambda d: (d["obligation_records"].clear(), d["bridge_records"].clear()),
        )

        outcome, _ = self.ws.cluster()

        self.assertEqual(outcome.obligations, 0)
        self.assertEqual(outcome.provided_obligation_count, 0)
        self.assertEqual(outcome.required_obligation_count, 0)
        self.assertEqual(outcome.evaluated_obligation_count, 0)
        self.assertEqual(outcome.required_bridge_count, 0)
        self.assertEqual(outcome.evaluated_bridge_record_count, 0)
        self.assertIn("no obligation or bridge scope declared", outcome.summary())
        self.assertEqual(outcome.as_dict()["scope"]["kind"], "empty")


class ScopeCallsiteAttributionTest(GateTestCase):
    """chainlink #220: a recomputed scope result decides which C_static
    unresolved sites can affect this closure. Legacy inputs without a result
    keep the conservative crate-wide count; invalid or indeterminate scope is
    a blocker, never a silent exclusion."""

    def set_unresolved(self, count=2, risk_tier="medium"):
        self.ws.write(
            "ci/results/c_static/crates_scheduler.json",
            callsite_report(unresolved=count, risk_tier=risk_tier),
        )

    def write_scope_result(
        self,
        classification="outside",
        *,
        reason=None,
        evidence=None,
        uncertainty=(),
        include_caller=True,
    ):
        reason = reason or f"fixture: the caller is classified {classification}"
        evidence = evidence or {
            "kind": "validated-boundary",
            "identity": "fixture:boundary-check",
            "description": "fixture evidence",
        }
        callers = []
        if include_caller:
            callers.append({
                "item": {
                    "selector": "scheduler::Scheduler::dispatch",
                    "identity": "fixture::scheduler::Scheduler::dispatch",
                    "package": "scheduler",
                    "target": {"kind": "lib", "name": "scheduler"},
                    "kind": "inherent-method",
                    "role": {"concept": "Scheduler", "method": "dispatch"},
                },
                "classification": classification,
                "reason": reason,
                "evidence": evidence,
            })
        result = {
            "schema_version": "1.0",
            "cluster": "scheduler-core",
            "binding": {},
            "extractor": {},
            "packages": [
                {
                    "crate_dir": "crates/scheduler",
                    "package": "scheduler",
                    "target": {"kind": "lib", "name": "scheduler"},
                }
            ],
            "roots": [],
            "supporting": [],
            "boundaries": [],
            "compiler_evidence": None,
            "callers": callers,
            "sites": [],
            "uncertainty": list(uncertainty),
            "summary": {
                "callers": {"reachable": 0, "outside": 0, "indeterminate": 0},
                "sites": {"reachable": 0, "outside": 0, "indeterminate": 0},
            },
        }
        self.ws.write("ci/results/scope/scheduler-core.json", result)
        return result

    def gate_with_scope(self, classification, **kwargs):
        self.write_scope_result(classification, **kwargs)
        with patch("scope_analysis.validate_scope_result", return_value=[]):
            return self.ws.cluster()

    def test_validated_outside_scope_excludes_unresolved_sites_with_evidence(self):
        self.set_unresolved(2)
        outcome, _ = self.gate_with_scope("outside")

        self.assertEqual(self.errors(outcome), [])
        self.assertEqual(outcome.status, "closes")
        self.assertEqual(outcome.callsite_scope["state"], "validated")
        self.assertEqual(
            outcome.callsite_scope["counts"],
            {"in_scope": 0, "excluded": 2, "indeterminate": 0},
        )
        observation = outcome.callsite_scope["observations"][0]
        self.assertEqual(observation["caller"], "Scheduler::dispatch")
        self.assertEqual(observation["classification"], "outside")
        self.assertEqual(observation["evidence"]["kind"], "validated-boundary")
        self.assertIn("2 excluded with evidence", outcome.summary())
        # The bridge's stricter all-discovered-resolved demand sees the
        # justified exclusions, not the raw crate-wide count.
        self.assertFalse(
            any("all discovered call sites resolved" in error for error in self.errors(outcome))
        )

    def test_reachable_scope_keeps_the_medium_site_blocking(self):
        self.set_unresolved(2)
        outcome, _ = self.gate_with_scope("reachable")

        self.assertEqual(outcome.status, "blocked")
        self.assertEqual(outcome.callsite_scope["counts"]["in_scope"], 2)
        self.assertTrue(
            any(
                f.condition == "unresolved_indirect_calls_at_or_above_medium"
                and "2 unresolved call site(s)" in str(f)
                for f in outcome.findings
            ),
            [str(f) for f in outcome.findings],
        )

    def test_indeterminate_scope_is_its_own_blocker(self):
        self.set_unresolved(2)
        outcome, _ = self.gate_with_scope(
            "indeterminate",
            reason="a macro expansion could synthesize an unseen call",
        )

        self.assertEqual(outcome.status, "blocked")
        self.assertEqual(outcome.callsite_scope["counts"]["indeterminate"], 2)
        scope_finding = next(
            f for f in outcome.findings if "call-site scope is indeterminate" in str(f)
        )
        self.assertEqual(scope_finding.severity, "error")
        self.assertIsNone(scope_finding.condition)
        self.assertIn("macro expansion", scope_finding.reason)
        # The in-scope medium count is zero, so this blocker is visibly not
        # the ordinary risk-tier condition.
        self.assertFalse(
            any(
                f.condition == "unresolved_indirect_calls_at_or_above_medium"
                for f in outcome.findings
            )
        )

    def test_missing_caller_in_the_scope_result_is_indeterminate(self):
        self.set_unresolved(1)
        outcome, _ = self.gate_with_scope("outside", include_caller=False)

        self.assertEqual(outcome.status, "blocked")
        self.assertEqual(outcome.callsite_scope["counts"]["indeterminate"], 1)
        self.assertIn(
            "no caller record",
            outcome.callsite_scope["observations"][0]["reason"],
        )

    def test_no_stored_scope_result_keeps_the_legacy_conservative_count(self):
        self.set_unresolved(2)
        outcome, _ = self.ws.cluster()

        self.assertEqual(outcome.status, "blocked")
        self.assertEqual(outcome.callsite_scope["state"], "absent")
        self.assertEqual(outcome.callsite_scope["counts"]["in_scope"], 0)
        self.assertTrue(
            any(
                f.condition == "unresolved_indirect_calls_at_or_above_medium"
                and "2 unresolved call site(s)" in str(f)
                for f in outcome.findings
            ),
            [str(f) for f in outcome.findings],
        )

    def test_an_invalid_stored_scope_result_blocks_even_with_no_unresolved_sites(self):
        self.set_unresolved(0)
        self.write_scope_result("outside")
        stale = scope_analysis.Finding(
            "scope",
            Path("ci/results/scope/scheduler-core.json"),
            "stale source binding: the scanned Rust sources changed",
        )
        with patch("scope_analysis.validate_scope_result", return_value=[stale]):
            outcome, _ = self.ws.cluster()

        self.assertEqual(outcome.status, "blocked")
        self.assertEqual(outcome.callsite_scope["state"], "invalid")
        self.assertTrue(
            any(
                "is not usable and cannot establish any exclusion" in error
                for error in self.errors(outcome)
            ),
            self.errors(outcome),
        )

    def test_an_unreadable_stored_scope_result_is_an_error_not_an_absence(self):
        self.set_unresolved(0)
        path = self.ws.root / "ci/results/scope/scheduler-core.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json")
        outcome, _ = self.ws.cluster()

        self.assertEqual(outcome.status, "blocked")
        self.assertEqual(outcome.callsite_scope["state"], "invalid")
        self.assertTrue(
            any("is not readable JSON" in error for error in self.errors(outcome)),
            self.errors(outcome),
        )

    def test_a_truncated_scope_result_keeps_gate_status_and_check_schema_valid(self):
        self.set_unresolved(0)
        path = self.ws.root / "ci/results/scope/scheduler-core.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"schema_version": "1.0", "cluster": "scheduler-core"')
        outcome, _ = self.ws.cluster()

        self.assertEqual(outcome.status, "blocked")
        self.assertEqual(outcome.callsite_scope["state"], "invalid")
        result = outcome.callsite_scope["result"]
        self.assertIsNotNone(result)
        self.assertTrue(result["sha256"].startswith("sha256:"))
        self.assertTrue(
            any("is not readable JSON" in error for error in self.errors(outcome)),
            self.errors(outcome),
        )

        buffer = io.StringIO()
        with redirect_stdout(buffer):
            report_outcomes([outcome], [], as_json=True)
        gate_document = json.loads(buffer.getvalue())
        status_document = project_state.build_project_state(
            self.ws.root, self.ws.root / "project-descriptor.json"
        )
        check_document = project_state.build_consolidated_check(
            self.ws.root, self.ws.root / "project-descriptor.json"
        )
        for schema_path, document, label in (
            (ROOT / "docs" / "g14-report-schema.json", gate_document, "g14"),
            (
                ROOT / "schemas" / "project-state.schema.json",
                status_document,
                "project-state",
            ),
            (
                ROOT / "schemas" / "consolidated-check.schema.json",
                check_document,
                "consolidated-check",
            ),
        ):
            schema = json.loads(schema_path.read_text())
            errors = list(make_validator(schema).iter_errors(document))
            self.assertEqual(errors, [], f"{label}: {[error.message for error in errors]}")
        gate_scope = gate_document["clusters"][0]["callsite_scope"]
        status_scope = next(
            item for item in status_document["clusters"]
            if item["cluster"] == "scheduler-core"
        )["callsite_scope"]
        check_scope = next(
            item for item in check_document["callsite_scope"]
            if item["cluster"] == "scheduler-core"
        )
        self.assertEqual(gate_scope["state"], "invalid")
        self.assertEqual(status_scope["state"], "invalid")
        self.assertEqual(check_scope["state"], "invalid")

    def test_scope_uncertainty_is_reported_even_when_the_site_is_excluded(self):
        self.set_unresolved(1)
        outcome, _ = self.gate_with_scope(
            "outside",
            uncertainty=["macro expansions in reachable bodies were not enumerated"],
        )

        self.assertEqual(outcome.status, "closes")
        self.assertEqual(
            outcome.callsite_scope["uncertainty"],
            ["macro expansions in reachable bodies were not enumerated"],
        )

    def test_check_report_exposes_the_same_scope_attribution_as_status(self):
        self.set_unresolved(2)
        self.write_scope_result("outside")
        with patch("scope_analysis.validate_scope_result", return_value=[]):
            document = project_state.build_consolidated_check(
                self.ws.root, self.ws.root / "project-descriptor.json"
            )
        entry = next(
            item for item in document["callsite_scope"]
            if item["cluster"] == "scheduler-core"
        )
        self.assertEqual(entry["state"], "validated")
        self.assertEqual(entry["counts"]["excluded"], 2)
        self.assertEqual(entry["excluded_callers"], ["Scheduler::dispatch"])


class G14ScopeEvidenceReportTest(GateTestCase):
    def test_versioned_json_report_validates_against_its_bundled_schema(self):
        outcome, _ = self.ws.cluster()
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = report_outcomes([outcome], [], as_json=True)
        payload = json.loads(buffer.getvalue())
        schema = json.loads((ROOT / "docs" / "g14-report-schema.json").read_text())
        errors = list(make_validator(schema).iter_errors(payload))

        self.assertEqual(code, EXIT_OK)
        self.assertEqual(payload["format"], "ligature.g14-report.v1")
        self.assertEqual(errors, [], [error.message for error in errors])

    def test_report_lists_manifest_scope_records_and_proof_references(self):
        outcome, _ = self.ws.cluster()
        report = outcome.as_dict()

        self.assertEqual(report["work_packages"], ["WP-A", "WP-B", "WP-C"])
        self.assertEqual(report["scope"]["expected_obligations"]["state"], "unpinned")
        self.assertEqual(
            [item["obligation_id"] for item in report["scope"]["provided_obligations"]],
            ["Scheduler.C001", "TaskQueue.C003", "Clock.C007"],
        )
        self.assertEqual(
            [item["obligation_id"] for item in report["scope"]["required_obligations"]],
            ["TaskQueue.C003", "Clock.C007"],
        )
        self.assertEqual(len(report["evaluated_obligation_records"]), 3)
        self.assertEqual(len(report["rechecked_proof_artifacts"]), 3)
        for item in report["evaluated_obligation_records"]:
            self.assertTrue(item["report_path"].startswith("ci/results/"))
            self.assertTrue(item["proof_artifact_references"])
            self.assertTrue(item["record"]["evidence"]["scope"]["proof_targets"])

    def test_profile_expected_obligations_pin_matches_transitive_manifest_scope(self):
        self.ws.patch(
            "specs/_closure/scheduler-core.json",
            lambda d: d.update({
                "expected_obligations": ["Scheduler.C001", "TaskQueue.C003", "Clock.C007"]
            }),
        )

        outcome, _ = self.ws.cluster()
        scope = outcome.as_dict()["scope"]["expected_obligations"]

        self.assertEqual(outcome.status, "closes")
        self.assertEqual(scope["state"], "matched")
        self.assertEqual(scope["missing"], [])
        self.assertEqual(scope["unexpected"], [])

    def test_profile_expected_obligations_detect_an_omitted_declared_scope_entry(self):
        self.ws.patch(
            "specs/_closure/scheduler-core.json",
            lambda d: d.update({
                "expected_obligations": [
                    "Scheduler.C001", "TaskQueue.C003", "Clock.C007", "YearMonthDay.C001"
                ]
            }),
        )

        outcome, _ = self.ws.cluster()
        scope = outcome.as_dict()["scope"]["expected_obligations"]

        self.assertEqual(outcome.status, "blocked")
        self.assertEqual(scope["state"], "mismatch")
        self.assertEqual(scope["missing"], ["YearMonthDay.C001"])
        self.assertTrue(any("reviewed expected_obligations pin" in str(f) for f in outcome.findings))

    def test_unreferenced_proof_files_do_not_expand_expected_scope(self):
        self.ws.write("crates/scheduler/verif/unreferenced/round_trip/proof.json", {"proofs": {}})

        outcome, _ = self.ws.cluster()
        report = outcome.as_dict()

        self.assertEqual(report["scope"]["expected_obligations"]["state"], "unpinned")
        self.assertEqual(report["scope"]["counts"]["unique_obligations"], 3)
        self.assertNotIn("YearMonthDay.C001", [item["obligation_id"] for item in report["scope"]["provided_obligations"]])
        self.assertNotIn("round_trip", str(report["rechecked_proof_artifacts"]))


class TransitiveTrustPolicyTest(GateTestCase):
    """plan.md §8.5's opening case, which is the whole reason G14 is not
    a loop over direct edges: "Direct A->B checking passes while a
    C-level assumption sits below policy"."""

    def allow_deep_assumption_on_every_direct_edge(self):
        self.ws.patch("ci/manifest/WP-B.json", lambda d: d["definition_of_done"]["required_guarantees"][0][
            "required_assurance"]["trust_policy"].update({"assumptions_allowed": ["clock_monotonic"]}))
        self.ws.patch("ci/manifest/WP-C.json", lambda d: d["definition_of_done"]["provided_guarantees"][0][
            "required_assurance"]["trust_policy"].update({"assumptions_allowed": ["clock_monotonic"]}))
        self.ws.patch("ci/results/WP-C.json", lambda d: d["obligation_records"][0]["record"]["trust"].update(
            {"assumptions": ["clock_monotonic"]}))

    def test_a_depth_two_assumption_fails_even_when_every_edge_passes(self):
        self.allow_deep_assumption_on_every_direct_edge()
        outcome, _ = self.ws.cluster()
        errors = self.errors(outcome)
        self.assertTrue(any("trust policy applies across the whole closure" in e for e in errors))
        self.assertTrue(any("closure depth" not in e and "clock_monotonic" in e for e in errors))
        self.assertEqual(outcome.status, "blocked")

    def test_the_same_assumption_inside_policy_closes(self):
        self.allow_deep_assumption_on_every_direct_edge()
        self.ws.patch("ci/manifest/WP-A.json", lambda d: [
            entry["required_assurance"]["trust_policy"].update({"assumptions_allowed": ["clock_monotonic"]})
            for entry in d["definition_of_done"]["provided_guarantees"] + d["definition_of_done"]["required_guarantees"]
        ])
        outcome, _ = self.ws.cluster()
        self.assertEqual(self.errors(outcome), [])
        self.assertEqual(outcome.status, "closes")


class RegisteredAssumptionTrustPolicyTest(GateTestCase):
    """chainlink #210: a registered assumption is declared in the reviewed
    artifacts -- a work package's ``trusted_assumptions[]`` and/or the
    boundary contract its bridge relies on -- not in a verifier's achieved
    record, whose ``trust.assumptions`` is deliberately empty. Reading only
    the records made step 5 vacuous for exactly the mixed-verifier projects
    the registry exists to make honest."""

    ASSUMPTION = "ASM-clock-monotonic"

    def declared_in_manifest(self, work_package="WP-C") -> None:
        def mutate(data):
            data["definition_of_done"]["trusted_assumptions"] = [{
                "assumption_ref": {"assumption_id": self.ASSUMPTION},
                "risk": "high",
                "mitigations": [{"kind": "human-risk-acceptance", "reference": "chainlink:713"}],
            }]
        self.ws.patch(f"ci/manifest/{work_package}.json", mutate)

    def declared_in_boundary(self) -> None:
        self.ws.patch(
            "crates/scheduler/specs/_boundaries/scheduler_dispatch__to__task_queue_pop_ready.json",
            lambda data: data.update({"assumptions": [{"assumption_id": self.ASSUMPTION}]}),
        )

    def allow_on_every_entry(self) -> None:
        self.ws.patch("ci/manifest/WP-A.json", lambda data: [
            entry["required_assurance"]["trust_policy"].update(
                {"assumptions_allowed": [self.ASSUMPTION]}
            )
            for entry in (
                data["definition_of_done"]["provided_guarantees"]
                + data["definition_of_done"]["required_guarantees"]
            )
        ])

    def test_a_registered_manifest_assumption_outside_entry_policy_blocks(self):
        self.ws.write_assumption_registry(self.ASSUMPTION)
        self.declared_in_manifest()

        outcome, _ = self.ws.cluster()

        errors = self.errors(outcome)
        self.assertTrue(any(
            self.ASSUMPTION in error and "trust policy applies across the whole closure" in error
            for error in errors
        ), errors)
        self.assertTrue(any("WP-C:trusted_assumptions[]" in error for error in errors), errors)
        self.assertEqual(outcome.status, "blocked")

    def test_the_same_declaration_is_honestly_true_when_the_entry_policy_allows_it(self):
        self.ws.write_assumption_registry(self.ASSUMPTION)
        self.declared_in_manifest()
        self.allow_on_every_entry()

        outcome, _ = self.ws.cluster()

        self.assertEqual(self.errors(outcome), [])
        self.assertEqual(outcome.status, "closes")

    def test_a_boundary_contract_assumption_enters_the_closure_too(self):
        self.ws.write_assumption_registry(self.ASSUMPTION)
        self.declared_in_boundary()

        outcome, _ = self.ws.cluster()

        errors = self.errors(outcome)
        self.assertTrue(any(
            self.ASSUMPTION in error and "boundary" in error for error in errors
        ), errors)
        self.assertEqual(outcome.status, "blocked")

    def test_a_false_declaration_is_still_refused_after_folding(self):
        self.ws.write_assumption_registry(self.ASSUMPTION)
        self.declared_in_manifest()

        outcome, _ = self.ws.cluster()

        errors = self.errors(outcome)
        self.assertTrue(any(
            error.startswith("[G17/error]")
            and "transitive_assumptions_within_policy is declared as True" in error
            for error in errors
        ), errors)

    def test_depth_reached_dependency_assumptions_are_folded_in(self):
        # WP-B is reached through WP-A; its declared assumption must not be
        # invisible merely because the cluster profile names only WP-A.
        self.ws.write_assumption_registry(self.ASSUMPTION)
        self.declared_in_manifest("WP-B")

        outcome, _ = self.ws.cluster()

        errors = self.errors(outcome)
        self.assertTrue(any(
            self.ASSUMPTION in error and "WP-B:trusted_assumptions[]" in error for error in errors
        ), errors)

    def test_an_honest_false_declaration_is_degradable_with_an_accepted_record(self):
        self.ws.write_assumption_registry(self.ASSUMPTION)
        self.declared_in_manifest()
        self.ws.patch(
            "specs/_closure/scheduler-core.json",
            lambda data: data["conditions"].update({"transitive_assumptions_within_policy": False}),
        )
        record = valid_degradation()
        record["failed_conditions"] = ["transitive_assumptions_within_policy"]
        self.ws.write_accepted_record(record)

        outcome, _ = self.ws.cluster()

        self.assertEqual(self.errors(outcome), [])
        self.assertEqual(outcome.status, "degraded")
        self.assertTrue(any("transitive_assumptions_within_policy" in d for d in self.degraded(outcome)))


class MalformedTrustAssumptionsTest(GateTestCase):
    """chainlink #91: docs/assurance-report-schema.json types each
    `record` only as an object (satisfies() owns the achieved shape), so
    the transitive sweep in gate_g14 can reach `trust.assumptions` before
    anything has required it to be an id list. Hashing such a value is a
    TypeError -- a traceback where the operator needs a finding -- so
    every unreadable shape has to come back as a G14 finding naming the
    field, still blocking, with no Python in the output."""

    def object_shaped_assumption(self):
        """The issue's own repro: an achieved record whose
        trust.assumptions holds an object instead of an id string."""
        self.ws.patch("ci/results/WP-C.json", lambda d: d["obligation_records"][0]["record"]["trust"].update(
            {"assumptions": [{"assumption_id": "A-SMOKE", "statement": "unproved", "justification": "probe"}]}))

    def test_an_object_shaped_assumption_is_a_finding_naming_the_field(self):
        self.object_shaped_assumption()
        outcome, _ = self.ws.cluster()
        errors = self.errors(outcome)
        self.assertTrue(any(
            "trust.assumptions[0]" in e and "'A-SMOKE'" in e and "WP-C:Clock.C007" in e for e in errors
        ), errors)
        self.assertEqual(outcome.status, "blocked")

    def test_the_gate_reports_it_through_the_cli_without_a_traceback(self):
        self.object_shaped_assumption()
        code, printed = self.ws.run()
        self.assertEqual(code, EXIT_BLOCKED)
        self.assertNotIn("Traceback", printed)
        self.assertIn("trust.assumptions[0]", printed)

    def test_an_assumptions_field_that_is_not_a_list_is_reported(self):
        self.ws.patch("ci/results/WP-C.json", lambda d: d["obligation_records"][0]["record"]["trust"].update(
            {"assumptions": {"A-SMOKE": "unproved"}}))
        outcome, _ = self.ws.cluster()
        errors = self.errors(outcome)
        self.assertTrue(any(
            "trust.assumptions is" in e and "not a list" in e and "WP-C:Clock.C007" in e for e in errors
        ), errors)
        self.assertEqual(outcome.status, "blocked")

    def test_a_non_string_entry_is_reported_even_though_it_would_hash(self):
        # 7 is hashable, so the pre-fix sweep survived it only to die in
        # sorted() against the string ids; the shape check answers it too.
        self.ws.patch("ci/results/WP-C.json", lambda d: d["obligation_records"][0]["record"]["trust"].update(
            {"assumptions": [7]}))
        outcome, _ = self.ws.cluster()
        errors = self.errors(outcome)
        self.assertTrue(any("trust.assumptions[0] is 7" in e for e in errors), errors)
        self.assertEqual(outcome.status, "blocked")

    def test_an_unreadable_entry_fails_the_declared_condition_closed(self):
        self.object_shaped_assumption()
        outcome, _ = self.ws.cluster()
        errors = self.errors(outcome)
        self.assertTrue(any(
            e.startswith("[G17/error]") and "transitive_assumptions_within_policy is declared as True"
            in e for e in errors
        ), errors)

    def test_an_id_string_entry_keeps_its_exact_existing_diagnostics(self):
        # Control case from the issue: the same edit with a string id is
        # still judged against the policy, not mistaken for a malformed one.
        self.ws.patch("ci/results/WP-C.json", lambda d: d["obligation_records"][0]["record"]["trust"].update(
            {"assumptions": ["A-SMOKE"]}))
        outcome, _ = self.ws.cluster()
        errors = self.errors(outcome)
        self.assertTrue(any("trust.assumptions includes 'A-SMOKE'" in e for e in errors), errors)
        self.assertTrue(any("trust policy applies across the whole closure" in e for e in errors), errors)
        self.assertFalse(any("not an assumption id string" in e for e in errors), errors)
        self.assertEqual(outcome.status, "blocked")


class RecordCertificateRecheckTest(GateTestCase):
    """chainlink #92: gate-g14 took every achieved record's
    `evidence.scope.proof_targets` at face value. record-assurance
    re-read the real why3find certificate before recording (path
    containment, the concept anchor, proved goals), but nothing on the
    READ side ever opened it again -- so any schema-valid edit still
    closed the cluster as "VERIFIED from artifact data, not taken on
    declaration" while write-set-check called the edit clean. Each test
    below is one of the issue's own single-field edits: the record stays
    schema-valid, only the certificate behind it is wrong."""

    def nonexistent_proof_target(self):
        self.ws.patch("ci/results/WP-C.json", lambda d: d["obligation_records"][0]["record"]["evidence"][
            "scope"].update({"proof_targets": "rust/NOPE/does/not/exist/proof.json"}))

    def test_the_issue_repro_of_a_nonexistent_proof_target_blocks(self):
        self.nonexistent_proof_target()
        outcome, _ = self.ws.cluster()
        errors = self.errors(outcome)
        self.assertTrue(any(
            "proof certificate" in e and "does not exist" in e and "WP-C:Clock.C007" in e for e in errors
        ), errors)
        self.assertEqual(outcome.status, "blocked")

    def test_a_certificate_with_no_proved_goals_blocks(self):
        # The issue's second edit: proof_targets pointing at a REAL
        # proof.json -- right name, right concept directory -- whose
        # `proofs` section is empty.
        (self.ws.root / certificate_path("Clock.C007")).write_text(
            json.dumps({"profile": [], "proofs": {}})
        )
        outcome, _ = self.ws.cluster()
        errors = self.errors(outcome)
        self.assertTrue(any("carries no `proofs`" in e and "WP-C:Clock.C007" in e for e in errors), errors)
        self.assertEqual(outcome.status, "blocked")

    def test_a_certificate_with_a_stuck_subgoal_blocks(self):
        # A null leaf is why3find's own "stuck subgoal" -- record-assurance
        # refuses to record it, and the gate must refuse to trust a record
        # that claims it now.
        (self.ws.root / certificate_path("Clock.C007")).write_text(
            json.dumps({"profile": [], "proofs": {"Coma": {"vc_partial": None}}})
        )
        outcome, _ = self.ws.cluster()
        errors = self.errors(outcome)
        self.assertTrue(any("stuck/incomplete" in e and "WP-C:Clock.C007" in e for e in errors), errors)
        self.assertEqual(outcome.status, "blocked")

    def test_a_record_naming_no_certificate_at_all_blocks(self):
        # Deleting the field is the same fabrication as pointing it
        # nowhere: record-assurance never writes a record without
        # proof_targets, so a record with nothing behind it fails closed
        # instead of being skipped.
        self.ws.patch("ci/results/WP-C.json", lambda d: d["obligation_records"][0]["record"]["evidence"][
            "scope"].update({"proof_targets": ""}))
        outcome, _ = self.ws.cluster()
        errors = self.errors(outcome)
        self.assertTrue(any(
            "names no proof evidence" in e and "WP-C:Clock.C007" in e for e in errors
        ), errors)
        self.assertEqual(outcome.status, "blocked")

    def test_a_certificate_from_another_concepts_directory_blocks(self):
        # A real, proved certificate that belongs to `scheduler`, not
        # `clock` -- record-assurance's concept anchor, re-checked.
        elsewhere = self.ws.root / "verif" / "scheduler" / "proof.json"
        elsewhere.parent.mkdir(parents=True, exist_ok=True)
        elsewhere.write_text(json.dumps({"profile": [], "proofs": {"Coma": {"vc_x": {"prover": "z3"}}}}))
        self.ws.patch("ci/results/WP-C.json", lambda d: d["obligation_records"][0]["record"]["evidence"][
            "scope"].update({"proof_targets": "verif/scheduler/proof.json"}))
        outcome, _ = self.ws.cluster()
        errors = self.errors(outcome)
        self.assertTrue(any(
            "must sit under a directory named for its concept" in e and "WP-C:Clock.C007" in e
            for e in errors
        ), errors)
        self.assertEqual(outcome.status, "blocked")

    def test_a_certificate_outside_the_workspace_blocks(self):
        self.ws.patch("ci/results/WP-C.json", lambda d: d["obligation_records"][0]["record"]["evidence"][
            "scope"].update({"proof_targets": "/definitely/outside/proof.json"}))
        outcome, _ = self.ws.cluster()
        errors = self.errors(outcome)
        self.assertTrue(any("resolves outside the workspace" in e for e in errors), errors)
        self.assertEqual(outcome.status, "blocked")

    def test_a_certificate_older_than_its_coma_program_blocks(self):
        # The same staleness refusal record-assurance applies: a
        # certificate that no longer describes what is on disk is not
        # re-openable as evidence, wherever it is read from.
        certificate = self.ws.root / certificate_path("Clock.C007")
        certificate.write_text(json.dumps({"profile": [], "proofs": {"Coma": {"vc_x": {"prover": "z3"}}}}))
        coma = certificate.parent.parent / (certificate.parent.name + ".coma")
        coma.write_text("(* a coma program *)\n")
        os.utime(coma, (2_000_000, 2_000_000))
        os.utime(certificate, (1_000_000, 1_000_000))
        outcome, _ = self.ws.cluster()
        errors = self.errors(outcome)
        self.assertTrue(any("older than the Coma program" in e and "WP-C:Clock.C007" in e
                            for e in errors), errors)
        self.assertEqual(outcome.status, "blocked")

    NATIVE_CERTIFICATE = (
        "crates/scheduler/why3find.proofs/verif.scheduler_rlib.clock.impl_Clock.ok.json"
    )

    def write_native_certificate(self, *, coma_newer: bool = False) -> Path:
        certificate = self.ws.root / self.NATIVE_CERTIFICATE
        certificate.parent.mkdir(parents=True, exist_ok=True)
        certificate.write_text(json.dumps({
            "profile": [],
            "proofs": {"Coma": {"vc_default": {"prover": "alt-ergo", "time": 0.01}}},
        }))
        self.ws.patch(
            "ci/results/WP-C.json",
            lambda d: d["obligation_records"][0]["record"]["evidence"]["scope"].update(
                {"proof_targets": self.NATIVE_CERTIFICATE}
            ),
        )
        stem = certificate.name[: -len(".json")]
        coma = certificate.parent.parent / (stem.replace(".", "/") + ".coma")
        coma.parent.mkdir(parents=True, exist_ok=True)
        coma.write_text("(* a coma program *)\n")
        if coma_newer:
            os.utime(certificate, (1_000_000, 1_000_000))
            os.utime(coma, (2_000_000, 2_000_000))
        else:
            os.utime(coma, (1_000_000, 1_000_000))
            os.utime(certificate, (2_000_000, 2_000_000))
        return certificate

    def test_a_native_why3find_proofs_certificate_reopens(self):
        self.write_native_certificate()
        outcome, _ = self.ws.cluster()
        self.assertEqual(self.errors(outcome), [])
        self.assertEqual(outcome.status, "closes")

    def test_a_native_certificate_older_than_its_coma_program_blocks(self):
        self.write_native_certificate(coma_newer=True)
        outcome, _ = self.ws.cluster()
        errors = self.errors(outcome)
        self.assertTrue(any("older than the Coma program" in e and "WP-C:Clock.C007" in e
                            for e in errors), errors)
        self.assertEqual(outcome.status, "blocked")

    def test_a_native_certificate_for_another_concept_blocks(self):
        self.write_native_certificate()
        wrong = (
            "crates/scheduler/why3find.proofs/"
            "verif.scheduler_rlib.scheduler.C001.ok.json"
        )
        path = self.ws.root / wrong
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "profile": [],
            "proofs": {"Coma": {"vc_default": {"prover": "alt-ergo", "time": 0.01}}},
        }))
        self.ws.patch(
            "ci/results/WP-C.json",
            lambda d: d["obligation_records"][0]["record"]["evidence"]["scope"].update(
                {"proof_targets": wrong}
            ),
        )
        outcome, _ = self.ws.cluster()
        errors = self.errors(outcome)
        self.assertTrue(any("must sit under a directory named for its concept" in e
                            for e in errors), errors)
        self.assertEqual(outcome.status, "blocked")

    def test_the_gate_reports_it_through_the_cli_without_a_traceback(self):
        self.nonexistent_proof_target()
        code, printed = self.ws.run()
        self.assertEqual(code, EXIT_BLOCKED)
        self.assertNotIn("Traceback", printed)
        self.assertIn("proof certificate", printed)
        self.assertIn("chainlink #92", printed)

    def test_a_degradation_record_cannot_excuse_it(self):
        # failed_conditions vocabulary is closure CONDITION keys only --
        # there is no vocabulary in which a human accepts "the proof is
        # missing" as a ceiling, record present or not.
        self.ws.write("specs/_closure/scheduler-core.degradation.json", valid_degradation())
        self.nonexistent_proof_target()
        outcome, _ = self.ws.cluster()
        errors = self.errors(outcome)
        self.assertTrue(any("proof certificate" in e for e in errors), errors)
        self.assertEqual(outcome.status, "blocked")

    def test_the_untouched_records_still_close(self):
        # The control case: certificates on disk re-open cleanly, and
        # bridge records -- which carry no proof_targets by design (G9
        # cross-checks those) -- are not dragged in.
        outcome, _ = self.ws.cluster()
        self.assertEqual(self.errors(outcome), [])
        self.assertEqual(outcome.status, "closes")


class RecordDerivationRecheckTest(GateTestCase):
    """chainlink #92, the record's derived fields: record-assurance
    derives evidence.kind/verifier/harness from the manifest's own
    `harness` and config from the manifest's `provenance` -- the gate
    took those at face value the way it took the certificate, so each of
    the issue's remaining single-field edits (all measured exit 0) now
    has to be re-derived and refused."""

    def flip(self, field, value):
        self.ws.patch("ci/results/WP-C.json", lambda d: d["obligation_records"][0]["record"][
            "evidence"].update({field: value}))

    def test_a_flipped_evidence_verifier_blocks(self):
        self.flip("verifier", "kani")
        outcome, _ = self.ws.cluster()
        errors = self.errors(outcome)
        self.assertTrue(any(
            "evidence.verifier is 'kani'" in e and "harness 'creusot'" in e and "WP-C:Clock.C007" in e
            for e in errors
        ), errors)
        self.assertEqual(outcome.status, "blocked")

    def test_a_flipped_evidence_harness_blocks(self):
        self.flip("harness", "kani")
        outcome, _ = self.ws.cluster()
        errors = self.errors(outcome)
        self.assertTrue(any(
            "evidence.harness is 'kani'" in e and "WP-C:Clock.C007" in e for e in errors
        ), errors)
        self.assertEqual(outcome.status, "blocked")

    def test_a_handwritten_toolchain_blocks(self):
        self.ws.patch("ci/results/WP-C.json", lambda d: d["obligation_records"][0]["record"][
            "config"].update({"toolchain": "handwritten"}))
        outcome, _ = self.ws.cluster()
        errors = self.errors(outcome)
        self.assertTrue(any(
            "config is" in e and "'handwritten'" in e and "provenance" in e and "WP-C:Clock.C007" in e
            for e in errors
        ), errors)
        self.assertEqual(outcome.status, "blocked")

    def test_an_evidence_kind_its_declared_harness_does_not_produce_blocks(self):
        # satisfies() already refuses a kind no requirement accepts;
        # this is the derivation half -- the kind is checked against the
        # manifest's harness, not only against the requirement's words.
        self.flip("kind", "verus-deductive-check")
        outcome, _ = self.ws.cluster()
        errors = self.errors(outcome)
        self.assertTrue(any(
            "evidence.kind is 'verus-deductive-check'" in e and "produces 'creusot-deductive-check'" in e
            for e in errors
        ), errors)
        self.assertEqual(outcome.status, "blocked")

    def test_a_kani_record_cannot_widen_its_bounded_input_domain(self):
        make_closure_kani_only(self.ws)
        self.ws.patch(
            "ci/results/WP-C.json",
            lambda d: d["obligation_records"][0]["record"]["evidence"]["scope"].update(
                {"input_domain": "all possible inputs without a bound"}
            ),
        )
        outcome, _ = self.ws.cluster()
        errors = self.errors(outcome)
        self.assertTrue(any(
            "evidence.scope.input_domain" in error
            and "exact manifest harness 'kani_wp_c'" in error
            for error in errors
        ), errors)
        self.assertEqual(outcome.status, "blocked")

    def test_a_record_the_manifest_cannot_vouch_for_is_left_to_the_certificate_check(self):
        # Deliberate boundary: a record for an obligation this manifest
        # does not provide has no manifest value to re-derive from
        # (record-assurance preserves such entries when a guarantee is
        # dropped), so it gets no derivation finding -- while its
        # certificate, anchored by the obligation's own concept, is
        # still re-opened like any other.
        self.ws.patch("ci/results/WP-C.json", lambda d: d["obligation_records"].append({
            "obligation_id": "Foreign.C9",
            "record": achieved(proof_targets="rust/NOPE/gone/proof.json"),
        }))
        outcome, _ = self.ws.cluster()
        errors = self.errors(outcome)
        self.assertTrue(any("Foreign.C9" in e and "does not exist" in e for e in errors), errors)
        self.assertFalse(any("disagrees with the manifest" in e and "Foreign.C9" in e for e in errors),
                         errors)

    def test_the_gate_reports_a_derivation_mismatch_through_the_cli(self):
        self.flip("verifier", "kani")
        code, printed = self.ws.run()
        self.assertEqual(code, EXIT_BLOCKED)
        self.assertNotIn("Traceback", printed)
        self.assertIn("evidence.verifier", printed)
        self.assertIn("chainlink #92", printed)


class DependencyTest(GateTestCase):
    def test_an_unsupported_dependency_blocks(self):
        (self.ws.root / "ci" / "manifest" / "WP-C.json").unlink()
        outcome, _ = self.ws.cluster()
        self.assertTrue(any("unsupported dependency" in e for e in self.errors(outcome)))

    def test_a_missing_achieved_record_blocks(self):
        self.ws.patch("ci/results/WP-C.json", lambda d: d["obligation_records"].clear())
        outcome, _ = self.ws.cluster()
        self.assertTrue(any("recorded no achieved assurance" in e for e in self.errors(outcome)))

    def test_a_missing_assurance_report_blocks(self):
        (self.ws.root / "ci" / "results" / "WP-C.json").unlink()
        outcome, _ = self.ws.cluster()
        self.assertTrue(any("no assurance report" in e for e in self.errors(outcome)))

    def test_a_bridge_only_package_gets_the_native_report_remediation(self):
        package = manifest("WP-BRIDGE", bridges=["BR-TEST-ONLY"])
        self.ws.write("ci/manifest/WP-BRIDGE.json", package)
        manifests, findings = load_manifests(self.ws.root)
        self.assertEqual(findings, [])
        reports, findings = load_assurance_reports(
            self.ws.root, Closure(work_packages=["WP-BRIDGE"]), manifests
        )
        self.assertEqual(reports, {})
        self.assertEqual(len(findings), 1)
        self.assertIn("record-assurance WP-BRIDGE --bridges-only", findings[0].reason)

    def test_a_report_from_another_work_package_is_refused(self):
        self.ws.patch("ci/results/WP-C.json", lambda d: d.update({"work_package": "WP-Z"}))
        outcome, _ = self.ws.cluster()
        self.assertTrue(any("cannot satisfy this one's obligations" in e for e in self.errors(outcome)))

    def test_an_unsatisfied_requirement_deep_in_the_closure_blocks(self):
        self.ws.patch("ci/results/WP-C.json", lambda d: d["obligation_records"][0]["record"]["claim"].update(
            {"result": "fail"}))
        outcome, _ = self.ws.cluster()
        self.assertTrue(any("closure depth 1" in e for e in self.errors(outcome)))

    def test_an_unsupported_support_status_blocks(self):
        self.ws.patch("ci/results/WP-C.json", lambda d: d["obligation_records"][0]["record"]["support"].update(
            {"status": "unsupported"}))
        outcome, _ = self.ws.cluster()
        self.assertTrue(any("support.status" in e for e in self.errors(outcome)))

    def test_two_providers_for_one_obligation_is_a_workspace_error(self):
        self.ws.write("ci/manifest/WP-D.json", manifest(
            "WP-D", provided=[("Clock.C007", required_assurance())]
        ))
        _, workspace_findings = self.ws.cluster()
        self.assertTrue(any("ambiguous provider" in str(f) for f in workspace_findings))

    def test_an_unreadable_manifest_is_reported_not_skipped(self):
        (self.ws.root / "ci" / "manifest" / "WP-C.json").write_text("{ not json")
        _, workspace_findings = self.ws.cluster()
        self.assertTrue(any("not readable JSON" in str(f) for f in workspace_findings))

    def test_a_manifest_whose_id_disagrees_with_its_filename_is_refused(self):
        self.ws.patch("ci/manifest/WP-C.json", lambda d: d.update({"work_package": "WP-OTHER"}))
        _, workspace_findings = self.ws.cluster()
        self.assertTrue(any("its filename says" in str(f) for f in workspace_findings))


class ProfileManifestMembershipTest(GateTestCase):
    def write_cluster_receipt(self):
        artifact = self.ws.write("docs/reliance-policy.json", {"policy": "fixture"})
        self.ws.write(
            "specs/_promotions/scheduler-core.json",
            {
                "schema": "promotion-receipt/1.0",
                "promotion_id": "PROM-SCHEDULER-CORE-001",
                "cluster": "scheduler-core",
                "reviewer": "alice",
                "policy_version": "reliance-policy@1.0",
                "schema_versions": {"work-package-manifest": "1.0"},
                "accepted_at": "2026-10-13",
                "artifact_manifest": [
                    {
                        "path": "docs/reliance-policy.json",
                        "hash": "sha256:" + hashlib.sha256(artifact.read_bytes()).hexdigest(),
                    }
                ],
            },
        )

    def test_g14_rejects_profile_membership_from_another_promotion(self):
        self.write_cluster_receipt()
        self.ws.patch(
            "specs/_closure/scheduler-core.json",
            lambda profile: profile["work_packages"].append("WP-B"),
        )

        outcome, _ = self.ws.cluster()
        self.assertTrue(
            any(
                "do not match manifests tied to promotion" in finding
                and "WP-B" in finding
                for finding in self.errors(outcome)
            )
        )

    def test_g14_rejects_omitting_a_manifest_tied_to_the_cluster_receipt(self):
        self.write_cluster_receipt()
        self.ws.write(
            "ci/manifest/WP-X.json",
            manifest("WP-X", promotion_id="PROM-SCHEDULER-CORE-001"),
        )

        outcome, _ = self.ws.cluster()
        self.assertTrue(
            any(
                "do not match manifests tied to promotion" in finding
                and "WP-X" in finding
                for finding in self.errors(outcome)
            )
        )


class BridgeTest(GateTestCase):
    def test_a_failing_bridge_blocks(self):
        self.ws.patch("ci/results/WP-A.json", lambda d: d["bridge_records"][0]["record"]["claim"].update(
            {"result": "fail"}))
        outcome, _ = self.ws.cluster()
        self.assertTrue(any("bridge requirement is not met" in e for e in self.errors(outcome)))

    def test_a_missing_bridge_record_blocks(self):
        self.ws.patch("ci/results/WP-A.json", lambda d: d["bridge_records"].clear())
        outcome, _ = self.ws.cluster()
        self.assertTrue(any("recorded no achieved assurance for it" in e for e in self.errors(outcome)))

    def test_a_dangling_bridge_id_blocks(self):
        (self.ws.root / "crates/scheduler/specs/_bridges/BR-SCHED-TQ-001.json").unlink()
        outcome, _ = self.ws.cluster()
        self.assertTrue(any("no valid bridge specification" in e for e in self.errors(outcome)))

    def test_a_bridge_whose_boundary_id_resolves_nowhere_blocks(self):
        # External review, high severity: load_bridges() used to validate
        # a bridge with no boundary context at all (boundaries_by_id
        # defaulted to None), which degrades G2 to a non-blocking info
        # note -- a cluster was reproduced closing successfully even
        # though its bridge's boundary_id resolved nowhere. Deleting the
        # only boundary contract in the fixture reproduces exactly that:
        # the bridge itself is otherwise perfectly well-formed.
        (
            self.ws.root
            / "crates/scheduler/specs/_boundaries/scheduler_dispatch__to__task_queue_pop_ready.json"
        ).unlink()
        outcome, _ = self.ws.cluster()
        self.assertEqual(outcome.status, "blocked")
        self.assertTrue(any("no valid bridge specification" in e for e in self.errors(outcome)))

    def test_a_bridge_whose_boundary_lacks_the_callee_guarantee_blocks(self):
        # The other half of G2: the boundary exists and is otherwise
        # valid, but never declares the specific guarantee this bridge
        # claims to discharge.
        boundary = boundary_contract()
        boundary["callee_guarantees"] = ["TaskQueue.C099"]
        self.ws.write(
            "crates/scheduler/specs/_boundaries/scheduler_dispatch__to__task_queue_pop_ready.json",
            boundary,
        )
        outcome, _ = self.ws.cluster()
        self.assertEqual(outcome.status, "blocked")
        self.assertTrue(any("no valid bridge specification" in e for e in self.errors(outcome)))

    def test_load_bridges_scopes_a_bridges_boundary_check_to_its_own_crate(self):
        # A bridge's boundary_id must resolve within the SAME crate
        # (validate_bridge.py's own docstring) -- a merged cross-crate
        # boundaries_by_id would let a bridge in one crate silently
        # resolve against a same-named boundary declared in another,
        # defeating that scoping instead of just fixing the original gap.
        # Two crates, two DIFFERENTLY-named bridges (so the cross-crate
        # bridge_id ambiguity check below stays out of the way of what
        # this test is isolating): only ONE crate has the matching
        # boundary contract, so the other crate's bridge must fail its
        # own G2 check rather than resolve via the first crate's boundary.
        from gate_g14 import load_bridges

        descriptor = copy.deepcopy(self.ws.descriptor)
        descriptor["crates"].append(
            {"crate_dir": "crates/other", "contracts_crate": "contracts", "specs_search_root": "crates"}
        )
        self.ws.write(
            "crates/other/specs/_bridges/BR-OTHER-TQ-001.json",
            bridge_spec(bridge_id="BR-OTHER-TQ-001"),
        )
        # deliberately no boundary contract under crates/other/specs/_boundaries/

        bridges, findings = load_bridges(self.ws.root, descriptor)
        self.assertIn("BR-SCHED-TQ-001", bridges)
        self.assertNotIn("BR-OTHER-TQ-001", bridges)
        self.assertFalse(findings)

    def test_a_bridge_id_discovered_in_two_crates_is_ambiguous_not_first_wins(self):
        # External review, high severity: an earlier fix scoped G2
        # VALIDATION per crate but still merged the RESULT into one flat
        # dict keyed only by bridge_id via setdefault -- first-crate-wins.
        # Reproduced: WP-A (crate scheduler) requires BR-SCHED-TQ-001; its
        # own crate's boundary contract is removed, invalidating its
        # bridge; a second crate supplies an independently VALID bridge
        # under the same bridge_id. The scheduler cluster used to close
        # by resolving against the other crate's substitute. bridge_id is
        # a workspace-wide identifier naming exactly one bridge, so this
        # must be an ambiguous-identity hard error, never a silent
        # substitution -- the same choice already made for a work package
        # providing an obligation twice.
        (
            self.ws.root
            / "crates/scheduler/specs/_boundaries/scheduler_dispatch__to__task_queue_pop_ready.json"
        ).unlink()

        descriptor = copy.deepcopy(self.ws.descriptor)
        descriptor["crates"].append(
            {"crate_dir": "crates/other", "contracts_crate": "contracts", "specs_search_root": "crates"}
        )
        self.ws.write(
            "crates/other/specs/_boundaries/scheduler_dispatch__to__task_queue_pop_ready.json",
            boundary_contract(),
        )
        self.ws.write("crates/other/specs/_bridges/BR-SCHED-TQ-001.json", bridge_spec())
        self.ws.descriptor = descriptor
        self.ws.write("project-descriptor.json", descriptor)

        from gate_g14 import load_bridges

        bridges, findings = load_bridges(self.ws.root, descriptor)
        self.assertNotIn("BR-SCHED-TQ-001", bridges)
        self.assertTrue(any("more than one crate" in str(f) for f in findings))

        outcome, workspace_findings = self.ws.cluster()
        self.assertEqual(outcome.status, "blocked")
        all_errors = self.errors(outcome) + [str(f) for f in workspace_findings if f.severity == "error"]
        self.assertTrue(any("no valid bridge specification" in e for e in all_errors))

    def test_a_bridge_at_a_noncanonical_path_is_rejected_not_silently_accepted(self):
        # External review, high severity: find_bridge_files discovers
        # **/_bridges/**/* recursively, with no anchor to the crate's
        # actual declared layout (crates/*/specs/_bridges/), and
        # load_bridges never checked one -- an otherwise perfectly
        # well-formed bridge moved to
        # crates/scheduler/not_specs/_bridges/BR-SCHED-TQ-001.json still
        # resolved and closed the cluster with zero findings.
        # validate_bridge.py's own validate_crate already anchors this
        # exact way for the standalone CLI; load_bridges just never
        # applied the same check.
        canonical = self.ws.root / "crates/scheduler/specs/_bridges/BR-SCHED-TQ-001.json"
        data = json.loads(canonical.read_text())
        canonical.unlink()
        self.ws.write("crates/scheduler/not_specs/_bridges/BR-SCHED-TQ-001.json", data)

        outcome, workspace_findings = self.ws.cluster()
        self.assertEqual(outcome.status, "blocked")
        self.assertTrue(any("no valid bridge specification" in e for e in self.errors(outcome)))
        self.assertTrue(
            any("not directly under the canonical directory" in str(f) for f in workspace_findings)
        )

    def test_a_non_pairwise_bridge_fails_the_protocol_condition(self):
        self.ws.write(
            "crates/scheduler/specs/_bridges/BR-SCHED-TQ-001.json",
            bridge_spec(protocol_class="non-pairwise"),
        )
        outcome, _ = self.ws.cluster()
        self.assertTrue(any("protocol_class_all_pairwise" in e for e in self.errors(outcome)))

    def test_callsite_requirement_is_stricter_than_the_medium_condition(self):
        # A low-tier unresolved call site is an accepted limitation for
        # G16 (its at-or-above-medium count stays 0) and still breaks a
        # manifest's demand that every DISCOVERED call site be resolved.
        self.ws.write("ci/results/c_static/crates_scheduler.json", callsite_report(unresolved=1, risk_tier="low"))
        outcome, _ = self.ws.cluster()
        errors = self.errors(outcome)
        self.assertTrue(any("requires all discovered call sites resolved" in e for e in errors))
        self.assertFalse(any("at or above medium risk" in e for e in errors))

    def test_no_c_static_observation_at_all_blocks(self):
        (self.ws.root / "ci/results/c_static/crates_scheduler.json").unlink()
        outcome, _ = self.ws.cluster()
        errors = self.errors(outcome)
        self.assertTrue(any("an unobserved call graph is not a resolved one" in e for e in errors))
        self.assertTrue(any("could not be read from the R1/G16 gate" in e for e in errors))


class UnresolvedCallsiteConditionTest(GateTestCase):
    def test_the_medium_plus_count_comes_from_the_r1_g16_gate(self):
        self.ws.write("ci/results/c_static/crates_scheduler.json", callsite_report(unresolved=2))
        self.ws.patch(
            "specs/_closure/scheduler-core.json",
            lambda d: d["conditions"].update({"unresolved_indirect_calls_at_or_above_medium": 2}),
        )
        outcome, _ = self.ws.cluster()
        errors = self.errors(outcome)
        self.assertTrue(any("2 unresolved call site(s) at or above medium risk" in e for e in errors))
        # declared 2 == computed 2, so this is a failing condition, not a
        # mis-declared one
        self.assertFalse(any("recomputed, never stored-and-trusted" in e for e in errors))


class PerClusterCallsiteScopeTest(GateTestCase):
    """chainlink #213's remaining gap: C_static is observed per crate, but
    G14 used to sum every report in the workspace and hand the total to
    every cluster. The closure condition and a bridge's stricter
    all-discovered-resolved demand are both per-cluster questions."""

    def test_a_sibling_clusters_medium_unresolved_sites_do_not_block_this_cluster(self):
        self.ws.add_sibling_cluster(unresolved=5)
        outcome, workspace_findings = self.ws.cluster("scheduler-core")
        self.assertEqual(self.errors(outcome), [])
        self.assertEqual(outcome.status, "closes")
        self.assertEqual([str(f) for f in workspace_findings], [])

    def test_only_this_clusters_own_reports_contribute_to_its_count(self):
        # The sibling has five medium sites; this cluster has two. The
        # condition must report two, not the workspace aggregate of seven.
        self.ws.add_sibling_cluster(unresolved=5)
        self.ws.write("ci/results/c_static/crates_scheduler.json", callsite_report(unresolved=2))
        self.ws.patch(
            "specs/_closure/scheduler-core.json",
            lambda d: d["conditions"].update({"unresolved_indirect_calls_at_or_above_medium": 2}),
        )
        outcome, _ = self.ws.cluster("scheduler-core")
        errors = self.errors(outcome)
        self.assertTrue(any("2 unresolved call site(s) at or above medium risk" in e for e in errors))
        self.assertFalse(any("7 unresolved call site(s)" in e for e in errors))

    def test_a_sibling_clusters_unresolved_sites_do_not_break_this_clusters_bridge(self):
        # Any unresolved site breaks `all-discovered-resolved` (stricter
        # than G16's medium condition). These are the sibling's sites, so
        # they must not make this cluster's bridge unreachable.
        self.ws.add_sibling_cluster(unresolved=3)
        outcome, workspace_findings = self.ws.cluster("scheduler-core")
        self.assertEqual(self.errors(outcome), [])
        self.assertEqual(outcome.status, "closes")
        self.assertEqual([str(f) for f in workspace_findings], [])

    def test_this_clusters_own_unresolved_site_still_breaks_its_bridge_beside_a_sibling(self):
        self.ws.add_sibling_cluster(unresolved=3)
        self.ws.write(
            "ci/results/c_static/crates_scheduler.json",
            callsite_report(unresolved=1),
        )
        outcome, _ = self.ws.cluster("scheduler-core")
        errors = self.errors(outcome)
        self.assertTrue(any("requires all discovered call sites resolved" in e for e in errors))
        self.assertTrue(any("1 unresolved" in e for e in errors))
        self.assertFalse(any("4 unresolved" in e for e in errors))

    def test_a_missing_report_for_this_crate_is_not_replaced_by_a_sibling_report(self):
        # A valid sibling observation is not this cluster's observation.
        # The gate must fail closed on the missing crate rather than read
        # the sibling's zero (or its sites) as this cluster's.
        self.ws.add_sibling_cluster(unresolved=0)
        (self.ws.root / "ci/results/c_static/crates_scheduler.json").unlink()
        outcome, _ = self.ws.cluster("scheduler-core")
        errors = self.errors(outcome)
        self.assertTrue(
            any("no usable C_static observation exists for this cluster's own closure" in e for e in errors),
            errors,
        )
        self.assertTrue(
            any("no C_static report covers this cluster's crate(s) crates/scheduler" in e for e in errors),
            errors,
        )
        self.assertTrue(any("an unobserved call graph is not a resolved one" in e for e in errors))

    def test_an_invalid_report_for_a_sibling_crate_does_not_withhold_this_clusters_observation(self):
        self.ws.add_sibling_cluster(unresolved=0)
        sibling_report = self.ws.read("ci/results/c_static/crates_other.json")
        sibling_report["callsite_coverage"]["unresolved"] = 9  # recomputed-count refusal
        self.ws.write("ci/results/c_static/crates_other.json", sibling_report)
        outcome, workspace_findings = self.ws.cluster("scheduler-core")
        self.assertEqual(self.errors(outcome), [])
        self.assertEqual(outcome.status, "closes")
        self.assertTrue(
            any("C_static report is not safe to consume" in str(f) for f in workspace_findings)
        )

    def test_an_invalid_report_with_no_readable_crate_fails_closed_for_every_cluster(self):
        # An unreadable report cannot be attributed, so it could be this
        # cluster's. Silently dropping it would hide a relevant observation.
        (self.ws.root / "ci/results/c_static/broken.json").write_text("{not json")
        outcome, _ = self.ws.cluster("scheduler-core")
        errors = self.errors(outcome)
        self.assertTrue(
            any(
                "does not name a crate, so it cannot be ruled out" in e
                for e in errors
            ),
            errors,
        )


class SameCrateCallsiteScopeTest(GateTestCase):
    """chainlink #213's same-crate regression: per-CRATE attribution was
    not per-CLOSURE attribution.

    C_static is one report per crate. Two independent clusters can put
    their work packages in the same crate, so that one report contains
    call sites belonging to both. The earlier fix attributed a report to
    whichever clusters owned the crate, then counted the whole report --
    which is exactly the review's reproduction: a closure owning only
    Alpha::run was blocked by an unresolved Beta::run that belongs to an
    independent sibling cluster in the same crate. These tests exercise
    the real gate over a real workspace, with both clusters' call sites
    in the same C_static file."""

    def test_a_same_crate_sibling_clusters_medium_sites_do_not_block_this_cluster(self):
        self.ws.add_same_crate_sibling_cluster(unresolved=1)
        outcome, workspace_findings = self.ws.cluster("scheduler-core")
        self.assertEqual(self.errors(outcome), [])
        self.assertEqual(outcome.status, "closes")
        self.assertEqual([str(f) for f in workspace_findings], [])

        # The same observation must still hold the sibling accountable for
        # its own site: attribution separates the two, it does not discard
        # the sibling's call. A positive unresolved count is a failing
        # condition, so the sibling is blocked by exactly its own one.
        sibling, _ = self.ws.cluster("same-crate-core")
        sibling_errors = self.errors(sibling)
        self.assertTrue(
            any("1 unresolved call site(s) at or above medium risk" in e for e in sibling_errors),
            sibling_errors,
        )
        self.assertFalse(any("2 unresolved call site(s)" in e for e in sibling_errors), sibling_errors)

    def test_same_crate_counts_are_this_clusters_own_not_the_reports_total(self):
        self.ws.add_same_crate_sibling_cluster(unresolved=2, own_unresolved=1)
        outcome, _ = self.ws.cluster("scheduler-core")
        errors = self.errors(outcome)
        self.assertTrue(
            any("1 unresolved call site(s) at or above medium risk" in e for e in errors),
            errors,
        )
        self.assertFalse(any("3 unresolved call site(s)" in e for e in errors), errors)
        self.assertTrue(
            any("requires all discovered call sites resolved" in e and "1 unresolved" in e for e in errors),
            errors,
        )

    def test_a_same_crate_siblings_low_unresolved_site_does_not_break_this_bridge(self):
        # Any unresolved site breaks `all-discovered-resolved`, but this
        # one belongs to the sibling in the same crate.
        self.ws.add_same_crate_sibling_cluster(unresolved=1, risk_tier="low")
        outcome, _ = self.ws.cluster("scheduler-core")
        self.assertEqual(self.errors(outcome), [])
        self.assertEqual(outcome.status, "closes")

    def test_this_clusters_own_low_site_still_breaks_its_bridge_beside_a_same_crate_sibling(self):
        self.ws.add_same_crate_sibling_cluster(
            unresolved=1,
            risk_tier="low",
            own_unresolved=1,
            own_risk_tier="low",
        )
        outcome, _ = self.ws.cluster("scheduler-core")
        errors = self.errors(outcome)
        self.assertTrue(
            any("requires all discovered call sites resolved" in e and "1 unresolved" in e for e in errors),
            errors,
        )
        self.assertFalse(any("2 unresolved" in e for e in errors), errors)
        self.assertFalse(any("at or above medium risk" in e for e in errors), errors)

    def test_a_caller_claimed_on_both_sides_of_the_same_crate_boundary_fails_closed(self):
        # Both WP-A and the same-crate sibling declare Scheduler::dispatch.
        # Attribution cannot know which one an unresolved site belongs to,
        # so it refuses instead of choosing.
        self.ws.add_same_crate_sibling_cluster(
            unresolved=0,
            own_unresolved=1,
            functions=["scheduler::Scheduler::dispatch"],
        )
        outcome, _ = self.ws.cluster("scheduler-core")
        errors = self.errors(outcome)
        self.assertEqual(outcome.status, "blocked")
        self.assertTrue(
            any("ownership is ambiguous" in e for e in errors),
            errors,
        )
        self.assertTrue(any("WP-A" in e and "WP-OTHER-SAME" in e for e in errors), errors)

    def test_an_unmapped_caller_beside_a_same_crate_sibling_fails_closed(self):
        # Ghost::run is owned by no manifest. The crate also contains a
        # sibling package, so the site could be the sibling's; neither
        # counting it as this cluster's nor silently dropping it is honest.
        self.ws.add_same_crate_sibling_cluster(unresolved=0)
        report = self.ws.read("ci/results/c_static/crates_scheduler.json")
        report["attribution_scope"]["local_concepts"].append("Ghost")
        report["callsites"].extend(unresolved_callsites(
            concept="Ghost",
            method="run",
            count=1,
        ))
        report["callsite_coverage"] = {
            "discovered": len(report["callsites"]),
            "resolved": 0,
            "unresolved": len(report["callsites"]),
        }
        self.ws.write("ci/results/c_static/crates_scheduler.json", report)

        outcome, _ = self.ws.cluster("scheduler-core")
        errors = self.errors(outcome)
        self.assertEqual(outcome.status, "blocked")
        self.assertTrue(
            any("cannot be attributed to this cluster or ruled out of its scope" in e for e in errors),
            errors,
        )

    def test_an_unmapped_caller_with_no_sibling_is_counted_not_dropped(self):
        # The crate's only declared owner is this cluster, so an unmapped
        # caller cannot be somebody else's. Counting it is conservative;
        # silently treating it as resolved would hide a real site.
        report = self.ws.read("ci/results/c_static/crates_scheduler.json")
        report["attribution_scope"]["local_concepts"].append("Ghost")
        report["callsites"].extend(unresolved_callsites(
            concept="Ghost",
            method="run",
            count=1,
        ))
        report["callsite_coverage"] = {
            "discovered": len(report["callsites"]),
            "resolved": 0,
            "unresolved": len(report["callsites"]),
        }
        self.ws.write("ci/results/c_static/crates_scheduler.json", report)

        outcome, _ = self.ws.cluster("scheduler-core")
        errors = self.errors(outcome)
        self.assertTrue(
            any("1 unresolved call site(s) at or above medium risk" in e for e in errors),
            errors,
        )


def crate_descriptor(*directories: str) -> dict:
    return {
        "crates": [
            {
                "crate_dir": directory,
                "contracts_crate": "contracts",
                "specs_search_root": "crates",
            }
            for directory in directories
        ]
    }


def callsite_report_for(directory: str, unresolved: int = 0) -> dict:
    report = callsite_report(unresolved=unresolved)
    if unresolved:
        report["callsites"] = unresolved_callsites(
            concept="Alpha",
            method="run",
            count=unresolved,
            path=f"{directory}/src/lib.rs",
        )
    report["crate_dir"] = directory
    report["callsite_coverage"] = {
        "discovered": len(report["callsites"]),
        "resolved": 0,
        "unresolved": len(report["callsites"]),
    }
    return report


class CallsiteCrateDirectoryAttributionTest(unittest.TestCase):
    """chainlink #213's latest review: C_static reports were matched by the
    normalized crate-directory BASENAME, so `crates/shared` and
    `other/shared` were the same crate to the gate and a clean sibling
    report could stand in for a missing observation of this cluster's own
    crate. These direct-call tests pin the attribution contract before/under
    the real-gate tests below: a work package's `functions[]` path carries
    only the Rust identifier, and the descriptor must resolve that
    identifier to exactly one crate DIRECTORY for a report to count."""

    def observation(
        self,
        directories: tuple[str, ...],
        functions: list[str],
        report_directories: tuple[str, ...],
        unresolved: int = 0,
        unresolved_by_directory: dict[str, int] | None = None,
    ):
        manifests = {"WP-A": {"functions": functions}}
        if unresolved_by_directory is None:
            unresolved_by_directory = {}
        reports = [
            (Path(f"ci/results/c_static/report-{index}.json"),
             callsite_report_for(
                 directory,
                 unresolved=unresolved_by_directory.get(directory, unresolved),
             ))
            for index, directory in enumerate(report_directories)
        ]
        return callsite_observation_for_closure(
            Closure(work_packages=["WP-A"]),
            manifests,
            reports,
            set(),
            False,
            crate_descriptor(*directories),
        )

    def test_a_clean_same_basename_sibling_report_is_not_zero_for_this_cluster(self):
        # The review's exact reproduction: WP-A functions shared::Alpha::run
        # and only a clean other/shared report exists, while crates/shared has
        # none. The old basename reader returned (0, 0, "") -- a sibling
        # observation silently standing in for this cluster's missing one.
        unresolved, medium, problem = self.observation(
            ("crates/shared", "other/shared"),
            ["shared::Alpha::run"],
            ("other/shared",),
        )
        self.assertIsNone(unresolved)
        self.assertIsNone(medium)
        self.assertIn("ambiguous", problem)
        self.assertIn("crates/shared", problem)
        self.assertIn("other/shared", problem)

    def test_a_same_basename_sibling_report_is_not_the_missing_own_observation(self):
        # Even without a descriptor collision, a report whose crate_dir is
        # other/shared must not satisfy crates/shared: the paths are the
        # attribution, not the shared final segment.
        unresolved, medium, problem = self.observation(
            ("crates/shared",),
            ["shared::Alpha::run"],
            ("other/shared",),
        )
        self.assertIsNone(unresolved)
        self.assertIsNone(medium)
        self.assertIn("no C_static report covers this cluster's crate(s) crates/shared", problem)
        self.assertIn("other/shared", problem)
        self.assertIn("different crate directory", problem)

    def test_hyphen_and_underscore_basenames_that_normalize_alike_fail_closed(self):
        # `crates/alpha-core` and `other/alpha_core` both become the Rust
        # identifier alpha_core. A manifest path cannot say which directory
        # it belongs to, so neither report can be claimed unambiguously.
        unresolved, medium, problem = self.observation(
            ("crates/alpha-core", "other/alpha_core"),
            ["alpha_core::Alpha::run"],
            ("other/alpha_core",),
        )
        self.assertIsNone(unresolved)
        self.assertIsNone(medium)
        self.assertIn("all normalize to that identifier", problem)
        self.assertIn("crates/alpha-core", problem)
        self.assertIn("other/alpha_core", problem)

    def test_a_declared_crate_with_a_unique_identifier_still_reads_its_own_report(self):
        unresolved, medium, problem = self.observation(
            ("crates/shared",),
            ["shared::Alpha::run"],
            ("crates/shared",),
            unresolved=2,
        )
        self.assertEqual((unresolved, medium, problem), (2, 2, ""))

    def test_a_sibling_report_with_a_different_identifier_is_not_counted(self):
        unresolved, medium, problem = self.observation(
            ("crates/shared", "other/other-shared"),
            ["shared::Alpha::run"],
            ("crates/shared", "other/other-shared"),
            unresolved_by_directory={"crates/shared": 1, "other/other-shared": 3},
        )
        self.assertEqual((unresolved, medium, problem), (1, 1, ""))

    def test_a_function_identifier_no_declared_crate_spells_fails_closed(self):
        unresolved, medium, problem = self.observation(
            ("crates/shared",),
            ["ghost::Alpha::run"],
            ("crates/shared",),
        )
        self.assertIsNone(unresolved)
        self.assertIsNone(medium)
        self.assertIn("no declared crate directory normalizes to", problem)


class CrateBasenameCollisionGateTest(GateTestCase):
    """The same-basename defect through the real gate, over a real
    workspace with valid manifests and C_static artifacts. The sound answer
    is fail-closed: with `crates/shared` and `other/shared` both declared,
    a manifest function path cannot distinguish them, so neither cluster may
    borrow the other's report."""

    def test_two_declared_crates_with_the_same_basename_fail_closed(self):
        self.ws.add_sibling_cluster(crate_dir="other/scheduler", unresolved=0)
        for cluster in ("scheduler-core", "other-core"):
            outcome, _ = self.ws.cluster(cluster)
            errors = self.errors(outcome)
            self.assertEqual(outcome.status, "blocked", errors)
            self.assertTrue(any("ownership is ambiguous" in e for e in errors), errors)
            self.assertTrue(
                any(
                    "crates/scheduler" in e and "other/scheduler" in e
                    for e in errors
                ),
                errors,
            )

    def test_sibling_unresolved_sites_do_not_leak_through_a_basename_collision(self):
        # `other/scheduler` has five medium sites and `crates/scheduler` has
        # none. The gate must not read those five as this cluster's count;
        # it refuses the attribution instead.
        self.ws.add_sibling_cluster(crate_dir="other/scheduler", unresolved=5)
        outcome, _ = self.ws.cluster("scheduler-core")
        errors = self.errors(outcome)
        self.assertEqual(outcome.status, "blocked", errors)
        self.assertTrue(any("ownership is ambiguous" in e for e in errors), errors)
        self.assertFalse(any("5 unresolved" in e for e in errors), errors)
        self.assertFalse(any("at or above medium risk" in e for e in errors), errors)

    def test_the_collision_is_not_resolved_by_deleting_the_other_report(self):
        # A missing report must not make the remaining sibling report look
        # like the cluster's own; ambiguity is a property of the manifest
        # contract, and the missing observation is still not zero.
        self.ws.add_sibling_cluster(crate_dir="other/scheduler", unresolved=0)
        (self.ws.root / "ci/results/c_static/other_scheduler.json").unlink()
        outcome, _ = self.ws.cluster("scheduler-core")
        errors = self.errors(outcome)
        self.assertEqual(outcome.status, "blocked", errors)
        self.assertTrue(any("ownership is ambiguous" in e for e in errors), errors)

    def test_an_invalid_sibling_report_with_the_same_basename_does_not_withhold_this_ones(self):
        # The invalid report names other/scheduler. Its normalized identifier
        # is `scheduler`, the same as this cluster's crate, but it is a
        # different directory: it must not withhold crates/scheduler's valid
        # observation (and is still reported as not safe to consume).
        sibling_source = self.ws.root / "other/scheduler/src/lib.rs"
        sibling_source.parent.mkdir(parents=True, exist_ok=True)
        sibling_source.write_text("pub struct Other;\n")
        sibling_report = callsite_report()
        sibling_report["report_id"] = "broken_scheduler"
        sibling_report["crate_dir"] = "other/scheduler"
        sibling_report["callsite_coverage"]["unresolved"] = 9  # recomputed-count refusal
        self.ws.write("ci/results/c_static/broken_scheduler.json", sibling_report)

        outcome, workspace_findings = self.ws.cluster("scheduler-core")
        self.assertEqual(self.errors(outcome), [])
        self.assertEqual(outcome.status, "closes")
        self.assertTrue(
            any("C_static report is not safe to consume" in str(f) for f in workspace_findings)
        )

    def test_hyphen_underscore_collisions_fail_closed_in_the_real_gate(self):
        self.ws.add_sibling_cluster(
            cluster="dash-core",
            work_package="WP-DASH",
            crate_dir="crates/alpha-core",
            obligation="Dash.C001",
        )
        self.ws.add_sibling_cluster(
            cluster="underscore-core",
            work_package="WP-UNDER",
            crate_dir="other/alpha_core",
            obligation="Under.C001",
        )
        for cluster in ("dash-core", "underscore-core"):
            outcome, _ = self.ws.cluster(cluster)
            errors = self.errors(outcome)
            self.assertEqual(outcome.status, "blocked", errors)
            self.assertTrue(any("ownership is ambiguous" in e for e in errors), errors)
            self.assertTrue(
                any(
                    "crates/alpha-core" in e and "other/alpha_core" in e
                    for e in errors
                ),
                errors,
            )


class CycleTest(GateTestCase):
    """CG6: mutual satisfaction is not soundness."""

    def make_cycle(self):
        self.ws.patch("ci/manifest/WP-C.json", lambda d: d["definition_of_done"].update({
            "required_guarantees": [{
                "obligation_id": "Scheduler.C001",
                "assume_during_check": True,
                "required_assurance": required_assurance(),
            }]
        }))

    def test_an_undischarged_cycle_blocks(self):
        self.make_cycle()
        outcome, _ = self.ws.cluster()
        self.assertTrue(any("mutual satisfaction is not soundness" in e for e in self.errors(outcome)))
        self.assertEqual(len(outcome.cycles), 1)

    def test_a_discharged_cycle_closes(self):
        self.make_cycle()
        self.ws.patch("specs/_closure/scheduler-core.json", lambda d: (
            d["conditions"].update({"scc_wellfoundedness_discharged": True}),
            d.update({"scc_discharges": [{
                "members": ["Clock.C007", "Scheduler.C001", "TaskQueue.C003"],
                "kind": "decreasing-measure",
                "argument": (
                    "Each traversal consumes one queued task, so the multiset of pending tasks "
                    "strictly decreases; no instantaneous circular dependence remains."
                ),
            }]}),
        ))
        outcome, _ = self.ws.cluster()
        self.assertEqual(self.errors(outcome), [])
        self.assertEqual(outcome.status, "closes")

    def test_a_discharge_must_name_the_whole_scc(self):
        self.make_cycle()
        self.ws.patch("specs/_closure/scheduler-core.json", lambda d: (
            d["conditions"].update({"scc_wellfoundedness_discharged": True}),
            d.update({"scc_discharges": [{
                "members": ["Scheduler.C001", "TaskQueue.C003"],
                "kind": "step-index",
                "argument": "A step index decreases on every traversal of this pair of obligations.",
            }]}),
        ))
        outcome, _ = self.ws.cluster()
        self.assertTrue(any("naming exactly these members" in e for e in self.errors(outcome)))

    def test_a_stale_discharge_is_rejected(self):
        self.ws.patch("specs/_closure/scheduler-core.json", lambda d: d.update({"scc_discharges": [{
            "members": ["Ghost.C001", "Phantom.C002"],
            "kind": "temporal-stratification",
            "argument": "These two obligations are stratified across ticks and never interleave.",
        }]}))
        outcome, _ = self.ws.cluster()
        self.assertTrue(any("does not exist in the computed closure" in e for e in self.errors(outcome)))

    def test_acyclic_closure_must_declare_not_applicable(self):
        self.ws.patch(
            "specs/_closure/scheduler-core.json",
            lambda d: d["conditions"].update({"scc_wellfoundedness_discharged": True}),
        )
        outcome, _ = self.ws.cluster()
        self.assertTrue(any("'not-applicable'" in e for e in self.errors(outcome)))


class ClosureKindTest(GateTestCase):
    def test_a_kani_result_deep_in_the_closure_refutes_deductive(self):
        self.ws.patch("ci/manifest/WP-C.json", lambda d: d["definition_of_done"]["provided_guarantees"][0][
            "required_assurance"].update({"accepted_evidence_kinds": ["kani-bounded-model-check"]}))
        # A work package recording kani evidence declares the kani
        # harness -- gate-g14 re-derives evidence.verifier/kind from
        # exactly this field (chainlink #92).
        harness = "kani_wp_c"
        self.ws.patch("ci/manifest/WP-C.json", lambda d: d["definition_of_done"]["provided_guarantees"][0].update(
            {"harness": harness}))
        self.ws.patch("ci/manifest/WP-B.json", lambda d: d["definition_of_done"]["required_guarantees"][0][
            "required_assurance"].update({"accepted_evidence_kinds": ["kani-bounded-model-check"]}))
        self.ws.patch("ci/results/WP-C.json", lambda d: d["obligation_records"][0].update(
            {"record": achieved(kind="kani-bounded-model-check",
                                proof_targets=certificate_path("Clock.C007"))}))
        self.ws.add_kani_harness("WP-C", "Clock.C007", harness)
        self.ws.bind_kani_record("WP-C", "Clock.C007", harness)
        outcome, _ = self.ws.cluster()
        errors = self.errors(outcome)
        self.assertTrue(any("makes the cluster's guarantee bounded" in e for e in errors))
        self.assertTrue(any("cross-verifier composition has no soundness theorem" in e for e in errors))

    def test_partial_is_reported_with_the_outcome(self):
        """chainlink #85: a partially-validated closure declares `partial`
        and the gate reports the declared kind like any other, without a
        new branch refusing it."""
        self.ws.patch("specs/_closure/scheduler-core.json", lambda d: d.update({"closure_kind": "partial"}))
        outcome, _ = self.ws.cluster()
        self.assertEqual(self.errors(outcome), [])
        self.assertEqual(outcome.status, "closes")
        self.assertIn("closure_kind=partial", outcome.summary())

    def test_partial_is_never_refuted_from_evidence_kinds(self):
        """The same closure that refutes `deductive` (a Kani result three
        hops down) says nothing against `partial`: that check polices the
        uniform kinds' rounding, and `partial` claims strictly less than
        either. Everything `partial` describes is still policed by the
        findings that own it -- here, the cross-verifier condition."""
        self.ws.patch("specs/_closure/scheduler-core.json", lambda d: d.update({"closure_kind": "partial"}))
        self.ws.patch("ci/manifest/WP-C.json", lambda d: d["definition_of_done"]["provided_guarantees"][0][
            "required_assurance"].update({"accepted_evidence_kinds": ["kani-bounded-model-check"]}))
        harness = "kani_wp_c"
        self.ws.patch("ci/manifest/WP-C.json", lambda d: d["definition_of_done"]["provided_guarantees"][0].update(
            {"harness": harness}))
        self.ws.patch("ci/manifest/WP-B.json", lambda d: d["definition_of_done"]["required_guarantees"][0][
            "required_assurance"].update({"accepted_evidence_kinds": ["kani-bounded-model-check"]}))
        self.ws.patch("ci/results/WP-C.json", lambda d: d["obligation_records"][0].update(
            {"record": achieved(kind="kani-bounded-model-check",
                                proof_targets=certificate_path("Clock.C007"))}))
        self.ws.add_kani_harness("WP-C", "Clock.C007", harness)
        self.ws.bind_kani_record("WP-C", "Clock.C007", harness)
        outcome, _ = self.ws.cluster()
        self.assertFalse(any("closure_kind" in e for e in self.errors(outcome)))
        # the shortfall is still visible, just not as a kind refutation
        self.assertTrue(any("cross-verifier composition has no soundness theorem" in e
                            for e in self.errors(outcome)))

    def test_check_closure_kind_returns_nothing_for_partial(self):
        """Unit-level contract of the missing branch: neither a mixed nor
        an all-deductive closure produces a finding against `partial`."""
        profile = {"cluster": "scheduler-core", "closure_kind": "partial"}
        for kinds in (["creusot-deductive-check", "kani-bounded-model-check"],
                      ["creusot-deductive-check"],
                      ["kani-bounded-model-check"]):
            with self.subTest(evidence_kinds=kinds):
                self.assertEqual(check_closure_kind(profile, {"_evidence_kinds": kinds}), [])


class DeclaredConditionTest(GateTestCase):
    """chainlink #86: a declared condition bit is a claim to check.
    Six of the seven are recomputed outright; the seventh (CG3) is
    recomputed from artifact data whenever those data determine it, and
    is otherwise a capability gap the gate refuses to pass without a
    tracking record -- never a free pass, in either direction."""

    CG3 = "generic_callees_type_universal_or_creusot_owned"

    def make_closure_kani_only(self) -> None:
        make_closure_kani_only(self.ws)

    def cg3_record(self, failed_conditions) -> dict:
        record = valid_degradation()
        record["failed_conditions"] = list(failed_conditions)
        record["ceiling"] = "per-instantiation"
        record["capability_gap"] = "CG3"
        record["tracking_issue"] = "chainlink:86"
        return record

    def test_an_unaccepted_cg3_record_still_reports_its_staleness(self):
        """The stale-record diagnostic reads the record as DATA, so it
        fires whether or not that record was ever accepted -- an
        operator holding an unprovenanced record still needs to be told
        it is stale too, not just that it was never reviewed
        (chainlink #97)."""
        self.ws.write(self.ws.DEGRADATION_RECORD, self.cg3_record([self.CG3]))
        outcome, _ = self.ws.cluster()
        errors = self.errors(outcome)
        self.assertTrue(any("stale tracking record" in e for e in errors), errors)
        self.assertTrue(any("no approval audit log" in e for e in errors), errors)
        self.assertEqual(self.degraded(outcome), [])
        self.assertEqual(outcome.status, "blocked")

    def test_a_mis_declared_condition_is_rejected(self):
        self.ws.patch(
            "specs/_closure/scheduler-core.json",
            lambda d: d["conditions"].update({"protocol_class_all_pairwise": False}),
        )
        outcome, _ = self.ws.cluster()
        self.assertTrue(any("recomputed, never stored-and-trusted" in e for e in self.errors(outcome)))

    def test_the_cg3_condition_is_verified_from_artifact_data(self):
        """#86's first remedy: the all-deductive fixture determines the
        condition -- every record in the closure is a creusot result,
        so nothing it rests on is verified per monomorphization -- and
        the gate says VERIFIED, not HUMAN DECLARATION."""
        outcome, _ = self.ws.cluster()
        infos = [str(f) for f in outcome.findings if f.severity == "info"]
        self.assertTrue(any("VERIFIED from artifact data" in i for i in infos), infos)
        self.assertFalse(any("HUMAN DECLARATION" in i for i in infos), infos)
        self.assertEqual(self.errors(outcome), [])
        self.assertEqual(outcome.status, "closes")

    def test_a_false_cg3_declaration_is_rejected_when_the_artifacts_determine_it(self):
        """The other direction of #86: over a closure with no Kani
        result anywhere, `false` is not an honest gap, it contradicts
        the records -- and a mis-declared bit is never excusable by a
        degradation record."""
        self.ws.patch(
            "specs/_closure/scheduler-core.json",
            lambda d: d["conditions"].update({self.CG3: False}),
        )
        self.ws.write("specs/_closure/scheduler-core.degradation.json", self.cg3_record([self.CG3]))
        outcome, _ = self.ws.cluster()
        self.assertTrue(
            any("recomputed, never stored-and-trusted" in e for e in self.errors(outcome))
        )
        self.assertEqual(outcome.status, "blocked")

    def test_a_true_cg3_declaration_no_artifact_can_verify_blocks(self):
        """#86's own reproduction: a closure profile declaring
        `generic_callees: true` over a Kani-only closure used to pass
        with nothing checked. The condition is now a gap the gate
        refuses to accept unverified."""
        self.make_closure_kani_only()
        outcome, _ = self.ws.cluster()
        errors = self.errors(outcome)
        self.assertTrue(any("cannot verify it" in e for e in errors), errors)
        self.assertTrue(any("never a free pass" in e and "tracking issue" in e for e in errors), errors)
        self.assertEqual(outcome.status, "blocked")

    def test_a_tracked_cg3_gap_is_degraded_and_reported_with_its_record(self):
        """#86's second remedy: the same declaration, beside a
        degradation record naming the condition with capability_gap CG3
        and a tracking issue, is released as a declared gap -- reported
        explicitly, with the record, never silently accepted. The record
        is itself accepted (chainlink #97): provenanced and ratified."""
        self.make_closure_kani_only()
        self.ws.write_accepted_record(self.cg3_record([self.CG3]))
        outcome, _ = self.ws.cluster()
        self.assertEqual(self.errors(outcome), [])
        self.assertEqual(outcome.status, "degraded")
        self.assertEqual(outcome.degradation_ceiling, "per-instantiation")
        self.assertEqual(outcome.degraded_conditions, (self.CG3,))
        self.assertTrue(
            any("accepted as degradation under ceiling 'per-instantiation' (chainlink:86)" in d
                for d in self.degraded(outcome)),
            [str(f) for f in outcome.findings],
        )
        self.assertIn("does NOT close", outcome.summary())
        self.assertIn("ceiling='per-instantiation'", outcome.summary())
        self.assertIn(self.CG3, outcome.summary())
        self.assertIn("declared closure_kind='bounded'", outcome.summary())
        code, printed = self.ws.run()
        self.assertEqual(code, EXIT_OK)
        self.assertIn("ceiling='per-instantiation'", printed)
        self.assertIn(self.CG3, printed)

    def test_an_unrecorded_work_package_makes_cg3_unverifiable(self):
        """No record at all is not evidence of no Kani result: a work
        package with a cleared report cannot vouch for what verified
        it, so the condition is a gap here too (and the missing record
        blocks on its own as well)."""
        self.ws.patch("ci/results/WP-C.json", lambda d: d["obligation_records"].clear())
        outcome, _ = self.ws.cluster()
        errors = self.errors(outcome)
        self.assertTrue(any("cannot verify it" in e and "WP-C" in e for e in errors), errors)

    def test_a_declared_false_cg3_condition_is_a_failing_condition(self):
        """The pre-#86 path, preserved where it belongs: a Kani-only
        cluster stating the CG3 gap declares it false, and that is an
        excusable failing condition, not a mis-declaration."""
        self.make_closure_kani_only()
        self.ws.patch(
            "specs/_closure/scheduler-core.json",
            lambda d: d["conditions"].update({self.CG3: False}),
        )
        outcome, _ = self.ws.cluster()
        self.assertTrue(any("per monomorphization" in e for e in self.errors(outcome)))
        self.assertFalse(any("recomputed, never stored-and-trusted" in e for e in self.errors(outcome)))

    def test_a_cg3_tracking_record_the_evidence_outgrew_is_stale(self):
        """The two-direction discipline applied where the evidence
        lives: profile and record alone cannot tell an unverifiable
        declaration from a verified one, so gate_g14 rejects the record
        as stale the moment the closure's own records verify the
        condition -- and the record must not be able to excuse itself.
        The record is ACCEPTED (chainlink #97), so this leg is about
        staleness alone rather than about a record that could never
        release anything."""
        self.ws.write_accepted_record(self.cg3_record([self.CG3]))
        outcome, _ = self.ws.cluster()
        errors = self.errors(outcome)
        self.assertTrue(any("stale tracking record" in e for e in errors), errors)
        self.assertTrue(any("chainlink:86" in e for e in errors), errors)
        self.assertEqual(outcome.status, "blocked")


class Cg3SoundnessTest(GateTestCase):
    """chainlink #93: the pilot's 19-leg harness reduced the 1.1.1
    `VERIFIED from artifact data` verdict to a two-part proxy -- >=1
    record per work package NAMED IN THE CLOSURE PROFILE, and no Kani
    KIND string among those records -- and every leg below is one place
    that proxy read less than the claim. The verdict now walks both
    dependency edges (required guarantees AND declared `depends_on`),
    evaluates record presence per obligation, and requires positive
    Creusot/Verus deductive capability from the CLUSTER'S OWN closure
    scope -- its work packages, the packages its required guarantees
    reach, and its transitive `depends_on` dependencies. chainlink #213
    restores that per-cluster scope after #93 had widened it to every
    manifest and ledger in the workspace; the sibling-cluster tests below
    are that correction's regression."""

    CG3 = "generic_callees_type_universal_or_creusot_owned"

    def verified_infos(self, outcome) -> list[str]:
        return [
            str(f) for f in outcome.findings
            if f.severity == "info" and "VERIFIED from artifact data" in str(f)
        ]

    def kani_work_package(self, ledger: bool = True) -> None:
        """The issue's WP-KANI-OTHER: a schema-valid Kani-owned work
        package -- an exact named `kani_*` harness on its provided guarantee -- plus its
        `kani-bounded-model-check` ledger, exactly as legs C1/C2/C5
        mutate only the PLACEMENT of."""
        harness = "kani_wp_other"
        self.ws.write("ci/manifest/WP-KANI.json", manifest(
            "WP-KANI",
            provided=[("Generic.C001", required_assurance(kinds=("kani-bounded-model-check",)))],
        ))
        self.ws.add_kani_harness("WP-KANI", "Generic.C001", harness)
        if ledger:
            # Named and written together: leg C2 puts this work package
            # INTO the closure, where gate-g14 reruns the exact Kani
            # harness. Placement legs C1/C5 use the same report shape.
            self.ws.write("ci/results/WP-KANI.json", {
                "schema_version": "1.0",
                "work_package": "WP-KANI",
                "obligation_records": [{
                    "obligation_id": "Generic.C001",
                    "record": achieved(kind="kani-bounded-model-check"),
                }],
                "bridge_records": [],
            })
            self.ws.bind_kani_record("WP-KANI", "Generic.C001", harness)

    def assert_cg3_blocked_naming(self, outcome, needle: str) -> None:
        errors = self.errors(outcome)
        self.assertFalse(self.verified_infos(outcome), self.verified_infos(outcome))
        self.assertTrue(
            any(self.CG3 in e and needle in e for e in errors), errors
        )
        self.assertEqual(outcome.status, "blocked")

    def test_a_kani_work_package_reached_only_through_depends_on_blocks_the_verdict(self):
        """Leg C5, the issue's headline: the Creusot work package
        DECLARES its dependency on the Kani-owned one, and the gate used
        to print VERIFIED without ever opening its manifest or ledger --
        `gate-g14 | grep -c WP-KANI-OTHER` returned 0."""
        self.kani_work_package()
        self.ws.patch("ci/manifest/WP-A.json", lambda d: d.update({"depends_on": ["WP-KANI"]}))
        outcome, _ = self.ws.cluster()
        self.assert_cg3_blocked_naming(outcome, "WP-KANI")
        # the issue's own probe, end to end through the CLI
        code, printed = self.ws.run()
        self.assertEqual(code, EXIT_BLOCKED)
        self.assertIn("WP-KANI", printed)

    def test_a_sibling_kani_work_package_named_nowhere_does_not_block_this_cluster(self):
        """chainlink #213: CG3 is evaluated over THIS cluster's closure,
        not every manifest in the workspace. The Kani-owned work package
        from leg C1 is now a sibling cluster's package -- no obligation
        edge from WP-A, no `depends_on` -- so it is not evidence about
        this Creusot-only cluster's generic callees and must not force it
        down to a CG3 capability gap. The sibling is evaluated in its own
        right; see the two-cluster regression below."""
        self.kani_work_package()
        outcome, workspace_findings = self.ws.cluster()
        self.assertTrue(self.verified_infos(outcome), [str(f) for f in outcome.findings])
        self.assertEqual(self.errors(outcome), [])
        self.assertEqual(workspace_findings, [])
        self.assertEqual(outcome.status, "closes")

    def test_a_cross_verifier_required_guarantee_is_a_contract_violation(self):
        """chainlink #213: `single_verifier_system: true` is a CONTRACT
        over the cluster's own closure, not a reason to widen the scan.
        When a required guarantee crosses into a Kani-owned package, the
        transitive closure contains both verifiers, the computed bit is
        false, and the declared `true` is reported as a misdeclaration --
        plus the CG3 gap the cross-verifier evidence creates. Nothing
        falls back to a workspace-wide verdict."""
        self.kani_work_package()
        self.ws.patch(
            "ci/manifest/WP-A.json",
            lambda d: d["definition_of_done"]["required_guarantees"].append({
                "obligation_id": "Generic.C001",
                "assume_during_check": True,
                "required_assurance": required_assurance(
                    kinds=("kani-bounded-model-check",)
                ),
            }),
        )
        outcome, _ = self.ws.cluster()
        errors = self.errors(outcome)
        self.assertTrue(
            any(
                "conditions.single_verifier_system is declared as True" in e
                and "recomputed, never stored-and-trusted" in e
                for e in errors
            ),
            errors,
        )
        self.assert_cg3_blocked_naming(outcome, "WP-KANI")

    def test_a_kani_manifest_inside_the_closure_blocks_without_any_ledger(self):
        """The declaration half of the scan, still fail-closed for what
        the cluster actually reaches: a Kani-owned work package ADDED to
        the closure profile with no ledger at all -- nothing to read a
        kind string from -- is still inside this cluster's scope, and its
        missing achieved side withholds the verdict."""
        self.kani_work_package(ledger=False)
        self.ws.patch(
            "specs/_closure/scheduler-core.json",
            lambda d: d["work_packages"].append("WP-KANI"),
        )
        outcome, _ = self.ws.cluster()
        self.assert_cg3_blocked_naming(outcome, "WP-KANI")

    def test_the_control_closure_profile_list_placement_is_still_caught(self):
        """Leg C2, the issue's control: the same work package ADDED to
        the closure profile's work_packages still blocks -- the per-cluster
        scope is the closure plus its declared dependencies, never a
        loosening of the closure's own."""
        self.kani_work_package()
        self.ws.patch(
            "specs/_closure/scheduler-core.json",
            lambda d: d["work_packages"].append("WP-KANI"),
        )
        outcome, _ = self.ws.cluster()
        self.assert_cg3_blocked_naming(outcome, "WP-KANI")

    def test_one_missing_obligation_record_withholds_the_verdict(self):
        """Leg B2: premise (a) used to be >=1 record PER WORK PACKAGE,
        so WP-A losing its obligation record -- while its bridge record
        survives -- still printed VERIFIED at the same moment the gate
        blocked the cluster for 'recorded no achieved assurance'.
        Evaluated per obligation, the verdict moves with the record."""
        self.ws.patch("ci/results/WP-A.json", lambda d: d["obligation_records"].clear())
        outcome, _ = self.ws.cluster()
        self.assert_cg3_blocked_naming(outcome, "WP-A:Scheduler.C001")
        self.assertTrue(
            any("recorded no achieved assurance" in e for e in self.errors(outcome)),
            self.errors(outcome),
        )

    def test_a_missing_bridge_record_withholds_the_verdict_too(self):
        """The bridge half of premise (a): a required precondition with
        no bridge record blocks the cluster (G9's own finding), and the
        verdict must not read VERIFIED beside it either."""
        self.ws.patch("ci/results/WP-A.json", lambda d: d["bridge_records"].clear())
        outcome, _ = self.ws.cluster()
        self.assert_cg3_blocked_naming(outcome, "WP-A:BR-SCHED-TQ-001")

    def record_verus_slice(self) -> Path:
        """Record the P1 pilot's smallest Verus-only slice.

        One provided obligation, no generic callees, no bridge, and fresh
        official Verus output with its exact proof note. Intake writes the
        report; callers reopen it through G14. Returns the Verus JSON file
        so a test can make the recorded evidence stale."""
        work_package = "WP-A"
        self.ws.patch(
            f"ci/manifest/{work_package}.json",
            lambda data: (
                data["definition_of_done"].update({
                    "required_guarantees": [],
                    "required_preconditions_to_establish": [],
                }),
                data["definition_of_done"]["provided_guarantees"][0].update({
                    "harness": "verus",
                    "required_assurance": required_assurance(
                        kinds=("verus-deductive-check",)
                    ),
                }),
                data.update({"obligations": ["Scheduler.C001"]}),
            ),
        )
        for name in ("WP-B", "WP-C"):
            (self.ws.root / f"ci/manifest/{name}.json").unlink()
            (self.ws.root / f"ci/results/{name}.json").unlink()
        self.ws.patch(
            f"ci/results/{work_package}.json",
            lambda data: data.update({"bridge_records": []}),
        )
        self.ws.patch(
            "specs/_closure/scheduler-core.json",
            lambda data: (
                data.update({"work_packages": [work_package]}),
                data["conditions"].update({"owning_verifier": "verus"}),
            ),
        )
        function = "scheduler::check_dispatch"
        verus_json = {
            "func-details": {
                function: {
                    "obligation_proof_notes": ["ligature:Scheduler.C001"],
                    "failed_proof_notes": [],
                }
            },
            "verification-results": {
                "success": True,
                "verified": 1,
                "errors": 0,
                "is-verifying-entire-crate": True,
            },
            "verus-build": {"version": "0.2026.12.06.d8ac11a"},
        }
        path = self.ws.root / "ci/results/verus-output.json"
        path.write_text(json.dumps(verus_json, indent=2) + "\n")
        recorded = record_assurance_module.record_assurance(
            self.ws.root,
            work_package,
            [],
            verus_json="ci/results/verus-output.json",
            verus_function_specs=[f"Scheduler.C001={function}"],
        )
        self.assertEqual([entry.obligation_id for entry in recorded.recorded], ["Scheduler.C001"])
        return path

    def test_single_obligation_verus_p1_slice_recomputes_cg3(self):
        """The P1 pilot's smallest Verus-only slice: intake writes the
        report; G14 reopens it and computes CG3 from the recorded verifier
        evidence rather than a closure declaration."""
        self.record_verus_slice()

        outcome, workspace_findings = self.ws.cluster()
        self.assertEqual(outcome.status, "closes", [str(f) for f in outcome.findings])
        self.assertEqual(self.errors(outcome), [])
        self.assertEqual(workspace_findings, [])
        self.assertTrue(self.verified_infos(outcome), [str(f) for f in outcome.findings])

    def test_a_stale_verus_record_names_the_command_that_records_it_again(self):
        """chainlink #226: a recorded achievement whose Verus JSON no longer
        re-establishes the obligation is a blocking G14 finding. The pilot
        needs the finding's own remediation to name the exact command, not
        only the fact that evidence went stale."""
        path = self.record_verus_slice()
        path.write_text(json.dumps({"func-details": {}}, indent=2) + "\n")

        outcome, _ = self.ws.cluster()
        recheck = [
            str(f) for f in outcome.findings if "does not re-establish" in str(f)
        ]
        self.assertTrue(recheck, [str(f) for f in outcome.findings])
        text = "\n".join(recheck)
        self.assertIn("record-assurance", text)
        self.assertIn("--verus-json", text)
        self.assertIn("--verus-function", text)

    def test_an_unrelated_verus_package_does_not_join_this_cluster_scope(self):
        """chainlink #213: an unrelated Verus-owned work package in the
        same workspace neither establishes nor refutes this Creusot-only
        cluster's CG3. Keep the closure itself Creusot-owned so CG1 stays
        true; the declared verdict is computed from what this cluster
        reaches, so the sibling package changes nothing."""
        work_package = "WP-VERUS"
        verus_manifest = manifest(
            work_package,
            provided=[(
                "Generic.C001",
                required_assurance(kinds=("verus-deductive-check",)),
            )],
        )
        verus_manifest["definition_of_done"]["provided_guarantees"][0]["harness"] = "verus"
        self.ws.write("ci/manifest/WP-VERUS.json", verus_manifest)

        function = "mixed_verus::check"
        verus_json = {
            "func-details": {
                function: {
                    "obligation_proof_notes": ["ligature:Generic.C001"],
                    "failed_proof_notes": [],
                }
            },
            "verification-results": {
                "success": True,
                "verified": 1,
                "errors": 0,
                "is-verifying-entire-crate": True,
            },
            "verus-build": {"version": "0.2026.12.06.d8ac11a"},
        }
        self.ws.write("ci/results/verus-output.json", verus_json)
        recorded = record_assurance_module.record_assurance(
            self.ws.root,
            work_package,
            [],
            verus_json="ci/results/verus-output.json",
            verus_function_specs=[f"Generic.C001={function}"],
        )
        self.assertEqual([entry.obligation_id for entry in recorded.recorded], ["Generic.C001"])

        outcome, workspace_findings = self.ws.cluster()
        self.assertEqual(outcome.status, "closes", [str(f) for f in outcome.findings])
        self.assertEqual(self.errors(outcome), [])
        self.assertEqual(workspace_findings, [])
        self.assertTrue(self.verified_infos(outcome), [str(f) for f in outcome.findings])

    def test_the_advertised_relief_path_stays_authorable(self):
        """The gap message advertises one relief: a degradation record
        naming the condition with a tracking issue. It must work on the
        new failure modes too -- a Kani-owned dependency reached only
        through `depends_on` (leg C5) releases the cluster as DEGRADED,
        exit 0, never as closed, and the reason is still named. The
        record is ACCEPTED (chainlink #97), so this still exercises the
        advertised relief rather than the refusal."""
        self.kani_work_package()
        self.ws.patch("ci/manifest/WP-A.json", lambda d: d.update({"depends_on": ["WP-KANI"]}))
        record = valid_degradation()
        record["failed_conditions"] = [self.CG3]
        record["ceiling"] = "per-instantiation"
        record["capability_gap"] = "CG3"
        record["tracking_issue"] = "chainlink:93"
        self.ws.write_accepted_record(record)
        outcome, _ = self.ws.cluster()
        self.assertFalse(self.verified_infos(outcome), self.verified_infos(outcome))
        self.assertEqual(self.errors(outcome), [])
        self.assertEqual(outcome.status, "degraded")
        self.assertTrue(
            any(self.CG3 in d for d in self.degraded(outcome)), [str(f) for f in outcome.findings]
        )
        self.assertIn("does NOT close", outcome.summary())

    def test_a_dangling_depends_on_fails_the_verdict_closed(self):
        """A `depends_on` naming no manifest at all used to be invisible
        to every gate: the closure only follows obligation edges. The
        dependency the gate cannot read is exactly where a Kani-owned
        generic callee could sit, so it fails closed rather than out of
        scope."""
        self.ws.patch("ci/manifest/WP-A.json", lambda d: d.update({"depends_on": ["WP-GONE"]}))
        outcome, _ = self.ws.cluster()
        self.assert_cg3_blocked_naming(outcome, "WP-GONE")

    def test_a_declared_dependency_with_no_ledger_blocks_on_its_missing_assurance(self):
        """A declared dependency is a declared RELIANCE: its achieved
        side is loaded like a closure work package's, so a Kani-owned
        manifest with no report blocks on the missing report itself,
        with the work package named."""
        self.kani_work_package(ledger=False)
        self.ws.patch("ci/manifest/WP-A.json", lambda d: d.update({"depends_on": ["WP-KANI"]}))
        outcome, _ = self.ws.cluster()
        errors = self.errors(outcome)
        self.assertTrue(
            any("no assurance report" in e and "WP-KANI" in e for e in errors), errors
        )
        self.assertEqual(outcome.status, "blocked")

    def test_an_unreadable_ledger_in_a_declared_dependency_fails_the_verdict_closed(self):
        """A report that exists but cannot be read is not an absence of
        records -- it is records nobody can rule Kani-owned. A work
        package the cluster DECLARES through `depends_on` is inside its
        own closure scope, so it still fails closed, naming the work
        package."""
        self.ws.write("ci/manifest/WP-EXTRA.json", manifest(
            "WP-EXTRA", provided=[("Other.C001", required_assurance())]
        ))
        (self.ws.root / "ci" / "results" / "WP-EXTRA.json").write_text("{ not json")
        self.ws.patch("ci/manifest/WP-A.json", lambda d: d.update({"depends_on": ["WP-EXTRA"]}))
        outcome, _ = self.ws.cluster()
        self.assert_cg3_blocked_naming(outcome, "WP-EXTRA")

    def test_an_unreached_crusot_work_package_leaves_the_verdict_verified(self):
        """A creusot-owned work package the cluster never reaches -- no
        manifest edge to it, no ledger recorded yet -- changes nothing,
        because the per-cluster scope is the closure and its declared
        dependencies, not every manifest in the workspace."""
        self.ws.write("ci/manifest/WP-EXTRA.json", manifest(
            "WP-EXTRA", provided=[("Other.C001", required_assurance())]
        ))
        outcome, _ = self.ws.cluster()
        self.assertTrue(self.verified_infos(outcome), [str(f) for f in outcome.findings])
        self.assertEqual(self.errors(outcome), [])
        self.assertEqual(outcome.status, "closes")

    def add_kani_cluster(self) -> None:
        """The second, Kani-owned cluster in the same workspace -- the
        tinyxml2-creusot-kani shape chainlink #213 reproduces. It has its
        own bounded work package, its own closure profile, and no
        required-guarantee or `depends_on` edge from the Creusot cluster
        to it."""
        self.kani_work_package()
        profile = valid_profile()
        profile["cluster"] = "kani-core"
        profile["closure_kind"] = "bounded"
        profile["work_packages"] = ["WP-KANI"]
        profile["conditions"].update({
            "owning_verifier": "kani",
            "generic_callees_type_universal_or_creusot_owned": True,
        })
        self.ws.write("specs/_closure/kani-core.json", profile)

    def test_a_sibling_kani_cluster_only_degrades_the_kani_cluster(self):
        """chainlink #213's acceptance: one Creusot-only cluster and one
        Kani cluster in the same workspace. The Creusot cluster's G14 is
        evaluated over its own closure, so it CLOSES with no CG3
        degradation record; only the Kani cluster, whose own closure is
        bounded per monomorphization, needs the CG3 degradation.

        Before the fix, the workspace-wide capability scan read WP-KANI's
        `kani-bounded-model-check` ledger and forced BOTH clusters down to
        a CG3 capability gap."""
        self.add_kani_cluster()
        creusot, workspace_findings = self.ws.cluster("scheduler-core")
        kani, _ = self.ws.cluster("kani-core")

        self.assertEqual(self.errors(creusot), [], [str(f) for f in creusot.findings])
        self.assertTrue(self.verified_infos(creusot), [str(f) for f in creusot.findings])
        self.assertEqual(creusot.status, "closes")
        self.assertFalse(
            any(
                f.severity == "error" and f.condition == self.CG3
                for f in creusot.findings
            ),
            [str(f) for f in creusot.findings],
        )
        self.assertEqual(workspace_findings, [])

        self.assertTrue(
            any(self.CG3 in e and "cannot verify it" in e for e in self.errors(kani)),
            self.errors(kani),
        )
        self.assertEqual(kani.status, "blocked")

    def pilot_shape(self, count: int, risk_tier: str = "medium") -> None:
        """The tinyxml2-creusot-kani #184 shape the #213 acceptance was
        measured on, reduced to this fixture: the Creusot work package's
        declared functions are module-level FREE functions
        (`tinyxml2_creusot::convert::convert_utf32_to_utf8`), so no
        C_static caller role maps to them, while the crate's one report
        observes unresolved calls in concepts no manifest owns
        (Document/Parser/Printer/Error) and the manifest declares no
        bridge. C_static is a per-CRATE observation, so those unowned
        sites remain a project-level risk decision even though the
        cluster's own CG3 evidence is Creusot-only."""
        def shape_manifest(data: dict) -> None:
            data["functions"] = ["scheduler::dispatch"]
            data["definition_of_done"]["required_preconditions_to_establish"] = []

        def shape_report_data(data: dict) -> None:
            data["bridge_records"] = []

        self.ws.patch("ci/manifest/WP-A.json", shape_manifest)
        self.ws.patch("ci/results/WP-A.json", shape_report_data)
        # Keep the Kani sibling in a DIFFERENT crate, exactly as
        # tinyxml2-kani is separate from tinyxml2-creusot. Otherwise the
        # Kani work package would be a same-crate sibling and the unowned
        # calls below would correctly fail closed as unattributable.
        self.ws.patch(
            "ci/manifest/WP-KANI.json",
            lambda data: data.update({"functions": ["kani_crate::bounds::run"]}),
        )
        report = self.ws.read("ci/results/c_static/crates_scheduler.json")
        report["attribution_scope"]["local_concepts"].append("Ghost")
        callsites = unresolved_callsites(
            concept="Ghost",
            method="run",
            count=count,
            risk_tier=risk_tier,
        )
        if risk_tier != "medium":
            for site in callsites:
                site["risk_review"]["rationale"] = (
                    "fixture decision: an intra-cluster standard-library call, not a "
                    "concept edge"
                )
        report["callsites"] = callsites
        report["callsite_coverage"] = {
            "discovered": count,
            "resolved": 0,
            "unresolved": count,
        }
        self.ws.write("ci/results/c_static/crates_scheduler.json", report)
        human_tiers = [
            site for site in callsites if site.get("risk_tier_source") == "human"
        ]
        if human_tiers:
            # A low tier is a recorded human decision (chainlink #211); the
            # fixture records one instead of leaving a hand-edited tier G1b
            # would refuse before attribution was reached.
            callsite_decisions.apply_decisions(
                self.ws.root,
                load_callsite_reports(self.ws.root, require_decision_provenance=False),
                [
                    {
                        "callsite_id": site["callsite_id"],
                        "risk_tier": site["risk_tier"],
                        "rationale": "fixture: reviewed pilot-shape call-site tier",
                    }
                    for site in human_tiers
                ],
                reviewer="alice",
                decided_at="2026-11-18",
            )

    def test_the_pilot_shape_cg3_is_verified_while_pending_call_site_decisions_block(self):
        """The literal #184 snapshot at c5a378d, reduced: Creusot CG3 is
        VERIFIED from its own closure even beside the Kani cluster, but the
        cluster is still blocked by the 37 extractor-default medium
        unresolved call sites in its crate. Those are an INDEPENDENT
        project condition -- each needs a real human Stage 8A risk
        decision -- not a CG3 capability gap, so the fix must leave the
        count blocked and never manufacture a Creusot CG3 degradation."""
        self.add_kani_cluster()
        self.pilot_shape(count=37)

        creusot, workspace_findings = self.ws.cluster("scheduler-core")
        kani, _ = self.ws.cluster("kani-core")

        self.assertEqual(workspace_findings, [])
        self.assertEqual(creusot.status, "blocked")
        self.assertTrue(self.verified_infos(creusot), [str(f) for f in creusot.findings])
        self.assertFalse(
            any(
                f.severity == "error" and f.condition == self.CG3
                for f in creusot.findings
            ),
            [str(f) for f in creusot.findings],
        )
        self.assertTrue(
            any(
                f.condition == "unresolved_indirect_calls_at_or_above_medium"
                and "37 unresolved call site(s)" in str(f)
                for f in creusot.findings
            ),
            [str(f) for f in creusot.findings],
        )
        self.assertTrue(
            any(
                "conditions.unresolved_indirect_calls_at_or_above_medium is declared as 0"
                in e
                for e in self.errors(creusot)
            ),
            self.errors(creusot),
        )
        self.assertTrue(
            any(self.CG3 in e and "cannot verify it" in e for e in self.errors(kani)),
            self.errors(kani),
        )

    def test_the_pilot_shape_closes_after_real_call_site_decisions_without_a_cg3_record(self):
        """The same shape after the 37 human Stage 8A risk decisions: the
        unresolved sites are low, the declared condition matches, and the
        Creusot cluster CLOSES with CG3 verified and no degradation record.
        Only the Kani cluster still carries the CG3 capability gap. This is
        the #213 acceptance stated as a path, not as an approval: the
        decisions are what a human supplies, never a CG3 record."""
        self.add_kani_cluster()
        self.pilot_shape(count=37, risk_tier="low")

        creusot, workspace_findings = self.ws.cluster("scheduler-core")
        kani, _ = self.ws.cluster("kani-core")

        self.assertEqual(workspace_findings, [])
        self.assertEqual(self.errors(creusot), [], [str(f) for f in creusot.findings])
        self.assertTrue(self.verified_infos(creusot), [str(f) for f in creusot.findings])
        self.assertEqual(creusot.status, "closes")
        self.assertEqual(creusot.degradation_ceiling, None)
        self.assertEqual(creusot.degraded_conditions, ())
        self.assertTrue(
            any(self.CG3 in e and "cannot verify it" in e for e in self.errors(kani)),
            self.errors(kani),
        )
        self.assertEqual(kani.status, "blocked")

    def write_pilot_scope_result(
        self,
        classification="outside",
        *,
        reason=None,
        uncertainty=(),
        include_caller=True,
    ):
        """The tinyxml2 pilot's 37 unresolved callers are the crate's
        Parser/Document/Error/Printer observations. This reduced fixture uses
        one caller role (Ghost::run) for all of them; the point under test is
        that the scope result is what establishes exclusion, not a human tier
        and not a CG3 record."""
        reason = reason or f"fixture: the pilot caller is classified {classification}"
        callers = []
        if include_caller:
            callers.append({
                "item": {
                    "selector": "scheduler::Ghost::run",
                    "identity": "fixture::scheduler::Ghost::run",
                    "package": "scheduler",
                    "target": {"kind": "lib", "name": "scheduler"},
                    "kind": "inherent-method",
                    "role": {"concept": "Ghost", "method": "run"},
                },
                "classification": classification,
                "reason": reason,
                "evidence": {
                    "kind": "validated-boundary",
                    "identity": "fixture:pilot-boundary-check",
                    "description": "synthetic pilot scope evidence",
                },
            })
        result = {
            "schema_version": "1.0",
            "cluster": "scheduler-core",
            "binding": {},
            "extractor": {},
            "packages": [
                {
                    "crate_dir": "crates/scheduler",
                    "package": "scheduler",
                    "target": {"kind": "lib", "name": "scheduler"},
                }
            ],
            "roots": [],
            "supporting": [],
            "boundaries": [],
            "compiler_evidence": None,
            "callers": callers,
            "sites": [],
            "uncertainty": list(uncertainty),
            "summary": {
                "callers": {"reachable": 0, "outside": 0, "indeterminate": 0},
                "sites": {"reachable": 0, "outside": 0, "indeterminate": 0},
            },
        }
        self.ws.write("ci/results/scope/scheduler-core.json", result)
        return result

    def gate_pilot_with_scope(self, classification="outside", **kwargs):
        self.write_pilot_scope_result(classification, **kwargs)
        with patch("scope_analysis.validate_scope_result", return_value=[]):
            creusot, _ = self.ws.cluster("scheduler-core")
            try:
                kani, _ = self.ws.cluster("kani-core")
            except StopIteration:
                kani = None
        return creusot, kani

    def test_pilot_scope_exclusion_closes_creusot_without_a_cg3_record(self):
        """#221's reachability path: the 37 crate-wide medium observations stay
        in the C_static report, but a validated scope result places their
        caller outside the Creusot closure. Creusot closes with its declared
        `partial` kind and no CG3 degradation; Kani's CG3 decision stays local
        to its own cluster."""
        self.add_kani_cluster()
        self.pilot_shape(count=37)
        self.ws.patch(
            "specs/_closure/scheduler-core.json",
            lambda data: data.update({"closure_kind": "partial"}),
        )

        creusot, kani = self.gate_pilot_with_scope("outside")

        self.assertEqual(creusot.status, "closes")
        self.assertEqual(creusot.closure_kind, "partial")
        self.assertEqual(creusot.callsite_scope["state"], "validated")
        self.assertEqual(
            creusot.callsite_scope["counts"],
            {"in_scope": 0, "excluded": 37, "indeterminate": 0},
        )
        self.assertFalse(
            any(
                f.condition == self.CG3 and f.severity == "error"
                for f in creusot.findings
            ),
            [str(f) for f in creusot.findings],
        )
        self.assertEqual(creusot.degradation_ceiling, None)
        self.assertTrue(
            any(self.CG3 in e and "cannot verify it" in e for e in self.errors(kani)),
            self.errors(kani),
        )
        self.assertEqual(kani.status, "blocked")
        # The crate-wide observation is preserved; only the gate's attribution
        # changed.
        report = self.ws.read("ci/results/c_static/crates_scheduler.json")
        self.assertEqual(len(report["callsites"]), 37)

    def test_pilot_reachable_medium_control_still_blocks(self):
        self.add_kani_cluster()
        self.pilot_shape(count=37)
        creusot, _ = self.gate_pilot_with_scope("reachable")

        self.assertEqual(creusot.status, "blocked")
        self.assertEqual(creusot.callsite_scope["counts"]["in_scope"], 37)
        self.assertTrue(
            any(
                f.condition == "unresolved_indirect_calls_at_or_above_medium"
                and "37 unresolved call site(s)" in str(f)
                for f in creusot.findings
            ),
            [str(f) for f in creusot.findings],
        )

    def test_pilot_indeterminate_scope_keeps_the_issue_open(self):
        self.add_kani_cluster()
        self.pilot_shape(count=37)
        creusot, _ = self.gate_pilot_with_scope(
            "indeterminate",
            reason="the pilot's Parser/Document/Error/Printer callers have no "
            "compiler coverage for indirect dispatch",
        )

        self.assertEqual(creusot.status, "blocked")
        self.assertEqual(creusot.callsite_scope["counts"]["indeterminate"], 37)
        self.assertTrue(
            any("call-site scope is indeterminate" in e for e in self.errors(creusot)),
            self.errors(creusot),
        )

    def test_pilot_cross_verifier_dependency_is_not_hidden_by_scope_exclusion(self):
        """A scope exclusion removes C_static call-site noise, never a
        required-guarantee/depends_on path into the Kani cluster: CG3 remains
        a local capability gap and the declared single-verifier contract is
        still refuted."""
        self.add_kani_cluster()
        self.pilot_shape(count=37)
        self.ws.patch(
            "ci/manifest/WP-A.json",
            lambda data: data.update({"depends_on": ["WP-KANI"]}),
        )
        self.ws.patch(
            "specs/_closure/scheduler-core.json",
            lambda data: data.update({"closure_kind": "partial"}),
        )

        creusot, _ = self.gate_pilot_with_scope("outside")

        self.assertEqual(creusot.status, "blocked")
        self.assertTrue(
            any(self.CG3 in e for e in self.errors(creusot)),
            self.errors(creusot),
        )
        self.assertTrue(
            any(
                "depends_on is scheduling metadata" in str(finding)
                and "WP-KANI" in str(finding)
                for finding in creusot.findings
            ),
            [str(finding) for finding in creusot.findings],
        )


class DegradationTest(GateTestCase):
    def add_record(self, failed_conditions, ceiling="harness-tested"):
        """An ACCEPTED degradation record: written, provenanced against
        the approval log, and ratified over its exact bytes
        (chainlink #97). Every `degraded` assertion below is about the
        ceiling rules, so the record has to clear the provenance gate to
        reach them at all."""
        record = valid_degradation()
        record["failed_conditions"] = failed_conditions
        record["ceiling"] = ceiling
        self.ws.write_accepted_record(record)

    def test_a_named_condition_is_degraded_not_blocked(self):
        self.ws.write(
            "crates/scheduler/specs/_bridges/BR-SCHED-TQ-001.json",
            bridge_spec(protocol_class="non-pairwise"),
        )
        self.ws.patch(
            "specs/_closure/scheduler-core.json",
            lambda d: d["conditions"].update({"protocol_class_all_pairwise": False}),
        )
        self.add_record(["protocol_class_all_pairwise"])
        outcome, _ = self.ws.cluster()
        self.assertEqual(self.errors(outcome), [])
        self.assertEqual(outcome.status, "degraded")
        self.assertTrue(any("accepted as degradation under ceiling" in d for d in self.degraded(outcome)))

    def test_a_degraded_cluster_never_reads_as_closed(self):
        self.ws.write(
            "crates/scheduler/specs/_bridges/BR-SCHED-TQ-001.json",
            bridge_spec(protocol_class="non-pairwise"),
        )
        self.ws.patch(
            "specs/_closure/scheduler-core.json",
            lambda d: d["conditions"].update({"protocol_class_all_pairwise": False}),
        )
        self.add_record(["protocol_class_all_pairwise"])
        outcome, _ = self.ws.cluster()
        self.assertIn("does NOT close", outcome.summary())
        self.assertNotIn("closes:", outcome.summary())

    def test_a_record_cannot_excuse_a_missing_proof(self):
        self.ws.patch("ci/results/WP-C.json", lambda d: d["obligation_records"][0]["record"]["claim"].update(
            {"result": "fail"}))
        self.add_record(["transitive_assumptions_within_policy"])
        outcome, _ = self.ws.cluster()
        self.assertTrue(self.errors(outcome))
        self.assertEqual(outcome.status, "blocked")

    def test_a_record_cannot_excuse_an_undischarged_cycle_it_does_not_name(self):
        self.ws.patch("ci/manifest/WP-C.json", lambda d: d["definition_of_done"].update({
            "required_guarantees": [{
                "obligation_id": "Scheduler.C001",
                "assume_during_check": True,
                "required_assurance": required_assurance(),
            }]
        }))
        self.add_record(["single_verifier_system"])
        outcome, _ = self.ws.cluster()
        self.assertTrue(any("mutual satisfaction is not soundness" in e for e in self.errors(outcome)))

    def test_a_record_can_accept_an_undischarged_cycle_when_it_names_it(self):
        # CG6 is a capability gap like any other: a human may accept the
        # ceiling, but only by naming the condition and the issue.
        self.ws.patch("ci/manifest/WP-C.json", lambda d: d["definition_of_done"].update({
            "required_guarantees": [{
                "obligation_id": "Scheduler.C001",
                "assume_during_check": True,
                "required_assurance": required_assurance(),
            }]
        }))
        self.ws.patch(
            "specs/_closure/scheduler-core.json",
            lambda d: d["conditions"].update({"scc_wellfoundedness_discharged": False}),
        )
        self.add_record(["scc_wellfoundedness_discharged"], ceiling="human-risk-acceptance")
        outcome, _ = self.ws.cluster()
        self.assertEqual(self.errors(outcome), [])
        self.assertEqual(outcome.status, "degraded")


class ScopeReductionReportingTest(GateTestCase):
    """chainlink #232/#240: an active unverifiable region is named
    everywhere and is NEVER counted as covered."""

    def test_an_active_region_blocks_and_is_named_in_text_and_json(self):
        reduction = self.ws.add_scope_reduction()
        outcome, _ = self.ws.cluster()

        self.assertEqual(outcome.status, "blocked")
        self.assertIn("scope-reduced", outcome.summary())
        self.assertIn(reduction["reduction_id"], outcome.summary())
        self.assertIn("tool_version=0.67.0", outcome.summary())
        self.assertIn("kani-ssse3-intrinsic-lowering", outcome.summary())
        self.assertTrue(
            any("active unverifiable region" in error for error in self.errors(outcome))
        )

        report = outcome.as_dict()
        self.assertEqual(
            report["scope"]["scope_reduced_obligations"], ["TaskQueue.C003"]
        )
        schema = json.loads((ROOT / "docs" / "g14-report-schema.json").read_text())
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            report_outcomes([outcome], [], as_json=True)
        payload = json.loads(buffer.getvalue())
        errors = list(make_validator(schema).iter_errors(payload))
        self.assertEqual(errors, [], [error.message for error in errors])
        self.assertEqual(len(report["scope_reductions"]), 1)
        view = report["scope_reductions"][0]
        self.assertEqual(view["reduction_id"], reduction["reduction_id"])
        self.assertEqual(view["relation"], "own")
        self.assertEqual(view["verifier"], "kani")
        self.assertEqual(view["tool_version"], "0.67.0")
        self.assertEqual(view["capability_gap"], "kani-ssse3-intrinsic-lowering")
        self.assertNotIn(
            "TaskQueue.C003",
            [item["obligation_id"] for item in report["evaluated_obligation_records"]],
        )
        self.assertNotIn(
            "TaskQueue.C003",
            [
                item["obligation_id"]
                for item in report["rechecked_proof_artifacts"]
            ],
        )

        code, printed = self.ws.run()
        self.assertEqual(code, EXIT_BLOCKED)
        self.assertIn(reduction["reduction_id"], printed)
        self.assertIn("kani-ssse3-intrinsic-lowering", printed)

    def test_function_only_region_is_visible_and_counted(self):
        reduction = self.ws.add_scope_reduction(
            obligation_ids=(), functions=("scheduler::x",)
        )
        outcome, _ = self.ws.cluster()

        self.assertEqual(outcome.status, "blocked")
        report = outcome.as_dict()
        self.assertEqual(report["scope"]["scope_reduced_functions"], ["scheduler::x"])
        self.assertEqual(report["scope"]["scope_reduced_obligations"], [])
        self.assertNotIn("closed with", outcome.summary())
        self.assertNotIn("closes:", outcome.summary())
        self.assertIn("1 scope-reduced obligation", outcome.summary())
        self.assertIn(reduction["reduction_id"], outcome.summary())

    def test_accepted_degradation_releases_as_degraded_and_keeps_region_named(self):
        reduction = self.ws.add_scope_reduction()
        self.ws.write(
            "crates/scheduler/specs/_bridges/BR-SCHED-TQ-001.json",
            bridge_spec(protocol_class="non-pairwise"),
        )
        self.ws.patch(
            "specs/_closure/scheduler-core.json",
            lambda profile: profile["conditions"].update(
                {"protocol_class_all_pairwise": False}
            ),
        )
        record = valid_degradation()
        record["failed_conditions"] = ["protocol_class_all_pairwise"]
        self.ws.write_accepted_record(record)

        outcome, _ = self.ws.cluster()
        self.assertEqual(self.errors(outcome), [])
        self.assertEqual(outcome.status, "degraded")
        self.assertIn("does NOT close", outcome.summary())
        self.assertIn("closed with 1 scope-reduced obligation", outcome.summary())
        self.assertIn(reduction["reduction_id"], outcome.summary())
        self.assertTrue(
            any(
                "released as degraded with 1 scope-reduced obligation" in finding
                for finding in self.degraded(outcome)
            )
        )

        code, printed = self.ws.run()
        self.assertEqual(code, EXIT_OK)
        self.assertIn("scope-reduced obligation", printed)

    def test_downstream_cluster_requiring_a_reduced_guarantee_is_blocked(self):
        reduction = self.ws.add_scope_reduction()
        # The #239 regeneration removes the provider's own declaration. The
        # downstream manifest still REQUIRES it, which is the blocking case.
        self.ws.patch(
            "ci/manifest/WP-B.json",
            lambda data: (
                data.__setitem__(
                    "obligations",
                    [item for item in data["obligations"] if item != "TaskQueue.C003"],
                ),
                data["definition_of_done"].__setitem__(
                    "provided_guarantees",
                    [
                        entry
                        for entry in data["definition_of_done"]["provided_guarantees"]
                        if entry["obligation_id"] != "TaskQueue.C003"
                    ],
                ),
            ),
        )
        self.ws.write(
            "crates/scheduler/specs/_bridges/BR-SCHED-TQ-001.json",
            bridge_spec(protocol_class="non-pairwise"),
        )
        self.ws.patch(
            "specs/_closure/scheduler-core.json",
            lambda profile: profile["conditions"].update(
                {"protocol_class_all_pairwise": False}
            ),
        )
        profile = valid_profile()
        profile["cluster"] = "scheduler-consumer"
        profile["work_packages"] = ["WP-A"]
        profile["conditions"]["protocol_class_all_pairwise"] = False
        self.ws.write("specs/_closure/scheduler-consumer.json", profile)

        downstream, _ = self.ws.cluster("scheduler-consumer")
        self.assertEqual(downstream.status, "blocked")
        self.assertTrue(
            any(
                reduction["reduction_id"] in error and "downstream" in error.lower()
                for error in self.errors(downstream)
            )
        )
        views = downstream.as_dict()["scope_reductions"]
        downstream_view = next(view for view in views if view["relation"] == "downstream")
        self.assertEqual(downstream_view["affected_obligations"], ["TaskQueue.C003"])
        self.assertEqual(downstream_view["cluster"], "scheduler-core")

        # The owner's accepted record does not release the downstream
        # cluster; it must have its own.
        owner_record = valid_degradation()
        owner_record["failed_conditions"] = ["protocol_class_all_pairwise"]
        self.ws.write_accepted_record(owner_record)
        downstream, _ = self.ws.cluster("scheduler-consumer")
        self.assertEqual(downstream.status, "blocked")

        record = valid_degradation()
        record["cluster"] = "scheduler-consumer"
        record["failed_conditions"] = [
            "protocol_class_all_pairwise",
            "generic_callees_type_universal_or_creusot_owned",
        ]
        # The record instantiates CG3 as well as the protocol failure;
        # chainlink #253's ceiling contract is per-instantiation whenever
        # the CG3 condition is named.
        record["ceiling"] = "per-instantiation"
        record["capability_gap"] = "CG3"
        self.ws.write_accepted_record(
            record, relative="specs/_closure/scheduler-consumer.degradation.json"
        )
        downstream, _ = self.ws.cluster("scheduler-consumer")
        self.assertEqual(downstream.status, "degraded")
        self.assertIn("closed with 1 scope-reduced obligation", downstream.summary())

    def test_expected_obligations_pin_still_fails_for_a_silent_drop(self):
        self.ws.patch(
            "ci/manifest/WP-A.json",
            lambda data: (
                data.__setitem__(
                    "obligations",
                    [item for item in data["obligations"] if item != "Scheduler.C001"],
                ),
                data["definition_of_done"].__setitem__(
                    "provided_guarantees",
                    [
                        entry
                        for entry in data["definition_of_done"]["provided_guarantees"]
                        if entry["obligation_id"] != "Scheduler.C001"
                    ],
                ),
            ),
        )
        self.ws.patch(
            "specs/_closure/scheduler-core.json",
            lambda data: data.update({
                "expected_obligations": [
                    "Scheduler.C001", "TaskQueue.C003", "Clock.C007"
                ]
            }),
        )

        outcome, _ = self.ws.cluster()
        scope = outcome.as_dict()["scope"]["expected_obligations"]
        self.assertEqual(scope["state"], "mismatch")
        self.assertEqual(scope["missing"], ["Scheduler.C001"])
        self.assertTrue(
            any("expected_obligations pin" in error for error in self.errors(outcome))
        )

    def test_expected_obligations_pin_accepts_the_recorded_reduced_set(self):
        self.ws.add_scope_reduction(
            work_package="WP-A", obligation_ids=("Scheduler.C001",)
        )
        # The regeneration #239 performs: the reduced obligation is gone
        # from the manifest, but the ledger records exactly what removed it.
        self.ws.patch(
            "ci/manifest/WP-A.json",
            lambda data: (
                data.__setitem__(
                    "obligations",
                    [item for item in data["obligations"] if item != "Scheduler.C001"],
                ),
                data["definition_of_done"].__setitem__(
                    "provided_guarantees",
                    [
                        entry
                        for entry in data["definition_of_done"]["provided_guarantees"]
                        if entry["obligation_id"] != "Scheduler.C001"
                    ],
                ),
            ),
        )
        self.ws.patch(
            "specs/_closure/scheduler-core.json",
            lambda data: data.update({
                "expected_obligations": [
                    "Scheduler.C001", "TaskQueue.C003", "Clock.C007"
                ]
            }),
        )

        outcome, _ = self.ws.cluster()
        scope = outcome.as_dict()["scope"]["expected_obligations"]
        self.assertEqual(scope["state"], "matched")
        self.assertEqual(scope["missing"], [])
        self.assertEqual(scope["unexpected"], [])
        # It is still not counted as evaluated/covered.
        self.assertEqual(outcome.status, "blocked")
        self.assertNotIn(
            "Scheduler.C001",
            [item["obligation_id"] for item in outcome.evaluated_obligation_records],
        )


class ReportingTest(GateTestCase):
    def test_no_clusters_fails_closed(self):
        (self.ws.root / "specs/_closure/scheduler-core.json").unlink()
        code, printed = self.ws.run()
        self.assertEqual(code, EXIT_BLOCKED)
        self.assertIn("an empty closure is not a release", printed)

    def test_the_gate_never_asserts_a_global_guarantee(self):
        code, printed = self.ws.run()
        self.assertEqual(code, EXIT_OK)
        self.assertIn(PER_CLUSTER_NOTE, printed)
        for forbidden in ("pipeline closed", "everything closed", "all clusters closed", "release is closed"):
            self.assertNotIn(forbidden, printed)

    def test_a_blocked_cluster_exits_non_zero(self):
        (self.ws.root / "ci/results/WP-C.json").unlink()
        code, printed = self.ws.run()
        self.assertEqual(code, EXIT_BLOCKED)
        self.assertIn("BLOCKED", printed)

    def test_a_degraded_cluster_exits_zero_and_says_so(self):
        self.ws.write(
            "crates/scheduler/specs/_bridges/BR-SCHED-TQ-001.json",
            bridge_spec(protocol_class="non-pairwise"),
        )
        self.ws.patch(
            "specs/_closure/scheduler-core.json",
            lambda d: d["conditions"].update({"protocol_class_all_pairwise": False}),
        )
        record = valid_degradation()
        record["failed_conditions"] = ["protocol_class_all_pairwise"]
        self.ws.write_accepted_record(record)
        code, printed = self.ws.run()
        self.assertEqual(code, EXIT_OK)
        self.assertIn("released under an accepted degradation record", printed)

    def test_cli_refuses_a_workspace_with_no_closure_directory(self):
        """chainlink #237: the refusal names the draft/approve producer
        commands and marks approval as a human checkpoint."""
        with tempfile.TemporaryDirectory() as tmp:
            err = io.StringIO()
            with redirect_stderr(err):
                code = main([tmp])
            self.assertEqual(code, EXIT_INPUT_ERROR)
            refusal = err.getvalue()
            self.assertIn("no closure directory", refusal)
            self.assertNotIn("docs/closure-profile-schema.json", refusal)
            self.assertIn("ligature draft 3 closure-profile-drafting", refusal)
            self.assertIn("ligature approve", refusal)
            self.assertIn("--reviewer <human>", refusal)
            self.assertIn("human checkpoint", refusal)
            self.assertIn("next action (human-decision)", refusal)

    def test_cli_refuses_a_missing_workspace(self):
        self.assertEqual(main([str(self.ws.root / "nope")]), EXIT_INPUT_ERROR)

    def test_cli_end_to_end(self):
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main([str(self.ws.root)]), EXIT_OK)


class InvalidClosureArtifactDiagnosticsTest(GateTestCase):
    """chainlink #49: an invalid closure artifact is fail-closed excluded
    from closure computation, but must not be dropped silently -- a
    workspace finding names the file and points to validate-closure."""

    def test_invalid_profile_is_named_explicitly(self):
        self.ws.patch(
            "specs/_closure/scheduler-core.json",
            lambda d: d["conditions"].update({"owning_verifier": "kani"}),  # closure_kind stays
        )  # deductive -- G17: a Kani-owned cluster can never claim deductive closure.
        outcomes, workspace_findings = self.ws.outcomes()
        self.assertEqual(outcomes, [])
        reasons = [str(f) for f in workspace_findings]
        self.assertTrue(
            any("scheduler-core.json" in r and "ignored as invalid" in r for r in reasons), reasons
        )
        self.assertTrue(any("pipeline.py validate-closure" in r for r in reasons), reasons)

    def test_invalid_degradation_record_is_named_while_condition_findings_remain(self):
        self.ws.write(
            "crates/scheduler/specs/_bridges/BR-SCHED-TQ-001.json",
            bridge_spec(protocol_class="non-pairwise"),
        )
        self.ws.patch(
            "specs/_closure/scheduler-core.json",
            lambda d: d["conditions"].update({"protocol_class_all_pairwise": False}),
        )
        record = valid_degradation()
        record["failed_conditions"] = ["protocol_class_all_pairwise"]
        del record["affected_edges"]  # schema-required field missing -- G1a invalid
        self.ws.write("specs/_closure/scheduler-core.degradation.json", record)

        outcome, workspace_findings = self.ws.cluster()

        self.assertEqual(outcome.status, "blocked")
        self.assertTrue(
            any("protocol_class_all_pairwise" in e for e in self.errors(outcome)),
            "the real closure-condition finding must stay visible, not be swallowed by the "
            "invalid-degradation diagnostic",
        )
        reasons = [str(f) for f in workspace_findings]
        self.assertTrue(
            any("scheduler-core.degradation.json" in r and "ignored as invalid" in r for r in reasons),
            reasons,
        )

    def test_valid_degradation_without_valid_profile_retains_existing_diagnostic(self):
        (self.ws.root / "specs" / "_closure" / "scheduler-core.json").unlink()
        self.ws.write("specs/_closure/scheduler-core.degradation.json", valid_degradation())

        outcomes, workspace_findings = self.ws.outcomes()

        self.assertEqual(outcomes, [])
        reasons = [str(f) for f in workspace_findings]
        self.assertTrue(any("has a degradation record but no valid closure profile" in r for r in reasons))
        self.assertFalse(any("ignored as invalid" in r for r in reasons), reasons)

    def test_valid_profile_degradation_pair_has_no_invalid_artifact_finding(self):
        self.ws.write(
            "crates/scheduler/specs/_bridges/BR-SCHED-TQ-001.json",
            bridge_spec(protocol_class="non-pairwise"),
        )
        self.ws.patch(
            "specs/_closure/scheduler-core.json",
            lambda d: d["conditions"].update({"protocol_class_all_pairwise": False}),
        )
        record = valid_degradation()
        record["failed_conditions"] = ["protocol_class_all_pairwise"]
        self.ws.write_accepted_record(record)

        outcome, workspace_findings = self.ws.cluster()

        self.assertEqual(workspace_findings, [])
        self.assertEqual(outcome.status, "degraded")

    def test_malformed_profile_never_reaches_gate_cluster(self):
        """A profile missing nearly every required field would crash
        gate_cluster() on its first dict access if it were ever passed
        through -- reaching outcomes == [] with no exception is itself
        the proof it never got there."""
        self.ws.write(
            "specs/_closure/scheduler-core.json",
            {"schema_version": "1.0", "cluster": "scheduler-core"},
        )
        outcomes, workspace_findings = self.ws.outcomes()
        self.assertEqual(outcomes, [])
        self.assertTrue(any("ignored as invalid" in str(f) for f in workspace_findings))


class CanonicalDegradationRecordLoaderTest(GateTestCase):
    """chainlink #99: gate-g14's own workspaces, read through the ONE
    validated degradation-record loader.

    #99 did not rewire gate-g14 (chainlink #100 does that); what it owes
    this gate is the guarantee the wiring will rely on -- the loader and
    validate-closure reach the same verdict about every record in a real
    gate workspace, so the release route has one notion of what a record
    is worth rather than one per command."""

    def load(self):
        return load_degradation_records(self.ws.root)

    def gate_refused_records(self) -> set[str]:
        return {
            Path(f.path).name
            for f in validate_closure.validate(self.ws.root)
            if Path(f.path).name.endswith(".degradation.json")
        }

    def assertLoaderAgreesWithTheGate(self):
        records = self.load()
        self.assertEqual(
            {p.name for p in records.invalid},
            self.gate_refused_records(),
            "the loader and validate-closure must refuse exactly the same records",
        )
        return records

    def test_a_mislocated_record_is_named_when_no_closure_directory_exists(self):
        """A gate workspace whose ONLY degradation record is mislocated,
        with no specs/_closure/ at all: the gate's own canonical scan
        finds nothing there, so a loader that only ever looked inside
        the canonical directory would report 'no degradation declared'
        on a workspace that holds one. validate-closure names it by
        location, and so must the loader -- the cross-check above is
        what would silently stop holding."""
        shutil.rmtree(self.ws.root / "specs" / "_closure")
        self.ws.write("docs/_closure/scheduler-core.degradation.json", valid_degradation())
        self.assertFalse((self.ws.root / "specs" / "_closure").exists())

        records = self.assertLoaderAgreesWithTheGate()
        self.assertEqual(records.valid, {})
        self.assertTrue(
            any(
                "not directly under the canonical directory" in r
                for r in records.reasons_for(self.ws.root / "docs/_closure/scheduler-core.degradation.json")
            )
        )

    def test_a_workspace_with_no_records_at_all_reports_neither_side(self):
        """The control for the case above: with no records anywhere, both
        halves stay empty, so a named refusal can never be confused with
        'nothing is declared'."""
        self.assertEqual((self.load().valid, self.load().invalid), ({}, {}))

    def degraded_pair(self, accept=False, **overrides):
        """A cluster with one genuinely failing closure condition and a
        record covering it -- the shape the gate's degraded-release route
        acts on. `accept=True` runs the record through the real approval
        and ruling path, so a test asserting a `degraded` outcome
        exercises the gate's release route rather than a bypass."""
        self.ws.write(
            "crates/scheduler/specs/_bridges/BR-SCHED-TQ-001.json",
            bridge_spec(protocol_class="non-pairwise"),
        )
        self.ws.patch(
            "specs/_closure/scheduler-core.json",
            lambda d: d["conditions"].update({"protocol_class_all_pairwise": False}),
        )
        record = valid_degradation()
        record["failed_conditions"] = ["protocol_class_all_pairwise"]
        record.update(overrides)
        if accept:
            self.ws.write_accepted_record(record)
        else:
            self.ws.write(self.ws.DEGRADATION_RECORD, record)
        return record

    def test_a_consistent_pair_loads_as_the_one_valid_record(self):
        self.degraded_pair()
        records = self.assertLoaderAgreesWithTheGate()
        self.assertEqual(sorted(records.valid), ["scheduler-core"])
        self.assertEqual(
            records.record_for("scheduler-core")["failed_conditions"],
            ["protocol_class_all_pairwise"],
        )

    def test_the_loader_yields_exactly_the_pair_gate_g14_already_uses(self):
        """Same records, same refusals, so wiring gate-g14 onto this
        loader (chainlink #100) changes nothing about a clean workspace:
        the cluster is released as degraded under its accepted record,
        exactly as before."""
        self.degraded_pair(accept=True)
        outcome, _ = self.ws.cluster()
        self.assertEqual(outcome.status, "degraded")
        self.assertEqual(self.errors(outcome), [])
        self.assertEqual(
            [f.condition for f in outcome.findings if f.severity == "degraded"],
            ["protocol_class_all_pairwise"],
        )

        records = self.load()
        self.assertEqual(sorted(records.valid), ["scheduler-core"])
        self.assertEqual(records.invalid, {})

    def test_a_cg3_tracking_record_stays_valid_here_too(self):
        """chainlink #86's one exception is the loader's too: a CG3 record
        beside a `true` declaration is the tracking record plan.md §3
        requires, and gate-g14 -- not the loader -- decides staleness for
        that key from the closure's own records."""
        record = valid_degradation()
        record["failed_conditions"] = ["generic_callees_type_universal_or_creusot_owned"]
        record["ceiling"] = "per-instantiation"
        record["capability_gap"] = "CG3"
        self.ws.write(self.ws.DEGRADATION_RECORD, record)
        records = self.assertLoaderAgreesWithTheGate()
        self.assertTrue(records.is_valid("scheduler-core"))

    def test_a_malformed_failed_conditions_is_refused_with_its_own_reason(self):
        self.degraded_pair(failed_conditions="protocol_class_all_pairwise")
        records = self.assertLoaderAgreesWithTheGate()
        self.assertEqual(records.valid, {})
        reasons = records.reasons_for(self.ws.root / self.ws.DEGRADATION_RECORD)
        self.assertTrue(
            any("failed_conditions must be an array of closure-condition keys" in r for r in reasons),
            reasons,
        )

    def test_a_schema_invalid_record_is_refused_and_names_its_own_field(self):
        self.degraded_pair()
        record = json.loads((self.ws.root / self.ws.DEGRADATION_RECORD).read_text())
        record["verifier"] = "creusot-deductive-check"
        self.ws.write(self.ws.DEGRADATION_RECORD, record)
        records = self.assertLoaderAgreesWithTheGate()
        self.assertEqual(records.valid, {})
        reasons = records.reasons_for(self.ws.root / self.ws.DEGRADATION_RECORD)
        self.assertTrue(any("verifier" in r for r in reasons), reasons)

    def test_a_record_beside_an_invalid_profile_is_refused(self):
        self.degraded_pair()
        self.ws.patch(
            "specs/_closure/scheduler-core.json",
            lambda d: d["conditions"].update({"owning_verifier": "kani"}),  # G17: deductive + kani
        )
        records = self.assertLoaderAgreesWithTheGate()
        self.assertEqual(records.valid, {})
        self.assertTrue(
            any(
                "no closure profile beside it" in r
                for r in records.reasons_for(self.ws.root / self.ws.DEGRADATION_RECORD)
            ),
            "an unreadable profile declares nothing, so a record beside it can be checked "
            "against nothing",
        )

    def test_no_record_declared_is_distinguishable_from_a_refused_one(self):
        """The distinction #99's structured result exists for, on a real
        gate workspace: an empty valid index means either 'no degradation
        is declared' or 'one is declared and unusable', and only the
        invalid half tells them apart."""
        self.assertEqual((self.load().valid, self.load().invalid), ({}, {}))

        self.degraded_pair()
        self.ws.write(
            self.ws.DEGRADATION_RECORD,
            {**json.loads((self.ws.root / self.ws.DEGRADATION_RECORD).read_text()),
             "ceiling": "not-a-ceiling"},
        )
        records = self.load()
        self.assertEqual(records.valid, {})
        self.assertEqual(len(records.invalid), 1)


class GateHonorsCanonicalRecordValidationTest(GateTestCase):
    """chainlink #100: gate-g14 acts on records ONLY through chainlink
    #99's canonical validated loader, so a record `validate-closure`
    refuses can never release a cluster here.

    The pilot shape this closes is concrete. gate-g14 used to read a
    record out of the raw artifact index
    `load_cluster_artifacts_with_invalid()` returns, which carries
    per-file validation only -- none of the cross-artifact G17 pass, and
    no notion of a record filed in the wrong place at all. Two
    consequences, both reproduced below as the first two tests:

      * a record naming a stale excuse beside its own profile
        (validate-closure's G17) was accepted here: it downgraded the
        findings it named, the cluster printed `released under an
        accepted degradation record`, and gate-g14 exited 0 on a
        workspace `validate-closure` failed at 1;
      * a record filed outside specs/_closure/ was not refused but never
        looked at, so a workspace whose ONLY degradation record was
        mislocated read as `OK: 1 cluster(s) close` at exit 0.

    The load (`valid` is the only thing acted on) and the report
    (`invalid` is named, one error per record) are both load-bearing
    here, and the third test below asserts the exit status of the two
    commands agrees on every refusal -- which is what stops the second
    class of bug, a gate that quietly disagrees with its own validator.
    """

    def validate_closure_exit(self) -> int:
        """`pipeline.py validate-closure`'s own exit code, from its own
        CLI -- not an inspection of its findings, so the agreement
        asserted below is between the two commands an operator runs, not
        between this gate and a reading of the same list."""
        with redirect_stdout(io.StringIO()):
            return validate_closure.main([str(self.ws.root)])

    def assertBothCommandsRefuse(self, *expected_fragments):
        code, printed = self.ws.run()
        self.assertEqual(code, EXIT_BLOCKED, printed)
        self.assertEqual(self.validate_closure_exit(), 1, "validate-closure must fail too")
        self.assertNotIn(
            "released under an accepted degradation record",
            printed,
            "a record this gate may not act on must never be printed as an accepted release",
        )
        for fragment in expected_fragments:
            self.assertIn(fragment, printed)
        return printed

    def stale_excuse_pair(self) -> dict:
        """A cluster whose `protocol_class_all_pairwise` condition
        genuinely fails and is correctly recorded -- plus a SECOND
        excuse, `scc_wellfoundedness_discharged`, that its own profile
        declares as holding ('not-applicable'). The second is the stale
        excuse validate-closure refuses, and refusing the record for it
        means the FIRST -- legitimate -- excuse goes with it: one record
        is one excuse list, not two independently votable ones."""
        self.ws.write(
            "crates/scheduler/specs/_bridges/BR-SCHED-TQ-001.json",
            bridge_spec(protocol_class="non-pairwise"),
        )
        self.ws.patch(
            "specs/_closure/scheduler-core.json",
            lambda d: d["conditions"].update({"protocol_class_all_pairwise": False}),
        )
        record = valid_degradation()
        record["failed_conditions"] = [
            "protocol_class_all_pairwise",
            "scc_wellfoundedness_discharged",
        ]
        self.ws.write_accepted_record(record)
        return record

    def test_a_refused_record_is_never_acted_on_as_an_accepted_degradation(self):
        self.stale_excuse_pair()

        outcome, workspace_findings = self.ws.cluster()

        # The pilot's exact wrong answer: the record excused the very
        # finding it legitimately named, and the cluster was released.
        self.assertEqual(outcome.status, "blocked")
        self.assertEqual(self.degraded(outcome), [])
        self.assertTrue(
            any("protocol_class_all_pairwise" in e for e in self.errors(outcome)),
            "the condition the record named must come back unexcused as its own error",
        )
        self.assertTrue(
            any("stale excuse" in r for r in self._reasons(workspace_findings)),
            [str(f) for f in workspace_findings],
        )

    def test_a_refused_record_blocks_the_gate_through_the_cli(self):
        self.stale_excuse_pair()

        code, printed = self.ws.run()

        self.assertEqual(code, EXIT_BLOCKED)
        self.assertIn("FAIL:", printed)
        self.assertNotIn("released under an accepted degradation record", printed)

    def test_a_mislocated_record_is_named_rather_than_never_seen(self):
        """The other half of #99's `misplaced` map, and the case where
        gate-g14 and validate-closure disagreed most loudly: a record is
        only a record under specs/_closure/, and one filed elsewhere is
        refused by location -- so it is named at the path it was FOUND
        at. `report_outcomes()` prints workspace findings before the
        cluster lines, which is why this assertion looks at the whole
        printed output rather than at the outcome's own findings."""
        self.ws.write("docs/_closure/scheduler-core.degradation.json", valid_degradation())

        printed = self.assertBothCommandsRefuse(
            "not directly under the canonical directory",
        )
        self.assertIn("docs/_closure/scheduler-core.degradation.json", printed)

    def test_a_mislocated_record_still_blocks_beside_a_usable_one(self):
        """A refused record cannot be outvoted by a second, good one:
        the gate's own answer is per cluster, and one cluster may hold
        exactly one record, so a second one anywhere in the workspace is
        either the same record filed wrong or nothing this gate can
        validate."""
        self.ws.write(
            "crates/scheduler/specs/_bridges/BR-SCHED-TQ-001.json",
            bridge_spec(protocol_class="non-pairwise"),
        )
        self.ws.patch(
            "specs/_closure/scheduler-core.json",
            lambda d: d["conditions"].update({"protocol_class_all_pairwise": False}),
        )
        record = valid_degradation()
        record["failed_conditions"] = ["protocol_class_all_pairwise"]
        self.ws.write_accepted_record(record)
        self.ws.write("docs/_closure/scheduler-core.degradation.json", valid_degradation())

        self.assertBothCommandsRefuse("not directly under the canonical directory")

    def test_the_two_commands_agree_on_every_refused_record(self):
        """Exit-status agreement, over every way this fixture can make a
        record unusable -- the property #100 is really asserting. Each
        case is built on a workspace whose ONLY other fault would leave
        it releasing at exit 0, so a gate that ignored the refusal could
        not pass this by accident.

        The CG3 exception is deliberately absent from this table and is
        covered separately below: a generic_callees record beside a
        `true` declaration is NOT a refusal, because no profile/record
        comparison can tell an unverifiable declaration from a verified
        one."""
        def schema_invalid(ws):
            record = valid_degradation()
            record["failed_conditions"] = ["protocol_class_all_pairwise"]
            record["verifier"] = "creusot-deductive-check"  # G1a: additionalProperties: false
            ws.write(ws.DEGRADATION_RECORD, record)

        def failed_conditions_is_a_string(ws):
            record = valid_degradation()
            record["failed_conditions"] = "protocol_class_all_pairwise"
            ws.write(ws.DEGRADATION_RECORD, record)

        def failed_conditions_names_an_unknown_key(ws):
            record = valid_degradation()
            record["failed_conditions"] = ["looks_fine_to_me"]
            ws.write(ws.DEGRADATION_RECORD, record)

        def misnamed_cluster(ws):
            record = valid_degradation()
            record["cluster"] = "not-the-filename"
            ws.write(ws.DEGRADATION_RECORD, record)

        def no_valid_profile_beside_it(ws):
            record = valid_degradation()
            record["failed_conditions"] = ["protocol_class_all_pairwise"]
            ws.write(ws.DEGRADATION_RECORD, record)
            (ws.root / "specs/_closure/scheduler-core.json").unlink()

        cases = {
            "a stale excuse beside its own profile":
                lambda ws: self.stale_excuse_pair(),
            "a schema-invalid record": schema_invalid,
            "a failed_conditions string": failed_conditions_is_a_string,
            "an unknown condition key": failed_conditions_names_an_unknown_key,
            "a record whose cluster disagrees with its filename": misnamed_cluster,
            "a record with no valid profile beside it": no_valid_profile_beside_it,
        }
        for label, build in cases.items():
            with self.subTest(condition=label):
                self.setUp()
                build(self.ws)
                code, printed = self.ws.run()
                self.assertEqual(code, EXIT_BLOCKED, printed)
                self.assertEqual(self.validate_closure_exit(), 1, label)
                self.assertNotIn("released under an accepted degradation record", printed)

    def test_a_usable_record_still_releases_as_degraded(self):
        """The control for the whole class: wiring the gate onto the
        loader changes nothing about a workspace whose record
        `validate-closure` accepts. If this ever regresses, the fix has
        over-refused rather than under-refused."""
        self.ws.write(
            "crates/scheduler/specs/_bridges/BR-SCHED-TQ-001.json",
            bridge_spec(protocol_class="non-pairwise"),
        )
        self.ws.patch(
            "specs/_closure/scheduler-core.json",
            lambda d: d["conditions"].update({"protocol_class_all_pairwise": False}),
        )
        record = valid_degradation()
        record["failed_conditions"] = ["protocol_class_all_pairwise"]
        self.ws.write_accepted_record(record)

        outcome, workspace_findings = self.ws.cluster()

        self.assertEqual(workspace_findings, [])
        self.assertEqual(outcome.status, "degraded")
        self.assertEqual(self.errors(outcome), [])
        self.assertEqual(
            [f.condition for f in outcome.findings if f.severity == "degraded"],
            ["protocol_class_all_pairwise"],
        )
        code, printed = self.ws.run()
        self.assertEqual(code, EXIT_OK)
        self.assertEqual(self.validate_closure_exit(), 0)
        self.assertIn("released under an accepted degradation record", printed)

    def _reasons(self, findings) -> list[str]:
        return [str(f) for f in findings]


class GateOwnsTheCg3StalenessExceptionTest(GateTestCase):
    """The ONE place gate-g14 may refuse a record `validate-closure`
    accepts (chainlink #86, preserved through #99 and #100).

    `generic_callees_type_universal_or_creusot_owned` is the condition
    no profile/record comparison can settle in either direction: whether
    a callee is generic is type information nothing here carries. So the
    loader deliberately does NOT treat a CG3 record beside a `true`
    declaration as a stale excuse -- it is the tracking record plan.md
    §3 demands of a capability gap -- and staleness for that one key is
    decided HERE, from closure evidence, the moment the workspace's own
    artifacts verify the condition.

    These tests exist so the exception stays explicit rather than
    becoming an accident: if #100 had made the gate refuse CG3 records
    the way it refuses every other one, the check would pass and the
    pipeline would lose the ability to release a tracked CG3 gap at all.
    """

    CG3 = "generic_callees_type_universal_or_creusot_owned"

    def cg3_record(self) -> dict:
        record = valid_degradation()
        record["failed_conditions"] = [self.CG3]
        record["ceiling"] = "per-instantiation"
        record["capability_gap"] = "CG3"
        record["tracking_issue"] = "chainlink:86"
        return record

    def test_a_cg3_record_beside_a_true_declaration_is_valid_to_the_loader(self):
        """The loader's own half of the exception: `valid`, not
        `invalid`, so the gate below gets the chance to decide this one
        key itself instead of being told what to think of it."""
        self.ws.write(self.ws.DEGRADATION_RECORD, self.cg3_record())

        records = load_degradation_records(self.ws.root)
        self.assertTrue(records.is_valid("scheduler-core"), records.reasons_for(
            self.ws.root / self.ws.DEGRADATION_RECORD
        ))
        self.assertEqual(records.invalid, {})

    def test_a_tracked_cg3_gap_still_releases_as_degraded(self):
        """And the gate's half: the record reaches apply_degradation()
        through the loader's `valid` index and releases the cluster
        under its ceiling. Before #100 this path went through the raw
        artifact index; it must go on working afterwards, or the loader
        wiring would have silently retired #86's only remedy."""
        make_closure_kani_only(self.ws)
        self.ws.write_accepted_record(self.cg3_record())

        outcome, workspace_findings = self.ws.cluster()

        self.assertEqual(workspace_findings, [])
        self.assertEqual(self.errors(outcome), [])
        self.assertEqual(outcome.status, "degraded")
        self.assertTrue(
            any("accepted as degradation under ceiling 'per-instantiation' (chainlink:86)" in d
                for d in self.degraded(outcome)),
            [str(f) for f in outcome.findings],
        )
        code, printed = self.ws.run()
        self.assertEqual(code, EXIT_OK)
        self.assertEqual(validate_closure.main([str(self.ws.root)]), 0)

    def test_the_exception_is_the_only_way_the_two_commands_disagree(self):
        """The direction of the exception, stated once so it cannot be
        quietly widened: on a workspace whose artifacts VERIFY CG3, the
        accepted CG3 record is valid to `validate-closure` (exit 0) and
        is refused by gate-g14 as stale (exit 1). This is the single
        documented case of the gate being stricter, and the assertion is
        about the disagreement existing and being about CG3 -- not about
        it being absent, which `test_the_two_commands_agree_on_every_
        refused_record` already covers for every other record."""
        self.ws.write_accepted_record(self.cg3_record())

        records = load_degradation_records(self.ws.root)
        self.assertEqual(records.invalid, {})
        with redirect_stdout(io.StringIO()):
            self.assertEqual(validate_closure.main([str(self.ws.root)]), 0)

        outcome, _ = self.ws.cluster()
        self.assertEqual(outcome.status, "blocked")
        self.assertTrue(
            any("stale tracking record" in e for e in self.errors(outcome)),
            self.errors(outcome),
        )
        code, printed = self.ws.run()
        self.assertEqual(code, EXIT_BLOCKED)
        self.assertNotIn("released under an accepted degradation record", printed)


class DegradationProvenanceTest(GateTestCase):
    """chainlink #97, end to end through gate-g14: a degradation record
    releases a cluster only after the shared #96 checks pass -- its
    `review` block matches an entry in the approval audit log, and a
    `ratified` human ruling covers the record's exact current bytes.

    Every leg here is one the #94 pilot measured at exit 0 with the
    message "released under an accepted degradation record": a
    fabricated reviewer, no human_rulings.jsonl at all, a ruling over a
    hash the record has since outgrown, and a rejected ruling. The
    fixture failure they share is a non-pairwise bridge, so the cluster
    has a genuinely failing closure condition for the record to excuse
    -- i.e. these test the release ROUTE, not a cluster that was going
    to block anyway."""

    def make_pairwise_failure(self, condition="protocol_class_all_pairwise"):
        """The failing condition every record below is written to name,
        so a released cluster and a blocked one differ ONLY by whether
        the record was accepted."""
        self.ws.write(
            "crates/scheduler/specs/_bridges/BR-SCHED-TQ-001.json",
            bridge_spec(protocol_class="non-pairwise"),
        )
        self.ws.patch(
            "specs/_closure/scheduler-core.json",
            lambda d: d["conditions"].update({condition: False}),
        )
        return condition

    def record_naming(self, condition, **overrides) -> dict:
        record = valid_degradation()
        record["failed_conditions"] = [condition]
        record.update(overrides)
        return record

    def assertRefusedAndUnexcused(self, outcome, *expected_fragments):
        """The refusal has two halves, and a gate that only does the
        first is still wrong: the provenance gap must be named, AND the
        record must excuse nothing -- the condition finding it names has
        to survive as an ERROR rather than be downgraded to `degraded`.
        Otherwise the gate would print a cluster as released under an
        accepted degradation record while also printing that the record
        was never accepted."""
        errors = self.errors(outcome)
        for fragment in expected_fragments:
            self.assertTrue(
                any(fragment in e for e in errors),
                f"expected {fragment!r} among the errors; got: {errors}",
            )
        self.assertEqual(self.degraded(outcome), [], "an unaccepted record must excuse nothing")
        self.assertEqual(outcome.status, "blocked")

    # -- leg 1: the issue's fabricated reviewer ----------------------------

    def test_a_fabricated_reviewer_blocks_instead_of_releasing_the_cluster(self):
        """#94's exact record: review names someone who never reviewed
        anything, tracking issue names an issue nobody filed. The review
        block is schema-valid -- reviewer non-empty, reviewed_at a real
        date -- and nothing on disk distinguishes it from an approved
        one, which is exactly why it cannot be trusted.

        chainlink #253 gives the record a real target so this test stays
        about the provenance defect alone; an invented edge is its own
        refusal, covered by DegradationTargetTest."""
        condition = self.make_pairwise_failure()
        self.ws.write(
            self.ws.DEGRADATION_RECORD,
            self.record_naming(
                condition,
                affected_edges=["scheduler_dispatch__to__task_queue_pop_ready"],
                tracking_issue="chainlink:999999",
                review={"reviewer": "nobody-reviewed-this", "reviewed_at": "1999-01-01"},
            ),
        )
        # An audit log that exists but holds nothing, and a ruling that
        # DOES cover the record: so the only thing wrong is the
        # fabricated review, and the record must be refused for that
        # reason alone rather than for the absence of a log.
        log = self.ws.root / "ci" / "results" / "review_log.jsonl"
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("")
        self.ws.rule_on_record()
        outcome, _ = self.ws.cluster()
        self.assertRefusedAndUnexcused(outcome, "nobody-reviewed-this", "no matching approval entry")

    def test_an_empty_review_log_blocks_a_record_whose_block_merely_exists(self):
        """The log exists but proves nothing. Fail closed, exactly as
        review_provenance_gaps() does for a promotion's accepted set."""
        condition = self.make_pairwise_failure()
        self.ws.write(self.ws.DEGRADATION_RECORD, self.record_naming(condition))
        (self.ws.root / "ci" / "results" / "review_log.jsonl").write_text("")
        self.ws.rule_on_record()
        outcome, _ = self.ws.cluster()
        self.assertRefusedAndUnexcused(outcome, "no matching approval entry")

    def test_a_reviewer_mismatch_against_a_real_approval_entry_blocks(self):
        """Not a forgery of the log -- a REAL approval entry for a
        different human. The record's own block still has to match one."""
        condition = self.make_pairwise_failure()
        self.ws.write(self.ws.DEGRADATION_RECORD, self.record_naming(condition))
        self.ws.approve_record(review={"reviewer": "bob", "reviewed_at": REVIEW["reviewed_at"]})
        self.ws.rule_on_record()
        outcome, _ = self.ws.cluster()
        self.assertRefusedAndUnexcused(outcome, "no matching approval entry")

    # -- leg 2: the issue's missing human_rulings.jsonl --------------------

    def test_no_human_rulings_log_at_all_blocks(self):
        """#94: no human_rulings.jsonl exists in the workspace and the
        release succeeds anyway. Provenance alone cannot cover this --
        an unattended agent can run `approve` itself -- which is why
        accept-promotion added the ruling gate and why this gate needs
        it too."""
        condition = self.make_pairwise_failure()
        self.ws.write(self.ws.DEGRADATION_RECORD, self.record_naming(condition))
        self.ws.approve_record()
        outcome, _ = self.ws.cluster()
        self.assertRefusedAndUnexcused(outcome, "no human ruling log")
        self.assertFalse((self.ws.root / "ci" / "results" / "human_rulings.jsonl").exists())

    def test_an_unruled_artifact_in_an_existing_log_blocks(self):
        """The log exists and holds a ruling -- for something else. A
        ruling is an event over a named set, not a workspace-wide mood."""
        condition = self.make_pairwise_failure()
        self.ws.write(self.ws.DEGRADATION_RECORD, self.record_naming(condition))
        self.ws.approve_record()
        log = self.ws.root / "ci" / "results" / "human_rulings.jsonl"
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text("")
        outcome, _ = self.ws.cluster()
        self.assertRefusedAndUnexcused(outcome, "no human ruling recorded for this artifact")

    # -- leg 3: the issue's wrong hash -------------------------------------

    def test_a_ruling_over_a_hash_the_record_outgrew_blocks(self):
        """Ratify, then edit the record by one byte -- here the tracking
        issue, which is the field the pilot report called regex-only.
        #82's hash-pinning already guaranteed this for a promotion's
        artifact set; #97 is what makes it load-bearing here."""
        condition = self.make_pairwise_failure()
        self.ws.write(self.ws.DEGRADATION_RECORD, self.record_naming(condition))
        self.ws.approve_record()
        self.ws.rule_on_record()
        self.ws.patch(
            self.ws.DEGRADATION_RECORD,
            lambda d: d.update({"tracking_issue": "chainlink:999999"}),
        )
        outcome, _ = self.ws.cluster()
        self.assertRefusedAndUnexcused(outcome, "different version of this artifact")

    def test_a_weakened_ceiling_after_ratification_blocks(self):
        """The pilot's own field table: ceiling is enforced as an enum
        only, so `documented` (the weakest value -- "we wrote it down")
        released identically to human-risk-acceptance. With the ruling
        pinned to the record's bytes, downgrading the ceiling after the
        fact is exactly the edit the ruling stops covering."""
        condition = self.make_pairwise_failure()
        self.ws.write(
            self.ws.DEGRADATION_RECORD,
            self.record_naming(condition, ceiling="human-risk-acceptance"),
        )
        self.ws.approve_record()
        self.ws.rule_on_record()
        self.ws.patch(self.ws.DEGRADATION_RECORD, lambda d: d.update({"ceiling": "documented"}))
        outcome, _ = self.ws.cluster()
        self.assertRefusedAndUnexcused(outcome, "different version of this artifact")

    def test_a_rejected_ruling_blocks(self):
        condition = self.make_pairwise_failure()
        self.ws.write_accepted_record(self.record_naming(condition), verdict="rejected")
        outcome, _ = self.ws.cluster()
        self.assertRefusedAndUnexcused(outcome, "REJECTED")

    # -- leg 4: the valid ruling keeps the existing release behaviour ------

    def test_a_provenanced_and_ratified_record_still_releases_as_degraded(self):
        """The control. Nothing about the release ROUTE changed: a valid
        record still downgrades exactly the conditions it names, still
        exits 0, and still never says closed. G17 recomputation and the
        ceiling/tracking-issue wording are untouched."""
        condition = self.make_pairwise_failure()
        self.ws.write_accepted_record(self.record_naming(condition))
        outcome, workspace_findings = self.ws.cluster()
        self.assertEqual(workspace_findings, [])
        self.assertEqual(self.errors(outcome), [])
        self.assertEqual(outcome.status, "degraded")
        self.assertTrue(
            any("accepted as degradation under ceiling 'harness-tested' (chainlink:713)" in d
                for d in self.degraded(outcome)),
            [str(f) for f in outcome.findings],
        )
        self.assertIn("does NOT close", outcome.summary())
        self.assertNotIn("closes:", outcome.summary())

    def test_a_valid_record_exits_zero_through_the_cli(self):
        condition = self.make_pairwise_failure()
        self.ws.write_accepted_record(self.record_naming(condition))
        code, printed = self.ws.run()
        self.assertEqual(code, EXIT_OK)
        self.assertIn("released under an accepted degradation record", printed)

    def test_the_gate_refusal_exits_non_zero_through_the_cli(self):
        """#94 measured exit 0 with "released under an accepted
        degradation record". The same record, unreviewed, must exit
        blocked and must never print that sentence."""
        condition = self.make_pairwise_failure()
        self.ws.write(
            self.ws.DEGRADATION_RECORD,
            self.record_naming(
                condition,
                review={"reviewer": "nobody-reviewed-this", "reviewed_at": "1999-01-01"},
            ),
        )
        code, printed = self.ws.run()
        self.assertEqual(code, EXIT_BLOCKED)
        self.assertNotIn("released under an accepted degradation record", printed)
        self.assertIn("no approval audit log", printed)
        self.assertIn("no human ruling log", printed)

    def test_the_real_ruling_writer_produces_a_record_this_gate_accepts(self):
        """The control that keeps the fixture honest. Every other leg
        here hand-writes the two log entries, which would still pass if
        this gate read a DIFFERENT log than the tools that write them --
        the cwd-relative bug #45 and #82 already paid for twice. So one
        leg goes through generate_promotion_receipt.record_ruling()
        itself and an audit entry shaped exactly as
        review_checkpoint.approve() writes it, and asserts the release
        still happens. If the gate's two log paths ever drift from the
        sanctioned writers', this is the test that fails."""
        condition = self.make_pairwise_failure()
        record = self.record_naming(condition)
        self.ws.write(self.ws.DEGRADATION_RECORD, record)
        self.ws.approve_record()
        entry = record_ruling(
            self.ws.root,
            [self.ws.DEGRADATION_RECORD],
            reviewer="alice",
            verdict="ratified",
            descriptor_path=self.ws.root / "project-descriptor.json",
            ruled_at="2026-09-05",
        )
        self.assertEqual(
            [a["path"] for a in entry["artifacts"]], [self.ws.DEGRADATION_RECORD]
        )
        outcome, _ = self.ws.cluster()
        self.assertEqual(self.errors(outcome), [])
        self.assertEqual(outcome.status, "degraded")

    def test_the_gates_log_paths_are_the_ones_the_sanctioned_writers_use(self):
        """The drift guard, stated as path equality rather than inferred
        from behaviour. `approve` appends to
        pipeline._workspace_review_log, `record-ruling` appends wherever
        its own default resolves, and gate-g14 reads two paths -- all
        three must be the same two files, or this gate would be reading
        a log nobody writes (the cwd-relative bug #45 and #82 already
        paid for twice). Asserted against the real writer's own default,
        not against a copy of its path string."""
        # The review log: cmd_approve's, the shared resolver's, and the
        # file itself.
        self.assertEqual(
            pipeline._workspace_review_log(self.ws.root),
            review_checkpoint.review_log_path(self.ws.root),
        )
        self.assertEqual(
            review_log_path(self.ws.root),
            self.ws.root / "ci" / "results" / "review_log.jsonl",
        )
        # The ruling log: record_ruling() called with NO ruling_log
        # override writes to exactly the path gate-g14 reads.
        record_ruling(
            self.ws.root, ["project-descriptor.json"],
            reviewer="alice", verdict="ratified",
            descriptor_path=self.ws.root / "project-descriptor.json",
        )
        self.assertEqual(
            ruling_log_path(self.ws.root),
            self.ws.root / "ci" / "results" / "human_rulings.jsonl",
        )
        self.assertTrue(ruling_log_path(self.ws.root).is_file())

    # -- the gate must not have become the thing it replaced --------------

    def test_the_provenance_gap_cannot_be_excused_by_the_record_naming_it(self):
        """`failed_conditions` is a closed vocabulary of closure
        CONDITION keys, so there is no spelling of "this record was never
        reviewed" a record could put in its own list -- but that is worth
        proving rather than assuming, because the whole point of running
        the check BEFORE apply_degradation() is that no vocabulary can
        reach it."""
        condition = self.make_pairwise_failure()
        record = self.record_naming(condition)
        record["failed_conditions"] = [condition, "review_provenance", "degradation_record_gaps"]
        self.ws.write(self.ws.DEGRADATION_RECORD, record)
        outcome, _ = self.ws.cluster()
        self.assertEqual(self.degraded(outcome), [])
        self.assertEqual(outcome.status, "blocked")

    def test_a_workspace_with_no_degradation_record_is_unaffected(self):
        """The gate must not have created a new way to fail: the record is
        the only artifact these two logs are consulted about, so a
        workspace with no record closes exactly as it did before #97."""
        outcome, workspace_findings = self.ws.cluster()
        self.assertEqual(self.errors(outcome), [])
        self.assertEqual(workspace_findings, [])
        self.assertEqual(outcome.status, "closes")

    def test_g17_recomputation_still_refuses_a_mis_declared_bit_beside_a_valid_record(self):
        """The provenance gate must not have weakened the recomputation
        it sits in front of: an accepted record covering a condition
        still cannot excuse a profile bit that contradicts the closure
        (no degradation record ever could)."""
        condition = self.make_pairwise_failure("single_verifier_system")
        self.ws.patch(
            "ci/manifest/WP-C.json",
            lambda d: d["definition_of_done"].update({
                "required_guarantees": [{
                    "obligation_id": "Scheduler.C001",
                    "assume_during_check": True,
                    "required_assurance": required_assurance(),
                }]
            }),
        )
        self.ws.write_accepted_record(self.record_naming(condition))
        outcome, _ = self.ws.cluster()
        self.assertTrue(
            any("mutual satisfaction is not soundness" in e for e in self.errors(outcome)),
            [str(f) for f in outcome.findings],
        )
        self.assertEqual(outcome.status, "blocked")


class GraphAlgorithmTest(unittest.TestCase):
    """The closure machinery itself, away from any workspace."""

    def test_scc_finds_a_simple_cycle(self):
        components = strongly_connected_components({"a": {"b"}, "b": {"c"}, "c": {"a"}})
        self.assertIn(["a", "b", "c"], components)

    def test_scc_separates_independent_components(self):
        components = strongly_connected_components({"a": {"b"}, "b": {"a"}, "c": {"d"}, "d": set()})
        self.assertIn(["a", "b"], components)
        self.assertIn(["c"], components)
        self.assertIn(["d"], components)

    def test_scc_handles_a_deep_chain_without_recursion(self):
        # A release gate must not fall over on a long dependency chain.
        depth = 3000
        edges = {f"n{i}": {f"n{i + 1}"} for i in range(depth)}
        components = strongly_connected_components(edges)
        self.assertEqual(len(components), depth + 1)

    def test_a_self_dependency_counts_as_a_cycle(self):
        from gate_g14 import Closure

        closure = Closure(obligation_edges={"A.C001": {"A.C001"}})
        self.assertEqual(cycles(closure), [["A.C001"]])

    def test_closure_context_carries_the_cluster_facts_an_edge_cannot_know(self):
        context = closure_context(
            "scheduler-core", valid_profile(), "WP-A", "WP-B", "TaskQueue.C003", 2
        )
        self.assertEqual(context["cluster"], "scheduler-core")
        self.assertEqual(context["declared_closure_kind"], "deductive")
        self.assertEqual(context["declared_owning_verifier"], "creusot")
        self.assertEqual(context["requiring_work_package"], "WP-A")
        self.assertEqual(context["providing_work_package"], "WP-B")
        self.assertEqual(context["obligation_id"], "TaskQueue.C003")
        self.assertEqual(context["closure_depth"], 2)

    def test_satisfies_still_ignores_the_context(self):
        # #23's design decision, unchanged by #25 defining the shape: a
        # required_profile is authored governance, and ambient cluster
        # facts must not silently strengthen or weaken it.
        from satisfies import satisfies

        profile = required_assurance()
        record = achieved()
        without = satisfies(profile, record, None)
        with_context = satisfies(
            profile, record, closure_context("c", valid_profile(), "WP-A", "WP-B", "X.C001", 9)
        )
        self.assertEqual((without.holds, without.reasons), (with_context.holds, with_context.reasons))


class ManifestLoadingTest(GateTestCase):
    def test_manifest_directory_is_ci_manifest(self):
        self.assertEqual(
            work_package_manifest_dir_for(self.ws.root), (self.ws.root / "ci" / "manifest").resolve()
        )

    def test_all_three_manifests_load(self):
        manifests, findings = load_manifests(self.ws.root)
        self.assertEqual(sorted(manifests), ["WP-A", "WP-B", "WP-C"])
        self.assertEqual(findings, [])

    def test_provider_index_maps_every_provided_obligation(self):
        manifests, _ = load_manifests(self.ws.root)
        providers, findings = build_provider_index(manifests)
        self.assertEqual(
            providers, {"Scheduler.C001": "WP-A", "TaskQueue.C003": "WP-B", "Clock.C007": "WP-C"}
        )
        self.assertEqual(findings, [])

    def test_compute_closure_follows_dependencies_outside_the_cluster(self):
        manifests, _ = load_manifests(self.ws.root)
        providers, _ = build_provider_index(manifests)
        closure = compute_closure(["WP-A"], manifests, providers)
        self.assertEqual(sorted(closure.work_packages), ["WP-A", "WP-B", "WP-C"])
        self.assertEqual(closure.depth_by_obligation["Clock.C007"], 2)
        self.assertEqual(closure.unsupported, [])

    def test_a_workspace_with_no_manifests_reports_every_dependency_unsupported(self):
        for name in ("WP-A", "WP-B", "WP-C"):
            (self.ws.root / "ci" / "manifest" / f"{name}.json").unlink()
        outcome, _ = self.ws.cluster()
        self.assertTrue(any("no valid manifest for it was found" in e for e in self.errors(outcome)))

    def write_installation_manifest(self) -> None:
        """`ligature init`'s ownership manifest, at its fixed path
        ci/manifest/installation.json -- an unrelated schema that shares
        the directory and filename suffix with work-package manifests
        (chainlink #66)."""
        self.ws.write("ci/manifest/installation.json", {
            "manifest_schema_version": "1.0",
            "adjudicator": {
                "kind": "zipapp",
                "version": "1.0.0",
                "content_hash": "sha256:" + "0" * 64,
            },
            "descriptor_path": "project-descriptor.json",
            "files": [
                {
                    "path": "project-descriptor.json",
                    "ownership": "user",
                    "base_hash": "sha256:" + "1" * 64,
                    "expected_hash": "sha256:" + "1" * 64,
                    "authority_hash": None,
                }
            ],
            "gate_hashes": {"gate-g14": "sha256:" + "3" * 64},
            "installed_product_version": "1.0.0",
        })

    def test_the_discriminator_recognizes_an_ownership_manifest_not_a_work_package_one(self):
        self.assertFalse(looks_like_work_package_manifest({
            "manifest_schema_version": "1.0",
            "adjudicator": {},
            "files": [],
            "gate_hashes": {},
            "installed_product_version": "1.0.0",
        }))
        self.assertTrue(looks_like_work_package_manifest({"work_package": "WP-A"}))

    def test_the_installed_ownership_manifest_is_not_read_as_a_work_package_manifest(self):
        self.write_installation_manifest()
        manifests, findings = load_manifests(self.ws.root)
        self.assertEqual(sorted(manifests), ["WP-A", "WP-B", "WP-C"])
        self.assertEqual(findings, [])

    def test_the_ownership_manifest_does_not_make_an_otherwise_closing_cluster_fail(self):
        self.write_installation_manifest()
        code, output = self.ws.run()
        self.assertEqual(code, EXIT_OK, output)
        outcome, workspace_findings = self.ws.cluster()
        self.assertEqual([str(f) for f in workspace_findings], [])
        self.assertEqual(outcome.status, "closes")

    def test_a_work_package_manifest_missing_the_schema_key_still_fails_closed(self):
        # `schema` is the required top-level key installation.json also
        # lacks; discriminating on it would silently swallow this
        # genuinely broken work-package manifest, so the discriminator
        # must not key on it alone.
        self.write_installation_manifest()
        self.ws.patch("ci/manifest/WP-C.json", lambda d: d.pop("schema"))
        _, workspace_findings = self.ws.cluster()
        self.assertTrue(
            any("WP-C.json" in str(f) and "not schema-valid" in str(f) for f in workspace_findings)
        )


if __name__ == "__main__":
    unittest.main()
