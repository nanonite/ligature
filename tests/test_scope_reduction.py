"""Regression tests for the unverifiable-region ledger and its two human
checkpoints (chainlink #232 slice A, #238).

Subject under test: scripts/scope_reduction.py and the `reduce-scope` /
`restore-scope` pipeline routes. The properties pinned here are the ones
the ledger's authority rests on: the region must exist in the canonical
work-package manifest, evidence is hash-pinned and re-read on restore,
the chain detects an edited entry, a region is restored only once, and a
restore is accepted only under a strictly newer tool pin.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))

import pipeline
import scope_reduction
from schema_utils import make_validator

MANIFEST_REL = "ci/manifest/WP-SCHED-001.json"
LEDGER_REL = scope_reduction.LEDGER_RELATIVE
FUNCTION = "scheduler::TaskQueue::pop_ready"
OBLIGATION = "TaskQueue.C003"
EVIDENCE_REL = "analysis/kani-attempt.log"
UPGRADED_EVIDENCE_REL = "analysis/kani-0.68-attempt.log"
OLD_VERSION = "kani 0.67.0 / CBMC 6.8.0"
NEW_VERSION = "kani 0.68.0 / CBMC 6.9.0"


def _manifest() -> dict:
    return {
        "schema": "work-package-manifest/1.0",
        "work_package": "WP-SCHED-001",
        "functions": [FUNCTION, "scheduler::TaskQueue::push"],
        "obligations": [OBLIGATION, "BR-SCHED-TQ-001"],
        "definition_of_done": {
            "provided_guarantees": [{"obligation_id": OBLIGATION}],
            "required_guarantees": [{"obligation_id": "Scheduler.C001"}],
            "required_preconditions_to_establish": [{"bridge_id": "BR-SCHED-TQ-001"}],
        },
    }


class Workspace:
    def __init__(self, root: Path):
        self.root = root
        manifest = root / MANIFEST_REL
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text(json.dumps(_manifest(), indent=2) + "\n")
        evidence = root / EVIDENCE_REL
        evidence.parent.mkdir(parents=True, exist_ok=True)
        evidence.write_text("kani 0.67.0 failed: unsupported SSSE3 intrinsic\n")
        (root / UPGRADED_EVIDENCE_REL).write_text("kani 0.68.0 lowered the intrinsic\n")
        profile = root / "specs" / "_closure" / "snappy-core.json"
        profile.parent.mkdir(parents=True, exist_ok=True)
        profile.write_text(json.dumps({"cluster": "snappy-core", "work_packages": ["WP-SCHED-001"]}))

    @property
    def ledger(self) -> Path:
        return self.root / LEDGER_REL

    @property
    def manifest(self) -> Path:
        return self.root / MANIFEST_REL

    def run(self, *args: str) -> tuple[int, str, str]:
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = pipeline.main(["--workspace", str(self.root), *args])
        return code, stdout.getvalue(), stderr.getvalue()

    def reduce(self, **overrides) -> dict:
        kwargs = {
            "workspace_root": self.root,
            "cluster": "snappy-core",
            "work_package": "WP-SCHED-001",
            "functions": [FUNCTION],
            "obligation_ids": [],
            "reason": "Kani 0.67 cannot lower the SSSE3 pshufb intrinsic.",
            "capability_gap": "kani-ssse3-intrinsic-lowering",
            "evidence_path": EVIDENCE_REL,
            "verifier": "kani",
            "tool_version": OLD_VERSION,
            "reviewer": "alice",
        }
        kwargs.update(overrides)
        return scope_reduction.reduce_scope(**kwargs)

    def restore(self, reduction_id: str, **overrides) -> dict:
        kwargs = {
            "workspace_root": self.root,
            "reduction_id": reduction_id,
            "evidence_path": UPGRADED_EVIDENCE_REL,
            "tool_version": NEW_VERSION,
            "reviewer": "alice",
        }
        kwargs.update(overrides)
        return scope_reduction.restore_scope(**kwargs)

    def reduce_args(self, *extra: str) -> tuple[str, ...]:
        return (
            "reduce-scope",
            "--cluster",
            "snappy-core",
            "--work-package",
            "WP-SCHED-001",
            "--function",
            FUNCTION,
            "--reason",
            "Kani 0.67 cannot lower the SSSE3 pshufb intrinsic.",
            "--capability-gap",
            "kani-ssse3-intrinsic-lowering",
            "--evidence",
            EVIDENCE_REL,
            "--verifier",
            "kani",
            "--tool-version",
            OLD_VERSION,
            "--reviewer",
            "alice",
            *extra,
        )

    def restore_args(self, reduction_id: str, *extra: str) -> tuple[str, ...]:
        return (
            "restore-scope",
            "--reduction-id",
            reduction_id,
            "--evidence",
            UPGRADED_EVIDENCE_REL,
            "--tool-version",
            NEW_VERSION,
            "--reviewer",
            "alice",
            *extra,
        )


class ScopeReductionTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workspace = Workspace(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def _entries(self) -> list[dict]:
        return scope_reduction.read_ledger(self.workspace.root)

    def _assert_schema_valid(self, entry: dict) -> None:
        validator = make_validator(scope_reduction.entry_schema())
        errors = list(validator.iter_errors(entry))
        self.assertEqual(errors, [], [error.message for error in errors])


class ReduceScopeTest(ScopeReductionTestCase):
    def test_records_genesis_entry_with_hash_chain_and_pinned_evidence(self):
        entry = self.workspace.reduce()

        self.assertEqual(entry["action"], "reduce")
        self.assertIsNone(entry["prev_entry_hash"])
        self.assertEqual(entry["entry_hash"], scope_reduction.entry_hash(entry))
        self.assertEqual(entry["functions"], [FUNCTION])
        self.assertEqual(entry["obligation_ids"], [])
        self.assertEqual(entry["capability_gap"], "kani-ssse3-intrinsic-lowering")
        self.assertEqual(entry["verifier"], "kani")
        self.assertEqual(entry["tool_version"], OLD_VERSION)
        self.assertTrue(entry["reduction_id"].startswith("SR-"))
        expected_sha = "sha256:" + hashlib.sha256(
            (self.workspace.root / EVIDENCE_REL).read_bytes()
        ).hexdigest()
        self.assertEqual(entry["evidence"]["sha256"], expected_sha)
        self._assert_schema_valid(entry)

        on_disk = self._entries()
        self.assertEqual(on_disk, [entry])

    def test_second_reduction_chains_to_the_previous_entry(self):
        first = self.workspace.reduce()
        second = self.workspace.reduce(
            functions=["scheduler::TaskQueue::push"],
            obligation_ids=[OBLIGATION],
        )

        self.assertEqual(second["prev_entry_hash"], first["entry_hash"])
        self.assertNotEqual(second["reduction_id"], first["reduction_id"])
        self.assertEqual(second["entry_hash"], scope_reduction.entry_hash(second))
        self.assertEqual(self._entries(), [first, second])

    def test_manifest_is_never_edited(self):
        before = self.workspace.manifest.read_bytes()
        self.workspace.reduce()
        self.assertEqual(self.workspace.manifest.read_bytes(), before)

    def test_refuses_a_function_the_manifest_does_not_declare(self):
        with self.assertRaises(scope_reduction.ScopeReductionError) as raised:
            self.workspace.reduce(functions=["scheduler::TaskQueue::missing"])
        self.assertIn("does not declare function", str(raised.exception))
        self.assertFalse(self.workspace.ledger.exists())

    def test_refuses_an_obligation_the_manifest_does_not_declare(self):
        with self.assertRaises(scope_reduction.ScopeReductionError) as raised:
            self.workspace.reduce(obligation_ids=["Unknown.C999"])
        self.assertIn("does not provide obligation", str(raised.exception))
        self.assertFalse(self.workspace.ledger.exists())

    def test_accepts_a_provided_guarantee_obligation(self):
        entry = self.workspace.reduce(functions=[], obligation_ids=[OBLIGATION])
        self.assertEqual(entry["obligation_ids"], [OBLIGATION])

    def test_refuses_required_guarantees_and_bridge_preconditions(self):
        """Review of #232: regeneration subtracts only provided guarantees, so a
        reduction of anything else would be recorded but change nothing."""
        for obligation in ("Scheduler.C001", "BR-SCHED-TQ-001"):
            with self.subTest(obligation=obligation):
                with self.assertRaises(scope_reduction.ScopeReductionError) as raised:
                    self.workspace.reduce(functions=[], obligation_ids=[obligation])
                self.assertIn("does not provide", str(raised.exception))
        self.assertFalse(self.workspace.ledger.exists())

    def test_refuses_a_cluster_that_does_not_own_the_work_package(self):
        other = self.workspace.root / "specs" / "_closure" / "other-core.json"
        other.write_text(json.dumps({"cluster": "other-core", "work_packages": ["WP-OTHER-001"]}))
        for cluster, needle in (("other-core", "does not own"), ("no-such-core", "no closure profile")):
            with self.subTest(cluster=cluster):
                with self.assertRaises(scope_reduction.ScopeReductionError) as raised:
                    self.workspace.reduce(cluster=cluster)
                self.assertIn(needle, str(raised.exception))
        self.assertFalse(self.workspace.ledger.exists())

    def test_concurrent_reductions_keep_one_chain(self):
        """Review of #232: the read-verify-append runs under one lock, so two
        concurrent verbs cannot chain to the same predecessor."""
        import threading

        errors = []

        def reduce_one(function):
            try:
                self.workspace.reduce(functions=[function])
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [
            threading.Thread(target=reduce_one, args=(name,))
            for name in (FUNCTION, "scheduler::TaskQueue::push")
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(scope_reduction.read_ledger(self.workspace.root)), 2)

    def test_re_reducing_an_active_region_names_the_existing_reduction(self):
        first = self.workspace.reduce()
        payload = _manifest()
        payload["functions"] = ["scheduler::TaskQueue::push"]  # as regenerated
        self.workspace.manifest.write_text(json.dumps(payload) + "\n")
        with self.assertRaises(scope_reduction.ScopeReductionError) as raised:
            self.workspace.reduce()
        self.assertIn(first["reduction_id"], str(raised.exception))
        self.assertIn("already reduced", str(raised.exception))

    def test_evidence_path_must_match_the_schema_pattern(self):
        spaced = self.workspace.root / "analysis" / "attempt log.txt"
        spaced.write_text("x\n")
        with self.assertRaises(scope_reduction.ScopeReductionError) as raised:
            self.workspace.reduce(evidence_path="analysis/attempt log.txt")
        self.assertIn("may contain only", str(raised.exception))

    def test_version_comparison_sees_every_pinned_component(self):
        key = scope_reduction.version_key
        self.assertLess(key("kani 0.67.0 / CBMC 6.8.0"), key("kani 0.67.0 / CBMC 6.9.0"))
        self.assertLess(key("0.68.0-rc2"), key("0.68.0-rc10"))
        self.assertLess(key("0.68.0-rc10"), key("0.68.0"))

    def test_refuses_a_missing_manifest(self):
        self.workspace.manifest.unlink()
        with self.assertRaises(scope_reduction.ScopeReductionError) as raised:
            self.workspace.reduce()
        self.assertIn("no work-package manifest", str(raised.exception))

    def test_refuses_a_manifest_for_a_different_work_package(self):
        payload = _manifest()
        payload["work_package"] = "WP-OTHER-001"
        self.workspace.manifest.write_text(json.dumps(payload) + "\n")
        with self.assertRaises(scope_reduction.ScopeReductionError) as raised:
            self.workspace.reduce()
        self.assertIn("declares work_package", str(raised.exception))

    def test_refuses_missing_evidence(self):
        with self.assertRaises(scope_reduction.ScopeReductionError) as raised:
            self.workspace.reduce(evidence_path="analysis/missing.log")
        self.assertIn("does not exist", str(raised.exception))

    def test_refuses_evidence_that_escapes_the_workspace(self):
        with self.assertRaises(scope_reduction.ScopeReductionError) as raised:
            self.workspace.reduce(evidence_path="../outside.log")
        self.assertIn("workspace-relative", str(raised.exception))
        with self.assertRaises(scope_reduction.ScopeReductionError):
            self.workspace.reduce(evidence_path="/etc/passwd")

    def test_refuses_a_region_with_no_member(self):
        with self.assertRaises(scope_reduction.ScopeReductionError) as raised:
            self.workspace.reduce(functions=[], obligation_ids=[])
        self.assertIn("at least one --function or --obligation", str(raised.exception))

    def test_refuses_missing_reviewer(self):
        with self.assertRaises(scope_reduction.ScopeReductionError) as raised:
            self.workspace.reduce(reviewer="   ")
        self.assertIn("--reviewer", str(raised.exception))

    def test_refuses_an_unorderable_tool_version(self):
        with self.assertRaises(scope_reduction.ScopeReductionError) as raised:
            self.workspace.reduce(tool_version="not-a-version")
        self.assertIn("no comparable numeric version", str(raised.exception))

    def test_refuses_to_reduce_an_already_active_region(self):
        first = self.workspace.reduce()
        with self.assertRaises(scope_reduction.ScopeReductionError) as raised:
            self.workspace.reduce()
        self.assertIn("already reduced", str(raised.exception))
        self.assertIn(first["reduction_id"], str(raised.exception))
        self.assertEqual(self._entries(), [first])


class RestoreScopeTest(ScopeReductionTestCase):
    def test_restore_records_the_widening_and_deactivates_the_region(self):
        reduction = self.workspace.reduce()
        restore = self.workspace.restore(reduction["reduction_id"])

        self.assertEqual(restore["action"], "restore")
        self.assertEqual(restore["restores"], reduction["reduction_id"])
        self.assertEqual(restore["functions"], reduction["functions"])
        self.assertEqual(restore["obligation_ids"], reduction["obligation_ids"])
        self.assertEqual(restore["cluster"], reduction["cluster"])
        self.assertEqual(restore["work_package"], reduction["work_package"])
        self.assertEqual(restore["verifier"], reduction["verifier"])
        self.assertEqual(restore["capability_gap"], reduction["capability_gap"])
        self.assertEqual(restore["tool_version"], NEW_VERSION)
        self.assertNotEqual(restore["reduction_id"], reduction["reduction_id"])
        self.assertEqual(restore["prev_entry_hash"], reduction["entry_hash"])
        self.assertEqual(restore["entry_hash"], scope_reduction.entry_hash(restore))
        self._assert_schema_valid(reduction)
        self._assert_schema_valid(restore)
        self.assertEqual(scope_reduction.active_scope_reductions(self.workspace.root), [])

    def test_refuses_an_equal_tool_version(self):
        reduction = self.workspace.reduce()
        with self.assertRaises(scope_reduction.ScopeReductionError) as raised:
            self.workspace.restore(reduction["reduction_id"], tool_version=OLD_VERSION)
        self.assertIn("not strictly newer", str(raised.exception))
        self.assertEqual(len(self._entries()), 1)

    def test_refuses_an_older_tool_version(self):
        reduction = self.workspace.reduce()
        with self.assertRaises(scope_reduction.ScopeReductionError) as raised:
            self.workspace.restore(reduction["reduction_id"], tool_version="kani 0.66.0")
        self.assertIn("upgrade-only", str(raised.exception))
        self.assertEqual(len(self._entries()), 1)

    def test_refuses_an_unknown_reduction_id(self):
        with self.assertRaises(scope_reduction.ScopeReductionError) as raised:
            self.workspace.restore("SR-0000000000000000")
        self.assertIn("names no entry", str(raised.exception))

    def test_refuses_a_malformed_reduction_id(self):
        with self.assertRaises(scope_reduction.ScopeReductionError) as raised:
            self.workspace.restore("not-an-id")
        self.assertIn("is not a scope-reduction id", str(raised.exception))

    def test_refuses_to_restore_a_restore_entry(self):
        reduction = self.workspace.reduce()
        restore = self.workspace.restore(reduction["reduction_id"])
        with self.assertRaises(scope_reduction.ScopeReductionError) as raised:
            self.workspace.restore(restore["reduction_id"])
        self.assertIn("names a restore entry", str(raised.exception))

    def test_refuses_an_already_restored_reduction(self):
        reduction = self.workspace.reduce()
        first_restore = self.workspace.restore(reduction["reduction_id"])
        with self.assertRaises(scope_reduction.ScopeReductionError) as raised:
            self.workspace.restore(reduction["reduction_id"])
        self.assertIn("already restored", str(raised.exception))
        self.assertIn(first_restore["reduction_id"], str(raised.exception))
        self.assertEqual(len(self._entries()), 2)

    def test_refuses_when_the_reduction_evidence_no_longer_matches(self):
        reduction = self.workspace.reduce()
        (self.workspace.root / EVIDENCE_REL).write_text("rewritten evidence\n")
        with self.assertRaises(scope_reduction.ScopeReductionError) as raised:
            self.workspace.restore(reduction["reduction_id"])
        self.assertIn("no longer matches its recorded hash", str(raised.exception))
        self.assertEqual(len(self._entries()), 1)

    def test_refuses_a_tampered_ledger_chain(self):
        reduction = self.workspace.reduce()
        lines = self.workspace.ledger.read_text().splitlines()
        entry = json.loads(lines[0])
        entry["reason"] = "quietly changed after the fact"
        self.workspace.ledger.write_text(json.dumps(entry) + "\n")

        with self.assertRaises(scope_reduction.ScopeReductionError) as raised:
            self.workspace.restore(reduction["reduction_id"])
        self.assertIn("does not hash to its own content", str(raised.exception))

    def test_refuses_a_broken_prev_hash_chain(self):
        self.workspace.reduce()
        self.workspace.reduce(functions=["scheduler::TaskQueue::push"])
        lines = self.workspace.ledger.read_text().splitlines()
        broken = json.loads(lines[1])
        broken["prev_entry_hash"] = None
        # Keep the entry hash internally consistent so only the chain link is wrong.
        broken["entry_hash"] = scope_reduction.entry_hash(broken)
        self.workspace.ledger.write_text(lines[0] + "\n" + json.dumps(broken) + "\n")

        with self.assertRaises(scope_reduction.ScopeReductionError) as raised:
            scope_reduction.read_ledger(self.workspace.root)
        self.assertIn("does not chain to the preceding entry", str(raised.exception))

    def test_region_can_be_reduced_again_after_a_restore(self):
        first = self.workspace.reduce()
        restore = self.workspace.restore(first["reduction_id"])
        second = self.workspace.reduce()
        self.assertNotEqual(second["reduction_id"], first["reduction_id"])
        self.assertEqual(
            [entry["reduction_id"] for entry in scope_reduction.active_scope_reductions(self.workspace.root)],
            [second["reduction_id"]],
        )
        self.assertEqual(len(self._entries()), 3)
        self.assertEqual(self._entries()[1]["reduction_id"], restore["reduction_id"])

    def test_empty_reviewer_is_refused(self):
        reduction = self.workspace.reduce()
        with self.assertRaises(scope_reduction.ScopeReductionError) as raised:
            self.workspace.restore(reduction["reduction_id"], reviewer="")
        self.assertIn("--reviewer", str(raised.exception))


class VersionOrderingTest(unittest.TestCase):
    def test_dotted_versions_order_numerically(self):
        self.assertGreater(
            scope_reduction.version_key("0.68.0"), scope_reduction.version_key("0.67.0")
        )
        self.assertLess(
            scope_reduction.version_key("0.9.0"), scope_reduction.version_key("0.10.0")
        )

    def test_verifier_prefix_and_build_suffix_are_ignored(self):
        # The tool prefix is ignored; every numbered component of a compound
        # pin still counts, so the same pin compares equal to itself only.
        self.assertEqual(
            scope_reduction.version_key("kani 0.67.0"),
            scope_reduction.version_key("0.67.0"),
        )
        self.assertNotEqual(
            scope_reduction.version_key("kani 0.67.0 / CBMC 6.8.0"),
            scope_reduction.version_key("0.67.0"),
        )

    def test_trailing_zero_components_are_equal(self):
        self.assertEqual(
            scope_reduction.version_key("1.0"), scope_reduction.version_key("1.0.0")
        )

    def test_dates_compare_by_component(self):
        self.assertGreater(
            scope_reduction.version_key("nightly-2026-05-01"),
            scope_reduction.version_key("nightly-2025-12-31"),
        )

    def test_prerelease_sorts_below_the_release(self):
        self.assertLess(
            scope_reduction.version_key("0.68.0-rc1"), scope_reduction.version_key("0.68.0")
        )

    def test_unorderable_value_is_refused(self):
        with self.assertRaises(scope_reduction.ScopeReductionError):
            scope_reduction.version_key("latest")


class PipelineRouteTest(ScopeReductionTestCase):
    def test_reduce_scope_cli_records_and_prints_the_entry(self):
        code, output, error = self.workspace.run(*self.workspace.reduce_args())
        self.assertEqual(code, 0, error)
        self.assertIn("recorded scope reduction: SR-", output)
        self.assertIn("cluster: snappy-core / work package: WP-SCHED-001", output)
        self.assertIn("ledger:", output)
        self.assertEqual(len(self._entries()), 1)

    def test_restore_scope_cli_records_the_widening(self):
        reduction = self.workspace.reduce()
        code, output, error = self.workspace.run(
            *self.workspace.restore_args(reduction["reduction_id"])
        )
        self.assertEqual(code, 0, error)
        self.assertIn("recorded scope restoration: SR-", output)
        self.assertIn(f"(restores {reduction['reduction_id']})", output)
        self.assertEqual(len(self._entries()), 2)

    def test_reduce_scope_refusal_exits_two_and_writes_nothing(self):
        args = list(self.workspace.reduce_args())
        args[args.index("--function") + 1] = "scheduler::TaskQueue::missing"
        code, output, error = self.workspace.run(*args)
        self.assertEqual(code, 2)
        self.assertIn("does not declare function", error)
        self.assertEqual(output, "")
        self.assertFalse(self.workspace.ledger.exists())

    def test_restore_scope_refusal_exits_two_and_writes_nothing(self):
        reduction = self.workspace.reduce()
        code, _output, error = self.workspace.run(
            *self.workspace.restore_args(reduction["reduction_id"], "--tool-version", OLD_VERSION)
        )
        # The repeated --tool-version makes argparse keep the last one.
        self.assertEqual(code, 2)
        self.assertIn("not strictly newer", error)
        self.assertEqual(len(self._entries()), 1)

    def test_commands_are_registered_without_json_support(self):
        registered = pipeline.registered_commands()
        self.assertIn("reduce-scope", registered)
        self.assertIn("restore-scope", registered)
        for name in ("reduce-scope", "restore-scope"):
            options = {
                option
                for action in registered[name]._actions
                for option in action.option_strings
            }
            self.assertNotIn("--json", options)


if __name__ == "__main__":
    unittest.main()
