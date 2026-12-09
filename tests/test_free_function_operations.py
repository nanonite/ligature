"""Free-function concept operations (chainlink #259, port workspace #280).

Two halves are pinned here:

  * the schema extensions that make a module free function a first-class
    concept operation -- a receiverless pure query, a command-only concept,
    and witness/G18 references to a free-function query; and
  * the extractor's known remaining blind spot for calls *to* and *inside*
    free functions, including two owners sharing one source file through a
    ``#[path]`` module. That half is deliberately deferred (the issue allows
    extraction to land separately); the test records the exact current
    behaviour so the follow-up has a reproducible fixture rather than a
    prose report.
"""
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from extract_c_static import extract_crate  # noqa: E402
from gate_g18 import discover_declared_features  # noqa: E402
from validate_concept_spec import (  # noqa: E402
    load_draft_validator,
    validate_draft_data,
)
from validate_witness import resolve_query  # noqa: E402

FIXTURE = ROOT / "tests" / "fixtures" / "free_function_operations"
SPEC_PATH = FIXTURE / "specs" / "codec.json"
CONFIG_SCOPE = {"target": "x86_64-unknown-linux-gnu", "features": [], "cfg": []}


def codec_spec() -> dict:
    return json.loads(SPEC_PATH.read_text())


def findings(spec: dict, path: Path = SPEC_PATH) -> list[str]:
    return [
        str(finding)
        for finding in validate_draft_data(path, spec, load_draft_validator())
    ]


class FreeFunctionConceptSpecTest(unittest.TestCase):
    def test_a_free_function_query_and_caller_buffer_command_validate(self):
        self.assertEqual(findings(codec_spec()), [])

    def test_a_command_only_concept_needs_no_invented_receiver_query(self):
        for body in ({"queries": []}, {}):
            with self.subTest(body=body):
                spec = codec_spec()
                if body:
                    spec.update(body)
                else:
                    del spec["queries"]
                self.assertEqual(findings(spec), [])

    def test_a_concept_with_no_operations_is_still_refused(self):
        spec = codec_spec()
        spec["queries"] = []
        spec["commands"] = []
        messages = findings(spec)
        self.assertTrue(any(message.startswith("[G1a/error]") for message in messages))
        self.assertTrue(
            any("is not valid under any of the given schemas" in f for f in messages)
        )

    def test_a_mutable_receiver_is_still_not_a_query(self):
        spec = codec_spec()
        spec["queries"][0]["rust_sig"] = "fn mask(&mut self, crc: u32) -> u32"
        messages = findings(spec)
        self.assertTrue(any(message.startswith("[G1a/error]") for message in messages))
        self.assertTrue(any("does not match" in f for f in messages))

    def test_a_self_by_value_query_is_still_refused(self):
        spec = codec_spec()
        spec["queries"][0]["rust_sig"] = "fn mask(self, crc: u32) -> u32"
        self.assertTrue(findings(spec))

    def test_a_typed_self_by_value_query_is_still_refused(self):
        for sig in ("fn mask(self: Self) -> u32", "fn mask(self: Box<Self>, crc: u32) -> u32"):
            spec = codec_spec()
            spec["queries"][0]["rust_sig"] = sig
            self.assertTrue(findings(spec), sig)

    def test_a_binding_that_merely_starts_with_self_is_still_a_free_function(self):
        spec = codec_spec()
        spec["queries"][0]["rust_sig"] = "fn mask(self_crc: u32) -> u32"
        self.assertEqual(findings(spec), [])

    def test_existing_self_receiver_queries_are_unchanged(self):
        spec = codec_spec()
        spec["queries"][0]["rust_sig"] = "fn mask(&self, crc: u32) -> u32"
        self.assertEqual(findings(spec), [])


class FreeFunctionQueryReferenceTest(unittest.TestCase):
    def test_a_witness_query_resolves_a_free_function_by_its_embedded_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            search_root = Path(tmp)
            (search_root / "specs").mkdir()
            approved = codec_spec()
            approved["review"] = {"reviewer": "alice", "reviewed_at": "2026-12-08"}
            (search_root / "specs" / "codec.json").write_text(json.dumps(approved))
            status, candidate = resolve_query("Codec", "mask", search_root)
        self.assertEqual(status, "resolved")
        self.assertIsNotNone(candidate)
        self.assertIs(candidate["pure"], True)
        self.assertEqual(candidate["rust_sig"], "fn mask(crc: u32) -> u32")

    def test_g18_discovers_witness_required_on_a_free_function_query(self):
        self.assertEqual(
            discover_declared_features(FIXTURE),
            [("Codec", "mask", SPEC_PATH)],
        )


class FreeFunctionExtractionGapTest(unittest.TestCase):
    """Gap 3 reproduction: module free-function calls have no CS- ids yet."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmp.name) / "workspace"
        shutil.copytree(FIXTURE, self.workspace / "fixture")
        self.fixture = self.workspace / "fixture"

    def tearDown(self):
        self._tmp.cleanup()

    def _extract(self, crate: str) -> dict:
        return extract_crate(
            self.fixture / crate,
            self.workspace,
            report_id=f"rust_{crate}",
            crate_dir=f"fixture/{crate}",
            config_scope=CONFIG_SCOPE,
        )

    def test_calls_to_shared_free_functions_have_no_callsite_ids(self):
        for crate in ("crate_a", "crate_b"):
            with self.subTest(crate=crate):
                report = self._extract(crate)
                self.assertEqual(report["callsites"], [])
                self.assertEqual(report["attribution_scope"]["unattributed_call_sites"], 0)
                # Every free-function call in the fixture is still counted
                # as out of C's method-to-method domain, not invented as an
                # edge.
                self.assertGreaterEqual(
                    report["attribution_scope"]["out_of_scope_call_sites"], 3
                )

    def test_two_owners_sharing_one_path_source_do_not_collapse_identities(self):
        # The extractor hashes only files inside the crate root today, so
        # the shared #[path] source is not part of either report's binding.
        for crate in ("crate_a", "crate_b"):
            with self.subTest(crate=crate):
                report = self._extract(crate)
                self.assertEqual(report["source_binding"]["file_count"], 1)
                paths = {
                    site["source"]["path"]
                    for site in report["callsites"]
                }
                self.assertNotIn(
                    "fixture/shared/src/coding.rs",
                    paths,
                    "a shared free-function body cannot be a caller until extraction indexes it",
                )

    def test_the_same_basename_wrong_target_is_not_bound(self):
        wrong_callers = {"Aead::wrong_target_tag", "Block::wrong_target_crc"}
        for crate in ("crate_a", "crate_b"):
            with self.subTest(crate=crate):
                report = self._extract(crate)
                for site in report["callsites"]:
                    # Future-proof control: once extraction starts binding
                    # free functions, a legitimate `Codec.mask` edge may
                    # appear, but it must never originate from the
                    # same-basename wrong-target call.
                    if site.get("callee") == {"concept": "Codec", "method": "mask"}:
                        self.assertNotIn(site["source"]["symbol"], wrong_callers)


if __name__ == "__main__":
    unittest.main()
