"""Free-function concept operations (chainlink #259, port workspace #280).

Two halves are pinned here:

  * the schema extensions that make a module free function a first-class
    concept operation -- a receiverless pure query, a command-only concept,
    and witness/G18 references to a free-function query; and
  * the extractor binding calls to module free functions to their owning
    concept operation, including two owners sharing one source file through
    a ``#[path]`` module and the same-basename wrong-target control.
"""
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from extract_c_static import extract_crate, rust_sources  # noqa: E402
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
    """Gap 3 is closed: module free-function calls bind to concept operations.

    Both a direct `module::function` call and a bare call imported with
    `use` resolve to the owning concept operation. The two crates share one
    `#[path]` source file, so each report must carry its own source binding
    and its own caller identity rather than collapsing the owners together.
    The same-basename `wrong_target::mask` is a different source item and
    must never bind to `Codec.mask`.
    """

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

    def test_calls_to_shared_free_functions_bind_to_the_concept_operation(self):
        for crate in ("crate_a", "crate_b"):
            with self.subTest(crate=crate):
                report = self._extract(crate)
                self.assertEqual(
                    [site["callee"] for site in report["callsites"]],
                    [
                        {"concept": "Codec", "method": "mask"},
                        {"concept": "Codec", "method": "put_fixed32"},
                        {"concept": "Codec", "method": "put_fixed32"},
                    ],
                )
                self.assertEqual(report["callsite_coverage"]["discovered"], 3)
                self.assertEqual(report["callsite_coverage"]["resolved"], 3)
                self.assertEqual(report["callsite_coverage"]["unresolved"], 0)
                self.assertIn("Codec", report["attribution_scope"]["local_concepts"])
                # Only the wrong-target call remains outside C's domain.
                self.assertEqual(report["attribution_scope"]["out_of_scope_call_sites"], 1)
                for site in report["callsites"]:
                    # Binding the edge never lifts provider evidence across
                    # the boundary: the longer consumer input stays open.
                    self.assertEqual(site["callee_shape"], "general")
                    self.assertNotIn("callee_shape_evidence", site)

    def test_imported_use_calls_bind_without_a_qualifying_module_path(self):
        for crate, concept in (("crate_a", "Aead"), ("crate_b", "Block")):
            with self.subTest(crate=crate):
                report = self._extract(crate)
                imported = [
                    site for site in report["callsites"]
                    if site["source"]["symbol"] == f"{concept}::write_"
                    + ("tag" if crate == "crate_a" else "crc")
                    + "_imported"
                ]
                self.assertEqual(len(imported), 1)
                self.assertEqual(
                    imported[0]["callee"], {"concept": "Codec", "method": "put_fixed32"}
                )

    def test_two_owners_sharing_one_path_source_keep_their_own_identity(self):
        reports = {crate: self._extract(crate) for crate in ("crate_a", "crate_b")}
        for crate, report in reports.items():
            # The shared #[path] source is part of this owner's binding even
            # though it lives outside the crate directory.
            self.assertEqual(report["source_binding"]["file_count"], 2)
            self.assertTrue(
                any(
                    path.name == "coding.rs"
                    for path in rust_sources(self.fixture / crate)
                )
            )
        self.assertNotEqual(
            reports["crate_a"]["source_binding"]["digest"],
            reports["crate_b"]["source_binding"]["digest"],
        )
        self.assertTrue(
            all(site["callsite_id"].startswith("CS-AEAD-") for site in reports["crate_a"]["callsites"])
        )
        self.assertTrue(
            all(site["callsite_id"].startswith("CS-BLOCK-") for site in reports["crate_b"]["callsites"])
        )

    def test_the_same_basename_wrong_target_is_not_bound(self):
        wrong_callers = {"Aead::wrong_target_tag", "Block::wrong_target_crc"}
        for crate in ("crate_a", "crate_b"):
            with self.subTest(crate=crate):
                report = self._extract(crate)
                self.assertFalse(
                    any(site["source"]["symbol"] in wrong_callers for site in report["callsites"])
                )
                for site in report["callsites"]:
                    if site.get("callee") == {"concept": "Codec", "method": "mask"}:
                        self.assertNotIn(site["source"]["symbol"], wrong_callers)


class FreeFunctionOwnerIdentityTest(unittest.TestCase):
    """The shared file is one source, but each compiling owner binds its own
    concept operations rather than a sibling owner's declarations."""

    def _workspace(self, root: Path) -> None:
        shared = root / "shared"
        (shared / "src").mkdir(parents=True)
        (shared / "src" / "coding.rs").write_text(
            "pub fn mask(crc: u32) -> u32 { crc }\n"
        )
        for crate, concept, struct in (
            ("crate_a", "Alpha", "A"),
            ("crate_b", "Beta", "B"),
        ):
            (root / crate / "src").mkdir(parents=True)
            (root / crate / "src" / "lib.rs").write_text(
                '#[path = "../../shared/src/coding.rs"]\n'
                "mod coding;\n"
                f"pub struct {struct};\n"
                f"impl {struct} {{ pub fn f(&self) -> u32 {{ coding::mask(1) }} }}\n"
            )
            (root / crate / "specs").mkdir()
            (root / crate / "specs" / f"{concept.lower()}.json").write_text(
                json.dumps(
                    {
                        "schema_version": "1.0",
                        "concept": concept,
                        "kind": "struct",
                        "cluster": crate,
                        "english_description": "owner-local free operation",
                        "verifier": "kani",
                        "queries": [
                            {
                                "english": "mask",
                                "rust_sig": "fn mask(crc: u32) -> u32",
                                "pure": True,
                                "witness_required": False,
                            }
                        ],
                    }
                )
            )

    def test_each_owner_binds_its_own_operation_for_the_same_shared_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            self._workspace(workspace)
            reports = {}
            for crate, concept in (("crate_a", "Alpha"), ("crate_b", "Beta")):
                reports[crate] = extract_crate(
                    workspace / crate,
                    workspace,
                    report_id=crate,
                    crate_dir=crate,
                    config_scope=CONFIG_SCOPE,
                )
                self.assertEqual(
                    reports[crate]["callsites"][0]["callee"],
                    {"concept": concept, "method": "mask"},
                )
                self.assertEqual(reports[crate]["source_binding"]["file_count"], 2)
            self.assertNotEqual(
                reports["crate_a"]["source_binding"]["digest"],
                reports["crate_b"]["source_binding"]["digest"],
            )

    def test_an_import_alias_and_a_qualified_call_both_resolve(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            self._workspace(workspace)
            source = workspace / "crate_a" / "src" / "lib.rs"
            source.write_text(
                "use crate::coding::mask as m;\n"
                '#[path = "../../shared/src/coding.rs"]\n'
                "mod coding;\n"
                "pub struct A;\n"
                "impl A {\n"
                "    pub fn aliased(&self) -> u32 { m(1) }\n"
                "    pub fn globbed(&self) -> u32 { coding::mask(1) }\n"
                "}\n"
            )
            report = extract_crate(
                workspace / "crate_a", workspace, "crate_a", "crate_a", CONFIG_SCOPE
            )
            self.assertEqual(
                [site["callee"] for site in report["callsites"]],
                [
                    {"concept": "Alpha", "method": "mask"},
                    {"concept": "Alpha", "method": "mask"},
                ],
            )


if __name__ == "__main__":
    unittest.main()
