"""Chainlink #211: the sanctioned writer for Stage 8A risk decisions.

The gap these tests pin is provenance: `risk_tier_source: human` used to be a
writable field inside a generated report with nothing distinguishing it from a
hand edit. `decide-callsites` now writes the tier, rationale and a decision
ledger entry together, and G1b refuses a human tier that does not match that
trail.
"""
from __future__ import annotations

import io
import json
import shutil
import sys
import tempfile
import threading
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import acceptance_policy  # noqa: E402
import callsite_decisions  # noqa: E402
import pipeline  # noqa: E402
from callsite_decisions import (  # noqa: E402
    DECISION_LOG_RELATIVE,
    CallsiteDecisionError,
    apply_decisions,
    decision_log_path,
    decisions_hash,
    load_decisions_file,
    parse_decisions,
    resolve_decision_batch,
)
from extract_c_static import extract_crate  # noqa: E402
from validate_callsites import (  # noqa: E402
    callsite_report_dir_for,
    load_reports,
    validate_workspace,
)

FIXTURE = ROOT / "tests" / "fixtures" / "callsites" / "crate_scheduler" / "src" / "lib.rs"
CONFIG_SCOPE = {"target": "x86_64-unknown-linux-gnu", "features": [], "cfg": []}


def decisions_document(*decisions: dict) -> dict:
    return {"schema_version": "1.0", "decisions": list(decisions)}


class ParseDecisionsTest(unittest.TestCase):
    def test_a_valid_document_is_normalized(self):
        decisions = parse_decisions(decisions_document(
            {"callsite_id": "CS-SCHEDULER-DISPATCH-002", "tier": "low", "rationale": "inherent helper"},
        ))
        self.assertEqual(decisions, [{
            "callsite_id": "CS-SCHEDULER-DISPATCH-002",
            "risk_tier": "low",
            "rationale": "inherent helper",
        }])

    def test_risk_tier_and_tier_are_aliases_but_must_agree(self):
        with self.assertRaises(CallsiteDecisionError):
            parse_decisions(decisions_document(
                {
                    "callsite_id": "CS-A-B-001",
                    "tier": "low",
                    "risk_tier": "high",
                    "rationale": "r",
                }
            ))

    def test_unknown_fields_are_refused(self):
        with self.assertRaises(CallsiteDecisionError) as raised:
            parse_decisions(decisions_document(
                {"callsite_id": "CS-A-B-001", "tier": "low", "rationale": "r", "tierr": "high"},
            ))
        self.assertIn("unknown field", str(raised.exception))

    def test_an_empty_decision_set_is_refused(self):
        with self.assertRaises(CallsiteDecisionError):
            parse_decisions({"decisions": []})

    def test_an_invalid_tier_is_refused(self):
        with self.assertRaises(CallsiteDecisionError):
            parse_decisions(decisions_document(
                {"callsite_id": "CS-A-B-001", "tier": "none", "rationale": "r"},
            ))

    def test_a_rationale_is_required(self):
        with self.assertRaises(CallsiteDecisionError):
            parse_decisions(decisions_document(
                {"callsite_id": "CS-A-B-001", "tier": "low", "rationale": "  "},
            ))

    def test_the_same_id_twice_without_a_report_id_is_refused(self):
        with self.assertRaises(CallsiteDecisionError):
            parse_decisions(decisions_document(
                {"callsite_id": "CS-A-B-001", "tier": "low", "rationale": "one"},
                {"callsite_id": "CS-A-B-001", "tier": "high", "rationale": "two"},
            ))

    def test_the_same_id_in_two_reports_is_allowed_with_report_ids(self):
        decisions = parse_decisions(decisions_document(
            {"report_id": "one", "callsite_id": "CS-A-B-001", "tier": "low", "rationale": "one"},
            {"report_id": "two", "callsite_id": "CS-A-B-001", "tier": "high", "rationale": "two"},
        ))
        self.assertEqual(len(decisions), 2)

    def test_unknown_top_level_fields_are_refused(self):
        with self.assertRaises(CallsiteDecisionError):
            parse_decisions({"decisions": [], "extra": True})


class DecisionWorkspaceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.tmp.name)
        self.crate_dir = "crates/scheduler"
        self.crate_root = self.workspace / self.crate_dir
        (self.crate_root / "src").mkdir(parents=True)
        shutil.copyfile(FIXTURE, self.crate_root / "src" / "lib.rs")
        self.report = self.extract()
        self.report_path = callsite_report_dir_for(self.workspace) / "crates_scheduler.json"
        self.write_report(self.report)
        self.decisions_path = self.workspace / "decisions.json"

    def tearDown(self):
        self.tmp.cleanup()

    def extract(self, previous: dict | None = None) -> dict:
        return extract_crate(
            self.crate_root,
            self.workspace,
            "crates_scheduler",
            self.crate_dir,
            CONFIG_SCOPE,
            previous,
        )

    def write_report(self, report: dict) -> None:
        self.report_path.parent.mkdir(parents=True, exist_ok=True)
        self.report_path.write_text(json.dumps(report, indent=2) + "\n")

    def write_decisions(self, *decisions: dict) -> Path:
        self.decisions_path.write_text(json.dumps(decisions_document(*decisions)))
        return self.decisions_path

    def unresolved_ids(self, report: dict | None = None) -> list[str]:
        report = report or json.loads(self.report_path.read_text())
        return [
            record["callsite_id"] for record in report["callsites"]
            if record["call_class"] != "definite-direct-call"
        ]

    def run_cli(self, extra: list[str] | None = None) -> tuple[int, str, str]:
        argv = ["--workspace", str(self.workspace), "decide-callsites"]
        argv.extend(
            extra
            or [
                "--decisions",
                str(self.decisions_path),
                "--reviewer",
                "alice",
                # Freeze the clock: the assertions below name this date, and
                # the command's default is "today".
                "--decided-at",
                "2026-11-18",
            ]
        )
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = pipeline.main(argv)
        return code, out.getvalue(), err.getvalue()

    def decide_all(self, tier: str = "low", rationale: str = "reviewed: fixture dispatch is local") -> dict:
        self.write_decisions(*[
            {"callsite_id": callsite_id, "tier": tier, "rationale": rationale}
            for callsite_id in self.unresolved_ids()
        ])
        reports = load_reports(self.workspace, require_decision_provenance=False)
        entry, _ = apply_decisions(
            workspace_root=self.workspace,
            reports=reports,
            decisions=load_decisions_file(self.decisions_path),
            reviewer="alice",
            decided_at="2026-11-18",
        )
        return entry

    def test_a_human_decision_refuses_a_report_changed_since_it_was_loaded(self):
        """Chainlink #293 / comment 397 item (2): the human path is locked too.

        The human path loads reports before the decision lock. If another
        writer (e.g. a verifier-agent decision) changes the report between the
        load and the lock, staging from the stale snapshot would overwrite the
        newer tiers while the other writer's ledger entry stays consumed. The
        writer must refuse instead.
        """
        self.write_decisions(*[
            {
                "callsite_id": callsite_id,
                "tier": "low",
                "rationale": "human review after a concurrent write",
            }
            for callsite_id in self.unresolved_ids()
        ])
        stale_reports = load_reports(self.workspace, require_decision_provenance=False)
        decisions = load_decisions_file(self.decisions_path)

        # Simulate the concurrent writer: the bytes on disk now differ from
        # the snapshot the human loaded.
        changed = json.loads(self.report_path.read_text())
        changed["callsites"][0]["source"]["line"] += 1
        self.write_report(changed)
        changed_text = self.report_path.read_text()

        with self.assertRaisesRegex(
            CallsiteDecisionError, "changed between load and the decision lock"
        ):
            apply_decisions(
                workspace_root=self.workspace,
                reports=stale_reports,
                decisions=decisions,
                reviewer="alice",
                decided_at="2026-11-18",
            )
        self.assertEqual(self.report_path.read_text(), changed_text)
        self.assertFalse(decision_log_path(self.workspace).exists())

    def findings(self) -> list[str]:
        return [str(f) for f in validate_workspace(
            self.workspace, callsite_report_dir_for(self.workspace)
        )]

    # -- chainlink #292 low-tier verifier-agent lane -------------------------
    def verifier_policy(self, *, authority=None, sha_char="1", tier="low", spot_check_rate=0.0):
        authority = authority or acceptance_policy.AUTHORITY_VERIFIER
        return acceptance_policy.Policy(
            path=self.workspace / "docs" / "acceptance-policy.json",
            rel_path="docs/acceptance-policy.json",
            sha256="sha256:" + sha_char * 64,
            policy_id="AP-test",
            version="test@1.0",
            rules={("callsite-risk-decision", tier): authority},
            signed=True,
            spot_check_rate=spot_check_rate,
        )

    def verification_record(
        self,
        policy,
        *,
        kind="callsite-risk-decision",
        risk_tier="low",
        verifier="verifier-01",
        verifier_uid=1001,
        author_uid=1000,
        policy_sha=None,
        stage="stage-8a",
    ):
        return {
            "kind": "ligature.verification-record",
            "verification_id": "VR-" + "a" * 16,
            "stage": stage,
            "result": "pass",
            "artifact": {
                "path": "ci/results/c_static/crates_scheduler.json",
                "sha256": "sha256:" + "b" * 64,
                "kind": kind,
                "risk_tier": risk_tier,
            },
            "author": {
                "identity": "author-01",
                "run_id": "run-author",
                "uid": author_uid,
                "username": "author",
            },
            "verifier": {
                "identity": verifier,
                "run_id": "run-verifier",
                "uid": verifier_uid,
                "username": "verifier",
            },
            "inputs": {},
            "policy": {
                "path": policy.rel_path,
                "sha256": policy_sha or policy.sha256,
            },
        }

    def attach_batch(self, record) -> None:
        reports = load_reports(self.workspace, require_decision_provenance=False)
        _resolved, batch = resolve_decision_batch(
            self.workspace, reports, load_decisions_file(self.decisions_path)
        )
        record.setdefault("inputs", {})["callsite_decisions"] = batch

    def apply_as_verifier(
        self, policy, record, *, tier="low", reviewer="verifier-01", manifest=True,
        rationale="low-risk helper",
    ):
        self.write_decisions(
            *[
                {"callsite_id": callsite_id, "tier": tier, "rationale": rationale}
                for callsite_id in self.unresolved_ids()
            ]
        )
        if manifest:
            self.attach_batch(record)
        with mock.patch.object(
            acceptance_policy,
            "current_os_identity",
            return_value={"uid": 1001, "username": "verifier"},
        ):
            return apply_decisions(
                workspace_root=self.workspace,
                reports=load_reports(self.workspace, require_decision_provenance=False),
                decisions=load_decisions_file(self.decisions_path),
                reviewer=reviewer,
                issuer_kind="verifier-agent",
                decided_at="2026-11-18",
                verification_record=record,
                policy=policy,
            )

    def test_a_verifier_agent_low_tier_decision_carries_its_evidence(self):
        policy = self.verifier_policy()
        record = self.verification_record(policy)
        entry, count = self.apply_as_verifier(policy, record)
        self.assertEqual(count, 1)
        self.assertEqual(entry["issuer_kind"], "verifier-agent")
        self.assertEqual(entry["verification_id"], record["verification_id"])
        self.assertEqual(entry["policy_sha256"], policy.sha256)
        self.assertEqual(
            entry["decisions_hash"],
            decisions_hash(
                entry["reviewer"],
                entry["issuer_kind"],
                entry["decided_at"],
                entry["decisions"],
                verification_id=record["verification_id"],
                policy_sha256=policy.sha256,
            ),
        )
        report = json.loads(self.report_path.read_text())
        record_row = next(
            item for item in report["callsites"]
            if item["callsite_id"] == self.unresolved_ids()[0]
        )
        self.assertEqual(record_row["risk_review"]["verification_id"], record["verification_id"])
        self.assertEqual(record_row["risk_review"]["policy_sha256"], policy.sha256)
        self.assertEqual(self.findings(), [])

    # -- chainlink #297: validate the lane before sampling, reject terminal --
    def append_spot(self, policy, record, decision):
        """Append a legacy #291 self-hashed row (display-only under #293)."""
        row = {
            "kind": acceptance_policy.SPOT_CHECK_KIND,
            "schema_version": acceptance_policy.LEGACY_SPOT_CHECK_SCHEMA_VERSION,
            "verification_id": record["verification_id"],
            "artifact": dict(record["artifact"]),
            "policy": {"path": policy.rel_path, "sha256": policy.sha256},
            "decision": decision,
            "review": {"reviewer": "alice", "reviewed_at": "2026-11-18"},
            "logged_at": "2026-11-18T00:00:00+00:00",
        }
        row["spot_check_id"] = acceptance_policy.spot_check_id_for(row)
        row["spot_check_hash"] = acceptance_policy.spot_check_hash(row)
        ledger = acceptance_policy.spot_check_ledger_path(self.workspace)
        ledger.parent.mkdir(parents=True, exist_ok=True)
        with ledger.open("a") as stream:
            stream.write(json.dumps(row, sort_keys=True) + "\n")

    def test_a_sampled_verifier_decision_needs_a_human_spot_check(self):
        """#297/#293: direct callers share the CLI's spot-check enforcement."""
        policy = self.verifier_policy(spot_check_rate=1.0)
        record = self.verification_record(policy)
        before = self.report_path.read_text()
        with self.assertRaisesRegex(CallsiteDecisionError, "sampling batch"):
            self.apply_as_verifier(policy, record)
        self.assertEqual(self.report_path.read_text(), before)
        self.assertFalse((self.workspace / DECISION_LOG_RELATIVE).exists())

    def test_an_unsigned_legacy_reject_is_display_only(self):
        """Chainlink #293: a #291 self-hashed reject grants and blocks nothing.

        It cannot be trusted as human authority, so the sample stays pending
        until a signed decision (and a closed batch) exists.
        """
        policy = self.verifier_policy(spot_check_rate=1.0)
        record = self.verification_record(policy)
        self.append_spot(policy, record, "reject")
        before = self.report_path.read_text()
        with self.assertRaises(CallsiteDecisionError):
            self.apply_as_verifier(policy, record)
        self.assertEqual(self.report_path.read_text(), before)
        self.assertFalse((self.workspace / DECISION_LOG_RELATIVE).exists())

    def test_a_later_legacy_confirm_does_not_become_authority(self):
        policy = self.verifier_policy(spot_check_rate=1.0)
        record = self.verification_record(policy)
        self.append_spot(policy, record, "reject")
        self.append_spot(policy, record, "confirm")
        before = self.report_path.read_text()
        with self.assertRaises(CallsiteDecisionError):
            self.apply_as_verifier(policy, record)
        self.assertEqual(self.report_path.read_text(), before)

    def test_a_corrupt_spot_check_ledger_is_not_read_before_closure(self):
        """No candidate has authority before a batch closes (#293)."""
        policy = self.verifier_policy(spot_check_rate=1.0)
        record = self.verification_record(policy)
        ledger = acceptance_policy.spot_check_ledger_path(self.workspace)
        ledger.parent.mkdir(parents=True, exist_ok=True)
        ledger.write_text("{not json\n")
        before = self.report_path.read_text()
        with self.assertRaisesRegex(CallsiteDecisionError, "sampling batch"):
            self.apply_as_verifier(policy, record)
        self.assertEqual(self.report_path.read_text(), before)
        self.assertFalse((self.workspace / DECISION_LOG_RELATIVE).exists())

    def test_the_lane_is_validated_before_a_sampled_spot_check(self):
        """A sampled but ineligible record refuses for the lane, not the sample."""
        policy = self.verifier_policy(spot_check_rate=1.0)
        record = self.verification_record(policy)
        with self.assertRaisesRegex(CallsiteDecisionError, "low-tier"):
            self.apply_as_verifier(policy, record, tier="medium")

    def test_a_verifier_agent_may_not_make_a_medium_decision(self):
        policy = self.verifier_policy()
        record = self.verification_record(policy)
        with self.assertRaisesRegex(CallsiteDecisionError, "low-tier"):
            self.apply_as_verifier(policy, record, tier="medium")

    def test_a_medium_tier_verification_cannot_authorize_a_low_decision(self):
        policy = self.verifier_policy()
        record = self.verification_record(policy, risk_tier="medium")
        with self.assertRaisesRegex(CallsiteDecisionError, "not a low-tier artifact"):
            self.apply_as_verifier(policy, record)

    def test_a_policy_that_leaves_call_sites_human_refuses_the_lane(self):
        policy = self.verifier_policy(authority=acceptance_policy.AUTHORITY_HUMAN)
        record = self.verification_record(policy)
        with self.assertRaisesRegex(CallsiteDecisionError, "not verifier-agent-allowed"):
            self.apply_as_verifier(policy, record)

    def test_a_stage_artifact_rule_cannot_authorize_a_call_site_decision(self):
        """Chainlink #295: the call-site lane ignores stage-artifact rules."""
        policy = acceptance_policy.Policy(
            path=self.workspace / "docs" / "acceptance-policy.json",
            rel_path="docs/acceptance-policy.json",
            sha256="sha256:" + "1" * 64,
            policy_id="AP-test",
            version="test@1.0",
            rules={("boundary", "low"): acceptance_policy.AUTHORITY_VERIFIER},
            signed=True,
        )
        record = self.verification_record(policy)
        with self.assertRaisesRegex(CallsiteDecisionError, "not verifier-agent-allowed"):
            self.apply_as_verifier(policy, record)

    def test_a_record_under_a_different_policy_is_refused(self):
        policy = self.verifier_policy()
        record = self.verification_record(policy, policy_sha="sha256:" + "9" * 64)
        with self.assertRaisesRegex(CallsiteDecisionError, "different signed policy"):
            self.apply_as_verifier(policy, record)

    def test_a_same_uid_verification_is_refused(self):
        policy = self.verifier_policy()
        record = self.verification_record(policy, verifier_uid=1000)
        with self.assertRaisesRegex(CallsiteDecisionError, "OS separation"):
            self.apply_as_verifier(policy, record)

    def test_a_reviewer_that_is_not_the_verifier_is_refused(self):
        policy = self.verifier_policy()
        record = self.verification_record(policy)
        with self.assertRaisesRegex(CallsiteDecisionError, "not the verification record's verifier"):
            self.apply_as_verifier(policy, record, reviewer="someone-else")

    def test_a_non_passing_verification_record_is_refused(self):
        policy = self.verifier_policy()
        record = self.verification_record(policy)
        record["result"] = "fail"
        with self.assertRaisesRegex(CallsiteDecisionError, "not 'pass'"):
            self.apply_as_verifier(policy, record)

    # -- chainlink #296: one verification authorizes one exact batch ---------
    def test_a_wrong_artifact_kind_cannot_authorize_a_callsite_batch(self):
        policy = self.verifier_policy()
        record = self.verification_record(policy, kind="concept")
        with self.assertRaisesRegex(CallsiteDecisionError, "not 'callsite-risk-decision'"):
            self.apply_as_verifier(policy, record)

    def test_a_wrong_stage_cannot_authorize_a_callsite_batch(self):
        policy = self.verifier_policy()
        record = self.verification_record(policy, stage="stage-3")
        with self.assertRaisesRegex(CallsiteDecisionError, "stage-8a"):
            self.apply_as_verifier(policy, record)

    def test_a_record_without_a_batch_manifest_is_refused(self):
        policy = self.verifier_policy()
        record = self.verification_record(policy)
        with self.assertRaisesRegex(CallsiteDecisionError, "does not bind a call-site decision batch"):
            self.apply_as_verifier(policy, record, manifest=False)

    def test_a_changed_rationale_is_not_authorized(self):
        policy = self.verifier_policy()
        record = self.verification_record(policy)
        self.write_decisions(*[
            {"callsite_id": callsite_id, "tier": "low", "rationale": "reviewed as low"}
            for callsite_id in self.unresolved_ids()
        ])
        self.attach_batch(record)
        record["inputs"]["callsite_decisions"]["decisions"][0]["rationale"] = "something else"
        before = self.report_path.read_text()
        with self.assertRaisesRegex(CallsiteDecisionError, "does not authorize this decision batch"):
            self.apply_as_verifier(policy, record, manifest=False)
        self.assertEqual(self.report_path.read_text(), before)

    def test_an_added_target_is_not_authorized(self):
        policy = self.verifier_policy()
        record = self.verification_record(policy)
        self.write_decisions(*[
            {"callsite_id": callsite_id, "tier": "low", "rationale": "reviewed as low"}
            for callsite_id in self.unresolved_ids()
        ])
        self.attach_batch(record)
        record["inputs"]["callsite_decisions"]["decisions"].append({
            "report_id": "crates_scheduler",
            "callsite_id": "CS-EXTRA-999",
            "risk_tier": "low",
            "rationale": "not in the batch the verifier saw",
        })
        with self.assertRaisesRegex(CallsiteDecisionError, "adds"):
            self.apply_as_verifier(policy, record, manifest=False)

    def test_a_removed_target_is_not_authorized(self):
        policy = self.verifier_policy()
        record = self.verification_record(policy)
        self.write_decisions(*[
            {"callsite_id": callsite_id, "tier": "low", "rationale": "reviewed as low"}
            for callsite_id in self.unresolved_ids()
        ])
        self.attach_batch(record)
        record["inputs"]["callsite_decisions"]["decisions"].pop()
        with self.assertRaisesRegex(CallsiteDecisionError, "omits"):
            self.apply_as_verifier(policy, record, manifest=False)

    def test_changed_report_bytes_are_not_authorized(self):
        policy = self.verifier_policy()
        record = self.verification_record(policy)
        self.write_decisions(*[
            {"callsite_id": callsite_id, "tier": "low", "rationale": "reviewed as low"}
            for callsite_id in self.unresolved_ids()
        ])
        self.attach_batch(record)
        report = json.loads(self.report_path.read_text())
        # A semantic no-op rewrite still changes the bytes the verifier pinned.
        self.report_path.write_text(json.dumps(report, indent=4) + "\n")
        with self.assertRaisesRegex(CallsiteDecisionError, "report bytes changed|binding does not match"):
            self.apply_as_verifier(policy, record, manifest=False, rationale="reviewed as low")

    def test_a_changed_report_path_is_not_authorized(self):
        policy = self.verifier_policy()
        record = self.verification_record(policy)
        self.write_decisions(*[
            {"callsite_id": callsite_id, "tier": "low", "rationale": "reviewed as low"}
            for callsite_id in self.unresolved_ids()
        ])
        self.attach_batch(record)
        reports = record["inputs"]["callsite_decisions"]["reports"]
        digest = next(iter(reports.values()))
        reports["ci/results/c_static/somewhere_else.json"] = digest
        with self.assertRaisesRegex(CallsiteDecisionError, "report binding does not match|pins extra"):
            self.apply_as_verifier(policy, record, manifest=False, rationale="reviewed as low")

    def test_a_corrupt_ledger_fails_closed(self):
        policy = self.verifier_policy()
        record = self.verification_record(policy)
        self.write_decisions(*[
            {"callsite_id": callsite_id, "tier": "low", "rationale": "reviewed as low"}
            for callsite_id in self.unresolved_ids()
        ])
        self.attach_batch(record)
        decision_log_path(self.workspace).parent.mkdir(parents=True, exist_ok=True)
        decision_log_path(self.workspace).write_text("{not json}\n")
        with self.assertRaisesRegex(CallsiteDecisionError, "ledger is corrupt"):
            self.apply_as_verifier(policy, record, manifest=False, rationale="reviewed as low")

    def test_a_consumed_verification_cannot_be_replayed(self):
        policy = self.verifier_policy()
        record = self.verification_record(policy)
        self.apply_as_verifier(policy, record)
        with self.assertRaisesRegex(CallsiteDecisionError, "already been consumed"):
            self.apply_as_verifier(policy, record)

    def test_concurrent_consumption_records_only_one_decision(self):
        policy = self.verifier_policy()
        record = self.verification_record(policy)
        self.write_decisions(*[
            {"callsite_id": callsite_id, "tier": "low", "rationale": "reviewed as low"}
            for callsite_id in self.unresolved_ids()
        ])
        self.attach_batch(record)
        real_lock = callsite_decisions._decision_lock
        barrier = threading.Barrier(2)

        @contextmanager
        def gated_lock(workspace_root, log_path=None):
            # Both threads resolve and compare the batch before either enters
            # the critical section, so the second must observe the first's
            # ledger append.
            barrier.wait(timeout=10)
            with real_lock(workspace_root, log_path):
                yield

        outcomes: list[str] = []

        def worker():
            try:
                with mock.patch.object(
                    acceptance_policy,
                    "current_os_identity",
                    return_value={"uid": 1001, "username": "verifier"},
                ):
                    apply_decisions(
                        workspace_root=self.workspace,
                        reports=load_reports(
                            self.workspace, require_decision_provenance=False
                        ),
                        decisions=load_decisions_file(self.decisions_path),
                        reviewer="verifier-01",
                        issuer_kind="verifier-agent",
                        decided_at="2026-11-18",
                        verification_record=record,
                        policy=policy,
                    )
                outcomes.append("recorded")
            except CallsiteDecisionError as exc:
                outcomes.append(str(exc))

        with mock.patch.object(callsite_decisions, "_decision_lock", gated_lock):
            threads = [threading.Thread(target=worker) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=20)

        self.assertEqual(sorted(outcomes).count("recorded"), 1, outcomes)
        self.assertTrue(
            any("already been consumed" in outcome for outcome in outcomes), outcomes
        )
        ledger = decision_log_path(self.workspace).read_text().splitlines()
        self.assertEqual(len([line for line in ledger if line.strip()]), 1)

    def test_a_report_that_loses_the_verifier_evidence_is_a_gap(self):
        policy = self.verifier_policy()
        record = self.verification_record(policy)
        self.apply_as_verifier(policy, record)
        report = json.loads(self.report_path.read_text())
        row = next(
            item for item in report["callsites"]
            if item["callsite_id"] == self.unresolved_ids()[0]
        )
        del row["risk_review"]["verification_id"]
        self.write_report(report)
        self.assertTrue(
            any("verification_id" in finding for finding in self.findings()),
            self.findings(),
        )

    def test_a_recorded_decision_writes_the_tier_rationale_and_ledger(self):
        target = self.unresolved_ids()[0]
        self.write_decisions({
            "callsite_id": target,
            "tier": "low",
            "rationale": "dispatch is an intra-concept helper",
        })
        code, out, err = self.run_cli()
        self.assertEqual((code, err), (0, ""), (out, err))
        self.assertIn("recorded 1 call-site risk decision", out)

        report = json.loads(self.report_path.read_text())
        record = next(item for item in report["callsites"] if item["callsite_id"] == target)
        self.assertEqual(record["risk_tier"], "low")
        self.assertEqual(record["risk_tier_source"], "human")
        self.assertEqual(record["risk_review"], {
            "reviewer": "alice",
            "reviewed_at": "2026-11-18",
            "rationale": "dispatch is an intra-concept helper",
        })

        log = decision_log_path(self.workspace)
        entry = json.loads(log.read_text().splitlines()[-1])
        self.assertEqual(entry["reviewer"], "alice")
        self.assertEqual(entry["issuer_kind"], "human")
        self.assertEqual(entry["decided_at"], "2026-11-18")
        self.assertEqual(entry["decisions"], [{
            "report_id": "crates_scheduler",
            "callsite_id": target,
            "risk_tier": "low",
            "rationale": "dispatch is an intra-concept helper",
        }])
        self.assertEqual(
            entry["decisions_hash"],
            decisions_hash(entry["reviewer"], entry["issuer_kind"], entry["decided_at"], entry["decisions"]),
        )
        self.assertEqual(self.findings(), [])

    def test_the_writer_can_repair_a_hand_edited_human_tier(self):
        # The pilot's state: a human tier and a review block, with no ledger
        # entry and no rationale. decide-callsites must be able to fix it (so
        # provenance is not a one-way trap), and the repaired report must
        # validate afterwards.
        target = self.unresolved_ids()[0]
        report = json.loads(self.report_path.read_text())
        record = next(item for item in report["callsites"] if item["callsite_id"] == target)
        record["risk_tier"] = "low"
        record["risk_tier_source"] = "human"
        record["risk_review"] = {"reviewer": "someone", "reviewed_at": "2026-11-01"}
        self.write_report(report)
        self.assertTrue(any("rationale is missing" in finding for finding in self.findings()))
        # chainlink #226: the legacy tier is not merely untrusted metadata.
        # G1b reports it as an error, which `check` normalizes to high and
        # turns into `blocking_findings` (exit 1) -- not the info severities
        # a pre-#211 pilot was used to. This is the documented escalation;
        # the migration below is the only way back to a clean report.
        self.assertTrue(
            any(
                finding.startswith("[G1b/error]")
                and "rationale is missing" in finding
                for finding in self.findings()
            ),
            self.findings(),
        )

        self.write_decisions({
            "callsite_id": target,
            "tier": "low",
            "rationale": "open spec fn only in asserts/invariants",
        })
        code, out, err = self.run_cli()
        self.assertEqual((code, err), (0, ""), (out, err))
        self.assertEqual(self.findings(), [])

    def test_an_unknown_id_refuses_and_writes_nothing(self):
        before = self.report_path.read_text()
        self.write_decisions({
            "callsite_id": "CS-SCHEDULER-DISPATCH-999",
            "tier": "low",
            "rationale": "does not exist",
        })
        code, _out, err = self.run_cli()
        self.assertEqual(code, 2)
        self.assertIn("no such call site", err)
        self.assertEqual(self.report_path.read_text(), before)
        self.assertFalse(decision_log_path(self.workspace).exists())

    def test_one_bad_id_refuses_the_whole_set(self):
        target = self.unresolved_ids()[0]
        before = self.report_path.read_text()
        self.write_decisions(
            {"callsite_id": target, "tier": "low", "rationale": "valid"},
            {"callsite_id": "CS-SCHEDULER-DISPATCH-999", "tier": "low", "rationale": "unknown"},
        )
        code, _out, err = self.run_cli()
        self.assertEqual(code, 2)
        self.assertIn("CS-SCHEDULER-DISPATCH-999", err)
        self.assertEqual(self.report_path.read_text(), before)
        self.assertFalse(decision_log_path(self.workspace).exists())

    def test_a_stale_report_is_refused_with_the_refresh_action(self):
        source = self.crate_root / "src" / "lib.rs"
        source.write_text(source.read_text() + "\n// changed after extraction\n")
        target = self.unresolved_ids()[0]
        self.write_decisions({"callsite_id": target, "tier": "low", "rationale": "r"})
        code, _out, err = self.run_cli()
        self.assertEqual(code, 2)
        self.assertIn("source binding is stale", err)
        self.assertIn("extract-c-static", err)

    def test_a_definite_direct_call_has_no_tier_to_decide(self):
        resolved = next(
            record["callsite_id"] for record in self.report["callsites"]
            if record["call_class"] == "definite-direct-call"
        )
        self.write_decisions({"callsite_id": resolved, "tier": "low", "rationale": "not applicable"})
        reports = load_reports(self.workspace, require_decision_provenance=False)
        with self.assertRaises(CallsiteDecisionError) as raised:
            apply_decisions(
                workspace_root=self.workspace,
                reports=reports,
                decisions=load_decisions_file(self.decisions_path),
                reviewer="alice",
            )
        self.assertIn("definite-direct-call", str(raised.exception))

    def test_an_id_in_two_reports_is_ambiguous_without_a_report_id(self):
        second_root = self.workspace / "crates" / "scheduler_two"
        (second_root / "src").mkdir(parents=True)
        shutil.copyfile(FIXTURE, second_root / "src" / "lib.rs")
        second = extract_crate(
            second_root, self.workspace, "crates_scheduler_two", "crates/scheduler_two", CONFIG_SCOPE
        )
        second_path = callsite_report_dir_for(self.workspace) / "crates_scheduler_two.json"
        second_path.write_text(json.dumps(second, indent=2) + "\n")

        target = self.unresolved_ids()[0]
        self.write_decisions({"callsite_id": target, "tier": "low", "rationale": "ambiguous"})
        with self.assertRaises(CallsiteDecisionError) as raised:
            apply_decisions(
                workspace_root=self.workspace,
                reports=load_reports(self.workspace, require_decision_provenance=False),
                decisions=load_decisions_file(self.decisions_path),
                reviewer="alice",
            )
        self.assertIn("more than one report", str(raised.exception))

        # The explicit report_id resolves it.
        self.write_decisions({
            "report_id": "crates_scheduler",
            "callsite_id": target,
            "tier": "low",
            "rationale": "disambiguated",
        })
        entry, count = apply_decisions(
            workspace_root=self.workspace,
            reports=load_reports(self.workspace, require_decision_provenance=False),
            decisions=load_decisions_file(self.decisions_path),
            reviewer="alice",
        )
        self.assertEqual(count, 1)
        self.assertEqual(entry["decisions"][0]["report_id"], "crates_scheduler")

    def test_a_human_tier_with_no_ledger_entry_is_rejected_by_validation(self):
        target = self.unresolved_ids()[0]
        report = json.loads(self.report_path.read_text())
        record = next(item for item in report["callsites"] if item["callsite_id"] == target)
        record["risk_tier"] = "low"
        record["risk_tier_source"] = "human"
        record["risk_review"] = {
            "reviewer": "alice",
            "reviewed_at": "2026-11-18",
            "rationale": "hand edited",
        }
        self.write_report(report)
        findings = self.findings()
        self.assertTrue(any("no matching decision is recorded" in finding for finding in findings), findings)
        self.assertTrue(any("decide-callsites" in finding for finding in findings), findings)

    def test_a_tier_that_disagrees_with_the_ledger_is_rejected(self):
        target = self.unresolved_ids()[0]
        self.write_decisions({
            "callsite_id": target, "tier": "low", "rationale": "recorded reason",
        })
        self.assertEqual(self.run_cli()[0], 0)

        report = json.loads(self.report_path.read_text())
        record = next(item for item in report["callsites"] if item["callsite_id"] == target)
        record["risk_tier"] = "medium"
        self.write_report(report)
        findings = self.findings()
        self.assertTrue(any("does not match the latest decision" in finding for finding in findings), findings)

    def test_the_latest_decision_supersedes_an_earlier_one(self):
        target = self.unresolved_ids()[0]
        self.write_decisions({"callsite_id": target, "tier": "low", "rationale": "first"})
        self.assertEqual(self.run_cli()[0], 0)
        self.write_decisions({"callsite_id": target, "tier": "high", "rationale": "second"})
        self.assertEqual(self.run_cli()[0], 0)
        self.assertEqual(self.findings(), [])

        report = json.loads(self.report_path.read_text())
        record = next(item for item in report["callsites"] if item["callsite_id"] == target)
        self.assertEqual(record["risk_tier"], "high")
        self.assertEqual(record["risk_review"]["rationale"], "second")

    def test_a_damaged_ledger_line_is_not_trusted(self):
        target = self.unresolved_ids()[0]
        self.write_decisions({"callsite_id": target, "tier": "low", "rationale": "r"})
        self.assertEqual(self.run_cli()[0], 0)
        log = decision_log_path(self.workspace)
        with log.open("a") as stream:
            stream.write("{not json}\n")
        findings = self.findings()
        self.assertTrue(any("is not valid JSON" in finding for finding in findings), findings)

    def test_a_tampered_ledger_entry_is_not_trusted(self):
        target = self.unresolved_ids()[0]
        self.write_decisions({"callsite_id": target, "tier": "low", "rationale": "r"})
        self.assertEqual(self.run_cli()[0], 0)
        log = decision_log_path(self.workspace)
        entry = json.loads(log.read_text())
        entry["decisions"][0]["risk_tier"] = "critical"
        log.write_text(json.dumps(entry) + "\n")
        findings = self.findings()
        self.assertTrue(any("does not hash to its own decisions" in finding for finding in findings), findings)

    def test_re_extraction_preserves_the_decision_and_its_provenance(self):
        target = self.unresolved_ids()[0]
        self.write_decisions({
            "callsite_id": target,
            "tier": "low",
            "rationale": "intra-concept inherent helper",
        })
        self.assertEqual(self.run_cli()[0], 0)

        regenerated = self.extract(previous=json.loads(self.report_path.read_text()))
        self.write_report(regenerated)
        record = next(item for item in regenerated["callsites"] if item["callsite_id"] == target)
        self.assertEqual(record["risk_tier"], "low")
        self.assertEqual(record["risk_tier_source"], "human")
        self.assertEqual(record["risk_review"]["rationale"], "intra-concept inherent helper")
        self.assertEqual(self.findings(), [])

    def test_issuer_kind_supervisor_is_not_accepted_by_the_parser(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), self.assertRaises(SystemExit) as raised:
            pipeline.main([
                "--workspace", str(self.workspace),
                "decide-callsites", "--decisions", str(self.decisions_path),
                "--reviewer", "alice", "--issuer-kind", "supervisor",
            ])
        self.assertEqual(raised.exception.code, 2)

    def test_verifier_agent_requires_a_verification_id(self):
        self.write_decisions({
            "callsite_id": self.unresolved_ids()[0],
            "tier": "low",
            "rationale": "low-risk helper",
        })
        code, _out, err = self.run_cli([
            "--decisions", str(self.decisions_path),
            "--reviewer", "verifier-01",
            "--issuer-kind", "verifier-agent",
            "--decided-at", "2026-11-18",
        ])
        self.assertEqual(code, 2)
        self.assertIn("requires --verification-id", err)

    def test_all_decisions_can_clear_the_gate_r1_g16_decision_tier(self):
        import gate_r1_g16

        findings, _counts = gate_r1_g16.gate_workspace(
            self.workspace,
            {self.crate_dir: self.workspace / self.crate_dir / "specs" / "_interactions"},
        )
        self.assertTrue(any(f.severity == "decision" for f in findings), [str(f) for f in findings])
        errors_before = {str(f) for f in findings if f.severity == "error"}

        self.decide_all(tier="low")
        findings, _counts = gate_r1_g16.gate_workspace(
            self.workspace,
            {self.crate_dir: self.workspace / self.crate_dir / "specs" / "_interactions"},
        )
        self.assertFalse(any(f.severity == "decision" for f in findings), [str(f) for f in findings])
        # The unresolved sites are now accepted limitations; the fixture's
        # genuinely undeclared cross-concept calls still block, unchanged.
        self.assertEqual({str(f) for f in findings if f.severity == "error"}, errors_before)

    def test_a_verifier_agent_source_on_a_human_entry_is_a_gap(self):
        target = self.unresolved_ids()[0]
        self.write_decisions(
            {"callsite_id": target, "tier": "low", "rationale": "human decision"}
        )
        self.assertEqual(self.run_cli()[0], 0)
        report = json.loads(self.report_path.read_text())
        row = next(item for item in report["callsites"] if item["callsite_id"] == target)
        row["risk_tier_source"] = "verifier-agent"
        self.write_report(report)
        findings = self.findings()
        self.assertTrue(
            any(
                "risk_tier_source" in finding
                and "does not match the latest decision" in finding
                for finding in findings
            ),
            findings,
        )

    def test_a_human_source_on_a_verifier_agent_entry_is_a_gap(self):
        policy = self.verifier_policy()
        record = self.verification_record(policy)
        self.apply_as_verifier(policy, record)
        report = json.loads(self.report_path.read_text())
        row = next(
            item for item in report["callsites"]
            if item["callsite_id"] == self.unresolved_ids()[0]
        )
        self.assertEqual(row["risk_tier_source"], "verifier-agent")
        self.assertEqual(self.findings(), [])
        row["risk_tier_source"] = "human"
        self.write_report(report)
        findings = self.findings()
        self.assertTrue(
            any(
                "risk_tier_source" in finding
                and "does not match the latest decision" in finding
                for finding in findings
            ),
            findings,
        )


class DecisionDocumentPathTest(unittest.TestCase):
    def test_the_ledger_is_workspace_scoped(self):
        workspace = Path("/tmp/example-workspace")
        self.assertEqual(
            decision_log_path(workspace),
            workspace / DECISION_LOG_RELATIVE,
        )
        self.assertEqual(decision_log_path(workspace), workspace / "ci" / "results" / "callsite_decisions.jsonl")


if __name__ == "__main__":
    unittest.main()
