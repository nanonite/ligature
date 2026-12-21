"""Verifier-free partial/tested G14 ownership (chainlink #329).

Covers the upstream implementation end to end: explicit owning_verifier
"none" only for partial closure with generic CG3 false, external replay
evidence in the behavioural-parity claim category through real
record-assurance intake, G14 re-reading and degradation provenance, and
fail-closed refusals for mutation, wrong owners, wrong claims, stale or
invalid degradation records, and formal closure overclaims.
"""
from __future__ import annotations

import json
import hashlib
import os
import shutil
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import gate_g14  # noqa: E402
import generate_promotion_receipt as gpr  # noqa: E402
import pipeline  # noqa: E402
import record_assurance as ra  # noqa: E402
import review_checkpoint  # noqa: E402
import scope_analysis  # noqa: E402
import validate_closure  # noqa: E402
import validate_concept_spec  # noqa: E402
import validate_interaction  # noqa: E402
import validate_work_package  # noqa: E402
import work_package_manifest as wpm  # noqa: E402
from external_evidence import (  # noqa: E402
    EXTERNAL_RESULT_FORMAT,
    load_result_validator,
)
from extract_c_static import (  # noqa: E402
    EXTRACTOR_NAME,
    EXTRACTOR_VERSION,
    SCANNED_ITEM_KINDS,
    SUPPORTED_CALL_FORMS,
    UNSUPPORTED_CALL_FORMS,
    compute_source_binding,
)
from project_descriptor import load_project_descriptor  # noqa: E402
from schema_utils import make_validator  # noqa: E402
from verifier_policy import (  # noqa: E402
    VERIFIER_FREE_CLAIM,
    VERIFIER_FREE_OWNER,
    assurance_policy_mismatches,
    policy_for_cluster,
    verifier_is_declared,
)

GENERIC = "generic_callees_type_universal_or_creusot_owned"
WORK_PACKAGE = "WP-LOG-1"
OBLIGATION = "Logger.C001"
CLUSTER = "logger"
EXTERNAL_KIND = "external-replay"
TOOL = "replay-harness"
TOOL_VERSION = "1.0.0"
TOOL_SHA = "sha256:" + "a" * 64
RESULT_REL = "ci/results/replay/Logger.C001.json"
EMIT_REL = f"ci/results/{WORK_PACKAGE}.json"


def _descriptor(*, claims=("behavioural-parity",), owner="none") -> dict:
    return {
        "schema_version": "1.0",
        "project": {"name": "logger-fixture", "crate_naming_convention": "^dummy$"},
        "mode": "port",
        "port_source": {
            "repository": "../oracle",
            "language": "cpp",
            "oracle_build_command": "true",
        },
        "crates": [
            {
                "crate_dir": "crates/dummy",
                "contracts_crate": "contracts",
                "specs_search_root": "crates/dummy/specs",
            }
        ],
        "verifier_policy": {"default": owner},
        "compatibility_policy": {"reliance_policy_path": "docs/reliance-policy.md"},
        "external_evidence": [
            {
                "schema_version": "1.0",
                "kind": EXTERNAL_KIND,
                "tool": TOOL,
                "tool_version": TOOL_VERSION,
                "tool_sha256": TOOL_SHA,
                "command": "cargo test replay",
                "result_format": EXTERNAL_RESULT_FORMAT,
                "claims": list(claims),
                "closure_ceiling": "observational",
            }
        ],
        "write_set": {
            "allowed_roots": ["crates/dummy/src/**"],
            "protected_roots": ["specs/_closure/**", "ci/manifest/**", "ci/results/**"],
        },
        "gate_integrity": [],
        "review": {"reviewer": "Roger", "reviewed_at": "2026-12-18"},
    }


def _manifest(
    *,
    claims=("behavioural-parity",),
    harness=EXTERNAL_KIND,
    evidence=(EXTERNAL_KIND,),
) -> dict:
    return {
        "schema": "work-package-manifest/1.0",
        "work_package": WORK_PACKAGE,
        "issue": "chainlink:329",
        "depends_on": [],
        "coupling_notes": [],
        "scheduling_rule": "reverse-dependency-order",
        "functions": ["dummy::Thing::run"],
        "obligations": [OBLIGATION],
        "provenance": {
            "base_commit": "abcd1234",
            "promotion_id": "PROM-LOGGER-001",
            "artifact_set_hash": "sha256:" + "b" * 64,
            "toolchain": "struct-only",
            "target": "x86_64-unknown-linux-gnu",
            "features": [],
        },
        "gate_integrity": [{"runner": "scripts/gate.py", "hash": "sha256:" + "c" * 64}],
        "write_policy": {
            "allowed_write_set": ["crates/dummy/src/**"],
            "protected_write_set": ["specs/**"],
            "on_conflict": "raise_change_request",
        },
        "definition_of_done": {
            "provided_guarantees": [
                {
                    "obligation_id": OBLIGATION,
                    "harness": harness,
                    "required_assurance": {
                        "required_claims": list(claims),
                        "accepted_evidence_kinds": list(evidence),
                    },
                }
            ],
            "required_preconditions_to_establish": [],
            "required_guarantees": [],
            "trusted_assumptions": [],
        },
        "gates": [{"id": "test", "runner": "cargo", "args": ["test"]}],
        "failure_policy": {
            key: "raise_change_request(kind=general)"
            for key in (
                "verifier_timeout",
                "obligation_unprovable",
                "missing_callee_guarantee",
                "unintended_call_edge",
                "unresolved_callsite",
            )
        }
        | {"forbidden": ["weaken_or_delete_contract"]},
        "report": {"emit": EMIT_REL, "per_obligation_assurance_record": True},
    }


def _result_document(source_hash: str, *, claim="behavioural-parity", result="pass") -> dict:
    return {
        "format": EXTERNAL_RESULT_FORMAT,
        "obligation_id": OBLIGATION,
        "evidence_kind": EXTERNAL_KIND,
        "claim": {"kind": claim, "result": result},
        "tool": {"name": TOOL, "version": TOOL_VERSION, "sha256": TOOL_SHA},
        "source": {"sha256": source_hash},
        "closure_ceiling": "observational",
        "scope": {"replay_cases": "42"},
        "result": {"cases": 42, "failed": 0},
    }


class ReplayWorkspaceCase(unittest.TestCase):
    """Builds a real synthetic verifier-free workspace and runs G14 on it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._count = 0

    def _root(self) -> Path:
        self._count += 1
        root = Path(self.tmp.name) / f"ws-{self._count}"
        root.mkdir()
        return root.resolve()

    @staticmethod
    def _write_json(root: Path, rel: str, data: dict) -> Path:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
        return path

    def build_workspace(
        self,
        *,
        owner: str = "none",
        closure_kind: str = "partial",
        generic: bool = False,
        ceiling: str = "tested",
        claim: str = "behavioural-parity",
        result_claim: str | None = None,
        result_status: str = "pass",
        result_override: dict | None = None,
        descriptor_claims=("behavioural-parity",),
        manifest_claims=("behavioural-parity",),
        manifest_evidence=(EXTERNAL_KIND,),
        manifest_harness: str = EXTERNAL_KIND,
        failed_conditions: list[str] | None = None,
        with_degradation: bool = True,
        with_ruling: bool = True,
        record_result: bool = True,
    ) -> Path:
        root = self._root()
        self._write_json(root, "project-descriptor.json", _descriptor(claims=descriptor_claims, owner=owner))
        (root / "crates/dummy/src").mkdir(parents=True)
        source = root / "crates/dummy/src/lib.rs"
        source.write_text("pub struct Thing;\nimpl Thing { pub fn run(&self) {} }\n")
        manifest_data = _manifest(
            claims=manifest_claims,
            harness=manifest_harness,
            evidence=manifest_evidence,
        )
        self._write_json(root, f"ci/manifest/{WORK_PACKAGE}.json", manifest_data)
        cfg = {"target": "x86_64-unknown-linux-gnu", "features": [], "cfg": []}
        binding = compute_source_binding((root / "crates/dummy").resolve(), "crates/dummy", cfg, workspace=root)
        self._write_json(
            root,
            "ci/results/c_static/crates-dummy.json",
            {
                "schema_version": "1.1",
                "report_id": "crates-dummy",
                "crate_dir": "crates/dummy",
                "source_binding": binding,
                "coverage_scope": {
                    "extractor": EXTRACTOR_NAME,
                    "extractor_version": EXTRACTOR_VERSION,
                    "extractor_backing": "syntactic",
                    "supported_call_forms": list(SUPPORTED_CALL_FORMS),
                    "unsupported_call_forms": list(UNSUPPORTED_CALL_FORMS),
                    "completeness_claim": "discovered-lower-bound",
                },
                "config_scope": cfg,
                "attribution_scope": {
                    "scanned_item_kinds": list(SCANNED_ITEM_KINDS),
                    "local_concepts": ["Thing"],
                    "unattributed_call_sites": 0,
                    "out_of_scope_call_sites": 0,
                    "macro_invocations": 0,
                },
                "callsites": [],
                "callsite_coverage": {"discovered": 0, "resolved": 0, "unresolved": 0},
            },
        )
        snapshot = ra.rust_source_snapshot(root, manifest_data)
        result_document = result_override or _result_document(
            snapshot[0],
            claim=result_claim or claim,
            result=result_status,
        )
        result_path = self._write_json(root, RESULT_REL, result_document)
        future = time.time() + 1
        os.utime(result_path, (future, future))
        if record_result:
            ra.record_assurance(
                root,
                WORK_PACKAGE,
                [],
                descriptor_path=root / "project-descriptor.json",
                external_result_specs=[f"{OBLIGATION}={RESULT_REL}"],
            )
        conditions = {
            "single_verifier_system": True,
            "owning_verifier": owner,
            "protocol_class_all_pairwise": True,
            "unresolved_indirect_calls_at_or_above_medium": 0,
            GENERIC: generic,
            "transitive_assumptions_within_policy": True,
            "scc_wellfoundedness_discharged": "not-applicable",
        }
        self._write_json(
            root,
            f"specs/_closure/{CLUSTER}.json",
            {
                "schema_version": "1.0",
                "cluster": CLUSTER,
                "closure_kind": closure_kind,
                "work_packages": [WORK_PACKAGE],
                "conditions": conditions,
                "review": {"reviewer": "Roger", "reviewed_at": "2026-12-18"},
            },
        )
        if with_degradation:
            failed = (
                list(failed_conditions)
                if failed_conditions is not None
                else (["owning_verifier"] if owner == VERIFIER_FREE_OWNER else [GENERIC])
            )
            draft = root / f"specs/_closure/{CLUSTER}.degradation.json.draft"
            draft.write_text(
                json.dumps(
                    {
                        "schema_version": "1.0",
                        "cluster": CLUSTER,
                        "failed_conditions": failed,
                        "affected_edges": [f"obligation:{OBLIGATION}"],
                        "ceiling": ceiling,
                        "tracking_issue": "chainlink:329",
                    },
                    indent=2,
                    sort_keys=True,
                )
                + "\n"
            )
            review_checkpoint.approve(
                draft,
                root / f"specs/_closure/{CLUSTER}.degradation.json",
                reviewer="Roger",
                reviewed_at="2026-12-18",
                review_log=review_checkpoint.review_log_path(root),
                validate_fn=lambda p, d: validate_closure.validate_data(
                    p, d, validate_closure.load_validators()
                ),
            )
            if with_ruling:
                gpr.record_ruling(
                    root,
                    [f"specs/_closure/{CLUSTER}.degradation.json"],
                    "Roger",
                    "ratified",
                    descriptor_path=root / "project-descriptor.json",
                    ruled_at="2026-12-18",
                    ruling_log=gpr.ruling_log_path(root),
                )
        return root

    def gate_outcome(self, root: Path):
        descriptor = load_project_descriptor(root / "project-descriptor.json")
        outcomes, workspace_findings = gate_g14.gate_workspace(
            root, descriptor, revalidate_kani=False
        )
        self.assertEqual(len(outcomes), 1, [str(f) for f in workspace_findings])
        return outcomes[0], workspace_findings

    def validate_findings(self, root: Path):
        return validate_closure.validate_workspace(
            root, validate_closure.closure_dir_for(root)
        )

    def run_cli(self, root: Path, *args: str) -> tuple[int, str, str]:
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = pipeline.main(["--workspace", str(root), *args])
        return code, out.getvalue(), err.getvalue()


class VerifierFreeG14EndToEndTest(ReplayWorkspaceCase):
    def test_record_assurance_replay_roundtrip_is_degraded_tested_not_closed(self):
        root = self.build_workspace()
        code, out, err = self.run_cli(root, "gate", "g14", "--json")
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        cluster = report["clusters"][0]
        self.assertEqual(report["exit_code"], 0)
        self.assertEqual(cluster["status"], "degraded")
        self.assertEqual(cluster["closure_kind"], "partial")
        self.assertEqual(cluster["degradation"]["ceiling"], "tested")
        self.assertEqual(cluster["degradation"]["conditions"], ["owning_verifier"])
        self.assertNotIn("closes", cluster["status"])
        self.assertEqual([f for f in cluster["findings"] if f["severity"] == "error"], [])
        # validate-closure accepts the profile/record pair.
        vcode, vout, verr = self.run_cli(root, "validate-closure")
        self.assertEqual(vcode, 0, vout + verr)
        scode, sout, serr = self.run_cli(root, "status", "--json")
        self.assertEqual(scode, 0, serr)
        status = json.loads(sout)
        self.assertEqual(status["clusters"][0]["state"], "degraded")
        self.assertIn("owning_verifier", status["clusters"][0]["limitations"])
        self.assertEqual(status["descriptor"]["verifier_policy"]["default"], "none")

    def test_one_byte_result_mutation_is_refused_by_g14(self):
        root = self.build_workspace()
        result_path = root / RESULT_REL
        doc = json.loads(result_path.read_text())
        doc["result"]["failed"] = 1
        result_path.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n")
        outcome, _ = self.gate_outcome(root)
        self.assertEqual(outcome.status, "blocked")
        reasons = " ".join(f.reason for f in outcome.findings if f.severity == "error")
        self.assertIn("changed after external evidence was recorded", reasons)

    def test_source_edit_after_record_assurance_is_refused_by_g14(self):
        root = self.build_workspace()
        source = root / "crates/dummy/src/lib.rs"
        source.write_text(source.read_text() + "\n// edited after replay result\n")
        outcome, _ = self.gate_outcome(root)
        self.assertEqual(outcome.status, "blocked")
        reasons = " ".join(f.reason for f in outcome.findings if f.severity == "error")
        self.assertIn("re-establish", reasons)

    def test_changed_descriptor_tool_pin_is_refused_by_g14(self):
        root = self.build_workspace()
        descriptor_path = root / "project-descriptor.json"
        descriptor = json.loads(descriptor_path.read_text())
        descriptor["external_evidence"][0]["tool_sha256"] = "sha256:" + "f" * 64
        descriptor_path.write_text(json.dumps(descriptor, indent=2) + "\n")
        outcome, _ = self.gate_outcome(root)
        self.assertEqual(outcome.status, "blocked")
        reasons = " ".join(f.reason for f in outcome.findings if f.severity == "error")
        self.assertIn("tool", reasons.lower())

    def test_missing_degradation_record_fails_closed(self):
        root = self.build_workspace(with_degradation=False)
        outcome, _ = self.gate_outcome(root)
        self.assertEqual(outcome.status, "blocked")
        reasons = " ".join(f.reason for f in outcome.findings if f.severity == "error")
        self.assertIn("owning_verifier='none'", reasons)
        findings = self.validate_findings(root)
        self.assertTrue(
            any("undeclared degradation" in f.reason for f in findings),
            [str(f) for f in findings],
        )

    def test_wrong_declared_owner_is_refuted_in_both_directions(self):
        for owner in ("kani", "verus", "creusot"):
            with self.subTest(owner=owner):
                root = self.build_workspace(
                    owner=owner, generic=True, with_degradation=False
                )
                outcome, _ = self.gate_outcome(root)
                self.assertEqual(outcome.status, "blocked")
                reasons = " ".join(f.reason for f in outcome.findings)
                self.assertIn(
                    f"conditions.owning_verifier is declared as {owner!r} but the computed "
                    "closure says 'none'",
                    reasons,
                )

    def test_wrong_timing_claim_cannot_stand_in_for_behavioural_parity(self):
        root = self.build_workspace(
            claim="timing-independence",
            descriptor_claims=("behavioural-parity", "timing-independence"),
            manifest_claims=("behavioural-parity", "timing-independence"),
        )
        outcome, _ = self.gate_outcome(root)
        self.assertEqual(outcome.status, "blocked")
        reasons = " ".join(f.reason for f in outcome.findings if f.severity == "error")
        self.assertIn("behavioural-parity", reasons)
        self.assertIn("timing-independence", reasons)

    def test_stale_cg3_record_beside_none_profile_is_refused(self):
        root = self.build_workspace(
            failed_conditions=["owning_verifier", GENERIC],
            ceiling="per-instantiation",
        )
        outcome, _ = self.gate_outcome(root)
        self.assertEqual(outcome.status, "blocked")
        findings = self.validate_findings(root)
        self.assertTrue(
            any("stale excuse" in f.reason and GENERIC in f.reason for f in findings),
            [str(f) for f in findings],
        )

    def test_invalid_verifier_free_ceiling_fails_closed(self):
        root = self.build_workspace(ceiling="harness-tested")
        outcome, _ = self.gate_outcome(root)
        self.assertEqual(outcome.status, "blocked")
        findings = self.validate_findings(root)
        self.assertTrue(
            any("verifier-free degradation record ceiling" in f.reason for f in findings),
            [str(f) for f in findings],
        )

    def test_missing_ruling_stays_blocked(self):
        root = self.build_workspace(with_ruling=False)
        outcome, _ = self.gate_outcome(root)
        self.assertEqual(outcome.status, "blocked")
        reasons = " ".join(f.reason for f in outcome.findings if f.severity == "error")
        self.assertIn("owning_verifier", reasons)

    def test_changed_degradation_bytes_after_ruling_stays_blocked(self):
        root = self.build_workspace()
        path = root / f"specs/_closure/{CLUSTER}.degradation.json"
        doc = json.loads(path.read_text())
        doc["tracking_issue"] = "chainlink:330"
        path.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n")
        outcome, _ = self.gate_outcome(root)
        self.assertEqual(outcome.status, "blocked")
        reasons = " ".join(f.reason for f in outcome.findings if f.severity == "error")
        self.assertIn("owning_verifier", reasons)


class ReplayIntakeRefusalTest(ReplayWorkspaceCase):
    def test_result_claim_not_declared_is_refused_at_intake(self):
        root = self.build_workspace(
            claim="behavioural-parity",
            result_claim="timing-independence",
            record_result=False,
        )
        with self.assertRaises(ra.InvalidRecordInput):
            ra.record_assurance(
                root,
                WORK_PACKAGE,
                [],
                descriptor_path=root / "project-descriptor.json",
                external_result_specs=[f"{OBLIGATION}={RESULT_REL}"],
            )

    def test_failed_replay_result_is_refused_at_intake(self):
        root = self.build_workspace(result_status="fail", record_result=False)
        with self.assertRaises(ra.EvidenceNotEstablished):
            ra.record_assurance(
                root,
                WORK_PACKAGE,
                [],
                descriptor_path=root / "project-descriptor.json",
                external_result_specs=[f"{OBLIGATION}={RESULT_REL}"],
            )

    def test_unsupported_replay_result_schema_is_refused_at_intake(self):
        root = self.build_workspace(record_result=False)
        result_path = root / RESULT_REL
        doc = json.loads(result_path.read_text())
        doc["unexpected_field"] = "replay"
        result_path.write_text(json.dumps(doc, indent=2) + "\n")
        with self.assertRaises(ra.InvalidRecordInput):
            ra.record_assurance(
                root,
                WORK_PACKAGE,
                [],
                descriptor_path=root / "project-descriptor.json",
                external_result_specs=[f"{OBLIGATION}={RESULT_REL}"],
            )


class ClosureProfileAndSchemaTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.profile_schema = json.loads(
            (ROOT / "docs/closure-profile-schema.json").read_text()
        )
        cls.profile_validator = make_validator(cls.profile_schema)
        cls.descriptor_schema = json.loads(
            (ROOT / "schemas/project-descriptor.schema.json").read_text()
        )
        cls.descriptor_validator = make_validator(cls.descriptor_schema)

    def _profile(self):
        return json.loads(
            (
                ROOT
                / "tests/fixtures/closure/local_cg3/specs/_closure/local-cg3.json"
            ).read_text()
        )

    def test_schema_admits_only_none_partial_generic_false(self):
        profile = self._profile()
        profile["closure_kind"] = "partial"
        profile["conditions"]["owning_verifier"] = "none"
        profile["conditions"][GENERIC] = False
        self.assertEqual(list(self.profile_validator.iter_errors(profile)), [])

        for kind in ("deductive", "bounded"):
            broken = json.loads(json.dumps(profile))
            broken["closure_kind"] = kind
            self.assertTrue(list(self.profile_validator.iter_errors(broken)), kind)

        broken = json.loads(json.dumps(profile))
        broken["conditions"][GENERIC] = True
        self.assertTrue(list(self.profile_validator.iter_errors(broken)))

    def test_descriptor_owner_none_is_limited_to_owner_fields(self):
        descriptor = json.loads(
            (
                ROOT / "schemas/examples/project-descriptor.greenfield.example.json"
            ).read_text()
        )
        descriptor["verifier_policy"] = {
            "default": "none",
            "clusters": {"logger": "none"},
        }
        self.assertEqual(list(self.descriptor_validator.iter_errors(descriptor)), [])

        for policy in (
            {"default": "none", "supporting": ["none"]},
            {"default": "kani", "supporting": ["none"]},
        ):
            broken = json.loads(json.dumps(descriptor))
            broken["verifier_policy"] = policy
            self.assertTrue(list(self.descriptor_validator.iter_errors(broken)), policy)

        broken = json.loads(json.dumps(descriptor))
        broken["toolchains"] = [
            {"project_root": "rust", "verifier": "none", "matrix_entry": "none-1"}
        ]
        self.assertTrue(list(self.descriptor_validator.iter_errors(broken)))

    def test_behavioural_parity_is_in_every_claim_vocabulary(self):
        for path, getter in (
            (
                "docs/achieved-assurance-schema.json",
                lambda s: s["properties"]["claim"]["properties"]["kind"]["enum"],
            ),
            (
                "docs/external-evidence-result-schema.json",
                lambda s: s["properties"]["claim"]["properties"]["kind"]["enum"],
            ),
            (
                "docs/work-package-manifest-schema.json",
                lambda s: s["$defs"]["claim_kind"]["enum"],
            ),
            (
                "docs/interaction-schema.json",
                lambda s: s["$defs"]["required_assurance"]["properties"]["required_claims"]["items"]["enum"],
            ),
            (
                "schemas/project-descriptor.schema.json",
                lambda s: s["$defs"]["external_evidence_declaration"]["properties"]["claims"]["items"]["enum"],
            ),
        ):
            with self.subTest(path=path):
                schema = json.loads((ROOT / path).read_text())
                self.assertIn("behavioural-parity", getter(schema))
                make_validator(schema)

    def test_scope_reduction_verifier_enum_stays_real_verifiers(self):
        schema = json.loads((ROOT / "docs/scope-reduction-schema.json").read_text())
        self.assertEqual(
            schema["$defs"]["verifier"]["enum"] if "$defs" in schema else schema["properties"]["verifier"]["enum"],
            ["creusot", "kani", "verus"],
        )

    def test_scope_root_conflict_distinguishes_none_owner(self):
        item = mock.Mock(identity="demo::root", selector="demo::root")
        scope = {"roots": [{"selector": "demo::root"}]}
        own_profile = {
            "cluster": "logger",
            "conditions": {"owning_verifier": "none"},
        }
        other_profile = {
            "cluster": "sibling",
            "conditions": {"owning_verifier": "kani"},
            "scope": scope,
        }
        with mock.patch.object(scope_analysis, "resolve_selector", return_value=[item]), \
             mock.patch.object(
                 scope_analysis,
                 "_other_profiles",
                 return_value=[(Path("sibling.json"), other_profile)],
             ):
            with self.assertRaises(scope_analysis.ScopeError) as raised:
                scope_analysis._validate_other_root_conflicts(
                    Path("."), own_profile, scope, mock.Mock(), {}
                )
            self.assertIn("(none)", str(raised.exception))
            self.assertIn("(kani)", str(raised.exception))

    def test_concept_spec_extended_schema_accepts_none_verifier(self):
        fake = {
            "properties": {
                "verifier": {"enum": ["creusot", "verus", "kani"]},
                "queries": {"minItems": 1},
            },
            "$defs": {
                "query": {"properties": {"rust_sig": {}}},
                "constraint": {"properties": {}},
            },
            "allOf": [{"then": {"required": []}}],
        }
        with mock.patch.object(
            validate_concept_spec, "load_concept_spec_schema", return_value=fake
        ):
            extended = validate_concept_spec.load_extended_concept_spec_schema()
        self.assertIn("none", extended["properties"]["verifier"]["enum"])


class ClosureConsistencyAndPolicyTest(unittest.TestCase):
    def _conditions(self, owner):
        return {
            "single_verifier_system": True,
            "owning_verifier": owner,
            "protocol_class_all_pairwise": True,
            "unresolved_indirect_calls_at_or_above_medium": 0,
            GENERIC: False if owner == VERIFIER_FREE_OWNER else True,
            "transitive_assumptions_within_policy": True,
            "scc_wellfoundedness_discharged": True,
        }

    def _pair(self, owner, failed, ceiling="tested"):
        profile = (
            Path("profile.json"),
            {"conditions": self._conditions(owner)},
        )
        record = (
            Path("degradation.json"),
            {"failed_conditions": list(failed), "ceiling": ceiling},
        )
        return profile, record

    def test_verifier_free_ceilings_accepted_and_others_refused(self):
        profile, _ = self._pair("none", ["owning_verifier"])
        for ceiling in ("tested", "documented", "assumed"):
            _, record = self._pair("none", ["owning_verifier"], ceiling)
            findings = validate_closure.check_profile_record_consistency(
                "logger", profile, record
            )
            self.assertEqual(findings, [], ceiling)
        for ceiling in ("harness-tested", "per-instantiation", "human-risk-acceptance"):
            _, record = self._pair("none", ["owning_verifier"], ceiling)
            findings = validate_closure.check_profile_record_consistency(
                "logger", profile, record
            )
            self.assertTrue(
                any("verifier-free degradation record ceiling" in f.reason for f in findings),
                (ceiling, [str(f) for f in findings]),
            )

    def test_none_profile_requires_record_naming_owning_verifier(self):
        profile, _ = self._pair("none", ["owning_verifier"])
        findings = validate_closure.check_profile_record_consistency(
            "logger", profile, None
        )
        self.assertTrue(
            any("undeclared degradation" in f.reason and "owning_verifier" in f.reason for f in findings),
            [str(f) for f in findings],
        )

    def test_none_profile_record_naming_cg3_is_stale(self):
        profile, _ = self._pair("none", ["owning_verifier", GENERIC])
        findings = validate_closure.check_profile_record_consistency(
            "logger", profile, (Path("degradation.json"), {
                "failed_conditions": ["owning_verifier", GENERIC],
                "ceiling": "tested",
            })
        )
        self.assertTrue(
            any("stale excuse" in f.reason and GENERIC in f.reason for f in findings),
            [str(f) for f in findings],
        )

    def test_named_owner_record_naming_owning_verifier_is_stale(self):
        profile, _ = self._pair("kani", ["owning_verifier"])
        findings = validate_closure.check_profile_record_consistency(
            "logger", profile, (Path("degradation.json"), {
                "failed_conditions": ["owning_verifier"],
                "ceiling": "harness-tested",
            })
        )
        self.assertTrue(
            any("stale excuse" in f.reason and "owning_verifier" in f.reason for f in findings),
            [str(f) for f in findings],
        )

    def test_check_kind_and_builtin_evidence_under_none(self):
        path = Path("profile.json")
        profile = {
            "conditions": self._conditions("none"),
            "closure_kind": "partial",
        }
        self.assertEqual(
            validate_closure.check_kind_against_owning_verifier(path, profile), []
        )
        for kind in ("deductive", "bounded"):
            broken = json.loads(json.dumps(profile))
            broken["closure_kind"] = kind
            self.assertTrue(validate_closure.check_kind_against_owning_verifier(path, broken))
        broken = json.loads(json.dumps(profile))
        broken["conditions"][GENERIC] = True
        self.assertTrue(validate_closure.check_kind_against_owning_verifier(path, broken))

        gate_profile = {
            "cluster": "logger",
            "closure_kind": "partial",
            "conditions": {"owning_verifier": "none"},
        }
        findings = gate_g14.check_closure_kind(
            gate_profile, {"_evidence_kinds": ["kani-bounded-model-check"]}
        )
        self.assertTrue(
            any("cannot rest on verifier-owned records" in f.reason for f in findings),
            [str(f) for f in findings],
        )
        findings = gate_g14.check_closure_kind(
            gate_profile, {"_evidence_kinds": ["external-replay"]}
        )
        self.assertEqual(findings, [])

    def test_verifier_policy_none_replay_only_and_deductives_refused(self):
        descriptor = _descriptor(claims=("behavioural-parity",))
        policy = policy_for_cluster(descriptor, CLUSTER)
        replay = {
            "required_claims": [VERIFIER_FREE_CLAIM],
            "accepted_evidence_kinds": [EXTERNAL_KIND],
        }
        self.assertEqual(assurance_policy_mismatches(replay, policy), ([], False))
        self.assertTrue(verifier_is_declared("none", policy))
        self.assertFalse(verifier_is_declared("kani", policy))

        deductive = {
            "required_claims": ["postcondition-holds"],
            "accepted_evidence_kinds": [EXTERNAL_KIND],
        }
        self.assertTrue(assurance_policy_mismatches(deductive, policy)[1])
        for bad_claim in ("timing-independence", "side-channel-resistance"):
            mixed = {
                "required_claims": [VERIFIER_FREE_CLAIM, bad_claim],
                "accepted_evidence_kinds": [EXTERNAL_KIND],
            }
            self.assertTrue(assurance_policy_mismatches(mixed, policy)[1], bad_claim)
        builtin = {
            "required_claims": [VERIFIER_FREE_CLAIM],
            "accepted_evidence_kinds": ["kani-bounded-model-check"],
        }
        self.assertEqual(
            assurance_policy_mismatches(builtin, policy)[0],
            ["kani-bounded-model-check"],
        )
        timing_only = policy_for_cluster(
            _descriptor(claims=("timing-independence",)), CLUSTER
        )
        self.assertEqual(
            assurance_policy_mismatches(replay, timing_only)[0],
            [EXTERNAL_KIND],
        )

    def test_validate_work_package_none_manifest_checks(self):
        descriptor = _descriptor(claims=("behavioural-parity",))
        path = Path("ci/manifest/WP-LOG-1.json")
        valid = _manifest()
        self.assertEqual(
            validate_work_package.check_external_evidence_declarations(
                path, valid, descriptor
            ),
            [],
        )
        for mutate, needle in (
            (lambda d: d["definition_of_done"]["provided_guarantees"][0]["required_assurance"].__setitem__("required_claims", ["postcondition-holds"]), "behavioural-parity"),
            (lambda d: d["definition_of_done"]["provided_guarantees"][0].__setitem__("harness", "creusot"), "built-in verifier harnesses are refused"),
            (lambda d: d["definition_of_done"]["provided_guarantees"][0]["required_assurance"].__setitem__("accepted_evidence_kinds", ["kani-bounded-model-check"]), "external-* replay evidence"),
        ):
            broken = json.loads(json.dumps(valid))
            mutate(broken)
            findings = validate_work_package.check_external_evidence_declarations(
                path, broken, descriptor
            )
            self.assertTrue(
                any(needle in f.reason for f in findings),
                (needle, [str(f) for f in findings]),
            )

    def test_validate_interaction_none_policy_accepts_replay_rejects_deductive(self):
        descriptor = _descriptor(claims=("behavioural-parity",))
        spec = {"cluster": CLUSTER, "verifier": "none"}
        with mock.patch.object(
            validate_interaction, "_concept_spec_for_policy", return_value=(spec, None)
        ):
            valid = {
                "edge_class": ["stateful"],
                "callee": {"concept": "Thing"},
                "reliances": [
                    {
                        "obligation_id": OBLIGATION,
                        "required_assurance": {
                            "required_claims": [VERIFIER_FREE_CLAIM],
                            "accepted_evidence_kinds": [EXTERNAL_KIND],
                        },
                    }
                ],
            }
            findings = validate_interaction.check_verifier_policy(
                Path("interaction.json"), valid, ROOT, descriptor
            )
            self.assertEqual(findings, [], [str(f) for f in findings])

            deductive = json.loads(json.dumps(valid))
            deductive["reliances"][0]["required_assurance"]["required_claims"] = [
                "postcondition-holds"
            ]
            findings = validate_interaction.check_verifier_policy(
                Path("interaction.json"), deductive, ROOT, descriptor
            )
            self.assertTrue(findings)
            self.assertIn("behavioural-parity", " ".join(f.reason for f in findings))


class WorkPackageDerivationNoneTest(unittest.TestCase):
    def _descriptor(self):
        return {
            "crates": [{"crate_dir": "crates/scheduler"}],
            "verifier_policy": {"default": "none"},
            "external_evidence": [
                {
                    "schema_version": "1.0",
                    "kind": EXTERNAL_KIND,
                    "tool": TOOL,
                    "tool_version": TOOL_VERSION,
                    "tool_sha256": TOOL_SHA,
                    "command": "cargo test replay",
                    "result_format": EXTERNAL_RESULT_FORMAT,
                    "claims": ["behavioural-parity"],
                    "closure_ceiling": "observational",
                }
            ],
            "write_set": {
                "allowed_roots": ["crates/scheduler/src/"],
                "protected_roots": ["crates/*/specs/**"],
            },
            "gate_integrity": [],
        }

    def _concept_spec(self):
        return {
            "concept": "Scheduler",
            "cluster": "scheduling",
            "verifier": "none",
            "constraints": [
                {
                    "id": "C007",
                    "kind": "postcondition",
                    "logic": "result <= self.capacity",
                    "applies_to": ["advance"],
                }
            ],
            "review": {"reviewer": "Roger", "reviewed_at": "2026-12-18"},
        }

    def _request(self, **updates):
        values = {
            "work_package": "WP-SCHED-001",
            "issue": "chainlink:329",
            "cluster": "scheduling",
            "functions": ("scheduler::Scheduler::advance",),
            "provided_obligations": ("Scheduler.C007",),
            "required_obligations": (),
            "bridges": (),
            "assumptions": (),
            "harnesses": {"Scheduler.C007": EXTERNAL_KIND},
            "depends_on": (),
            "coupling_notes": (),
            "gates": (wpm.GateSpec("test", "cargo", ("test",)),),
            "scheduling_rule": "reverse-dependency-order",
            "allowed_write_set": ("crates/scheduler/src/",),
            "protected_write_set": (
                "crates/*/specs/**",
                "ci/manifest/**",
                "scripts/**",
            ),
        }
        values.update(updates)
        return wpm.WorkPackageRequest(**values)

    def _state(self, **updates):
        descriptor = self._descriptor()
        state = wpm.AuthoritativeState(
            descriptor=descriptor,
            closure_profiles=(
                {
                    "cluster": "scheduling",
                    "work_packages": ["WP-SCHED-001"],
                    "conditions": {"owning_verifier": "none"},
                },
            ),
            promotion_receipts=(
                {
                    "cluster": "scheduling",
                    "promotion_id": "PROM-SCHED-001",
                    "artifact_manifest": [
                        {
                            "path": "docs/reliance-policy.md",
                            "hash": "sha256:" + "d" * 64,
                        }
                    ],
                },
            ),
            concept_specs=(self._concept_spec(),),
            base_commit="a1b2c3d",
            toolchain="struct-only",
            target="x86_64-unknown-linux-gnu",
            features=(),
            gate_hashes={
                "scripts/witness_renderer.py": "sha256:" + hashlib.sha256(b"renderer").hexdigest(),
                "scripts/xml_escape.py": "sha256:" + hashlib.sha256(b"escape").hexdigest(),
            },
            workspace_root=None,
        )
        if updates:
            return wpm.AuthoritativeState(**{**state.__dict__, **updates})
        return state

    def test_standalone_none_cluster_derives_reproducible_replay_manifest(self):
        request = self._request()
        state = self._state()
        manifest = wpm.derive_manifest(request, state)
        guarantee = manifest["definition_of_done"]["provided_guarantees"][0]
        self.assertEqual(guarantee["harness"], EXTERNAL_KIND)
        self.assertEqual(
            guarantee["required_assurance"]["required_claims"],
            ["behavioural-parity"],
        )
        self.assertEqual(
            guarantee["required_assurance"]["accepted_evidence_kinds"],
            [EXTERNAL_KIND],
        )
        self.assertEqual(
            wpm.derive_and_render(request, state),
            wpm.derive_and_render(request, state),
        )

    def test_none_cluster_rejects_builtin_harness_and_deductive_claim(self):
        with self.assertRaises(wpm.ManifestDerivationError):
            wpm.derive_manifest(
                self._request(harnesses={"Scheduler.C007": "creusot"}),
                self._state(),
            )
        # An interaction reliance requiring a deductive claim is refused for none.
        interaction = {
            "interaction_id": "I-SCHED-001",
            "realization": {
                "config_scope": {
                    "target": "x86_64-unknown-linux-gnu",
                    "features": [],
                }
            },
            "reliances": [
                {
                    "obligation_id": "Scheduler.C007",
                    "required_assurance": {
                        "required_claims": ["postcondition-holds"],
                        "accepted_evidence_kinds": [EXTERNAL_KIND],
                    },
                }
            ],
        }
        with self.assertRaises(wpm.ManifestDerivationError):
            wpm.derive_manifest(
                self._request(),
                self._state(interactions=(interaction,)),
            )


if __name__ == "__main__":
    unittest.main()
