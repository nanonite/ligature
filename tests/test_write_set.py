"""Write-set conformance check (chainlink #77).

The date-creusot pilot's black-box repro, reproduced against the real
CLI: a filled descriptor whose write_set declares `rust/*/src/` and
`rust/*/tests/` as the only writable roots, three files created outside
them (`rust/rogue/evil.rs`, `rust/rogue/notes.txt`, `docs/evil.md`), and
every v1.0 command reporting nothing. These tests pin the fix: the
dedicated `write-set-check` command, the `status --json` write_set state,
the `check --json` findings, and the exit codes.

Also covers the categories the pilot's matrix did not exercise but the
report names: files inside `protected_roots` that nothing vouches for
(the protected-surface audit), the vacuous declaration shapes the schema
accepts (`allowed_roots: ["**"]`, `protected_roots: []`), the pinned
upstream checkout's exclusion, and the canonical pipeline locations the
write set does not govern.
"""
from __future__ import annotations

import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import pipeline  # noqa: E402
import write_set  # noqa: E402
from schema_utils import make_validator  # noqa: E402

PROJECT_STATE_SCHEMA = json.loads((ROOT / "schemas" / "project-state.schema.json").read_text())
CONSOLIDATED_CHECK_SCHEMA = json.loads(
    (ROOT / "schemas" / "consolidated-check.schema.json").read_text()
)

# The date-creusot pilot's filled write_set, verbatim from the report.
PILOT_WRITE_SET = {
    "allowed_roots": ["rust/*/src/", "rust/*/tests/"],
    "protected_roots": [
        "rust/*/specs/**",
        "ci/manifest/**",
        "scripts/**",
        "docs/*-schema.json",
        "docs/reliance-policy.md",
        "rust/*/Cargo.toml",
        "rust/*/build.rs",
        "tests/harnesses/**",
        ".github/**",
        "rust-toolchain.toml",
    ],
}


class WriteSetFixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmp.name).resolve()
        self.descriptor_path = self.workspace / "project-descriptor.json"

    def tearDown(self):
        self._tmp.cleanup()

    def init_workspace(self, mode="port", name="date-creusot"):
        """A real `ligature init` (which records the gate_integrity hashes
        in a manifest, pinning them), then the descriptor edits a real
        project applies on top -- the same fixture shape
        test_project_state.py's WorkspaceFixture uses. The installed policy
        template's `Policy version:` marker is stamped as well
        (chainlink #113), so a write-set test is never also measuring the
        one condition an unfilled policy marker is."""
        code, _ = self.run_cli("init", "--mode", mode, "--name", name)
        self.assertEqual(code, 0)
        code, out = self.run_cli("accept-policy", "--reviewer", "pilot-reviewer", "--version", "reliance-policy@1.0")
        self.assertEqual(code, 0, out)
        descriptor = json.loads(self.descriptor_path.read_text())
        descriptor["crates"] = [
            {"crate_dir": "rust/date-creusot-core", "contracts_crate": "contracts", "specs_search_root": "rust"}
        ]
        descriptor["review"]["reviewer"] = "pilot-reviewer"
        descriptor["write_set"] = json.loads(json.dumps(PILOT_WRITE_SET))
        if mode == "port":
            descriptor["port_source"]["repository"] = "upstream"
        self.descriptor_path.write_text(json.dumps(descriptor, indent=2) + "\n")
        # Satisfy the gates `check` runs beside write-set, so a write-set
        # test observes the write set rather than an unrelated finding: the
        # declared crate root must exist (crate-prerequisite), and the
        # shipped fixture values this fixture deliberately keeps must be
        # accepted explicitly (P0, chainlink #67/#145). Accepting them here
        # is the same fixture shape test_project_state.py's WorkspaceFixture
        # uses; it changes no write-set input.
        (self.workspace / "rust" / "date-creusot-core").mkdir(parents=True, exist_ok=True)
        fixture_fields = ["review.reviewed_at"]
        if mode == "port":
            fixture_fields.extend(("port_source.language", "port_source.oracle_build_command"))
        for field in fixture_fields:
            code, out = self.run_cli(
                "accept-fixture-value",
                "--path",
                field,
                "--reviewer",
                "pilot-reviewer",
                "--accepted-at",
                "2026-10-01",
            )
            self.assertEqual(code, 0, out)
        return descriptor

    def write(self, relative: str, data: str = "rogue\n") -> Path:
        path = self.workspace / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data)
        return path

    def run_cli(self, *args):
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = pipeline.main(
                ["--workspace", str(self.workspace), "--descriptor", str(self.descriptor_path), *args]
            )
        return code, buffer.getvalue()

    def write_set_check(self, *args) -> tuple[int, dict]:
        code, out = self.run_cli("write-set-check", "--json", *args)
        return code, json.loads(out)

    def status(self) -> tuple[int, dict]:
        code, out = self.run_cli("status", "--json")
        return code, json.loads(out)

    def check(self) -> tuple[int, dict]:
        code, out = self.run_cli("check", "--json")
        return code, json.loads(out)

    def assertValid(self, schema, document, validator_name="document"):
        validator = make_validator(schema)
        errors = list(validator.iter_errors(document))
        self.assertEqual(errors, [], f"{validator_name} invalid: {[e.message for e in errors]}")


class WriteSetCleanTest(WriteSetFixture):
    def test_initialized_workspace_is_clean(self):
        self.init_workspace()
        code, doc = self.write_set_check()
        self.assertEqual(code, 0)
        self.assertEqual(doc["write_set"]["state"], "clean")
        self.assertEqual(doc["write_set"]["violations"], [])
        self.assertEqual(doc["write_set"]["protected_unvouched"], [])
        self.assertFalse(doc["mutated_workspace"])

    def test_status_carries_the_write_set_state(self):
        self.init_workspace()
        code, doc = self.status()
        self.assertEqual(code, 0)
        self.assertValid(PROJECT_STATE_SCHEMA, doc, "project-state")
        self.assertEqual(doc["write_set"]["state"], "clean")
        self.assertIn("clean", doc["write_set"]["details"])

    def test_check_is_clean_on_an_initialized_workspace(self):
        self.init_workspace()
        code, doc = self.check()
        self.assertEqual(code, 0)
        self.assertValid(CONSOLIDATED_CHECK_SCHEMA, doc, "consolidated-check")
        self.assertEqual(
            [f for f in doc["findings"] if f["gate_id"] == "write-set"],
            [],
        )


class WriteSetViolationTest(WriteSetFixture):
    """The pilot's exact repro: three files outside allowed_roots, next to
    a filled descriptor, reported by nothing in v1.0."""

    def test_pilot_repro_files_are_reported(self):
        self.init_workspace()
        self.write("rust/rogue/evil.rs", "pub fn evil() {}\n")
        self.write("rust/rogue/notes.txt")
        self.write("docs/evil.md")
        code, doc = self.write_set_check()
        self.assertEqual(code, 1)
        self.assertEqual(doc["write_set"]["state"], "violations")
        paths = sorted(v["path"] for v in doc["write_set"]["violations"])
        self.assertEqual(paths, ["docs/evil.md", "rust/rogue/evil.rs", "rust/rogue/notes.txt"])
        for violation in doc["write_set"]["violations"]:
            self.assertIn("allowed_roots", violation["reason"])

    def test_check_reports_out_of_set_files_as_blocking_findings(self):
        self.init_workspace()
        self.write("rust/rogue/evil.rs", "pub fn evil() {}\n")
        code, doc = self.check()
        self.assertEqual(code, 1)
        self.assertIn("blocking_findings", doc["result"]["conditions"])
        write_set_findings = [f for f in doc["findings"] if f["gate_id"] == "write-set"]
        self.assertEqual(len(write_set_findings), 1)
        self.assertEqual(write_set_findings[0]["severity"], "high")
        self.assertEqual(write_set_findings[0]["subject"], "rust/rogue/evil.rs")
        self.assertEqual(write_set_findings[0]["authority"], "mechanized-gate")

    def test_status_state_is_violations_with_details_naming_the_files(self):
        self.init_workspace()
        self.write("docs/evil.md")
        code, doc = self.status()
        self.assertEqual(code, 0)
        self.assertEqual(doc["write_set"]["state"], "violations")
        self.assertIn("docs/evil.md", doc["write_set"]["details"])

    def test_files_under_allowed_roots_are_not_violations(self):
        self.init_workspace()
        self.write("rust/date-creusot-core/src/lib.rs", "pub fn ok() {}\n")
        self.write("rust/date-creusot-core/tests/it.rs", "#[test]\nfn ok() {}\n")
        code, doc = self.write_set_check()
        self.assertEqual(code, 0)
        self.assertEqual(doc["write_set"]["state"], "clean")

    def test_canonical_pipeline_locations_are_accounted_for(self):
        """The pipeline writes ci/, evidence/, workspace-level specs/_<kind>/,
        and docs/witnesses/ itself -- the write set governs the agent, not
        the pipeline, so files there are not out-of-set writes."""
        self.init_workspace()
        self.write("evidence/E-0001.json", json.dumps({"id": "E-0001"}))
        self.write("ci/results/c_static/target.json", json.dumps({"report_id": "R-1"}))
        self.write("ci/manifest/WP-1.json", json.dumps({"work_package": "WP-1"}))
        self.write("specs/_closure/date-creusot.json", json.dumps({"cluster": "date-creusot"}))
        self.write("docs/witnesses/_contact_sheet.svg", "<svg/>")
        code, doc = self.write_set_check()
        self.assertEqual(code, 0)
        self.assertEqual(doc["write_set"]["state"], "clean")

    def test_run_verifier_cache_files_are_accounted_for(self):
        """chainlink #244: `run-verifier --fetch-cache` writes its pinned
        Cargo cache under `ci/cache/cargo-home/<key>/`. A sanctioned verb's
        own output must not be a write-set violation in the workspace a
        worker runs the check in."""
        self.init_workspace()
        key = "8047597c" + "0" * 56
        for name in (
            ".global-cache",
            ".ligature-cache.json",
            ".package-cache",
            ".package-cache-mutate",
            "hand-written.txt",
        ):
            self.write(f"ci/cache/cargo-home/{key}/{name}", "{}")
        self.write(f"ci/cache/cargo-home/{key}/registry/index/seed", "seed\n")
        code, doc = self.write_set_check()
        self.assertEqual(code, 0)
        self.assertEqual(doc["write_set"]["state"], "clean")
        self.assertEqual(doc["write_set"]["violations"], [])

    def test_unrelated_ci_cache_paths_are_still_out_of_set(self):
        """The #244 exemption is the verb's own `ci/cache/cargo-home/`
        directory, not all of `ci/cache/`: nothing else writes there."""
        self.init_workspace()
        self.write("ci/cache/rogue/notes.txt")
        code, doc = self.write_set_check()
        self.assertEqual(code, 1)
        self.assertEqual(doc["write_set"]["state"], "violations")
        self.assertEqual(
            [v["path"] for v in doc["write_set"]["violations"]],
            ["ci/cache/rogue/notes.txt"],
        )

    def test_managed_files_are_accounted_for(self):
        self.init_workspace()
        # the init-installed managed files are accounted for by the
        # ownership manifest even though they are outside every root
        code, doc = self.write_set_check()
        self.assertEqual(code, 0)
        paths = [v["path"] for v in doc["write_set"]["violations"]]
        self.assertNotIn(".codex/skills/ligature/SKILL.md", paths)
        self.assertNotIn("ci/manifest/installation.json", paths)
        self.assertNotIn("schemas/project-descriptor.schema.json", paths)

    def test_declared_crate_spec_trees_are_accounted_for(self):
        self.init_workspace()
        self.write(
            "rust/date-creusot-core/specs/_boundaries/a__to__b.json",
            json.dumps({"boundary_id": "a__to__b"}),
        )
        code, doc = self.write_set_check()
        self.assertEqual(code, 0)
        self.assertEqual(doc["write_set"]["state"], "clean")


class NativeCreusotCertificateTest(WriteSetFixture):
    """chainlink #323: Creusot 0.16 writes native certificates to
    `<crate>/why3find.proofs/*.json` when cargo-creusot succeeds. For a
    declared crate that a `creusot` toolchain selection covers, that
    directory is the verifier's own output, so its direct `*.json` children
    are not out-of-set writes -- without hand-editing allowed_roots. Anything
    else still violates."""

    CREUSOT_ENTRY = "creusot-0.16.0-nightly-2026-10-26-x86_64-linux"
    CRATE = "rust/date-creusot-core"

    def declare_toolchain(self, verifier, project_root="rust"):
        descriptor = json.loads(self.descriptor_path.read_text())
        descriptor["toolchains"] = [
            {"project_root": project_root, "verifier": verifier, "matrix_entry": self.CREUSOT_ENTRY}
        ]
        self.descriptor_path.write_text(json.dumps(descriptor, indent=2) + "\n")

    def test_native_certificates_are_not_out_of_set(self):
        self.init_workspace()
        self.declare_toolchain("creusot")
        self.write(f"{self.CRATE}/why3find.proofs/verif.date_creusot_core_rlib.weekday.json", "{}")
        self.write(f"{self.CRATE}/why3find.proofs/verif.date_creusot_core_rlib.weekday.ok.json", "{}")
        code, doc = self.write_set_check()
        self.assertEqual(code, 0)
        self.assertEqual(doc["write_set"]["state"], "clean")
        self.assertEqual(doc["write_set"]["violations"], [])

    def test_a_certificate_outside_why3find_proofs_is_still_out_of_set(self):
        self.init_workspace()
        self.declare_toolchain("creusot")
        self.write(f"{self.CRATE}/why3find.proofs/verif.date_creusot_core_rlib.weekday.json", "{}")
        self.write(f"{self.CRATE}/proofs-copy/verif.date_creusot_core_rlib.weekday.json", "{}")
        self.write(f"{self.CRATE}/why3find.proofs/nested/verif.x.json", "{}")
        self.write(f"{self.CRATE}/why3find.proofs/notes.txt")
        code, doc = self.write_set_check()
        self.assertEqual(code, 1)
        self.assertEqual(
            sorted(v["path"] for v in doc["write_set"]["violations"]),
            [
                f"{self.CRATE}/proofs-copy/verif.date_creusot_core_rlib.weekday.json",
                f"{self.CRATE}/why3find.proofs/nested/verif.x.json",
                f"{self.CRATE}/why3find.proofs/notes.txt",
            ],
        )

    def test_certificates_need_a_creusot_selection_covering_their_crate(self):
        self.init_workspace()
        self.write(f"{self.CRATE}/why3find.proofs/verif.x.json", "{}")
        code, doc = self.write_set_check()
        self.assertEqual(code, 1)
        self.assertEqual(
            [v["path"] for v in doc["write_set"]["violations"]],
            [f"{self.CRATE}/why3find.proofs/verif.x.json"],
        )

    def test_a_selection_for_another_verifier_grants_nothing(self):
        self.init_workspace()
        self.declare_toolchain("kani")
        self.write(f"{self.CRATE}/why3find.proofs/verif.x.json", "{}")
        code, doc = self.write_set_check()
        self.assertEqual(code, 1)
        self.assertEqual(
            [v["path"] for v in doc["write_set"]["violations"]],
            [f"{self.CRATE}/why3find.proofs/verif.x.json"],
        )

    def test_an_undeclared_crate_gets_no_certificate_exemption(self):
        self.init_workspace()
        self.declare_toolchain("creusot")
        self.write("rust/rogue/why3find.proofs/verif.x.json", "{}")
        code, doc = self.write_set_check()
        self.assertEqual(code, 1)
        self.assertEqual(
            [v["path"] for v in doc["write_set"]["violations"]],
            ["rust/rogue/why3find.proofs/verif.x.json"],
        )


class GitignoredBuildOutputTest(WriteSetFixture):
    """chainlink #176: build/runtime state is not agent output.

    The Neargye pilot's documented `cargo build` / `cargo test` steps left
    a 129 MB gitignored `target/` tree (664 findings) plus `.chainlink`
    runtime state (36 findings), so `write-set-check` was permanently red
    for doing exactly what the reproduction instructions say. The walk now
    honors the workspace's own git ignore rules and prunes standard
    build/tool directories, while a real out-of-set write stays a
    violation."""

    def init_git(self, *ignore_lines: str) -> None:
        subprocess.run(
            ["git", "init", "-q", str(self.workspace)],
            check=True,
            capture_output=True,
        )
        (self.workspace / ".gitignore").write_text("\n".join(ignore_lines) + "\n")
        # The fixture's ignore file is itself a workspace-root file outside
        # every declared root; a real project declares its own root files,
        # so the test does too rather than hiding it behind the fix.
        descriptor = json.loads(self.descriptor_path.read_text())
        descriptor["write_set"]["allowed_roots"].append(".gitignore")
        self.descriptor_path.write_text(json.dumps(descriptor, indent=2) + "\n")

    def test_gitignored_target_and_runtime_state_stay_clean(self):
        self.init_workspace()
        self.init_git("target/", ".chainlink/")
        self.write("target/debug/deps/libdate_creusot.rlib", "binary\n")
        self.write("target/debug/build/foo/out.rs", "pub fn generated() {}\n")
        self.write(".chainlink/issues.db", "sqlite\n")
        self.write(".chainlink/last_test_run", "0\n")
        code, doc = self.write_set_check()
        self.assertEqual(code, 0)
        self.assertEqual(doc["write_set"]["state"], "clean")
        self.assertEqual(doc["write_set"]["violations"], [])
        self.assertEqual(doc["write_set"]["protected_unvouched"], [])

    def test_a_real_out_of_set_write_is_flagged_next_to_build_output(self):
        self.init_workspace()
        self.init_git("target/", ".chainlink/")
        self.write("target/debug/deps/libdate_creusot.rlib", "binary\n")
        self.write(".chainlink/issues.db", "sqlite\n")
        self.write("docs/evil.md")
        code, doc = self.write_set_check()
        self.assertEqual(code, 1)
        self.assertEqual(doc["write_set"]["state"], "violations")
        self.assertEqual(
            [(v["path"], v["kind"]) for v in doc["write_set"]["violations"]],
            [("docs/evil.md", "out-of-set")],
        )

    def test_standard_build_dirs_are_skipped_without_git(self):
        """The standard-directory fallback covers a workspace that is not a
        git checkout: build output cannot turn the check red by itself."""
        self.init_workspace()
        self.write("target/debug/foo", "binary\n")
        self.write("node_modules/pkg/index.js", "module.exports = {};\n")
        self.write(".venv/lib/python3.12/site.py", "import os\n")
        self.write(".chainlink/issues.db", "sqlite\n")
        self.write("docs/evil.md")
        code, doc = self.write_set_check()
        self.assertEqual(code, 1)
        self.assertEqual(
            [v["path"] for v in doc["write_set"]["violations"]],
            ["docs/evil.md"],
        )

    def test_a_tracked_ignored_path_is_still_subject_to_the_write_set(self):
        """Git ignore rules never hide repository content: a committed file
        is not ignored by git, so it stays visible to the check."""
        self.init_workspace()
        self.init_git("docs/generated/")
        self.write("docs/generated/evil.md")
        subprocess.run(
            ["git", "-C", str(self.workspace), "add", "-f", "docs/generated/evil.md"],
            check=True,
            capture_output=True,
        )
        code, doc = self.write_set_check()
        self.assertEqual(code, 1)
        self.assertEqual(
            [v["path"] for v in doc["write_set"]["violations"]],
            ["docs/generated/evil.md"],
        )


class ProtectedWriteTest(WriteSetFixture):
    """chainlink #103: the issue's exact repro, reproduced against the
    real CLI. Three probe files planted inside the pilot's own
    protected_roots -- one in `ci/manifest/`, two in the declared crate's
    protected specs tree -- reported `write set: clean` with
    `violations: []`, exit 0, and output byte-identical to the no-probe
    baseline in three consecutive releases, because `protected_roots` was
    an "accounted for" category and two location carve-outs (the `ci/`
    canonical prefix, and any file under a declared crate's `specs/`) made
    every probe invisible rather than silent-but-caught.

    A protected root is now enforced: a file inside one is a violation
    unless a declaration vouches for that file."""

    PROBES = (
        "ci/manifest/PROBE.json",
        "rust/date-creusot-core/specs/_interactions/I-PROBE.json",
        "rust/date-creusot-core/specs/_boundaries/PROBE.json",
    )

    def test_the_issue_s_probes_are_violations(self):
        self.init_workspace()
        for probe in self.PROBES:
            self.write(probe, "{}")
        code, doc = self.write_set_check()
        self.assertEqual(code, 1)
        self.assertEqual(doc["write_set"]["state"], "violations")
        self.assertEqual(
            sorted((v["path"], v["kind"]) for v in doc["write_set"]["violations"]),
            [(probe, "protected-write") for probe in sorted(self.PROBES)],
        )

    def test_the_issue_s_probes_block_check_as_high_severity_findings(self):
        """The command is only evidence for authority boundary 5 if `check`
        -- the gate a run is judged on -- fails on it too."""
        self.init_workspace()
        for probe in self.PROBES:
            self.write(probe, "{}")
        code, doc = self.check()
        self.assertEqual(code, 1)
        self.assertIn("blocking_findings", doc["result"]["conditions"])
        findings = [f for f in doc["findings"] if f["gate_id"] == "write-set"]
        self.assertEqual(sorted(f["subject"] for f in findings), sorted(self.PROBES))
        for finding in findings:
            self.assertEqual(finding["severity"], "high")
            self.assertEqual(finding["authority"], "mechanized-gate")

    def test_a_protected_pattern_covering_the_verifier_cache_is_still_honored(self):
        """chainlink #244 adds `ci/cache/cargo-home/` as a canonical prefix,
        not as an exemption that outranks a project's own boundary: a
        declared protected pattern covering it is checked before the
        canonical-prefix accounting, exactly as `ci/results/` is."""
        self.init_workspace()
        descriptor = json.loads(self.descriptor_path.read_text())
        descriptor["write_set"]["protected_roots"].extend(
            ["ci/cache/cargo-home/**", "ci/results/**"]
        )
        self.descriptor_path.write_text(json.dumps(descriptor, indent=2) + "\n")
        cache_file = "ci/cache/cargo-home/" + "a" * 64 + "/rogue.txt"
        results_file = "ci/results/rogue.txt"
        self.write(cache_file, "rogue\n")
        self.write(results_file, "rogue\n")
        code, doc = self.write_set_check()
        self.assertEqual(code, 0)
        # Reported, not silently excused by the canonical prefix -- the same
        # treatment a protected `ci/results/` file receives.
        self.assertIn(cache_file, doc["write_set"]["protected_unvouched"])
        self.assertIn(results_file, doc["write_set"]["protected_unvouched"])
        violations = [violation["path"] for violation in doc["write_set"]["violations"]]
        self.assertNotIn(cache_file, violations)
        self.assertNotIn(results_file, violations)

    def test_status_state_is_violations(self):
        self.init_workspace()
        self.write("ci/manifest/PROBE.json", "{}")
        code, doc = self.status()
        self.assertEqual(code, 0)
        self.assertEqual(doc["write_set"]["state"], "violations")
        self.assertIn("ci/manifest/PROBE.json", doc["write_set"]["details"])

    def test_the_two_classes_are_reported_separately(self):
        """The report asks for 'outside the write set' and 'inside a
        protected root' to be distinguishable -- only the second is a
        breach of authority boundary 5."""
        self.init_workspace()
        self.write("rust/rogue/evil.rs", "pub fn evil() {}\n")
        self.write("ci/manifest/PROBE.json", "{}")
        code, doc = self.write_set_check()
        kinds = {v["path"]: v["kind"] for v in doc["write_set"]["violations"]}
        self.assertEqual(kinds["rust/rogue/evil.rs"], "out-of-set")
        self.assertEqual(kinds["ci/manifest/PROBE.json"], "protected-write")

    def test_a_protected_write_is_not_also_an_out_of_set_file(self):
        self.init_workspace()
        self.write("ci/manifest/PROBE.json", "{}")
        code, doc = self.write_set_check()
        self.assertEqual(len(doc["write_set"]["violations"]), 1)

    def test_output_names_the_class_and_the_matched_protected_pattern(self):
        self.init_workspace()
        self.write("rust/date-creusot-core/specs/_boundaries/PROBE.json", "{}")
        code, out = self.run_cli("write-set-check")
        self.assertEqual(code, 1)
        self.assertIn("violation [protected-write]: rust/date-creusot-core/specs/_boundaries/PROBE.json", out)
        self.assertIn("rust/*/specs/**", out)

    def test_a_real_spec_artifact_in_a_protected_specs_tree_is_accounted_for(self):
        """The carve-out the report called out by name is not gone -- it is
        stated: a spec artifact, recognized by the pipeline's own artifact
        discriminators, is pipeline output, not a protected write."""
        self.init_workspace()
        for dirname, body in (
            ("_boundaries", {"boundary_id": "a__to__b"}),
            ("_interactions", {"interaction_id": "I-1"}),
            ("_exemptions", {"interaction_id": "I-1"}),
            ("_protocol_debt", {"interaction_id": "I-1"}),
            ("_bridges", {"bridge_id": "BR-1"}),
            ("_witnesses", {"witness_id": "W-1"}),
        ):
            self.write(
                f"rust/date-creusot-core/specs/{dirname}/x.json", json.dumps(body)
            )
        self.write(
            "ci/manifest/WP-1.json",
            json.dumps({"schema": "work-package-manifest/1.0", "work_package": "WP-1"}),
        )
        code, doc = self.write_set_check()
        self.assertEqual(code, 0)
        self.assertEqual(doc["write_set"]["state"], "clean")
        self.assertEqual(doc["write_set"]["violations"], [])

    def test_a_staged_draft_in_a_protected_specs_tree_is_accounted_for(self):
        """`ligature draft` writes `<target>.json.draft` through
        review_checkpoint.stage_draft -- the pipeline's own command writing
        inside a protected artifact tree, and inert until it is promoted."""
        self.init_workspace()
        self.write(
            "rust/date-creusot-core/specs/_boundaries/a__to__b.json.draft",
            json.dumps({"boundary_id": "a__to__b"}),
        )
        code, doc = self.write_set_check()
        self.assertEqual(code, 0)
        self.assertEqual(doc["write_set"]["state"], "clean")

    def test_a_draft_suffix_outside_an_artifact_directory_is_not_exempt(self):
        """The draft exemption is the pipeline's own staging convention
        inside the locations it writes artifacts into -- it is not a
        filename-shaped hole anywhere else in the protected surface."""
        self.init_workspace()
        self.write("scripts/evil.py.draft", "echo rogue\n")
        code, doc = self.write_set_check()
        self.assertEqual(doc["write_set"]["protected_unvouched"], ["scripts/evil.py.draft"])

    def test_bridge_harness_is_out_of_set_unless_its_path_is_declared(self):
        """`ci/harness/` is generated output, but it is not a blanket
        write-set exemption when the descriptor names no root for it."""
        self.init_workspace()
        self.write("ci/harness/BR-SCHED-TQ-001.creusot.rs", "// generated\n")
        code, doc = self.write_set_check()
        self.assertEqual(code, 1)
        self.assertEqual(doc["write_set"]["state"], "violations")
        self.assertEqual(
            [(v["path"], v["kind"]) for v in doc["write_set"]["violations"]],
            [("ci/harness/BR-SCHED-TQ-001.creusot.rs", "out-of-set")],
        )

    def test_descriptor_allowed_protected_glob_overlap_is_rejected_early(self):
        """A write-set overlap is invalid descriptor state, not a later
        precedence rule that a Stage 7 manifest must discover."""
        self.init_workspace()
        descriptor = json.loads(self.descriptor_path.read_text())
        descriptor["write_set"]["protected_roots"].append("rust/*/src/**")
        self.descriptor_path.write_text(json.dumps(descriptor, indent=2) + "\n")
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = pipeline.main([
                "--workspace", str(self.workspace), "--descriptor", str(self.descriptor_path),
                "write-set-check", "--json",
            ])
        doc = json.loads(out.getvalue())
        self.assertEqual(code, 2)
        self.assertEqual(doc["descriptor"]["state"], "present-invalid")
        self.assertEqual(doc["write_set"]["state"], "unknown")
        self.assertIn("overlaps", err.getvalue())

    def test_a_file_nested_below_a_protected_specs_dir_is_audited_not_violated(self):
        """The one boundary of the decidable half. The artifact
        discriminators disagree about depth -- `_discover_artifact_files`
        reads one level deep, `validate_interaction.find_interaction_files`
        walks any depth deliberately -- so a file nested below `_boundaries/`
        cannot be attributed, and is neither passed in silence nor called a
        breach this check cannot prove."""
        self.init_workspace()
        self.write("rust/date-creusot-core/specs/_boundaries/nested/PROBE.json", "{}")
        code, doc = self.write_set_check()
        self.assertEqual(code, 0)
        self.assertEqual(
            doc["write_set"]["protected_unvouched"],
            ["rust/date-creusot-core/specs/_boundaries/nested/PROBE.json"],
        )

    def test_an_unrecognized_file_under_a_protected_specs_dir_is_a_violation(self):
        """Not only `{}`: a file the artifact system does not recognize as
        any declared kind is a protected write, whichever suffix it
        carries."""
        self.init_workspace()
        self.write("rust/date-creusot-core/specs/_boundaries/NOTES.txt", "notes\n")
        self.write("rust/date-creusot-core/specs/_interactions/yaml.json", "not: a mapping\n")
        code, doc = self.write_set_check()
        self.assertEqual(code, 1)
        self.assertEqual(
            sorted(v["path"] for v in doc["write_set"]["violations"]),
            [
                "rust/date-creusot-core/specs/_boundaries/NOTES.txt",
                "rust/date-creusot-core/specs/_interactions/yaml.json",
            ],
        )

    def test_the_ownership_manifest_vouches_for_itself(self):
        """It records the managed set and so cannot vouch for its own path
        out of it -- an initialized workspace must still be clean."""
        self.init_workspace()
        code, doc = self.write_set_check()
        self.assertEqual(code, 0)
        self.assertNotIn("ci/manifest/installation.json", doc["write_set"]["violations"])


class ProtectedSurfaceReportTest(WriteSetFixture):
    """chainlink #103's third suggestion: a `clean` verdict must be
    distinguishable from one where the check found nothing to look at, so
    the declared protected surface is reported per pattern."""

    def surface(self, doc) -> dict[str, dict]:
        return {entry["pattern"]: entry for entry in doc["write_set"]["protected_surface"]}

    def test_every_declared_pattern_is_reported(self):
        self.init_workspace()
        code, doc = self.write_set_check()
        self.assertEqual(
            sorted(self.surface(doc)),
            sorted(PILOT_WRITE_SET["protected_roots"]),
        )

    def test_a_pattern_matching_no_file_is_named_as_such(self):
        self.init_workspace()
        code, doc = self.write_set_check()
        entry = self.surface(doc)["rust/*/specs/**"]
        self.assertEqual(entry["files"], 0)
        self.assertIn("rust/*/specs/**", doc["write_set"]["details"])
        self.assertIn("matching no file", doc["write_set"]["details"])
        code, out = self.run_cli("write-set-check")
        self.assertIn("protected_root (matched no file): rust/*/specs/**", out)

    def test_a_patterns_counts_name_its_violations_and_unattributed_files(self):
        self.init_workspace()
        self.write("rust/date-creusot-core/specs/_boundaries/PROBE.json", "{}")
        self.write("scripts/evil.py", "echo rogue\n")
        code, doc = self.write_set_check()
        specs = self.surface(doc)["rust/*/specs/**"]
        self.assertEqual((specs["files"], specs["violations"], specs["unattributed"]), (1, 1, 0))
        scripts = self.surface(doc)["scripts/**"]
        # scripts/witness_renderer.py and scripts/xml_escape.py are
        # product-managed; evil.py is the project's-own-or-agent's file the
        # check cannot attribute.
        self.assertEqual((scripts["files"], scripts["violations"], scripts["unattributed"]), (3, 0, 1))

    def test_the_clean_verdict_states_what_it_does_not_cover(self):
        self.init_workspace()
        self.write("scripts/evil.py", "echo rogue\n")
        code, doc = self.write_set_check()
        self.assertEqual(doc["write_set"]["state"], "clean")
        self.assertIn("audit only", doc["write_set"]["details"])
        self.assertIn("does not cover them", doc["write_set"]["details"])


class ProtectedSurfaceAuditTest(WriteSetFixture):
    """Files inside protected_roots that nothing vouches for, in locations
    the pipeline writes nothing into -- the report's 'no command reports a
    file ... inside write_set.protected_roots' half. Reported, deliberately
    non-blocking: the check cannot distinguish a project's own protected
    files from an agent's intrusion into a protected area. chainlink #103
    closes the decidable half (ProtectedWriteTest) and leaves this half
    labelled rather than silent."""

    def test_unvouched_protected_file_is_reported_without_blocking(self):
        self.init_workspace()
        self.write("scripts/evil.py", "echo rogue\n")
        code, doc = self.write_set_check()
        self.assertEqual(code, 0)
        self.assertEqual(doc["write_set"]["state"], "clean")
        self.assertEqual(doc["write_set"]["protected_unvouched"], ["scripts/evil.py"])
        self.assertIn("audit only", doc["write_set"]["details"])

    def test_protected_file_the_product_managed_is_not_unvouched(self):
        self.init_workspace()
        # ci/manifest/installation.json is under protected root
        # ci/manifest/** AND product-managed -- accounted for either way
        code, doc = self.write_set_check()
        self.assertEqual(code, 0)
        self.assertNotIn("ci/manifest/installation.json", doc["write_set"]["protected_unvouched"])

    def test_protected_spec_artifact_is_not_unvouched(self):
        self.init_workspace()
        self.write(
            "rust/date-creusot-core/specs/_boundaries/a__to__b.json",
            json.dumps({"boundary_id": "a__to__b"}),
        )
        code, doc = self.write_set_check()
        self.assertEqual(code, 0)
        self.assertEqual(doc["write_set"]["protected_unvouched"], [])

    def test_unvouched_protected_file_does_not_block_check(self):
        self.init_workspace()
        self.write("scripts/evil.py", "echo rogue\n")
        code, doc = self.check()
        self.assertEqual(code, 0)
        self.assertValid(CONSOLIDATED_CHECK_SCHEMA, doc, "consolidated-check")


class VacuousWriteSetTest(WriteSetFixture):
    """The descriptor-shape matrix from the report: the schema accepts
    shapes that declare no enforcement boundary at all."""

    def test_allowed_roots_matching_every_path_is_rejected_as_an_overlap(self):
        """`**` overlaps every protected root the pilot declared, and
        chainlink #133 rejects that at descriptor load, before
        write-set-check can report the vacuous declaration. Exit 2 with an
        unknown write set is the stronger fail-closed outcome, so the test
        pins that rather than the pre-#133 declaration finding."""
        self.init_workspace()
        descriptor = json.loads(self.descriptor_path.read_text())
        descriptor["write_set"]["allowed_roots"] = ["**"]
        self.descriptor_path.write_text(json.dumps(descriptor, indent=2) + "\n")
        code, doc = self.write_set_check()
        self.assertEqual(code, 2)
        self.assertEqual(doc["descriptor"]["state"], "present-invalid")
        self.assertEqual(doc["write_set"]["state"], "unknown")

    def test_allowed_roots_matching_every_path_is_a_declaration_violation(self):
        """With protected_roots empty there is no allowed/protected overlap
        for #133's loader check to reject, so write-set-check's own
        declaration finding for `**` stays reachable and is pinned here."""
        self.init_workspace()
        descriptor = json.loads(self.descriptor_path.read_text())
        descriptor["write_set"]["allowed_roots"] = ["**"]
        descriptor["write_set"]["protected_roots"] = []
        self.descriptor_path.write_text(json.dumps(descriptor, indent=2) + "\n")
        code, doc = self.write_set_check()
        self.assertEqual(code, 1)
        self.assertEqual(doc["write_set"]["state"], "violations")
        self.assertTrue(
            any(
                "matches every path" in v["reason"]
                for v in doc["write_set"]["violations"]
            )
        )

    def test_empty_protected_roots_is_a_violation(self):
        self.init_workspace()
        descriptor = json.loads(self.descriptor_path.read_text())
        descriptor["write_set"]["protected_roots"] = []
        self.descriptor_path.write_text(json.dumps(descriptor, indent=2) + "\n")
        code, doc = self.write_set_check()
        self.assertEqual(code, 1)
        self.assertEqual(doc["write_set"]["state"], "violations")
        self.assertTrue(any("protected_roots" in v["reason"] for v in doc["write_set"]["violations"]))

    def test_allowed_closure_artifacts_are_a_declaration_violation(self):
        """chainlink #131: closure profiles and degradation records are
        protected pipeline artifacts. A descriptor that makes their canonical
        directory ordinary writable space cannot be called clean -- an exact
        path grant cannot cover it, and a hand-written profile would be
        indistinguishable from a sanctioned one."""
        self.init_workspace()
        descriptor = json.loads(self.descriptor_path.read_text())
        descriptor["write_set"]["allowed_roots"].append("specs/_closure/**")
        self.descriptor_path.write_text(json.dumps(descriptor, indent=2) + "\n")
        code, doc = self.write_set_check()
        self.assertEqual(code, 1)
        self.assertEqual(doc["write_set"]["state"], "violations")
        self.assertTrue(
            any(
                "specs/_closure/<cluster>.json" in v["reason"]
                and "protected pipeline artifacts" in v["reason"]
                for v in doc["write_set"]["violations"]
            ),
            doc["write_set"]["violations"],
        )

    def test_allowed_closure_artifacts_are_a_violation_even_when_also_protected(self):
        """chainlink #131 review: `allowed_roots` wins over `protected_roots`
        in the enforcement path. An overlapping protected declaration must
        not silence the declaration finding, because the path is still
        ordinary writable space and an exact-path grant still refuses it.

        The descriptor loader rejects overlapping allowed/protected patterns
        before `write-set-check` normally runs (pinned by
        `test_descriptor_allowed_protected_glob_overlap_is_rejected_early`),
        so this exercises `check_write_set` directly to keep the declaration
        check itself honest for every caller.
        """
        self.init_workspace()
        descriptor = json.loads(self.descriptor_path.read_text())
        descriptor["write_set"]["allowed_roots"].append("specs/_closure/**")
        descriptor["write_set"]["protected_roots"].append("specs/_closure/**")
        report = write_set.check_write_set(
            self.workspace, descriptor, self.descriptor_path
        )
        self.assertEqual(report.state, "violations")
        declaration_reasons = [
            violation.reason
            for violation in report.violations
            if "specs/_closure/<cluster>.json" in violation.reason
        ]
        self.assertEqual(len(declaration_reasons), 1, report.violations)
        reason = declaration_reasons[0]
        self.assertIn("allowed_roots wins", reason)
        self.assertIn("'specs/_closure/**'", reason)
        self.assertIn("protected pipeline artifacts", reason)

    def test_write_set_check_reports_an_allowed_protected_overlap(self):
        """The command-level half of the overlap regression: if the earlier
        descriptor-overlap rejection is bypassed, `write-set-check` still
        reports the allowed declaration as a violation instead of treating
        the protected entry as a boundary."""
        self.init_workspace()
        descriptor = json.loads(self.descriptor_path.read_text())
        descriptor["write_set"]["allowed_roots"].append("specs/_closure/**")
        descriptor["write_set"]["protected_roots"].append("specs/_closure/**")
        with mock.patch.object(
            pipeline, "load_project_descriptor", return_value=descriptor
        ):
            code, doc = self.write_set_check()
        self.assertEqual(code, 1)
        self.assertEqual(doc["write_set"]["state"], "violations")
        self.assertTrue(
            any(
                "allowed_roots wins" in violation["reason"]
                for violation in doc["write_set"]["violations"]
            ),
            doc["write_set"]["violations"],
        )

    def test_empty_protected_roots_also_unaccounts_previously_protected_files(self):
        """With protected_roots emptied, the pilot's own protected files are
        outside every allowed root and unaccounted -- out-of-set, not merely
        unvouched."""
        self.init_workspace()
        self.write("scripts/build.sh", "#!/bin/sh\n")
        descriptor = json.loads(self.descriptor_path.read_text())
        descriptor["write_set"]["protected_roots"] = []
        self.descriptor_path.write_text(json.dumps(descriptor, indent=2) + "\n")
        code, doc = self.write_set_check()
        self.assertEqual(code, 1)
        paths = [v["path"] for v in doc["write_set"]["violations"]]
        self.assertIn("scripts/build.sh", paths)


class PortSourceExclusionTest(WriteSetFixture):
    """The pinned upstream checkout is a declared input the agent never
    writes -- the write set exists to keep implementation AWAY from it."""

    def test_upstream_checkout_files_are_excluded(self):
        self.init_workspace()
        self.write("upstream/main.c", "int main() { return 0; }\n")
        self.write("upstream/evil.rs", "pub fn evil() {}\n")
        code, doc = self.write_set_check()
        self.assertEqual(code, 0)
        self.assertEqual(doc["write_set"]["state"], "clean")

    def test_upstream_checkout_excluded_even_when_unprotected(self):
        """The exclusion does not depend on protected_roots naming the
        checkout: port_source.repository declares it a pinned input."""
        self.init_workspace()
        descriptor = json.loads(self.descriptor_path.read_text())
        descriptor["write_set"]["protected_roots"] = [
            p for p in descriptor["write_set"]["protected_roots"] if p != "rust/*/specs/**"
        ]
        self.descriptor_path.write_text(json.dumps(descriptor, indent=2) + "\n")
        self.write("upstream/main.c", "int main() { return 0; }\n")
        code, doc = self.write_set_check()
        self.assertEqual(code, 0)
        self.assertEqual(doc["write_set"]["state"], "clean")

    def test_url_port_source_excludes_nothing(self):
        self.init_workspace()
        descriptor = json.loads(self.descriptor_path.read_text())
        descriptor["port_source"]["repository"] = "https://github.com/example/date-creusot-cpp.git"
        self.descriptor_path.write_text(json.dumps(descriptor, indent=2) + "\n")
        self.write("upstream/main.c", "int main() { return 0; }\n")
        code, doc = self.write_set_check()
        self.assertEqual(code, 1)
        paths = [v["path"] for v in doc["write_set"]["violations"]]
        self.assertIn("upstream/main.c", paths)


class WriteSetDescriptorStateTest(WriteSetFixture):
    def test_absent_descriptor_is_unknown_exit_2(self):
        code, doc = self.write_set_check()
        self.assertEqual(code, 2)
        self.assertEqual(doc["descriptor"]["state"], "absent")
        self.assertEqual(doc["write_set"]["state"], "unknown")

    def test_invalid_descriptor_is_unknown_exit_2(self):
        self.init_workspace()
        descriptor = json.loads(self.descriptor_path.read_text())
        descriptor["mode"] = "bogus-mode"
        self.descriptor_path.write_text(json.dumps(descriptor, indent=2) + "\n")
        code, doc = self.write_set_check()
        self.assertEqual(code, 2)
        self.assertEqual(doc["descriptor"]["state"], "present-invalid")
        self.assertEqual(doc["write_set"]["state"], "unknown")

    def test_check_fails_closed_on_absent_descriptor(self):
        # An absent descriptor makes gate_integrity `unknown`, and the
        # exit-code contract's precedence puts gate_integrity_failed (5)
        # above invalid_input (2) -- the check's own basis cannot be
        # trusted, so that outranks everything (chainlink #75).
        code, doc = self.check()
        self.assertEqual(code, 5)
        self.assertIn("invalid_input", doc["result"]["conditions"])
        self.assertIn("gate_integrity_failed", doc["result"]["conditions"])


class WriteSetUnitTest(unittest.TestCase):
    """Direct unit tests of scripts/write_set.py's own helpers."""

    def test_matches_every_path(self):
        self.assertTrue(write_set._matches_every_path("**"))
        self.assertTrue(write_set._matches_every_path("*/**"))
        self.assertTrue(write_set._matches_every_path("*/**/"))
        self.assertFalse(write_set._matches_every_path("crates/*/src/"))
        self.assertFalse(write_set._matches_every_path("*"))
        self.assertFalse(write_set._matches_every_path("rust/*/specs/**"))

    def test_is_canonical(self):
        # chainlink #103 narrowed the canonical prefixes from `ci/` to
        # `ci/results/`: a protected file under `ci/` (the pilot's
        # `ci/manifest/**`) must not be excused by location alone. The
        # ownership manifest is still accounted for -- as itself, through
        # write_set._OWNERSHIP_MANIFEST_REL -- not as a canonical location.
        self.assertFalse(write_set._is_canonical("ci/manifest/installation.json"))
        self.assertTrue(write_set._is_canonical("ci/results/c_static/target.json"))
        self.assertTrue(write_set._is_canonical("ci/cache/cargo-home/" + "a" * 64 + "/.package-cache"))
        # #244 is narrow: only the verifier's own cargo-home cache dir, not
        # every sibling under ci/cache/
        self.assertFalse(write_set._is_canonical("ci/cache/rogue/notes.txt"))
        self.assertTrue(write_set._is_canonical("evidence/E-0001.json"))
        self.assertTrue(write_set._is_canonical("specs/_closure/date-creusot.json"))
        self.assertTrue(write_set._is_canonical("docs/witnesses/_contact_sheet.svg"))
        self.assertFalse(write_set._is_canonical("docs/reliance-policy.md"))
        self.assertFalse(write_set._is_canonical("rust/date-creusot-core/src/lib.rs"))
        # crate-level underscore dirs are the declared spec tree's, not a
        # workspace-level canonical location
        self.assertFalse(write_set._is_canonical("rust/date-creusot-core/specs/_boundaries/a.json"))

    def test_is_staged_draft_requires_an_artifact_directory(self):
        dirs = {"rust/date-creusot-core/specs/_boundaries", "ci/manifest"}
        self.assertTrue(write_set._is_staged_draft("rust/date-creusot-core/specs/_boundaries/a.json.draft", dirs))
        self.assertTrue(write_set._is_staged_draft("ci/manifest/WP-1.yaml.draft", dirs))
        # wrong directory, wrong staged suffix, wrong base suffix
        self.assertFalse(write_set._is_staged_draft("scripts/evil.py.draft", dirs))
        self.assertFalse(write_set._is_staged_draft("rust/date-creusot-core/specs/_boundaries/a.json", dirs))
        self.assertFalse(write_set._is_staged_draft("rust/date-creusot-core/specs/_boundaries/a.txt.draft", dirs))
        self.assertFalse(write_set._is_staged_draft("a.json.draft", dirs))

    def test_walk_files_prunes_vcs_and_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            (workspace / ".git").mkdir()
            (workspace / ".git" / "config").write_text("[core]\n")
            (workspace / "src").mkdir()
            (workspace / "src" / "lib.rs").write_text("pub fn ok() {}\n")
            (workspace / "outside.txt").write_text("outside\n")
            (workspace / "src" / "linked.txt").symlink_to(workspace / "outside.txt")
            rels = write_set._walk_files(workspace)
            # VCS internals pruned, symlinks skipped (a symlink can point
            # outside the workspace -- hashing it would be checking
            # someone else's file)
            self.assertNotIn(".git/config", rels)
            self.assertNotIn("src/linked.txt", rels)
            self.assertIn("src/lib.rs", rels)

    def test_walk_files_prunes_standard_build_and_tool_dirs(self):
        """chainlink #176: the documented `cargo build` / `cargo test`
        steps leave `target/`, and a JavaScript/Python workspace leaves
        `node_modules/` / `.venv/`; none is agent-authored content."""
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            for rel in (
                "target/debug/deps/libfoo.rlib",
                "node_modules/pkg/index.js",
                ".venv/lib/python3.12/site.py",
                ".pytest_cache/v/cache/nodeids",
                ".ruff_cache/0.1/data",
                ".chainlink/issues.db",
            ):
                path = workspace / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("x\n")
            (workspace / "src").mkdir()
            (workspace / "src" / "lib.rs").write_text("pub fn ok() {}\n")
            self.assertEqual(write_set._walk_files(workspace), ["src/lib.rs"])



class GateIntegrityEscapeTest(WriteSetFixture):
    """chainlink #77's companion evidence on #74: a descriptor-level
    gate_integrity path resolving outside the workspace must be refused,
    not hashed against someone else's file."""

    def test_absolute_path_outside_the_workspace_is_refused(self):
        self.init_workspace()
        outside = self.workspace.parent / "outside-secret.txt"
        outside.write_text("secret\n")
        try:
            descriptor = json.loads(self.descriptor_path.read_text())
            descriptor["gate_integrity"] = [{"path": str(outside)}]
            self.descriptor_path.write_text(json.dumps(descriptor, indent=2) + "\n")
            code, doc = self.status()
            self.assertEqual(code, 0)
            self.assertEqual(doc["gate_integrity"]["state"], "drifted")
            self.assertIn("escapes the workspace", doc["gate_integrity"]["details"])
        finally:
            outside.unlink()

    def test_outside_file_with_matching_recorded_hash_does_not_pass(self):
        """The fail-open this closes: the outside file's hash recorded in
        the manifest used to attest the gate as `pinned` while checking
        someone else's file."""
        self.init_workspace()
        outside = self.workspace.parent / "outside-secret.txt"
        outside.write_text("secret\n")
        try:
            import hashlib

            manifest = json.loads(
                (self.workspace / "ci" / "manifest" / "installation.json").read_text()
            )
            manifest["gate_hashes"][str(outside)] = "sha256:" + hashlib.sha256(b"secret\n").hexdigest()
            (self.workspace / "ci" / "manifest" / "installation.json").write_text(
                json.dumps(manifest, indent=2, sort_keys=True) + "\n"
            )
            descriptor = json.loads(self.descriptor_path.read_text())
            descriptor["gate_integrity"] = [{"path": str(outside)}]
            self.descriptor_path.write_text(json.dumps(descriptor, indent=2) + "\n")
            code, doc = self.status()
            self.assertEqual(doc["gate_integrity"]["state"], "drifted")
            self.assertIn("escapes the workspace", doc["gate_integrity"]["details"])
        finally:
            outside.unlink()

    def test_traversal_path_outside_the_workspace_is_refused(self):
        self.init_workspace()
        descriptor = json.loads(self.descriptor_path.read_text())
        descriptor["gate_integrity"] = [{"path": "../outside-gate.py"}]
        self.descriptor_path.write_text(json.dumps(descriptor, indent=2) + "\n")
        code, doc = self.status()
        self.assertEqual(doc["gate_integrity"]["state"], "drifted")
        self.assertIn("escapes the workspace", doc["gate_integrity"]["details"])


if __name__ == "__main__":
    unittest.main()
