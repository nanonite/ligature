"""Isolated verifier runs (plan.md §8.6 step 3, chainlink #219)."""
import dataclasses
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import verifier_run  # noqa: E402
from schema_utils import make_validator  # noqa: E402


def _manifest(harness="creusot", features=("default",)):
    evidence_kind = {
        "creusot": "creusot-deductive-check",
        "verus": "verus-deductive-check",
        "kani": "kani-bounded-model-check",
    }[("kani" if harness.startswith("kani_") else harness)]
    return {
        "schema": "work-package-manifest/1.0",
        "work_package": "WP-DEMO",
        "issue": "chainlink:1",
        "depends_on": [],
        "coupling_notes": [],
        "scheduling_rule": "reverse-dependency-order",
        "functions": ["demo::run"],
        "obligations": ["Demo.C001"],
        "provenance": {
            "base_commit": "a1b2c3d",
            "promotion_id": "PROM-DEMO-001",
            "artifact_set_hash": "sha256:" + "2" * 64,
            "toolchain": "nightly-2026-05-01",
            "target": "x86_64-unknown-linux-gnu",
            "features": list(features),
        },
        "gate_integrity": [{"runner": "scripts/gate_g14.py", "hash": "sha256:" + "3" * 64}],
        "write_policy": {
            "allowed_write_set": ["crates/demo/src/"],
            "protected_write_set": [],
            "on_conflict": "raise_change_request",
        },
        "definition_of_done": {
            "provided_guarantees": [
                {
                    "obligation_id": "Demo.C001",
                    "required_assurance": {
                        "required_claims": ["postcondition-holds"],
                        "accepted_evidence_kinds": [evidence_kind],
                    },
                    "harness": harness,
                }
            ],
            "required_preconditions_to_establish": [],
            "required_guarantees": [],
            "trusted_assumptions": [],
        },
        "gates": [{"id": "prove", "runner": "cargo", "args": [harness]}],
        "failure_policy": {
            "verifier_timeout": "raise_change_request(kind=budget_or_assumption)",
            "obligation_unprovable": "raise_change_request(kind=contract_revision)",
            "missing_callee_guarantee": "raise_change_request(kind=missing_contract)",
            "unintended_call_edge": "raise_change_request(kind=interaction_revision)",
            "unresolved_callsite": "raise_change_request(kind=callsite_unresolved)",
            "forbidden": [],
        },
        "report": {
            "emit": "ci/results/WP-DEMO.json",
            "per_obligation_assurance_record": True,
        },
    }


def _descriptor(toolchains=None):
    data = {
        "schema_version": "1.0",
        "project": {"name": "verifier-run-fixture", "crate_naming_convention": "demo"},
        "mode": "greenfield",
        "crates": [
            {
                "crate_dir": "crates/demo",
                "contracts_crate": "contracts",
                "specs_search_root": "crates/demo/specs",
            }
        ],
        "verifier_policy": {"default": "creusot"},
        "compatibility_policy": {"reliance_policy_path": "docs/reliance-policy.md"},
        "write_set": {"allowed_roots": ["crates/demo/src"], "protected_roots": []},
        "gate_integrity": [],
        "review": {"reviewer": "alice", "reviewed_at": "2026-09-04"},
    }
    if toolchains is not None:
        data["toolchains"] = toolchains
    return data


class VerifierRunFixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "crates/demo/src").mkdir(parents=True)
        (self.root / "ci/manifest").mkdir(parents=True)
        (self.root / "crates/demo/Cargo.toml").write_text(
            '[package]\nname = "demo"\nversion = "0.1.0"\nedition = "2021"\n'
            '[lib]\nname = "demo"\n'
        )
        (self.root / "crates/demo/src/lib.rs").write_text("pub fn run() {}\n")
        (self.root / "ci/manifest/WP-DEMO.json").write_text(json.dumps(_manifest()))
        (self.root / "project-descriptor.json").write_text(json.dumps(_descriptor()))
        subprocess.run(
            [
                "cargo",
                "generate-lockfile",
                "--offline",
                "--manifest-path",
                str(self.root / "crates/demo/Cargo.toml"),
            ],
            check=True,
            capture_output=True,
        )
        self.fake = self.root / "fake-cargo.py"
        self.fake.write_text(
            "#!/usr/bin/env python3\n"
            "import json\n"
            "import pathlib\n"
            "import sys\n"
            "import time\n"
            "root = pathlib.Path.cwd()\n"
            "mode = (root / 'fake-mode').read_text().strip() if (root / 'fake-mode').exists() else 'ok'\n"
            "if mode == 'fail':\n"
            "    print('synthetic verifier failure', file=sys.stderr)\n"
            "    raise SystemExit(1)\n"
            "if mode == 'slow':\n"
            "    time.sleep(0.25)\n"
            "args = sys.argv[1:]\n"
            "if mode == 'mutate':\n"
            "    (root / 'crates/demo/src/lib.rs').write_text('pub fn run() { /* changed */ }\\n')\n"
            "for index, arg in enumerate(args):\n"
            "    if arg == '--output-dir' and index + 1 < len(args):\n"
            "        path = pathlib.Path(args[index + 1])\n"
            "        path.mkdir(parents=True, exist_ok=True)\n"
            "        (path / 'proof.json').write_text(json.dumps({'proved': True}) + '\\n')\n"
            "    if arg == '--output-json' and index + 1 < len(args):\n"
            "        path = pathlib.Path(args[index + 1])\n"
            "        path.parent.mkdir(parents=True, exist_ok=True)\n"
            "        path.write_text(json.dumps({'verified': 1}) + '\\n')\n"
            "print('synthetic verifier completed')\n"
        )
        self.fake.chmod(0o755)

    def tearDown(self):
        self._tmp.cleanup()

    def set_mode(self, mode: str) -> None:
        (self.root / "fake-mode").write_text(mode + "\n")

    def resolve(self, verifier="creusot", **kwargs):
        return verifier_run.resolve_verifier_run(
            self.root, "WP-DEMO", verifier, **kwargs
        )

    def fake_run(self, run):
        return dataclasses.replace(
            run, command=(str(self.fake), *run.command[1:])
        )


class ResolutionTest(VerifierRunFixture):
    def test_resolve_pins_package_target_toolchain_features_and_lockfile(self):
        run = self.resolve(run_id="run-1")

        self.assertEqual(run.package, "demo")
        self.assertEqual((run.target_kind, run.target_name), ("lib", "demo"))
        self.assertEqual(run.toolchain, "nightly-2026-05-01")
        self.assertEqual(run.target, "x86_64-unknown-linux-gnu")
        self.assertEqual(run.features, ("default",))
        self.assertEqual(run.lockfile, "crates/demo/Cargo.lock")
        self.assertTrue(run.lockfile_sha256.startswith("sha256:"))
        command = list(run.command)
        self.assertIn("+nightly-2026-05-01", command)
        self.assertIn("--manifest-path", command)
        self.assertIn("crates/demo/Cargo.toml", command)
        self.assertIn("--package", command)
        self.assertIn("--lib", command)
        self.assertIn("--target", command)
        self.assertIn("--locked", command)
        self.assertIn("--no-default-features", command)
        self.assertIn("--features", command)
        self.assertIn("default", command)
        self.assertIn("--target-dir", command)
        self.assertIn(str(run.build_dir), command)
        self.assertIn("--output-dir", command)
        self.assertIn(str(run.proof_dir), command)
        self.assertIn("crates/demo/src/lib.rs", run.input_hashes)
        self.assertIn("crates/demo/Cargo.toml", run.input_hashes)
        self.assertIn("crates/demo/Cargo.lock", run.input_hashes)
        self.assertIn("ci/manifest/WP-DEMO.json", run.input_hashes)

    def test_verifier_mismatch_is_refused_before_any_run(self):
        with self.assertRaises(verifier_run.VerifierRunError) as raised:
            self.resolve("verus", run_id="run-1")
        self.assertEqual(raised.exception.code, "verifier-mismatch")

    def test_kani_command_uses_its_own_exact_output_mode(self):
        (self.root / "ci/manifest/WP-DEMO.json").write_text(
            json.dumps(_manifest(harness="kani_demo"))
        )
        run = self.resolve("kani", run_id="run-1")
        command = list(run.command)
        self.assertIn("-Z", command)
        self.assertIn("unstable-options", command)
        self.assertIn("--output-format", command)
        self.assertIn("regular", command)
        self.assertIn("--output-into-files", command)
        self.assertNotIn("--output-dir", command)

    def test_missing_descriptor_toolchain_selection_is_refused(self):
        self.root.joinpath("project-descriptor.json").write_text(json.dumps(_descriptor(
            toolchains=[
                {
                    "project_root": "other",
                    "verifier": "creusot",
                    "matrix_entry": "creusot-test",
                }
            ]
        )))
        with self.assertRaises(verifier_run.VerifierRunError) as raised:
            self.resolve(run_id="run-1")
        self.assertEqual(raised.exception.code, "toolchain-selection-missing")

    def test_audited_build_file_drift_refuses_before_cargo_runs(self):
        with patch(
            "configure_crate_profile.profile_build_file_errors",
            return_value=["crates/demo (cargo-creusot): build file crates/demo/Cargo.toml no longer matches"],
        ):
            with self.assertRaises(verifier_run.VerifierRunError) as raised:
                self.resolve(run_id="run-1")
        self.assertEqual(raised.exception.code, "build-file-drift")


class ExecutionTest(VerifierRunFixture):
    def test_execute_publishes_an_atomic_schema_valid_record(self):
        run = self.fake_run(self.resolve(run_id="run-1"))
        record = verifier_run.execute_verifier_run(run)

        self.assertEqual(record["status"], "completed")
        self.assertEqual(record["process"]["exit_code"], 0)
        self.assertTrue(run.record_path.is_file())
        self.assertFalse((run.run_root / ".incomplete").exists())
        self.assertTrue((run.proof_dir / "proof.json").is_file())
        self.assertEqual(record["outputs"][0]["path"], "proof/proof.json")
        schema = json.loads((ROOT / "docs/verifier-run-schema.json").read_text())
        errors = list(make_validator(schema).iter_errors(record))
        self.assertEqual(errors, [], [error.message for error in errors])
        self.assertEqual(verifier_run.validate_verifier_run(self.root, run.record_path), [])

    def test_failed_run_is_recorded_and_a_retry_gets_a_fresh_root(self):
        self.set_mode("fail")
        first = self.fake_run(self.resolve(run_id="run-1"))
        failed = verifier_run.execute_verifier_run(first)
        self.assertEqual(failed["status"], "failed")
        self.assertIn("exited 1", failed["reason"])
        self.assertTrue(first.record_path.is_file())

        self.set_mode("ok")
        second = self.fake_run(self.resolve(run_id="run-2"))
        completed = verifier_run.execute_verifier_run(second)
        self.assertEqual(completed["status"], "completed")
        self.assertNotEqual(first.run_root, second.run_root)
        self.assertEqual(first.config_digest, second.config_digest)
        self.assertTrue(first.run_root.is_dir())
        self.assertTrue(second.run_root.is_dir())

    def test_a_shared_input_changed_during_the_run_fails_the_run(self):
        self.set_mode("mutate")
        run = self.fake_run(self.resolve(run_id="run-1"))
        record = verifier_run.execute_verifier_run(run)

        self.assertEqual(record["status"], "failed")
        self.assertIn("shared verifier input changed", record["reason"])
        self.assertIn("crates/demo/src/lib.rs", record["reason"])
        self.assertTrue(record["process"]["exit_code"] == 0)

    def test_concurrent_runs_use_separate_build_and_proof_roots(self):
        self.set_mode("slow")
        first = self.fake_run(self.resolve(run_id="run-1"))
        second = self.fake_run(self.resolve(run_id="run-2"))
        before = {
            path: verifier_run._sha256_file(self.root / path)
            for path in ("crates/demo/Cargo.lock", "crates/demo/Cargo.toml")
        }
        with ThreadPoolExecutor(max_workers=2) as pool:
            records = list(pool.map(verifier_run.execute_verifier_run, (first, second)))

        self.assertEqual([record["status"] for record in records], ["completed", "completed"])
        self.assertNotEqual(first.build_dir, second.build_dir)
        self.assertNotEqual(first.proof_dir, second.proof_dir)
        self.assertTrue((first.proof_dir / "proof.json").is_file())
        self.assertTrue((second.proof_dir / "proof.json").is_file())
        for path, digest in before.items():
            self.assertEqual(verifier_run._sha256_file(self.root / path), digest)

    def test_two_verifiers_share_one_crate_without_shared_mutable_state(self):
        kani_manifest = _manifest(harness="kani_demo")
        kani_manifest["work_package"] = "WP-KANI"
        (self.root / "ci/manifest/WP-KANI.json").write_text(json.dumps(kani_manifest))
        self.set_mode("slow")
        creusot = self.fake_run(self.resolve(run_id="creusot-run"))
        kani = self.fake_run(
            verifier_run.resolve_verifier_run(
                self.root, "WP-KANI", "kani", run_id="kani-run"
            )
        )
        before = {
            path: verifier_run._sha256_file(self.root / path)
            for path in ("crates/demo/Cargo.lock", "crates/demo/Cargo.toml")
        }
        with ThreadPoolExecutor(max_workers=2) as pool:
            creusot_record, kani_record = list(
                pool.map(verifier_run.execute_verifier_run, (creusot, kani))
            )

        self.assertEqual(creusot_record["status"], "completed")
        self.assertEqual(kani_record["status"], "completed")
        self.assertEqual(creusot_record["work_package"], "WP-DEMO")
        self.assertEqual(kani_record["work_package"], "WP-KANI")
        self.assertEqual(creusot_record["verifier"], "creusot")
        self.assertEqual(kani_record["verifier"], "kani")
        self.assertEqual(creusot.package, kani.package)
        self.assertNotEqual(creusot.build_dir, kani.build_dir)
        self.assertNotEqual(creusot.proof_dir, kani.proof_dir)
        self.assertNotEqual(creusot.run_root, kani.run_root)
        for path, digest in before.items():
            self.assertEqual(verifier_run._sha256_file(self.root / path), digest)

    def test_check_detects_tampered_output_and_changed_input(self):
        run = self.fake_run(self.resolve(run_id="run-1"))
        verifier_run.execute_verifier_run(run)

        proof = run.proof_dir / "proof.json"
        proof.write_text("tampered\n")
        errors = verifier_run.validate_verifier_run(self.root, run.record_path)
        self.assertTrue(any("output proof/proof.json changed" in error for error in errors), errors)

        # Restore the output, then change an input: both are independently pinned.
        proof.write_text(json.dumps({"proved": True}) + "\n")
        (self.root / "crates/demo/src/lib.rs").write_text("pub fn run() { /* later */ }\n")
        errors = verifier_run.validate_verifier_run(self.root, run.record_path)
        self.assertTrue(any("input crates/demo/src/lib.rs changed" in error for error in errors), errors)


class PipelineCommandTest(VerifierRunFixture):
    def test_pipeline_dry_run_creates_nothing_and_reports_the_command(self):
        import pipeline

        self.assertEqual(
            pipeline.main([
                "--workspace", str(self.root),
                "run-verifier", "--work-package", "WP-DEMO",
                "--verifier", "creusot", "--run-id", "run-1", "--dry-run",
            ]),
            0,
        )
        self.assertFalse((self.root / "ci/results/verifier-runs").exists())

    def test_pipeline_check_revalidates_a_completed_run(self):
        import pipeline

        run = self.fake_run(self.resolve(run_id="run-1"))
        verifier_run.execute_verifier_run(run)
        self.assertEqual(
            pipeline.main([
                "--workspace", str(self.root),
                "run-verifier", "--work-package", "WP-DEMO",
                "--check", str(run.record_path.relative_to(self.root)),
            ]),
            0,
        )


if __name__ == "__main__":
    unittest.main()
