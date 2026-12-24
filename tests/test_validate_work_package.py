import hashlib
import io
import json
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import pipeline  # noqa: E402
import validate_work_package  # noqa: E402
import verifier_run  # noqa: E402
from validate_work_package import validate_data, validate_file, load_validator  # noqa: E402

FIXTURE_ROOT = ROOT / "tests" / "fixtures" / "work_packages" / "valid"
MANIFEST_PATH = FIXTURE_ROOT / "ci" / "manifest" / "WP-SCHED-001.json"
YAML_MANIFEST_PATH = FIXTURE_ROOT / "ci" / "manifest" / "WP-SCHED-001.yaml"
SPECS_SEARCH_ROOT = FIXTURE_ROOT / "crates" / "scheduler" / "specs"


def load_valid() -> dict:
    return json.loads(MANIFEST_PATH.read_text())


def run(
    data: dict,
    workspace_root: Path = FIXTURE_ROOT,
    specs_search_root: Path | None = SPECS_SEARCH_ROOT,
    allowed_boundary_dirs: list[Path] | None = None,
):
    validator = load_validator()
    return validate_data(MANIFEST_PATH, data, validator, workspace_root, specs_search_root, allowed_boundary_dirs)


def errors_of(findings):
    return [f for f in findings if f.severity == "error"]


def infos_of(findings):
    return [f for f in findings if f.severity == "info"]


class ValidWorkPackageTest(unittest.TestCase):
    def test_valid_manifest_has_no_errors(self):
        findings = run(load_valid())
        self.assertEqual(errors_of(findings), [], [str(f) for f in errors_of(findings)])

    def test_valid_manifest_reports_the_two_known_gaps_as_info(self):
        findings = run(load_valid())
        infos = infos_of(findings)
        self.assertEqual(len(infos), 2)
        reasons = " ".join(f.reason for f in infos)
        self.assertIn("promotion_id", reasons)
        self.assertIn("allowed_write_set", reasons)

    def test_unresolved_function_crate_identifier_names_the_fix(self):
        # The swisstable-verus baseline: functions[] were concept/type names,
        # so run-verifier could not resolve a crate directory (chainlink #222).
        data = load_valid()
        data["functions"] = ["ControlBytes::is_empty"]
        descriptor = json.loads(
            (FIXTURE_ROOT / "project-descriptor.json").read_text()
        )
        findings = validate_data(
            MANIFEST_PATH,
            data,
            load_validator(),
            FIXTURE_ROOT,
            SPECS_SEARCH_ROOT,
            None,
            descriptor,
        )
        errors = errors_of(findings)
        matching = [
            finding
            for finding in errors
            if "no project-descriptor crates[].crate_dir normalizes" in finding.reason
        ]
        self.assertEqual(len(matching), 1, [str(finding) for finding in errors])
        self.assertIn("ControlBytes", matching[0].reason)
        self.assertIn(
            "swisstable_verus_core::ControlBytes::is_empty", matching[0].reason
        )
        self.assertIn("generate-work-package", matching[0].reason)

    def test_a_single_root_crate_identifier_is_accepted(self):
        data = load_valid()
        data["functions"] = ["demo::run"]
        descriptor = json.loads(
            (FIXTURE_ROOT / "project-descriptor.json").read_text()
        )
        descriptor["crates"][0]["crate_dir"] = "."
        findings = validate_data(
            MANIFEST_PATH,
            data,
            load_validator(),
            FIXTURE_ROOT,
            SPECS_SEARCH_ROOT,
            None,
            descriptor,
        )
        self.assertFalse(
            [
                finding
                for finding in errors_of(findings)
                if "crate identifier" in finding.reason
            ]
        )

    def test_canonical_yaml_manifest_validates_too(self):
        """plan.md §10's own worked example is ci/manifest/WP-MCMC-004.yaml
        -- an external review found only .json was ever accepted, so the
        plan's own canonical format failed G1a outright."""
        validator = load_validator()
        findings = validate_file(YAML_MANIFEST_PATH, validator, FIXTURE_ROOT, SPECS_SEARCH_ROOT)
        self.assertEqual(errors_of(findings), [], [str(f) for f in errors_of(findings)])


class ToolchainCompatibilityTest(unittest.TestCase):
    def _run_with_channel(self, channel: str):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir) / "workspace"
            shutil.copytree(FIXTURE_ROOT, workspace)
            (workspace / "rust-toolchain.toml").write_text(
                f'[toolchain]\nchannel = "{channel}"\n'
            )
            findings = validate_data(
                workspace / "ci/manifest/WP-SCHED-001.json",
                load_valid(),
                load_validator(),
                workspace,
                workspace / "crates/scheduler/specs",
            )
            return errors_of(findings)

    def test_mismatched_manifest_toolchain_is_rejected_with_regeneration_guidance(self):
        errors = self._run_with_channel("nightly-2026-10-26")
        self.assertEqual(len(errors), 1, [str(finding) for finding in errors])
        self.assertIn("toolchain 'nightly-2026-05-01'", errors[0].reason)
        self.assertIn("channel 'nightly-2026-10-26'", errors[0].reason)
        self.assertIn("generate-work-package --regenerate", errors[0].reason)

    def test_matching_manifest_toolchain_passes(self):
        self.assertEqual(self._run_with_channel("nightly-2026-05-01"), [])
    def test_second_crates_mismatched_toolchain_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir) / "workspace"
            shutil.copytree(FIXTURE_ROOT, workspace)
            (workspace / "crates/other").mkdir(parents=True)
            (workspace / "crates/other/rust-toolchain.toml").write_text(
                '[toolchain]\nchannel = "nightly-2026-10-26"\n'
            )
            data = load_valid()
            data["functions"].append("other::run")
            descriptor = {"crates": [{"crate_dir": "crates/scheduler"}, {"crate_dir": "crates/other"}]}
            findings = validate_data(
                workspace / "ci/manifest/WP-SCHED-001.json",
                data,
                load_validator(),
                workspace,
                workspace / "crates/scheduler/specs",
                descriptor=descriptor,
            )
            errors = errors_of(findings)
            self.assertEqual(len(errors), 1, [str(finding) for finding in errors])
            self.assertIn("crates/other/rust-toolchain.toml", errors[0].reason)

    def test_per_crate_toolchain_takes_precedence_over_workspace_toolchain(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir) / "workspace"
            shutil.copytree(FIXTURE_ROOT, workspace)
            (workspace / "rust-toolchain.toml").write_text(
                '[toolchain]\nchannel = "nightly-2026-10-26"\n'
            )
            crate_toolchain = workspace / "crates/scheduler/rust-toolchain.toml"
            crate_toolchain.write_text('[toolchain]\nchannel = "nightly-2026-05-01"\n')
            descriptor = {"crates": [{"crate_dir": "crates/scheduler"}]}
            findings = validate_data(
                workspace / "ci/manifest/WP-SCHED-001.json",
                load_valid(),
                load_validator(),
                workspace,
                workspace / "crates/scheduler/specs",
                descriptor=descriptor,
            )
            self.assertEqual(errors_of(findings), [], [str(f) for f in errors_of(findings)])

    def test_toolchain_suffix_pattern_stays_in_sync_with_run_verifier(self):
        self.assertEqual(
            validate_work_package._TARGET_TRIPLE_SUFFIX.pattern,
            verifier_run._TARGET_TRIPLE_SUFFIX.pattern,
        )


class G1aFailureTest(unittest.TestCase):
    def test_missing_required_field_is_rejected(self):
        data = load_valid()
        del data["gates"]
        findings = run(data)
        self.assertTrue(any(f.gate == "G1a" for f in findings))

    def test_wildcard_harness_name_is_rejected(self):
        data = load_valid()
        data["definition_of_done"]["provided_guarantees"][0]["harness"] = "task_queue_*"
        findings = run(data)
        self.assertTrue(any(f.gate == "G1a" for f in findings))

    def test_arbitrary_function_name_is_not_a_verifier_declaration(self):
        data = load_valid()
        data["definition_of_done"]["provided_guarantees"][0]["harness"] = "counter_capacity"
        findings = run(data)
        errors = errors_of(findings)
        self.assertTrue(any(f.gate == "G1a" for f in errors), errors)
        self.assertTrue(
            any(
                "definition_of_done/provided_guarantees/0/harness" in f.reason
                and "use 'creusot' or 'verus'" in f.reason
                and "--verus-function" in f.reason
                for f in errors
            ),
            [str(f) for f in errors],
        )

    def test_verus_verifier_declaration_accepts_the_verus_evidence_kind(self):
        data = load_valid()
        guarantee = data["definition_of_done"]["provided_guarantees"][0]
        guarantee["harness"] = "verus"
        guarantee["required_assurance"]["accepted_evidence_kinds"] = [
            "verus-deductive-check"
        ]
        findings = run(data)
        self.assertEqual(errors_of(findings), [], [str(f) for f in errors_of(findings)])

    def test_verus_declaration_requires_verus_evidence_kind(self):
        data = load_valid()
        data["definition_of_done"]["provided_guarantees"][0]["harness"] = "verus"
        findings = run(data)
        self.assertTrue(any(f.gate == "G1a" for f in errors_of(findings)))

    def test_forbidden_action_outside_enum_is_rejected(self):
        data = load_valid()
        data["failure_policy"]["forbidden"].append("do_whatever_you_want")
        findings = run(data)
        self.assertTrue(any(f.gate == "G1a" for f in findings))


class GateIntegrityTest(unittest.TestCase):
    def test_hash_mismatch_is_rejected(self):
        data = load_valid()
        data["gate_integrity"][0]["hash"] = "sha256:" + "0" * 64
        findings = run(data)
        errors = errors_of(findings)
        self.assertTrue(any(f.gate == "G13" and "mismatch" in f.reason for f in errors))

    def test_missing_runner_file_is_rejected(self):
        data = load_valid()
        data["gate_integrity"][0]["runner"] = "scripts/does_not_exist.py"
        findings = run(data)
        errors = errors_of(findings)
        self.assertTrue(any(f.gate == "G13" and "not found" in f.reason for f in errors))

    def test_correct_hash_passes(self):
        findings = run(load_valid())
        self.assertFalse(any(f.gate == "G13" for f in errors_of(findings)))

    def test_absolute_path_escaping_the_workspace_is_rejected_even_with_the_correct_hash(self):
        """External review, medium severity: an absolute path silently
        discards the workspace_root join entirely (Path("/a") / "/etc/hosts"
        == Path("/etc/hosts") in pathlib), so a gate_integrity entry could
        point anywhere on disk and still pass if its hash happened to
        match. Reproduced with a real file outside the fixture root."""
        import hashlib
        outside = FIXTURE_ROOT.parent / "outside_workspace_secret.py"
        real_hash = "sha256:" + hashlib.sha256(outside.read_bytes()).hexdigest()

        data = load_valid()
        data["gate_integrity"][0] = {"runner": str(outside), "hash": real_hash}
        findings = run(data)
        errors = errors_of(findings)
        self.assertTrue(any("escapes the workspace" in f.reason for f in errors))

    def test_traversal_escaping_the_workspace_is_rejected(self):
        import hashlib
        outside = FIXTURE_ROOT.parent / "outside_workspace_secret.py"
        real_hash = "sha256:" + hashlib.sha256(outside.read_bytes()).hexdigest()

        data = load_valid()
        data["gate_integrity"][0] = {"runner": "../outside_workspace_secret.py", "hash": real_hash}
        findings = run(data)
        errors = errors_of(findings)
        self.assertTrue(any("escapes the workspace" in f.reason for f in errors))


class GlobOverlapUnitTest(unittest.TestCase):
    """Unit tests on the segment-based intersection check itself, since a
    naive 'shared prefix' heuristic would falsely flag genuinely disjoint
    directory trees -- this must be exact for the grammar this schema
    actually uses (literal segments, *, **)."""

    def test_literal_allowed_inside_wildcarded_protected_overlaps(self):
        from validate_work_package import _patterns_can_overlap
        self.assertTrue(_patterns_can_overlap("scripts/dummy_gate.py", "scripts/**"))

    def test_disjoint_subtrees_under_the_same_wildcarded_parent_do_not_overlap(self):
        """The false-positive case a naive prefix comparison gets wrong:
        same static prefix ("crates/"), genuinely different subtrees."""
        from validate_work_package import _patterns_can_overlap
        self.assertFalse(_patterns_can_overlap("crates/*/src/**", "crates/*/specs/**"))

    def test_directory_prefix_without_explicit_star_star_still_overlaps(self):
        from validate_work_package import _patterns_can_overlap
        self.assertTrue(_patterns_can_overlap("crates/scheduler/src/", "crates/*/**"))

    def test_completely_unrelated_paths_do_not_overlap(self):
        from validate_work_package import _patterns_can_overlap
        self.assertFalse(_patterns_can_overlap("crates/scheduler/src/", "docs/*.md"))

    def test_identical_literal_paths_overlap(self):
        from validate_work_package import _patterns_can_overlap
        self.assertTrue(_patterns_can_overlap("Cargo.toml", "Cargo.toml"))


class WriteSetAnchoringTest(unittest.TestCase):
    """External review, high severity: write-set patterns were never
    checked for escaping the workspace -- the write-policy equivalent of
    the gate_integrity path escape fixed in the previous round."""

    def test_traversal_in_allowed_write_set_is_rejected(self):
        data = load_valid()
        data["write_policy"]["allowed_write_set"] = ["../outside-worktree/**"]
        findings = run(data)
        errors = errors_of(findings)
        self.assertTrue(any("not workspace-relative" in f.reason for f in errors), [str(f) for f in errors])

    def test_absolute_path_in_allowed_write_set_is_rejected(self):
        data = load_valid()
        data["write_policy"]["allowed_write_set"] = ["/etc/**"]
        findings = run(data)
        errors = errors_of(findings)
        self.assertTrue(any("not workspace-relative" in f.reason for f in errors), [str(f) for f in errors])

    def test_traversal_in_protected_write_set_is_also_rejected(self):
        data = load_valid()
        data["write_policy"]["protected_write_set"].append("../elsewhere/**")
        findings = run(data)
        errors = errors_of(findings)
        self.assertTrue(any("not workspace-relative" in f.reason for f in errors), [str(f) for f in errors])

    def test_traversal_deeper_in_the_pattern_is_still_rejected(self):
        data = load_valid()
        data["write_policy"]["allowed_write_set"] = ["crates/../../outside/**"]
        findings = run(data)
        errors = errors_of(findings)
        self.assertTrue(any("not workspace-relative" in f.reason for f in errors), [str(f) for f in errors])

    def test_ordinary_workspace_relative_patterns_pass(self):
        findings = run(load_valid())
        self.assertFalse(any("not workspace-relative" in f.reason for f in errors_of(findings)))


class WriteSetDisjointnessTest(unittest.TestCase):
    def test_the_exact_reported_bypass_is_now_rejected(self):
        """External review: allowed=scripts/dummy_gate.py, protected=scripts/**
        reported zero findings under the old literal-string-equality check."""
        data = load_valid()
        data["write_policy"]["allowed_write_set"] = ["scripts/dummy_gate.py"]
        data["write_policy"]["protected_write_set"] = ["scripts/**"]
        findings = run(data)
        errors = errors_of(findings)
        self.assertTrue(any("overlaps protected" in f.reason for f in errors))

    def test_literal_overlap_is_still_rejected(self):
        data = load_valid()
        data["write_policy"]["protected_write_set"].append("crates/scheduler/src/")
        findings = run(data)
        errors = errors_of(findings)
        self.assertTrue(any("overlaps protected" in f.reason for f in errors))

    def test_genuinely_disjoint_write_sets_pass(self):
        findings = run(load_valid())
        self.assertFalse(any(f.gate == "G13" and "overlaps" in f.reason for f in errors_of(findings)))


class TrustedAssumptionResolutionTest(unittest.TestCase):
    def test_dangling_boundary_reference_is_rejected(self):
        data = load_valid()
        data["definition_of_done"]["trusted_assumptions"][0]["assumption_ref"]["boundary_id"] = "no_such_boundary"
        findings = run(data)
        errors = errors_of(findings)
        self.assertTrue(any("does not resolve" in f.reason for f in errors))

    def test_glob_metacharacters_in_boundary_id_are_not_a_wildcard_bypass(self):
        """External review: changing boundary_id to '*' used to resolve
        successfully because it was interpolated straight into
        Path.glob(). Resolution must be by the boundary contract's own
        declared boundary_id field, matched exactly."""
        data = load_valid()
        data["definition_of_done"]["trusted_assumptions"][0]["assumption_ref"]["boundary_id"] = "*"
        findings = run(data)
        errors = errors_of(findings)
        self.assertTrue(any("does not resolve" in f.reason for f in errors))

    def test_wrong_tracking_issue_is_rejected(self):
        data = load_valid()
        data["definition_of_done"]["trusted_assumptions"][0]["assumption_ref"]["tracking_issue"] = "chainlink:999"
        findings = run(data)
        errors = errors_of(findings)
        self.assertTrue(any("no assumption in it matches" in f.reason for f in errors))

    def test_wrong_hash_is_rejected(self):
        data = load_valid()
        data["definition_of_done"]["trusted_assumptions"][0]["assumption_ref"]["assumption_hash"] = "sha256:" + "9" * 64
        findings = run(data)
        errors = errors_of(findings)
        self.assertTrue(any("no assumption in it matches" in f.reason for f in errors))

    def test_ambiguous_boundary_id_across_two_files_is_rejected(self):
        """Both candidates must be genuinely canonical (correct filename,
        flat layout, full G1a validity) to reach the ambiguity check at
        all -- otherwise this would test 'two garbage files' rejection,
        not 'two real, competing boundary contracts' rejection."""
        with tempfile.TemporaryDirectory() as tmp:
            search_root = Path(tmp)
            for sub in ("crate_a", "crate_b"):
                bdir = search_root / sub / "specs" / "_boundaries"
                bdir.mkdir(parents=True)
                (bdir / "scheduler_dispatch__to__task_queue_pop_ready.json").write_text(json.dumps({
                    "schema_version": "1.0",
                    "boundary_id": "scheduler_dispatch__to__task_queue_pop_ready",
                    "caller": {"concept": "Scheduler", "method": "dispatch"},
                    "callee": {"concept": "TaskQueue", "method": "pop_ready"},
                    "callee_guarantees": ["TaskQueue.C003"],
                    "assumptions": [{
                        "boundary_id": "scheduler_dispatch__to__task_queue_pop_ready",
                        "tracking_issue": "chainlink:713",
                        "assumption_hash": "sha256:" + "1" * 64,
                    }],
                    "review": {"reviewer": "example-reviewer", "reviewed_at": "2026-08-30"},
                }))
            findings = run(load_valid(), specs_search_root=search_root)
            errors = errors_of(findings)
            self.assertTrue(any("ambiguously" in f.reason for f in errors), [str(f) for f in errors])

    def test_noncanonical_boundary_placement_is_not_trusted(self):
        """External review, medium severity: a schema-shaped-enough JSON
        file dropped anywhere under a directory literally named
        _boundaries used to resolve successfully -- reproduced with
        junk/not-a-crate/_boundaries/anything.json (wrong filename, and
        missing every other schema-required field)."""
        with tempfile.TemporaryDirectory() as tmp:
            search_root = Path(tmp)
            bdir = search_root / "junk" / "not-a-crate" / "_boundaries"
            bdir.mkdir(parents=True)
            (bdir / "anything.json").write_text(json.dumps({
                "boundary_id": "scheduler_dispatch__to__task_queue_pop_ready",
                "assumptions": [{
                    "boundary_id": "scheduler_dispatch__to__task_queue_pop_ready",
                    "tracking_issue": "chainlink:713",
                    "assumption_hash": "sha256:" + "1" * 64,
                }],
            }))
            findings = run(load_valid(), specs_search_root=search_root)
            errors = errors_of(findings)
            self.assertTrue(any("does not resolve" in f.reason for f in errors), [str(f) for f in errors])

    def test_allowed_boundary_dirs_restricts_resolution_to_declared_crates(self):
        """The canonical fixture boundary is genuinely valid and correctly
        placed, but if it's not one of the *declared* crate boundary
        directories, it must not be trusted -- same anchoring discipline
        as pipeline.py's own dispatch fix."""
        elsewhere = SPECS_SEARCH_ROOT.parent.parent.parent / "not_the_declared_crate" / "specs" / "_boundaries"
        findings = run(load_valid(), allowed_boundary_dirs=[elsewhere])
        errors = errors_of(findings)
        self.assertTrue(any("does not resolve" in f.reason for f in errors), [str(f) for f in errors])

    def test_allowed_boundary_dirs_including_the_real_one_still_resolves(self):
        findings = run(load_valid(), allowed_boundary_dirs=[SPECS_SEARCH_ROOT / "_boundaries"])
        self.assertEqual(errors_of(findings), [])

    def test_no_search_root_is_a_hard_error_not_a_silent_pass(self):
        """External review, high severity: this used to degrade to a
        non-blocking info finding, which let a manifest with real
        trusted_assumptions print OK without the check ever running --
        one of this validator's three claimed mechanical guarantees."""
        findings = run(load_valid(), specs_search_root=None)
        errors = errors_of(findings)
        self.assertTrue(any("no specs_search_root given" in f.reason for f in errors))

    def test_empty_trusted_assumptions_needs_no_search_root(self):
        data = load_valid()
        data["definition_of_done"]["trusted_assumptions"] = []
        findings = run(data, specs_search_root=None)
        self.assertEqual(errors_of(findings), [])


class WitnessMitigationRiskTierTest(unittest.TestCase):
    """plan.md §12/§16.5 (chainlink #36): witness is a typed mitigation
    kind acceptable at risk tier low only, and even there it augments
    rather than replaces the explicit human-risk-acceptance this
    section's own low-tier requirement already needs."""

    def test_low_risk_witness_accepted_with_required_low_tier_acceptance(self):
        data = load_valid()
        entry = data["definition_of_done"]["trusted_assumptions"][0]
        entry["risk"] = "low"
        entry["mitigations"] = [
            {"kind": "witness", "reference": "specs/_witnesses/scheduler_dispatch.json"},
            {"kind": "human-risk-acceptance", "reference": "PROM-SCHED-001"},
        ]
        findings = run(data)
        self.assertEqual(errors_of(findings), [], [str(f) for f in errors_of(findings)])

    def test_low_risk_witness_without_human_risk_acceptance_is_rejected(self):
        """A witness never silently stands in for the explicit human
        acceptance this risk tier already requires -- it must be present
        alongside it, not replaced by it."""
        data = load_valid()
        entry = data["definition_of_done"]["trusted_assumptions"][0]
        entry["risk"] = "low"
        entry["mitigations"] = [
            {"kind": "witness", "reference": "specs/_witnesses/scheduler_dispatch.json"},
        ]
        findings = run(data)
        errors = errors_of(findings)
        self.assertTrue(any("no human-risk-acceptance mitigation" in f.reason for f in errors), [str(f) for f in errors])

    def test_witness_rejected_at_medium(self):
        data = load_valid()
        entry = data["definition_of_done"]["trusted_assumptions"][0]
        entry["risk"] = "medium"
        entry["mitigations"] = [
            {"kind": "witness", "reference": "specs/_witnesses/scheduler_dispatch.json"},
        ]
        findings = run(data)
        errors = errors_of(findings)
        self.assertTrue(any("acceptable at risk tier low only" in f.reason for f in errors), [str(f) for f in errors])

    def test_witness_rejected_at_high_even_alongside_a_test_and_human_risk_acceptance(self):
        data = load_valid()
        entry = data["definition_of_done"]["trusted_assumptions"][0]
        entry["risk"] = "high"
        entry["mitigations"] = [
            {"kind": "witness", "reference": "specs/_witnesses/scheduler_dispatch.json"},
            {"kind": "test", "reference": "tests/scheduler_dispatch_order.rs"},
            {"kind": "human-risk-acceptance", "reference": "PROM-SCHED-001"},
        ]
        findings = run(data)
        errors = errors_of(findings)
        self.assertTrue(any("acceptable at risk tier low only" in f.reason for f in errors), [str(f) for f in errors])

    def test_witness_rejected_at_critical_even_alongside_a_proof(self):
        data = load_valid()
        entry = data["definition_of_done"]["trusted_assumptions"][0]
        entry["risk"] = "critical"
        entry["mitigations"] = [
            {"kind": "witness", "reference": "specs/_witnesses/scheduler_dispatch.json"},
            {"kind": "proof", "reference": "proofs/scheduler_dispatch.lean"},
        ]
        findings = run(data)
        errors = errors_of(findings)
        self.assertTrue(any("acceptable at risk tier low only" in f.reason for f in errors), [str(f) for f in errors])

    def test_non_witness_mitigation_behavior_is_unchanged(self):
        """The canonical fixture's own high-risk assumption (test +
        human-risk-acceptance, no witness) must stay exactly as valid as
        it was before this check existed."""
        findings = run(load_valid())
        self.assertEqual(errors_of(findings), [], [str(f) for f in errors_of(findings)])

    def test_unknown_mitigation_kind_remains_schema_invalid(self):
        data = load_valid()
        entry = data["definition_of_done"]["trusted_assumptions"][0]
        entry["mitigations"] = [
            {"kind": "not-a-real-kind", "reference": "whatever"},
        ]
        findings = run(data)
        errors = errors_of(findings)
        self.assertTrue(any(f.gate == "G1a" for f in errors), [str(f) for f in errors])


class AssumptionRiskTierTest(unittest.TestCase):
    """chainlink #210(c): the full plan.md §12 composition, not just the
    witness-specific slice, is compared against the fixed table stated in
    docs/reliance-policy.template.md."""

    def entry(self, risk: str, mitigations: list[dict]) -> dict:
        data = load_valid()
        assumption = data["definition_of_done"]["trusted_assumptions"][0]
        assumption["risk"] = risk
        assumption["mitigations"] = mitigations
        return data

    def test_high_risk_needs_a_technical_mitigation_beside_human_acceptance(self):
        data = self.entry("high", [
            {"kind": "human-risk-acceptance", "reference": "PROM-SCHED-001"},
        ])
        errors = errors_of(run(data))
        self.assertTrue(any("no technical mitigation" in f.reason for f in errors), [str(f) for f in errors])

    def test_high_risk_with_human_acceptance_and_a_test_passes(self):
        data = self.entry("high", [
            {"kind": "human-risk-acceptance", "reference": "PROM-SCHED-001"},
            {"kind": "test", "reference": "tests/scheduler_dispatch_order.rs"},
        ])
        self.assertEqual(errors_of(run(data)), [])

    def test_critical_risk_needs_human_acceptance_too(self):
        data = self.entry("critical", [
            {"kind": "proof", "reference": "proofs/scheduler_dispatch.lean"},
        ])
        errors = errors_of(run(data))
        self.assertTrue(any("lacks required mitigation kind" in f.reason for f in errors), [str(f) for f in errors])
        self.assertTrue(any("human-risk-acceptance" in f.reason for f in errors), [str(f) for f in errors])

    def test_low_risk_needs_explicit_human_acceptance(self):
        data = self.entry("low", [
            {"kind": "test", "reference": "tests/scheduler_dispatch_order.rs"},
        ])
        errors = errors_of(run(data))
        self.assertTrue(any("lacks required mitigation kind" in f.reason for f in errors), [str(f) for f in errors])

    def test_medium_risk_is_satisfied_by_the_tracked_issue_and_a_declared_mitigation(self):
        data = self.entry("medium", [
            {"kind": "monitor", "reference": "dashboards/scheduler_dispatch"},
        ])
        self.assertEqual(errors_of(run(data)), [])


class StandaloneCliBoundaryDirChoiceTest(unittest.TestCase):
    """External review, medium severity: pipeline.py correctly supplies
    descriptor-derived boundary directories, but validate_work_package.py's
    own standalone main() always passed allowed_boundary_dirs=None,
    reintroducing the 'trusts any schema-valid boundary anywhere' gap
    outside pipeline.py. No prior test exercised main() at all -- these do.

    A first fix added a third, named opt-out flag, --allow-any-crate-boundary.
    A second review round found that flag was the identical trust gap
    behind an explicit switch and it was removed rather than kept as a
    documented escape hatch -- there is no way to skip canonical-crate
    restriction from this CLI, only --descriptor or --allowed-boundary-dir
    to supply it."""

    def _args(self, *extra):
        return [
            str(MANIFEST_PATH),
            "--workspace-root", str(FIXTURE_ROOT),
            "--specs-search-root", str(SPECS_SEARCH_ROOT),
            *extra,
        ]

    def test_neither_flag_is_refused(self):
        import validate_work_package
        rc = validate_work_package.main(self._args())
        self.assertEqual(rc, 2)

    def test_allow_any_crate_boundary_flag_no_longer_exists(self):
        """Confirms the removal, not just that it's undocumented --
        argparse itself must reject it."""
        import validate_work_package
        with self.assertRaises(SystemExit):
            validate_work_package.main(self._args("--allow-any-crate-boundary"))

    def test_junk_boundary_is_rejected_no_matter_what_flags_are_passed(self):
        """The actual end-to-end reproduction: a fully valid, correctly-
        named boundary under a non-crate path must be refused regardless
        of which of the two remaining (legitimate) flag choices is used --
        there is no longer a third choice that would let it through."""
        import validate_work_package
        with tempfile.TemporaryDirectory() as tmp:
            junk_dir = Path(tmp) / "junk" / "not-a-crate" / "_boundaries"
            junk_dir.mkdir(parents=True)
            (junk_dir / "scheduler_dispatch__to__task_queue_pop_ready.json").write_text(json.dumps({
                "schema_version": "1.0",
                "boundary_id": "scheduler_dispatch__to__task_queue_pop_ready",
                "caller": {"concept": "Scheduler", "method": "dispatch"},
                "callee": {"concept": "TaskQueue", "method": "pop_ready"},
                "callee_guarantees": ["TaskQueue.C003"],
                "assumptions": [{
                    "boundary_id": "scheduler_dispatch__to__task_queue_pop_ready",
                    "tracking_issue": "chainlink:713",
                    "assumption_hash": "sha256:" + "1" * 64,
                }],
                "review": {"reviewer": "x", "reviewed_at": "2026-08-31"},
            }))
            args = [
                str(MANIFEST_PATH),
                "--workspace-root", str(FIXTURE_ROOT),
                "--specs-search-root", str(tmp),
                "--allowed-boundary-dir", str(SPECS_SEARCH_ROOT / "_boundaries"),
            ]
            rc = validate_work_package.main(args)
            self.assertEqual(rc, 1)

    def test_explicit_allowed_boundary_dir_passes(self):
        import validate_work_package
        rc = validate_work_package.main(
            self._args("--allowed-boundary-dir", str(SPECS_SEARCH_ROOT / "_boundaries"))
        )
        self.assertEqual(rc, 0)

    def test_explicit_allowed_boundary_dir_excluding_the_real_one_fails(self):
        import validate_work_package
        with tempfile.TemporaryDirectory() as elsewhere:
            rc = validate_work_package.main(self._args("--allowed-boundary-dir", elsewhere))
            self.assertEqual(rc, 1)

    def test_descriptor_flag_derives_dirs_and_passes(self):
        import validate_work_package
        rc = validate_work_package.main(
            self._args("--descriptor", str(FIXTURE_ROOT / "project-descriptor.json"))
        )
        self.assertEqual(rc, 0)

    def test_descriptor_and_allowed_boundary_dir_together_is_refused(self):
        import validate_work_package
        rc = validate_work_package.main(
            self._args(
                "--descriptor", str(FIXTURE_ROOT / "project-descriptor.json"),
                "--allowed-boundary-dir", str(SPECS_SEARCH_ROOT / "_boundaries"),
            )
        )
        self.assertEqual(rc, 2)


class WitnessRendererIntegrityTest(unittest.TestCase):
    """chainlink #35: the witness renderer implementation
    (scripts/witness_renderer.py, scripts/xml_escape.py) must have its
    own gate_integrity entry, be covered by protected_write_set, and
    never be covered by allowed_write_set -- all G13 pre-flight,
    unconditional for every manifest."""

    def test_valid_manifest_has_both_renderer_paths_pinned_and_protected(self):
        findings = run(load_valid())
        self.assertFalse(any("witness renderer" in f.reason for f in errors_of(findings)), [str(f) for f in findings])

    def test_missing_renderer_gate_integrity_entry_is_rejected(self):
        data = load_valid()
        data["gate_integrity"] = [
            e for e in data["gate_integrity"] if e["runner"] != "scripts/witness_renderer.py"
        ]
        findings = run(data)
        errors = errors_of(findings)
        self.assertTrue(
            any(
                f.gate == "G13" and "missing a required entry" in f.reason and "witness_renderer.py" in f.reason
                for f in errors
            ),
            [str(f) for f in errors],
        )

    def test_missing_xml_escape_helper_entry_is_rejected(self):
        """The transitive helper must be pinned too -- witness_renderer.py
        imports it directly for its own text escaping, so a
        modification there can change rendered evidence without
        touching witness_renderer.py's own hash."""
        data = load_valid()
        data["gate_integrity"] = [e for e in data["gate_integrity"] if e["runner"] != "scripts/xml_escape.py"]
        findings = run(data)
        errors = errors_of(findings)
        self.assertTrue(
            any(
                f.gate == "G13" and "missing a required entry" in f.reason and "xml_escape.py" in f.reason
                for f in errors
            ),
            [str(f) for f in errors],
        )

    def test_renderer_hash_drift_is_rejected(self):
        data = load_valid()
        for entry in data["gate_integrity"]:
            if entry["runner"] == "scripts/witness_renderer.py":
                entry["hash"] = "sha256:" + "0" * 64
        findings = run(data)
        errors = errors_of(findings)
        self.assertTrue(
            any(f.gate == "G13" and "hash mismatch" in f.reason and "witness_renderer.py" in f.reason for f in errors),
            [str(f) for f in errors],
        )

    def test_renderer_path_escaping_the_workspace_is_rejected(self):
        data = load_valid()
        for entry in data["gate_integrity"]:
            if entry["runner"] == "scripts/witness_renderer.py":
                entry["runner"] = "../outside_workspace_secret.py"
        findings = run(data)
        errors = errors_of(findings)
        self.assertTrue(any("escapes the workspace" in f.reason for f in errors), [str(f) for f in errors])

    def test_renderer_not_covered_by_protected_write_set_is_rejected(self):
        data = load_valid()
        data["write_policy"]["protected_write_set"] = [
            p for p in data["write_policy"]["protected_write_set"] if p != "scripts/**"
        ]
        findings = run(data)
        errors = errors_of(findings)
        self.assertTrue(
            any(
                f.gate == "G13" and "not covered by protected_write_set" in f.reason
                and "witness_renderer.py" in f.reason
                for f in errors
            ),
            [str(f) for f in errors],
        )

    def test_renderer_covered_by_allowed_write_set_is_rejected(self):
        data = load_valid()
        data["write_policy"]["allowed_write_set"] = list(data["write_policy"]["allowed_write_set"]) + [
            "scripts/witness_renderer.py"
        ]
        findings = run(data)
        errors = errors_of(findings)
        self.assertTrue(
            any(
                f.gate == "G13" and "covered by allowed_write_set" in f.reason
                and "witness_renderer.py" in f.reason
                for f in errors
            ),
            [str(f) for f in errors],
        )

    def test_a_broad_protected_pattern_genuinely_proven_to_cover_the_renderer_passes(self):
        """'scripts/**' must satisfy coverage because the real
        glob-overlap engine proves it does -- not because the pattern
        merely looks broad. The canonical fixture already relies on
        this; this test names the guarantee directly."""
        from validate_work_package import _patterns_can_overlap
        self.assertTrue(_patterns_can_overlap("scripts/**", "scripts/witness_renderer.py"))
        self.assertTrue(_patterns_can_overlap("scripts/**", "scripts/xml_escape.py"))


class InitShipsRendererScriptsTest(unittest.TestCase):
    """chainlink #84 -- the date-creusot pilot's Stage 7 blocker,
    reproduced end to end through the shipped CLI.

    G13 requires a `gate_integrity` entry for EACH of
    `scripts/witness_renderer.py` and `scripts/xml_escape.py` whose
    runner resolves to a real file inside the workspace --
    `check_witness_renderer_integrity` is unconditional for every
    manifest and project-agnostic (plan.md §16.5, chainlink #35). v1.0's
    `init` installed neither file, so no pilot root had a `scripts/`
    directory at all and the check could only ever report
    `gate_integrity runner not found` for both paths -- with no shipped
    command able to create them (the pilot pinned placeholder zero
    hashes instead, documented rather than satisfied, because
    fabricating a renderer would launder a fake pass through the very
    gate meant to protect it).

    The fixture workspace is copied and its two renderer stand-ins
    removed: that is exactly the pre-fix state. The fixture's OTHER
    pinned gate (`scripts/dummy_gate.py`) is left in place as a control
    -- it must keep validating in both runs, so a pass proves the fix is
    about the two missing files rather than about the check going quiet."""

    RENDERERS = tuple(validate_work_package.WITNESS_RENDERER_INTEGRITY_PATHS)

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmp.name).resolve() / "wp"
        shutil.copytree(FIXTURE_ROOT, self.workspace)
        # A v1.0-initialized workspace: the renderer scripts were never
        # installed. scripts/dummy_gate.py stays -- it is pinned by the
        # same manifest and is NOT part of this issue.
        for rel in self.RENDERERS:
            (self.workspace / rel).unlink()
        self.manifest_path = self.workspace / "ci" / "manifest" / "WP-SCHED-001.json"

    def tearDown(self):
        self._tmp.cleanup()

    def _manifest(self) -> dict:
        """The fixture manifest with the two renderer entries pinned to
        the product's own implementation -- the bytes `init` installs
        byte-identically, which is what a Stage 7 manifest generator
        would record once the files exist."""
        data = json.loads(self.manifest_path.read_text())
        for entry in data["gate_integrity"]:
            if entry["runner"] in self.RENDERERS:
                entry["hash"] = "sha256:" + hashlib.sha256((ROOT / entry["runner"]).read_bytes()).hexdigest()
        return data

    def _write_manifest(self, data: dict) -> None:
        self.manifest_path.write_text(json.dumps(data, indent=2) + "\n")

    def _run_cli(self) -> tuple[int, str]:
        out = io.StringIO()
        with redirect_stdout(out):
            code = pipeline.main(
                ["--workspace", str(self.workspace), "validate-work-package", str(self.manifest_path)]
            )
        return code, out.getvalue()

    def test_before_init_both_required_runners_are_missing_and_the_control_gate_still_validates(self):
        """The issue's exact symptom: exit 1, two `runner not found`
        findings naming the renderer paths -- and only those two, since
        the control gate resolves fine."""
        self._write_manifest(self._manifest())
        code, out = self._run_cli()
        self.assertEqual(code, 1, out)
        self.assertIn("gate_integrity runner not found: scripts/witness_renderer.py", out)
        self.assertIn("gate_integrity runner not found: scripts/xml_escape.py", out)
        self.assertNotIn("dummy_gate", out)

    def test_init_installs_the_real_implementation_and_the_same_manifest_then_passes(self):
        """Same manifest, one `init` later: the runners resolve to the
        product's own bytes, so every pinned hash verifies and Stage 7
        reaches a clean exit 0."""
        self._write_manifest(self._manifest())
        code, out = self._run_cli()
        self.assertEqual(code, 1, out)  # precondition: the issue is reproduced

        init_out = io.StringIO()
        with redirect_stdout(init_out):
            init_code = pipeline.main(
                ["--workspace", str(self.workspace), "init", "--mode", "greenfield", "--name", "wp-fixture"]
            )
        self.assertEqual(init_code, 0, init_out.getvalue())

        for rel in self.RENDERERS:
            target = self.workspace / rel
            self.assertTrue(target.is_file(), rel)
            # the REAL implementation, byte-identical to the product's
            # own -- a stand-in here would defeat the point of pinning it
            self.assertEqual(target.read_bytes(), (ROOT / rel).read_bytes(), rel)

        code, out = self._run_cli()
        self.assertEqual(code, 0, out)
        self.assertIn("OK: work package manifest passes G1a and §10.1 checks", out)


class StandaloneBadPathTest(unittest.TestCase):
    """chainlink #83 (date-ligature-030): the standalone CLI carried the
    exact defect the pipeline one did -- the path argument went straight
    to pathlib, so a missing path or a directory escaped as a raw
    FileNotFoundError/IsADirectoryError traceback (exit code already 1,
    but nothing naming the argument or the expectation).

    The path is checked before the --descriptor/--allowed-boundary-dir
    requirement below it, so the message names the argument the user
    actually typed even when the flags are absent too."""

    def _main(self, *args):
        import validate_work_package
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = validate_work_package.main(list(args))
        return rc, out.getvalue(), err.getvalue()

    def test_missing_manifest_is_one_clean_line_and_exit_1(self):
        rc, out, err = self._main("/tmp/nonexistent-wp.json")
        self.assertEqual(rc, 1)
        self.assertEqual(
            err.splitlines()[0],
            "error: manifest not found: /tmp/nonexistent-wp.json",
        )
        self.assertIn("next action (human-decision)", err)
        self.assertIn("generate-work-package --plan", err)
        self.assertIn("authorize-write", err)
        self.assertIn("--path /tmp/nonexistent-wp.json", err)
        self.assertNotIn("Traceback", out + err)

    def test_directory_argument_is_one_clean_line_and_exit_1(self):
        rc, out, err = self._main("/tmp")
        self.assertEqual(rc, 1)
        self.assertEqual(err.strip(), "error: manifest path is a directory, expected a file: /tmp")
        self.assertNotIn("Traceback", out + err)

    def test_pipeline_missing_manifest_routes_to_the_generator(self):
        import pipeline

        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = pipeline.main(
                ["--workspace", ".", "validate-work-package", "/tmp/nonexistent-wp.json"]
            )
        self.assertEqual(rc, 1)
        self.assertEqual(
            err.getvalue().splitlines()[0],
            "error: manifest not found: /tmp/nonexistent-wp.json",
        )
        self.assertIn("next action (human-decision)", err.getvalue())
        self.assertIn("generate-work-package --plan", err.getvalue())
        self.assertIn("--path /tmp/nonexistent-wp.json", err.getvalue())

    def test_missing_descriptor_is_one_clean_line_and_exit_2(self):
        """Same defect class on the same command (chainlink #83): an
        unreadable --descriptor target used to traceback too. Exit 2,
        matching validate_promotion_receipt's own unreadable-descriptor
        handling (invalid input, per docs/exit-code-contract.md)."""
        rc, out, err = self._main(
            str(MANIFEST_PATH),
            "--workspace-root", str(FIXTURE_ROOT),
            "--specs-search-root", str(SPECS_SEARCH_ROOT),
            "--descriptor", "/tmp/nonexistent-descriptor.json",
        )
        self.assertEqual(rc, 2)
        self.assertTrue(
            err.startswith("error: cannot read project descriptor /tmp/nonexistent-descriptor.json:"),
            err,
        )
        self.assertNotIn("Traceback", out + err)

    def test_valid_manifest_still_validates(self):
        rc, out, err = self._main(
            str(MANIFEST_PATH),
            "--workspace-root", str(FIXTURE_ROOT),
            "--specs-search-root", str(SPECS_SEARCH_ROOT),
            "--allowed-boundary-dir", str(SPECS_SEARCH_ROOT / "_boundaries"),
        )
        self.assertEqual(rc, 0, out + err)


if __name__ == "__main__":
    unittest.main()
