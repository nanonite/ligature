"""Reviewed cluster scope and Rust caller attribution (chainlink #218).

plan.md §8.6 steps 1-2. The tests below pin the decisions the issue names
explicitly: free functions and same-named items resolve as distinct Rust
items, reachable unowned helpers stay in scope, overlapping ownership is
accepted for shared supporting code but refused for a root, indirect/macro/cfg
gaps stay indeterminate, stale evidence fails closed, and a sibling package or
unmatched caller can never establish exclusion.
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import pipeline
import review_checkpoint
import scope_analysis
from bridge_harness import Harness, compile_bridge
from generate_promotion_receipt import (
    compute_artifact_manifest,
    record_ruling,
    ruling_log_path,
)
from scope_analysis import ScopeError, compute_scope, validate_scope_result

TARGET = "x86_64-unknown-linux-gnu"
TOOLCHAIN = "nightly-2026-05-01"
REVIEW = {"reviewer": "alice", "reviewed_at": "2026-11-20"}
TOOL_SHA = "sha256:" + "4" * 64


class FakeRunner:
    """A deterministic command runner for the trust-boundary tests."""

    def __init__(self, stdout: str = "", returncode: int = 0, stderr: str = ""):
        self.stdout = stdout
        self.returncode = returncode
        self.stderr = stderr
        self.calls: list[list[str]] = []

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        return subprocess.CompletedProcess(argv, self.returncode, self.stdout, self.stderr)


def required_assurance(**overrides) -> dict:
    assurance = {
        "required_claims": ["postcondition-holds"],
        "accepted_evidence_kinds": ["creusot-deductive-check"],
    }
    assurance.update(overrides)
    return assurance


def manifest(
    work_package: str,
    functions: list[str],
    *,
    required_guarantees: list[dict] | None = None,
    provided_guarantees: list[dict] | None = None,
    required_preconditions: list[dict] | None = None,
) -> dict:
    return {
        "schema": "work-package-manifest/1.0",
        "work_package": work_package,
        "issue": "chainlink:218",
        "depends_on": [],
        "coupling_notes": [],
        "scheduling_rule": "reverse-dependency-order",
        "functions": functions,
        "obligations": [],
        "provenance": {
            "base_commit": "a1b2c3d",
            "promotion_id": "PROM-SCOPE-001",
            "artifact_set_hash": "sha256:" + "2" * 64,
            "toolchain": TOOLCHAIN,
            "target": TARGET,
            "features": ["default"],
        },
        "gate_integrity": [
            {"runner": "scripts/gate_g14.py", "hash": "sha256:" + "3" * 64}
        ],
        "write_policy": {
            "allowed_write_set": ["crates/demo/src/"],
            "protected_write_set": ["crates/*/specs/**"],
            "on_conflict": "raise_change_request",
        },
        "definition_of_done": {
            "provided_guarantees": list(provided_guarantees or []),
            "required_preconditions_to_establish": list(required_preconditions or []),
            "required_guarantees": list(required_guarantees or []),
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
        "report": {
            "emit": f"ci/results/{work_package}.json",
            "per_obligation_assurance_record": True,
        },
    }


class Workspace:
    def __init__(self, root: Path):
        self.root = root
        self.descriptor = {
            "crates": [
                {
                    "crate_dir": "crates/demo",
                    "contracts_crate": "contracts",
                    "specs_search_root": "crates/demo/specs",
                }
            ]
        }

    def write(self, relative: str, text: str) -> Path:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def audit(self, relative: str, review: dict | None = None) -> None:
        """Append the audit entry `review_checkpoint.approve()` would write."""
        review = review or REVIEW
        audit = review_checkpoint.review_log_path(self.root)
        audit.parent.mkdir(parents=True, exist_ok=True)
        with audit.open("a") as stream:
            stream.write(
                json.dumps(
                    {
                        "target_path": str(self.root / relative),
                        "classification": "new",
                        "reviewer": review["reviewer"],
                        "reviewed_at": review["reviewed_at"],
                        "validation": "checked",
                        "logged_at": "2026-11-20T12:00:00+00:00",
                    }
                )
                + "\n"
            )

    def rule(
        self,
        relative: str,
        review: dict | None = None,
        verdict: str = "ratified",
    ) -> None:
        """Append the same hash-bound ruling `record-ruling` writes."""
        review = review or REVIEW
        manifest = compute_artifact_manifest(self.root, [relative], self.descriptor)
        log = ruling_log_path(self.root)
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a") as stream:
            stream.write(
                json.dumps(
                    {
                        "artifacts": manifest,
                        "verdict": verdict,
                        "reviewer": review["reviewer"],
                        "ruled_at": "2026-11-20",
                        "logged_at": "2026-11-20T12:00:00+00:00",
                    }
                )
                + "\n"
            )

    def approve(self, relative: str, review: dict | None = None) -> None:
        """Record the two sanctioned facts: approval audit + exact-byte ruling.

        This is an isolated synthetic fixture. Production code never fills
        either in from an artifact's own block -- the tests use the real log
        shapes, including the real `compute_artifact_manifest` hash, so a
        subsequent edit stops covering the approval.
        """
        self.audit(relative, review)
        self.rule(relative, review)

    def write_boundary(
        self,
        boundary_id: str,
        data: dict,
        *,
        approve: bool = True,
        review: dict | None = None,
    ) -> Path:
        relative = f"crates/demo/specs/_boundaries/{boundary_id}.json"
        path = self.write(relative, json.dumps(data))
        if approve:
            self.approve(relative, review)
        return path

    def crate(
        self,
        name: str = "demo",
        package: str | None = None,
        features: dict[str, list[str]] | None = None,
    ) -> None:
        package = package or name
        manifest = f'[package]\nname = "{package}"\nversion = "0.1.0"\n[lib]\nname = "{name}"\n'
        if features:
            manifest += "\n[features]\n"
            for feature, dependencies in features.items():
                rendered = ", ".join(json.dumps(dependency) for dependency in dependencies)
                manifest += f"{feature} = [{rendered}]\n"
        self.write(f"crates/{name}/Cargo.toml", manifest)

    def profile(
        self,
        scope: dict,
        cluster: str = "demo-cluster",
        verifier: str = "creusot",
        *,
        approve: bool = True,
    ) -> None:
        data = {
            "schema_version": "1.0",
            "cluster": cluster,
            "closure_kind": "deductive",
            "work_packages": ["WP-DEMO-001"],
            "conditions": {
                "single_verifier_system": True,
                "owning_verifier": verifier,
                "protocol_class_all_pairwise": True,
                "unresolved_indirect_calls_at_or_above_medium": 0,
                "generic_callees_type_universal_or_creusot_owned": True,
                "transitive_assumptions_within_policy": True,
                "scc_wellfoundedness_discharged": "not-applicable",
            },
            "scope": scope,
            "review": dict(REVIEW),
        }
        relative = f"specs/_closure/{cluster}.json"
        self.write(relative, json.dumps(data))
        if approve:
            self.approve(relative)

    def add_profile(
        self, scope: dict, cluster: str, verifier: str, *, approve: bool = True
    ) -> None:
        data = json.loads((self.root / "specs/_closure/demo-cluster.json").read_text())
        data["cluster"] = cluster
        data["conditions"]["owning_verifier"] = verifier
        data["closure_kind"] = "bounded" if verifier == "kani" else "deductive"
        data["scope"] = scope
        relative = f"specs/_closure/{cluster}.json"
        self.write(relative, json.dumps(data))
        if approve:
            self.approve(relative)

    def manifests(self, *manifests: dict) -> None:
        for item in manifests:
            self.write(f"ci/manifest/{item['work_package']}.json", json.dumps(item))

    def descriptor_file(self) -> None:
        descriptor = {
            "schema_version": "1.0",
            "project": {"name": "scope-fixture", "crate_naming_convention": "demo"},
            "mode": "greenfield",
            "crates": self.descriptor["crates"],
            "verifier_policy": {"default": "creusot", "clusters": {"demo-cluster": "creusot"}},
            "compatibility_policy": {"reliance_policy_path": "docs/reliance-policy.md"},
            "write_set": {
                "allowed_roots": ["crates/demo/src"],
                "protected_roots": ["specs/**", "ci/**"],
            },
            "gate_integrity": [],
            "review": dict(REVIEW),
        }
        self.write("project-descriptor.json", json.dumps(descriptor))


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Workspace(Path(self._tmp.name))
        # The Base fixture deliberately has a default feature edge. Cargo
        # selects both `default` and `danger`; a scope walk that only echoes
        # the manifest's literal ["default"] would make helper look gated and
        # incorrectly indeterminate.
        self.ws.crate(features={"default": ["danger"], "danger": []})
        self.ws.write(
            "crates/demo/src/lib.rs",
            "pub fn root() { helper(); }\n#[cfg(feature = \"danger\")]\nfn helper() {}\n",
        )
        self.runner_path = self.ws.write(
            "checks/fake-runner.py",
            "#!/usr/bin/env python3\n# deterministic test runner\n",
        )
        self.runner_sha = scope_analysis.sha256_file(self.runner_path)

    def tearDown(self):
        self._tmp.cleanup()

    def runner_pin(self) -> dict:
        return {"path": "checks/fake-runner.py", "sha256": self.runner_sha}

    def compute(
        self,
        compiler: Path | None = None,
        cluster: str = "demo-cluster",
        runner=None,
    ) -> dict:
        return compute_scope(
            self.ws.root,
            cluster,
            descriptor=self.ws.descriptor,
            compiler_evidence_path=compiler,
            runner=runner,
        )

    def callers(self, result: dict) -> dict[str, str]:
        return {
            record["item"]["selector"]: record["classification"]
            for record in result["callers"]
        }

    def sites(self, result: dict) -> list[dict]:
        return result["sites"]

    def build(self) -> dict:
        pinned = {
            "target": TARGET,
            "features": ["default"],
            "cfg": [],
            "toolchain": TOOLCHAIN,
        }
        return scope_analysis._effective_build(
            self.ws.root, ["crates/demo"], pinned
        )

    def source_digest(self) -> str:
        return scope_analysis._source_binding(
            self.ws.root, ["crates/demo"], self.build()
        )["digest"]

    def compiler_evidence(self, reaches: list[str], covered: list[str], **overrides) -> Path:
        build = self.build()
        source = scope_analysis._source_binding(self.ws.root, ["crates/demo"], build)
        data = {
            "schema_version": "1.0",
            "kind": "compiler-analysis",
            "tool": {"name": "rustc-callgraph", "version": "1.0", "sha256": TOOL_SHA},
            "completeness_claim": "sound-for-supported-forms",
            "supported_call_forms": ["direct", "method", "closure"],
            "unsupported_call_forms": [],
            "unresolved_sites": 0,
            "covered_items": covered,
            "reachable_items": reaches,
            "source": source,
            "build": build,
        }
        data.update(overrides)
        path = self.ws.root / "ci/results/compiler-evidence.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data))
        return path

    def compiler_analysis(self, **overrides) -> dict:
        declaration = {
            "tool": {"name": "rustc-callgraph", "version": "1.0", "sha256": TOOL_SHA},
            "command": ["checks/fake-runner.py"],
            "runner": self.runner_pin(),
            "supported_call_forms": ["direct", "method", "closure"],
            "unsupported_call_forms": [],
        }
        declaration.update(overrides)
        return declaration

    def boundary_receipt(
        self,
        boundary_id: str,
        caller: str,
        callee: str,
        *,
        source_digest: str | None = None,
        **overrides,
    ) -> dict:
        receipt = {
            "schema_version": "1.0",
            "kind": "boundary-check-receipt",
            "boundary_id": boundary_id,
            "caller": caller,
            "callee": callee,
            "source_digest": source_digest or self.source_digest(),
            "build": self.build(),
            "result": "pass",
        }
        receipt.update(overrides)
        return receipt

    def achieved_record(self, **overrides) -> dict:
        record = {
            "schema_version": "1.0",
            "claim": {"kind": "postcondition-holds", "result": "pass"},
            "evidence": {
                "kind": "creusot-deductive-check",
                "verifier": "creusot",
                "harness": "creusot",
                "scope": {"input_domain": "whole source contract"},
            },
            "trust": {"assumptions": []},
            "support": {"status": "supported"},
            "config": {"toolchain": TOOLCHAIN, "target": TARGET, "features": ["default"]},
        }
        record.update(overrides)
        return record

    def provider_manifest(
        self,
        work_package: str = "WP-INNER-001",
        obligation: str = "Inner.C001",
        assurance: dict | None = None,
        *,
        emit: str | None = None,
    ) -> dict:
        provider = manifest(work_package, ["demo::Inner::work"])
        provider["definition_of_done"]["provided_guarantees"] = [
            {
                "obligation_id": obligation,
                "required_assurance": assurance or required_assurance(),
                "harness": "creusot",
            }
        ]
        provider["report"]["emit"] = emit or f"ci/results/{work_package}.json"
        return provider

    def write_bridge_check(
        self,
        bridge_id: str,
        harness: Harness,
        record: dict,
        *,
        verifier: str = "creusot",
        exit_code: int = 0,
    ) -> Path:
        return self.ws.write(
            f"ci/results/bridge_checks/{bridge_id}.json",
            json.dumps(
                {
                    "schema_version": "1.0",
                    "bridge_id": bridge_id,
                    "verifier": verifier,
                    "harness": {
                        "name": harness.name,
                        "language": "rust",
                        "filename": harness.filename,
                        "sha256": harness.sha256,
                    },
                    "dispatch": {
                        "command": ["checks/fake-runner.py"],
                        "exit_code": exit_code,
                    },
                    "record": record,
                }
            ),
        )

    def write_assurance_report(
        self,
        work_package: str,
        emit: str,
        obligation: str,
        record: dict | None = None,
        *,
        bridge_records: list[dict] | None = None,
    ) -> Path:
        return self.ws.write(
            emit,
            json.dumps(
                {
                    "schema_version": "1.0",
                    "work_package": work_package,
                    "obligation_records": [
                        {"obligation_id": obligation, "record": record or self.achieved_record()}
                    ],
                    "bridge_records": list(bridge_records or []),
                }
            ),
        )


class FreeFunctionIdentityTest(Base):
    def test_free_function_roots_reachable_helpers_and_same_named_items(self):
        self.ws.write(
            "crates/demo/src/lib.rs",
            """
pub mod left {
    pub fn run() -> u32 { helper() }
    fn helper() -> u32 { 1 }
}
pub mod right {
    pub fn run() -> u32 { 2 }
    fn helper() -> u32 { 3 }
}
pub fn root() -> u32 { left::run() }
""",
        )
        self.ws.profile(
            {"roots": [{"selector": "demo::root", "work_package": "WP-DEMO-001"}]}
        )
        self.ws.manifests(manifest("WP-DEMO-001", ["demo::root"]))

        result = self.compute()
        callers = self.callers(result)
        self.assertEqual(callers["demo::root"], "reachable")
        self.assertEqual(callers["demo::left::run"], "reachable")
        self.assertEqual(callers["demo::left::helper"], "reachable")
        # Same-named items in another module are distinct identities and are
        # not silently pulled in by the root's `left::run()`.
        self.assertEqual(callers["demo::right::run"], "indeterminate")
        self.assertEqual(callers["demo::right::helper"], "indeterminate")
        selectors = {record["item"]["selector"] for record in result["callers"]}
        self.assertIn("demo::left::run", selectors)
        self.assertIn("demo::right::run", selectors)

    def test_ambiguous_same_named_selector_is_refused(self):
        self.ws.write(
            "crates/demo/src/lib.rs",
            """
pub mod left { pub fn run() {} }
pub mod right { pub fn run() {} }
""",
        )
        self.ws.profile(
            {"roots": [{"selector": "demo::run", "work_package": "WP-DEMO-001"}]}
        )
        self.ws.manifests(manifest("WP-DEMO-001", ["demo::left::run"]))
        with self.assertRaises(ScopeError) as raised:
            self.compute()
        self.assertIn("no concrete item", str(raised.exception))

    def test_module_selector_expands_to_concrete_identities(self):
        self.ws.write(
            "crates/demo/src/lib.rs",
            """
pub mod api { pub fn one() {} pub fn two() {} }
""",
        )
        self.ws.profile(
            {"roots": [{"selector": "demo::api::*", "work_package": "WP-DEMO-001"}]}
        )
        self.ws.manifests(manifest("WP-DEMO-001", ["demo::api::one", "demo::api::two"]))
        result = self.compute()
        resolved = {
            item["selector"] for item in result["roots"][0]["resolved"]
        }
        self.assertEqual(resolved, {"demo::api::one", "demo::api::two"})


class OwnershipTest(Base):
    def test_reachable_unowned_helper_is_in_scope(self):
        self.ws.write(
            "crates/demo/src/lib.rs",
            """
pub fn root() { shared_helper() }
fn shared_helper() {}
""",
        )
        self.ws.profile(
            {"roots": [{"selector": "demo::root", "work_package": "WP-DEMO-001"}]}
        )
        self.ws.manifests(manifest("WP-DEMO-001", ["demo::root"]))
        result = self.compute()
        self.assertEqual(self.callers(result)["demo::shared_helper"], "reachable")

    def test_overlapping_ownership_is_allowed_for_supporting_code(self):
        self.ws.write(
            "crates/demo/src/lib.rs",
            """
pub fn root() { helper() }
pub fn helper() {}
""",
        )
        self.ws.profile(
            {
                "roots": [{"selector": "demo::root", "work_package": "WP-DEMO-001"}],
                "supporting": [{"selector": "demo::helper"}],
            }
        )
        self.ws.manifests(
            manifest("WP-DEMO-001", ["demo::root", "demo::helper"]),
            manifest("WP-DEMO-002", ["demo::helper"]),
        )
        result = self.compute()
        supporting = result["supporting"][0]
        self.assertEqual(
            supporting["work_packages"], ["WP-DEMO-001", "WP-DEMO-002"]
        )

    def test_shared_supporting_code_may_live_in_a_sibling_crate(self):
        self.ws.crate("sibling")
        self.ws.descriptor["crates"].append(
            {
                "crate_dir": "crates/sibling",
                "contracts_crate": "contracts",
                "specs_search_root": "crates/sibling/specs",
            }
        )
        self.ws.write(
            "crates/demo/src/lib.rs",
            "pub fn root() { sibling::shared(); }\n",
        )
        self.ws.write(
            "crates/sibling/src/lib.rs",
            "pub fn shared() {}\n",
        )
        self.ws.profile(
            {
                "roots": [{"selector": "demo::root", "work_package": "WP-DEMO-001"}],
                "supporting": [
                    {
                        "selector": "sibling::shared",
                        "work_packages": ["WP-SIB-001"],
                    }
                ],
            }
        )
        self.ws.manifests(
            manifest("WP-DEMO-001", ["demo::root"]),
            manifest("WP-SIB-001", ["sibling::shared"]),
        )
        result = self.compute()
        self.assertEqual(self.callers(result)["sibling::shared"], "reachable")
        self.assertEqual(
            result["supporting"][0]["work_packages"], ["WP-SIB-001"]
        )
        self.assertEqual(
            result["packages"][1]["crate_dir"], "crates/sibling"
        )

    def test_conflicting_ownership_is_refused_for_a_root(self):
        self.ws.write(
            "crates/demo/src/lib.rs",
            """
pub fn root() {}
""",
        )
        self.ws.profile(
            {"roots": [{"selector": "demo::root", "work_package": "WP-DEMO-001"}]}
        )
        self.ws.manifests(
            manifest("WP-DEMO-001", ["demo::root"]),
            manifest("WP-DEMO-002", ["demo::root"]),
        )
        with self.assertRaises(ScopeError) as raised:
            self.compute()
        self.assertIn("conflicting proof owners", str(raised.exception))


class UncertainGapTest(Base):
    def test_indirect_macro_and_cfg_gaps_never_become_outside(self):
        self.ws.write(
            "crates/demo/src/lib.rs",
            """
pub fn root(cb: fn()) {
    cb();
    format!("{}", 1);
}
#[cfg(feature = "unmodeled")]
pub fn gated() {}
pub fn unrelated() {}
""",
        )
        self.ws.profile(
            {"roots": [{"selector": "demo::root", "work_package": "WP-DEMO-001"}]}
        )
        self.ws.manifests(manifest("WP-DEMO-001", ["demo::root"]))
        result = self.compute()
        callers = self.callers(result)
        self.assertEqual(callers["demo::root"], "reachable")
        self.assertEqual(callers["demo::unrelated"], "indeterminate")
        self.assertEqual(callers["demo::gated"], "indeterminate")
        self.assertNotEqual(callers["demo::unrelated"], "outside")
        self.assertTrue(any("indirect target" in reason for reason in result["uncertainty"]))
        self.assertTrue(any("macro invocation" in reason for reason in result["uncertainty"]))

    def test_cfg_enabled_root_is_resolved_and_cfg_disabled_root_is_refused(self):
        self.ws.write(
            "crates/demo/src/lib.rs",
            """
#[cfg(feature = "default")]
pub fn enabled_root() {}
#[cfg(feature = "off")]
pub fn disabled_root() {}
""",
        )
        self.ws.profile(
            {"roots": [{"selector": "demo::enabled_root", "work_package": "WP-DEMO-001"}]}
        )
        self.ws.manifests(manifest("WP-DEMO-001", ["demo::enabled_root"]))
        result = self.compute()
        self.assertEqual(self.callers(result)["demo::enabled_root"], "reachable")

        self.ws.profile(
            {"roots": [{"selector": "demo::disabled_root", "work_package": "WP-DEMO-001"}]}
        )
        self.ws.manifests(manifest("WP-DEMO-001", ["demo::disabled_root"]))
        with self.assertRaises(ScopeError) as raised:
            self.compute()
        self.assertIn("disabled under the pinned cfg", str(raised.exception))


class ExclusionEvidenceTest(Base):
    def test_sibling_package_and_unmatched_caller_do_not_establish_exclusion(self):
        self.ws.crate("sibling")
        self.ws.write(
            "crates/demo/src/lib.rs",
            "pub fn root() {}\npub fn not_reached() {}\n",
        )
        self.ws.write(
            "crates/sibling/src/lib.rs",
            "pub fn sibling_only() {}\n",
        )
        self.ws.profile(
            {"roots": [{"selector": "demo::root", "work_package": "WP-DEMO-001"}]}
        )
        self.ws.manifests(manifest("WP-DEMO-001", ["demo::root"]))
        result = self.compute()
        self.assertEqual(self.callers(result)["demo::not_reached"], "indeterminate")
        self.assertNotIn("sibling::sibling_only", self.callers(result))

    def test_compiler_coverage_establishes_outside_and_reachability(self):
        self.ws.write(
            "crates/demo/src/lib.rs",
            """
pub fn root() { reachable_helper(); }
fn reachable_helper() {}
fn not_reached() {}
""",
        )
        self.ws.profile(
            {
                "roots": [{"selector": "demo::root", "work_package": "WP-DEMO-001"}],
                "compiler_analysis": self.compiler_analysis(),
            }
        )
        self.ws.manifests(manifest("WP-DEMO-001", ["demo::root"]))
        evidence = self.compiler_evidence(
            reaches=["demo::root", "demo::reachable_helper"],
            covered=["demo::root", "demo::reachable_helper", "demo::not_reached"],
        )
        runner = FakeRunner(stdout=evidence.read_text())
        result = self.compute(compiler=evidence, runner=runner)
        callers = self.callers(result)
        self.assertEqual(callers["demo::reachable_helper"], "reachable")
        self.assertEqual(callers["demo::not_reached"], "outside")
        outside = [
            record for record in result["callers"] if record["classification"] == "outside"
        ]
        self.assertEqual(outside[0]["evidence"]["kind"], "compiler-analysis")
        self.assertTrue(result["compiler_evidence"]["verified"])
        self.assertEqual(runner.calls, [["checks/fake-runner.py"]])

    def test_compiler_reachability_is_attributed_to_compiler_evidence(self):
        """A body reached only by the compiler analysis is not a syntactic walk."""
        self.ws.write(
            "crates/demo/src/lib.rs",
            """
pub fn root(cb: fn()) { cb(); }
fn helper() {}
""",
        )
        self.ws.profile(
            {
                "roots": [{"selector": "demo::root", "work_package": "WP-DEMO-001"}],
                "compiler_analysis": self.compiler_analysis(),
            }
        )
        self.ws.manifests(manifest("WP-DEMO-001", ["demo::root"]))
        evidence = self.compiler_evidence(
            reaches=["demo::root", "demo::helper"],
            covered=["demo::root", "demo::helper"],
        )
        runner = FakeRunner(stdout=evidence.read_text())
        result = self.compute(compiler=evidence, runner=runner)
        record = next(
            record
            for record in result["callers"]
            if record["item"]["selector"] == "demo::helper"
        )
        self.assertEqual(record["classification"], "reachable")
        self.assertEqual(record["evidence"]["kind"], "compiler-analysis")
        self.assertIn("compiler-backed analysis", record["reason"])
        self.assertNotIn("reachable_from", record)

    def test_unverified_compiler_evidence_cannot_establish_outside(self):
        """An arbitrary JSON file is not execution evidence.

        The old loader accepted a self-declared tool name, soundness claim and
        coverage set, so a file claiming a hidden function was uncovered
        produced `outside` with no reviewed producer and no run. Without the
        promoted declaration the evidence stays visible but is advisory."""
        self.ws.write(
            "crates/demo/src/lib.rs",
            "pub fn root() {}\nfn hidden() {}\n",
        )
        self.ws.profile(
            {"roots": [{"selector": "demo::root", "work_package": "WP-DEMO-001"}]}
        )
        self.ws.manifests(manifest("WP-DEMO-001", ["demo::root"]))
        evidence = self.compiler_evidence(
            reaches=["demo::root"],
            covered=["demo::root", "demo::hidden"],
        )
        result = self.compute(compiler=evidence)
        self.assertEqual(self.callers(result)["demo::hidden"], "indeterminate")
        self.assertFalse(result["compiler_evidence"]["verified"])
        self.assertTrue(
            any("cannot establish exclusion" in reason for reason in result["uncertainty"])
        )

    def test_compiler_declaration_without_pinned_runner_cannot_establish_outside(self):
        self.ws.write(
            "crates/demo/src/lib.rs",
            "pub fn root() {}\nfn hidden() {}\n",
        )
        declaration = self.compiler_analysis()
        declaration.pop("runner")
        self.ws.profile(
            {
                "roots": [{"selector": "demo::root", "work_package": "WP-DEMO-001"}],
                "compiler_analysis": declaration,
            }
        )
        self.ws.manifests(manifest("WP-DEMO-001", ["demo::root"]))
        evidence = self.compiler_evidence(
            reaches=["demo::root"],
            covered=["demo::root", "demo::hidden"],
        )
        runner = FakeRunner(stdout=evidence.read_text())
        result = self.compute(compiler=evidence, runner=runner)
        self.assertEqual(self.callers(result)["demo::hidden"], "indeterminate")
        self.assertFalse(result["compiler_evidence"]["verified"])
        self.assertTrue(
            any("no pinned runner" in reason for reason in result["uncertainty"])
        )
        self.assertEqual(runner.calls, [])

    def test_declared_compiler_evidence_must_reproduce_its_payload(self):
        self.ws.write(
            "crates/demo/src/lib.rs",
            "pub fn root() {}\nfn hidden() {}\n",
        )
        self.ws.profile(
            {
                "roots": [{"selector": "demo::root", "work_package": "WP-DEMO-001"}],
                "compiler_analysis": self.compiler_analysis(),
            }
        )
        self.ws.manifests(manifest("WP-DEMO-001", ["demo::root"]))
        evidence = self.compiler_evidence(
            reaches=["demo::root"],
            covered=["demo::root", "demo::hidden"],
        )
        forged = json.loads(evidence.read_text())
        forged["covered_items"] = ["demo::root"]
        runner = FakeRunner(stdout=json.dumps(forged))
        result = self.compute(compiler=evidence, runner=runner)
        self.assertEqual(self.callers(result)["demo::hidden"], "indeterminate")
        self.assertFalse(result["compiler_evidence"]["verified"])
        self.assertTrue(
            any("did not reproduce" in reason for reason in result["uncertainty"])
        )

    def test_incomplete_compiler_evidence_cannot_establish_outside(self):
        self.ws.write(
            "crates/demo/src/lib.rs",
            "pub fn root() {}\nfn not_reached() {}\n",
        )
        self.ws.profile(
            {
                "roots": [{"selector": "demo::root", "work_package": "WP-DEMO-001"}],
                "compiler_analysis": self.compiler_analysis(
                    unsupported_call_forms=["dynamic-trait"]
                ),
            }
        )
        self.ws.manifests(manifest("WP-DEMO-001", ["demo::root"]))
        evidence = self.compiler_evidence(
            reaches=["demo::root"],
            covered=["demo::root", "demo::not_reached"],
            unsupported_call_forms=["dynamic-trait"],
            unresolved_sites=1,
        )
        runner = FakeRunner(stdout=evidence.read_text())
        result = self.compute(compiler=evidence, runner=runner)
        self.assertEqual(self.callers(result)["demo::not_reached"], "indeterminate")
        self.assertTrue(any("incomplete" in reason for reason in result["uncertainty"]))

    def test_validated_boundary_seals_callee_body_only(self):
        self.ws.write(
            "crates/demo/src/lib.rs",
            """
pub struct Outer;
pub struct Inner;
impl Outer { pub fn run(&self) { Inner::work(); } }
impl Inner { pub fn work() { self.internal(); } fn internal() {} }
pub fn unrelated() {}
""",
        )
        receipt = self.boundary_receipt(
            "outer_run__to__inner_work", "demo::Outer::run", "demo::Inner::work"
        )
        check = self.ws.write("checks/boundary.json", json.dumps(receipt) + "\n")
        check_hash = scope_analysis.sha256_file(check)
        self.ws.write(
            "crates/demo/specs/_boundaries/outer_run__to__inner_work.json",
            json.dumps(
                {
                    "schema_version": "1.0",
                    "boundary_id": "outer_run__to__inner_work",
                    "caller": {"concept": "Outer", "method": "run"},
                    "callee": {"concept": "Inner", "method": "work"},
                    "callee_guarantees": ["Inner.C001"],
                    "review": dict(REVIEW),
                }
            ),
        )
        self.ws.approve(
            "crates/demo/specs/_boundaries/outer_run__to__inner_work.json"
        )
        self.ws.profile(
            {
                "roots": [
                    {"selector": "demo::Outer::run", "work_package": "WP-DEMO-001"}
                ],
                "boundaries": [
                    {
                        "boundary_id": "outer_run__to__inner_work",
                        "caller": "demo::Outer::run",
                        "callee": "demo::Inner::work",
                        "check": {
                            "command": [
                                "checks/fake-runner.py",
                                "outer_run__to__inner_work",
                            ],
                            "runner": self.runner_pin(),
                            "path": "checks/boundary.json",
                            "sha256": check_hash,
                        },
                    }
                ],
            }
        )
        provider = self.provider_manifest()
        self.ws.manifests(
            manifest(
                "WP-DEMO-001",
                ["demo::Outer::run"],
                required_guarantees=[
                    {
                        "obligation_id": "Inner.C001",
                        "assume_during_check": True,
                        "required_assurance": required_assurance(),
                    }
                ],
            ),
            provider,
        )
        self.write_assurance_report(
            "WP-INNER-001", "ci/results/WP-INNER-001.json", "Inner.C001"
        )
        runner = FakeRunner(stdout=json.dumps(receipt) + "\n")
        result = self.compute(runner=runner)
        callers = self.callers(result)
        self.assertEqual(callers["demo::Outer::run"], "reachable")
        self.assertEqual(callers["demo::Inner::work"], "outside")
        self.assertEqual(callers["demo::Inner::internal"], "outside")
        self.assertEqual(callers["demo::unrelated"], "indeterminate")
        self.assertEqual(result["boundaries"][0]["guarantees"], ["Inner.C001"])
        self.assertEqual(result["boundaries"][0]["declared_guarantees"], ["Inner.C001"])
        self.assertEqual(
            result["boundaries"][0]["discharge"][0]["kind"], "provider-assurance"
        )
        self.assertEqual(
            result["boundaries"][0]["discharge"][0]["provider_work_package"],
            "WP-INNER-001",
        )
        self.assertEqual(
            result["boundaries"][0]["caller"]["role"],
            {"concept": "Outer", "method": "run"},
        )
        self.assertEqual(result["boundaries"][0]["check"]["exit_code"], 0)
        self.assertEqual(
            result["boundaries"][0]["check"]["source_digest"], self.source_digest()
        )
        self.assertEqual(
            runner.calls, [["checks/fake-runner.py", "outer_run__to__inner_work"]]
        )
        outside = next(
            record
            for record in result["callers"]
            if record["item"]["selector"] == "demo::Inner::work"
        )
        self.assertIn("Inner.C001", outside["reason"])
        descendant = next(
            record
            for record in result["callers"]
            if record["item"]["selector"] == "demo::Inner::internal"
        )
        self.assertEqual(descendant["evidence"]["kind"], "validated-boundary")
        self.assertTrue(
            descendant["evidence"]["identity"].startswith(
                "outer_run__to__inner_work:sha256:"
            )
        )
        self.assertIn("Inner.C001", descendant["reason"])

    def test_boundary_without_pinned_runner_cannot_establish_outside(self):
        self.ws.write(
            "crates/demo/src/lib.rs",
            """
pub struct Outer;
pub struct Inner;
impl Outer { pub fn run(&self) { Inner::work(); } }
impl Inner { pub fn work() {} }
""",
        )
        receipt = self.boundary_receipt(
            "outer_run__to__inner_work", "demo::Outer::run", "demo::Inner::work"
        )
        check = self.ws.write("checks/boundary.json", json.dumps(receipt) + "\n")
        self.ws.write(
            "crates/demo/specs/_boundaries/outer_run__to__inner_work.json",
            json.dumps(
                {
                    "schema_version": "1.0",
                    "boundary_id": "outer_run__to__inner_work",
                    "caller": {"concept": "Outer", "method": "run"},
                    "callee": {"concept": "Inner", "method": "work"},
                    "callee_guarantees": ["Inner.C001"],
                    "review": dict(REVIEW),
                }
            ),
        )
        self.ws.approve(
            "crates/demo/specs/_boundaries/outer_run__to__inner_work.json"
        )
        self.ws.profile(
            {
                "roots": [
                    {"selector": "demo::Outer::run", "work_package": "WP-DEMO-001"}
                ],
                "boundaries": [
                    {
                        "boundary_id": "outer_run__to__inner_work",
                        "caller": "demo::Outer::run",
                        "callee": "demo::Inner::work",
                        "check": {
                            "command": "checks/fake-runner.py",
                            "path": "checks/boundary.json",
                            "sha256": scope_analysis.sha256_file(check),
                        },
                    }
                ],
            }
        )
        self.ws.manifests(manifest("WP-DEMO-001", ["demo::Outer::run"]))
        runner = FakeRunner(stdout=json.dumps(receipt) + "\n")
        result = self.compute(runner=runner)
        self.assertEqual(self.callers(result)["demo::Inner::work"], "reachable")
        self.assertTrue(
            any("no hash-pinned runner" in reason for reason in result["uncertainty"])
        )
        self.assertEqual(runner.calls, [])

    def test_boundary_command_bypassing_pinned_runner_cannot_establish_outside(self):
        self.ws.write(
            "crates/demo/src/lib.rs",
            """
pub struct Outer;
pub struct Inner;
impl Outer { pub fn run(&self) { Inner::work(); } }
impl Inner { pub fn work() {} }
""",
        )
        receipt = self.boundary_receipt(
            "outer_run__to__inner_work", "demo::Outer::run", "demo::Inner::work"
        )
        check = self.ws.write("checks/boundary.json", json.dumps(receipt) + "\n")
        self.ws.write(
            "crates/demo/specs/_boundaries/outer_run__to__inner_work.json",
            json.dumps(
                {
                    "schema_version": "1.0",
                    "boundary_id": "outer_run__to__inner_work",
                    "caller": {"concept": "Outer", "method": "run"},
                    "callee": {"concept": "Inner", "method": "work"},
                    "callee_guarantees": ["Inner.C001"],
                    "review": dict(REVIEW),
                }
            ),
        )
        self.ws.approve(
            "crates/demo/specs/_boundaries/outer_run__to__inner_work.json"
        )
        self.ws.profile(
            {
                "roots": [
                    {"selector": "demo::Outer::run", "work_package": "WP-DEMO-001"}
                ],
                "boundaries": [
                    {
                        "boundary_id": "outer_run__to__inner_work",
                        "caller": "demo::Outer::run",
                        "callee": "demo::Inner::work",
                        "check": {
                            # This command would print the right receipt, but it
                            # is not the reviewed producer: command text alone
                            # cannot establish exclusion.
                            "command": ["echo", json.dumps(receipt)],
                            "runner": self.runner_pin(),
                            "path": "checks/boundary.json",
                            "sha256": scope_analysis.sha256_file(check),
                        },
                    }
                ],
            }
        )
        self.ws.manifests(manifest("WP-DEMO-001", ["demo::Outer::run"]))
        runner = FakeRunner(stdout=json.dumps(receipt) + "\n")
        result = self.compute(runner=runner)
        self.assertEqual(self.callers(result)["demo::Inner::work"], "reachable")
        self.assertTrue(
            any("does not execute the pinned runner" in reason for reason in result["uncertainty"])
        )
        self.assertEqual(runner.calls, [])

    def test_boundary_check_must_reproduce_the_declared_receipt(self):
        self.ws.write(
            "crates/demo/src/lib.rs",
            """
pub struct Outer;
pub struct Inner;
impl Outer { pub fn run(&self) { Inner::work(); } }
impl Inner { pub fn work() {} }
""",
        )
        receipt = self.boundary_receipt(
            "outer_run__to__inner_work", "demo::Outer::run", "demo::Inner::work"
        )
        check = self.ws.write("checks/boundary.json", json.dumps(receipt) + "\n")
        self.ws.write(
            "crates/demo/specs/_boundaries/outer_run__to__inner_work.json",
            json.dumps(
                {
                    "schema_version": "1.0",
                    "boundary_id": "outer_run__to__inner_work",
                    "caller": {"concept": "Outer", "method": "run"},
                    "callee": {"concept": "Inner", "method": "work"},
                    "callee_guarantees": ["Inner.C001"],
                    "review": dict(REVIEW),
                }
            ),
        )
        self.ws.approve(
            "crates/demo/specs/_boundaries/outer_run__to__inner_work.json"
        )
        self.ws.profile(
            {
                "roots": [
                    {"selector": "demo::Outer::run", "work_package": "WP-DEMO-001"}
                ],
                "boundaries": [
                    {
                        "boundary_id": "outer_run__to__inner_work",
                        "caller": "demo::Outer::run",
                        "callee": "demo::Inner::work",
                        "check": {
                            "command": "checks/fake-runner.py",
                            "runner": self.runner_pin(),
                            "path": "checks/boundary.json",
                            "sha256": scope_analysis.sha256_file(check),
                        },
                    }
                ],
            }
        )
        self.ws.manifests(manifest("WP-DEMO-001", ["demo::Outer::run"]))
        forged = dict(receipt)
        forged["result"] = "pass"
        forged["source_digest"] = "sha256:" + "f" * 64
        runner = FakeRunner(stdout=json.dumps(forged))
        result = self.compute(runner=runner)
        callers = self.callers(result)
        # The body is walked normally because the boundary did not reproduce;
        # it is reachable, never `outside`, and the reason is visible.
        self.assertEqual(callers["demo::Inner::work"], "reachable")
        self.assertNotEqual(callers["demo::Inner::work"], "outside")
        self.assertTrue(
            any("does not reproduce" in reason for reason in result["uncertainty"])
        )

    def test_boundary_check_with_stale_source_digest_cannot_establish_outside(self):
        self.ws.write(
            "crates/demo/src/lib.rs",
            """
pub struct Outer;
pub struct Inner;
impl Outer { pub fn run(&self) { Inner::work(); } }
impl Inner { pub fn work() {} }
""",
        )
        receipt = self.boundary_receipt(
            "outer_run__to__inner_work",
            "demo::Outer::run",
            "demo::Inner::work",
            source_digest="sha256:" + "e" * 64,
        )
        check = self.ws.write("checks/boundary.json", json.dumps(receipt) + "\n")
        self.ws.write(
            "crates/demo/specs/_boundaries/outer_run__to__inner_work.json",
            json.dumps(
                {
                    "schema_version": "1.0",
                    "boundary_id": "outer_run__to__inner_work",
                    "caller": {"concept": "Outer", "method": "run"},
                    "callee": {"concept": "Inner", "method": "work"},
                    "callee_guarantees": [],
                    "review": dict(REVIEW),
                }
            ),
        )
        self.ws.approve(
            "crates/demo/specs/_boundaries/outer_run__to__inner_work.json"
        )
        self.ws.profile(
            {
                "roots": [
                    {"selector": "demo::Outer::run", "work_package": "WP-DEMO-001"}
                ],
                "boundaries": [
                    {
                        "boundary_id": "outer_run__to__inner_work",
                        "caller": "demo::Outer::run",
                        "callee": "demo::Inner::work",
                        "check": {
                            "command": "checks/fake-runner.py",
                            "runner": self.runner_pin(),
                            "path": "checks/boundary.json",
                            "sha256": scope_analysis.sha256_file(check),
                        },
                    }
                ],
            }
        )
        self.ws.manifests(manifest("WP-DEMO-001", ["demo::Outer::run"]))
        runner = FakeRunner(stdout=json.dumps(receipt) + "\n")
        result = self.compute(runner=runner)
        self.assertEqual(self.callers(result)["demo::Inner::work"], "reachable")
        self.assertTrue(
            any("not current" in reason for reason in result["uncertainty"])
        )

    def test_boundary_check_failure_cannot_establish_outside(self):
        self.ws.write(
            "crates/demo/src/lib.rs",
            """
pub struct Outer;
pub struct Inner;
impl Outer { pub fn run(&self) { Inner::work(); } }
impl Inner { pub fn work() {} }
""",
        )
        receipt = self.boundary_receipt(
            "outer_run__to__inner_work", "demo::Outer::run", "demo::Inner::work"
        )
        check = self.ws.write("checks/boundary.json", json.dumps(receipt) + "\n")
        self.ws.write(
            "crates/demo/specs/_boundaries/outer_run__to__inner_work.json",
            json.dumps(
                {
                    "schema_version": "1.0",
                    "boundary_id": "outer_run__to__inner_work",
                    "caller": {"concept": "Outer", "method": "run"},
                    "callee": {"concept": "Inner", "method": "work"},
                    "callee_guarantees": [],
                    "review": dict(REVIEW),
                }
            ),
        )
        self.ws.approve(
            "crates/demo/specs/_boundaries/outer_run__to__inner_work.json"
        )
        self.ws.profile(
            {
                "roots": [
                    {"selector": "demo::Outer::run", "work_package": "WP-DEMO-001"}
                ],
                "boundaries": [
                    {
                        "boundary_id": "outer_run__to__inner_work",
                        "caller": "demo::Outer::run",
                        "callee": "demo::Inner::work",
                        "check": {
                            "command": "checks/fake-runner.py",
                            "runner": self.runner_pin(),
                            "path": "checks/boundary.json",
                            "sha256": scope_analysis.sha256_file(check),
                        },
                    }
                ],
            }
        )
        self.ws.manifests(manifest("WP-DEMO-001", ["demo::Outer::run"]))
        runner = FakeRunner(stdout="", returncode=1, stderr="check failed")
        result = self.compute(runner=runner)
        self.assertEqual(self.callers(result)["demo::Inner::work"], "reachable")
        self.assertTrue(
            any("exited 1" in reason for reason in result["uncertainty"])
        )

    def test_macro_uncertainty_withholds_a_boundary_exclusion(self):
        self.ws.write(
            "crates/demo/src/lib.rs",
            """
pub struct Outer;
pub struct Inner;
impl Outer { pub fn run(&self) { format!("{}", 1); Inner::work(); } }
impl Inner { pub fn work() {} }
""",
        )
        receipt = self.boundary_receipt(
            "outer_run__to__inner_work", "demo::Outer::run", "demo::Inner::work"
        )
        check = self.ws.write("checks/boundary.json", json.dumps(receipt) + "\n")
        self.ws.write(
            "crates/demo/specs/_boundaries/outer_run__to__inner_work.json",
            json.dumps(
                {
                    "schema_version": "1.0",
                    "boundary_id": "outer_run__to__inner_work",
                    "caller": {"concept": "Outer", "method": "run"},
                    "callee": {"concept": "Inner", "method": "work"},
                    "callee_guarantees": ["Inner.C001"],
                    "review": dict(REVIEW),
                }
            ),
        )
        self.ws.approve(
            "crates/demo/specs/_boundaries/outer_run__to__inner_work.json"
        )
        self.ws.profile(
            {
                "roots": [
                    {"selector": "demo::Outer::run", "work_package": "WP-DEMO-001"}
                ],
                "boundaries": [
                    {
                        "boundary_id": "outer_run__to__inner_work",
                        "caller": "demo::Outer::run",
                        "callee": "demo::Inner::work",
                        "check": {
                            "command": "checks/fake-runner.py",
                            "runner": self.runner_pin(),
                            "path": "checks/boundary.json",
                            "sha256": scope_analysis.sha256_file(check),
                        },
                    }
                ],
            }
        )
        provider = self.provider_manifest()
        self.ws.manifests(
            manifest(
                "WP-DEMO-001",
                ["demo::Outer::run"],
                required_guarantees=[
                    {
                        "obligation_id": "Inner.C001",
                        "assume_during_check": True,
                        "required_assurance": required_assurance(),
                    }
                ],
            ),
            provider,
        )
        self.write_assurance_report(
            "WP-INNER-001", "ci/results/WP-INNER-001.json", "Inner.C001"
        )
        runner = FakeRunner(stdout=json.dumps(receipt) + "\n")
        result = self.compute(runner=runner)
        self.assertEqual(self.callers(result)["demo::Inner::work"], "indeterminate")
        self.assertTrue(
            any("boundary exclusion withheld" in reason for reason in result["uncertainty"])
        )

    def test_boundary_with_stale_check_digest_is_refused(self):
        self.ws.write(
            "crates/demo/src/lib.rs",
            """
pub struct Outer;
pub struct Inner;
impl Outer { pub fn run(&self) { Inner::work(); } }
impl Inner { pub fn work() {} }
""",
        )
        check = self.ws.write("checks/boundary.txt", "ok\n")
        self.ws.write(
            "crates/demo/specs/_boundaries/outer_run__to__inner_work.json",
            json.dumps(
                {
                    "schema_version": "1.0",
                    "boundary_id": "outer_run__to__inner_work",
                    "caller": {"concept": "Outer", "method": "run"},
                    "callee": {"concept": "Inner", "method": "work"},
                    "callee_guarantees": ["Inner.C001"],
                    "review": dict(REVIEW),
                }
            ),
        )
        self.ws.approve(
            "crates/demo/specs/_boundaries/outer_run__to__inner_work.json"
        )
        self.ws.profile(
            {
                "roots": [
                    {"selector": "demo::Outer::run", "work_package": "WP-DEMO-001"}
                ],
                "boundaries": [
                    {
                        "boundary_id": "outer_run__to__inner_work",
                        "caller": "demo::Outer::run",
                        "callee": "demo::Inner::work",
                        "check": {
                            "command": "checks/fake-runner.py",
                            "runner": self.runner_pin(),
                            "path": "checks/boundary.txt",
                            "sha256": "sha256:" + "0" * 64,
                        },
                    }
                ],
            }
        )
        self.ws.manifests(manifest("WP-DEMO-001", ["demo::Outer::run"]))
        with self.assertRaises(ScopeError) as raised:
            self.compute()
        self.assertIn("has hash", str(raised.exception))
        self.assertNotEqual(check, None)


class BoundaryGuaranteeDischargeTest(Base):
    """A passing boundary receipt is not a discharged required guarantee.

    plan.md §8.6: the walk stops at a validated boundary only when that
    boundary discharges the caller's own required guarantee. The reviewed
    contract's ``callee_guarantees`` is a claim; it has to match a requirement
    in the caller work package's manifest, and that requirement's assurance has
    to be established by current provider/bridge evidence. An unrelated or
    missing guarantee, an unprovided obligation, an unsatisfied assurance
    record or a lone self-attested check receipt must leave the callee body
    reachable, never outside with a false discharge claim.
    """

    def setup_boundary(
        self,
        *,
        declared: tuple[str, ...] = ("Inner.C001",),
        required: list[dict] | None = None,
        preconditions: list[dict] | None = None,
        provider: bool = True,
        provider_record: dict | None | object = "default",
        source: str | None = None,
    ):
        self.ws.write(
            "crates/demo/src/lib.rs",
            source
            or """
pub struct Outer;
pub struct Inner;
impl Outer { pub fn run(&self) { Inner::work(); } }
impl Inner { pub fn work() { self.internal(); } fn internal() {} }
""",
        )
        receipt = self.boundary_receipt(
            "outer_run__to__inner_work", "demo::Outer::run", "demo::Inner::work"
        )
        check = self.ws.write("checks/boundary.json", json.dumps(receipt) + "\n")
        self.ws.write_boundary(
            "outer_run__to__inner_work",
            {
                "schema_version": "1.0",
                "boundary_id": "outer_run__to__inner_work",
                "caller": {"concept": "Outer", "method": "run"},
                "callee": {"concept": "Inner", "method": "work"},
                "callee_guarantees": list(declared),
                "review": dict(REVIEW),
            },
        )
        self.ws.profile(
            {
                "roots": [
                    {"selector": "demo::Outer::run", "work_package": "WP-DEMO-001"}
                ],
                "boundaries": [
                    {
                        "boundary_id": "outer_run__to__inner_work",
                        "caller": "demo::Outer::run",
                        "callee": "demo::Inner::work",
                        "check": {
                            "command": [
                                "checks/fake-runner.py",
                                "outer_run__to__inner_work",
                            ],
                            "runner": self.runner_pin(),
                            "path": "checks/boundary.json",
                            "sha256": scope_analysis.sha256_file(check),
                        },
                    }
                ],
            }
        )
        caller = manifest(
            "WP-DEMO-001",
            ["demo::Outer::run"],
            required_guarantees=required or [],
            required_preconditions=preconditions or [],
        )
        manifests = [caller]
        if provider:
            manifests.append(self.provider_manifest())
        self.ws.manifests(*manifests)
        if provider and provider_record is not None:
            record = None if provider_record == "default" else provider_record
            self.write_assurance_report(
                "WP-INNER-001", "ci/results/WP-INNER-001.json", "Inner.C001", record
            )
        return receipt, FakeRunner(stdout=json.dumps(receipt) + "\n")

    def requirement(self, obligation: str = "Inner.C001", **assurance) -> dict:
        return {
            "obligation_id": obligation,
            "assume_during_check": True,
            "required_assurance": required_assurance(**assurance),
        }

    def bridge_requirement(self) -> dict:
        return {
            "bridge_id": "BR-DEMO-001",
            "required_assurance": required_assurance(
                required_claims=["callee-precondition-established"]
            ),
            "callsite_requirement": "all-discovered-resolved",
        }

    def sanctioned_bridge(self) -> tuple[str, dict, Harness, dict]:
        receipt, runner = self.setup_boundary(
            declared=("Inner.C001",),
            required=[],
            preconditions=[self.bridge_requirement()],
            provider=False,
        )
        bridge = {
            "schema_version": "1.0",
            "bridge_id": "BR-DEMO-001",
            "boundary_id": "outer_run__to__inner_work",
            "callee_requirement": "Inner.C001",
            "available_contract_facts": [],
            "target_expression": "Inner.C001()",
            "protocol_class": "pairwise",
            "bridge_logic": {
                "bindings": {"caller_self": "Outer"},
                "premises": ["caller_self.ready()"],
                "conclusion": {"obligation_id": "Inner.C001"},
            },
            "review": dict(REVIEW),
        }
        relative = "crates/demo/specs/_bridges/BR-DEMO-001.json"
        self.ws.write(relative, json.dumps(bridge))
        self.ws.approve(relative)
        harness = compile_bridge(bridge, "creusot")
        record = self.achieved_record(
            claim={"kind": "callee-precondition-established", "result": "pass"}
        )
        record["evidence"]["harness"] = harness.name
        record["evidence"]["scope"] = {"harness_hash": harness.sha256}
        self.write_bridge_check("BR-DEMO-001", harness, record)
        self.assertIsNotNone(receipt)
        self.bridge_runner = runner
        return relative, bridge, harness, record

    def test_wrong_guarantee_cannot_seal_and_is_never_claimed_discharged(self):
        receipt, runner = self.setup_boundary(
            declared=("Inner.C999",), required=[self.requirement("Inner.C001")]
        )
        result = self.compute(runner=runner)
        self.assertEqual(self.callers(result)["demo::Inner::work"], "reachable")
        self.assertNotEqual(self.callers(result)["demo::Inner::work"], "outside")
        self.assertEqual(result["boundaries"], [])
        uncertainty = "\n".join(result["uncertainty"])
        self.assertIn("Inner.C999", uncertainty)
        self.assertIn("Inner.C001", uncertainty)
        self.assertNotIn("discharges Inner.C999", uncertainty)
        self.assertIsNotNone(receipt)

    def test_missing_guarantee_cannot_seal(self):
        _, runner = self.setup_boundary(
            declared=(), required=[self.requirement("Inner.C001")]
        )
        result = self.compute(runner=runner)
        self.assertEqual(self.callers(result)["demo::Inner::work"], "reachable")
        self.assertNotEqual(self.callers(result)["demo::Inner::work"], "outside")
        self.assertEqual(result["boundaries"], [])
        self.assertTrue(
            any("no guarantees" in reason for reason in result["uncertainty"])
        )

    def test_unmet_provider_assurance_cannot_seal(self):
        unsatisfied = self.achieved_record()
        unsatisfied["evidence"]["kind"] = "kani-bounded-model-check"
        _, runner = self.setup_boundary(
            required=[self.requirement("Inner.C001")], provider_record=unsatisfied
        )
        result = self.compute(runner=runner)
        self.assertEqual(self.callers(result)["demo::Inner::work"], "reachable")
        self.assertEqual(result["boundaries"], [])
        self.assertTrue(
            any("does not satisfy" in reason for reason in result["uncertainty"])
        )

    def test_missing_provider_assurance_cannot_seal(self):
        _, runner = self.setup_boundary(
            required=[self.requirement("Inner.C001")], provider_record=None
        )
        result = self.compute(runner=runner)
        self.assertEqual(self.callers(result)["demo::Inner::work"], "reachable")
        self.assertEqual(result["boundaries"], [])
        self.assertTrue(
            any("recorded no achieved assurance" in reason for reason in result["uncertainty"])
        )

    def test_correct_guarantee_with_provider_assurance_seals(self):
        _, runner = self.setup_boundary(required=[self.requirement("Inner.C001")])
        result = self.compute(runner=runner)
        self.assertEqual(self.callers(result)["demo::Inner::work"], "outside")
        self.assertEqual(result["boundaries"][0]["guarantees"], ["Inner.C001"])
        discharge = result["boundaries"][0]["discharge"]
        self.assertEqual(len(discharge), 1)
        self.assertEqual(discharge[0]["kind"], "provider-assurance")
        self.assertEqual(discharge[0]["obligation_id"], "Inner.C001")

    def test_a_second_caller_path_keeps_the_callee_reachable(self):
        source = """
pub struct Outer;
pub struct Other;
pub struct Inner;
impl Outer { pub fn run(&self) { Inner::work(); } }
impl Other { pub fn run(&self) { Inner::work(); } }
impl Inner { pub fn work() {} }
"""
        _, runner = self.setup_boundary(
            required=[self.requirement("Inner.C001")], source=source
        )
        # Add the second root and ownership; the boundary names only Outer's
        # call edge, so Other's independently observed path keeps Inner in the
        # closure even though the boundary itself is valid.
        profile = json.loads(
            (self.ws.root / "specs/_closure/demo-cluster.json").read_text()
        )
        profile["scope"]["roots"].append(
            {"selector": "demo::Other::run", "work_package": "WP-DEMO-001"}
        )
        self.ws.write("specs/_closure/demo-cluster.json", json.dumps(profile))
        self.ws.approve("specs/_closure/demo-cluster.json")
        self.ws.manifests(
            manifest(
                "WP-DEMO-001",
                ["demo::Outer::run", "demo::Other::run"],
                required_guarantees=[self.requirement("Inner.C001")],
            ),
            self.provider_manifest(),
        )
        self.write_assurance_report(
            "WP-INNER-001", "ci/results/WP-INNER-001.json", "Inner.C001"
        )
        result = self.compute(runner=runner)
        self.assertEqual(self.callers(result)["demo::Other::run"], "reachable")
        self.assertEqual(self.callers(result)["demo::Inner::work"], "reachable")
        self.assertEqual(result["boundaries"][0]["guarantees"], ["Inner.C001"])

    def test_bridge_check_can_discharge_a_required_precondition(self):
        receipt, runner = self.setup_boundary(
            declared=("Inner.C001",),
            required=[],
            preconditions=[
                {
                    "bridge_id": "BR-DEMO-001",
                    "required_assurance": required_assurance(
                        required_claims=["callee-precondition-established"]
                    ),
                    "callsite_requirement": "all-discovered-resolved",
                }
            ],
            provider=False,
        )
        bridge_relative = "crates/demo/specs/_bridges/BR-DEMO-001.json"
        bridge = {
            "schema_version": "1.0",
            "bridge_id": "BR-DEMO-001",
            "boundary_id": "outer_run__to__inner_work",
            "callee_requirement": "Inner.C001",
            "available_contract_facts": [],
            "target_expression": "Inner.C001()",
            "protocol_class": "pairwise",
            "bridge_logic": {
                "bindings": {"caller_self": "Outer"},
                "premises": ["caller_self.ready()"],
                "conclusion": {"obligation_id": "Inner.C001"},
            },
            "review": dict(REVIEW),
        }
        self.ws.write(bridge_relative, json.dumps(bridge))
        self.ws.approve(bridge_relative)
        harness = compile_bridge(bridge, "creusot")
        record = self.achieved_record(
            claim={"kind": "callee-precondition-established", "result": "pass"}
        )
        record["evidence"]["harness"] = harness.name
        record["evidence"]["scope"] = {"harness_hash": harness.sha256}
        self.write_bridge_check("BR-DEMO-001", harness, record)
        result = self.compute(runner=runner)
        self.assertEqual(self.callers(result)["demo::Inner::work"], "outside")
        discharge = result["boundaries"][0]["discharge"]
        self.assertEqual(discharge[0]["kind"], "bridge-check")
        self.assertEqual(discharge[0]["bridge_id"], "BR-DEMO-001")
        self.assertEqual(discharge[0]["obligation_id"], "Inner.C001")
        self.assertIsNotNone(receipt)

    def test_unsanctioned_bridge_evidence_cannot_seal(self):
        _, runner = self.setup_boundary(
            declared=("Inner.C001",),
            required=[],
            preconditions=[
                {
                    "bridge_id": "BR-DEMO-001",
                    "required_assurance": required_assurance(
                        required_claims=["callee-precondition-established"]
                    ),
                    "callsite_requirement": "all-discovered-resolved",
                }
            ],
            provider=False,
        )
        bridge = {
            "schema_version": "1.0",
            "bridge_id": "BR-DEMO-001",
            "boundary_id": "outer_run__to__inner_work",
            "callee_requirement": "Inner.C001",
            "available_contract_facts": [],
            "target_expression": "Inner.C001()",
            "protocol_class": "pairwise",
            "bridge_logic": {
                "bindings": {"caller_self": "Outer"},
                "premises": ["caller_self.ready()"],
                "conclusion": {"obligation_id": "Inner.C001"},
            },
            "review": dict(REVIEW),
        }
        self.ws.write("crates/demo/specs/_bridges/BR-DEMO-001.json", json.dumps(bridge))
        # No audit entry or ruling for the bridge: a hand-authored review block
        # is not provenance.
        harness = compile_bridge(bridge, "creusot")
        record = self.achieved_record(
            claim={"kind": "callee-precondition-established", "result": "pass"}
        )
        record["evidence"]["harness"] = harness.name
        record["evidence"]["scope"] = {"harness_hash": harness.sha256}
        self.write_bridge_check("BR-DEMO-001", harness, record)
        result = self.compute(runner=runner)
        self.assertEqual(self.callers(result)["demo::Inner::work"], "reachable")
        self.assertEqual(result["boundaries"], [])
        self.assertTrue(
            any("not a sanctioned" in reason for reason in result["uncertainty"])
        )

    def test_bridge_check_for_a_different_harness_cannot_seal(self):
        relative, bridge, harness, record = self.sanctioned_bridge()
        other = Harness(
            bridge_id=harness.bridge_id,
            verifier=harness.verifier,
            language=harness.language,
            name=harness.name,
            source=harness.source + "// a different harness\n",
            filename=harness.filename,
        )
        self.write_bridge_check("BR-DEMO-001", other, record)
        result = self.compute(runner=self.bridge_runner)
        self.assertEqual(self.callers(result)["demo::Inner::work"], "reachable")
        self.assertEqual(result["boundaries"], [])
        self.assertTrue(
            any("different harness" in reason for reason in result["uncertainty"])
        )
        self.assertEqual(relative, "crates/demo/specs/_bridges/BR-DEMO-001.json")
        self.assertNotEqual(bridge["bridge_id"], "")

    def test_bridge_dispatch_failure_cannot_seal(self):
        _, _, harness, record = self.sanctioned_bridge()
        self.write_bridge_check("BR-DEMO-001", harness, record, exit_code=1)
        result = self.compute(runner=self.bridge_runner)
        self.assertEqual(self.callers(result)["demo::Inner::work"], "reachable")
        self.assertEqual(result["boundaries"], [])
        self.assertTrue(
            any("exited 1" in reason for reason in result["uncertainty"])
        )

    def test_bridge_record_bound_to_another_harness_cannot_seal(self):
        _, _, harness, record = self.sanctioned_bridge()
        record["evidence"]["scope"] = {"harness_hash": "sha256:" + "9" * 64}
        self.write_bridge_check("BR-DEMO-001", harness, record)
        result = self.compute(runner=self.bridge_runner)
        self.assertEqual(self.callers(result)["demo::Inner::work"], "reachable")
        self.assertEqual(result["boundaries"], [])
        self.assertTrue(
            any("binds harness_hash" in reason for reason in result["uncertainty"])
        )

    def test_changed_bridge_declaration_makes_a_stored_result_stale(self):
        relative, bridge, _, _ = self.sanctioned_bridge()
        result = self.compute(runner=self.bridge_runner)
        self.assertEqual(self.callers(result)["demo::Inner::work"], "outside")
        path = scope_analysis.write_scope_result(self.ws.root, "demo-cluster", result)
        changed = dict(bridge)
        changed["target_expression"] = "Inner.C001();"
        self.ws.write(relative, json.dumps(changed))
        self.ws.approve(relative)
        findings = scope_analysis.validate_scope_result(
            self.ws.root,
            "demo-cluster",
            path,
            descriptor=self.ws.descriptor,
            runner=self.bridge_runner,
        )
        messages = "\n".join(str(finding) for finding in findings)
        self.assertIn("guarantee declaration", messages)
        self.assertIn("changed after the result", messages)

    def test_changed_provider_evidence_makes_a_stored_result_stale(self):
        _, runner = self.setup_boundary(required=[self.requirement("Inner.C001")])
        result = self.compute(runner=runner)
        path = scope_analysis.write_scope_result(
            self.ws.root, "demo-cluster", result
        )
        changed = self.achieved_record()
        changed["config"]["features"] = ["default", "changed"]
        self.write_assurance_report(
            "WP-INNER-001", "ci/results/WP-INNER-001.json", "Inner.C001", changed
        )
        findings = scope_analysis.validate_scope_result(
            self.ws.root,
            "demo-cluster",
            path,
            descriptor=self.ws.descriptor,
            runner=runner,
        )
        messages = "\n".join(str(finding) for finding in findings)
        self.assertIn("guarantee evidence", messages)
        self.assertIn("changed after the result", messages)


class ScopeApprovalTrustTest(Base):
    """A schema-valid review block is not human approval.

    `validate_closure` proves a closure profile is schema-valid and named
    correctly; it cannot tell a block written by `approve` from one typed into
    the file. The scope declaration inside that profile names roots, shared
    supporting code, boundary checks and compiler producers the walk executes,
    so it is trusted only after the same two facts Stage 4.5 requires: a
    matching approval-audit entry and a `ratified` human ruling over the exact
    current bytes. A later edit must not reuse the old ruling.
    """

    def compiler_scope(self) -> None:
        self.ws.write(
            "crates/demo/src/lib.rs",
            "pub fn root() {}\nfn hidden() {}\n",
        )
        self.ws.profile(
            {
                "roots": [{"selector": "demo::root", "work_package": "WP-DEMO-001"}],
                "compiler_analysis": self.compiler_analysis(),
            },
            approve=False,
        )
        self.ws.manifests(manifest("WP-DEMO-001", ["demo::root"]))

    def compiler_run(self):
        evidence = self.compiler_evidence(
            reaches=["demo::root"],
            covered=["demo::root", "demo::hidden"],
        )
        return evidence, FakeRunner(stdout=evidence.read_text())

    def test_hand_authored_review_block_is_not_sanctioned_and_producer_never_runs(self):
        self.compiler_scope()
        evidence, runner = self.compiler_run()
        with self.assertRaises(ScopeError) as raised:
            self.compute(compiler=evidence, runner=runner)
        message = str(raised.exception)
        self.assertIn("is not sanctioned", message)
        self.assertIn("no approval audit log", message)
        self.assertEqual(runner.calls, [])

    def test_a_ruling_alone_does_not_replace_the_approval_audit_entry(self):
        self.compiler_scope()
        self.ws.rule("specs/_closure/demo-cluster.json")
        evidence, runner = self.compiler_run()
        with self.assertRaises(ScopeError) as raised:
            self.compute(compiler=evidence, runner=runner)
        self.assertIn("no approval audit log", str(raised.exception))
        self.assertEqual(runner.calls, [])

    def test_an_audit_entry_alone_does_not_replace_the_human_ruling(self):
        self.compiler_scope()
        self.ws.audit("specs/_closure/demo-cluster.json")
        evidence, runner = self.compiler_run()
        with self.assertRaises(ScopeError) as raised:
            self.compute(compiler=evidence, runner=runner)
        self.assertIn("no human ruling log", str(raised.exception))
        self.assertEqual(runner.calls, [])

    def test_a_mismatched_review_entry_is_not_approval(self):
        self.compiler_scope()
        self.ws.audit(
            "specs/_closure/demo-cluster.json",
            review={"reviewer": "bob", "reviewed_at": REVIEW["reviewed_at"]},
        )
        self.ws.rule("specs/_closure/demo-cluster.json")
        evidence, runner = self.compiler_run()
        with self.assertRaises(ScopeError) as raised:
            self.compute(compiler=evidence, runner=runner)
        self.assertIn("no matching approval entry", str(raised.exception))
        self.assertEqual(runner.calls, [])

    def test_editing_the_declaration_after_approval_cannot_reuse_the_ruling(self):
        self.compiler_scope()
        self.ws.approve("specs/_closure/demo-cluster.json")
        # Same review block, changed declaration: the audit entry still exists,
        # so only the exact-byte ruling can catch the edit.
        self.ws.profile(
            {
                "roots": [
                    {"selector": "demo::root", "work_package": "WP-DEMO-001"},
                    {"selector": "demo::hidden", "work_package": "WP-DEMO-001"},
                ],
                "compiler_analysis": self.compiler_analysis(),
            },
            approve=False,
        )
        evidence, runner = self.compiler_run()
        with self.assertRaises(ScopeError) as raised:
            self.compute(compiler=evidence, runner=runner)
        self.assertIn("different version", str(raised.exception))
        self.assertEqual(runner.calls, [])

    def test_rejected_ruling_blocks_the_scope_declaration(self):
        self.compiler_scope()
        self.ws.audit("specs/_closure/demo-cluster.json")
        self.ws.rule("specs/_closure/demo-cluster.json", verdict="rejected")
        evidence, runner = self.compiler_run()
        with self.assertRaises(ScopeError) as raised:
            self.compute(compiler=evidence, runner=runner)
        self.assertIn("REJECTED", str(raised.exception))
        self.assertEqual(runner.calls, [])

    def boundary_scope(self, *, approve_boundary: bool) -> tuple[dict, FakeRunner]:
        self.ws.write(
            "crates/demo/src/lib.rs",
            """
pub struct Outer;
pub struct Inner;
impl Outer { pub fn run(&self) { Inner::work(); } }
impl Inner { pub fn work() { self.internal(); } fn internal() {} }
""",
        )
        receipt = self.boundary_receipt(
            "outer_run__to__inner_work", "demo::Outer::run", "demo::Inner::work"
        )
        check = self.ws.write("checks/boundary.json", json.dumps(receipt) + "\n")
        self.ws.write_boundary(
            "outer_run__to__inner_work",
            {
                "schema_version": "1.0",
                "boundary_id": "outer_run__to__inner_work",
                "caller": {"concept": "Outer", "method": "run"},
                "callee": {"concept": "Inner", "method": "work"},
                "callee_guarantees": ["Inner.C001"],
                "review": dict(REVIEW),
            },
            approve=approve_boundary,
        )
        self.ws.profile(
            {
                "roots": [
                    {"selector": "demo::Outer::run", "work_package": "WP-DEMO-001"}
                ],
                "boundaries": [
                    {
                        "boundary_id": "outer_run__to__inner_work",
                        "caller": "demo::Outer::run",
                        "callee": "demo::Inner::work",
                        "check": {
                            "command": [
                                "checks/fake-runner.py",
                                "outer_run__to__inner_work",
                            ],
                            "runner": self.runner_pin(),
                            "path": "checks/boundary.json",
                            "sha256": scope_analysis.sha256_file(check),
                        },
                    }
                ],
            }
        )
        self.ws.manifests(manifest("WP-DEMO-001", ["demo::Outer::run"]))
        return receipt, FakeRunner(stdout=json.dumps(receipt) + "\n")

    def test_unreviewed_boundary_contract_is_not_executed_and_cannot_establish_outside(self):
        receipt, runner = self.boundary_scope(approve_boundary=False)
        result = self.compute(runner=runner)
        self.assertEqual(self.callers(result)["demo::Inner::work"], "reachable")
        self.assertNotEqual(self.callers(result)["demo::Inner::work"], "outside")
        self.assertTrue(
            any("not a sanctioned" in reason for reason in result["uncertainty"])
        )
        self.assertEqual(runner.calls, [])
        self.assertIsNotNone(receipt)

    def test_a_boundary_contract_edited_after_approval_is_not_executed(self):
        receipt, runner = self.boundary_scope(approve_boundary=True)
        # Same review block, changed contract body: only the exact-byte ruling
        # can notice that this is no longer the boundary a human approved.
        self.ws.write(
            "crates/demo/specs/_boundaries/outer_run__to__inner_work.json",
            json.dumps(
                {
                    "schema_version": "1.0",
                    "boundary_id": "outer_run__to__inner_work",
                    "caller": {"concept": "Outer", "method": "run"},
                    "callee": {"concept": "Inner", "method": "work"},
                    "callee_guarantees": ["Inner.C999"],
                    "review": dict(REVIEW),
                }
            ),
        )
        result = self.compute(runner=runner)
        self.assertNotEqual(self.callers(result)["demo::Inner::work"], "outside")
        self.assertTrue(
            any("different version" in reason for reason in result["uncertainty"])
        )
        self.assertEqual(runner.calls, [])
        self.assertIsNotNone(receipt)

    def test_sanctioned_scope_and_boundary_can_establish_outside(self):
        """Positive control through the real ruling writer.

        The fixture's audit entry has the shape `approve` writes; the actual
        `record_ruling` function writes the ruling. If the reader and writers
        ever drift to different log paths or hash rules, this fails.
        """
        self.ws.descriptor_file()
        self.ws.write(
            "crates/demo/src/lib.rs",
            """
pub struct Outer;
pub struct Inner;
impl Outer { pub fn run(&self) { Inner::work(); } }
impl Inner { pub fn work() { self.internal(); } fn internal() {} }
""",
        )
        receipt = self.boundary_receipt(
            "outer_run__to__inner_work", "demo::Outer::run", "demo::Inner::work"
        )
        check = self.ws.write("checks/boundary.json", json.dumps(receipt) + "\n")
        boundary_relative = "crates/demo/specs/_boundaries/outer_run__to__inner_work.json"
        self.ws.write_boundary(
            "outer_run__to__inner_work",
            {
                "schema_version": "1.0",
                "boundary_id": "outer_run__to__inner_work",
                "caller": {"concept": "Outer", "method": "run"},
                "callee": {"concept": "Inner", "method": "work"},
                "callee_guarantees": ["Inner.C001"],
                "review": dict(REVIEW),
            },
            approve=False,
        )
        profile_relative = "specs/_closure/demo-cluster.json"
        self.ws.profile(
            {
                "roots": [
                    {"selector": "demo::Outer::run", "work_package": "WP-DEMO-001"}
                ],
                "boundaries": [
                    {
                        "boundary_id": "outer_run__to__inner_work",
                        "caller": "demo::Outer::run",
                        "callee": "demo::Inner::work",
                        "check": {
                            "command": [
                                "checks/fake-runner.py",
                                "outer_run__to__inner_work",
                            ],
                            "runner": self.runner_pin(),
                            "path": "checks/boundary.json",
                            "sha256": scope_analysis.sha256_file(check),
                        },
                    }
                ],
            },
            approve=False,
        )
        provider = self.provider_manifest()
        self.ws.manifests(
            manifest(
                "WP-DEMO-001",
                ["demo::Outer::run"],
                required_guarantees=[
                    {
                        "obligation_id": "Inner.C001",
                        "assume_during_check": True,
                        "required_assurance": required_assurance(),
                    }
                ],
            ),
            provider,
        )
        self.write_assurance_report(
            "WP-INNER-001", "ci/results/WP-INNER-001.json", "Inner.C001"
        )
        for relative in (profile_relative, boundary_relative):
            self.ws.audit(relative)
            record_ruling(
                self.ws.root,
                [relative],
                reviewer=REVIEW["reviewer"],
                verdict="ratified",
                descriptor_path=self.ws.root / "project-descriptor.json",
                ruled_at="2026-11-20",
            )
        runner = FakeRunner(stdout=json.dumps(receipt) + "\n")
        result = self.compute(runner=runner)
        self.assertEqual(self.callers(result)["demo::Inner::work"], "outside")
        self.assertEqual(
            runner.calls, [["checks/fake-runner.py", "outer_run__to__inner_work"]]
        )

    def test_a_real_pinned_check_runner_reproduces_boundary_exclusion(self):
        """#218 acceptance: exclusion comes from executing the reviewed
        boundary check, not from a runner-shaped fixture or a stored receipt.

        The positive control above injects a fake runner. This test writes an
        executable check and calls ``compute_scope`` without a runner override,
        so ``subprocess.run`` really executes the pinned script. A stored
        receipt, a matching file hash, or the same command text without an
        execution still establishes nothing.
        """
        self.ws.write(
            "crates/demo/src/lib.rs",
            """
pub struct Outer;
pub struct Inner;
impl Outer { pub fn run(&self) { Inner::work(); } }
impl Inner { pub fn work() { self.internal(); } fn internal() {} }
""",
        )
        receipt = self.boundary_receipt(
            "outer_run__to__inner_work", "demo::Outer::run", "demo::Inner::work"
        )
        check = self.ws.write("checks/boundary.json", json.dumps(receipt) + "\n")
        runner = self.ws.write(
            "checks/real-runner.py",
            "#!/usr/bin/env python3\n"
            "import pathlib\n"
            "import sys\n"
            "sys.stdout.write(pathlib.Path('checks/boundary.json').read_text())\n",
        )
        runner.chmod(0o755)
        runner_pin = {
            "path": "checks/real-runner.py",
            "sha256": scope_analysis.sha256_file(runner),
        }
        self.ws.write_boundary(
            "outer_run__to__inner_work",
            {
                "schema_version": "1.0",
                "boundary_id": "outer_run__to__inner_work",
                "caller": {"concept": "Outer", "method": "run"},
                "callee": {"concept": "Inner", "method": "work"},
                "callee_guarantees": ["Inner.C001"],
                "review": dict(REVIEW),
            },
        )
        self.ws.profile(
            {
                "roots": [
                    {"selector": "demo::Outer::run", "work_package": "WP-DEMO-001"}
                ],
                "boundaries": [
                    {
                        "boundary_id": "outer_run__to__inner_work",
                        "caller": "demo::Outer::run",
                        "callee": "demo::Inner::work",
                        "check": {
                            "command": [
                                "checks/real-runner.py",
                                "outer_run__to__inner_work",
                            ],
                            "runner": runner_pin,
                            "path": "checks/boundary.json",
                            "sha256": scope_analysis.sha256_file(check),
                        },
                    }
                ],
            }
        )
        self.ws.manifests(
            manifest(
                "WP-DEMO-001",
                ["demo::Outer::run"],
                required_guarantees=[
                    {
                        "obligation_id": "Inner.C001",
                        "assume_during_check": True,
                        "required_assurance": required_assurance(),
                    }
                ],
            ),
            self.provider_manifest(),
        )
        self.write_assurance_report(
            "WP-INNER-001", "ci/results/WP-INNER-001.json", "Inner.C001"
        )

        # No runner= injection: this executes checks/real-runner.py for real.
        result = self.compute()
        self.assertEqual(self.callers(result)["demo::Inner::work"], "outside")
        self.assertEqual(len(result["boundaries"]), 1)
        self.assertEqual(result["boundaries"][0]["guarantees"], ["Inner.C001"])
        self.assertEqual(
            result["uncertainty"],
            [],
            "the reproduced boundary must not leave an uncertainty that withholds exclusion",
        )


class BuildAndFreshnessTest(Base):
    def test_build_disagreement_between_declaration_and_manifests_is_refused(self):
        self.ws.write("crates/demo/src/lib.rs", "pub fn root() {}\n")
        self.ws.profile(
            {
                "build": {
                    "target": TARGET,
                    "features": ["different"],
                    "cfg": [],
                    "toolchain": TOOLCHAIN,
                },
                "roots": [{"selector": "demo::root", "work_package": "WP-DEMO-001"}],
            }
        )
        self.ws.manifests(manifest("WP-DEMO-001", ["demo::root"]))
        with self.assertRaises(ScopeError) as raised:
            self.compute()
        self.assertIn("features disagrees", str(raised.exception))

    def test_source_change_makes_stored_result_stale(self):
        self.ws.write("crates/demo/src/lib.rs", "pub fn root() {}\n")
        self.ws.profile(
            {"roots": [{"selector": "demo::root", "work_package": "WP-DEMO-001"}]}
        )
        self.ws.manifests(manifest("WP-DEMO-001", ["demo::root"]))
        result = self.compute()
        path = scope_analysis.write_scope_result(
            self.ws.root, "demo-cluster", result
        )
        self.assertEqual(
            validate_scope_result(self.ws.root, "demo-cluster", path, descriptor=self.ws.descriptor), []
        )
        self.ws.write("crates/demo/src/lib.rs", "pub fn root() { let _ = 1; }\n")
        findings = validate_scope_result(self.ws.root, "demo-cluster", path, descriptor=self.ws.descriptor)
        self.assertTrue(any("stale source binding" in str(finding) for finding in findings))

    def test_declaration_change_makes_stored_result_stale(self):
        self.ws.write(
            "crates/demo/src/lib.rs",
            "pub fn root() {}\npub fn other() {}\n",
        )
        self.ws.profile(
            {"roots": [{"selector": "demo::root", "work_package": "WP-DEMO-001"}]}
        )
        self.ws.manifests(manifest("WP-DEMO-001", ["demo::root"]))
        result = self.compute()
        path = scope_analysis.write_scope_result(
            self.ws.root, "demo-cluster", result
        )
        self.ws.profile(
            {
                "roots": [
                    {"selector": "demo::root", "work_package": "WP-DEMO-001"},
                    {"selector": "demo::other", "work_package": "WP-DEMO-001"},
                ]
            }
        )
        findings = validate_scope_result(self.ws.root, "demo-cluster", path, descriptor=self.ws.descriptor)
        self.assertTrue(any("stale declaration" in str(finding) for finding in findings))

    def test_manifest_ownership_change_makes_stored_result_stale(self):
        self.ws.write("crates/demo/src/lib.rs", "pub fn root() {}\n")
        self.ws.profile(
            {"roots": [{"selector": "demo::root", "work_package": "WP-DEMO-001"}]}
        )
        self.ws.manifests(manifest("WP-DEMO-001", ["demo::root"]))
        result = self.compute()
        path = scope_analysis.write_scope_result(self.ws.root, "demo-cluster", result)
        changed = manifest("WP-DEMO-001", ["demo::root"])
        changed["coupling_notes"] = ["ownership changed after the result"]
        self.ws.manifests(changed)
        findings = validate_scope_result(
            self.ws.root, "demo-cluster", path, descriptor=self.ws.descriptor
        )
        self.assertTrue(any("stale manifest binding" in str(finding) for finding in findings))

    def test_cross_cluster_root_conflict_is_refused(self):
        self.ws.write("crates/demo/src/lib.rs", "pub fn root() {}\n")
        self.ws.profile(
            {"roots": [{"selector": "demo::root", "work_package": "WP-DEMO-001"}]}
        )
        self.ws.add_profile(
            {"roots": [{"selector": "demo::root", "work_package": "WP-DEMO-001"}]},
            "other-cluster",
            "kani",
        )
        self.ws.manifests(manifest("WP-DEMO-001", ["demo::root"]))
        with self.assertRaises(ScopeError) as raised:
            self.compute()
        self.assertIn("conflicting proof owners", str(raised.exception))


class StoredResultIntegrityTest(Base):
    """The stored result is an observation, not a trusted file.

    Independent review reproduced the release-blocking case: with a root and a
    hidden function, editing only the stored hidden caller to `outside` and
    updating the summary counts passed `--check`, because only input hashes
    were compared. Every mutation below must be refused by recomputing the
    walk, not by trusting a self-consistent binding.
    """

    def setUp(self):
        super().setUp()
        self.ws.write(
            "crates/demo/src/lib.rs",
            """
pub fn root() { helper(); }
fn helper() {}
fn hidden() {}
""",
        )
        self.ws.profile(
            {"roots": [{"selector": "demo::root", "work_package": "WP-DEMO-001"}]}
        )
        self.ws.manifests(manifest("WP-DEMO-001", ["demo::root"]))
        self.result = self.compute()
        self.path = scope_analysis.write_scope_result(
            self.ws.root, "demo-cluster", self.result
        )

    def assert_refused(self, *needles: str) -> list:
        findings = validate_scope_result(
            self.ws.root, "demo-cluster", self.path, descriptor=self.ws.descriptor
        )
        self.assertTrue(findings, "mutated result was accepted as valid")
        text = " ".join(str(finding) for finding in findings)
        for needle in needles:
            self.assertIn(needle, text)
        return findings

    def load(self) -> dict:
        return json.loads(self.path.read_text())

    def store(self, data: dict) -> None:
        self.path.write_text(json.dumps(data))

    def test_forged_outside_classification_and_summary_is_refused(self):
        data = self.load()
        hidden = next(
            record
            for record in data["callers"]
            if record["item"]["selector"] == "demo::hidden"
        )
        self.assertEqual(hidden["classification"], "indeterminate")
        hidden["classification"] = "outside"
        hidden["reason"] = "forged: no evidence"
        hidden["evidence"] = {"kind": "compiler-analysis", "identity": "forged"}
        data["summary"]["callers"] = {
            "reachable": 2,
            "outside": 1,
            "indeterminate": 0,
        }
        self.store(data)
        self.assert_refused("fresh recomputation")

    def test_deleted_caller_is_refused(self):
        data = self.load()
        data["callers"] = [
            record
            for record in data["callers"]
            if record["item"]["selector"] != "demo::hidden"
        ]
        data["summary"]["callers"] = {
            "reachable": 2,
            "outside": 0,
            "indeterminate": 0,
        }
        self.store(data)
        self.assert_refused("fresh recomputation")

    def test_deleted_site_is_refused(self):
        data = self.load()
        self.assertTrue(data["sites"])
        data["sites"] = data["sites"][1:]
        data["summary"]["sites"] = {
            classification: sum(
                1
                for record in data["sites"]
                if record["classification"] == classification
            )
            for classification in ("reachable", "outside", "indeterminate")
        }
        self.store(data)
        self.assert_refused("fresh recomputation")

    def test_forged_summary_counts_are_refused(self):
        data = self.load()
        data["summary"]["callers"]["outside"] = 1
        data["summary"]["callers"]["indeterminate"] -= 1
        self.store(data)
        self.assert_refused("fresh recomputation")

    def test_incomplete_manifest_binding_is_refused(self):
        data = self.load()
        data["binding"]["manifests"] = []
        self.store(data)
        self.assert_refused("fresh recomputation")

    def test_deleted_compiler_evidence_record_is_refused(self):
        self.ws.profile(
            {
                "roots": [{"selector": "demo::root", "work_package": "WP-DEMO-001"}],
                "compiler_analysis": self.compiler_analysis(),
            }
        )
        evidence = self.compiler_evidence(
            reaches=["demo::root", "demo::helper"],
            covered=["demo::root", "demo::helper", "demo::hidden"],
        )
        runner = FakeRunner(stdout=evidence.read_text())
        result = self.compute(compiler=evidence, runner=runner)
        path = scope_analysis.write_scope_result(self.ws.root, "demo-cluster", result)
        self.assertEqual(
            validate_scope_result(
                self.ws.root, "demo-cluster", path, descriptor=self.ws.descriptor, runner=runner
            ),
            [],
        )
        data = json.loads(path.read_text())
        data["compiler_evidence"] = None
        path.write_text(json.dumps(data))
        findings = validate_scope_result(
            self.ws.root, "demo-cluster", path, descriptor=self.ws.descriptor, runner=runner
        )
        self.assertTrue(findings)
        self.assertIn("fresh recomputation", " ".join(str(f) for f in findings))


class CargoFeatureResolutionTest(Base):
    def test_real_cargo_default_feature_edge_makes_gated_helper_reachable(self):
        """Cargo's resolved feature set, not the literal manifest list, is used.

        ``default = ["danger"]`` makes ``cfg(feature = "danger")`` true even
        though the work-package provenance only names ``default``. A walk that
        checks the literal provenance list disables the helper and reports it
        indeterminate without any uncertainty being justified.
        """
        self.ws.profile(
            {"roots": [{"selector": "demo::root", "work_package": "WP-DEMO-001"}]}
        )
        self.ws.manifests(manifest("WP-DEMO-001", ["demo::root"]))
        result = self.compute()
        self.assertEqual(self.callers(result)["demo::helper"], "reachable")
        self.assertEqual(result["uncertainty"], [])
        self.assertEqual(
            result["binding"]["build"]["features"], ["danger", "default"]
        )

    def test_target_cfg_is_enumerated_but_profile_cfg_stays_unknown(self):
        probe = subprocess.run(
            ["rustup", "run", "stable", "rustc", "--version"],
            capture_output=True,
            text=True,
            check=False,
        )
        if probe.returncode != 0:
            self.skipTest("stable Rust toolchain is not installed")
        resolved = scope_analysis._resolve_target_cfg(
            {"target": TARGET, "toolchain": "stable"}
        )
        self.assertIsNotNone(resolved)
        self.assertIn('target_os="linux"', resolved)
        self.assertIn("unix", resolved)
        # The profile and RUSTFLAGS are not part of the pinned declaration, so
        # these cannot be asserted merely because the ambient compiler says so.
        self.assertNotIn("debug_assertions", resolved)
        self.assertFalse(any(value.startswith("panic=") for value in resolved))
        self.assertFalse(any(value.startswith("target_feature=") for value in resolved))

    def test_appending_the_feature_graph_makes_a_stored_result_stale(self):
        self.ws.profile(
            {"roots": [{"selector": "demo::root", "work_package": "WP-DEMO-001"}]}
        )
        self.ws.manifests(manifest("WP-DEMO-001", ["demo::root"]))
        result = self.compute()
        path = scope_analysis.write_scope_result(self.ws.root, "demo-cluster", result)
        self.assertEqual(
            validate_scope_result(
                self.ws.root, "demo-cluster", path, descriptor=self.ws.descriptor
            ),
            [],
        )
        cargo_toml = self.ws.root / "crates/demo/Cargo.toml"
        cargo_toml.write_text(cargo_toml.read_text().rstrip() + "\nextra = []\n")
        findings = validate_scope_result(
            self.ws.root, "demo-cluster", path, descriptor=self.ws.descriptor
        )
        text = " ".join(str(finding) for finding in findings)
        self.assertIn("stale source binding", text)
        self.assertIn("feature graph", text)


class CargoTargetIdentityTest(Base):
    def custom_lib_manifest(self, extra: str = "") -> None:
        self.ws.write(
            "crates/demo/Cargo.toml",
            """
[package]
name = "demo"
version = "0.1.0"

[lib]
name = "demo"
path = "lib_root.rs"
"""
            + extra,
        )
        (self.ws.root / "crates/demo/src/lib.rs").unlink()

    def test_explicit_lib_path_nested_modules_and_same_named_items(self):
        """A [lib] path outside src/ is the crate root, not a module named lib_root."""
        self.custom_lib_manifest()
        self.ws.write(
            "crates/demo/lib_root.rs",
            """
mod util;
pub fn root() { util::helper(); }
pub fn same() {}
""",
        )
        self.ws.write(
            "crates/demo/util.rs",
            """
pub fn helper() {}
pub fn root() {}
""",
        )
        self.ws.profile(
            {"roots": [{"selector": "demo::root", "work_package": "WP-DEMO-001"}]}
        )
        self.ws.manifests(manifest("WP-DEMO-001", ["demo::root"]))
        result = self.compute()
        callers = self.callers(result)
        self.assertEqual(callers["demo::root"], "reachable")
        self.assertEqual(callers["demo::util::helper"], "reachable")
        # A same-named item in the nested module keeps its own identity and is
        # not silently the crate-root function.
        self.assertEqual(callers["demo::util::root"], "indeterminate")
        sources = {
            record["item"]["selector"]: record["item"]["source"]["path"]
            for record in result["callers"]
        }
        self.assertEqual(sources["demo::root"], "crates/demo/lib_root.rs")
        self.assertEqual(sources["demo::util::helper"], "crates/demo/util.rs")

    def test_target_source_path_outside_the_crate_directory_is_canonical(self):
        self.ws.write(
            "crates/demo/Cargo.toml",
            """
[package]
name = "demo"
version = "0.1.0"

[lib]
name = "demo"
path = "../shared/lib_root.rs"
""",
        )
        (self.ws.root / "crates/demo/src/lib.rs").unlink()
        self.ws.write(
            "crates/shared/lib_root.rs",
            "pub fn root() { helper(); }\npub fn helper() {}\n",
        )
        self.ws.profile(
            {"roots": [{"selector": "demo::root", "work_package": "WP-DEMO-001"}]}
        )
        self.ws.manifests(manifest("WP-DEMO-001", ["demo::root"]))
        result = self.compute()
        callers = {
            record["item"]["selector"]: record for record in result["callers"]
        }
        self.assertEqual(callers["demo::root"]["classification"], "reachable")
        self.assertEqual(
            callers["demo::root"]["item"]["source"]["path"],
            "crates/shared/lib_root.rs",
        )
        self.assertEqual(
            result["packages"][0]["target"], {"kind": "lib", "name": "demo"}
        )

    def test_target_names_that_differ_from_the_directory_are_canonical(self):
        """A [lib]/[[bin]] name is the Rust crate identifier, not the directory."""
        self.ws.write(
            "crates/demo/Cargo.toml",
            """
[package]
name = "demo-package"
version = "0.1.0"

[lib]
name = "demo_lib"
path = "lib_root.rs"

[[bin]]
name = "tool"
path = "bin_tool.rs"
""",
        )
        (self.ws.root / "crates/demo/src/lib.rs").unlink()
        self.ws.write("crates/demo/lib_root.rs", "pub fn lib_root() {}\n")
        self.ws.write("crates/demo/bin_tool.rs", "pub fn tool_entry() {}\n")
        self.ws.profile(
            {
                "roots": [
                    {"selector": "demo_lib::lib_root", "work_package": "WP-DEMO-001"},
                    {"selector": "tool::tool_entry", "work_package": "WP-DEMO-001"},
                ]
            }
        )
        self.ws.manifests(
            manifest("WP-DEMO-001", ["demo_lib::lib_root", "tool::tool_entry"])
        )
        result = self.compute()
        roots = {
            item["selector"]: item
            for entry in result["roots"]
            for item in entry["resolved"]
        }
        self.assertEqual(roots["demo_lib::lib_root"]["target"], {"kind": "lib", "name": "demo_lib"})
        self.assertEqual(roots["tool::tool_entry"]["target"], {"kind": "bin", "name": "tool"})
        self.assertEqual(roots["demo_lib::lib_root"]["package"], "demo-package")
        self.assertEqual(
            {record["item"]["package"] for record in result["callers"]},
            {"demo-package"},
        )

    def test_explicit_bin_test_and_example_target_paths_are_selected(self):
        self.custom_lib_manifest(
            """
[[bin]]
name = "tool"
path = "bin_tool.rs"

[[test]]
name = "integration"
path = "test_support/integration.rs"

[[example]]
name = "sample"
path = "example_support/sample.rs"
"""
        )
        self.ws.write("crates/demo/lib_root.rs", "pub fn root() {}\n")
        self.ws.write("crates/demo/bin_tool.rs", "pub fn tool_entry() {}\n")
        self.ws.write(
            "crates/demo/test_support/integration.rs",
            "mod helper;\npub fn integration_entry() { helper::work(); }\n",
        )
        self.ws.write(
            "crates/demo/test_support/helper.rs", "pub fn work() {}\n"
        )
        self.ws.write(
            "crates/demo/example_support/sample.rs", "pub fn sample_entry() {}\n"
        )
        self.ws.profile(
            {"roots": [{"selector": "demo::root", "work_package": "WP-DEMO-001"}]}
        )
        self.ws.manifests(manifest("WP-DEMO-001", ["demo::root"]))
        result = self.compute()
        targets = {
            (package["target"]["kind"], package["target"]["name"])
            for package in result["packages"]
        }
        self.assertEqual(
            targets,
            {
                ("lib", "demo"),
                ("bin", "tool"),
                ("test", "integration"),
                ("example", "sample"),
            },
        )
        callers = self.callers(result)
        for selector in (
            "demo::root",
            "tool::tool_entry",
            "integration::integration_entry",
            "integration::helper::work",
            "sample::sample_entry",
        ):
            self.assertIn(selector, callers)
        self.assertEqual(callers["demo::root"], "reachable")
        self.assertEqual(callers["tool::tool_entry"], "indeterminate")
        self.assertEqual(callers["integration::helper::work"], "indeterminate")

    def test_shared_module_between_lib_and_bin_targets_is_not_invented(self):
        """A module owned by two targets keeps both identities and stays ambiguous."""
        manifest_path = self.ws.root / "crates/demo/Cargo.toml"
        manifest_path.write_text(
            manifest_path.read_text()
            + '\n[[bin]]\nname = "demo"\npath = "src/main.rs"\n'
        )
        self.ws.write(
            "crates/demo/src/lib.rs",
            "pub fn root() { shared::helper(); }\n",
        )
        self.ws.write(
            "crates/demo/src/main.rs",
            "fn main() {}\npub fn entry() { shared::helper(); }\n",
        )
        self.ws.write("crates/demo/src/shared.rs", "pub fn helper() {}\n")
        self.ws.profile(
            {
                "roots": [
                    {"selector": "demo::root", "work_package": "WP-DEMO-001"},
                    {"selector": "demo::entry", "work_package": "WP-DEMO-001"},
                ]
            }
        )
        self.ws.manifests(
            manifest("WP-DEMO-001", ["demo::root", "demo::entry"])
        )
        result = self.compute()
        roots = {
            item["selector"]: item["target"]["kind"]
            for entry in result["roots"]
            for item in entry["resolved"]
        }
        self.assertEqual(roots["demo::root"], "lib")
        self.assertEqual(roots["demo::entry"], "bin")
        shared = [
            record
            for record in result["callers"]
            if record["item"]["selector"] == "demo::shared::helper"
        ]
        self.assertEqual(
            {record["item"]["target"]["kind"] for record in shared},
            {"lib", "bin"},
        )
        self.assertEqual(
            {record["classification"] for record in shared},
            {"indeterminate"},
        )
        self.assertNotIn(
            "outside",
            {record["classification"] for record in result["callers"]},
        )
        self.assertTrue(
            any(
                "same-named items across modules or targets" in reason
                for reason in result["uncertainty"]
            )
        )

    def test_changing_the_declared_lib_path_makes_a_stored_result_stale(self):
        self.custom_lib_manifest()
        self.ws.write("crates/demo/lib_root.rs", "pub fn root() {}\n")
        self.ws.profile(
            {"roots": [{"selector": "demo::root", "work_package": "WP-DEMO-001"}]}
        )
        self.ws.manifests(manifest("WP-DEMO-001", ["demo::root"]))
        result = self.compute()
        path = scope_analysis.write_scope_result(self.ws.root, "demo-cluster", result)
        self.assertEqual(
            validate_scope_result(
                self.ws.root, "demo-cluster", path, descriptor=self.ws.descriptor
            ),
            [],
        )
        self.ws.write("crates/demo/other_root.rs", "pub fn root() {}\n")
        self.ws.write(
            "crates/demo/Cargo.toml",
            (self.ws.root / "crates/demo/Cargo.toml")
            .read_text()
            .replace('path = "lib_root.rs"', 'path = "other_root.rs"'),
        )
        findings = validate_scope_result(
            self.ws.root, "demo-cluster", path, descriptor=self.ws.descriptor
        )
        self.assertTrue(findings)
        self.assertIn("stale source binding", " ".join(str(f) for f in findings))


class BuildInputFreshnessTest(Base):
    def store(self) -> Path:
        self.ws.profile(
            {"roots": [{"selector": "demo::root", "work_package": "WP-DEMO-001"}]}
        )
        self.ws.manifests(manifest("WP-DEMO-001", ["demo::root"]))
        result = self.compute()
        return scope_analysis.write_scope_result(
            self.ws.root, "demo-cluster", result
        )

    def assert_stale(self, path: Path) -> list:
        findings = validate_scope_result(
            self.ws.root, "demo-cluster", path, descriptor=self.ws.descriptor
        )
        self.assertTrue(findings, "changed build input left the stored result valid")
        self.assertIn(
            "stale source binding", " ".join(str(finding) for finding in findings)
        )
        return findings

    def test_stale_cargo_config_is_refused(self):
        path = self.store()
        self.ws.write(
            ".cargo/config.toml",
            '[build]\nrustflags = ["--cfg", "scope_probe"]\n',
        )
        self.assert_stale(path)

    def test_stale_lockfile_is_refused(self):
        completed = subprocess.run(
            ["cargo", "generate-lockfile", "--offline"],
            cwd=self.ws.root / "crates/demo",
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        lock = self.ws.root / "crates/demo/Cargo.lock"
        self.assertTrue(lock.is_file())
        path = self.store()
        lock.write_text(lock.read_text() + "# changed after the scope result\n")
        self.assert_stale(path)

    def test_stale_toolchain_file_is_refused(self):
        probe = subprocess.run(
            ["rustup", "run", "stable", "rustc", "--version"],
            capture_output=True,
            text=True,
            check=False,
        )
        if probe.returncode != 0:
            self.skipTest("stable Rust toolchain is not installed")
        self.ws.write(
            "crates/demo/rust-toolchain.toml",
            '[toolchain]\nchannel = "stable"\n',
        )
        path = self.store()
        toolchain = self.ws.root / "crates/demo/rust-toolchain.toml"
        toolchain.write_text(
            toolchain.read_text() + "# reviewed pin changed after the result\n"
        )
        self.assert_stale(path)

    def test_stale_build_script_is_refused(self):
        self.ws.write(
            "crates/demo/build.rs",
            "fn main() { println!(\"cargo:rustc-cfg=scope_probe\"); }\n",
        )
        path = self.store()
        self.ws.write(
            "crates/demo/build.rs",
            "fn main() { println!(\"cargo:rustc-cfg=scope_other\"); }\n",
        )
        self.assert_stale(path)

    def test_unresolved_target_cfg_is_indeterminate_not_false(self):
        """An unenumerated cfg key must never turn into exclusion or reachability."""
        self.ws.write(
            "crates/demo/src/lib.rs",
            """
pub fn root() { maybe_unix(); }
#[cfg(windows)]
fn maybe_unix() {}
#[cfg(unix)]
fn maybe_not() {}
""",
        )
        self.ws.profile(
            {"roots": [{"selector": "demo::root", "work_package": "WP-DEMO-001"}]}
        )
        self.ws.manifests(manifest("WP-DEMO-001", ["demo::root"]))
        result = self.compute()
        callers = self.callers(result)
        self.assertEqual(callers["demo::maybe_unix"], "indeterminate")
        self.assertEqual(callers["demo::maybe_not"], "indeterminate")
        self.assertNotIn("outside", callers.values())
        self.assertTrue(
            any(
                "cfg gate cannot be evaluated" in reason
                for reason in result["uncertainty"]
            )
        )


class CommandTest(Base):
    def test_extract_scope_writes_a_fresh_result_and_check_detects_staleness(self):
        self.ws.descriptor_file()
        self.ws.write("crates/demo/src/lib.rs", "pub fn root() {}\n")
        self.ws.profile(
            {"roots": [{"selector": "demo::root", "work_package": "WP-DEMO-001"}]}
        )
        self.ws.manifests(manifest("WP-DEMO-001", ["demo::root"]))
        code = pipeline.main(
            [
                "--workspace",
                str(self.ws.root),
                "extract-scope",
                "--cluster",
                "demo-cluster",
            ]
        )
        self.assertEqual(code, 0)
        path = scope_analysis.result_path_for(self.ws.root, "demo-cluster")
        self.assertTrue(path.is_file())
        self.assertEqual(result_json(path)["cluster"], "demo-cluster")
        code = pipeline.main(
            [
                "--workspace",
                str(self.ws.root),
                "extract-scope",
                "--cluster",
                "demo-cluster",
                "--check",
            ]
        )
        self.assertEqual(code, 0)
        self.ws.write("crates/demo/src/lib.rs", "pub fn root() { let _ = 1; }\n")
        code = pipeline.main(
            [
                "--workspace",
                str(self.ws.root),
                "extract-scope",
                "--cluster",
                "demo-cluster",
                "--check",
            ]
        )
        self.assertEqual(code, 1)

    def test_check_exit_code_refuses_a_forged_stored_classification(self):
        self.ws.descriptor_file()
        self.ws.write(
            "crates/demo/src/lib.rs",
            "pub fn root() {}\nfn hidden() {}\n",
        )
        self.ws.profile(
            {"roots": [{"selector": "demo::root", "work_package": "WP-DEMO-001"}]}
        )
        self.ws.manifests(manifest("WP-DEMO-001", ["demo::root"]))
        self.assertEqual(
            pipeline.main(
                [
                    "--workspace",
                    str(self.ws.root),
                    "extract-scope",
                    "--cluster",
                    "demo-cluster",
                ]
            ),
            0,
        )
        path = scope_analysis.result_path_for(self.ws.root, "demo-cluster")
        data = result_json(path)
        hidden = next(
            record
            for record in data["callers"]
            if record["item"]["selector"] == "demo::hidden"
        )
        hidden["classification"] = "outside"
        hidden["reason"] = "forged"
        hidden["evidence"] = {"kind": "compiler-analysis", "identity": "forged"}
        data["summary"]["callers"] = {
            "reachable": 1,
            "outside": 1,
            "indeterminate": 0,
        }
        path.write_text(json.dumps(data))
        self.assertEqual(
            pipeline.main(
                [
                    "--workspace",
                    str(self.ws.root),
                    "extract-scope",
                    "--cluster",
                    "demo-cluster",
                    "--check",
                ]
            ),
            1,
        )


def result_json(path: Path) -> dict:
    return json.loads(Path(path).read_text())


class CargoMetadataFeatureArgvTest(unittest.TestCase):
    """#228: manifest feature `default` is Cargo's default set, never a literal --features value."""

    def _argv(self, features):
        captured = {}

        def fake_run(argv, **_kwargs):
            captured["argv"] = argv
            return subprocess.CompletedProcess(argv, 0, stdout="not json", stderr="")

        with tempfile.TemporaryDirectory() as tmp:
            crate = Path(tmp) / "crate"
            crate.mkdir()
            (crate / "Cargo.toml").write_text('[package]\nname = "c"\nversion = "0.1.0"\n')
            original = scope_analysis.subprocess.run
            scope_analysis.subprocess.run = fake_run
            try:
                with self.assertRaises(ScopeError):
                    scope_analysis._load_cargo_metadata(
                        Path(tmp), "crate", features, "x86_64-unknown-linux-gnu"
                    )
            finally:
                scope_analysis.subprocess.run = original
        return captured["argv"]

    def test_default_is_not_forwarded_literally(self):
        argv = self._argv(["default"])
        self.assertNotIn("--no-default-features", argv)
        self.assertNotIn("--features", argv)

    def test_default_with_extra_feature_passes_only_the_extra(self):
        argv = self._argv(["default", "extra"])
        self.assertNotIn("--no-default-features", argv)
        self.assertEqual(argv[argv.index("--features") + 1], "extra")

    def test_no_default_keeps_no_default_features(self):
        argv = self._argv([])
        self.assertIn("--no-default-features", argv)
        self.assertNotIn("--features", argv)


if __name__ == "__main__":
    unittest.main()
