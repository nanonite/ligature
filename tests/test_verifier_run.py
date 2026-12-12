"""Isolated verifier runs (plan.md §8.6 step 3, chainlink #219)."""
import contextlib
import copy
import dataclasses
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import verifier_run  # noqa: E402
import verifier_run_export  # noqa: E402
import verus_binary  # noqa: E402
from schema_utils import make_validator  # noqa: E402


def _manifest(harness="creusot", features=("default",), target="x86_64-unknown-linux-gnu"):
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
            "target": target,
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


def _verus_json_stream(crate_version="test-crate"):
    """The two concatenated documents a real cargo-verus --output-json emits."""
    toolchain = {
        "verus": {"version": "test-toolchain"},
        "verification-results": {"success": True},
        "func-details": {"std": {}},
    }
    crate = {
        "verus": {"version": crate_version},
        "verification-results": {"success": True, "verified": 1, "errors": 0},
        "func-details": {"demo::run": {}},
    }
    return json.dumps(toolchain) + "\n" + json.dumps(crate) + "\n"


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


class VerusBinaryResolutionTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.executable = self.root / "bin" / "verus"
        self.executable.parent.mkdir(parents=True)
        self.executable.write_text("#!/bin/sh\nexit 0\n")
        self.executable.chmod(0o755)

    def test_a_declared_verus_word_wins_and_is_hashed(self):
        descriptor = {
            "verifier_backends": {
                "verus": {"command": f"{self.executable} --version"}
            }
        }
        self.assertEqual(
            verus_binary.resolve_verus_binary(self.root, descriptor),
            self.executable.resolve(),
        )
        expected = "sha256:" + hashlib.sha256(
            self.executable.read_bytes()
        ).hexdigest()
        self.assertEqual(
            verus_binary.verus_binary_sha256(self.root, descriptor), expected
        )

    def test_a_bare_declared_verus_word_is_looked_up_on_path(self):
        """Review of #242: a slash-free declared `verus` word is a PATH
        lookup (as in configure-crate), not a workspace-relative file."""
        descriptor = {"verifier_backends": {"verus": {"command": "verus --version"}}}
        with patch("verus_binary.shutil.which", return_value=str(self.executable)):
            self.assertEqual(
                verus_binary.resolve_verus_binary(self.root, descriptor),
                self.executable.resolve(),
            )
        with patch("verus_binary.shutil.which", return_value=None):
            self.assertIsNone(verus_binary.resolve_verus_binary(self.root, descriptor))

    def test_workspace_level_verus_opt_in_is_honoured(self):
        package = {"metadata": None}
        self.assertFalse(verifier_run._verus_opt_in(package, None))
        self.assertTrue(
            verifier_run._verus_opt_in(package, {"verus": {"verify": True}})
        )
        self.assertTrue(
            verifier_run._verus_opt_in({"metadata": {"verus": {"verify": True}}}, None)
        )

    def test_a_declared_but_missing_verus_does_not_fall_back_to_path(self):
        descriptor = {
            "verifier_backends": {
                "verus": {"command": f"{self.root / 'missing' / 'verus'} --version"}
            }
        }
        with patch("verus_binary.shutil.which", return_value=str(self.executable)):
            self.assertIsNone(verus_binary.resolve_verus_binary(self.root, descriptor))

    def test_path_is_used_without_a_declaration(self):
        with patch("verus_binary.shutil.which", return_value=str(self.executable)):
            self.assertEqual(
                verus_binary.resolve_verus_binary(self.root, None),
                self.executable.resolve(),
            )


class VerifierRunFixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        # Kani resolution probes the selected toolchain's host. Tests must not
        # need a real cargo/toolchain for that; a single test below exercises
        # the real probe and skips when cargo cannot run the default toolchain.
        self.host_target = "x86_64-unknown-linux-gnu"
        self._host_probe = patch(
            "verifier_run._host_target_triple", return_value=self.host_target
        )
        self._host_probe.start()
        self.addCleanup(self._host_probe.stop)
        (self.root / "crates/demo/src").mkdir(parents=True)
        (self.root / "ci/manifest").mkdir(parents=True)
        (self.root / "crates/demo/Cargo.toml").write_text(
            '[package]\nname = "demo"\nversion = "0.1.0"\nedition = "2021"\n'
            '[lib]\nname = "demo"\n'
        )
        (self.root / "crates/demo/src/lib.rs").write_text("pub fn run() {}\n")
        # cargo-creusot 0.16 only looks for a crate-root why3find.json (the
        # pilot's documented copy of verif/why3find.json). The verif/ file is
        # the stable pinned source; the root copy is staged for the run.
        (self.root / "crates/demo/verif").mkdir(parents=True)
        (self.root / "crates/demo/verif/why3find.json").write_text("{}\n")
        (self.root / "crates/demo/why3find.json").write_text("{}\n")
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
            "import os\n"
            "import pathlib\n"
            "import sys\n"
            "import time\n"
            "root = pathlib.Path.cwd()\n"
            "# A Creusot run starts in the crate directory; fixtures live at the workspace root.\n"
            "while root != root.parent and not (root / 'fake-mode').exists() and not (root / 'crates/demo').is_dir():\n"
            "    root = root.parent\n"
            "mode = (root / 'fake-mode').read_text().strip() if (root / 'fake-mode').exists() else 'ok'\n"
            "if mode == 'fail':\n"
            "    print('synthetic verifier failure', file=sys.stderr)\n"
            "    raise SystemExit(1)\n"
            "if mode == 'slow':\n"
            "    time.sleep(0.25)\n"
            "args = sys.argv[1:]\n"
            "if mode == 'mutate':\n"
            "    (root / 'crates/demo/src/lib.rs').write_text('pub fn run() { /* changed */ }\\n')\n"
            "if mode == 'source-noise':\n"
            "    noise = [\n"
            "        root / 'ci/results/verifier-runs/WP-OTHER/creusot/run-2/existing.rs',\n"
            "        root / 'ci/results/verifier-runs/WP-DEMO/creusot/run-1/inside.rs',\n"
            "        root / '.git/hidden.rs',\n"
            "        root / 'vendor/v.rs',\n"
            "        root / 'node_modules/n.rs',\n"
            "        root / 'target/t.rs',\n"
            "    ]\n"
            "    for path in noise:\n"
            "        path.parent.mkdir(parents=True, exist_ok=True)\n"
            "        path.write_text('// noise\\n')\n"
            "proof = None\n"
            "for index, arg in enumerate(args):\n"
            "    if arg == '--output-dir' and index + 1 < len(args):\n"
            "        proof = args[index + 1]\n"
            "    if arg == '--output-json' and index + 1 < len(args):\n"
            "        path = pathlib.Path(args[index + 1])\n"
            "        path.parent.mkdir(parents=True, exist_ok=True)\n"
            "        path.write_text(json.dumps({'verified': 1}) + '\\n')\n"
            "run_root = os.environ.get('LIGATURE_RUN_ROOT')\n"
            "if proof is None and run_root:\n"
            "    proof = str(pathlib.Path(run_root) / 'proof')\n"
            "if proof is not None:\n"
            "    path = pathlib.Path(proof)\n"
            "    path.mkdir(parents=True, exist_ok=True)\n"
            "    (path / 'proof.json').write_text(json.dumps({'proved': True}) + '\\n')\n"
            "if 'verus' in args:\n"
            "    # The real cargo-verus -- --output-json stream has two concatenated\n"
            "    # documents (toolchain pass, then the crate result).\n"
            "    print(json.dumps({'verus': {'version': 'test-toolchain'}, 'verification-results': {'success': True}, 'func-details': {'std': {}}}))\n"
            "    print(json.dumps({'verus': {'version': 'test-crate'}, 'verification-results': {'success': True, 'verified': 1, 'errors': 0}, 'func-details': {'demo::run': {}}}))\n"
            "else:\n"
            "    print('synthetic verifier completed')\n"
        )
        self.fake.chmod(0o755)
        self.seed_cache()

    def seed_cache(self, lockfile=None):
        lockfile = lockfile or (self.root / "crates/demo/Cargo.lock")
        key = verifier_run._sha256_file(lockfile).removeprefix("sha256:")
        cache = self.root / "ci/cache/cargo-home" / key
        (cache / "registry" / "index").mkdir(parents=True, exist_ok=True)
        (cache / "registry" / "index" / "seed.txt").write_text("pinned cache seed\n")
        # A seeded cache is fetched by the current all-target shape; tests that
        # need the pre-#229 shape delete or rewrite this marker.
        (cache / verifier_run.CACHE_METADATA_FILENAME).write_text(
            json.dumps(
                {
                    "schema": "ligature-cargo-cache/1",
                    "fetch_shape": verifier_run.CACHE_FETCH_SHAPE,
                },
                indent=2,
                sort_keys=True,
            )
            + "\n"
        )
        return cache

    def tearDown(self):
        self._tmp.cleanup()

    def set_mode(self, mode: str) -> None:
        (self.root / "fake-mode").write_text(mode + "\n")

    def resolve(self, verifier="creusot", **kwargs):
        return verifier_run.resolve_verifier_run(
            self.root, "WP-DEMO", verifier, **kwargs
        )

    def fake_run(self, run):
        return run.with_command_executable(str(self.fake))


class HostTargetProbeTest(unittest.TestCase):
    """The Kani host probe must mirror the real invocation exactly."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cwd = self.root / "crates/demo"
        self.cwd.mkdir(parents=True)

    def tearDown(self):
        self._tmp.cleanup()

    def test_probe_uses_toolchain_cwd_and_the_isolated_environment(self):
        run_root = self.root / "run"
        environment = verifier_run._isolated_environment(
            run_root, verifier="kani", passthrough=()
        )
        # A caller-supplied ambient leak must not reach the probe: the real
        # run drops RUSTUP_TOOLCHAIN, so a probe that kept it could report a
        # different host than the verifier actually uses.
        environment["RUSTUP_TOOLCHAIN"] = "leaked-toolchain"
        completed = subprocess.CompletedProcess(
            [], 0, "host: aarch64-unknown-linux-gnu\n", ""
        )
        with patch.dict(
            os.environ, {"RUSTUP_TOOLCHAIN": "leaked-toolchain"}
        ), patch(
            "verifier_run.subprocess.run", return_value=completed
        ) as probed:
            host = verifier_run._host_target_triple(
                "/opt/cargo",
                "nightly-2026-05-01",
                cwd=self.cwd,
                environment=environment,
            )

        self.assertEqual(host, "aarch64-unknown-linux-gnu")
        args, kwargs = probed.call_args
        self.assertEqual(
            args[0], ["/opt/cargo", "+nightly-2026-05-01", "-vV"]
        )
        self.assertEqual(kwargs["cwd"], str(self.cwd))
        self.assertNotIn("RUSTUP_TOOLCHAIN", kwargs["env"])
        self.assertEqual(
            kwargs["env"]["CARGO_HOME"], str(run_root / "cargo-home")
        )
        self.assertIsNot(kwargs["env"], os.environ)

    def test_a_hung_probe_is_a_structured_refusal(self):
        environment = {"PATH": "/bin"}
        with patch(
            "verifier_run.subprocess.run",
            side_effect=subprocess.TimeoutExpired(
                ["cargo", "+stable", "-vV"], 120
            ),
        ), self.assertRaises(verifier_run.VerifierRunError) as raised:
            verifier_run._host_target_triple(
                "cargo",
                "stable",
                cwd=self.cwd,
                environment=environment,
            )

        self.assertEqual(raised.exception.code, "target-unsupported")
        self.assertIn("toolchain 'stable'", raised.exception.message)
        self.assertIn("timed out", raised.exception.message)

    @unittest.skipUnless(
        shutil.which("cargo"), "cargo is required to probe a real host"
    )
    def test_the_real_probe_reports_the_default_toolchain_host(self):
        toolchain = "stable"
        rustup = shutil.which("rustup")
        if rustup:
            completed = subprocess.run(
                [rustup, "show", "active-toolchain"],
                capture_output=True,
                text=True,
                check=False,
            )
            words = completed.stdout.split()
            if completed.returncode == 0 and words:
                toolchain = words[0]
        environment = verifier_run._isolated_environment(
            self.root / "run", verifier="kani", passthrough=()
        )
        try:
            host = verifier_run._host_target_triple(
                shutil.which("cargo"),
                toolchain,
                cwd=self.cwd,
                environment=environment,
            )
        except verifier_run.VerifierRunError as exc:
            self.skipTest(f"the default toolchain cannot run the probe: {exc.message}")

        self.assertRegex(host, r"^[A-Za-z0-9_]+-[A-Za-z0-9_]+-")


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
        self.assertEqual(run.cwd, self.root / "crates/demo")
        self.assertIn("+nightly-2026-05-01", command)
        self.assertIn("--", command)
        self.assertIn("--package", command)
        self.assertIn("--lib", command)
        self.assertIn("--target", command)
        self.assertIn("--locked", command)
        # "default" names Cargo's default set, already active without a flag.
        self.assertNotIn("--no-default-features", command)
        self.assertNotIn("--features", command)
        self.assertIn("--target-dir", command)
        self.assertIn(str(run.build_dir), command)
        # cargo-creusot 0.16 cannot redirect proof output and still run
        # why3find; proof output remains in the crate's verif/ directory.
        self.assertNotIn("--output-dir", command)
        self.assertIn("crates/demo/src/lib.rs", run.input_hashes)
        self.assertIn("crates/demo/Cargo.toml", run.input_hashes)
        self.assertIn("crates/demo/Cargo.lock", run.input_hashes)
        self.assertIn("ci/manifest/WP-DEMO.json", run.input_hashes)

    def test_creusot_smoke_command_uses_cargo_flags_after_the_separator(self):
        run = self.resolve(run_id="run-creusot-smoke")
        command = list(run.command)

        self.assertEqual(run.cwd, self.root / "crates/demo")
        self.assertIn("creusot", command)
        separator = command.index("--")
        self.assertLess(command.index("creusot"), separator)
        for flag in ("--package", "--target-dir", "--locked"):
            self.assertGreater(command.index(flag), separator)
        # Manifest ["default"] is Cargo's default set, not a literal feature.
        self.assertNotIn("--no-default-features", command)
        self.assertNotIn("--features", command)
        self.assertNotIn("--output-dir", command)
        # Creusot's why3find step reads the crate-root verif/ tree; pointing
        # OUTPUT_DIR at the run proof directory would hide the generated coma
        # files from the prover, so the run relocates them after the fact.
        self.assertNotIn("OUTPUT_DIR", run.environment)

    def test_kani_smoke_command_omits_unsupported_cargo_flags(self):
        (self.root / "ci/manifest/WP-DEMO.json").write_text(
            json.dumps(_manifest(harness="kani_demo", features=()))
        )
        run = self.resolve("kani", run_id="run-kani-smoke")
        command = list(run.command)

        # Every verifier starts in the crate directory so the crate's
        # .cargo/config.toml is loaded rather than merely hashed.
        self.assertEqual(run.cwd, self.root / "crates/demo")
        self.assertIn("--target-dir", command)
        self.assertIn("--output-format", command)
        self.assertIn("--output-into-files", command)
        manifest = command[command.index("--manifest-path") + 1]
        self.assertTrue(Path(manifest).is_absolute(), manifest)
        self.assertEqual(Path(manifest), self.root / "crates/demo/Cargo.toml")
        for flag in (
            "--target",
            "--locked",
            "--no-default-features",
            "--features",
        ):
            self.assertNotIn(flag, command)

    def test_kani_probes_the_host_with_the_run_toolchain_cwd_and_environment(self):
        (self.root / "ci/manifest/WP-DEMO.json").write_text(
            json.dumps(_manifest(harness="kani_demo", features=()))
        )
        with patch(
            "verifier_run._host_target_triple", return_value=self.host_target
        ) as probed:
            run = self.resolve("kani", run_id="run-kani-probe")

        args, kwargs = probed.call_args
        self.assertEqual(args[0], run.cargo)
        self.assertEqual(args[1], run.toolchain)
        self.assertEqual(kwargs["cwd"], run.cwd)
        self.assertEqual(kwargs["environment"], run.environment)

    def test_verus_command_puts_cargo_options_before_the_target_selector(self):
        (self.root / "ci/manifest/WP-DEMO.json").write_text(
            json.dumps(_manifest(harness="verus", features=()))
        )
        run = self.resolve("verus", run_id="run-verus-smoke")
        command = list(run.command)

        self.assertIn("verus", command)
        self.assertIn("verify", command)
        # cargo-verus refuses --target before the selector, rejects
        # --output-json before `--`, and rejects any Cargo-forwarded option
        # after the target selector. The machine-readable result is requested
        # from the Verus binary after `--` (#222).
        self.assertNotIn("--target", command)
        self.assertEqual(command[-3:], ["--lib", "--", "--output-json"])
        self.assertIn('build.target="x86_64-unknown-linux-gnu"', command)
        for flag in ("--manifest-path", "--package", "--target-dir", "--locked"):
            self.assertGreater(command.index("--lib"), command.index(flag))

    def test_verus_binary_hash_is_recorded_and_checked_when_present(self):
        (self.root / "ci/manifest/WP-DEMO.json").write_text(
            json.dumps(_manifest(harness="verus", features=()))
        )
        digest = "sha256:" + "d" * 64
        with patch("verifier_run.verus_binary_sha256", return_value=digest):
            run = self.resolve("verus", run_id="run-verus-binary")
        self.assertEqual(run.verus_binary_sha256, digest)

        executed = verifier_run.execute_verifier_run(self.fake_run(run))
        self.assertEqual(executed["verus_binary_sha256"], digest)
        with patch("verifier_run.verus_binary_sha256", return_value=digest):
            self.assertEqual(
                verifier_run.validate_verifier_run(self.root, run.record_path), []
            )

        changed = "sha256:" + "e" * 64
        with patch("verifier_run.verus_binary_sha256", return_value=changed):
            errors = verifier_run.validate_verifier_run(self.root, run.record_path)
        self.assertTrue(
            any("Verus binary changed after the run" in error for error in errors),
            errors,
        )

    def test_a_verus_record_without_a_binary_hash_stays_valid(self):
        (self.root / "ci/manifest/WP-DEMO.json").write_text(
            json.dumps(_manifest(harness="verus", features=()))
        )
        with patch("verifier_run.verus_binary_sha256", return_value=None):
            run = self.resolve("verus", run_id="run-verus-no-binary")
        self.assertIsNone(run.verus_binary_sha256)

        executed = verifier_run.execute_verifier_run(self.fake_run(run))
        self.assertNotIn("verus_binary_sha256", executed)
        # The absence of the optional field is not an error even if a Verus
        # executable happens to resolve now.
        with patch(
            "verifier_run.verus_binary_sha256",
            return_value="sha256:" + "f" * 64,
        ):
            self.assertEqual(
                verifier_run.validate_verifier_run(self.root, run.record_path), []
            )

    def test_a_verified_build_publishes_run_linked_producer_provenance(self):
        identity = {
            "kind": "zipapp",
            "product_name": "ligature",
            "version": "1.6.7",
            "verified": "true",
            "interpreter_ok": True,
            "content_hash": "sha256:" + "a" * 64,
            "source_commit": "cafebabe",
            "source_dirty": True,
            "working_tree_diff_hash": "sha256:" + "b" * 64,
            "verifier_matrix_error": None,
            "matrix_evidence_errors": [],
        }
        with patch(
            "verifier_run.adjudicator.current_identity", return_value=identity
        ):
            run = self.resolve("creusot", run_id="run-producer-provenance")
            record = verifier_run.execute_verifier_run(self.fake_run(run))
        path = run.run_root / verifier_run.PRODUCER_PROVENANCE_FILENAME
        self.assertTrue(path.is_file())
        payload = json.loads(path.read_text())
        self.assertEqual(payload["product_version"], "1.6.7")
        self.assertEqual(payload["content_hash"], identity["content_hash"])
        self.assertEqual(payload["source_commit"], "cafebabe")
        self.assertIs(payload["source_dirty"], True)
        self.assertEqual(
            payload["working_tree_diff_hash"], identity["working_tree_diff_hash"]
        )
        entries = {output["path"]: output["sha256"] for output in record["outputs"]}
        self.assertEqual(
            entries[verifier_run.PRODUCER_PROVENANCE_FILENAME],
            verifier_run._sha256_file(path),
        )
        self.assertEqual(
            verifier_run.validate_verifier_run(self.root, run.record_path), []
        )
        exported = verifier_run_export.export_run(self.root, run.run_root)
        self.assertEqual(exported["producer_version"], "1.6.7")
        self.assertEqual(exported["producer"]["status"], "match")
        report = verifier_run_export.check_run(self.root, run.run_root, exported)
        self.assertEqual(report["overall"], "match")

    def test_an_unattested_build_publishes_no_producer_provenance(self):
        for identity in (
            {
                "kind": "source-checkout",
                "product_name": "ligature",
                "version": "1.6.7",
                "verified": "unknown",
                "interpreter_ok": True,
                "content_hash": None,
                "source_commit": None,
                "source_dirty": None,
                "working_tree_diff_hash": None,
                "verifier_matrix_error": None,
                "matrix_evidence_errors": [],
            },
            {
                "kind": "zipapp",
                "product_name": "ligature",
                "version": "1.6.7",
                "verified": "false",
                "interpreter_ok": True,
                "content_hash": "sha256:" + "c" * 64,
                "source_commit": "cafebabe",
                "source_dirty": False,
                "working_tree_diff_hash": None,
                "verifier_matrix_error": None,
                "matrix_evidence_errors": [],
            },
        ):
            with self.subTest(verified=identity["verified"]):
                with patch(
                    "verifier_run.adjudicator.current_identity",
                    return_value=identity,
                ):
                    run = self.resolve(
                        "creusot", run_id=f"run-unattested-{identity['verified']}"
                    )
                    record = verifier_run.execute_verifier_run(self.fake_run(run))
                self.assertFalse(
                    (run.run_root / verifier_run.PRODUCER_PROVENANCE_FILENAME).exists()
                )
                self.assertNotIn(
                    verifier_run.PRODUCER_PROVENANCE_FILENAME,
                    {output["path"] for output in record["outputs"]},
                )
                exported = verifier_run_export.export_run(self.root, run.run_root)
                self.assertIsNone(exported["producer_version"])
                self.assertEqual(exported["producer"]["status"], "unavailable")

    def test_kani_refuses_a_non_default_feature_set_it_cannot_pass(self):
        (self.root / "ci/manifest/WP-DEMO.json").write_text(
            json.dumps(_manifest(harness="kani_demo", features=("extra",)))
        )
        with self.assertRaises(verifier_run.VerifierRunError) as raised:
            self.resolve("kani", run_id="run-kani-features")
        self.assertEqual(raised.exception.code, "features-unsupported")

    def test_verifier_mismatch_is_refused_before_any_run(self):
        with self.assertRaises(verifier_run.VerifierRunError) as raised:
            self.resolve("verus", run_id="run-1")
        self.assertEqual(raised.exception.code, "verifier-mismatch")

    def test_an_unknown_inferred_harness_is_refused_before_any_run(self):
        manifest = _manifest()
        guarantee = manifest["definition_of_done"]["provided_guarantees"][0]
        guarantee["harness"] = "external-proptest"
        guarantee["required_assurance"]["accepted_evidence_kinds"] = ["external-proptest"]
        (self.root / "ci/manifest/WP-DEMO.json").write_text(json.dumps(manifest))
        with self.assertRaises(verifier_run.VerifierRunError) as raised:
            self.resolve(None, run_id="run-1")
        self.assertEqual(raised.exception.code, "verifier-unsupported")
        self.assertIn("external-proptest", raised.exception.message)
        self.assertFalse((self.root / "ci/results/verifier-runs").exists())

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
        self.assertNotIn("--target", command)
        self.assertNotIn("--locked", command)

    def test_creusot_requires_the_crate_root_why3find_config_when_executing(self):
        why3find = self.root / "crates/demo/why3find.json"
        why3find.unlink()

        # Resolution still succeeds so --dry-run/--fetch-cache can report the
        # pending requirement; execution refuses before creating a run root.
        run = self.resolve(run_id="run-no-why3find")
        with self.assertRaises(verifier_run.VerifierRunError) as raised:
            verifier_run.execute_verifier_run(
                run, runner=lambda *_args, **_kwargs: self.fail("must not execute")
            )

        self.assertEqual(raised.exception.code, "why3find-config-missing")
        self.assertIn("verif/why3find.json", raised.exception.message)
        self.assertIn("crates/demo/why3find.json", raised.exception.message)
        self.assertIn("crates/demo/why3find.json", raised.exception.required_inputs)
        self.assertFalse((self.root / "ci/results/verifier-runs").exists())

    def test_creusot_pins_the_stable_why3find_source_not_the_staged_copy(self):
        run = self.resolve(run_id="run-why3find")
        self.assertIn("crates/demo/verif/why3find.json", run.input_hashes)
        self.assertNotIn("crates/demo/why3find.json", run.input_hashes)
        self.assertEqual(
            run.why3find["source"], "crates/demo/verif/why3find.json"
        )

        (self.root / "crates/demo/verif/why3find.json").write_text(
            '{"changed": true}\n'
        )
        with self.assertRaises(verifier_run.VerifierRunError) as raised:
            verifier_run.execute_verifier_run(
                run, runner=lambda *_args, **_kwargs: self.fail("must not execute")
            )
        self.assertEqual(raised.exception.code, "input-changed")
        self.assertIn("crates/demo/verif/why3find.json", raised.exception.message)

    def test_creusot_refuses_a_staged_why3find_copy_that_differs(self):
        (self.root / "crates/demo/why3find.json").write_text('{"stale": true}\n')
        run = self.resolve(run_id="run-why3find-stale")

        with self.assertRaises(verifier_run.VerifierRunError) as raised:
            verifier_run.execute_verifier_run(
                run, runner=lambda *_args, **_kwargs: self.fail("must not execute")
            )

        self.assertEqual(raised.exception.code, "why3find-config-mismatch")
        self.assertIn("crates/demo/why3find.json", raised.exception.message)
        self.assertIn("crates/demo/verif/why3find.json", raised.exception.message)
        self.assertFalse((self.root / "ci/results/verifier-runs").exists())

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

    def test_unknown_harnesses_only_refuse_when_inferring(self):
        manifest = _manifest()
        guarantee = copy.deepcopy(
            manifest["definition_of_done"]["provided_guarantees"][0]
        )
        guarantee["harness"] = "proptest_x"
        manifest["definition_of_done"]["provided_guarantees"].append(guarantee)

        self.assertEqual(verifier_run._selected_verifier(manifest, "creusot"), "creusot")
        with self.assertRaises(verifier_run.VerifierRunError) as raised:
            verifier_run._selected_verifier(manifest, None)
        self.assertEqual(raised.exception.code, "verifier-unsupported")
        with self.assertRaises(verifier_run.VerifierRunError) as mismatch:
            verifier_run._selected_verifier(manifest, "verus")
        self.assertEqual(mismatch.exception.code, "verifier-mismatch")

    def test_dot_crate_fallback_only_applies_to_a_sole_root_crate(self):
        manifest = _manifest()
        manifest["functions"] = ["cor::f"]
        descriptor = _descriptor()
        descriptor["crates"] = [
            {
                "crate_dir": ".",
                "contracts_crate": "contracts",
                "specs_search_root": "specs",
            },
            {
                "crate_dir": "crates/core",
                "contracts_crate": "contracts",
                "specs_search_root": "crates/core/specs",
            },
        ]
        with self.assertRaises(verifier_run.VerifierRunError) as raised:
            verifier_run._manifest_crate_dir(self.root, manifest, descriptor)
        self.assertEqual(raised.exception.code, "crate-unresolved")

        descriptor["crates"] = descriptor["crates"][:1]
        crate_dir, cargo_manifest = verifier_run._manifest_crate_dir(
            self.root, manifest, descriptor
        )
        self.assertEqual(crate_dir, ".")
        self.assertEqual(cargo_manifest, self.root / "Cargo.toml")

    def test_an_unresolvable_executable_passthrough_refuses(self):
        with patch.dict(os.environ, {"Z3_EXE": str(self.root / "missing-z3")}, clear=False):
            with self.assertRaises(verifier_run.VerifierRunError) as raised:
                self.resolve(run_id="run-z3-missing")
        self.assertEqual(raised.exception.code, "passthrough-unresolved")
        self.assertFalse((self.root / "ci/results/verifier-runs").exists())

    def test_executable_passthrough_hash_detects_change_and_deletion(self):
        z3 = self.root / "z3-stub"
        z3.write_text("#!/bin/sh\nexit 0\n")
        z3.chmod(0o755)
        captured = {}

        def runner(command, **kwargs):
            captured["env"] = kwargs["env"]
            return subprocess.CompletedProcess(command, 0, "", "")

        with patch.dict(os.environ, {"Z3_EXE": str(z3)}, clear=False):
            run = self.fake_run(self.resolve(run_id="run-z3"))
            self.assertIn("Z3_EXE", run.passthrough_hashes)
            record = verifier_run.execute_verifier_run(run, runner=runner)
            self.assertEqual(
                record["environment_passthrough_hashes"]["Z3_EXE"],
                run.passthrough_hashes["Z3_EXE"],
            )
            self.assertEqual(verifier_run.validate_verifier_run(self.root, run.record_path), [])

            z3.write_text("#!/bin/sh\nexit 1\n")
            errors = verifier_run.validate_verifier_run(self.root, run.record_path)
            self.assertTrue(
                any("Z3_EXE executable hash changed" in error for error in errors), errors
            )

            z3.unlink()
            errors = verifier_run.validate_verifier_run(self.root, run.record_path)
            self.assertTrue(
                any("Z3_EXE no longer resolves" in error for error in errors), errors
            )

    def test_audited_build_file_drift_refuses_before_cargo_runs(self):
        with patch(
            "configure_crate_profile.profile_build_file_errors",
            return_value=["crates/demo (cargo-creusot): build file crates/demo/Cargo.toml no longer matches"],
        ):
            with self.assertRaises(verifier_run.VerifierRunError) as raised:
                self.resolve(run_id="run-1")
        self.assertEqual(raised.exception.code, "build-file-drift")

    def test_a_corrupt_audit_ledger_refuses_instead_of_failing_open(self):
        ledger = self.root / "ci/results/protected-writes.jsonl"
        ledger.parent.mkdir(parents=True, exist_ok=True)
        ledger.write_text("{not json\n")
        with self.assertRaises(verifier_run.VerifierRunError) as raised:
            self.resolve(run_id="run-1")
        self.assertEqual(raised.exception.code, "build-file-audit-unreadable")
        self.assertFalse((self.root / "ci/results/verifier-runs").exists())

    def test_audit_drift_matches_an_exact_crate_path_not_a_substring(self):
        descriptor = _descriptor()
        with patch(
            "configure_crate_profile.profile_build_file_errors",
            return_value=["crates/demo (cargo-creusot): build file drift"],
        ):
            self.assertEqual(verifier_run._audit_drift(self.root, descriptor, "a"), [])
            self.assertEqual(
                verifier_run._audit_drift(self.root, descriptor, "crates/demo"),
                ["crates/demo (cargo-creusot): build file drift"],
            )

    def test_a_deleted_recorded_build_file_refuses_when_the_ledger_exists(self):
        descriptor = _descriptor()
        ledger = self.root / "ci/results/protected-writes.jsonl"
        ledger.parent.mkdir(parents=True, exist_ok=True)
        ledger.write_text(
            '{"event": "crate-profile-configuration", "build_files": ['
            '{"path": "Cargo.lock", "before_hash": "sha256:' + "a" * 64
            + '", "after_hash": null}]}\n'
        )
        with patch(
            "configure_crate_profile.profile_build_file_errors",
            side_effect=FileNotFoundError("Cargo.lock"),
        ):
            with self.assertRaises(verifier_run.VerifierRunError) as raised:
                verifier_run._audit_drift(self.root, descriptor, "crates/demo")
        self.assertEqual(raised.exception.code, "build-file-audit-unreadable")
        self.assertIn("recorded build file is missing", raised.exception.message)

    def test_an_absent_ledger_is_the_only_file_not_found_that_is_ignored(self):
        descriptor = _descriptor()
        with patch(
            "configure_crate_profile.profile_build_file_errors",
            side_effect=FileNotFoundError("protected-writes.jsonl"),
        ):
            self.assertEqual(
                verifier_run._audit_drift(self.root, descriptor, "crates/demo"), []
            )


class FeatureSelectionTest(VerifierRunFixture):
    """Manifest feature ``default`` is Cargo's default set, not a literal name (#228)."""

    CASES = (
        # label, manifest features, explicit [features] default value (None = no table)
        ("default-no-features-table", ("default",), None),
        ("default-explicit-default", ("default",), ()),
        ("default-and-extra", ("default", "extra"), None),
        ("empty", (), None),
        ("extra-only", ("extra",), None),
    )

    def _write_crate_manifest(self, explicit_default):
        cargo_toml = (
            '[package]\nname = "demo"\nversion = "0.1.0"\nedition = "2021"\n'
            '[lib]\nname = "demo"\n'
        )
        if explicit_default is not None:
            cargo_toml += (
                "\n[features]\ndefault = "
                + json.dumps(list(explicit_default))
                + "\n"
            )
        (self.root / "crates/demo/Cargo.toml").write_text(cargo_toml)

    def _set_crate(self, features, explicit_default):
        manifest = _manifest(harness="creusot", features=features)
        (self.root / "ci/manifest/WP-DEMO.json").write_text(json.dumps(manifest))
        self._write_crate_manifest(explicit_default)

    def _set_verus_crate(self, features, explicit_default=None):
        (self.root / "ci/manifest/WP-DEMO.json").write_text(
            json.dumps(_manifest(harness="verus", features=features))
        )
        self._write_crate_manifest(explicit_default)

    @staticmethod
    def _expected_flags(features):
        table = {
            (): ["--no-default-features"],
            ("default",): [],
            ("default", "extra"): ["--features", "extra"],
            ("extra",): ["--no-default-features", "--features", "extra"],
        }
        return table[tuple(features)]

    @staticmethod
    def _feature_flags(argv):
        flags = []
        index = 0
        while index < len(argv):
            if argv[index] == "--no-default-features":
                flags.append(argv[index])
                index += 1
            elif argv[index] == "--features":
                flags.extend(argv[index:index + 2])
                index += 2
            else:
                index += 1
        return flags

    def test_cargo_feature_flags_matrix(self):
        for label, features, _explicit in self.CASES:
            with self.subTest(case=label):
                self.assertEqual(
                    verifier_run._cargo_feature_flags(features),
                    self._expected_flags(features),
                )

    def test_creusot_feature_selection_command_cache_warm_and_check(self):
        for label, features, explicit_default in self.CASES:
            with self.subTest(case=label):
                self._set_crate(features, explicit_default)
                run = self.resolve("creusot", run_id=f"run-creusot-features-{label}")
                expected = self._expected_flags(features)
                self.assertEqual(self._feature_flags(run.command), expected)

                warm = verifier_run._cache_warm_command(run, run.run_root / "target")
                self.assertIsNotNone(warm)
                self.assertEqual(self._feature_flags(warm[0]), expected)

                executed = verifier_run.execute_verifier_run(self.fake_run(run))
                self.assertEqual(executed["status"], "completed")
                self.assertEqual(
                    verifier_run.validate_verifier_run(
                        self.root, run.record_path
                    ),
                    [],
                )
                # run.json keeps the manifest features as declared.
                self.assertEqual(
                    executed["configuration"]["features"], list(features)
                )

    def test_verus_feature_selection_command_and_check(self):
        for label, features, explicit_default in self.CASES:
            with self.subTest(case=label):
                self._set_verus_crate(features, explicit_default)
                run = self.resolve("verus", run_id=f"run-verus-features-{label}")
                expected = self._expected_flags(features)
                self.assertEqual(self._feature_flags(run.command), expected)

                executed = verifier_run.execute_verifier_run(self.fake_run(run))
                self.assertEqual(executed["status"], "completed")
                self.assertEqual(
                    verifier_run.validate_verifier_run(
                        self.root, run.record_path
                    ),
                    [],
                )
                self.assertEqual(
                    executed["configuration"]["features"], list(features)
                )


    def test_dry_run_renders_resolved_feature_flags(self):
        # The dry-run payload renders the resolved command, so it must not
        # reintroduce the literal default feature the builder dropped.
        (self.root / "ci/manifest/WP-DEMO.json").write_text(
            json.dumps(_manifest(harness="creusot", features=("default",)))
        )
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = verifier_run.main([
                "--workspace", str(self.root),
                "--work-package", "WP-DEMO",
                "--verifier", "creusot",
                "--run-id", "run-dry-features",
                "--dry-run",
            ])
        self.assertEqual(code, 0)
        payload = json.loads(buffer.getvalue())
        self.assertEqual(self._feature_flags(payload["command"]), [])
        self.assertEqual(payload["configuration"]["features"], ["default"])


class PathDependencyAndModuleTreeTest(VerifierRunFixture):
    def add_path_dependency(self):
        support = self.root / "crates/support"
        (support / "src").mkdir(parents=True)
        (support / "Cargo.toml").write_text(
            '[package]\nname = "support"\nversion = "0.1.0"\nedition = "2021"\n'
            '[lib]\nname = "support"\npath = "src/lib.rs"\n'
        )
        (support / "src/lib.rs").write_text("pub fn helper() -> u32 { 1 }\n")
        demo_manifest = self.root / "crates/demo/Cargo.toml"
        demo_manifest.write_text(
            demo_manifest.read_text()
            + '\n[dependencies]\nsupport = { path = "../support" }\n'
        )
        subprocess.run(
            [
                "cargo",
                "generate-lockfile",
                "--offline",
                "--manifest-path",
                str(demo_manifest),
            ],
            check=True,
            capture_output=True,
        )
        return support / "src/lib.rs"

    def test_editing_a_sibling_path_dependency_is_an_input_change(self):
        support_source = self.add_path_dependency()
        run = self.fake_run(self.resolve(run_id="run-path-dep"))
        self.assertIn("crates/support/src/lib.rs", run.input_hashes)
        self.assertIn("support", [p["package"] for p in run.source_scan["packages"]])

        support_source.write_text("pub fn helper() -> u32 { 2 }\n")
        with self.assertRaises(verifier_run.VerifierRunError) as raised:
            verifier_run.execute_verifier_run(
                run, runner=lambda *_args, **_kwargs: self.fail("must not execute")
            )
        self.assertEqual(raised.exception.code, "input-changed")
        self.assertIn("crates/support/src/lib.rs", raised.exception.message)

    def test_module_tree_pins_declared_src_target_and_ignores_unreached_files(self):
        source = self.root / "crates/demo/src/lib.rs"
        source.write_text(source.read_text() + "\nmod target;\n")
        target = self.root / "crates/demo/src/target.rs"
        target.write_text("pub mod spec;\n")
        spec = self.root / "crates/demo/src/target/spec.rs"
        spec.parent.mkdir(parents=True)
        spec.write_text("pub fn nested() -> u32 { 1 }\n")
        unreached = self.root / "crates/demo/src/unused.rs"
        unreached.write_text("pub fn unused() {}\n")

        run = self.resolve(run_id="run-module-tree")

        self.assertEqual(run.source_scan["mode"], "module-tree")
        self.assertIn("crates/demo/src/target/spec.rs", run.input_hashes)
        self.assertIn("crates/demo/src/target.rs", run.input_hashes)
        self.assertNotIn("crates/demo/src/unused.rs", run.input_hashes)

    def test_a_literal_path_attribute_is_followed_not_a_fallback(self):
        # strip_noncode blanks a literal path's value; the non-literal guard
        # used to match the closing `]` and fall back for every real #[path]
        # module (chainlink #222).
        source = self.root / "crates/demo/src/lib.rs"
        source.write_text(
            source.read_text() + '\n#[path = "verif/spec.rs"]\nmod spec;\n'
        )
        spec = self.root / "crates/demo/src/verif/spec.rs"
        spec.parent.mkdir(parents=True)
        spec.write_text("pub fn nested() -> u32 { 1 }\n")
        unreached = self.root / "crates/demo/src/unreached.rs"
        unreached.write_text("pub fn unused() {}\n")

        run = self.resolve(run_id="run-literal-path")

        self.assertEqual(run.source_scan["mode"], "module-tree")
        self.assertIn("crates/demo/src/verif/spec.rs", run.input_hashes)
        self.assertNotIn("crates/demo/src/unreached.rs", run.input_hashes)

    def test_mod_declarations_inside_a_verus_block_are_followed(self):
        source = self.root / "crates/demo/src/lib.rs"
        source.write_text(
            "verus! {\n"
            "mod target;\n"
            "}\n"
        )
        target = self.root / "crates/demo/src/target.rs"
        target.write_text("pub fn nested() -> u32 { 1 }\n")

        run = self.resolve(run_id="run-verus-block-mod")

        self.assertEqual(run.source_scan["mode"], "module-tree")
        self.assertIn("crates/demo/src/target.rs", run.input_hashes)

    def test_an_inline_module_inside_a_verus_block_uses_the_documented_fallback(self):
        source = self.root / "crates/demo/src/lib.rs"
        source.write_text(
            "verus! {\n"
            "mod inner {\n"
            "    pub fn nested() -> u32 { 1 }\n"
            "}\n"
            "}\n"
        )
        extra = self.root / "crates/demo/src/unreached.rs"
        extra.write_text("pub fn extra() {}\n")

        run = self.resolve(run_id="run-verus-inline-mod")

        self.assertIn(run.source_scan["mode"], ("directory-fallback", "mixed"))
        self.assertIn(
            "inline module", run.source_scan["fallbacks"][0]["reason"]
        )
        self.assertIn("crates/demo/src/unreached.rs", run.input_hashes)

    def test_registry_dependencies_are_not_walked_as_path_sources(self):
        package = {
            "name": "demo",
            "manifest_path": str(self.root / "crates/demo/Cargo.toml"),
            "targets": [],
            "dependencies": [
                {"name": "itoa", "path": None, "source": "registry+https://github.com/rust-lang/crates.io-index"},
            ],
        }
        packages = verifier_run._collect_path_packages(
            self.root, {"packages": [package]}, package
        )
        self.assertEqual([item["name"] for item in packages], ["demo"])

    def test_unresolvable_module_falls_back_and_records_the_reason(self):
        source = self.root / "crates/demo/src/lib.rs"
        source.write_text(
            source.read_text()
            + '\n#[path = concat!("hidden", ".rs")]\nmod hidden;\n'
        )
        extra = self.root / "crates/demo/src/unreached.rs"
        extra.write_text("pub fn extra() {}\n")

        run = self.resolve(run_id="run-fallback")

        self.assertIn(run.source_scan["mode"], ("directory-fallback", "mixed"))
        self.assertTrue(run.source_scan["fallbacks"])
        self.assertIn("non-literal #[path]", run.source_scan["fallbacks"][0]["reason"])
        self.assertIn("crates/demo/src/unreached.rs", run.input_hashes)


class CargoAndToolchainIdentityTest(VerifierRunFixture):
    def test_an_explicit_symlinked_cargo_keeps_its_argv_path(self):
        real = self.root / "real-cargo"
        real.write_text("#!/bin/sh\nexit 0\n")
        real.chmod(0o755)
        link = self.root / "cargo-link"
        os.symlink(real, link)

        argv, hash_path = verifier_run._resolve_cargo(self.root, str(link))

        self.assertEqual(argv, str(link.absolute()))
        self.assertTrue(Path(argv).is_symlink())
        self.assertEqual(hash_path, real.resolve())

    def test_toolchain_channels_compare_by_normalised_equality(self):
        path = self.root / "rust-toolchain.toml"

        def write(channel: str) -> None:
            path.write_text(f'[toolchain]\nchannel = "{channel}"\n')

        for pinned, channel in (
            ("nightly", "nightly-2024-05-01"),
            ("1.7", "1.75.0"),
            ("1.75.0", "1.75.1"),
        ):
            with self.subTest(pinned=pinned, channel=channel):
                write(channel)
                with self.assertRaises(verifier_run.VerifierRunError) as raised:
                    verifier_run._check_toolchain_file(path, pinned)
                self.assertEqual(raised.exception.code, "toolchain-mismatch")

        for pinned, channel in (
            ("1.75.0", "1.75.0-x86_64-unknown-linux-gnu"),
            ("nightly-2026-04-21", "nightly-2026-04-21-aarch64-apple-darwin"),
        ):
            with self.subTest(pinned=pinned, channel=channel):
                write(channel)
                verifier_run._check_toolchain_file(path, pinned)


class ExecutionTest(VerifierRunFixture):
    def test_default_runner_publishes_a_failed_record_when_cargo_cannot_exec(self):
        run = self.resolve(run_id="run-nonexec")
        not_executable = self.root / "not-executable"
        not_executable.write_text("#!/bin/sh\nexit 0\n")
        not_executable.chmod(0o644)
        run = run.with_command_executable(str(not_executable))

        record = verifier_run.execute_verifier_run(run)

        self.assertEqual(record["status"], "failed")
        self.assertIsNone(record["process"]["exit_code"])
        self.assertIn(
            "verifier run could not be executed", record["process"]["stderr_tail"]
        )
        self.assertTrue(run.record_path.is_file())
        self.assertFalse((run.run_root / ".incomplete").exists())

    def test_the_real_runner_starts_in_the_resolved_cwd(self):
        run = self.resolve(run_id="run-cwd")
        captured = {}

        def fake_process(command, *, workspace, environment, timeout):
            captured["workspace"] = workspace
            return 0, "ok\n", "", False

        with patch("verifier_run._run_process", side_effect=fake_process):
            record = verifier_run.execute_verifier_run(run)

        self.assertEqual(record["status"], "completed")
        # Every verifier run resolves its cwd to the crate directory so Cargo
        # sees that directory's `.cargo/config.toml`.
        self.assertEqual(captured["workspace"], run.cwd)
        self.assertEqual(run.cwd, self.root / "crates/demo")

    def test_creusot_relocates_generated_proof_artifacts_into_the_run_root(self):
        run = self.resolve(run_id="run-creusot-relocate")

        def fake_process(command, *, workspace, environment, timeout):
            # cargo-creusot 0.16 writes to the crate-root verif/ tree that its
            # why3find step reads, then the run moves the artifacts out.
            generated = workspace / "verif" / "demo_rlib"
            generated.mkdir(parents=True)
            (generated / "increment.coma").write_text("coma\n")
            proofs = workspace / "why3find.proofs"
            proofs.mkdir()
            (proofs / "verif.demo_rlib.increment.json").write_text("{}\n")
            return 0, "Proved (verif/demo_rlib/increment.coma)\n", "", False

        with patch("verifier_run._run_process", side_effect=fake_process):
            record = verifier_run.execute_verifier_run(run)

        self.assertEqual(record["status"], "completed")
        self.assertIn(
            "proof/verif/demo_rlib/increment.coma",
            [output["path"] for output in record["outputs"]],
        )
        self.assertIn(
            "proof/why3find.proofs/verif.demo_rlib.increment.json",
            [output["path"] for output in record["outputs"]],
        )
        self.assertFalse((self.root / "crates/demo/verif/demo_rlib").exists())
        self.assertFalse((self.root / "crates/demo/why3find.proofs").exists())

    def _creusot_ok_process(self, command, *, workspace, environment, timeout):
        generated = workspace / "verif" / "demo_rlib"
        generated.mkdir(parents=True)
        (generated / "increment.coma").write_text("coma\n")
        return 0, "Proved\n", "", False

    def test_creusot_refuses_when_crate_local_output_already_exists(self):
        run = self.resolve(run_id="run-creusot-preexisting")
        stale = self.root / "crates/demo/verif/demo_rlib"
        stale.mkdir(parents=True)
        (stale / "old.coma").write_text("old\n")

        with patch("verifier_run._run_process", side_effect=self._creusot_ok_process):
            with self.assertRaises(verifier_run.VerifierRunError) as caught:
                verifier_run.execute_verifier_run(run)

        self.assertEqual(caught.exception.code, "creusot-output-exists")
        self.assertTrue((stale / "old.coma").is_file())
        # A refusal leaves nothing behind, so the same run id can be retried.
        self.assertFalse(run.run_root.exists())
        self.assertTrue(self._lock_is_free(run))

    def test_creusot_refuses_an_unmapped_target_kind(self):
        run = self.resolve(run_id="run-creusot-kind")
        odd = dataclasses.replace(run, target_kind="proc-macro")

        with self.assertRaises(verifier_run.VerifierRunError) as caught:
            verifier_run._creusot_generated_paths(odd)

        self.assertEqual(caught.exception.code, "creusot-target-kind-unsupported")

    def test_concurrent_creusot_runs_on_one_crate_are_serialised(self):
        first = self.fake_run(self.resolve(run_id="run-creusot-lock-a"))
        second = self.fake_run(self.resolve(run_id="run-creusot-lock-b"))
        guard = threading.Lock()
        state = {"active": 0, "overlap": False}

        def fake_process(command, *, workspace, environment, timeout):
            with guard:
                state["active"] += 1
                state["overlap"] = state["overlap"] or state["active"] > 1
            try:
                time.sleep(0.2)
                return self._creusot_ok_process(
                    command, workspace=workspace, environment=environment, timeout=timeout
                )
            finally:
                with guard:
                    state["active"] -= 1

        with patch("verifier_run._run_process", side_effect=fake_process):
            with ThreadPoolExecutor(max_workers=2) as pool:
                records = list(
                    pool.map(verifier_run.execute_verifier_run, (first, second))
                )

        self.assertFalse(state["overlap"])
        self.assertEqual([r["status"] for r in records], ["completed", "completed"])
        for record in records:
            self.assertIn(
                "proof/verif/demo_rlib/increment.coma",
                [output["path"] for output in record["outputs"]],
            )

    def test_a_failed_relocation_publishes_a_failed_record(self):
        run = self.resolve(run_id="run-creusot-move-fails")

        with patch("verifier_run._run_process", side_effect=self._creusot_ok_process), patch(
            "verifier_run.shutil.move", side_effect=OSError("cross-device")
        ):
            record = verifier_run.execute_verifier_run(run)

        self.assertEqual(record["status"], "failed")
        self.assertTrue(record["reason"].startswith("could not relocate Creusot outputs"))
        self.assertNotIn("exited None", record["reason"])
        # Leftovers are cleaned so the next run is not refused.
        self.assertFalse((self.root / "crates/demo/verif/demo_rlib").exists())
        self.assertTrue(self._lock_is_free(run))

    def _lock_is_free(self, run):
        done = threading.Event()

        def take():
            with verifier_run._creusot_crate_lock(run):
                done.set()

        worker = threading.Thread(target=take, daemon=True)
        worker.start()
        return done.wait(5)

    def test_a_waiting_creusot_run_revalidates_its_inputs_after_the_lock(self):
        first = self.resolve(run_id="run-creusot-wait-a")
        second = self.fake_run(self.resolve(run_id="run-creusot-wait-b"))
        outcome = {}

        def attempt():
            try:
                outcome["record"] = verifier_run.execute_verifier_run(second)
            except verifier_run.VerifierRunError as exc:
                outcome["error"] = exc

        with verifier_run._creusot_crate_lock(first):
            worker = threading.Thread(target=attempt)
            worker.start()
            time.sleep(0.3)
            lockfile = self.root / "crates/demo/Cargo.lock"
            lockfile.write_text(lockfile.read_text() + "# edited while queued\n")
        worker.join(30)

        self.assertIn("error", outcome)
        self.assertEqual(outcome["error"].code, "input-changed")

    def test_an_interrupted_creusot_run_cleans_its_crate_local_output(self):
        run = self.resolve(run_id="run-creusot-interrupt")

        def interrupted(command, *, workspace, environment, timeout):
            self._creusot_ok_process(
                command, workspace=workspace, environment=environment, timeout=timeout
            )
            (workspace / "why3find.proofs").mkdir()
            raise KeyboardInterrupt

        with patch("verifier_run._run_process", side_effect=interrupted):
            with self.assertRaises(KeyboardInterrupt):
                verifier_run.execute_verifier_run(run)

        self.assertFalse((self.root / "crates/demo/verif/demo_rlib").exists())
        self.assertFalse((self.root / "crates/demo/why3find.proofs").exists())
        self.assertTrue(self._lock_is_free(run))
        # The aborted run keeps its .incomplete root as evidence; the crate
        # itself is usable again under a new run id.
        self.assertTrue((run.run_root / ".incomplete").is_file())
        again = self.fake_run(self.resolve(run_id="run-creusot-after-interrupt"))
        with patch("verifier_run._run_process", side_effect=self._creusot_ok_process):
            self.assertEqual(verifier_run.execute_verifier_run(again)["status"], "completed")

    def test_a_dangling_symlink_at_the_output_path_is_refused(self):
        run = self.resolve(run_id="run-creusot-symlink")
        link = self.root / "crates/demo/verif/demo_rlib"
        link.symlink_to(self.root / "does-not-exist")

        with patch("verifier_run._run_process", side_effect=self._creusot_ok_process):
            with self.assertRaises(verifier_run.VerifierRunError) as caught:
                verifier_run.execute_verifier_run(run)

        self.assertEqual(caught.exception.code, "creusot-output-exists")
        self.assertTrue(link.is_symlink())

    def test_a_real_flock_error_is_not_reported_as_contention(self):
        run = self.resolve(run_id="run-creusot-enolck")
        started = time.monotonic()
        with patch("verifier_run.fcntl.flock", side_effect=OSError(37, "No locks available")):
            with self.assertRaises(verifier_run.VerifierRunError) as caught:
                with verifier_run._creusot_crate_lock(run, wait=30):
                    pass
        self.assertEqual(caught.exception.code, "creusot-lock-unavailable")
        self.assertIn("No locks available", str(caught.exception))
        self.assertLess(time.monotonic() - started, 5)

    def test_an_oserror_inside_the_lock_is_not_reported_as_a_lock_error(self):
        run = self.resolve(run_id="run-creusot-body-error")
        with self.assertRaises(OSError) as caught:
            with verifier_run._creusot_crate_lock(run):
                raise OSError(28, "No space left on device")
        self.assertNotIsInstance(caught.exception, verifier_run.VerifierRunError)
        self.assertIn("No space left", str(caught.exception))

    def test_a_short_timeout_still_waits_at_least_the_default(self):
        run = self.fake_run(self.resolve(run_id="run-creusot-wait-floor"))
        seen = {}

        @contextlib.contextmanager
        def spy(spied_run, *, wait=None):
            seen["wait"] = wait
            yield

        with patch("verifier_run._creusot_crate_lock", spy), patch(
            "verifier_run._run_process", side_effect=self._creusot_ok_process
        ):
            verifier_run.execute_verifier_run(run, timeout=60)

        self.assertEqual(seen["wait"], verifier_run.CREUSOT_LOCK_WAIT_SECONDS)

    def test_an_unremovable_leftover_is_named_in_the_failed_record(self):
        run = self.resolve(run_id="run-creusot-stuck")

        with patch("verifier_run._run_process", side_effect=self._creusot_ok_process), patch(
            "verifier_run.shutil.move", side_effect=OSError("cross-device")
        ), patch("verifier_run.shutil.rmtree", side_effect=OSError("read-only")):
            record = verifier_run.execute_verifier_run(run)

        self.assertEqual(record["status"], "failed")
        self.assertIn("could not be removed", record["reason"])
        self.assertIn("demo_rlib", record["reason"])

    def test_a_non_directory_output_that_cannot_be_removed_is_not_called_removed(self):
        run = self.resolve(run_id="run-creusot-file-stuck")

        def writes_a_file(command, *, workspace, environment, timeout):
            self._creusot_ok_process(
                command, workspace=workspace, environment=environment, timeout=timeout
            )
            (workspace / "why3find.proofs").write_text("not a directory\n")
            return 0, "Proved\n", "", False

        real_remove = verifier_run._remove_path

        def stuck_remove(path):
            # The non-directory output cannot be removed (read-only crate).
            return False if path.name == "why3find.proofs" else real_remove(path)

        with patch("verifier_run._run_process", side_effect=writes_a_file), patch(
            "verifier_run._remove_path", side_effect=stuck_remove
        ):
            record = verifier_run.execute_verifier_run(run)

        self.assertEqual(record["status"], "failed")
        self.assertNotIn("was removed", record["reason"])
        self.assertIn("could not be removed", record["reason"])

    def test_an_uninspectable_leftover_counts_as_not_removed(self):
        target = self.root / "crates/demo/verif/demo_rlib"
        target.mkdir(parents=True)
        with patch("verifier_run.shutil.rmtree", side_effect=OSError("denied")):
            self.assertFalse(verifier_run._remove_path(target))
        with patch("verifier_run.os.lstat", side_effect=PermissionError("denied")), patch(
            "verifier_run.shutil.rmtree"
        ):
            self.assertFalse(verifier_run._remove_path(target))

    def test_an_interrupt_names_a_leftover_it_could_not_remove(self):
        run = self.resolve(run_id="run-creusot-interrupt-stuck")

        def interrupted(command, *, workspace, environment, timeout):
            self._creusot_ok_process(
                command, workspace=workspace, environment=environment, timeout=timeout
            )
            raise KeyboardInterrupt

        stderr = io.StringIO()
        with patch("verifier_run._run_process", side_effect=interrupted), patch(
            "verifier_run.shutil.rmtree", side_effect=OSError("read-only")
        ), patch("sys.stderr", stderr):
            with self.assertRaises(KeyboardInterrupt):
                verifier_run.execute_verifier_run(run)

        self.assertIn("will block the next run", stderr.getvalue())

    def test_the_lock_wait_follows_the_run_timeout(self):
        run = self.fake_run(self.resolve(run_id="run-creusot-wait-timeout"))
        seen = {}

        @contextlib.contextmanager
        def spy(spied_run, *, wait=None):
            seen["wait"] = wait
            yield

        with patch("verifier_run._creusot_crate_lock", spy), patch(
            "verifier_run._run_process", side_effect=self._creusot_ok_process
        ):
            verifier_run.execute_verifier_run(run, timeout=7200)

        self.assertEqual(seen["wait"], 7500)

    def test_a_non_directory_creusot_output_fails_the_run_and_is_removed(self):
        run = self.resolve(run_id="run-creusot-file-output")

        def writes_a_file(command, *, workspace, environment, timeout):
            self._creusot_ok_process(
                command, workspace=workspace, environment=environment, timeout=timeout
            )
            (workspace / "why3find.proofs").write_text("not a directory\n")
            return 0, "Proved\n", "", False

        with patch("verifier_run._run_process", side_effect=writes_a_file):
            record = verifier_run.execute_verifier_run(run)

        self.assertEqual(record["status"], "failed")
        self.assertIn("non-directory Creusot output", record["reason"])
        self.assertFalse((self.root / "crates/demo/why3find.proofs").exists())

    def test_the_lock_wait_is_bounded(self):
        first = self.resolve(run_id="run-creusot-wait-bound-a")
        second = self.resolve(run_id="run-creusot-wait-bound-b")

        with verifier_run._creusot_crate_lock(first):
            with self.assertRaises(verifier_run.VerifierRunError) as caught:
                with verifier_run._creusot_crate_lock(second, wait=0.3):
                    pass

        self.assertEqual(caught.exception.code, "creusot-lock-unavailable")

    def test_a_loose_existing_lock_directory_is_tightened(self):
        run = self.resolve(run_id="run-creusot-lock-mode")
        base = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, base, True)
        lock_dir = base / f"ligature-locks-{os.getuid()}"
        lock_dir.mkdir()
        lock_dir.chmod(0o777)

        with patch("verifier_run.tempfile.gettempdir", return_value=str(base)):
            with verifier_run._creusot_crate_lock(run):
                pass

        self.assertEqual(lock_dir.stat().st_mode & 0o777, 0o700)

    def test_an_unusable_lock_directory_is_a_refusal_not_a_traceback(self):
        run = self.resolve(run_id="run-creusot-lock-dir")
        with patch("verifier_run.os.open", side_effect=PermissionError("denied")):
            with self.assertRaises(verifier_run.VerifierRunError) as caught:
                verifier_run.execute_verifier_run(run)
        self.assertEqual(caught.exception.code, "creusot-lock-unavailable")

    def test_kani_runs_in_the_crate_dir_and_pins_its_cargo_config(self):
        (self.root / "ci/manifest/WP-DEMO.json").write_text(
            json.dumps(_manifest(harness="kani_demo", features=()))
        )
        config = self.root / "crates/demo/.cargo/config.toml"
        config.parent.mkdir(parents=True)
        config.write_text("[build]\n# crate config\n")
        run = self.fake_run(
            verifier_run.resolve_verifier_run(
                self.root, "WP-DEMO", "kani", run_id="run-kani-cwd"
            )
        )

        self.assertEqual(run.cwd, self.root / "crates/demo")
        self.assertNotIn("CARGO_BUILD_TARGET", run.environment)
        self.assertIn("crates/demo/.cargo/config.toml", run.input_hashes)

        captured = {}

        def fake_process(command, *, workspace, environment, timeout):
            captured["workspace"] = workspace
            return 0, "ok\n", "", False

        with patch("verifier_run._run_process", side_effect=fake_process):
            record = verifier_run.execute_verifier_run(run)
        self.assertEqual(record["status"], "completed")
        self.assertEqual(captured["workspace"], run.cwd)

        # The same file is a pinned input: changing it after resolve refuses.
        changed = self.fake_run(
            verifier_run.resolve_verifier_run(
                self.root, "WP-DEMO", "kani", run_id="run-kani-cwd-2"
            )
        )
        config.write_text("[build]\n# changed crate config\n")
        with self.assertRaises(verifier_run.VerifierRunError) as raised:
            verifier_run.execute_verifier_run(
                changed, runner=lambda *_args, **_kwargs: self.fail("must not execute")
            )
        self.assertEqual(raised.exception.code, "input-changed")
        self.assertIn("crates/demo/.cargo/config.toml", raised.exception.message)

    def test_kani_fetch_and_warm_start_in_the_crate_directory(self):
        (self.root / "ci/manifest/WP-DEMO.json").write_text(
            json.dumps(_manifest(harness="kani_demo", features=()))
        )
        run = self.fake_run(
            verifier_run.resolve_verifier_run(
                self.root, "WP-DEMO", "kani", run_id="run-kani-fetch"
            )
        )
        captured = []

        def fetch_runner(command, **kwargs):
            captured.append((command, kwargs))
            if "fetch" in command:
                cache = Path(kwargs["env"]["CARGO_HOME"])
                (cache / "registry" / "index").mkdir(parents=True, exist_ok=True)
                (cache / "registry" / "index" / "fetched.txt").write_text("fetched\n")
            return subprocess.CompletedProcess(command, 0, "fetched\n", "")

        verifier_run.fetch_cargo_cache(run, runner=fetch_runner)
        self.assertTrue(captured)
        for command, kwargs in captured:
            self.assertEqual(kwargs["cwd"], run.cwd)
            if "--manifest-path" in command:
                manifest = command[command.index("--manifest-path") + 1]
                self.assertTrue(Path(manifest).is_absolute(), manifest)
                self.assertEqual(Path(manifest), self.root / "crates/demo/Cargo.toml")

        warm = verifier_run._cache_warm_command(run, self.root / "warm-target")
        self.assertIsNotNone(warm)
        warm_command, warm_cwd = warm
        self.assertEqual(warm_cwd, run.cwd)
        manifest = warm_command[warm_command.index("--manifest-path") + 1]
        self.assertEqual(Path(manifest), self.root / "crates/demo/Cargo.toml")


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

    def test_nested_src_directories_are_pinned_not_excluded(self):
        source = self.root / "crates/demo/src/lib.rs"
        source.write_text(
            source.read_text() + "\nmod target;\nmod verif;\nmod vendor;\n"
        )
        for module in ("target", "verif", "vendor"):
            (self.root / f"crates/demo/src/{module}.rs").write_text("pub mod spec;\n")
        for relative in (
            "crates/demo/src/target/spec.rs",
            "crates/demo/src/verif/spec.rs",
            "crates/demo/src/vendor/spec.rs",
        ):
            path = self.root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("// nested source\n")
        for relative in (
            "crates/demo/target/root.rs",
            "crates/demo/verif/root.rs",
            "crates/demo/vendor/root.rs",
            "crates/demo/node_modules/root.rs",
            "crates/demo/.git/root.rs",
            "ci/results/verifier-runs/WP-DEMO/creusot/other/inside.rs",
        ):
            path = self.root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("// ignored tree\n")

        run = self.resolve(run_id="run-nested")

        for relative in (
            "crates/demo/src/target/spec.rs",
            "crates/demo/src/verif/spec.rs",
            "crates/demo/src/vendor/spec.rs",
        ):
            self.assertIn(relative, run.input_hashes)
        self.assertNotIn("crates/demo/target/root.rs", run.input_hashes)
        self.assertFalse(
            any(
                "verifier-runs" in path and path.endswith(".rs")
                for path in run.input_hashes
            ),
            sorted(run.input_hashes),
        )

        nested = self.root / "crates/demo/src/target/spec.rs"
        nested.write_text("// changed after resolve\n")
        with self.assertRaises(verifier_run.VerifierRunError) as raised:
            verifier_run.execute_verifier_run(
                run,
                runner=lambda *_args, **_kwargs: self.fail("must not execute"),
            )
        self.assertEqual(raised.exception.code, "input-changed")
        self.assertIn("crates/demo/src/target/spec.rs", raised.exception.message)

    def test_run_process_kills_the_group_and_bounds_cleanup_on_any_exception(self):
        for exception in (
            subprocess.TimeoutExpired("cargo", 1),
            KeyboardInterrupt(),
        ):
            with self.subTest(exception=type(exception).__name__):
                class FakeProcess:
                    pid = 12345

                    def __init__(self):
                        self.calls = []

                    def communicate(self, timeout=None):
                        self.calls.append(timeout)
                        if len(self.calls) == 1:
                            raise exception
                        return "partial out", "partial err"

                    def poll(self):
                        return 0

                    def kill(self):
                        pass

                process = FakeProcess()
                with patch(
                    "verifier_run.subprocess.Popen", return_value=process
                ), patch(
                    "verifier_run.os.getpgid", return_value=12345
                ), patch("verifier_run.os.killpg") as killpg:
                    if isinstance(exception, subprocess.TimeoutExpired):
                        result = verifier_run._run_process(
                            ["cargo"],
                            workspace=self.root,
                            environment={},
                            timeout=1,
                        )
                        self.assertTrue(result[3])
                        self.assertIsNone(result[0])
                    else:
                        with self.assertRaises(KeyboardInterrupt):
                            verifier_run._run_process(
                                ["cargo"],
                                workspace=self.root,
                                environment={},
                                timeout=1,
                            )
                self.assertTrue(killpg.called)
                self.assertEqual(process.calls, [1, 5])

    def test_verifier_tool_passthrough_records_names_not_values(self):
        z3 = self.root / "z3-stub"
        z3.write_text("#!/bin/sh\nexit 0\n")
        z3.chmod(0o755)
        passthrough_env = {
            "WHY3CONFIG": "/host/why3.conf",
            "Z3_EXE": str(z3),
            "LD_LIBRARY_PATH": "/host/lib",
            "RUSTFLAGS": "--cfg hostile",
        }
        captured = {}

        def runner(argv, **kwargs):
            captured.update(kwargs)
            return subprocess.CompletedProcess(argv, 0, "ok\n", "")

        with patch.dict(os.environ, passthrough_env, clear=False):
            run = self.fake_run(self.resolve(run_id="run-pass"))
            record = verifier_run.execute_verifier_run(run, runner=runner)

        self.assertEqual(
            run.passthrough_names, ("WHY3CONFIG", "Z3_EXE", "LD_LIBRARY_PATH")
        )
        self.assertEqual(
            record["environment_passthrough"],
            ["WHY3CONFIG", "Z3_EXE", "LD_LIBRARY_PATH"],
        )
        recorded = record["configuration"]["environment"]
        for name in ("WHY3CONFIG", "Z3_EXE", "LD_LIBRARY_PATH"):
            self.assertNotIn(name, recorded)
        self.assertNotIn("RUSTFLAGS", run.environment)
        blob = json.dumps(record)
        for value in ("/host/why3.conf", str(z3), "/host/lib", "hostile"):
            self.assertNotIn(value, blob)
        self.assertIn("Z3_EXE", record["environment_passthrough_hashes"])
        self.assertTrue(
            run.environment["XDG_CONFIG_HOME"].endswith("xdg/config")
        )
        self.assertTrue(run.environment["XDG_CACHE_HOME"].endswith("xdg/cache"))
        self.assertTrue(run.environment["XDG_DATA_HOME"].endswith("xdg/data"))

    def test_a_dropped_cargo_config_is_recorded_as_a_note_without_contents(self):
        source_cargo_home = self.root / "source-cargo-home"
        source_cargo_home.mkdir()
        (source_cargo_home / "config.toml").write_text(
            "[build]\n# host cargo configuration that must not be copied\n"
        )

        def runner(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 0, "ok\n", "")

        with patch.dict(
            os.environ, {"CARGO_HOME": str(source_cargo_home)}, clear=False
        ):
            run = self.fake_run(self.resolve(run_id="run-cargo-config"))
            record = verifier_run.execute_verifier_run(run, runner=runner)

        self.assertIsNotNone(run.cargo_config_note)
        self.assertIn(str(source_cargo_home / "config.toml"), run.cargo_config_note)
        self.assertEqual(
            record["configuration"]["cargo_config_note"], run.cargo_config_note
        )
        self.assertFalse((run.run_root / "cargo-home" / "config.toml").exists())
        self.assertNotIn(
            "host cargo configuration that must not be copied", json.dumps(record)
        )

    def test_a_missing_pinned_cache_refuses_without_running(self):
        run = self.fake_run(self.resolve(run_id="run-no-cache"))
        shutil.rmtree(self.root / "ci/cache")
        with self.assertRaises(verifier_run.VerifierRunError) as raised:
            verifier_run.execute_verifier_run(
                run, runner=lambda *_args, **_kwargs: self.fail("must not execute")
            )
        self.assertEqual(raised.exception.code, "cache-missing")
        self.assertIn("--fetch-cache", raised.exception.message)
        self.assertFalse(run.run_root.exists())

    def test_fetch_runs_in_the_resolved_cwd_with_an_absolute_manifest(self):
        shutil.rmtree(self.root / "ci/cache")
        run = self.fake_run(self.resolve(run_id="run-fetch-cwd"))
        captured = []

        def fetch_runner(command, **kwargs):
            captured.append((command, kwargs))
            if "fetch" in command:
                cache = Path(kwargs["env"]["CARGO_HOME"])
                (cache / "registry" / "index").mkdir(parents=True, exist_ok=True)
                (cache / "registry" / "index" / "fetched.txt").write_text("fetched\n")
            return subprocess.CompletedProcess(command, 0, "fetched\n", "")

        verifier_run.fetch_cargo_cache(run, runner=fetch_runner)
        fetch_command, fetch_kwargs = next(
            call for call in captured if "fetch" in call[0]
        )

        self.assertEqual(fetch_kwargs["cwd"], run.cwd)
        manifest = fetch_command[fetch_command.index("--manifest-path") + 1]
        self.assertTrue(Path(manifest).is_absolute())
        self.assertEqual(
            Path(manifest).resolve(),
            (run.workspace / run.cargo_manifest).resolve(),
        )

    def _add_wasm_only_dependency(self):
        """Add a lockfile package reachable only for a non-host target (#229)."""
        manifest = self.root / "crates/demo/Cargo.toml"
        manifest.write_text(
            manifest.read_text().rstrip()
            + "\n\n[target.'cfg(target_arch = \"wasm32\")'.dependencies]\n"
            + 'bumpalo = "3"\n'
        )
        (self.root / "crates/demo/Cargo.lock").write_text(
            "version = 4\n\n"
            "[[package]]\n"
            'name = "demo"\n'
            'version = "0.1.0"\n'
            "dependencies = [\n"
            ' "bumpalo",\n'
            "]\n\n"
            "[[package]]\n"
            'name = "bumpalo"\n'
            'version = "3.20.3"\n'
            'source = "registry+https://github.com/rust-lang/crates.io-index"\n'
            'checksum = "' + "0" * 64 + '"\n'
        )

    def test_fetch_without_target_covers_non_host_target_dependencies(self):
        # cargo-verus runs `cargo metadata` without --filter-platform, so an
        # offline Verus run resolves crates reachable only for other targets
        # (bumpalo through wasm-bindgen is the pilot case). The fetch must
        # therefore cover the whole locked graph, not one target triple.
        self._add_wasm_only_dependency()
        (self.root / "ci/manifest/WP-DEMO.json").write_text(
            json.dumps(_manifest(harness="verus"))
        )
        shutil.rmtree(self.root / "ci/cache")
        run = self.resolve("verus", run_id="run-fetch-all-targets")
        captured = []

        def fetch_runner(command, **kwargs):
            captured.append((command, kwargs))
            if "fetch" in command:
                cache = Path(kwargs["env"]["CARGO_HOME"])
                (cache / "registry" / "index").mkdir(parents=True, exist_ok=True)
                (cache / "registry" / "index" / "fetched.txt").write_text("fetched\n")
            return subprocess.CompletedProcess(command, 0, "fetched\n", "")

        cache = verifier_run.fetch_cargo_cache(run, runner=fetch_runner)
        fetch_command = next(
            command for command, _kwargs in captured if "fetch" in command
        )

        self.assertEqual(run.target, "x86_64-unknown-linux-gnu")
        self.assertIn('name = "bumpalo"', (self.root / "crates/demo/Cargo.lock").read_text())
        self.assertIn("--locked", fetch_command)
        self.assertNotIn("--target", fetch_command)
        self.assertEqual(cache["fetch_shape"], verifier_run.CACHE_FETCH_SHAPE)
        self.assertEqual(
            verifier_run._cache_fetch_shape(self.root / cache["path"]),
            verifier_run.CACHE_FETCH_SHAPE,
        )

    def test_a_cache_from_the_old_target_fetch_shape_is_reported_stale(self):
        run = self.fake_run(self.resolve(run_id="run-stale-cache"))
        cache_root = self.root / run.cache_path
        (cache_root / verifier_run.CACHE_METADATA_FILENAME).unlink()

        with self.assertRaises(verifier_run.VerifierRunError) as raised:
            verifier_run.execute_verifier_run(
                run, runner=lambda *_args, **_kwargs: self.fail("must not execute")
            )
        self.assertEqual(raised.exception.code, "cache-stale")
        self.assertIn("--fetch-cache", raised.exception.message)

        def fetch_runner(command, **kwargs):
            if "fetch" in command:
                cache = Path(kwargs["env"]["CARGO_HOME"])
                (cache / "registry" / "index").mkdir(parents=True, exist_ok=True)
                (cache / "registry" / "index" / "fetched.txt").write_text("fetched\n")
            return subprocess.CompletedProcess(command, 0, "fetched\n", "")

        refreshed = verifier_run.fetch_cargo_cache(run, runner=fetch_runner)
        self.assertEqual(refreshed["fetch_shape"], verifier_run.CACHE_FETCH_SHAPE)
        self.assertEqual(
            verifier_run._cache_fetch_shape(cache_root),
            verifier_run.CACHE_FETCH_SHAPE,
        )

    def test_check_reports_a_record_from_the_old_cache_fetch_shape(self):
        run = self.fake_run(self.resolve(run_id="run-old-shape-record"))
        verifier_run.execute_verifier_run(
            run, runner=lambda argv, **kwargs: subprocess.CompletedProcess(argv, 0, "", "")
        )
        record = json.loads(run.record_path.read_text())
        record["cache"].pop("fetch_shape")
        run.record_path.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n")

        errors = verifier_run.validate_verifier_run(self.root, run.record_path)
        self.assertTrue(
            any(
                "all-target fetch shape" in error and "--fetch-cache" in error
                for error in errors
            ),
            errors,
        )

        # A record that claims the current shape still cannot approve a cache
        # directory fetched by the old command.
        record["cache"]["fetch_shape"] = verifier_run.CACHE_FETCH_SHAPE
        run.record_path.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n")
        (self.root / run.cache_path / verifier_run.CACHE_METADATA_FILENAME).unlink()

        errors = verifier_run.validate_verifier_run(self.root, run.record_path)
        self.assertTrue(
            any(
                "all-target fetch shape" in error and "--fetch-cache" in error
                for error in errors
            ),
            errors,
        )

    def test_fetch_cache_does_not_require_the_staged_why3find_copy(self):
        (self.root / "crates/demo/why3find.json").unlink()
        shutil.rmtree(self.root / "ci/cache")
        run = self.resolve(run_id="run-fetch-no-why3find")
        captured = []

        def fetch_runner(command, **kwargs):
            captured.append((command, kwargs))
            if "fetch" in command:
                cache = Path(kwargs["env"]["CARGO_HOME"])
                (cache / "registry" / "index").mkdir(parents=True, exist_ok=True)
                (cache / "registry" / "index" / "fetched.txt").write_text("fetched\n")
            return subprocess.CompletedProcess(command, 0, "fetched\n", "")

        cache = verifier_run.fetch_cargo_cache(run, runner=fetch_runner)

        self.assertTrue(cache["file_count"] > 0)
        self.assertTrue(any("--dry-run-why3find" in call[0] for call in captured))

    def test_dry_run_reports_a_missing_why3find_stage_as_a_warning(self):
        (self.root / "crates/demo/why3find.json").unlink()
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = verifier_run.main([
                "--workspace", str(self.root),
                "--work-package", "WP-DEMO",
                "--verifier", "creusot",
                "--run-id", "run-dry-no-why3find",
                "--dry-run",
            ])

        self.assertEqual(code, 0)
        payload = json.loads(buffer.getvalue())
        self.assertEqual(
            [warning["code"] for warning in payload["warnings"]],
            ["why3find-config-missing"],
        )
        self.assertIn("crates/demo/why3find.json", payload["warnings"][0]["message"])
        self.assertFalse((self.root / "ci/results/verifier-runs").exists())

    def _dry_run(self, run_id):
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = verifier_run.main([
                "--workspace", str(self.root),
                "--work-package", "WP-DEMO",
                "--verifier", "creusot",
                "--run-id", run_id,
                "--dry-run",
            ])
        return code, json.loads(buffer.getvalue())

    def test_dry_run_reports_a_stale_cache_as_pending(self):
        run = self.resolve(run_id="run-dry-stale-cache")
        cache_root = self.root / run.cache_path
        metadata = cache_root / verifier_run.CACHE_METADATA_FILENAME

        def drop_marker():
            metadata.unlink()

        def write_old_shape():
            metadata.write_text(
                json.dumps(
                    {
                        "schema": "ligature-cargo-cache/1",
                        "fetch_shape": verifier_run.CACHE_FETCH_SHAPE - 1,
                    },
                    indent=2,
                    sort_keys=True,
                )
                + "\n"
            )

        for label, mutate in (
            ("no marker", drop_marker),
            ("old marker value", write_old_shape),
        ):
            with self.subTest(label):
                mutate()
                code, payload = self._dry_run(f"run-dry-stale-{label.split()[0]}")

                self.assertEqual(code, 0)
                pending = [
                    warning
                    for warning in payload["warnings"]
                    if warning["code"] == "cache-stale"
                ]
                self.assertEqual(len(pending), 1)
                self.assertIn("--fetch-cache", pending[0]["message"])
                self.assertIn("--work-package WP-DEMO", pending[0]["message"])
                self.assertIn("--verifier creusot", pending[0]["message"])
                # --dry-run still creates nothing, even though the real run
                # would refuse this cache with cache-stale.
                self.assertFalse((self.root / "ci/results/verifier-runs").exists())

    def test_dry_run_has_no_cache_warning_for_a_current_shape_cache(self):
        code, payload = self._dry_run("run-dry-current-cache")

        self.assertEqual(code, 0)
        self.assertFalse(
            [
                warning
                for warning in payload["warnings"]
                if warning["code"] == "cache-stale"
            ]
        )
        self.assertFalse((self.root / "ci/results/verifier-runs").exists())

    def test_dry_run_reports_a_missing_cache_as_pending_without_refusing(self):
        shutil.rmtree(self.root / "ci/cache")
        code, payload = self._dry_run("run-dry-missing-cache")

        self.assertEqual(code, 0)
        pending = [
            warning
            for warning in payload["warnings"]
            if warning["code"] == "cache-missing"
        ]
        self.assertEqual(len(pending), 1)
        self.assertIn("--fetch-cache", pending[0]["message"])
        self.assertIn("--work-package WP-DEMO", pending[0]["message"])
        self.assertFalse((self.root / "ci/results/verifier-runs").exists())

    def test_a_fetched_cache_is_copied_and_the_run_is_offline(self):
        shutil.rmtree(self.root / "ci/cache")
        run = self.fake_run(self.resolve(run_id="run-fetch"))
        captured = []

        def fetch_runner(command, **kwargs):
            captured.append((command, kwargs))
            if "fetch" in command:
                cache = Path(kwargs["env"]["CARGO_HOME"])
                (cache / "registry" / "index").mkdir(parents=True, exist_ok=True)
                (cache / "registry" / "index" / "fetched.txt").write_text("fetched\\n")
            return subprocess.CompletedProcess(command, 0, "fetched\\n", "")

        fetched = verifier_run.fetch_cargo_cache(run, runner=fetch_runner)
        fetch_call = next(call for call in captured if "fetch" in call[0])
        self.assertEqual(fetch_call[1]["env"]["RUSTFLAGS"], "--cfg creusot")
        # Cargo reads the crate's `.cargo/config.toml` patch from its cwd, so
        # the manifest path must be absolute (the recorded path is
        # workspace-relative).
        self.assertEqual(fetch_call[1]["cwd"], run.cwd)
        manifest_argument = fetch_call[0][fetch_call[0].index("--manifest-path") + 1]
        self.assertTrue(Path(manifest_argument).is_absolute())
        self.assertEqual(
            Path(manifest_argument).resolve(), (run.workspace / run.cargo_manifest).resolve()
        )
        self.assertTrue(
            any("creusot" in command and "--dry-run-why3find" in command for command, _ in captured)
        )
        self.assertEqual(fetched["key"], run.cache_key)
        self.assertGreater(fetched["file_count"], 0)

        run = self.fake_run(self.resolve(run_id="run-fetch"))
        executed = {}

        def run_runner(command, **kwargs):
            executed["command"] = command
            executed["env"] = kwargs["env"]
            return subprocess.CompletedProcess(command, 0, "verified\\n", "")

        record = verifier_run.execute_verifier_run(run, runner=run_runner)
        self.assertEqual(record["status"], "completed")
        self.assertIn("--offline", executed["command"])
        self.assertEqual(executed["env"]["CARGO_NET_OFFLINE"], "true")
        self.assertEqual(record["cache"]["key"], run.cache_key)
        self.assertEqual(record["cache"]["listing_sha256"], run.cache_listing_sha256)
        self.assertTrue(
            (run.run_root / "cargo-home/registry/index/fetched.txt").is_file()
        )

    def test_a_cache_mutated_after_the_run_fails_check(self):
        run = self.fake_run(self.resolve(run_id="run-cache-check"))
        verifier_run.execute_verifier_run(
            run, runner=lambda argv, **kwargs: subprocess.CompletedProcess(argv, 0, "", "")
        )
        cache_root = self.root / run.cache_path
        (cache_root / "registry" / "index" / "added.txt").write_text("changed\\n")

        errors = verifier_run.validate_verifier_run(self.root, run.record_path)

        self.assertTrue(
            any("changed after the run" in error for error in errors), errors
        )

    def test_a_run_never_writes_to_the_shared_cache(self):
        cache = self.root / "ci/cache/cargo-home" / verifier_run._cache_key(
            verifier_run._sha256_file(self.root / "crates/demo/Cargo.lock")
        )
        before = verifier_run._cache_entries(cache)
        run = self.fake_run(self.resolve(run_id="run-cache-readonly"))
        verifier_run.execute_verifier_run(
            run, runner=lambda argv, **kwargs: subprocess.CompletedProcess(argv, 0, "", "")
        )

        self.assertEqual(verifier_run._cache_entries(cache), before)

    def test_ancestor_cargo_configs_are_hashed_and_changes_are_detected(self):
        ancestor_config = self.root / "ancestor-cargo-config.toml"
        ancestor_config.write_text("[build]\n# ancestor config\n")
        with patch(
            "verifier_run._ancestor_cargo_configs",
            return_value=[ancestor_config.resolve()],
        ):
            run = self.fake_run(self.resolve(run_id="run-ancestor-config"))
            self.assertIn("ancestor-cargo-config.toml", run.input_hashes)

            ancestor_config.write_text("[build]\n# changed ancestor config\n")
            with self.assertRaises(verifier_run.VerifierRunError) as raised:
                verifier_run.execute_verifier_run(
                    run, runner=lambda *_args, **_kwargs: self.fail("must not execute")
                )
        self.assertEqual(raised.exception.code, "input-changed")

    def test_an_interrupted_run_leaves_incomplete_without_run_json(self):
        run = self.fake_run(self.resolve(run_id="run-interrupt"))

        def runner(*_args, **_kwargs):
            raise KeyboardInterrupt()

        with self.assertRaises(KeyboardInterrupt):
            verifier_run.execute_verifier_run(run, runner=runner)
        self.assertTrue((run.run_root / ".incomplete").is_file())
        self.assertFalse(run.record_path.exists())

    def test_execute_scrubs_ambient_cargo_and_rust_environment(self):
        captured = {}

        def runner(argv, **kwargs):
            captured.update(kwargs)
            return subprocess.CompletedProcess(argv, 0, "ok\n", "")

        with patch.dict(
            os.environ,
            {
                "RUSTFLAGS": "--cfg hostile",
                "CARGO_BUILD_TARGET": "wasm32-unknown-unknown",
            },
            clear=False,
        ):
            run = self.fake_run(self.resolve(run_id="run-env"))
            record = verifier_run.execute_verifier_run(run, runner=runner)

        environment = captured["env"]
        self.assertNotIn("RUSTFLAGS", environment)
        self.assertNotIn("CARGO_BUILD_TARGET", environment)
        self.assertTrue(environment["CARGO_HOME"].endswith("cargo-home"))
        self.assertEqual(environment["CARGO_TARGET_DIR"], str(run.build_dir))
        self.assertTrue("HOME" in environment or "RUSTUP_HOME" in environment)
        self.assertEqual(
            record["configuration"]["environment"],
            {
                name: value
                for name, value in environment.items()
                if name not in run.passthrough_names
            },
        )

    def test_a_lockfile_changed_between_resolve_and_execute_is_refused(self):
        run = self.fake_run(self.resolve(run_id="run-lock"))
        lockfile = self.root / "crates/demo/Cargo.lock"
        lockfile.write_text(lockfile.read_text() + "# changed after resolve\n")

        def runner(*_args, **_kwargs):
            self.fail("the verifier must not run after a pinned input changed")

        with self.assertRaises(verifier_run.VerifierRunError) as raised:
            verifier_run.execute_verifier_run(run, runner=runner)
        self.assertEqual(raised.exception.code, "input-changed")
        self.assertFalse(run.run_root.exists())

    def test_timeout_keeps_byte_output_tails_and_uses_a_new_session(self):
        run = self.fake_run(self.resolve(run_id="run-timeout"))
        captured = {}

        def runner(argv, **kwargs):
            captured.update(kwargs)
            raise subprocess.TimeoutExpired(
                argv,
                1,
                output=b"partial stdout bytes",
                stderr=b"partial stderr bytes",
            )

        record = verifier_run.execute_verifier_run(run, runner=runner, timeout=1)

        self.assertTrue(captured["start_new_session"])
        self.assertTrue(record["process"]["timed_out"])
        self.assertIsNone(record["process"]["exit_code"])
        self.assertIn("partial stdout bytes", record["process"]["stdout_tail"])
        self.assertIn("partial stderr bytes", record["process"]["stderr_tail"])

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

    def test_check_accepts_the_kani_invocation_shape_it_publishes(self):
        (self.root / "ci/manifest/WP-DEMO.json").write_text(
            json.dumps(_manifest(harness="kani_demo", features=()))
        )
        run = self.fake_run(
            verifier_run.resolve_verifier_run(
                self.root, "WP-DEMO", "kani", run_id="run-kani-check"
            )
        )
        record = verifier_run.execute_verifier_run(run)

        self.assertEqual(record["status"], "completed")
        self.assertNotIn("--target", run.command)
        self.assertNotIn("--locked", run.command)
        self.assertEqual(
            verifier_run.validate_verifier_run(self.root, run.record_path), []
        )

    def test_check_accepts_the_verus_invocation_shape_it_publishes(self):
        (self.root / "ci/manifest/WP-DEMO.json").write_text(
            json.dumps(_manifest(harness="verus", features=()))
        )
        run = self.fake_run(
            verifier_run.resolve_verifier_run(
                self.root, "WP-DEMO", "verus", run_id="run-verus-check"
            )
        )
        record = verifier_run.execute_verifier_run(run)

        self.assertEqual(record["status"], "completed")
        self.assertEqual(
            verifier_run.validate_verifier_run(self.root, run.record_path), []
        )

    def test_check_survives_the_documented_removal_of_the_staged_why3find_copy(self):
        run = self.fake_run(self.resolve(run_id="run-why3find-check"))
        record = verifier_run.execute_verifier_run(run)

        self.assertIn("crates/demo/verif/why3find.json", record["input_hashes"])
        self.assertNotIn("crates/demo/why3find.json", record["input_hashes"])
        self.assertEqual(
            record["configuration"]["why3find"]["source"],
            "crates/demo/verif/why3find.json",
        )

        # The pilot's documented procedure removes the crate-root copy after
        # the proof; the pinned stable source still makes the record fresh.
        (self.root / "crates/demo/why3find.json").unlink()
        self.assertEqual(
            verifier_run.validate_verifier_run(self.root, run.record_path), []
        )

        (self.root / "crates/demo/verif/why3find.json").write_text(
            '{"changed": true}\n'
        )
        errors = verifier_run.validate_verifier_run(self.root, run.record_path)
        self.assertTrue(
            any("verif/why3find.json" in error and "changed" in error
                for error in errors),
            errors,
        )

    def test_check_derives_build_dir_and_config_file_from_the_run_root(self):
        run = self.fake_run(self.resolve(run_id="run-derived-locations"))
        verifier_run.execute_verifier_run(run)
        record = json.loads(run.record_path.read_text())
        configuration = record["configuration"]
        command = configuration["command"]
        other_target = str(run.run_root / "other-target")
        other_config = run.run_root / "config" / "other.toml"
        command[command.index("--target-dir") + 1] = other_target
        command[command.index("--config") + 1] = str(other_config)
        configuration["environment"]["CARGO_TARGET_DIR"] = other_target
        configuration["config_file"] = verifier_run._display_path(
            self.root, other_config
        )
        run.record_path.write_text(json.dumps(record))

        errors = verifier_run.validate_verifier_run(self.root, run.record_path)

        self.assertTrue(
            any("CARGO_TARGET_DIR is not the run root's target directory" in error
                for error in errors),
            errors,
        )
        self.assertTrue(
            any("config_file is not the run root's cargo-config.toml" in error
                for error in errors),
            errors,
        )
        self.assertTrue(any("does not pin" in error for error in errors), errors)

    def test_check_refuses_a_swapped_executable(self):
        run = self.fake_run(self.resolve(run_id="run-swapped-executable"))
        record = verifier_run.execute_verifier_run(run)
        self.assertEqual(
            record["configuration"]["command"][0],
            record["configuration"]["cargo"],
        )

        record["configuration"]["command"][0] = "/some/other/cargo"
        run.record_path.write_text(json.dumps(record))
        errors = verifier_run.validate_verifier_run(self.root, run.record_path)

        self.assertTrue(
            any("executable is not configuration.cargo" in error
                for error in errors),
            errors,
        )
        self.assertTrue(
            any("does not pin the creusot command builder's flags exactly" in error
                for error in errors),
            errors,
        )

    def test_check_refuses_a_record_that_did_not_run_in_the_crate_dir(self):
        run = self.fake_run(self.resolve(run_id="run-cwd-check"))
        verifier_run.execute_verifier_run(run)
        record = json.loads(run.record_path.read_text())
        record["configuration"]["cwd"] = verifier_run._display_path(
            self.root, self.root
        )
        run.record_path.write_text(json.dumps(record))

        errors = verifier_run.validate_verifier_run(self.root, run.record_path)

        self.assertTrue(
            any("cwd is not the recorded crate_dir" in error for error in errors),
            errors,
        )

    def test_check_canonicalises_a_symlinked_crate_manifest(self):
        host = self.host_target
        (self.root / "ci/manifest/WP-DEMO.json").write_text(
            json.dumps(_manifest(harness="kani_demo", features=(), target=host))
        )
        real = self.root / "crates/demo-real"
        (self.root / "crates/demo").rename(real)
        os.symlink("demo-real", self.root / "crates/demo")
        run = self.fake_run(
            verifier_run.resolve_verifier_run(
                self.root, "WP-DEMO", "kani", run_id="run-symlinked-crate"
            )
        )

        self.assertEqual(run.cargo_manifest, "crates/demo-real/Cargo.toml")
        manifest_arg = run.command[run.command.index("--manifest-path") + 1]
        self.assertEqual(Path(manifest_arg), real / "Cargo.toml")
        record = verifier_run.execute_verifier_run(run)
        self.assertEqual(record["status"], "completed")
        self.assertEqual(
            verifier_run.validate_verifier_run(self.root, run.record_path), []
        )

    def test_check_reports_a_record_that_predates_the_command_shape(self):
        run = self.fake_run(self.resolve(run_id="run-old-shape"))
        verifier_run.execute_verifier_run(run)
        record = json.loads(run.record_path.read_text())
        del record["configuration"]["command_shape"]
        run.record_path.write_text(json.dumps(record))

        errors = verifier_run.validate_verifier_run(self.root, run.record_path)

        self.assertEqual(len(errors), 1, errors)
        self.assertIn("predates the current verifier command shape", errors[0])
        self.assertIn("re-run", errors[0])

    def test_check_reports_a_1_6_1_record_with_the_literal_default_feature(self):
        run = self.fake_run(self.resolve(run_id="run-old-feature-shape"))
        verifier_run.execute_verifier_run(run)
        record = json.loads(run.record_path.read_text())
        command = record["configuration"]["command"]
        # Reproduce the 1.6.1 builder, which always emitted both flags.
        index = command.index("--offline") + 1
        command[index:index] = ["--no-default-features", "--features", "default"]
        run.record_path.write_text(json.dumps(record))

        errors = verifier_run.validate_verifier_run(self.root, run.record_path)

        self.assertEqual(len(errors), 1, errors)
        self.assertIn("forwards the literal feature `default`", errors[0])
        self.assertIn("re-run", errors[0])

    def test_check_still_refuses_a_creusot_record_without_its_pinned_flags(self):
        run = self.fake_run(self.resolve(run_id="run-creusot-check"))
        verifier_run.execute_verifier_run(run)
        record = json.loads(run.record_path.read_text())
        command = record["configuration"]["command"]
        command.remove("--locked")
        run.record_path.write_text(json.dumps(record))

        errors = verifier_run.validate_verifier_run(self.root, run.record_path)

        self.assertTrue(any("does not pin" in error for error in errors), errors)
        self.assertTrue(any("--locked" in error for error in errors), errors)

    def test_check_refuses_a_kani_record_with_dropped_or_revalued_flags(self):
        (self.root / "ci/manifest/WP-DEMO.json").write_text(
            json.dumps(_manifest(harness="kani_demo", features=()))
        )
        run = self.fake_run(
            verifier_run.resolve_verifier_run(
                self.root, "WP-DEMO", "kani", run_id="run-kani-check-flags"
            )
        )
        verifier_run.execute_verifier_run(run)

        def record_with(mutate):
            record = json.loads(run.record_path.read_text())
            mutate(record["configuration"]["command"])
            run.record_path.write_text(json.dumps(record))
            return verifier_run.validate_verifier_run(self.root, run.record_path)

        def change_output_mode(command):
            command[command.index("--output-format") + 1] = "terse"

        def drop_unstable(command):
            index = command.index("-Z")
            del command[index:index + 2]

        def drop_output_into_files(command):
            command.remove("--output-into-files")

        def append_override(command):
            command.extend(["--output-format", "old"])

        for label, mutate in (
            ("changed --output-format value", change_output_mode),
            ("dropped -Z unstable-options", drop_unstable),
            ("dropped --output-into-files", drop_output_into_files),
            ("appended an unrecorded flag", append_override),
        ):
            with self.subTest(label=label):
                errors = record_with(mutate)
                self.assertTrue(
                    any("does not pin the kani command builder's flags exactly" in error
                        for error in errors),
                    errors,
                )

    def test_kani_refuses_a_provenance_target_that_differs_from_the_host(self):
        host = self.host_target
        other = (
            "aarch64-unknown-linux-gnu"
            if host != "aarch64-unknown-linux-gnu"
            else "x86_64-unknown-linux-gnu"
        )
        (self.root / "ci/manifest/WP-DEMO.json").write_text(
            json.dumps(_manifest(harness="kani_demo", features=(), target=other))
        )

        with self.assertRaises(verifier_run.VerifierRunError) as raised:
            verifier_run.resolve_verifier_run(
                self.root, "WP-DEMO", "kani", run_id="run-kani-other-target"
            )

        self.assertEqual(raised.exception.code, "target-unsupported")
        self.assertIn("CARGO_BUILD_TARGET", raised.exception.message)
        self.assertIn(host, raised.exception.message)
        self.assertIn(other, raised.exception.message)
        self.assertFalse((self.root / "ci/results/verifier-runs").exists())

    def test_kani_accepts_the_host_target_without_an_environment_pin(self):
        host = self.host_target
        (self.root / "ci/manifest/WP-DEMO.json").write_text(
            json.dumps(_manifest(harness="kani_demo", features=(), target=host))
        )
        run = self.fake_run(
            verifier_run.resolve_verifier_run(
                self.root, "WP-DEMO", "kani", run_id="run-kani-host-target"
            )
        )

        self.assertEqual(run.target, host)
        self.assertNotIn("CARGO_BUILD_TARGET", run.environment)
        record = verifier_run.execute_verifier_run(run)
        self.assertEqual(record["status"], "completed")
        self.assertEqual(
            verifier_run.validate_verifier_run(self.root, run.record_path), []
        )

    def test_check_refuses_a_creusot_record_without_offline_or_explicit_feature_flags(self):
        (self.root / "ci/manifest/WP-DEMO.json").write_text(
            json.dumps(_manifest(harness="creusot", features=("extra",)))
        )
        run = self.fake_run(self.resolve(run_id="run-creusot-check-flags"))
        verifier_run.execute_verifier_run(run)

        for flag in ("--offline", "--no-default-features", "--features"):
            with self.subTest(flag=flag):
                record = json.loads(run.record_path.read_text())
                command = record["configuration"]["command"]
                index = command.index(flag)
                del command[index:index + (2 if flag == "--features" else 1)]
                run.record_path.write_text(json.dumps(record))
                errors = verifier_run.validate_verifier_run(self.root, run.record_path)
                self.assertTrue(
                    any("does not pin the creusot command builder's flags exactly" in error
                        for error in errors),
                    errors,
                )

    def test_check_refuses_a_changed_pinned_target_value(self):
        run = self.fake_run(self.resolve(run_id="run-creusot-target"))
        verifier_run.execute_verifier_run(run)
        record = json.loads(run.record_path.read_text())
        command = record["configuration"]["command"]
        command[command.index("--target") + 1] = "aarch64-unknown-linux-gnu"
        run.record_path.write_text(json.dumps(record))

        errors = verifier_run.validate_verifier_run(self.root, run.record_path)

        self.assertTrue(
            any("does not pin the creusot command builder's flags exactly" in error
                for error in errors),
            errors,
        )

    def test_check_refuses_a_changed_verus_build_target(self):
        (self.root / "ci/manifest/WP-DEMO.json").write_text(
            json.dumps(_manifest(harness="verus", features=()))
        )
        run = self.fake_run(
            verifier_run.resolve_verifier_run(
                self.root, "WP-DEMO", "verus", run_id="run-verus-target"
            )
        )
        verifier_run.execute_verifier_run(run)
        record = json.loads(run.record_path.read_text())
        command = record["configuration"]["command"]
        index = next(
            index for index, token in enumerate(command)
            if token.startswith("build.target=")
        )
        command[index] = 'build.target="aarch64-unknown-linux-gnu"'
        run.record_path.write_text(json.dumps(record))

        errors = verifier_run.validate_verifier_run(self.root, run.record_path)

        self.assertTrue(
            any("does not pin the verus command builder's flags exactly" in error
                for error in errors),
            errors,
        )

    def test_check_replays_the_recorded_extra_arguments_exactly(self):
        (self.root / "ci/manifest/WP-DEMO.json").write_text(
            json.dumps(_manifest(harness="kani_demo", features=()))
        )
        extra = ("--harness", "proofs::kani_get_str_bounded")
        run = self.fake_run(
            verifier_run.resolve_verifier_run(
                self.root,
                "WP-DEMO",
                "kani",
                run_id="run-kani-extra",
                extra_args=extra,
            )
        )
        record = verifier_run.execute_verifier_run(run)

        self.assertEqual(record["configuration"]["extra_args"], list(extra))
        self.assertEqual(run.command[-2:], extra)
        self.assertEqual(
            verifier_run.validate_verifier_run(self.root, run.record_path), []
        )

        tampered = json.loads(run.record_path.read_text())
        tampered["configuration"]["extra_args"] = ["--harness", "proofs::other"]
        run.record_path.write_text(json.dumps(tampered))
        errors = verifier_run.validate_verifier_run(self.root, run.record_path)
        self.assertTrue(
            any("does not pin the kani command builder's flags exactly" in error
                for error in errors),
            errors,
        )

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


class VerusMachineReadableResultTest(VerifierRunFixture):
    """A Verus run publishes the --output-json crate document (#222)."""

    def prepare_verus(self):
        (self.root / "ci/manifest/WP-DEMO.json").write_text(
            json.dumps(_manifest(harness="verus", features=()))
        )

    def execute_verus(self, run_id, *, stdout=None):
        self.prepare_verus()
        run = self.fake_run(
            verifier_run.resolve_verifier_run(
                self.root, "WP-DEMO", "verus", run_id=run_id
            )
        )
        if stdout is None:
            return run, verifier_run.execute_verifier_run(run)
        with patch(
            "verifier_run._run_process", return_value=(0, stdout, "", False)
        ):
            return run, verifier_run.execute_verifier_run(run)

    def test_the_run_captures_the_crate_document_as_a_hashed_output(self):
        run, record = self.execute_verus("run-verus-result")

        self.assertEqual(record["status"], "completed")
        outputs = {output["path"]: output["sha256"] for output in record["outputs"]}
        self.assertIn("proof/verus.json", outputs)
        self.assertEqual(
            outputs["proof/verus.json"],
            verifier_run._sha256_file(run.proof_dir / "verus.json"),
        )
        document = json.loads((run.proof_dir / "verus.json").read_text())
        # The fake emits the toolchain document first and the crate document
        # last; only the crate document is retained.
        self.assertEqual(document["verus"]["version"], "test-crate")
        self.assertEqual(document["func-details"], {"demo::run": {}})
        self.assertEqual(
            verifier_run.validate_verifier_run(self.root, run.record_path), []
        )

    def test_two_concatenated_documents_keep_the_last_crate_document(self):
        run, record = self.execute_verus(
            "run-verus-two-documents", stdout=_verus_json_stream("real-crate")
        )

        self.assertEqual(record["status"], "completed")
        document = json.loads((run.proof_dir / "verus.json").read_text())
        self.assertEqual(document["verus"]["version"], "real-crate")
        self.assertEqual(
            verifier_run.validate_verifier_run(self.root, run.record_path), []
        )

    def test_a_completed_run_without_a_json_document_fails(self):
        run, record = self.execute_verus(
            "run-verus-no-json",
            stdout="verification results:: 3 verified, 0 errors\n",
        )

        self.assertEqual(record["status"], "failed")
        self.assertIn("--output-json", record["reason"])
        self.assertIn("proof/verus.json", record["reason"])
        # A failed run is explained by its reason; --check must not pile a
        # misleading missing-output error on top (review of #222).
        errors = verifier_run.validate_verifier_run(self.root, run.record_path)
        self.assertFalse(
            any("no hashed proof/verus.json output" in error for error in errors),
            errors,
        )

    def test_check_rejects_a_verus_record_without_the_hashed_output(self):
        run, record = self.execute_verus(
            "run-verus-output-removed", stdout=_verus_json_stream()
        )
        record["outputs"] = [
            output
            for output in record["outputs"]
            if output["path"] != "proof/verus.json"
        ]
        run.record_path.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n")

        errors = verifier_run.validate_verifier_run(self.root, run.record_path)

        self.assertTrue(
            any("no hashed proof/verus.json output" in error for error in errors),
            errors,
        )

    def test_check_rejects_a_dropped_offline_locked_selector_or_feature_flag(self):
        run, record = self.execute_verus(
            "run-verus-strict-flags", stdout=_verus_json_stream()
        )
        for flag in ("--offline", "--locked", "--lib", "--no-default-features"):
            with self.subTest(flag=flag):
                tampered = copy.deepcopy(record)
                command = tampered["configuration"]["command"]
                command.remove(flag)
                run.record_path.write_text(
                    json.dumps(tampered, indent=2, sort_keys=True) + "\n"
                )
                errors = verifier_run.validate_verifier_run(
                    self.root, run.record_path
                )
                self.assertTrue(
                    any(
                        "does not pin the verus command builder's flags exactly"
                        in error
                        for error in errors
                    ),
                    errors,
                )

    def test_a_caller_supplied_output_json_is_reserved(self):
        self.prepare_verus()
        with self.assertRaises(verifier_run.VerifierRunError) as raised:
            verifier_run.resolve_verifier_run(
                self.root,
                "WP-DEMO",
                "verus",
                run_id="run-verus-reserved",
                extra_args=("--output-json",),
            )
        self.assertEqual(raised.exception.code, "output-json-reserved")


class NoVerificationEvidenceTest(VerifierRunFixture):
    """A verifier run that checked nothing must not be completed evidence (#243)."""

    WARNING = (
        "WARNING: You asked for verification, but cargo did not find any crates "
        "that opted into verification.\n"
        "         If this is unexpected, try adding this entry to your Cargo.toml file:\n"
        "            [package.metadata.verus]\n"
        "            verify = true\n"
    )

    def prepare_verus(self):
        (self.root / "ci/manifest/WP-DEMO.json").write_text(
            json.dumps(_manifest(harness="verus", features=()))
        )

    def execute_verus(self, run_id, *, stdout="", stderr=""):
        self.prepare_verus()
        run = self.fake_run(
            verifier_run.resolve_verifier_run(
                self.root, "WP-DEMO", "verus", run_id=run_id
            )
        )
        with patch(
            "verifier_run._run_process", return_value=(0, stdout, stderr, False)
        ):
            record = verifier_run.execute_verifier_run(run)
        return run, record

    def test_the_opt_in_warning_on_stderr_fails_the_run(self):
        run, record = self.execute_verus(
            "run-no-verification", stderr=self.WARNING + "    Finished dev profile\n"
        )

        self.assertEqual(record["status"], "failed")
        self.assertEqual(
            record["process"]["verification_evidence"], {"no_crates_opted_in": True}
        )
        self.assertIn("[package.metadata.verus]", record["reason"])
        self.assertIn("verify = true", record["reason"])
        # The record is still published as evidence of what happened.
        self.assertTrue(run.record_path.is_file())
        findings = verifier_run.validate_verifier_run(self.root, run.record_path)
        self.assertTrue(
            any(
                "did not find any crates that opted into verification" in finding
                for finding in findings
            ),
            findings,
        )

    def test_the_opt_in_warning_on_stdout_fails_the_run(self):
        _run, record = self.execute_verus(
            "run-no-verification-stdout", stdout=self.WARNING
        )

        self.assertEqual(record["status"], "failed")
        self.assertTrue(record["process"]["verification_evidence"]["no_crates_opted_in"])
        self.assertIn("[package.metadata.verus]", record["reason"])

    def test_the_warning_outside_the_tail_is_still_detected(self):
        # The 4000-character tails are what run.json stores; the decision must
        # use the full captured output, so a warning followed by more than
        # 4000 characters of output still fails the run.
        _run, record = self.execute_verus(
            "run-no-verification-long",
            stderr=self.WARNING + "padding line\n" * 600,
        )

        self.assertEqual(record["status"], "failed")
        self.assertNotIn(
            "did not find any crates that opted into verification",
            record["process"]["stderr_tail"],
        )
        self.assertTrue(record["process"]["verification_evidence"]["no_crates_opted_in"])

    def test_a_clean_verus_run_still_completes(self):
        run, record = self.execute_verus(
            "run-clean-verus",
            stdout=_verus_json_stream(),
        )

        self.assertEqual(record["status"], "completed")
        self.assertEqual(
            record["process"]["verification_evidence"], {"no_crates_opted_in": False}
        )
        self.assertEqual(
            verifier_run.validate_verifier_run(self.root, run.record_path), []
        )

    def test_check_rejects_a_legacy_completed_record_containing_the_warning(self):
        # A 1.6.3 record has no verification_evidence field and still says
        # completed; the recorded tail alone must make --check fail it.
        run, record = self.execute_verus(
            "run-legacy-warning",
            stdout=_verus_json_stream(),
        )
        self.assertEqual(record["status"], "completed")
        record["process"]["stderr_tail"] = self.WARNING
        record["process"].pop("verification_evidence", None)
        run.record_path.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n")

        findings = verifier_run.validate_verifier_run(self.root, run.record_path)

        self.assertTrue(
            any("[package.metadata.verus]" in finding for finding in findings),
            findings,
        )
        self.assertTrue(
            any("verify = true" in finding for finding in findings), findings
        )

    def test_check_rejects_the_structured_flag_without_the_warning_text(self):
        run, record = self.execute_verus(
            "run-flag-no-warning",
            stdout=_verus_json_stream(),
        )
        self.assertEqual(record["status"], "completed")
        record["process"]["stderr_tail"] = ""
        record["process"]["verification_evidence"] = {"no_crates_opted_in": True}
        run.record_path.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n")

        findings = verifier_run.validate_verifier_run(self.root, run.record_path)

        self.assertTrue(
            any("[package.metadata.verus]" in finding for finding in findings),
            findings,
        )

    def test_run_verifier_exits_nonzero_when_nothing_was_verified(self):
        self.prepare_verus()
        with patch(
            "verifier_run._run_process", return_value=(0, "", self.WARNING, False)
        ), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = verifier_run.main(
                [
                    "--workspace",
                    str(self.root),
                    "--work-package",
                    "WP-DEMO",
                    "--verifier",
                    "verus",
                    "--run-id",
                    "run-cli-no-verification",
                ]
            )
        self.assertEqual(code, 1)

        with patch(
            "verifier_run._run_process",
            return_value=(0, _verus_json_stream(), "", False),
        ), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = verifier_run.main(
                [
                    "--workspace",
                    str(self.root),
                    "--work-package",
                    "WP-DEMO",
                    "--verifier",
                    "verus",
                    "--run-id",
                    "run-cli-clean-verification",
                ]
            )
        self.assertEqual(code, 0)

    def test_dry_run_reports_a_missing_verus_opt_in_as_pending(self):
        self.prepare_verus()
        out = io.StringIO()
        with redirect_stdout(out):
            code = verifier_run.main(
                [
                    "--workspace",
                    str(self.root),
                    "--work-package",
                    "WP-DEMO",
                    "--verifier",
                    "verus",
                    "--run-id",
                    "run-dry-no-opt-in",
                    "--dry-run",
                ]
            )
        self.assertEqual(code, 0)
        payload = json.loads(out.getvalue())
        pending = [
            warning
            for warning in payload["warnings"]
            if warning["code"] == "no-verification-opt-in"
        ]
        self.assertEqual(len(pending), 1)
        self.assertIn("[package.metadata.verus]", pending[0]["message"])

        manifest = self.root / "crates/demo/Cargo.toml"
        manifest.write_text(
            manifest.read_text()
            + "\n[package.metadata.verus]\nverify = true\n"
        )
        out = io.StringIO()
        with redirect_stdout(out):
            code = verifier_run.main(
                [
                    "--workspace",
                    str(self.root),
                    "--work-package",
                    "WP-DEMO",
                    "--verifier",
                    "verus",
                    "--run-id",
                    "run-dry-opt-in",
                    "--dry-run",
                ]
            )
        self.assertEqual(code, 0)
        payload = json.loads(out.getvalue())
        self.assertFalse(
            [
                warning
                for warning in payload["warnings"]
                if warning["code"] == "no-verification-opt-in"
            ]
        )


class DotCrateSourceIsolationTest(VerifierRunFixture):
    def setUp(self):
        super().setUp()
        (self.root / "src").mkdir()
        (self.root / "src/lib.rs").write_text("pub fn run() {}\n")
        (self.root / "Cargo.toml").write_text(
            '[package]\nname = "demo"\nversion = "0.1.0"\nedition = "2021"\n'
            '[lib]\nname = "demo"\npath = "src/lib.rs"\n'
        )
        (self.root / "verif").mkdir()
        (self.root / "verif/why3find.json").write_text("{}\n")
        (self.root / "why3find.json").write_text("{}\n")
        descriptor = _descriptor()
        descriptor["crates"] = [
            {
                "crate_dir": ".",
                "contracts_crate": "contracts",
                "specs_search_root": "specs",
            }
        ]
        (self.root / "project-descriptor.json").write_text(json.dumps(descriptor))
        subprocess.run(
            [
                "cargo",
                "generate-lockfile",
                "--offline",
                "--manifest-path",
                str(self.root / "Cargo.toml"),
            ],
            check=True,
            capture_output=True,
        )
        self.seed_cache(self.root / "Cargo.lock")

    def test_a_dot_crate_run_ignores_run_roots_and_excluded_trees(self):
        second = (
            self.root / "ci/results/verifier-runs/WP-OTHER/creusot/run-2/existing.rs"
        )
        second.parent.mkdir(parents=True, exist_ok=True)
        second.write_text("// a concurrent run root\n")
        self.set_mode("source-noise")

        run = self.fake_run(self.resolve(run_id="run-1"))
        record = verifier_run.execute_verifier_run(run)

        self.assertEqual(record["status"], "completed")
        self.assertTrue((run.proof_dir / "proof.json").is_file())
        self.assertFalse(
            any(
                "verifier-runs" in path and path.endswith(".rs")
                for path in record["input_hashes"]
            ),
            sorted(record["input_hashes"]),
        )
        for excluded in (".git", "vendor", "node_modules", "target"):
            self.assertFalse(
                any(excluded in Path(path).parts for path in record["input_hashes"]),
                sorted(record["input_hashes"]),
            )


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

    def test_pipeline_check_revalidates_a_completed_run_without_work_package(self):
        import pipeline

        run = self.fake_run(self.resolve(run_id="run-1"))
        verifier_run.execute_verifier_run(run)
        self.assertEqual(
            pipeline.main([
                "--workspace", str(self.root),
                "run-verifier",
                "--check", str(run.record_path.relative_to(self.root)),
            ]),
            0,
        )

    def test_pipeline_requires_work_package_without_check(self):
        import pipeline

        buffer = io.StringIO()
        with redirect_stderr(buffer):
            code = pipeline.main([
                "--workspace", str(self.root),
                "run-verifier", "--dry-run",
            ])
        self.assertEqual(code, 2)
        self.assertIn("--work-package is required unless --check is used", buffer.getvalue())

    def test_missing_manifest_refusal_carries_the_structured_route(self):
        """chainlink #236 (parent #234 defect 3): run-verifier cannot create
        the manifest, so its refusal routes to generate-work-package and the
        exact-path authorize-write grant."""
        import pipeline

        (self.root / "ci/manifest/WP-DEMO.json").unlink()
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = pipeline.main([
                "--workspace", str(self.root),
                "run-verifier", "--work-package", "WP-DEMO", "--dry-run",
            ])
        self.assertEqual(code, 2)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["error"]["code"], "manifest-missing")
        action = payload["next_action"]
        self.assertEqual(action["kind"], "human-decision")
        self.assertEqual(action["supplied_by"], "human")
        self.assertIn("ci/manifest/WP-DEMO.json", action["missing"])
        self.assertIn("generate-work-package --plan", action["description"])
        prerequisites = {step["command"] for step in action["prerequisite"]}
        self.assertTrue(
            any(
                command and "authorize-write" in command
                and "--path ci/manifest/WP-DEMO.json" in command
                for command in prerequisites
            )
        )

        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = pipeline.main([
                "--workspace", str(self.root),
                "run-verifier", "--work-package", "WP-DEMO",
            ])
        self.assertEqual(code, 2)
        self.assertIn("next action (human-decision)", err.getvalue())
        self.assertIn("generate-work-package --plan", err.getvalue())
        self.assertIn("--path ci/manifest/WP-DEMO.json", err.getvalue())

    def test_standalone_dry_run_missing_manifest_is_json_with_next_action(self):
        (self.root / "ci/manifest/WP-DEMO.json").unlink()
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = verifier_run.main([
                "--workspace", str(self.root),
                "--work-package", "WP-DEMO",
                "--dry-run",
            ])
        self.assertEqual(code, 2)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["error"]["code"], "manifest-missing")
        self.assertIn("generate-work-package --plan", payload["next_action"]["description"])

    def test_check_reports_the_missing_manifest_route(self):
        run = self.fake_run(self.resolve(run_id="run-check-missing-manifest"))
        verifier_run.execute_verifier_run(run)
        (self.root / "ci/manifest/WP-DEMO.json").unlink()

        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = verifier_run.main([
                "--workspace", str(self.root),
                "--check", str(run.record_path),
                "--json",
            ])
        self.assertEqual(code, 1)
        payload = json.loads(out.getvalue())
        self.assertFalse(payload["valid"])
        self.assertTrue(
            any("work-package manifest no longer exists" in error for error in payload["errors"])
        )
        action = payload["next_action"]
        self.assertEqual(action["supplied_by"], "human")
        self.assertIn("--path ci/manifest/WP-DEMO.json", json.dumps(action))

        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = verifier_run.main([
                "--workspace", str(self.root),
                "--check", str(run.record_path),
            ])
        self.assertEqual(code, 1)
        self.assertIn("next action (human-decision)", err.getvalue())
        self.assertIn("generate-work-package --plan", err.getvalue())


class VerifierVersionEnforcementTest(VerifierRunFixture):
    """chainlink #245: run-verifier refuses an absent/unsupported verifier.

    The fixture's manifest uses Creusot, so a declared backend is enough to
    make its exact version required. ``with_command_executable`` is the
    documented test/embedding substitution hook and deliberately clears the
    real-plugin version refusal; these tests exercise the unsubstituted
    path, where the real plugin identity is what a run would use.
    """

    def install_version_probe(self, output: str, name: str = "cargo-creusot"):
        path = self.root / name
        path.write_text(
            "#!/usr/bin/env python3\n"
            f"print({output!r})\n"
        )
        path.chmod(0o755)
        return path

    def declare_backend(self, verifier: str, command: str) -> None:
        path = self.root / "project-descriptor.json"
        descriptor = json.loads(path.read_text())
        descriptor.setdefault("verifier_backends", {})[verifier] = {"command": command}
        path.write_text(json.dumps(descriptor) + "\n")

    def dry_run(self, run_id: str, verifier: str = "creusot"):
        out = io.StringIO()
        with redirect_stdout(out):
            code = verifier_run.main([
                "--workspace", str(self.root),
                "--work-package", "WP-DEMO",
                "--verifier", verifier,
                "--run-id", run_id,
                "--dry-run",
            ])
        return code, json.loads(out.getvalue())

    def test_exact_supported_version_is_recorded_and_revalidates(self):
        executable = self.install_version_probe("cargo-creusot 0.16.0")
        self.declare_backend("creusot", f"{executable} creusot version")

        run = self.fake_run(self.resolve(run_id="run-version-ok"))
        self.assertIsNone(run.verifier_version_problem)
        self.assertEqual(run.verifier_version, "0.16.0")

        record = verifier_run.execute_verifier_run(run)
        self.assertEqual(record["verifier_version"], "0.16.0")
        self.assertEqual(
            verifier_run.validate_verifier_run(self.root, run.record_path), []
        )

    def test_kani_068_release_banner_is_supported_and_067_is_refused(self):
        (self.root / "ci/manifest/WP-DEMO.json").write_text(
            json.dumps(_manifest(harness="kani_demo", features=()))
        )
        executable = self.install_version_probe(
            "Kani Rust Verifier 0.68.0 (cargo plugin)\nCBMC 6.11.0",
            name="cargo-kani",
        )
        self.declare_backend("kani", f"{executable} --version")

        run = self.resolve("kani", run_id="run-kani-version-ok")
        self.assertIsNone(run.verifier_version_problem)
        self.assertEqual(run.verifier_version, "0.68.0")
        record = verifier_run.execute_verifier_run(self.fake_run(run))
        self.assertEqual(record["verifier_version"], "0.68.0")
        self.assertEqual(
            verifier_run.validate_verifier_run(self.root, run.record_path), []
        )

        old = self.install_version_probe(
            "Kani Rust Verifier 0.67.0 (cargo plugin)\nCBMC 6.8.0",
            name="cargo-kani",
        )
        self.declare_backend("kani", f"{old} --version")
        stale = self.resolve("kani", run_id="run-kani-version-stale")
        self.assertEqual(
            stale.verifier_version_problem["code"], "verifier-version-unsupported"
        )
        with self.assertRaises(verifier_run.VerifierRunError) as raised:
            verifier_run.execute_verifier_run(
                stale, runner=lambda *_args, **_kwargs: self.fail("must not execute")
            )
        self.assertEqual(raised.exception.code, "verifier-version-unsupported")
        self.assertIn("0.67.0", raised.exception.message)
        self.assertIn("0.68.0", raised.exception.message)


    def test_old_version_record_is_rejected_as_stale(self):
        executable = self.install_version_probe("cargo-creusot 0.16.0")
        self.declare_backend("creusot", f"{executable} creusot version")

        run = self.fake_run(self.resolve(run_id="run-version-old-record"))
        record = verifier_run.execute_verifier_run(run)
        record["verifier_version"] = "0.12.0-dev"
        run.record_path.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n")

        errors = verifier_run.validate_verifier_run(self.root, run.record_path)
        self.assertTrue(
            any(
                "records verifier version '0.12.0-dev', which is not a supported pin" in error
                for error in errors
            ),
            errors,
        )

    def test_unsupported_version_refuses_before_executing_and_dry_run_warns(self):
        executable = self.install_version_probe("cargo-creusot 9.9.9")
        self.declare_backend("creusot", f"{executable} creusot version")

        run = self.resolve(run_id="run-version-bad")
        self.assertEqual(
            run.verifier_version_problem["code"], "verifier-version-unsupported"
        )
        with self.assertRaises(verifier_run.VerifierRunError) as raised:
            verifier_run.execute_verifier_run(
                run, runner=lambda *_args, **_kwargs: self.fail("must not execute")
            )
        self.assertEqual(raised.exception.code, "verifier-version-unsupported")
        self.assertIn("9.9.9", raised.exception.message)
        self.assertFalse(run.run_root.exists())

        code, payload = self.dry_run("run-version-bad-dry")
        self.assertEqual(code, 0)
        pending = [
            warning
            for warning in payload["warnings"]
            if warning["code"] == "verifier-version-unsupported"
        ]
        self.assertEqual(len(pending), 1)
        self.assertIn("9.9.9", pending[0]["message"])
        self.assertNotIn(
            "verifier_version",
            payload,
            "a rejected run has no verified version to stamp",
        )

    def test_absent_verifier_refuses_before_executing_and_dry_run_warns(self):
        missing = self.root / "missing" / "cargo-creusot"
        self.declare_backend("creusot", f"{missing} creusot version")

        run = self.resolve(run_id="run-version-absent")
        self.assertEqual(
            run.verifier_version_problem["code"], "verifier-version-unsupported"
        )
        with self.assertRaises(verifier_run.VerifierRunError) as raised:
            verifier_run.execute_verifier_run(
                run, runner=lambda *_args, **_kwargs: self.fail("must not execute")
            )
        self.assertEqual(raised.exception.code, "verifier-version-unsupported")
        self.assertIn("no executable resolves", raised.exception.message)

        code, payload = self.dry_run("run-version-absent-dry")
        self.assertEqual(code, 0)
        self.assertTrue(
            any(
                warning["code"] == "verifier-version-unsupported"
                for warning in payload["warnings"]
            )
        )

    def test_a_verus_record_with_the_previous_pin_is_rejected_as_stale(self):
        # Moving the stable slot to 0.2026.12.06.d8ac11a must not leave an
        # older 0.2026.05.24.ecee80a record silently accepted.
        (self.root / "ci/manifest/WP-DEMO.json").write_text(
            json.dumps(_manifest(harness="verus", features=()))
        )
        executable = self.install_version_probe(
            "Verus\n"
            "  Version: 0.2026.12.06.d8ac11a\n"
            "  Profile: release\n"
            "  Platform: linux_x86_64\n"
            "  Toolchain: 1.100.1-x86_64-unknown-linux-gnu\n",
            name="verus",
        )
        self.declare_backend("verus", f"{executable} --version")

        run = self.fake_run(
            self.resolve(verifier="verus", run_id="run-verus-stale-pin")
        )
        record = verifier_run.execute_verifier_run(run)
        self.assertEqual(record["verifier_version"], "0.2026.12.06.d8ac11a")
        self.assertEqual(
            verifier_run.validate_verifier_run(self.root, run.record_path), []
        )

        record["verifier_version"] = "0.2026.05.24.ecee80a"
        run.record_path.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n")
        errors = verifier_run.validate_verifier_run(self.root, run.record_path)
        self.assertTrue(
            any(
                "not a supported pin" in error
                and "0.2026.05.24.ecee80a" in error
                for error in errors
            ),
            errors,
        )


if __name__ == "__main__":
    unittest.main()


def test_crate_verus_document_requires_both_keys_and_keeps_the_release():
    import verifier_run

    release = {"version": "0.2026.12.06.d8ac11a"}
    toolchain = {"verus": release, "func-details": {}}
    crate = {"verification-results": {}, "func-details": {"f": {}}}
    assert verifier_run._crate_verus_document([toolchain, {"note": 1}]) is None
    merged = verifier_run._crate_verus_document([toolchain, crate])
    assert merged["verus"] == release and merged["func-details"] == {"f": {}}
