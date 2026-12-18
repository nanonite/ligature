"""Exact supported-verifier-version pinning (chainlink #245).

The properties this module pins:

* the supported table is derived from the tested compatibility matrix, not
  a second list;
* only verifiers a project actually declares are required;
* an absent, unsupported or binary-mismatched used verifier is a finding;
* an exact supported version is accepted and recorded;
* ``doctor`` and ``check`` make the condition blocking, while an unused
  verifier is never required;
* absence of version information is a clear finding, not a crash.
"""
from __future__ import annotations

import copy
import hashlib
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import pipeline
import verifier_matrix
import verifier_pins
from bridge_harness import verifier_for_manifest_harness


def run_cli(*args: str) -> tuple[int, str, str]:
    stdout, stderr = StringIO(), StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        code = pipeline.main(list(args))
    return code, stdout.getvalue(), stderr.getvalue()


def _script(path: Path, output: str) -> Path:
    path.write_text(f"#!/usr/bin/env python3\nprint({output!r})\n")
    path.chmod(0o755)
    return path


class UnresolvedSelectionTest(unittest.TestCase):
    def test_a_selection_that_resolves_to_no_pin_does_not_widen_to_every_version(self):
        descriptor = {
            "toolchains": [{"verifier": "verus", "matrix_entry": "no-such-entry"}]
        }
        with tempfile.TemporaryDirectory() as tmp:
            pins = verifier_pins._required_pins("verus", Path(tmp), descriptor, None)
            self.assertEqual(pins, [])
            # Without a selection the whole supported set still applies.
            widened = verifier_pins._required_pins("verus", Path(tmp), {}, None)
            self.assertTrue(widened)


class SupportedTableTest(unittest.TestCase):
    def test_table_is_the_matrix_tested_selectable_versions(self):
        table = verifier_pins.supported_version_table()
        self.assertEqual(table["creusot"], ["0.16.0"])
        self.assertEqual(table["kani"], ["0.68.0"])
        self.assertEqual(table["verus"], ["0.2026.12.06.d8ac11a"])
        # The 0.14 declared shell is explicitly unverified and not supported.
        self.assertNotIn("0.14.0-dev", table["creusot"])

    def test_optional_binary_hash_is_read_when_declared(self):
        matrix = copy.deepcopy(verifier_matrix.load_matrix())
        kani = next(entry for entry in matrix["entries"] if entry["verifier"] == "kani")
        kani["binary_sha256"] = "sha256:" + "1" * 64
        pins = verifier_pins.supported_pins(matrix)["kani"]
        self.assertEqual(pins[0].binary_sha256, "sha256:" + "1" * 64)


class UsedVerifierTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.workspace = Path(self._tmp.name)

    def test_backends_toolchains_and_manifests_are_the_use_surface(self):
        (self.workspace / "ci" / "manifest").mkdir(parents=True)
        (self.workspace / "ci" / "manifest" / "WP-A.json").write_text(
            json.dumps(
                {
                    "definition_of_done": {
                        "provided_guarantees": [
                            {"obligation_id": "A.C001", "harness": "verus"}
                        ],
                        "required_preconditions_to_establish": [
                            {"obligation_id": "B.C001", "harness": "kani_b"}
                        ],
                    }
                }
            )
        )
        descriptor = {
            "verifier_backends": {"creusot": {"command": "cargo creusot"}},
            "toolchains": [{"project_root": ".", "verifier": "kani", "matrix_entry": "entry"}],
        }
        used = verifier_pins.used_verifiers(self.workspace, descriptor)
        self.assertIn("creusot", used)
        self.assertIn("verifier_backends", used["creusot"])
        self.assertIn("kani", used)
        self.assertTrue(any(source.startswith("toolchains") for source in used["kani"]))
        self.assertIn("verus", used)
        self.assertIn("manifest:WP-A.json", used["verus"])

    def test_an_unused_verifier_is_not_probed(self):
        descriptor = {"verifier_backends": {"kani": {"command": "cargo kani"}}}
        missing = self.workspace / "missing" / "cargo-kani"
        descriptor["verifier_backends"]["kani"]["command"] = f"{missing} --version"
        observations = verifier_pins.evaluate_verifiers(self.workspace, descriptor)
        self.assertEqual([item.verifier for item in observations], ["kani"])
        # No Verus requirement is invented merely because the matrix has one.
        self.assertNotIn("verus", [item.verifier for item in observations])


class ObservationTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.workspace = Path(self._tmp.name)

    def descriptor(self, executable: Path) -> dict:
        return {
            "verifier_backends": {
                "kani": {"command": f"{executable} --version"}
            }
        }

    def test_absent_used_verifier_is_a_finding(self):
        missing = self.workspace / "missing" / "cargo-kani"
        observation = verifier_pins.observe(
            "kani", self.workspace, self.descriptor(missing)
        )
        self.assertEqual(observation.state, verifier_pins.ABSENT)
        self.assertTrue(observation.enforced)
        self.assertEqual(observation.code, "verifier-version-unsupported")
        self.assertIn("0.68.0", observation.message)

    def test_unsupported_version_is_a_finding(self):
        executable = _script(self.workspace / "cargo-kani", "cargo-kani 9.9.9")
        observation = verifier_pins.observe(
            "kani", self.workspace, self.descriptor(executable)
        )
        self.assertEqual(observation.state, verifier_pins.UNSUPPORTED)
        self.assertEqual(observation.observed_version, "9.9.9")
        self.assertIn("never downgrades", observation.message)

    def test_exact_supported_version_is_accepted(self):
        executable = _script(self.workspace / "cargo-kani", "cargo-kani 0.68.0")
        observation = verifier_pins.observe(
            "kani", self.workspace, self.descriptor(executable)
        )
        self.assertTrue(observation.ok)
        self.assertEqual(observation.observed_version, "0.68.0")

    def test_a_kani_banner_does_not_match_across_a_newline(self):
        self.assertIsNone(
            verifier_pins.normalize_version(
                "kani", "Kani Rust Verifier\n0.68.0 (cargo plugin)"
            )
        )

    def test_unstripped_crlf_and_multiline_shapes_use_the_shared_patterns(self):
        pattern = verifier_pins.KANI_VERSION_RE
        match = pattern.search("cargo-kani 0.68.0\r\n")
        self.assertEqual(match.group(1), "0.68.0")
        banner = pattern.search("Kani Rust Verifier 0.68.0 (cargo plugin)\r\nCBMC 6.11.0\r\n")
        self.assertEqual(banner.group(2), "0.68.0")
        self.assertIsNone(pattern.search("Kani Rust Verifier 0.68.0 (cargo\nplugin)"))
        self.assertIsNone(
            verifier_pins.normalize_version("creusot", "cargo-creusot\n0.16.0")
        )
        self.assertEqual(
            verifier_pins.normalize_version("creusot", "cargo-creusot 0.16.0\r\n"),
            "0.16.0",
        )

    def test_crlf_kani_output_still_parses(self):
        for output in ("cargo-kani 0.68.0\r\n", "Kani Rust Verifier 0.68.0 (cargo plugin)\r\nCBMC 6.11.0\r\n"):
            with self.subTest(output=output):
                self.assertEqual(verifier_pins.normalize_version("kani", output), "0.68.0")

    def test_a_bare_kani_line_does_not_match_the_next_line(self):
        for output in ("kani\n0.68.0", "cargo-kani\n0.68.0"):
            with self.subTest(output=output):
                self.assertIsNone(verifier_pins.normalize_version("kani", output))

    def test_configure_crate_shares_the_kani_version_pattern(self):
        import configure_crate_profile

        self.assertIs(
            configure_crate_profile._KANI_VERSION_LINE_RE,
            verifier_pins.KANI_VERSION_RE,
        )

    def test_real_kani_release_banner_is_normalized(self):
        for output, expected in (
            ("Kani Rust Verifier 0.68.0 (cargo plugin)", "0.68.0"),
            (
                "Kani Rust Verifier 0.68.0 (kani-0.68.0) (cargo plugin)\n"
                "using rustc 1.100.0-nightly (8925ea358 2026-08-20)\n"
                "CBMC 6.11.0",
                "0.68.0",
            ),
            ("cargo-kani 0.68.0", "0.68.0"),
            ("kani 0.68.0", "0.68.0"),
        ):
            with self.subTest(output=output.splitlines()[0]):
                self.assertEqual(
                    verifier_pins.normalize_version("kani", output), expected
                )
        executable = _script(
            self.workspace / "cargo-kani",
            "Kani Rust Verifier 0.68.0 (cargo plugin)\nCBMC 6.11.0",
        )
        observation = verifier_pins.observe(
            "kani", self.workspace, self.descriptor(executable)
        )
        self.assertTrue(observation.ok)
        self.assertEqual(observation.observed_version, "0.68.0")

    def test_declared_binary_hash_mismatch_is_a_finding(self):
        executable = _script(self.workspace / "cargo-kani", "cargo-kani 0.68.0")
        matrix = copy.deepcopy(verifier_matrix.load_matrix())
        kani = next(entry for entry in matrix["entries"] if entry["verifier"] == "kani")
        kani["binary_sha256"] = "sha256:" + "0" * 64
        observation = verifier_pins.observe(
            "kani",
            self.workspace,
            self.descriptor(executable),
            matrix=matrix,
        )
        self.assertEqual(observation.state, verifier_pins.BINARY_MISMATCH)
        self.assertEqual(observation.code, "verifier-binary-unsupported")
        expected_hash = "sha256:" + hashlib.sha256(executable.read_bytes()).hexdigest()
        self.assertEqual(observation.binary_sha256, expected_hash)

    def test_unreadable_version_is_a_finding_not_a_crash(self):
        executable = _script(self.workspace / "cargo-kani", "not a version line")
        observation = verifier_pins.observe(
            "kani", self.workspace, self.descriptor(executable)
        )
        self.assertEqual(observation.state, verifier_pins.UNAVAILABLE)
        self.assertEqual(observation.code, "verifier-version-unavailable")

    def test_evidence_version_must_match_a_supported_or_pinned_pin(self):
        version, problem = verifier_pins.check_evidence_version(
            "verus", "0.2026.12.06.d8ac11a", self.workspace, None
        )
        self.assertEqual(version, "0.2026.12.06.d8ac11a")
        self.assertIsNone(problem)

        # The previous pin is unsupported after the stable slot moved; an old
        # artifact or run record is a finding, never a silent pass.
        version, problem = verifier_pins.check_evidence_version(
            "verus", "0.2026.05.24.ecee80a", self.workspace, None
        )
        self.assertIsNone(version)
        self.assertIsNotNone(problem)
        self.assertEqual(problem.state, verifier_pins.UNSUPPORTED)

        version, problem = verifier_pins.check_evidence_version(
            "verus", "0.2026.10.01", self.workspace, None
        )
        self.assertIsNone(version)
        self.assertIsNotNone(problem)
        self.assertEqual(problem.state, verifier_pins.UNSUPPORTED)

        version, problem = verifier_pins.check_evidence_version(
            "verus", None, self.workspace, None
        )
        self.assertIsNone(version)
        self.assertIsNotNone(problem)
        self.assertEqual(problem.state, verifier_pins.UNAVAILABLE)


class HarnessMappingTest(unittest.TestCase):
    def test_harness_mapping_is_shared_with_the_bridge_compiler(self):
        # chainlink #251: two independent mappings could disagree about what
        # a manifest harness names. verifier_for_harness is the bridge
        # compiler's mapping, narrowed to a known verifier.
        for harness in ("creusot", "verus", "kani", "kani_queue"):
            self.assertEqual(
                verifier_pins.verifier_for_harness(harness),
                verifier_for_manifest_harness(harness),
            )
        self.assertEqual(verifier_pins.verifier_for_harness("kani_queue"), "kani")
        self.assertIsNone(verifier_pins.verifier_for_harness("external-dudect"))
        self.assertIsNone(verifier_pins.verifier_for_harness(None))


class DoctorAndCheckTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.workspace = Path(self._tmp.name)
        code, _out, err = run_cli(
            "--workspace",
            str(self.workspace),
            "init",
            "--name",
            "pins-demo",
            "--mode",
            "greenfield",
        )
        self.assertEqual(code, 0, err)

    def declare_backend(self, command: str) -> None:
        path = self.workspace / "project-descriptor.json"
        descriptor = json.loads(path.read_text())
        descriptor["verifier_backends"] = {"creusot": {"command": command}}
        path.write_text(json.dumps(descriptor, indent=2) + "\n")

    def test_doctor_and_check_block_an_unsupported_used_verifier(self):
        executable = _script(self.workspace / "cargo-creusot", "cargo-creusot 9.9.9")
        self.declare_backend(f"{executable} creusot version")

        code, stdout, _stderr = run_cli("--workspace", str(self.workspace), "doctor")
        self.assertEqual(code, 1)
        self.assertIn("Verifier versions:", stdout)
        self.assertIn("unsupported", stdout)
        self.assertIn("9.9.9", stdout)

        code, stdout, _stderr = run_cli(
            "--workspace", str(self.workspace), "check", "--json"
        )
        document = json.loads(stdout)
        findings = [
            finding
            for finding in document["findings"]
            if finding["gate_id"] == "verifier-version"
        ]
        self.assertTrue(findings)
        self.assertEqual(findings[0]["severity"], "high")
        self.assertIn("9.9.9", findings[0]["reason"])
        self.assertEqual(code, 1)
        # The document's own result says so too, not only the process exit.
        self.assertEqual(document["result"]["exit_code"], 1)
        self.assertIn("blocking_findings", document["result"]["conditions"])

    def test_doctor_and_check_block_an_absent_used_verifier(self):
        missing = self.workspace / "missing" / "cargo-creusot"
        self.declare_backend(f"{missing} creusot version")

        code, stdout, _stderr = run_cli("--workspace", str(self.workspace), "doctor")
        self.assertEqual(code, 1)
        self.assertIn("absent", stdout)

        code, stdout, _stderr = run_cli(
            "--workspace", str(self.workspace), "check", "--json"
        )
        document = json.loads(stdout)
        self.assertTrue(
            any(
                finding["gate_id"] == "verifier-version"
                and finding["severity"] == "high"
                for finding in document["findings"]
            )
        )
        self.assertEqual(code, 1)

    def test_doctor_continues_past_a_blocking_verifier_problem(self):
        # chainlink #251: a blocking verifier state must not return before
        # the rest of the report, and its summary must not claim "ok".
        missing = self.workspace / "missing" / "cargo-creusot"
        self.declare_backend(f"{missing} creusot version")

        code, stdout, _stderr = run_cli("--workspace", str(self.workspace), "doctor")
        self.assertEqual(code, 1)
        self.assertIn("verifier versions: 1 not ok (1 blocking)", stdout)
        self.assertNotIn("verifier versions: ok", stdout)
        self.assertIn("Crate build profiles:", stdout)

    def test_doctor_does_not_report_a_manifest_only_absence_as_ok(self):
        # A manifest-only absence is visible but not required. It is still
        # not "ok", and doctor still prints the later sections.
        (self.workspace / "ci" / "manifest").mkdir(parents=True, exist_ok=True)
        (self.workspace / "ci" / "manifest" / "WP-VERUS.json").write_text(
            json.dumps(
                {
                    "work_package": "WP-VERUS",
                    "definition_of_done": {
                        "provided_guarantees": [
                            {"obligation_id": "Q.C001", "harness": "verus"}
                        ]
                    },
                }
            )
        )

        _code, stdout, _stderr = run_cli("--workspace", str(self.workspace), "doctor")
        self.assertIn("not required: no local verifier declared", stdout)
        self.assertIn("verifier versions: 1 not ok (none blocking)", stdout)
        self.assertNotIn("verifier versions: ok", stdout)
        self.assertIn("Crate build profiles:", stdout)

    def test_doctor_reports_a_manifest_function_with_no_matching_crate_directory(self):
        # chainlink #222: the swisstable-verus baseline's functions[] were
        # concept/type names, so run-verifier could not resolve a crate at all.
        path = self.workspace / "project-descriptor.json"
        descriptor = json.loads(path.read_text())
        descriptor["crates"][0]["crate_dir"] = "rust/swisstable-verus-core"
        path.write_text(json.dumps(descriptor, indent=2) + "\n")
        (self.workspace / "ci" / "manifest").mkdir(parents=True, exist_ok=True)
        (self.workspace / "ci" / "manifest" / "WP-SWISSTABLE.json").write_text(
            json.dumps(
                {
                    "work_package": "WP-SWISSTABLE",
                    "functions": ["ControlBytes::is_empty"],
                    "definition_of_done": {
                        "provided_guarantees": [{"harness": "verus"}]
                    },
                }
            )
        )

        code, stdout, _stderr = run_cli(
            "--workspace", str(self.workspace), "doctor"
        )

        self.assertEqual(code, 1)
        self.assertIn("Work-package manifests:", stdout)
        self.assertIn("ControlBytes", stdout)
        self.assertIn(
            "no project-descriptor crates[].crate_dir normalizes", stdout
        )
        self.assertIn("swisstable_verus_core::ControlBytes::is_empty", stdout)
        self.assertIn("generate-work-package", stdout)

    def test_doctor_accepts_an_exact_supported_used_verifier(self):
        executable = _script(
            self.workspace / "cargo-creusot", "cargo-creusot 0.16.0"
        )
        self.declare_backend(f"{executable} creusot version")

        _code, stdout, _stderr = run_cli("--workspace", str(self.workspace), "doctor")
        self.assertIn("Verifier versions:", stdout)
        self.assertIn("supported", stdout)
        # Other initialized-workspace state (the policy marker) may still
        # need action; this test is about no verifier-version refusal.
        self.assertNotIn("verifier-version", stdout)
        self.assertNotIn("unsupported", stdout)
        _code, stdout, _stderr = run_cli(
            "--workspace", str(self.workspace), "check", "--json"
        )
        document = json.loads(stdout)
        self.assertFalse(
            [
                finding
                for finding in document["findings"]
                if finding["gate_id"] == "verifier-version"
            ]
        )


if __name__ == "__main__":
    unittest.main()
