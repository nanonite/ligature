"""Read-only verifier-run version records and evidence checks (chainlink #256).

The pilot's contract is deliberately narrow: export one native ``run.json``
(plus its recorded references) without touching it, and recompute the evidence
the record already claims. These tests pin the distinctions the issue calls
out -- raw record digest vs. valid JSON formatting, artifact identity vs.
``run_id``, native configuration payload vs. its digest, mismatched vs.
unavailable evidence, names-and-sizes cache listings vs. content, and
run-linked producer provenance vs. an exporter's own build identity.
"""
from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import verifier_run
import verifier_run_export


def _sha(path: Path) -> str:
    return verifier_run._sha256_file(path)


class RunRecordFixture(unittest.TestCase):
    """One workspace with a schema-valid recorded run and all its evidence."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.workspace = Path(self._tmp.name) / "workspace"
        self.workspace.mkdir(parents=True)
        self.run_root_text = "ci/results/verifier-runs/WP-DEMO/creusot/run-1"
        self.run_dir = self.workspace / self.run_root_text
        self.input_paths = (
            "src/input.txt",
            "src/edited.txt",
            "src/removed.txt",
        )
        self._write_evidence()
        self.record = self.make_record()

    # -- evidence -----------------------------------------------------------
    def _write_evidence(self) -> None:
        (self.workspace / "src").mkdir(parents=True, exist_ok=True)
        (self.workspace / "src/input.txt").write_text("matching input\n")
        (self.workspace / "src/edited.txt").write_text("edited input\n")
        (self.workspace / "src/removed.txt").write_text("removed input\n")
        (self.workspace / "Cargo.lock").write_text("lockfile bytes\n")

        lock_sha = _sha(self.workspace / "Cargo.lock")
        self.cache_key = lock_sha.removeprefix("sha256:")
        self.cache_rel = f"ci/cache/cargo-home/{self.cache_key}"
        self.cache_root = self.workspace / self.cache_rel
        (self.cache_root / "registry/index").mkdir(parents=True)
        (self.cache_root / "registry/index/seed.txt").write_text("pinned cache seed\n")
        (self.cache_root / verifier_run.CACHE_METADATA_FILENAME).write_text(
            json.dumps({"schema": "ligature-cargo-cache/1", "fetch_shape": 1}, indent=2)
            + "\n"
        )
        self.cache_entries = verifier_run._cache_entries(self.cache_root)
        self.cache_listing = verifier_run._cache_listing_digest(self.cache_entries)

        (self.run_dir / "proof").mkdir(parents=True)
        (self.run_dir / "proof/proof.json").write_text('{"proved": true}\n')
        (self.run_dir / "config").mkdir(parents=True)
        (self.run_dir / "config/cargo-config.toml").write_text("[build]\n")

    # -- record construction -------------------------------------------------
    def make_record(
        self,
        *,
        run_root_text: str | None = None,
        run_dir: Path | None = None,
        work_package: str = "WP-DEMO",
        verifier: str = "creusot",
        run_id: str = "run-1",
        command_shape: int | None = None,
        input_hashes: dict | None = None,
        outputs: list | None = None,
        cache: dict | None = None,
        verifier_version: str | None = "creusot 0.12.0",
    ) -> dict:
        run_root_text = run_root_text or self.run_root_text
        run_dir = run_dir or self.run_dir
        (run_dir / "proof").mkdir(parents=True, exist_ok=True)
        (run_dir / "proof/proof.json").write_text('{"proved": true}\n')
        lockfile_sha = _sha(self.workspace / "Cargo.lock")
        configuration = {
            "package": "demo",
            "crate_dir": "crates/demo",
            "target": {"kind": "lib", "name": "demo"},
            "cargo_manifest": "crates/demo/Cargo.toml",
            "target_triple": "x86_64-unknown-linux-gnu",
            "features": [],
            "cfg": [],
            "toolchain": "nightly-2026-05-01",
            "lockfile": {"path": "Cargo.lock", "sha256": lockfile_sha},
            "cargo": "cargo",
            "matrix_entry": None,
            "command": ["cargo", "creusot", "--lib"],
            "cwd": "crates/demo",
            "environment": {},
            "config_file": f"{run_root_text}/config/cargo-config.toml",
            "config_digest": "",
            "command_shape": (
                verifier_run.RUN_COMMAND_SHAPE
                if command_shape is None
                else command_shape
            ),
        }
        payload = verifier_run._configuration_payload(
            package=configuration["package"],
            crate_dir=configuration["crate_dir"],
            target_kind=configuration["target"]["kind"],
            target_name=configuration["target"]["name"],
            cargo_manifest=configuration["cargo_manifest"],
            target=configuration["target_triple"],
            features=(),
            cfg=(),
            toolchain=configuration["toolchain"],
            lockfile=configuration["lockfile"]["path"],
            lockfile_sha256=lockfile_sha,
            cargo=configuration["cargo"],
            matrix_entry=None,
        )
        configuration["config_digest"] = verifier_run._canonical_digest(payload)
        if input_hashes is None:
            input_hashes = {
                path: _sha(self.workspace / path)
                for path in (*self.input_paths, "Cargo.lock")
            }
        if outputs is None:
            outputs = [
                {
                    "path": "proof/proof.json",
                    "sha256": _sha(run_dir / "proof/proof.json"),
                }
            ]
        if cache is None:
            cache = {
                "key": self.cache_key,
                "path": self.cache_rel,
                "listing_sha256": self.cache_listing,
                "file_count": len(self.cache_entries),
                "fetch_shape": 1,
            }
        record = {
            "schema_version": "1.0",
            "kind": "verifier-run",
            "run_id": run_id,
            "work_package": work_package,
            "obligations": ["Demo.C001"],
            "verifier": verifier,
            "status": "completed",
            "reason": None,
            "started_at": "2026-01-01T00:00:00+00:00",
            "ended_at": "2026-01-01T00:01:00+00:00",
            "source_scan": {
                "mode": "module-tree",
                "packages": [
                    {
                        "package": "demo",
                        "manifest": "crates/demo/Cargo.toml",
                        "crate_dir": "crates/demo",
                        "files": ["crates/demo/src/lib.rs"],
                        "fallback": None,
                    }
                ],
                "fallbacks": [],
            },
            "run_root": run_root_text,
            "configuration": configuration,
            "input_hashes": input_hashes,
            "outputs": outputs,
            "cache": cache,
            "process": {
                "exit_code": 0,
                "timed_out": False,
                "stdout_tail": "",
                "stderr_tail": "",
            },
        }
        if verifier_version is not None:
            record["verifier_version"] = verifier_version
        self.write_record(record, run_dir)
        return record

    def write_record(self, record: dict, run_dir: Path | None = None) -> Path:
        run_dir = run_dir or self.run_dir
        path = run_dir / "run.json"
        path.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n")
        return path

    def add_producer(self, payload: dict | None = None, *, listed: bool = True) -> dict:
        payload = payload or {
            "schema": "ligature-producer-provenance/1.0",
            "product_name": "ligature",
            "product_version": "1.6.7",
            "content_hash": "sha256:" + "a" * 64,
            "source_commit": "cafebabe",
            "source_dirty": True,
            "working_tree_diff_hash": "sha256:" + "b" * 64,
        }
        path = self.run_dir / verifier_run_export.PRODUCER_PROVENANCE_FILENAME
        path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
        self.record["outputs"] = [
            entry
            for entry in self.record["outputs"]
            if entry.get("path") != verifier_run_export.PRODUCER_PROVENANCE_FILENAME
        ]
        if listed:
            self.record["outputs"].append(
                {
                    "path": verifier_run_export.PRODUCER_PROVENANCE_FILENAME,
                    "sha256": _sha(path),
                }
            )
        self.write_record(self.record)
        return payload

    # -- commands ------------------------------------------------------------
    def export(self, run_dir: Path | None = None) -> dict:
        return verifier_run_export.export_run(
            self.workspace, run_dir or self.run_dir
        )

    def export_file(self, path: Path | None = None) -> tuple[dict, Path]:
        document = self.export()
        path = path or (Path(self._tmp.name) / "expected-export.json")
        path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n")
        return document, path

    def check(self, expected: dict | None = None) -> dict:
        return verifier_run_export.check_run(
            self.workspace, self.run_dir, expected
        )

    @staticmethod
    def outcomes(report: dict) -> dict:
        return {
            (entry["check"], entry.get("path")): entry
            for entry in report["checks"]
        }


class ExportSemanticsTest(RunRecordFixture):
    def test_export_preserves_native_identity_and_references(self):
        document = self.export()
        self.assertEqual(
            document["format"], "ligature-verifier-run-export/1.0"
        )
        self.assertEqual(document["schema_version"], "1.0")
        self.assertIsNone(document["revision"])
        self.assertEqual(document["run_root"], self.run_root_text)
        self.assertEqual(document["work_package"], "WP-DEMO")
        self.assertEqual(document["verifier"], "creusot")
        self.assertEqual(document["run_id"], "run-1")
        self.assertEqual(
            document["record"]["sha256"], _sha(self.run_dir / "run.json")
        )
        self.assertEqual(
            document["configuration"]["digest"],
            self.record["configuration"]["config_digest"],
        )
        self.assertEqual(
            document["configuration"]["lockfile"],
            {
                "path": "Cargo.lock",
                "sha256": self.record["configuration"]["lockfile"]["sha256"],
                "base": "workspace",
            },
        )
        references = {entry["path"]: entry for entry in document["inputs"]}
        self.assertEqual(references["Cargo.lock"]["base"], "workspace")
        self.assertEqual(references["src/input.txt"]["sha256"], _sha(self.workspace / "src/input.txt"))
        self.assertEqual(
            document["cache"]["listing_sha256"],
            self.record["cache"]["listing_sha256"],
        )
        self.assertEqual(document["verifier_version"], "creusot 0.12.0")
        self.assertEqual(document["toolchain"], "nightly-2026-05-01")
        self.assertIsNone(document["producer_version"])
        self.assertEqual(document["producer"]["status"], "unavailable")

    def test_absolute_custom_output_root_is_preserved_verbatim(self):
        custom = Path(self._tmp.name) / "outside" / "custom-run-root"
        custom.mkdir(parents=True)
        record = self.make_record(run_root_text=str(custom), run_dir=custom)
        document = self.export(custom)
        self.assertEqual(document["run_root"], str(custom))
        self.assertEqual(document["artifact_id"][:7], "sha256:")
        # The record itself still names the absolute root verbatim.
        self.assertEqual(record["run_root"], str(custom))

    def test_same_run_id_under_other_identity_is_a_different_artifact(self):
        first = self.export()
        variants = [
            (
                "work package",
                self.make_record(
                    run_root_text="ci/results/verifier-runs/WP-OTHER/creusot/run-1",
                    run_dir=self.workspace / "ci/results/verifier-runs/WP-OTHER/creusot/run-1",
                    work_package="WP-OTHER",
                ),
                self.workspace / "ci/results/verifier-runs/WP-OTHER/creusot/run-1",
            ),
            (
                "verifier",
                self.make_record(
                    run_root_text="ci/results/verifier-runs/WP-DEMO/verus/run-1",
                    run_dir=self.workspace / "ci/results/verifier-runs/WP-DEMO/verus/run-1",
                    verifier="verus",
                ),
                self.workspace / "ci/results/verifier-runs/WP-DEMO/verus/run-1",
            ),
            (
                "recorded output root",
                self.make_record(
                    run_root_text="ci/results/verifier-runs/WP-DEMO/creusot/other-root",
                    run_dir=self.workspace / "ci/results/verifier-runs/WP-DEMO/creusot/other-root",
                ),
                self.workspace / "ci/results/verifier-runs/WP-DEMO/creusot/other-root",
            ),
        ]
        identities = {first["artifact_id"]}
        for label, _record, run_dir in variants:
            variant = self.export(run_dir)
            self.assertEqual(variant["run_id"], "run-1", label)
            self.assertNotIn(variant["artifact_id"], identities, label)
            identities.add(variant["artifact_id"])

    def test_verified_producer_provenance_round_trips(self):
        self.add_producer()
        document = self.export()
        self.assertEqual(document["producer"]["status"], "match")
        self.assertEqual(document["producer_version"], "1.6.7")
        self.assertEqual(document["producer"]["content_hash"], "sha256:" + "a" * 64)
        self.assertEqual(document["producer"]["source_commit"], "cafebabe")
        self.assertIs(document["producer"]["source_dirty"], True)
        self.assertEqual(
            document["producer"]["working_tree_diff_hash"], "sha256:" + "b" * 64
        )
        report = self.check(document)
        self.assertEqual(report["overall"], "match")
        producer = self.outcomes(report)[("producer_provenance", "producer-provenance.json")]
        self.assertEqual(producer["outcome"], "match")

    def test_absent_producer_output_supplies_no_identity(self):
        document = self.export()
        self.assertIsNone(document["producer_version"])
        self.assertEqual(document["producer"]["status"], "unavailable")
        report = self.check(document)
        producer = self.outcomes(report)[("producer_provenance", None)]
        self.assertEqual(producer["outcome"], "unavailable")
        # Nothing in the record claims a producer document, so its absence does
        # not fail otherwise matching evidence; it is reported, not invented.
        self.assertEqual(report["overall"], "match")

    def test_an_unlisted_producer_file_supplies_no_identity(self):
        self.add_producer(listed=False)
        document = self.export()
        self.assertIsNone(document["producer_version"])
        self.assertEqual(document["producer"]["status"], "unavailable")
        self.assertIsNone(document["producer"]["actual_sha256"])

    def test_missing_file_for_a_listed_producer_output_is_unavailable(self):
        self.add_producer()
        (self.run_dir / verifier_run_export.PRODUCER_PROVENANCE_FILENAME).unlink()
        document = self.export()
        self.assertIsNone(document["producer_version"])
        self.assertEqual(document["producer"]["status"], "unavailable")
        report = self.check(document)
        producer = self.outcomes(report)[("producer_provenance", "producer-provenance.json")]
        self.assertEqual(producer["outcome"], "unavailable")
        self.assertTrue(producer["claimed"])
        self.assertEqual(report["overall"], "incomplete")

    def test_altered_producer_output_is_a_mismatch(self):
        self.add_producer()
        exported, _path = self.export_file()
        self.assertEqual(exported["producer"]["status"], "match")
        provenance = self.run_dir / verifier_run_export.PRODUCER_PROVENANCE_FILENAME
        provenance.write_text(provenance.read_text().replace("1.6.7", "1.6.8"))
        altered = self.export()
        self.assertEqual(altered["producer"]["status"], "mismatch")
        self.assertIsNone(altered["producer_version"])
        report = self.check(exported)
        producer = self.outcomes(report)[("producer_provenance", "producer-provenance.json")]
        self.assertEqual(producer["outcome"], "mismatch")
        self.assertEqual(report["overall"], "mismatch")

    def test_digest_matching_provenance_without_a_version_is_unavailable(self):
        self.add_producer({"schema": "ligature-producer-provenance/1.0"})
        document = self.export()
        self.assertEqual(document["producer"]["status"], "unavailable")
        self.assertIsNone(document["producer_version"])

    def test_neighboring_provenance_and_exporter_build_are_not_identity(self):
        (self.workspace / "dist").mkdir()
        (self.workspace / "dist/PROVENANCE.json").write_text(
            json.dumps(
                {
                    "product_version": "1.6.7",
                    "content_hash": "sha256:" + "c" * 64,
                    "source_commit": "deadbeef",
                    "source_dirty": False,
                }
            )
        )
        verified_exporter = {
            "kind": "zipapp",
            "product_name": "ligature",
            "version": "1.6.7",
            "verified": "true",
            "interpreter_ok": True,
            "content_hash": "sha256:" + "d" * 64,
            "source_commit": "deadbeef",
            "source_dirty": False,
            "working_tree_diff_hash": None,
            "verifier_matrix_error": None,
            "matrix_evidence_errors": [],
        }
        with patch(
            "verifier_run.adjudicator.current_identity",
            return_value=verified_exporter,
        ):
            document = self.export()
        self.assertIsNone(document["producer_version"])
        self.assertEqual(document["producer"]["status"], "unavailable")

    def test_an_older_schema_valid_command_shape_still_exports(self):
        self.record = self.make_record(command_shape=1)
        document = self.export()
        self.assertEqual(document["schema_version"], "1.0")
        self.assertEqual(document["run_id"], "run-1")
        errors = verifier_run.validate_verifier_run(
            self.workspace, self.run_dir / "run.json"
        )
        self.assertTrue(
            any("predates the current verifier command shape" in error for error in errors),
            errors,
        )

    def test_export_does_not_require_current_policy_approval(self):
        # An older shape fails today's --check but is still a schema-valid
        # historical record; the export describes it and confers no approval.
        self.make_record(command_shape=1)
        document = self.export()
        self.assertEqual(document["format"], "ligature-verifier-run-export/1.0")
        report = self.check(document)
        self.assertIn(report["overall"], {"match", "incomplete"})


class EvidenceCheckTest(RunRecordFixture):
    def test_clean_run_matches_its_retained_export(self):
        self.add_producer()
        document, _path = self.export_file()
        report = self.check(document)
        self.assertEqual(report["overall"], "match")
        for entry in report["checks"]:
            self.assertEqual(entry["outcome"], "match", entry)

    def test_without_an_expected_export_the_digest_is_only_a_baseline(self):
        report = self.check(None)
        self.assertEqual(report["overall"], "incomplete")
        record_check = report["checks"][0]
        self.assertEqual(record_check["check"], "record")
        self.assertEqual(record_check["outcome"], "baseline")
        self.assertIn("baseline", record_check["message"])

    def test_valid_json_reformatting_is_a_raw_record_digest_mismatch(self):
        document, _path = self.export_file()
        record = self.record
        (self.run_dir / "run.json").write_text(json.dumps(record) + "\n")
        report = self.check(document)
        record_check = report["checks"][0]
        self.assertEqual(record_check["check"], "record")
        self.assertEqual(record_check["outcome"], "mismatch")
        self.assertEqual(report["overall"], "mismatch")
        # The artifact identity is unchanged by formatting alone; only the raw
        # record digest comparison detects it.
        artifact_check = self.outcomes(report)[("artifact", None)]
        self.assertEqual(artifact_check["outcome"], "match")

    def test_configuration_payload_mutation_without_digest_is_a_mismatch(self):
        document, _path = self.export_file()
        self.record["configuration"]["features"] = ["extra"]
        self.write_record(self.record)
        report = self.check(document)
        configuration = self.outcomes(report)[("configuration", None)]
        self.assertEqual(configuration["outcome"], "mismatch")
        self.assertEqual(report["overall"], "mismatch")

    def test_matching_edited_and_removed_inputs_stay_distinct(self):
        document, _path = self.export_file()
        (self.workspace / "src/edited.txt").write_text("edited input changed\n")
        (self.workspace / "src/removed.txt").unlink()
        report = self.check(document)
        by_path = self.outcomes(report)
        self.assertEqual(
            by_path[("input", "src/input.txt")]["outcome"], "match"
        )
        self.assertEqual(
            by_path[("input", "src/edited.txt")]["outcome"], "mismatch"
        )
        self.assertEqual(
            by_path[("input", "src/removed.txt")]["outcome"], "unavailable"
        )
        self.assertEqual(report["overall"], "mismatch")

    def test_an_absolute_input_outside_the_workspace_uses_its_exact_path(self):
        outside = Path(self._tmp.name) / "outside-tool.bin"
        outside.write_bytes(b"tool bytes\n")
        self.record["input_hashes"][str(outside)] = _sha(outside)
        self.write_record(self.record)
        document, _path = self.export_file()
        report = self.check(document)
        self.assertEqual(
            self.outcomes(report)[("input", str(outside))]["outcome"], "match"
        )

    def test_a_relative_path_that_escapes_its_base_is_unavailable(self):
        escape_target = Path(self._tmp.name) / "escaping.txt"
        escape_target.write_text("outside the workspace\n")
        self.record["input_hashes"]["../escaping.txt"] = _sha(escape_target)
        self.write_record(self.record)
        document, _path = self.export_file()
        report = self.check(document)
        entry = self.outcomes(report)[("input", "../escaping.txt")]
        self.assertEqual(entry["outcome"], "unavailable")
        self.assertIn("escapes", entry["message"])

    def test_a_generated_input_may_resolve_under_the_run_directory(self):
        custom = Path(self._tmp.name) / "outside" / "run-root"
        custom.mkdir(parents=True)
        generated = custom / "config/cargo-config.toml"
        generated.parent.mkdir(parents=True)
        generated.write_text("[build]\n")
        input_hashes = {
            path: _sha(self.workspace / path)
            for path in (*self.input_paths, "Cargo.lock")
        }
        input_hashes["config/cargo-config.toml"] = _sha(generated)
        self.make_record(
            run_root_text=str(custom),
            run_dir=custom,
            input_hashes=input_hashes,
        )
        document = self.export(custom)
        report = verifier_run_export.check_run(
            self.workspace, custom, document
        )
        entry = self.outcomes(report)[("input", "config/cargo-config.toml")]
        self.assertEqual(entry["outcome"], "match")

    def test_removed_and_altered_outputs_are_distinct(self):
        document, _path = self.export_file()
        (self.run_dir / "proof/proof.json").unlink()
        report = self.check(document)
        self.assertEqual(
            self.outcomes(report)[("output", "proof/proof.json")]["outcome"],
            "unavailable",
        )
        self.assertEqual(report["overall"], "incomplete")

        (self.run_dir / "proof/proof.json").write_text('{"proved": false}\n')
        report = self.check(document)
        self.assertEqual(
            self.outcomes(report)[("output", "proof/proof.json")]["outcome"],
            "mismatch",
        )
        self.assertEqual(report["overall"], "mismatch")

    def test_cache_listing_detects_path_and_size_changes(self):
        document, _path = self.export_file()
        seed = self.cache_root / "registry/index/seed.txt"
        seed.write_text("pinned cache seed changed size\n")
        report = self.check(document)
        self.assertEqual(self.outcomes(report)[("cache", self.cache_rel)]["outcome"], "mismatch")

        seed.write_text("pinned cache seed\n")
        (self.cache_root / "registry/index/renamed.txt").write_text("pinned cache seed\n")
        (self.cache_root / "registry/index/seed.txt").unlink()
        report = self.check(document)
        self.assertEqual(self.outcomes(report)[("cache", self.cache_rel)]["outcome"], "mismatch")

    def test_equal_size_cache_content_edit_does_not_claim_content_verification(self):
        document, _path = self.export_file()
        seed = self.cache_root / "registry/index/seed.txt"
        original = seed.read_bytes()
        seed.write_bytes(original[:-1] + (b"X" if original[-1:] != b"X" else b"Y"))
        self.assertEqual(seed.stat().st_size, len(original))
        report = self.check(document)
        cache = self.outcomes(report)[("cache", self.cache_rel)]
        # The native listing digest covers names and sizes only, so a same-size
        # content change still matches. That match is not content verification.
        self.assertEqual(cache["outcome"], "match")

    def test_absent_cache_is_unavailable(self):
        document, _path = self.export_file()
        import shutil

        shutil.rmtree(self.cache_root)
        report = self.check(document)
        cache = self.outcomes(report)[("cache", self.cache_rel)]
        self.assertEqual(cache["outcome"], "unavailable")
        self.assertEqual(report["overall"], "incomplete")

    def test_comparisons_are_scoped_to_the_selected_workspace(self):
        # Another workspace can hold byte-identical record content; its artifact
        # identity is different because the workspace scopes the comparison.
        other = Path(self._tmp.name) / "other-workspace"
        (other / "ci/results/verifier-runs/WP-DEMO/creusot/run-1").mkdir(parents=True)
        other_run = other / "ci/results/verifier-runs/WP-DEMO/creusot/run-1"
        (other_run / "run.json").write_bytes((self.run_dir / "run.json").read_bytes())
        foreign_export = verifier_run_export.export_run(other, other_run)
        report = self.check(foreign_export)
        artifact = self.outcomes(report)[("artifact", None)]
        self.assertEqual(artifact["outcome"], "mismatch")
        self.assertEqual(report["overall"], "mismatch")


class ReadOnlyTest(RunRecordFixture):
    def _snapshot(self) -> dict:
        snapshot = {}
        for path in sorted(self.workspace.rglob("*")):
            if path.is_file():
                snapshot[path.relative_to(self.workspace).as_posix()] = (
                    path.read_bytes(),
                    path.stat().st_mtime_ns,
                )
        return snapshot

    def test_export_and_check_leave_record_and_evidence_untouched(self):
        self.add_producer()
        before = self._snapshot()
        document = self.export()
        verifier_run_export.check_run(self.workspace, self.run_dir, document)
        verifier_run_export.check_run(self.workspace, self.run_dir, None)
        after = self._snapshot()
        self.assertEqual(after, before)


class CliTest(RunRecordFixture):
    def export_code(self, out: Path) -> tuple[int, str]:
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = verifier_run_export.main(
                [
                    "export",
                    "--workspace",
                    str(self.workspace),
                    "--run",
                    str(self.run_dir),
                    "--out",
                    str(out),
                ]
            )
        return code, stderr.getvalue()

    def test_export_writes_outside_the_workspace_and_check_exits_zero(self):
        self.add_producer()
        expected = Path(self._tmp.name) / "expected.json"
        code = verifier_run_export.main(
            [
                "export",
                "--workspace",
                str(self.workspace),
                "--run",
                str(self.run_dir),
                "--out",
                str(expected),
            ]
        )
        self.assertEqual(code, 0)
        self.assertTrue(expected.is_file())
        code = verifier_run_export.main(
            [
                "check",
                "--workspace",
                str(self.workspace),
                "--run",
                str(self.run_dir),
                "--expected",
                str(expected),
                "--json",
            ]
        )
        self.assertEqual(code, 0)

    def test_export_refuses_to_overwrite_the_record_it_describes(self):
        before = (self.run_dir / "run.json").read_bytes()
        code = verifier_run_export.main(
            [
                "export",
                "--workspace",
                str(self.workspace),
                "--run",
                str(self.run_dir),
                "--out",
                str(self.run_dir / "run.json"),
            ]
        )
        self.assertEqual(code, 2)
        self.assertEqual((self.run_dir / "run.json").read_bytes(), before)

    def test_export_refuses_every_recorded_evidence_file(self):
        self.add_producer()
        evidence = {
            "recorded input": self.workspace / "src/input.txt",
            "configuration lockfile": self.workspace / "Cargo.lock",
            "recorded output": self.run_dir / "proof/proof.json",
            "producer provenance": (
                self.run_dir / verifier_run_export.PRODUCER_PROVENANCE_FILENAME
            ),
            "Cargo cache directory": (
                self.cache_root / "registry/index/seed.txt"
            ),
        }
        for label, path in evidence.items():
            with self.subTest(label=label):
                before = path.read_bytes()
                code, stderr = self.export_code(path)
                self.assertEqual(code, 2)
                self.assertIn(label, stderr)
                self.assertEqual(path.read_bytes(), before)

    def test_export_refuses_missing_recorded_input_and_output_paths(self):
        missing_input = "src/missing-input.txt"
        missing_output = "proof/missing-output.json"
        hashes = dict(self.record["input_hashes"])
        hashes[missing_input] = "sha256:" + "1" * 64
        hashes["nested/new/missing.txt"] = "sha256:" + "4" * 64
        self.make_record(
            input_hashes=hashes,
            outputs=[
                {
                    "path": missing_output,
                    "sha256": "sha256:" + "2" * 64,
                }
            ],
        )
        for label, path in (
            ("recorded input", self.workspace / missing_input),
            ("recorded output", self.run_dir / missing_output),
            (
                "recorded input directory prefix",
                self.workspace / missing_input / "export.json",
            ),
            (
                "recorded input ancestor",
                self.workspace / "nested",
            ),
        ):
            with self.subTest(label=label):
                code, stderr = self.export_code(path)
                self.assertEqual(code, 2)
                self.assertIn(
                    "recorded input" if label.startswith("recorded input") else label,
                    stderr,
                )
                self.assertFalse((self.workspace / missing_input).exists())
                self.assertFalse((self.run_dir / missing_output).exists())
                self.assertFalse((self.workspace / "nested").exists())

    def test_export_resolves_aliases_and_symlinks_to_recorded_evidence(self):
        self.make_record(
            input_hashes={
                **self.record["input_hashes"],
                "src/missing-input.txt": "sha256:" + "3" * 64,
            }
        )
        alias = self.workspace / "src/../src/input.txt"
        link = Path(self._tmp.name) / "input-link.txt"
        link.symlink_to(self.workspace / "src/input.txt")
        linked_dir = Path(self._tmp.name) / "src-link"
        linked_dir.symlink_to(self.workspace / "src")
        missing_via_link = linked_dir / "missing-input.txt"

        for label, path in (
            ("dot-dot alias", alias),
            ("file symlink", link),
            ("symlinked parent for a missing input", missing_via_link),
        ):
            with self.subTest(label=label):
                code, stderr = self.export_code(path)
                self.assertEqual(code, 2)
                self.assertIn("recorded input", stderr)
                self.assertEqual(
                    (self.workspace / "src/input.txt").read_text(),
                    "matching input\n",
                )
                self.assertFalse((self.workspace / "src/missing-input.txt").exists())

    def test_export_refuses_evidence_under_an_absolute_custom_root(self):
        custom_run = Path(self._tmp.name) / "custom-runs" / "run-custom"
        self.make_record(run_root_text=str(custom_run), run_dir=custom_run)
        external_input = Path(self._tmp.name) / "external-input.txt"
        external_input.write_text("external evidence\n")
        hashes = dict(self.record["input_hashes"])
        hashes[str(external_input)] = _sha(external_input)
        self.make_record(
            run_root_text=str(custom_run),
            run_dir=custom_run,
            input_hashes=hashes,
        )
        document = verifier_run_export.export_run(self.workspace, custom_run)
        self.assertEqual(document["run_root"], str(custom_run))

        with contextlib.redirect_stderr(io.StringIO()):
            for label, path in (
                ("custom-root output", custom_run / "proof/proof.json"),
                ("absolute external input", external_input),
            ):
                with self.subTest(label=label):
                    before = path.read_bytes()
                    code = verifier_run_export.main(
                        [
                            "export",
                            "--workspace",
                            str(self.workspace),
                            "--run",
                            str(custom_run),
                            "--out",
                            str(path),
                        ]
                    )
                    self.assertEqual(code, 2)
                    self.assertEqual(path.read_bytes(), before)

    def test_safe_export_creates_a_new_file_and_never_replaces_it(self):
        self.add_producer()
        before = {
            path.relative_to(self.workspace).as_posix(): path.read_bytes()
            for path in sorted(self.workspace.rglob("*"))
            if path.is_file()
        }
        destination = self.workspace / "exports/run-1.export.json"
        code, stderr = self.export_code(destination)
        self.assertEqual(code, 0, stderr)
        document = verifier_run_export.export_run(self.workspace, self.run_dir)
        self.assertEqual(
            json.loads(destination.read_text(encoding="utf-8")),
            document,
        )
        self.assertEqual(
            before,
            {
                path.relative_to(self.workspace).as_posix(): path.read_bytes()
                for path in sorted(self.workspace.rglob("*"))
                if path.is_file() and path != destination
            },
        )

        original = destination.read_bytes()
        code, stderr = self.export_code(destination)
        self.assertEqual(code, 2)
        self.assertIn("refusing to overwrite existing file", stderr)
        self.assertEqual(destination.read_bytes(), original)

    def test_a_racing_destination_is_refused_by_the_exclusive_create(self):
        destination = Path(self._tmp.name) / "race.json"
        destination.write_text("unrelated bytes\n")
        with patch("verifier_run_export.os.path.lexists", return_value=False):
            code, stderr = self.export_code(destination)
        self.assertEqual(code, 2)
        self.assertIn("refusing to overwrite existing file", stderr)
        self.assertEqual(destination.read_text(), "unrelated bytes\n")

    def test_the_ligature_cli_applies_the_same_output_policy(self):
        import pipeline

        before = (self.workspace / "src/input.txt").read_bytes()
        with contextlib.redirect_stderr(io.StringIO()) as stderr:
            code = pipeline.main(
                [
                    "--workspace",
                    str(self.workspace),
                    "export-verifier-run",
                    "--run",
                    str(self.run_dir),
                    "--out",
                    str(self.workspace / "src/input.txt"),
                ]
            )
        self.assertEqual(code, 2)
        self.assertIn("recorded input", stderr.getvalue())
        self.assertEqual((self.workspace / "src/input.txt").read_bytes(), before)

        destination = Path(self._tmp.name) / "pipeline-export.json"
        with contextlib.redirect_stdout(io.StringIO()):
            code = pipeline.main(
                [
                    "--workspace",
                    str(self.workspace),
                    "export-verifier-run",
                    "--run",
                    str(self.run_dir),
                    "--out",
                    str(destination),
                ]
            )
        self.assertEqual(code, 0)
        self.assertEqual(
            json.loads(destination.read_text(encoding="utf-8"))["run_id"], "run-1"
        )

    def test_check_exits_one_for_a_mismatch_and_two_for_an_invalid_export(self):
        _document, path = self.export_file()
        (self.workspace / "src/input.txt").write_text("changed\n")
        code = verifier_run_export.main(
            [
                "check",
                "--workspace",
                str(self.workspace),
                "--run",
                str(self.run_dir),
                "--expected",
                str(path),
            ]
        )
        self.assertEqual(code, 1)

        path.write_text("{not json")
        code = verifier_run_export.main(
            [
                "check",
                "--workspace",
                str(self.workspace),
                "--run",
                str(self.run_dir),
                "--expected",
                str(path),
            ]
        )
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
