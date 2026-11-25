import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from validate_interaction import (  # noqa: E402
    compute_eligibility,
    count_discovered,
    find_interaction_files,
    load_interactions_by_id,
    load_validator,
    load_draft_validator,
    main,
    validate,
    validate_crate,
    validate_data,
    validate_draft_data,
)

INTERACTION_PATH = Path("crates/scheduler/specs/_interactions/I-SCHED-TQ-001.json")


def load_valid_reliance() -> dict:
    return {
        "obligation_id": "TaskQueue.C003",
        "required_assurance": {
            "required_claims": ["postcondition-holds"],
            "accepted_evidence_kinds": ["creusot-deductive-check"],
            "minimum_scope": {"input_domain": "queue_len_le_8", "feature_set": "default"},
            "trust_policy": {"assumptions_allowed": []},
        },
    }


def load_valid() -> dict:
    """A complete, boundary-required interaction -- includes a reliance
    since G2++ (plan.md gate table §12) requires at least one for any
    boundary-required edge. Tests that specifically need eligibility
    inform/ignore or an omitted/empty reliances set override those
    fields explicitly."""
    return {
        "schema_version": "1.0",
        "interaction_id": "I-SCHED-TQ-001",
        "caller": {"concept": "Scheduler", "method": "dispatch"},
        "callee": {"concept": "TaskQueue", "method": "pop_ready"},
        "edge_class": ["stateful", "cross-verifier"],
        "eligibility": "boundary-required",
        "rationale": "dispatch's postcondition depends on pop_ready's return discipline",
        "evidence_links": ["E-0143"],
        "reliances": [load_valid_reliance()],
        "protocol_class": "pairwise",
        "realization": {
            "requirement": "required",
            "config_scope": {
                "target": "x86_64-unknown-linux-gnu",
                "features": ["default"],
                "cfg": [],
            },
        },
        "review": {"reviewer": "alice", "reviewed_at": "2026-08-30"},
    }


_AUTO = "auto"


def run(
    data: dict,
    path: Path = INTERACTION_PATH,
    valid_debt_interaction_ids: set[str] | None = None,
    covering_boundary_edges=_AUTO,
    valid_exemption_interaction_ids: set[str] | None = _AUTO,
    evidence_ids: set[str] | None | str = _AUTO,
    block_ungrounded_obligations: bool = False,
):
    """`covering_boundary_edges` defaults to the edge implied by `data`'s
    own caller/callee, and `valid_exemption_interaction_ids` defaults to
    empty (real-but-unused, not "not checked") -- R2 (chainlink #46) is
    orthogonal to almost everything else this file tests (naming, G1a
    schema, realization, reliance assurance, G2++), so satisfying it via
    the boundary side automatically keeps every test that isn't
    specifically about R2 unaffected. check_r2_coverage's "not checked"
    info note fires if EITHER coverage source is None, so both defaults
    must be real (non-None) values for that to stay silent. Pass an
    explicit value (including None, to test the not-checked info note,
    or an empty/mismatched set, to test the fail-closed rejection) to
    override either one."""
    if covering_boundary_edges == _AUTO:
        caller = data.get("caller") or {}
        callee = data.get("callee") or {}
        covering_boundary_edges = {
            (caller.get("concept"), caller.get("method"), callee.get("concept"), callee.get("method"))
        }
    if valid_exemption_interaction_ids == _AUTO:
        valid_exemption_interaction_ids = set()
    if evidence_ids == _AUTO:
        evidence_ids = {"E-0143"}
    return validate_data(
        path, data, load_validator(), valid_debt_interaction_ids, covering_boundary_edges,
        valid_exemption_interaction_ids, evidence_ids, block_ungrounded_obligations,
    )


class ComputeEligibilityTest(unittest.TestCase):
    """plan.md §5.2's table, checked directly: boundary-required wins over
    inform, which wins over ignore, when an edge carries more than one class."""

    def test_each_boundary_required_class_alone(self):
        for cls in [
            "cross-verifier", "cross-crate-public-api", "stateful",
            "error-panic-boundary", "ownership-transfer", "numeric-domain-boundary",
        ]:
            self.assertEqual(compute_eligibility([cls]), "boundary-required", cls)

    def test_each_inform_class_alone(self):
        for cls in ["pure-data-type-reference", "import-only"]:
            self.assertEqual(compute_eligibility([cls]), "inform", cls)

    def test_each_ignore_class_alone(self):
        for cls in ["marker-type", "phantom-type"]:
            self.assertEqual(compute_eligibility([cls]), "ignore", cls)

    def test_boundary_required_wins_over_inform_and_ignore(self):
        self.assertEqual(
            compute_eligibility(["marker-type", "pure-data-type-reference", "stateful"]),
            "boundary-required",
        )

    def test_inform_wins_over_ignore(self):
        self.assertEqual(compute_eligibility(["marker-type", "import-only"]), "inform")


class ValidInteractionTest(unittest.TestCase):
    def test_valid_boundary_required_has_no_findings(self):
        findings = run(load_valid())
        self.assertEqual(findings, [], [str(f) for f in findings])

    def test_valid_inform_has_no_findings(self):
        data = load_valid()
        data["interaction_id"] = "I-SCHED-TQ-002"
        data["edge_class"] = ["pure-data-type-reference"]
        data["eligibility"] = "inform"
        findings = run(data, path=Path("crates/scheduler/specs/_interactions/I-SCHED-TQ-002.json"))
        self.assertEqual(findings, [], [str(f) for f in findings])

    def test_valid_ignore_has_no_findings(self):
        data = load_valid()
        data["interaction_id"] = "I-SCHED-TQ-003"
        data["edge_class"] = ["marker-type"]
        data["eligibility"] = "ignore"
        findings = run(data, path=Path("crates/scheduler/specs/_interactions/I-SCHED-TQ-003.json"))
        self.assertEqual(findings, [], [str(f) for f in findings])


class EvidenceLinkResolutionTest(unittest.TestCase):
    def test_dangling_evidence_link_is_a_g4_error(self):
        findings = run(load_valid(), evidence_ids=set())
        g4 = [finding for finding in findings if finding.gate == "G4"]
        self.assertEqual(len(g4), 1)
        self.assertEqual(g4[0].severity, "error")
        self.assertIn("no valid workspace evidence record", g4[0].reason)

    def test_link_to_a_valid_evidence_id_passes(self):
        self.assertEqual(run(load_valid(), evidence_ids={"E-0143"}), [])

    def test_missing_evidence_context_is_visible_as_info(self):
        findings = run(load_valid(), evidence_ids=None)
        info_findings = [finding for finding in findings if finding.severity == "info"]
        self.assertEqual({finding.gate for finding in info_findings}, {"G4", "G5"})
        self.assertTrue(all("no workspace evidence context" in finding.reason for finding in info_findings))


class G5GroundingTest(unittest.TestCase):
    def test_reliance_without_resolvable_evidence_warns(self):
        data = load_valid()
        data["evidence_links"] = []

        findings = run(data)

        g5 = [finding for finding in findings if finding.gate == "G5"]
        self.assertEqual(len(g5), 1)
        self.assertEqual(g5[0].severity, "warning")
        self.assertIn("TaskQueue.C003", g5[0].reason)

    def test_reliance_without_resolvable_evidence_blocks_promotion_mode(self):
        data = load_valid()
        data["evidence_links"] = ["E-999"]

        findings = run(data, evidence_ids=set(), block_ungrounded_obligations=True)

        g5 = [finding for finding in findings if finding.gate == "G5"]
        self.assertEqual(len(g5), 1)
        self.assertEqual(g5[0].severity, "error")

    def test_valid_link_grounds_all_reliances_declared_by_the_interaction(self):
        data = load_valid()
        data["reliances"].append({
            **load_valid_reliance(),
            "obligation_id": "Scheduler.C001",
        })

        findings = run(data, evidence_ids={"E-0143"})

        self.assertFalse([finding for finding in findings if finding.gate == "G5"])

    def test_draft_warns_when_reliance_has_no_evidence_link(self):
        data = load_valid()
        data.pop("review")
        data["evidence_links"] = []

        findings = validate_draft_data(
            INTERACTION_PATH, data, load_draft_validator(), evidence_ids=set()
        )

        g5 = [finding for finding in findings if finding.gate == "G5"]
        self.assertEqual(len(g5), 1)
        self.assertEqual(g5[0].severity, "warning")

    def test_draft_rejects_a_dangling_evidence_link_when_workspace_context_exists(self):
        data = load_valid()
        data.pop("review")
        findings = validate_draft_data(
            INTERACTION_PATH, data, load_draft_validator(), evidence_ids=set()
        )
        g4 = [finding for finding in findings if finding.gate == "G4"]
        self.assertEqual(len(g4), 1)
        self.assertEqual(g4[0].severity, "error")
        self.assertIn("E-0143", g4[0].reason)

    def test_draft_accepts_a_valid_evidence_link(self):
        data = load_valid()
        data.pop("review")
        findings = validate_draft_data(
            INTERACTION_PATH, data, load_draft_validator(), evidence_ids={"E-0143"}
        )
        self.assertFalse([finding for finding in findings if finding.gate == "G4"], [str(f) for f in findings])


class VerifierPolicyValidationTest(unittest.TestCase):
    """Chainlink #151: descriptor policy governs which verifier evidence a
    callee reliance can require. Cross-verifier composition remains a G14
    closure decision, while explicitly declared supporting evidence remains
    admissible at the interaction boundary."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.tmp.name)
        self.specs = self.workspace / "crates" / "scheduler" / "specs"
        self.interactions = self.specs / "_interactions"
        self.interactions.mkdir(parents=True)
        spec = json.loads((ROOT / "tests/fixtures/boundary_contracts/valid_crate/specs/task_queue.json").read_text())
        scheduler = {**spec, "concept": "Scheduler", "cluster": "caller-cluster"}
        task_queue = {**spec, "concept": "TaskQueue", "cluster": "callee-cluster"}
        (self.specs / "scheduler.json").write_text(json.dumps(scheduler))
        (self.specs / "task_queue.json").write_text(json.dumps(task_queue))
        self.path = self.interactions / "I-SCHED-TQ-001.json"

    def tearDown(self):
        self.tmp.cleanup()

    def descriptor(self, policy):
        return {
            "crates": [{"crate_dir": "crates/scheduler", "specs_search_root": "crates/scheduler/specs"}],
            "verifier_policy": policy,
        }

    def validate(self, data, policy):
        return validate_data(
            self.path,
            data,
            load_validator(),
            {data["interaction_id"]},
            {("Scheduler", "dispatch", "TaskQueue", "pop_ready")},
            set(),
            {"E-0143"},
            workspace_root=self.workspace,
            descriptor=self.descriptor(policy),
        )

    def test_rejects_reliance_that_omits_and_disallows_the_cluster_owner(self):
        data = load_valid()
        for concept in ("Scheduler", "TaskQueue"):
            path = self.specs / ("scheduler.json" if concept == "Scheduler" else "task_queue.json")
            spec = json.loads(path.read_text())
            spec["verifier"] = "kani"
            path.write_text(json.dumps(spec))

        findings = self.validate(data, {"default": "kani"})
        policy = [finding for finding in findings if finding.gate == "G2-policy"]
        self.assertEqual(len(policy), 2, [str(finding) for finding in findings])
        self.assertTrue(any("not produced" in finding.reason for finding in policy))
        self.assertTrue(any("omits owning verifier evidence kind 'kani-bounded-model-check'" in finding.reason for finding in policy))

    def test_accepts_declared_supporting_evidence_and_surfaces_g14_ceiling(self):
        caller = json.loads((self.specs / "scheduler.json").read_text())
        caller["verifier"] = "creusot"
        (self.specs / "scheduler.json").write_text(json.dumps(caller))
        data = load_valid()
        data["reliances"][0]["required_assurance"]["accepted_evidence_kinds"] = [
            "kani-bounded-model-check", "creusot-deductive-check"
        ]

        findings = self.validate(data, {
            "default": "kani",
            "clusters": {"caller-cluster": "creusot"},
            "supporting": ["creusot"],
        })
        errors = [finding for finding in findings if finding.severity == "error"]
        warnings = [finding for finding in findings if finding.severity == "warning"]
        self.assertEqual(errors, [], [str(finding) for finding in errors])
        self.assertTrue(any("CG1 limits" in finding.reason and "harness-tested" in finding.reason for finding in warnings))

    def test_default_change_does_not_invalidate_unrelated_interaction(self):
        data = load_valid()
        data["edge_class"] = ["import-only"]
        data["eligibility"] = "inform"
        data.pop("reliances")

        findings = self.validate(data, {"default": "kani"})
        self.assertFalse([finding for finding in findings if finding.gate == "G2-policy"], [str(f) for f in findings])

    def test_draft_boundary_enforces_policy_before_staging(self):
        data = load_valid()
        data.pop("review")
        for concept in ("Scheduler", "TaskQueue"):
            path = self.specs / ("scheduler.json" if concept == "Scheduler" else "task_queue.json")
            spec = json.loads(path.read_text())
            spec["verifier"] = "kani"
            path.write_text(json.dumps(spec))

        findings = validate_draft_data(
            self.path,
            data,
            load_draft_validator(),
            {"E-0143"},
            workspace_root=self.workspace,
            descriptor=self.descriptor({"default": "kani"}),
        )
        self.assertTrue(any(f.gate == "G2-policy" and "omits owning verifier" in f.reason for f in findings), [str(f) for f in findings])

class G1aFailureTest(unittest.TestCase):
    def test_missing_required_field_is_rejected(self):
        data = load_valid()
        del data["rationale"]
        findings = run(data)
        self.assertTrue(any(f.gate == "G1a" for f in findings))

    def test_unknown_edge_class_is_rejected(self):
        data = load_valid()
        data["edge_class"] = ["not-a-real-class"]
        findings = run(data)
        self.assertTrue(any(f.gate == "G1a" for f in findings))

    def test_empty_edge_class_is_rejected(self):
        data = load_valid()
        data["edge_class"] = []
        findings = run(data)
        self.assertTrue(any(f.gate == "G1a" for f in findings))

    def test_bad_eligibility_enum_value_is_rejected(self):
        data = load_valid()
        data["eligibility"] = "sometimes"
        findings = run(data)
        self.assertTrue(any(f.gate == "G1a" for f in findings))


class NamingTest(unittest.TestCase):
    def test_filename_stem_mismatch_is_rejected(self):
        data = load_valid()
        findings = run(data, path=Path("crates/scheduler/specs/_interactions/wrong-name.json"))
        self.assertTrue(
            any("does not match interaction_id" in f.reason for f in findings), [str(f) for f in findings]
        )

    def test_nested_under_interactions_dir_is_rejected(self):
        data = load_valid()
        findings = run(data, path=Path("crates/scheduler/specs/_interactions/nested/I-SCHED-TQ-001.json"))
        self.assertTrue(any("not flat" in f.reason for f in findings), [str(f) for f in findings])

    def test_non_json_suffix_is_rejected(self):
        """External review, high severity: check_naming never checked the
        file suffix, so a schema-valid interaction at I-SCHED-TQ-001.yaml
        produced zero findings."""
        data = load_valid()
        findings = run(data, path=Path("crates/scheduler/specs/_interactions/I-SCHED-TQ-001.yaml"))
        self.assertTrue(any("must be a .json file" in f.reason for f in findings), [str(f) for f in findings])


class ComputedEligibilityMismatchTest(unittest.TestCase):
    def test_understated_eligibility_is_rejected(self):
        """plan.md §5.2: 'a proposing model cannot mark a stateful
        cross-verifier edge ignore.'"""
        data = load_valid()
        data["eligibility"] = "ignore"
        findings = run(data)
        self.assertTrue(
            any("does not match the value computed" in f.reason for f in findings), [str(f) for f in findings]
        )

    def test_overstated_eligibility_is_also_rejected(self):
        """Disagreement is rejected in both directions, not just under-claiming."""
        data = load_valid()
        data["edge_class"] = ["marker-type"]
        data["eligibility"] = "boundary-required"
        findings = run(data)
        self.assertTrue(
            any("does not match the value computed" in f.reason for f in findings), [str(f) for f in findings]
        )


class ProtocolClassTest(unittest.TestCase):
    """#19: protocol_class (plan.md §5.3), required on every interaction
    like realization -- 'non-pairwise classes require...' presupposes
    every interaction always has a protocol_class to check."""

    def test_valid_protocol_class_has_no_findings(self):
        findings = run(load_valid())
        self.assertEqual(findings, [], [str(f) for f in findings])

    def test_missing_protocol_class_is_rejected(self):
        data = load_valid()
        del data["protocol_class"]
        findings = run(data)
        self.assertTrue(any(f.gate == "G1a" for f in findings))

    def test_missing_protocol_class_is_rejected_for_inform_edges_too(self):
        data = load_valid()
        del data["protocol_class"]
        data["edge_class"] = ["pure-data-type-reference"]
        data["eligibility"] = "inform"
        findings = run(data)
        self.assertTrue(any(f.gate == "G1a" for f in findings))

    def test_non_pairwise_is_a_valid_value(self):
        """Decoupled from G15 coverage: supplies a covering
        valid_debt_interaction_ids set so this test proves the enum value
        itself is schema-valid, not incidentally exercising G15 (see
        G15ProtocolCoverageTest below for that)."""
        data = load_valid()
        data["protocol_class"] = "non-pairwise"
        findings = run(data, valid_debt_interaction_ids={data["interaction_id"]})
        self.assertEqual(findings, [], [str(f) for f in findings])

    def test_bad_protocol_class_enum_value_is_rejected(self):
        data = load_valid()
        data["protocol_class"] = "sometimes"
        findings = run(data)
        self.assertTrue(any(f.gate == "G1a" for f in findings))


class G15ProtocolCoverageTest(unittest.TestCase):
    """plan.md gate table §12: G15 -- 'non-pairwise protocol without
    artifact or valid debt record' blocks promotion. External review,
    high severity: this was previously deferred entirely (assigned to
    chainlink #21, which is only the I-schema milestone gate, not an
    implementer) -- a non-pairwise interaction with zero coverage
    produced zero findings. Reproduced directly then fixed."""

    def test_non_pairwise_with_no_coverage_set_supplied_is_an_info_note_not_a_failure(self):
        """valid_debt_interaction_ids=None (the default) means 'not
        checked in this context' -- a visible info note, not a silent
        pass and not an incorrect hard failure."""
        data = load_valid()
        data["protocol_class"] = "non-pairwise"
        findings = run(data)
        self.assertFalse(any(f.gate == "G15" and f.severity == "error" for f in findings))
        self.assertTrue(any(f.gate == "G15" and f.severity == "info" for f in findings))

    def test_non_pairwise_with_empty_coverage_set_is_rejected(self):
        """The fail-closed case: a real (non-None) but empty coverage
        set -- e.g. a crate with no protocol-debt records at all --
        rejects every non-pairwise interaction."""
        data = load_valid()
        data["protocol_class"] = "non-pairwise"
        findings = run(data, valid_debt_interaction_ids=set())
        self.assertTrue(
            any(f.gate == "G15" and f.severity == "error" for f in findings), [str(f) for f in findings]
        )

    def test_non_pairwise_with_a_different_covered_id_is_rejected(self):
        """A coverage set that's non-empty but doesn't include THIS
        interaction's own id still rejects it."""
        data = load_valid()
        data["protocol_class"] = "non-pairwise"
        findings = run(data, valid_debt_interaction_ids={"I-SOME-OTHER-INTERACTION"})
        self.assertTrue(any(f.gate == "G15" and f.severity == "error" for f in findings))

    def test_non_pairwise_with_matching_coverage_is_accepted(self):
        data = load_valid()
        data["protocol_class"] = "non-pairwise"
        findings = run(data, valid_debt_interaction_ids={data["interaction_id"]})
        self.assertEqual(findings, [], [str(f) for f in findings])

    def test_pairwise_is_exempt_regardless_of_coverage(self):
        data = load_valid()
        self.assertEqual(data["protocol_class"], "pairwise")
        findings = run(data, valid_debt_interaction_ids=set())
        self.assertFalse(any(f.gate == "G15" for f in findings))


class R2CoverageTest(unittest.TestCase):
    """plan.md gate table §12: R2 -- 'eligible I edge with no boundary
    and no reviewed exemption' blocks promotion, 'block by edge class'.
    Chainlink #46. Structurally mirrors G15ProtocolCoverageTest above,
    per plan.md §11's own note that the two checks are structurally
    identical."""

    def test_boundary_required_with_no_context_supplied_is_an_info_note_not_a_failure(self):
        """Both coverage sources None (the standalone single-directory
        CLI's own default) means 'not checked in this context' -- a
        visible info note, not a silent pass and not an incorrect hard
        failure."""
        data = load_valid()
        findings = run(data, covering_boundary_edges=None, valid_exemption_interaction_ids=None)
        self.assertFalse(any(f.gate == "R2" and f.severity == "error" for f in findings))
        self.assertTrue(any(f.gate == "R2" and f.severity == "info" for f in findings))

    def test_boundary_required_with_empty_coverage_is_rejected(self):
        """The fail-closed case: real (non-None) but empty coverage on
        both sides -- e.g. a crate with no boundaries or exemptions at
        all -- rejects every boundary-required interaction."""
        data = load_valid()
        findings = run(data, covering_boundary_edges=set(), valid_exemption_interaction_ids=set())
        self.assertTrue(any(f.gate == "R2" and f.severity == "error" for f in findings), [str(f) for f in findings])

    def test_boundary_required_covered_by_matching_boundary_edge_is_accepted(self):
        data = load_valid()
        edge = ("Scheduler", "dispatch", "TaskQueue", "pop_ready")
        findings = run(data, covering_boundary_edges={edge}, valid_exemption_interaction_ids=set())
        self.assertFalse(any(f.gate == "R2" for f in findings), [str(f) for f in findings])

    def test_boundary_required_with_a_different_boundary_edge_is_rejected(self):
        """A non-empty boundary coverage set that doesn't include THIS
        interaction's own edge still rejects it."""
        data = load_valid()
        other_edge = ("SomeOther", "method_a", "SomeOtherCallee", "method_b")
        findings = run(data, covering_boundary_edges={other_edge}, valid_exemption_interaction_ids=set())
        self.assertTrue(any(f.gate == "R2" and f.severity == "error" for f in findings), [str(f) for f in findings])

    def test_boundary_required_covered_by_reviewed_exemption_is_accepted(self):
        """No boundary contract at all -- coverage comes entirely from a
        reviewed exemption naming this interaction_id."""
        data = load_valid()
        findings = run(
            data, covering_boundary_edges=set(), valid_exemption_interaction_ids={data["interaction_id"]}
        )
        self.assertFalse(any(f.gate == "R2" for f in findings), [str(f) for f in findings])

    def test_boundary_required_with_exemption_for_a_different_interaction_is_rejected(self):
        data = load_valid()
        findings = run(
            data, covering_boundary_edges=set(), valid_exemption_interaction_ids={"I-SOME-OTHER-INTERACTION"}
        )
        self.assertTrue(any(f.gate == "R2" and f.severity == "error" for f in findings), [str(f) for f in findings])

    def test_inform_is_exempt_regardless_of_coverage(self):
        data = load_valid()
        data["interaction_id"] = "I-SCHED-TQ-002"
        data["edge_class"] = ["pure-data-type-reference"]
        data["eligibility"] = "inform"
        findings = run(
            data, path=Path("crates/scheduler/specs/_interactions/I-SCHED-TQ-002.json"),
            covering_boundary_edges=set(), valid_exemption_interaction_ids=set(),
        )
        self.assertFalse(any(f.gate == "R2" for f in findings))

    def test_ignore_is_exempt_regardless_of_coverage(self):
        data = load_valid()
        data["interaction_id"] = "I-SCHED-TQ-003"
        data["edge_class"] = ["marker-type"]
        data["eligibility"] = "ignore"
        findings = run(
            data, path=Path("crates/scheduler/specs/_interactions/I-SCHED-TQ-003.json"),
            covering_boundary_edges=set(), valid_exemption_interaction_ids=set(),
        )
        self.assertFalse(any(f.gate == "R2" for f in findings))

    def test_either_source_alone_is_sufficient_not_both_required(self):
        """A boundary AND an exemption both covering the same edge is not
        a conflict -- R2 only requires at least one."""
        data = load_valid()
        edge = ("Scheduler", "dispatch", "TaskQueue", "pop_ready")
        findings = run(
            data, covering_boundary_edges={edge}, valid_exemption_interaction_ids={data["interaction_id"]}
        )
        self.assertFalse(any(f.gate == "R2" for f in findings), [str(f) for f in findings])


class StrictInteractionLookupTest(unittest.TestCase):
    """Protocol-debt references may resolve only to approved, complete,
    canonical interaction artifacts."""

    def test_schema_invalid_interaction_is_not_real(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "_interactions"
            directory.mkdir()
            invalid = {"interaction_id": "I-X-001", "protocol_class": "non-pairwise"}
            (directory / "I-X-001.json").write_text(json.dumps(invalid))
            self.assertEqual(load_interactions_by_id(directory), {})

    def test_unapproved_interaction_is_not_real(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "_interactions"
            directory.mkdir()
            data = load_valid()
            data.pop("review")
            (directory / "I-SCHED-TQ-001.json").write_text(json.dumps(data))
            self.assertEqual(load_interactions_by_id(directory), {})

    def test_misnamed_interaction_is_not_real(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "_interactions"
            directory.mkdir()
            (directory / "wrong-name.json").write_text(json.dumps(load_valid()))
            self.assertEqual(load_interactions_by_id(directory), {})

    def test_duplicate_interaction_ids_are_not_real(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "_interactions"
            directory.mkdir()
            data = load_valid()
            (directory / "I-SCHED-TQ-001.json").write_text(json.dumps(data))
            (directory / "duplicate.json").write_text(json.dumps(data))
            lookup = load_interactions_by_id(directory)
            self.assertEqual(lookup, {})
            self.assertEqual(lookup.duplicate_ids, {"I-SCHED-TQ-001"})

    def test_unresolved_evidence_links_are_not_real(self):
        """Approved-only lookups infer the surrounding workspace evidence
        set, so a missing evidence record cannot make an interaction look
        valid to downstream consumers that omit optional context."""
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            directory = workspace / "crates" / "scheduler" / "specs" / "_interactions"
            directory.mkdir(parents=True)
            (directory / "I-SCHED-TQ-001.json").write_text(json.dumps(load_valid()))
            lookup = load_interactions_by_id(directory)
            self.assertEqual(lookup, {})

    def test_explicit_valid_evidence_links_allow_approved_lookup(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "_interactions"
            directory.mkdir()
            (directory / "I-SCHED-TQ-001.json").write_text(json.dumps(load_valid()))
            lookup = load_interactions_by_id(directory, {"E-0143"})
            self.assertEqual(set(lookup), {"I-SCHED-TQ-001"})


class RealizationTest(unittest.TestCase):
    """#18: realization.requirement + config_scope, required on every
    interaction regardless of eligibility."""

    def test_valid_realization_has_no_findings(self):
        findings = run(load_valid())
        self.assertEqual(findings, [], [str(f) for f in findings])

    def test_missing_realization_is_rejected(self):
        data = load_valid()
        del data["realization"]
        findings = run(data)
        self.assertTrue(any(f.gate == "G1a" for f in findings))

    def test_missing_realization_is_rejected_for_inform_edges_too(self):
        """Unlike reliances, realization is not conditioned on
        eligibility -- plan.md's issue text is 'each interaction edge
        declares', not exempted for inform/ignore."""
        data = load_valid()
        del data["realization"]
        data["edge_class"] = ["pure-data-type-reference"]
        data["eligibility"] = "inform"
        findings = run(data)
        self.assertTrue(any(f.gate == "G1a" for f in findings))

    def test_each_requirement_enum_value_is_individually_valid(self):
        for value in ["required", "optional", "feature-gated", "platform-gated", "test-only", "fallback-only"]:
            data = load_valid()
            data["realization"]["requirement"] = value
            findings = run(data)
            self.assertEqual(findings, [], f"{value}: {[str(f) for f in findings]}")

    def test_bad_requirement_enum_value_is_rejected(self):
        data = load_valid()
        data["realization"]["requirement"] = "sometimes"
        findings = run(data)
        self.assertTrue(any(f.gate == "G1a" for f in findings))

    def test_missing_config_scope_is_rejected(self):
        data = load_valid()
        del data["realization"]["config_scope"]
        findings = run(data)
        self.assertTrue(any(f.gate == "G1a" for f in findings))

    def test_missing_target_is_rejected(self):
        data = load_valid()
        del data["realization"]["config_scope"]["target"]
        findings = run(data)
        self.assertTrue(any(f.gate == "G1a" for f in findings))

    def test_bad_target_pattern_is_rejected(self):
        data = load_valid()
        data["realization"]["config_scope"]["target"] = "not_a_target_triple"
        findings = run(data)
        self.assertTrue(any(f.gate == "G1a" for f in findings))

    def test_missing_features_is_rejected(self):
        data = load_valid()
        del data["realization"]["config_scope"]["features"]
        findings = run(data)
        self.assertTrue(any(f.gate == "G1a" for f in findings))

    def test_missing_cfg_is_rejected(self):
        data = load_valid()
        del data["realization"]["config_scope"]["cfg"]
        findings = run(data)
        self.assertTrue(any(f.gate == "G1a" for f in findings))

    def test_empty_features_and_cfg_are_both_valid(self):
        """Unlike edge_class/required_claims, features and cfg have no
        minItems -- an edge can legitimately be gated by nothing (always
        compiled, no extra cfg predicate), matching the worked example's
        own cfg: []."""
        data = load_valid()
        data["realization"]["config_scope"]["features"] = []
        data["realization"]["config_scope"]["cfg"] = []
        findings = run(data)
        self.assertEqual(findings, [], [str(f) for f in findings])

    def test_multi_segment_target_triples_are_accepted(self):
        for target in ["wasm32-unknown-unknown", "x86_64-pc-windows-msvc", "aarch64-apple-darwin"]:
            data = load_valid()
            data["realization"]["config_scope"]["target"] = target
            findings = run(data)
            self.assertEqual(findings, [], f"{target}: {[str(f) for f in findings]}")

    def test_dotted_target_triples_are_accepted(self):
        """External review: real Rust targets like thumbv8m.main-none-eabi
        and thumbv8m.base-none-eabi (Cortex-M33/M23 with/without the
        Main/Base architecture profile) use a dot within a segment --
        the original pattern only allowed [a-z0-9_], rejecting both.
        Reproduced directly before fixing."""
        for target in ["thumbv8m.main-none-eabi", "thumbv8m.base-none-eabi"]:
            data = load_valid()
            data["realization"]["config_scope"]["target"] = target
            findings = run(data)
            self.assertEqual(findings, [], f"{target}: {[str(f) for f in findings]}")

    def test_malformed_dot_placement_in_target_is_rejected(self):
        """External review, second pass: the fix for the dotted-target
        gap above (allowing '.' anywhere in [a-z0-9_.]) was itself too
        loose -- it accepted a leading dot, a trailing dot, consecutive
        dots, and a dot directly adjacent to a hyphen. A dot must sit
        strictly between two non-empty alphanumeric/underscore
        components. Reproduced directly before fixing."""
        for target in [
            ".-none-eabi",
            "thumbv8m.-none-eabi",
            "thumbv8m..main-none-eabi",
            "thumbv8m.main.-none-eabi",
            "foo-.-bar",
        ]:
            data = load_valid()
            data["realization"]["config_scope"]["target"] = target
            findings = run(data)
            self.assertTrue(any(f.gate == "G1a" for f in findings), f"{target}: expected rejection")


class RelianceRequiredAssuranceTest(unittest.TestCase):
    """#17: reliances[].required_assurance, applying plan.md §8.1's
    claim / evidence-method / scope / trust type split."""

    def test_reliances_is_optional_for_an_inform_eligible_edge(self):
        """An inform/ignore-eligible edge has nothing to declare a
        reliance on -- omitting the field entirely must still validate.
        G2++ only applies to boundary-required edges (see
        RelianceRequiredG2PlusPlusTest below for that case)."""
        data = load_valid()
        del data["reliances"]
        data["edge_class"] = ["pure-data-type-reference"]
        data["eligibility"] = "inform"
        self.assertNotIn("reliances", data)
        findings = run(data)
        self.assertEqual(findings, [], [str(f) for f in findings])

    def test_valid_reliance_has_no_findings(self):
        data = load_valid()
        data["reliances"] = [load_valid_reliance()]
        findings = run(data)
        self.assertEqual(findings, [], [str(f) for f in findings])

    def test_bad_obligation_id_pattern_is_rejected(self):
        data = load_valid()
        reliance = load_valid_reliance()
        reliance["obligation_id"] = "not-a-real-obligation-id"
        data["reliances"] = [reliance]
        findings = run(data)
        self.assertTrue(any(f.gate == "G1a" for f in findings))

    def test_empty_required_claims_is_rejected(self):
        data = load_valid()
        reliance = load_valid_reliance()
        reliance["required_assurance"]["required_claims"] = []
        data["reliances"] = [reliance]
        findings = run(data)
        self.assertTrue(any(f.gate == "G1a" for f in findings))

    def test_empty_accepted_evidence_kinds_is_rejected(self):
        data = load_valid()
        reliance = load_valid_reliance()
        reliance["required_assurance"]["accepted_evidence_kinds"] = []
        data["reliances"] = [reliance]
        findings = run(data)
        self.assertTrue(any(f.gate == "G1a" for f in findings))

    def test_missing_minimum_scope_is_rejected(self):
        data = load_valid()
        reliance = load_valid_reliance()
        del reliance["required_assurance"]["minimum_scope"]
        data["reliances"] = [reliance]
        findings = run(data)
        self.assertTrue(any(f.gate == "G1a" for f in findings))

    def test_missing_trust_policy_is_rejected(self):
        data = load_valid()
        reliance = load_valid_reliance()
        del reliance["required_assurance"]["trust_policy"]
        data["reliances"] = [reliance]
        findings = run(data)
        self.assertTrue(any(f.gate == "G1a" for f in findings))

    def test_evidence_method_value_in_required_claims_is_rejected(self):
        """The core type-split proof: a verification-method value
        (kani-bounded-model-check) is not a member of required_claims'
        enum, so it can never land in the claim field."""
        data = load_valid()
        reliance = load_valid_reliance()
        reliance["required_assurance"]["required_claims"] = ["kani-bounded-model-check"]
        data["reliances"] = [reliance]
        findings = run(data)
        self.assertTrue(any(f.gate == "G1a" for f in findings))

    def test_claim_value_in_accepted_evidence_kinds_is_rejected(self):
        """Mirror of the above, the other direction: a claim value
        (postcondition-holds) is not a member of accepted_evidence_kinds'
        enum, so bridge-checked/bounded-model-check-style values can
        never share a field with claim values."""
        data = load_valid()
        reliance = load_valid_reliance()
        reliance["required_assurance"]["accepted_evidence_kinds"] = ["postcondition-holds"]
        data["reliances"] = [reliance]
        findings = run(data)
        self.assertTrue(any(f.gate == "G1a" for f in findings))

    def test_retired_bridge_checked_value_is_rejected_everywhere(self):
        """plan.md §8.1: bridge-checked is retired -- it must not appear
        in either enum, not just be excluded from one of them."""
        data = load_valid()
        claims_reliance = load_valid_reliance()
        claims_reliance["required_assurance"]["required_claims"] = ["bridge-checked"]
        evidence_reliance = load_valid_reliance()
        evidence_reliance["obligation_id"] = "TaskQueue.C004"
        evidence_reliance["required_assurance"]["accepted_evidence_kinds"] = ["bridge-checked"]
        data["reliances"] = [claims_reliance, evidence_reliance]
        findings = run(data)
        self.assertTrue(any(f.gate == "G1a" for f in findings))

    def test_duplicate_obligation_id_across_reliances_is_rejected(self):
        data = load_valid()
        data["reliances"] = [load_valid_reliance(), load_valid_reliance()]
        findings = run(data)
        self.assertTrue(
            any("appears in 2 reliances" in f.reason for f in findings), [str(f) for f in findings]
        )

    def test_different_obligation_ids_are_not_flagged(self):
        data = load_valid()
        second = load_valid_reliance()
        second["obligation_id"] = "TaskQueue.C004"
        data["reliances"] = [load_valid_reliance(), second]
        findings = run(data)
        self.assertEqual(findings, [], [str(f) for f in findings])


class G2PlusPlusTest(unittest.TestCase):
    """plan.md gate table §12: G2++ -- 'declared assurance requirement
    present in I' (after §5.1 lands, not Prototype A). Chainlink #11
    explicitly deferred this check until #17's reliances[].required_assurance
    landed. External review found #17's initial delivery left it
    unimplemented -- reliances remained schema-optional with no
    conditional requirement, so a boundary-required interaction with
    reliances omitted, or reliances: [], passed with zero findings.
    Reproduced directly before fixing."""

    def test_boundary_required_with_reliances_omitted_is_rejected(self):
        data = load_valid()
        del data["reliances"]
        findings = run(data)
        self.assertTrue(any(f.gate == "G2++" for f in findings), [str(f) for f in findings])

    def test_boundary_required_with_empty_reliances_is_rejected(self):
        data = load_valid()
        data["reliances"] = []
        findings = run(data)
        self.assertTrue(any(f.gate == "G2++" for f in findings), [str(f) for f in findings])

    def test_boundary_required_with_a_real_reliance_passes(self):
        data = load_valid()
        self.assertIn("reliances", data)
        findings = run(data)
        self.assertFalse(any(f.gate == "G2++" for f in findings), [str(f) for f in findings])

    def test_inform_eligible_edge_with_reliances_omitted_is_exempt(self):
        data = load_valid()
        del data["reliances"]
        data["edge_class"] = ["pure-data-type-reference"]
        data["eligibility"] = "inform"
        findings = run(data)
        self.assertFalse(any(f.gate == "G2++" for f in findings), [str(f) for f in findings])

    def test_ignore_eligible_edge_with_reliances_omitted_is_exempt(self):
        data = load_valid()
        del data["reliances"]
        data["edge_class"] = ["marker-type"]
        data["eligibility"] = "ignore"
        findings = run(data)
        self.assertFalse(any(f.gate == "G2++" for f in findings), [str(f) for f in findings])

    def test_inform_eligible_edge_with_empty_reliances_is_exempt(self):
        data = load_valid()
        data["reliances"] = []
        data["edge_class"] = ["pure-data-type-reference"]
        data["eligibility"] = "inform"
        findings = run(data)
        self.assertFalse(any(f.gate == "G2++" for f in findings), [str(f) for f in findings])


class FindInteractionFilesTest(unittest.TestCase):
    def test_missing_root_raises(self):
        with self.assertRaises(FileNotFoundError):
            find_interaction_files(Path("/nonexistent/does/not/exist"))

    def test_finds_flat_json_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "specs" / "_interactions"
            d.mkdir(parents=True)
            (d / "I-X-001.json").write_text("{}")
            found = find_interaction_files(Path(tmp))
            self.assertEqual(len(found), 1)


class ValidateReportsNonJsonFilesTest(unittest.TestCase):
    """External review, high severity: validate() (the recursive,
    unanchored scan behind the standalone CLI) used to silently `continue`
    past any non-.json file under a real _interactions directory -- a
    malformed or wrong-extension artifact produced an overall OK with
    zero findings instead of being reported."""

    def test_recursive_scan_reports_unparseable_non_json_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "specs" / "_interactions"
            d.mkdir(parents=True)
            (d / "I-X-001.yaml").write_text("not: valid: json: [[[")
            findings = validate(Path(tmp))
        self.assertTrue(findings, "a malformed non-.json artifact must be reported, not silently skipped")

    def test_recursive_scan_reports_well_formed_json_with_wrong_extension(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "specs" / "_interactions"
            d.mkdir(parents=True)
            (d / "I-SCHED-TQ-001.yaml").write_text(json.dumps(load_valid()))
            findings = validate(Path(tmp))
        self.assertTrue(any("must be a .json file" in f.reason for f in findings), [str(f) for f in findings])


class ValidateCrateTest(unittest.TestCase):
    """validate_crate(): the descriptor-driven scan pipeline.py's
    cmd_validate_interaction uses -- discovers candidates crate-wide (like
    validate()/find_interaction_files()), then rejects any that don't sit
    directly under the crate's exact canonical directory."""

    # load_valid()'s own caller/callee edge -- satisfies R2 (chainlink
    # #46) for the tests below that assert a true zero-findings pass.
    _COVERING_EDGE = {("Scheduler", "dispatch", "TaskQueue", "pop_ready")}

    def test_missing_crate_root_raises(self):
        with self.assertRaises(FileNotFoundError):
            validate_crate(Path("/nonexistent"), Path("/nonexistent/specs/_interactions"), set(), set(), set())

    def test_finds_and_validates_files_in_the_canonical_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            crate_root = Path(tmp)
            canonical = crate_root / "specs" / "_interactions"
            canonical.mkdir(parents=True)
            (canonical / "I-SCHED-TQ-001.json").write_text(json.dumps(load_valid()))
            findings = validate_crate(
                crate_root, canonical, set(), self._COVERING_EDGE, set(), {"E-0143"}
            )
        self.assertEqual(findings, [], [str(f) for f in findings])

    def test_mislocated_but_otherwise_valid_artifact_is_rejected_by_location_alone(self):
        """External review, medium severity, SECOND pass: a first fix
        (validate_dir(), now removed) only scanned the canonical
        directory, so a mislocated artifact was never even looked at and
        the scan reported OK -- reproducing the same zero-findings
        outcome the original review objected to, just via omission
        instead of false acceptance. This artifact is fully schema-valid,
        with correct computed eligibility and correct filename -- only
        its directory is wrong, proving location alone causes rejection."""
        with tempfile.TemporaryDirectory() as tmp:
            crate_root = Path(tmp)
            stray = crate_root / "not_specs" / "_interactions"
            stray.mkdir(parents=True)
            (stray / "I-SCHED-TQ-001.json").write_text(json.dumps(load_valid()))
            canonical = crate_root / "specs" / "_interactions"  # never created
            findings = validate_crate(crate_root, canonical, set(), set(), set())
        self.assertTrue(
            any("not directly under the canonical directory" in f.reason for f in findings),
            [str(f) for f in findings],
        )

    def test_correctly_located_artifact_is_not_flagged_by_a_stray_sibling(self):
        """The canonical artifact still validates normally even when an
        unrelated mislocated one also exists elsewhere in the crate."""
        with tempfile.TemporaryDirectory() as tmp:
            crate_root = Path(tmp)
            canonical = crate_root / "specs" / "_interactions"
            canonical.mkdir(parents=True)
            (canonical / "I-SCHED-TQ-001.json").write_text(json.dumps(load_valid()))
            stray = crate_root / "not_specs" / "_interactions"
            stray.mkdir(parents=True)
            data = load_valid()
            data["interaction_id"] = "I-SCHED-TQ-002"
            data["eligibility"] = "ignore"
            (stray / "I-SCHED-TQ-002.json").write_text(json.dumps(data))
            findings = validate_crate(
                crate_root, canonical, set(), self._COVERING_EDGE, set(), {"E-0143"}
            )
        self.assertTrue(any("not directly under the canonical directory" in f.reason for f in findings))
        self.assertFalse(any(f.path.name == "I-SCHED-TQ-001.json" for f in findings))


class StandaloneCliMainTest(unittest.TestCase):
    """validate_interaction.main() itself, not just pipeline.main() --
    same discipline established for validate_promotion_receipt.py: an
    untested entrypoint is exactly how a wiring gap ships invisibly."""

    def _write_covering_boundary(self, specs: Path) -> None:
        """A real, reviewed boundary contract covering load_valid()'s own
        caller/callee edge -- satisfies R2 (chainlink #46) so a
        boundary-required fixture can legitimately reach rc == 0."""
        (specs / "_boundaries").mkdir(parents=True, exist_ok=True)
        (specs / "_boundaries" / "scheduler_dispatch__to__task_queue_pop_ready.json").write_text(json.dumps({
            "schema_version": "1.0",
            "boundary_id": "scheduler_dispatch__to__task_queue_pop_ready",
            "caller": {"concept": "Scheduler", "method": "dispatch"},
            "callee": {"concept": "TaskQueue", "method": "pop_ready"},
            "callee_guarantees": ["TaskQueue.C003"],
            "review": {"reviewer": "alice", "reviewed_at": "2026-08-30"},
        }))

    def _write_evidence_record(self, workspace: Path) -> None:
        evidence_dir = workspace / "evidence"
        evidence_dir.mkdir(exist_ok=True)
        source = ROOT / "tests" / "fixtures" / "evidence" / "valid" / "evidence" / "E-0143.json"
        (evidence_dir / "E-0143.json").write_text(source.read_text())

    def test_main_passes_for_valid_fixture_tree(self):
        with tempfile.TemporaryDirectory() as tmp:
            specs = Path(tmp) / "specs"
            d = specs / "_interactions"
            d.mkdir(parents=True)
            (d / "I-SCHED-TQ-001.json").write_text(json.dumps(load_valid()))
            self._write_covering_boundary(specs)
            self._write_evidence_record(Path(tmp))
            rc = main([tmp])
        self.assertEqual(rc, 0)

    def test_main_warns_but_does_not_block_an_ungrounded_reliance(self):
        interaction = load_valid()
        interaction["evidence_links"] = []
        with tempfile.TemporaryDirectory() as tmp:
            specs = Path(tmp) / "specs"
            directory = specs / "_interactions"
            directory.mkdir(parents=True)
            (directory / "I-SCHED-TQ-001.json").write_text(json.dumps(interaction))
            self._write_covering_boundary(specs)
            rc = main([tmp])
        self.assertEqual(rc, 0)

    def test_main_fails_for_computed_eligibility_mismatch(self):
        data = load_valid()
        data["eligibility"] = "ignore"
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "specs" / "_interactions"
            d.mkdir(parents=True)
            (d / "I-SCHED-TQ-001.json").write_text(json.dumps(data))
            rc = main([tmp])
        self.assertEqual(rc, 1)

    def test_main_fails_for_uncovered_non_pairwise_interaction(self):
        data = load_valid()
        data["protocol_class"] = "non-pairwise"
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "specs" / "_interactions"
            d.mkdir(parents=True)
            (d / "I-SCHED-TQ-001.json").write_text(json.dumps(data))
            rc = main([tmp])
        self.assertEqual(rc, 1)

    def test_main_discovers_and_accepts_a_valid_sibling_protocol_debt_record(self):
        interaction = load_valid()
        interaction["protocol_class"] = "non-pairwise"
        debt = {
            "schema_version": "1.0",
            "interaction_id": interaction["interaction_id"],
            "rationale": "Multi-step handshake protocol, not yet modeled",
            "no_promoted_obligation_depends_on_protocol": True,
            "no_work_package_touches_its_path": True,
            "no_release_claim_includes_it": True,
            "tracking_issue": "chainlink:#99",
            "review": {"reviewer": "alice", "reviewed_at": "2026-08-30"},
        }
        with tempfile.TemporaryDirectory() as tmp:
            specs = Path(tmp) / "specs"
            (specs / "_interactions").mkdir(parents=True)
            (specs / "_protocol_debt").mkdir()
            (specs / "_interactions" / "I-SCHED-TQ-001.json").write_text(json.dumps(interaction))
            (specs / "_protocol_debt" / "I-SCHED-TQ-001.json").write_text(json.dumps(debt))
            self._write_covering_boundary(specs)
            self._write_evidence_record(Path(tmp))
            rc = main([tmp])
        self.assertEqual(rc, 0)

    def test_main_keeps_protocol_debt_coverage_scoped_to_each_crate(self):
        interaction_a = load_valid()
        interaction_a["protocol_class"] = "non-pairwise"
        interaction_b = json.loads(json.dumps(interaction_a))
        debt = {
            "schema_version": "1.0",
            "interaction_id": interaction_a["interaction_id"],
            "rationale": "Multi-step handshake protocol, not yet modeled",
            "no_promoted_obligation_depends_on_protocol": True,
            "no_work_package_touches_its_path": True,
            "no_release_claim_includes_it": True,
            "tracking_issue": "chainlink:#99",
            "review": {"reviewer": "alice", "reviewed_at": "2026-08-30"},
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for crate, interaction in [("crate_a", interaction_a), ("crate_b", interaction_b)]:
                interaction_dir = root / crate / "specs" / "_interactions"
                interaction_dir.mkdir(parents=True)
                (interaction_dir / "I-SCHED-TQ-001.json").write_text(json.dumps(interaction))
            debt_dir = root / "crate_a" / "specs" / "_protocol_debt"
            debt_dir.mkdir()
            (debt_dir / "I-SCHED-TQ-001.json").write_text(json.dumps(debt))

            findings = validate(root)

        self.assertTrue(
            any(
                finding.gate == "G15" and finding.path.parts[-4:-1] == ("crate_b", "specs", "_interactions")
                for finding in findings
            ),
            [str(finding) for finding in findings],
        )

    def test_main_keeps_r2_boundary_coverage_scoped_to_each_crate(self):
        """Chainlink #46: a boundary contract in one crate must not cover
        an eligible interaction of the same shape in a different crate --
        mirrors test_main_keeps_protocol_debt_coverage_scoped_to_each_crate
        exactly, for R2 instead of G15."""
        interaction_a = load_valid()
        interaction_b = json.loads(json.dumps(interaction_a))
        boundary = {
            "schema_version": "1.0",
            "boundary_id": "scheduler_dispatch__to__task_queue_pop_ready",
            "caller": {"concept": "Scheduler", "method": "dispatch"},
            "callee": {"concept": "TaskQueue", "method": "pop_ready"},
            "callee_guarantees": ["TaskQueue.C003"],
            "review": {"reviewer": "alice", "reviewed_at": "2026-08-30"},
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for crate, interaction in [("crate_a", interaction_a), ("crate_b", interaction_b)]:
                interaction_dir = root / crate / "specs" / "_interactions"
                interaction_dir.mkdir(parents=True)
                (interaction_dir / "I-SCHED-TQ-001.json").write_text(json.dumps(interaction))
            boundary_dir = root / "crate_a" / "specs" / "_boundaries"
            boundary_dir.mkdir()
            (boundary_dir / "scheduler_dispatch__to__task_queue_pop_ready.json").write_text(json.dumps(boundary))

            findings = validate(root)

        self.assertTrue(
            any(
                finding.gate == "R2" and finding.severity == "error"
                and finding.path.parts[-4:-1] == ("crate_b", "specs", "_interactions")
                for finding in findings
            ),
            [str(finding) for finding in findings],
        )
        self.assertFalse(
            any(
                finding.gate == "R2" and finding.severity == "error"
                and finding.path.parts[-4:-1] == ("crate_a", "specs", "_interactions")
                for finding in findings
            ),
            [str(finding) for finding in findings],
        )


class StagedDraftInertTest(unittest.TestCase):
    """Chainlink #90: a staged `<target>.json.draft` (written by
    `draft 3 interaction-drafting`, which the Stage 3 template tells the
    model to author WITHOUT `review` -- only approve/approve-pair adds
    one) used to be picked up by every interaction scan and reported as
    a G1a error ("'review' is a required property"), while
    validate_boundary_contracts.validate() already skipped its own
    staged drafts. The sanctioned output of `draft` was therefore a
    Stage 4 defect, and `check` gained one medium finding plus a
    human_decision_required condition per staged draft.

    These pin the convention: a staged draft is inert (neither reported
    nor counted) everywhere find_interaction_files() is the discovery
    point -- the standalone validate(), validate_crate() (what
    `validate-interaction` runs), and count_discovered() -- while an
    unreviewed artifact at its REAL `<id>.json` path is still a reported
    draft-lifecycle record, not a staging file."""

    def _staged_draft_dir(self, tmp: str) -> Path:
        d = Path(tmp) / "specs" / "_interactions"
        d.mkdir(parents=True)
        draft = load_valid()
        draft.pop("review")  # exactly what stage-3-interaction-drafting produces
        (d / "I-SCHED-TQ-001.json.draft").write_text(json.dumps(draft))
        return d

    def test_find_interaction_files_excludes_staged_drafts(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = self._staged_draft_dir(tmp)
            (d / "I-SCHED-TQ-002.json").write_text(json.dumps(load_valid()))
            found = find_interaction_files(Path(tmp))
        self.assertEqual([p.name for p in found], ["I-SCHED-TQ-002.json"])

    def test_recursive_scan_reports_nothing_for_a_staged_draft(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._staged_draft_dir(tmp)
            findings = validate(Path(tmp))
        self.assertEqual(findings, [], [str(f) for f in findings])

    def test_staged_draft_is_not_counted_as_discovered(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._staged_draft_dir(tmp)
            self.assertEqual(count_discovered(Path(tmp)), 0)

    def test_validate_crate_reports_nothing_for_a_staged_draft(self):
        """cmd_validate_interaction's own path -- the exact command the
        pilot report's EXIT 1 came from."""
        with tempfile.TemporaryDirectory() as tmp:
            crate_root = Path(tmp)
            canonical = crate_root / "specs" / "_interactions"
            self._staged_draft_dir(tmp)
            findings = validate_crate(crate_root, canonical, set(), set(), set())
        self.assertEqual(findings, [], [str(f) for f in findings])

    def test_staged_draft_in_a_mislocated_directory_is_still_inert(self):
        """Consistency, not just the happy path: a draft under a wrong
        directory is still a pending draft, and validate_boundary_con-
        tracts.validate() skips staged boundary drafts wherever they sit.
        Its approve() path can never promote it anyway -- stage_draft
        only accepts canonical targets."""
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "not_specs" / "_interactions"
            d.mkdir(parents=True)
            draft = load_valid()
            draft.pop("review")
            (d / "I-SCHED-TQ-001.json.draft").write_text(json.dumps(draft))
            findings = validate(Path(tmp))
        self.assertEqual(findings, [], [str(f) for f in findings])

    def test_an_unreviewed_real_json_is_still_reported(self):
        """The skip must be exactly `.draft`: an unreviewed artifact at
        its real `<id>.json` path is a draft-LIFECYCLE record (check
        normalizes it to a pending human decision), not a staging file,
        and must not be swept up by this fix."""
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "specs" / "_interactions"
            d.mkdir(parents=True)
            unreviewed = load_valid()
            unreviewed.pop("review")
            (d / "I-SCHED-TQ-001.json").write_text(json.dumps(unreviewed))
            findings = validate(Path(tmp))
        self.assertTrue(
            any("'review' is a required property" in f.reason for f in findings),
            [str(f) for f in findings],
        )

    def test_wrong_extension_file_is_still_reported(self):
        """Guards the sibling external-review fix (non-.json under
        _interactions must surface) from being collateral damage of the
        draft skip."""
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "specs" / "_interactions"
            d.mkdir(parents=True)
            (d / "I-SCHED-TQ-001.yaml").write_text(json.dumps(load_valid()))
            findings = validate(Path(tmp))
        self.assertTrue(
            any("must be a .json file" in f.reason for f in findings),
            [str(f) for f in findings],
        )

    def test_input_domain_predicate_is_an_additive_schema_shape(self):
        """chainlink #249: the reviewed predicate is optional, and the
        prose minimum_scope.input_domain remains required beside it."""
        validator = load_validator()
        data = load_valid()
        data["reliances"][0]["required_assurance"]["accepted_evidence_kinds"] = [
            "verus-deductive-check"
        ]
        data["reliances"][0]["required_assurance"]["input_domain_predicate"] = {
            "language": "verus",
            "bindings": [{"name": "queue_len", "type": "usize"}],
            "expression": "queue_len <= 8",
        }
        self.assertEqual(list(validator.iter_errors(data)), [])

        for mutation in (
            {"language": "kani", "bindings": [], "expression": "true"},
            {"language": "verus", "bindings": [], "expression": "true", "extra": 1},
            {
                "language": "verus",
                "bindings": [{"name": "Bad-Name", "type": "usize"}],
                "expression": "true",
            },
        ):
            bad = load_valid()
            bad["reliances"][0]["required_assurance"]["input_domain_predicate"] = mutation
            self.assertTrue(list(validator.iter_errors(bad)), mutation)


if __name__ == "__main__":
    unittest.main()
