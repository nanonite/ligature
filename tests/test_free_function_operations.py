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
import warnings
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from extract_c_static import (  # noqa: E402
    EXTRACTOR_VERSION,
    _concept_operations,
    callee_shape_index,
    compute_source_binding,
    extract_crate,
    rust_sources,
)
from gate_g18 import discover_declared_features  # noqa: E402
from validate_callsites import check_source_binding  # noqa: E402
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


class FreeFunctionReworkRegressionTest(unittest.TestCase):
    """The nine review findings on 83c4b20, each pinned to the smallest
    source shape that used to mis-bind, drop the edge, or report a stale
    source binding."""

    def _spec(
        self,
        path: Path,
        concept: str,
        rust_sig: str = "fn mask(crc: u32) -> u32",
    ) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "concept": concept,
                    "kind": "struct",
                    "cluster": "regression",
                    "english_description": "A free-function operation.",
                    "verifier": "kani",
                    "queries": [
                        {
                            "english": "mask",
                            "rust_sig": rust_sig,
                            "pure": True,
                            "witness_required": False,
                        }
                    ],
                }
            )
        )

    def _write(self, path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def _extract(self, crate: Path, workspace: Path, **kwargs) -> dict:
        return extract_crate(
            crate,
            workspace,
            report_id=crate.name,
            crate_dir=crate.relative_to(workspace).as_posix(),
            config_scope=CONFIG_SCOPE,
            **kwargs,
        )

    def test_explicit_specs_search_root_wins_over_an_ancestor_specs_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            shared = workspace / "shared" / "src" / "coding.rs"
            self._write(shared, "pub fn mask(crc: u32) -> u32 { crc }\n")
            crate = workspace / "crate_a"
            self._write(
                crate / "src" / "lib.rs",
                '#[path = "../../shared/src/coding.rs"]\n'
                "mod coding;\n"
                "pub struct A;\n"
                "impl A { pub fn f(&self) -> u32 { coding::mask(1) } }\n",
            )
            self._spec(workspace / "specs" / "alpha.json", "Alpha")
            self._spec(workspace / "specs" / "beta.json", "Beta")
            self._spec(workspace / "config" / "specs" / "alpha.json", "Alpha")

            report = self._extract(
                crate, workspace, specs_search_root=workspace / "config" / "specs"
            )

            self.assertEqual(
                [site["callee"] for site in report["callsites"]],
                [{"concept": "Alpha", "method": "mask"}],
            )
            self.assertEqual(report["attribution_scope"]["out_of_scope_call_sites"], 0)

    def test_a_same_named_function_in_another_module_does_not_unbind_the_operation(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "crate"
            self._write(
                crate / "src" / "lib.rs",
                "pub fn mask(crc: u32) -> u32 { crc }\n"
                "pub mod util;\n"
                "pub struct A;\n"
                "impl A { pub fn root_call(&self) -> u32 { mask(1) } }\n",
            )
            self._write(
                crate / "src" / "util.rs",
                "pub fn mask(crc: u32) -> u32 { crc + 1 }\n",
            )
            self._spec(crate / "specs" / "codec.json", "Codec")

            report = self._extract(crate, workspace)

            self.assertEqual(
                [site["callee"] for site in report["callsites"]],
                [{"concept": "Codec", "method": "mask"}],
            )
            self.assertEqual(report["callsite_coverage"]["resolved"], 1)
            self.assertEqual(report["attribution_scope"]["out_of_scope_call_sites"], 0)

    def test_qualified_calls_through_angle_brackets_are_not_free_function_bindings(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "crate"
            self._write(
                crate / "src" / "lib.rs",
                "pub fn mask(crc: u32) -> u32 { crc }\n"
                "pub trait Codec {}\n"
                "pub struct A;\n"
                "impl A {\n"
                "    pub fn qualified(&self, x: u32) -> u32 { <Self as Codec>::mask(x) }\n"
                "    pub fn turbofish(&self, x: u32) -> u32 { A::<u32>::mask(x) }\n"
                "}\n",
            )
            self._spec(crate / "specs" / "codec.json", "Codec")

            report = self._extract(crate, workspace)

            self.assertEqual(report["callsites"], [])
            self.assertEqual(report["attribution_scope"]["out_of_scope_call_sites"], 2)

    def test_a_local_helper_shadows_a_glob_imported_root_operation(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "crate"
            self._write(
                crate / "src" / "lib.rs",
                "pub fn mask(crc: u32) -> u32 { crc }\n"
                "pub struct A;\n"
                "impl A { pub fn root_call(&self) -> u32 { mask(1) } }\n"
                "mod tests {\n"
                "    use super::*;\n"
                "    pub struct T;\n"
                "    fn mask(crc: u32) -> u32 { crc + 1 }\n"
                "    impl T { pub fn local_call(&self) -> u32 { mask(1) } }\n"
                "}\n",
            )
            self._spec(crate / "specs" / "codec.json", "Codec")

            report = self._extract(crate, workspace)

            self.assertEqual(
                [(site["source"]["symbol"], site["callee"]) for site in report["callsites"]],
                [("A::root_call", {"concept": "Codec", "method": "mask"})],
            )

    def test_a_nested_module_cannot_reach_an_unimported_root_function(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "crate"
            self._write(
                crate / "src" / "lib.rs",
                "pub fn mask(crc: u32) -> u32 { crc }\n"
                "pub struct A;\n"
                "impl A { pub fn root_call(&self) -> u32 { mask(1) } }\n"
                "mod inner {\n"
                "    pub struct I;\n"
                "    impl I { pub fn nested_call(&self) -> u32 { mask(1) } }\n"
                "}\n",
            )
            self._spec(crate / "specs" / "codec.json", "Codec")

            report = self._extract(crate, workspace)

            self.assertEqual(
                [site["source"]["symbol"] for site in report["callsites"]],
                ["A::root_call"],
            )
            self.assertEqual(report["attribution_scope"]["out_of_scope_call_sites"], 1)

    def test_a_symlinked_crate_extracts_and_validates_with_one_source_binding(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            real = workspace / "real" / "crate"
            self._write(
                real / "src" / "lib.rs",
                "pub struct A;\nimpl A { pub fn f(&self) -> u32 { 1 } }\n",
            )
            link = workspace / "link"
            link.symlink_to(real, target_is_directory=True)

            report = extract_crate(
                link, workspace, "link", "real/crate", CONFIG_SCOPE
            )
            expected = compute_source_binding(
                real, "real/crate", CONFIG_SCOPE, workspace=workspace
            )

            self.assertEqual(report["source_binding"], expected)
            self.assertEqual(
                check_source_binding(workspace / "report.json", report, workspace), []
            )
            self.assertIn("A", report["attribution_scope"]["local_concepts"])

    def test_glob_imports_keep_every_base_and_star_inside_braces(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "crate"
            self._write(
                crate / "src" / "lib.rs",
                "mod one;\n"
                "mod two;\n"
                "use crate::two::*;\n"
                "use crate::one::{helper, *};\n"
                "pub struct A;\n"
                "impl A { pub fn f(&self) -> u32 { mask(1) } }\n",
            )
            self._write(
                crate / "src" / "one.rs",
                "pub fn helper() {}\npub fn mask(crc: u32) -> u32 { crc }\n",
            )
            self._write(crate / "src" / "two.rs", "pub fn other() {}\n")
            self._spec(crate / "specs" / "codec.json", "Codec")

            report = self._extract(crate, workspace)

            self.assertEqual(
                [site["callee"] for site in report["callsites"]],
                [{"concept": "Codec", "method": "mask"}],
            )

    def test_a_generic_free_function_signature_still_names_the_operation(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "crate"
            self._write(
                crate / "src" / "lib.rs",
                "pub fn mask<T: Copy>(x: T) -> T { x }\n"
                "pub struct A;\n"
                "impl A { pub fn f(&self) -> u32 { mask(1) } }\n",
            )
            self._spec(
                crate / "specs" / "codec.json",
                "Codec",
                rust_sig="fn mask<T: Copy>(x: T) -> T",
            )

            report = self._extract(crate, workspace)

            self.assertEqual(
                [site["callee"] for site in report["callsites"]],
                [{"concept": "Codec", "method": "mask"}],
            )

    def test_a_module_child_of_an_inline_module_resolves_under_its_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "crate"
            self._write(
                crate / "src" / "lib.rs",
                "pub mod outer {\n    pub mod inner;\n}\n"
                "pub struct A;\n"
                "impl A { pub fn f(&self) -> u32 { outer::inner::mask(1) } }\n",
            )
            self._write(
                crate / "src" / "outer" / "inner.rs",
                "pub fn mask(crc: u32) -> u32 { crc }\n",
            )
            self._spec(crate / "specs" / "codec.json", "Codec")

            report = self._extract(crate, workspace)

            self.assertEqual(
                [site["callee"] for site in report["callsites"]],
                [{"concept": "Codec", "method": "mask"}],
            )
            self.assertTrue(
                any(
                    path.name == "inner.rs"
                    for path in rust_sources(crate, workspace)
                )
            )

    def test_commented_or_quoted_path_attributes_and_outside_targets_are_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            workspace = base / "workspace"
            crate = workspace / "crate"
            (base / "outside.rs").write_text("pub fn mask(crc: u32) -> u32 { crc }\n")
            self._write(
                workspace / "evil.rs",
                "pub fn mask(crc: u32) -> u32 { crc }\n",
            )
            self._write(
                crate / "src" / "lib.rs",
                "// #[path = \"../../evil.rs\"]\n"
                "// mod evil;\n"
                "/* #[path = \"../../outside.rs\"] mod outside; */\n"
                "const S: &str = \"#[path = \\\"../../evil.rs\\\"] mod evil;\";\n"
                "#[path = \"../../outside.rs\"]\n"
                "mod outside;\n"
                "pub struct A;\n",
            )
            self._spec(crate / "specs" / "codec.json", "Codec")

            sources = rust_sources(crate, workspace)

            self.assertEqual([path.name for path in sources], ["lib.rs"])
            self.assertNotIn(base / "outside.rs", [path for path in sources])

    def test_a_path_attribute_must_be_followed_by_a_mod_item(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "crate"
            self._write(
                workspace / "decoy.rs",
                "pub fn mask(crc: u32) -> u32 { crc }\n",
            )
            self._write(
                crate / "src" / "lib.rs",
                "#[path = \"../../decoy.rs\"]\n"
                "pub fn unrelated() {}\n"
                "pub struct A;\n",
            )
            self._spec(crate / "specs" / "codec.json", "Codec")

            sources = rust_sources(crate, workspace)

            self.assertEqual([path.name for path in sources], ["lib.rs"])


class FreeFunctionReworkRoundTwoTest(unittest.TestCase):
    """The round-two review findings on 2e4e0bb: one shared implementation
    for `#[path]` modules across extraction and G1b, the visibility and
    comment/workspace holes that implementation closes, closure-arrow
    generics, nearest-level explicit specs search, and the 0.4.1 bump."""

    def _spec(
        self,
        path: Path,
        concept: str,
        rust_sig: str = "fn mask(crc: u32) -> u32",
    ) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "concept": concept,
                    "kind": "struct",
                    "cluster": "regression",
                    "english_description": "A free-function operation.",
                    "verifier": "kani",
                    "queries": [
                        {
                            "english": "mask",
                            "rust_sig": rust_sig,
                            "pure": True,
                            "witness_required": False,
                        }
                    ],
                }
            )
        )

    def _write(self, path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def _extract(self, crate: Path, workspace: Path, **kwargs) -> dict:
        return extract_crate(
            crate,
            workspace,
            report_id=crate.name,
            crate_dir=crate.relative_to(workspace).as_posix(),
            config_scope=CONFIG_SCOPE,
            **kwargs,
        )

    def test_public_and_restricted_path_modules_are_followed_by_extraction_and_g1b(self):
        for visibility in ("pub", "pub(crate)"):
            with self.subTest(visibility=visibility), tempfile.TemporaryDirectory() as tmp:
                workspace = Path(tmp)
                self._write(
                    workspace / "shared" / "coding.rs",
                    "pub fn mask(crc: u32) -> u32 { crc }\n",
                )
                crate = workspace / "crate"
                self._write(
                    crate / "src" / "lib.rs",
                    '#[path = "../../shared/coding.rs"]\n'
                    f"{visibility} mod coding;\n"
                    "pub struct A;\n"
                    "impl A { pub fn f(&self) -> u32 { coding::mask(1) } }\n",
                )
                self._spec(crate / "specs" / "codec.json", "Codec")

                report = self._extract(crate, workspace)

                self.assertEqual(
                    [site["callee"] for site in report["callsites"]],
                    [{"concept": "Codec", "method": "mask"}],
                )
                self.assertIn(
                    "coding.rs", [path.name for path in rust_sources(crate, workspace)]
                )
                self.assertEqual(report["source_binding"]["file_count"], 2)
                self.assertEqual(
                    check_source_binding(workspace / "report.json", report, workspace),
                    [],
                )

    def test_a_commented_path_attribute_and_an_outside_target_do_not_reach_the_module_walk(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            workspace = base / "workspace"
            crate = workspace / "crate"
            self._write(
                workspace / "shared.rs",
                "pub fn mask(crc: u32) -> u32 { crc }\n",
            )
            self._write(
                base / "outside.rs",
                "pub fn outside_op(crc: u32) -> u32 { crc }\n",
            )
            self._write(
                crate / "src" / "lib.rs",
                "// #[path = \"../../../workspace/shared.rs\"]\n"
                "mod local;\n"
                "#[path = \"../../../outside.rs\"]\n"
                "mod outside;\n"
                "pub struct A;\n"
                "impl A {\n"
                "    pub fn local_call(&self) -> u32 { local::local_op(1) }\n"
                "    pub fn outside_call(&self) -> u32 { outside::outside_op(1) }\n"
                "}\n",
            )
            self._write(
                crate / "src" / "local.rs",
                "pub fn local_op(crc: u32) -> u32 { crc }\n",
            )
            self._spec(crate / "specs" / "local.json", "Local", "fn local_op(crc: u32) -> u32")
            self._spec(crate / "specs" / "outside.json", "Outside", "fn outside_op(crc: u32) -> u32")

            report = self._extract(crate, workspace)

            self.assertEqual(
                [site["callee"] for site in report["callsites"]],
                [{"concept": "Local", "method": "local_op"}],
            )
            self.assertIn("local.rs", [path.name for path in rust_sources(crate, workspace)])
            self.assertNotIn(
                "outside.rs", [path.name for path in rust_sources(crate, workspace)]
            )
            self.assertNotIn(
                "shared.rs", [path.name for path in rust_sources(crate, workspace)]
            )
            self.assertEqual(report["attribution_scope"]["out_of_scope_call_sites"], 1)
            self.assertEqual(
                check_source_binding(workspace / "report.json", report, workspace),
                [],
            )

    def test_a_closure_return_arrow_in_a_generic_bound_still_binds(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "crate"
            signature = "fn apply<F: Fn(u32) -> u32>(f: F, x: u32) -> u32"
            self._write(
                crate / "src" / "lib.rs",
                f"pub {signature} {{ x }}\n"
                "pub struct A;\n"
                "impl A { pub fn f(&self) -> u32 { apply(|x| x, 1) } }\n",
            )
            self._spec(crate / "specs" / "apply.json", "Apply", signature)

            report = self._extract(crate, workspace)

            self.assertEqual(
                [site["callee"] for site in report["callsites"]],
                [{"concept": "Apply", "method": "apply"}],
            )

    def test_an_unparseable_signature_reports_a_diagnostic(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "crate"
            self._write(
                crate / "src" / "lib.rs",
                "pub fn mask(crc: u32) -> u32 { crc }\n"
                "pub struct A;\n"
                "impl A { pub fn f(&self) -> u32 { mask(1) } }\n",
            )
            self._spec(crate / "specs" / "codec.json", "Codec", "fn mask<T: Copy -> u32")

            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                report = self._extract(crate, workspace)

            self.assertTrue(
                any("unparseable rust_sig" in str(found.message) for found in caught),
                [str(found.message) for found in caught],
            )
            self.assertEqual(report["callsites"], [])

    def test_the_nearest_specs_level_wins_under_an_explicit_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "crate"
            self._write(
                crate / "src" / "lib.rs",
                "pub fn mask(crc: u32) -> u32 { crc }\n"
                "pub struct A;\n"
                "impl A { pub fn f(&self) -> u32 { mask(1) } }\n",
            )
            self._spec(crate / "specs" / "codec.json", "CrateCodec")
            self._spec(workspace / "specs" / "codec.json", "WorkspaceCodec")

            report = self._extract(crate, workspace, specs_search_root=workspace)

            self.assertEqual(
                [site["callee"] for site in report["callsites"]],
                [{"concept": "CrateCodec", "method": "mask"}],
            )

    def test_two_concepts_at_the_same_specs_level_stay_ambiguous(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "crate"
            self._write(
                crate / "src" / "lib.rs",
                "pub fn mask(crc: u32) -> u32 { crc }\n"
                "pub struct A;\n"
                "impl A { pub fn f(&self) -> u32 { mask(1) } }\n",
            )
            self._spec(workspace / "specs" / "alpha.json", "Alpha")
            self._spec(workspace / "specs" / "beta.json", "Beta")

            report = self._extract(crate, workspace, specs_search_root=workspace)

            self.assertEqual(report["callsites"], [])
            self.assertEqual(report["attribution_scope"]["out_of_scope_call_sites"], 1)

    def test_a_report_from_extractor_0_4_1_is_rejected_as_stale(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "crate"
            self._write(
                crate / "src" / "lib.rs",
                "pub struct A;\nimpl A { pub fn f(&self) -> u32 { 1 } }\n",
            )
            report = self._extract(crate, workspace)
            self.assertEqual(EXTRACTOR_VERSION, "0.4.11")
            report["coverage_scope"]["extractor_version"] = "0.4.1"

            found = check_source_binding(workspace / "report.json", report, workspace)

            self.assertTrue(
                any("different or unknown extractor version" in str(finding) for finding in found),
                [str(finding) for finding in found],
            )


class FreeFunctionReworkRoundThreeTest(unittest.TestCase):
    """The round-three review findings on 02ba41e (chainlink #261): the
    workspace bound is a `#[path]` rule only, specs shadow per operation,
    a skipped operation is recorded in the report, source discovery is the
    module walk, and an inline-module `#[path]` resolves under its module."""

    _spec = FreeFunctionReworkRoundTwoTest._spec
    _write = FreeFunctionReworkRoundTwoTest._write
    _extract = FreeFunctionReworkRoundTwoTest._extract

    CALLER = "pub struct A;\nimpl A { pub fn f(&self) -> u32 { %s } }\n"

    def test_a_symlinked_crate_keeps_its_ordinary_child_modules(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real = root / "real" / "crate"
            workspace = root / "ws"
            workspace.mkdir()
            self._write(
                real / "src" / "lib.rs",
                "pub mod coding;\n" + self.CALLER % "coding::mask(1)",
            )
            self._write(real / "src" / "coding.rs", "pub fn mask(crc: u32) -> u32 { crc }\n")
            (workspace / "crate").symlink_to(real, target_is_directory=True)
            self._spec(real / "specs" / "codec.json", "Codec")

            report = self._extract(workspace / "crate", workspace)

            self.assertEqual(
                [site["callee"] for site in report["callsites"]],
                [{"concept": "Codec", "method": "mask"}],
            )

    def test_a_farther_specs_level_keeps_operations_the_nearer_level_lacks(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "crate"
            self._write(
                crate / "src" / "lib.rs",
                "pub fn mask(crc: u32) -> u32 { crc }\n"
                "pub fn crc(x: u32) -> u32 { x }\n"
                + self.CALLER % "mask(1) + crc(2)",
            )
            self._spec(crate / "specs" / "codec.json", "Codec")
            self._spec(workspace / "specs" / "checksum.json", "Checksum", "fn crc(x: u32) -> u32")
            self._spec(workspace / "specs" / "wide.json", "Wide")

            report = self._extract(crate, workspace, specs_search_root=workspace)

            self.assertEqual(
                sorted((s["callee"]["concept"], s["callee"]["method"]) for s in report["callsites"]),
                [("Checksum", "crc"), ("Codec", "mask")],
            )

    def test_a_skipped_operation_is_recorded_in_the_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "crate"
            self._write(
                crate / "src" / "lib.rs",
                "pub fn mask(crc: u32) -> u32 { crc }\n" + self.CALLER % "mask(1)",
            )
            self._spec(crate / "specs" / "codec.json", "Codec", "fn mask<T: Copy -> u32")
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                report = self._extract(crate, workspace)
            self.assertEqual(report["attribution_scope"]["skipped_concept_operations"], ["Codec.mask"])

            self._spec(crate / "specs" / "codec.json", "Codec")
            clean = self._extract(crate, workspace)
            self.assertNotIn("skipped_concept_operations", clean["attribution_scope"])

    def test_a_path_in_an_unreachable_file_adds_nothing_to_the_source_set(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "crate"
            self._write(crate / "src" / "lib.rs", self.CALLER % "1")
            self._write(
                crate / "src" / "old.rs",
                '#[path = "../../shared/x.rs"]\nmod x;\n',
            )
            self._write(workspace / "shared" / "x.rs", "pub fn mask(crc: u32) -> u32 { crc }\n")

            sources = {p.name for p in rust_sources(crate, workspace)}
            report = self._extract(crate, workspace)

            self.assertNotIn("x.rs", sources)
            self.assertEqual(sources, {"lib.rs", "old.rs"})
            self.assertEqual(report["callsites"], [])

    def test_an_inline_module_path_attribute_resolves_under_the_inline_module(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "crate"
            self._write(
                crate / "src" / "lib.rs",
                'pub mod outer { #[path = "x.rs"] pub mod x; }\n'
                + self.CALLER % "outer::x::mask(1)",
            )
            self._write(
                crate / "src" / "outer" / "x.rs", "pub fn mask(crc: u32) -> u32 { crc }\n"
            )
            self._write(crate / "src" / "x.rs", "pub fn other() {}\n")
            self._spec(crate / "specs" / "codec.json", "Codec")

            report = self._extract(crate, workspace)

            self.assertEqual(
                [s["callee"] for s in report["callsites"]],
                [{"concept": "Codec", "method": "mask"}],
            )


class FreeFunctionReworkRoundFourTest(unittest.TestCase):
    """The round-four review findings on a09a037 (chainlink #262): score
    specs before de-duplicating, shadow by every declaration of a name,
    walk bin and custom-root sources, thread the workspace through G1b, and
    resolve a `#[path]` module's own children as a mod-rs file."""

    _spec = FreeFunctionReworkRoundTwoTest._spec
    _write = FreeFunctionReworkRoundTwoTest._write
    _extract = FreeFunctionReworkRoundTwoTest._extract

    CALLER = "pub struct A;\nimpl A { pub fn f(&self) -> u32 { %s } }\n"

    def test_a_farther_duplicate_spec_cannot_shadow_a_nearer_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "zcrate"
            self._write(
                crate / "src" / "lib.rs",
                "pub fn mask(crc: u32) -> u32 { crc }\n" + self.CALLER % "mask(1)",
            )
            # The far duplicates sort before the nearer crate spec, so a
            # de-dupe that runs before scoring would keep the far Codec and
            # then let it tie with Checksum.
            self._spec(crate / "specs" / "codec.json", "Codec")
            self._spec(workspace / "specs" / "codec.json", "Codec")
            self._spec(workspace / "specs" / "checksum.json", "Checksum")

            report = self._extract(crate, workspace, specs_search_root=workspace)

            self.assertEqual(
                [site["callee"] for site in report["callsites"]],
                [{"concept": "Codec", "method": "mask"}],
            )

    def test_a_nearer_method_declaration_shadows_a_farther_free_function(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "crate"
            self._write(
                crate / "src" / "lib.rs",
                "pub fn mask(crc: u32) -> u32 { crc }\n" + self.CALLER % "mask(1)",
            )
            # The nearest declaration of `mask` is a method, so the farther
            # receiverless Wide.mask must not bind the free call.
            self._spec(crate / "specs" / "codec.json", "Codec", "fn mask(&self, crc: u32) -> u32")
            self._spec(workspace / "specs" / "wide.json", "Wide")

            report = self._extract(crate, workspace, specs_search_root=workspace)

            self.assertEqual(report["callsites"], [])
            self.assertEqual(report["attribution_scope"]["out_of_scope_call_sites"], 1)

    def test_a_bin_only_crate_follows_its_path_modules_into_sources_and_g1b(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "crate"
            self._write(
                crate / "src" / "bin" / "tool.rs",
                '#[path = "../../../shared/codec.rs"]\n'
                "pub mod codec;\n"
                + self.CALLER % "codec::mask(1)",
            )
            self._write(
                workspace / "shared" / "codec.rs",
                "pub fn mask(crc: u32) -> u32 { crc }\n",
            )
            self._spec(crate / "specs" / "codec.json", "Codec")

            sources = {path.resolve() for path in rust_sources(crate, workspace)}
            report = self._extract(crate, workspace)

            self.assertIn((workspace / "shared" / "codec.rs").resolve(), sources)
            self.assertEqual(report["source_binding"]["file_count"], 2)
            self.assertEqual(
                [site["callee"] for site in report["callsites"]],
                [{"concept": "Codec", "method": "mask"}],
            )
            self.assertEqual(
                check_source_binding(workspace / "report.json", report, workspace),
                [],
            )

    def test_an_outside_workspace_path_is_excluded_from_extraction_and_g1b(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            workspace = base / "workspace"
            crate = workspace / "crate"
            self._write(
                base / "outside.rs",
                "pub struct Outside;\n"
                "impl Outside { pub fn mask(&self) -> u32 { 1 } }\n",
            )
            self._write(
                crate / "src" / "lib.rs",
                '#[path = "../../../outside.rs"]\n'
                "pub mod outside;\n"
                "pub struct A;\n"
                "impl A { pub fn f(&self) -> u32 { 1 } }\n",
            )

            sources = {path.resolve() for path in rust_sources(crate, workspace)}
            report = self._extract(crate, workspace)
            index = callee_shape_index(crate, workspace)

            self.assertNotIn((base / "outside.rs").resolve(), sources)
            self.assertNotIn("Outside", report["attribution_scope"]["local_concepts"])
            self.assertNotIn(("Outside", "mask"), index)

    def test_a_path_module_file_resolves_its_children_beside_itself(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "crate"
            self._write(
                crate / "src" / "lib.rs",
                '#[path = "../../shared/codec.rs"]\n'
                "pub mod codec;\n"
                + self.CALLER % "codec::mask(1)",
            )
            self._write(
                workspace / "shared" / "codec.rs",
                "pub mod inner;\n"
                "pub fn mask(crc: u32) -> u32 { crc }\n",
            )
            self._write(
                workspace / "shared" / "inner.rs",
                "pub fn helper(x: u32) -> u32 { x }\n",
            )
            # The non-mod-rs child location must not win.
            self._write(
                workspace / "shared" / "codec" / "inner.rs",
                "pub fn wrong(x: u32) -> u32 { x }\n",
            )
            self._spec(crate / "specs" / "codec.json", "Codec")

            sources = {path.resolve() for path in rust_sources(crate, workspace)}
            report = self._extract(crate, workspace)

            self.assertIn((workspace / "shared" / "inner.rs").resolve(), sources)
            self.assertNotIn(
                (workspace / "shared" / "codec" / "inner.rs").resolve(), sources
            )
            self.assertEqual(
                [site["callee"] for site in report["callsites"]],
                [{"concept": "Codec", "method": "mask"}],
            )


class FreeFunctionReworkRoundFiveTest(unittest.TestCase):
    """The round-five review findings on 4351212 (chainlink #264): a score
    tie between duplicate declarations prefers the bindable one, and the
    unparseable-signature diagnostics describe only the declaration that
    survives de-duplication and shadowing."""

    _spec = FreeFunctionReworkRoundTwoTest._spec
    _write = FreeFunctionReworkRoundTwoTest._write
    _extract = FreeFunctionReworkRoundTwoTest._extract

    CALLER = "pub struct A;\nimpl A { pub fn f(&self) -> u32 { %s } }\n"
    MASK = "pub fn mask(crc: u32) -> u32 { crc }\n"

    def _command_spec(self, path: Path, concept: str, rust_sig: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "concept": concept,
                    "kind": "struct",
                    "cluster": "regression",
                    "english_description": "A command operation.",
                    "verifier": "kani",
                    "commands": [
                        {
                            "english": "mask",
                            "rust_sig": rust_sig,
                            "witness_required": False,
                        }
                    ],
                }
            )
        )

    def test_a_score_tie_prefers_the_bindable_declaration(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "crate"
            self._write(crate / "src" / "lib.rs", self.MASK + self.CALLER % "mask(1)")
            # The command sorts first and ties on score, so a first-wins
            # de-dupe would keep the `&self` declaration and drop the query.
            self._command_spec(
                crate / "specs" / "a_command.json",
                "Codec",
                "fn mask(&self, crc: u32) -> u32",
            )
            self._spec(crate / "specs" / "b_query.json", "Codec")

            report = self._extract(crate, workspace)

            self.assertEqual(
                [site["callee"] for site in report["callsites"]],
                [{"concept": "Codec", "method": "mask"}],
            )
            self.assertNotIn(
                "skipped_concept_operations", report["attribution_scope"]
            )

    def test_a_farther_unparseable_duplicate_is_not_reported_as_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "crate"
            self._write(crate / "src" / "lib.rs", self.MASK + self.CALLER % "mask(1)")
            self._spec(crate / "specs" / "codec.json", "Codec")
            # The farther, unparseable copy loses to the nearer one, so it
            # must not warn or appear in skipped_concept_operations.
            self._spec(
                workspace / "specs" / "codec.json",
                "Codec",
                "fn mask<T: Copy -> u32",
            )

            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                report = self._extract(crate, workspace, specs_search_root=workspace)

            self.assertFalse(
                any("unparseable rust_sig" in str(found.message) for found in caught),
                [str(found.message) for found in caught],
            )
            self.assertNotIn(
                "skipped_concept_operations", report["attribution_scope"]
            )
            self.assertEqual(
                [site["callee"] for site in report["callsites"]],
                [{"concept": "Codec", "method": "mask"}],
            )

    def test_a_nearer_unparseable_signature_shadows_a_farther_receiverless_function(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "crate"
            self._write(crate / "src" / "lib.rs", self.MASK + self.CALLER % "mask(1)")
            # The nearest declaration of `mask` cannot parse, so the farther
            # receiverless Wide.mask must not bind; the surviving unparseable
            # declaration is still reported once as skipped.
            self._spec(
                crate / "specs" / "codec.json",
                "Codec",
                "fn mask<T: Copy -> u32",
            )
            self._spec(workspace / "specs" / "wide.json", "Wide")

            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                report = self._extract(crate, workspace, specs_search_root=workspace)

            self.assertEqual(report["callsites"], [])
            self.assertEqual(report["attribution_scope"]["out_of_scope_call_sites"], 1)
            self.assertEqual(
                report["attribution_scope"]["skipped_concept_operations"],
                ["Codec.mask"],
            )
            messages = [
                str(found.message)
                for found in caught
                if "unparseable rust_sig" in str(found.message)
            ]
            self.assertEqual(len(messages), 1, messages)

    def test_a_duplicate_unparseable_declaration_is_reported_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "crate"
            self._write(crate / "src" / "lib.rs", self.CALLER % "1")
            self._spec(crate / "specs" / "a_codec.json", "Codec", "fn mask<T: Copy -> u32")
            self._spec(crate / "specs" / "b_codec.json", "Codec", "fn mask<T: Copy -> u32")

            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                report = self._extract(crate, workspace)

            self.assertEqual(
                report["attribution_scope"]["skipped_concept_operations"],
                ["Codec.mask"],
            )
            messages = [
                str(found.message)
                for found in caught
                if "unparseable rust_sig" in str(found.message)
            ]
            self.assertEqual(len(messages), 1, messages)


class FreeFunctionTargetNamespaceTest(unittest.TestCase):
    """chainlink #263: free functions resolve inside the caller's own crate
    target (lib, each bin, or the synthetic no-entry-point target), never
    across them."""

    _spec = FreeFunctionReworkRoundTwoTest._spec
    _write = FreeFunctionReworkRoundTwoTest._write
    _extract = FreeFunctionReworkRoundTwoTest._extract

    MASK = "pub fn mask(crc: u32) -> u32 { crc }\n"
    CALLER = "pub struct A;\nimpl A { pub fn f(&self) -> u32 { %s } }\n"

    def _methods(self, report):
        return [(s["callee"]["concept"], s["callee"]["method"]) for s in report["callsites"]]

    def test_a_private_bin_helper_does_not_unbind_the_lib_operation(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "crate"
            self._write(crate / "src" / "lib.rs", self.MASK + self.CALLER % "mask(1)")
            self._write(crate / "src" / "bin" / "tool.rs", "fn mask(x: u32) -> u32 { x }\nfn main() {}\n")
            self._spec(crate / "specs" / "codec.json", "Codec")

            report = self._extract(crate, workspace)

            self.assertEqual(self._methods(report), [("Codec", "mask")])

    def test_a_bin_call_never_resolves_to_an_unimported_lib_function(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "crate"
            self._write(crate / "src" / "lib.rs", self.MASK)
            self._write(
                crate / "src" / "bin" / "tool.rs",
                "pub struct B;\nimpl B { pub fn g(&self) -> u32 { mask(1) } }\nfn main() {}\n",
            )
            self._spec(crate / "specs" / "codec.json", "Codec")

            report = self._extract(crate, workspace)

            self.assertEqual(report["callsites"], [])

    def test_two_bins_defining_the_same_helper_each_bind_their_own(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "crate"
            for name in ("a", "b"):
                self._write(
                    crate / "src" / "bin" / f"{name}.rs",
                    self.MASK + self.CALLER % "mask(1)" + "fn main() {}\n",
                )
            self._spec(crate / "specs" / "codec.json", "Codec")

            report = self._extract(crate, workspace)

            self.assertEqual(self._methods(report), [("Codec", "mask"), ("Codec", "mask")])

    def test_a_custom_lib_path_keeps_submodule_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "crate"
            self._write(crate / "core" / "lib.rs", "pub mod codec;\n" + self.CALLER % "codec::mask(1)")
            self._write(crate / "core" / "codec.rs", self.MASK)
            self._write(crate / "core" / "other.rs", self.MASK)
            self._spec(crate / "specs" / "codec.json", "Codec")

            report = self._extract(crate, workspace)

            self.assertEqual(self._methods(report), [("Codec", "mask")])

    def test_a_non_mod_rs_file_resolves_children_under_its_own_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "crate"
            self._write(
                crate / "src" / "lib.rs",
                "pub mod x;\n" + self.CALLER % "x::child::mask(1)",
            )
            self._write(crate / "src" / "x.rs", "pub mod child;\n")
            self._write(crate / "src" / "x" / "child.rs", self.MASK)
            self._spec(crate / "specs" / "codec.json", "Codec")

            report = self._extract(crate, workspace)

            self.assertEqual(self._methods(report), [("Codec", "mask")])


class FreeFunctionSharedFileTargetTest(unittest.TestCase):
    """chainlink #265: a file shared by several targets is walked once per
    target, a file no target reaches still resolves, and a no-entry-point
    crate splits per entry file."""

    _spec = FreeFunctionReworkRoundTwoTest._spec
    _write = FreeFunctionReworkRoundTwoTest._write
    _extract = FreeFunctionReworkRoundTwoTest._extract
    _methods = FreeFunctionTargetNamespaceTest._methods

    MASK = FreeFunctionTargetNamespaceTest.MASK
    CALLER = FreeFunctionTargetNamespaceTest.CALLER

    def test_a_module_shared_by_lib_and_main_binds_in_both_targets(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "crate"
            self._write(crate / "src" / "lib.rs", "pub mod util;\n")
            self._write(
                crate / "src" / "main.rs",
                "mod util;\n" + self.CALLER % "util::mask(1)" + "fn main() {}\n",
            )
            self._write(crate / "src" / "util.rs", self.MASK)
            self._spec(crate / "specs" / "codec.json", "Codec")

            report = self._extract(crate, workspace)

            self.assertEqual(self._methods(report), [("Codec", "mask")])

    def test_a_module_shared_by_a_bin_and_its_sibling_file_binds(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "crate"
            self._write(
                crate / "src" / "bin" / "foo.rs",
                "mod util;\n" + self.CALLER % "util::mask(1)" + "fn main() {}\n",
            )
            self._write(crate / "src" / "bin" / "util.rs", self.MASK)
            self._spec(crate / "specs" / "codec.json", "Codec")

            report = self._extract(crate, workspace)

            self.assertEqual(self._methods(report), [("Codec", "mask")])

    def test_an_unreached_file_is_reported_not_resolved(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "crate"
            self._write(crate / "src" / "lib.rs", self.MASK)
            self._write(crate / "src" / "extra.rs", self.CALLER % "crate::mask(1)")
            self._spec(crate / "specs" / "codec.json", "Codec")

            report = self._extract(crate, workspace)

            self.assertEqual(report["callsites"], [])
            self.assertEqual(
                report["attribution_scope"]["unreached_sources"], ["crate/src/extra.rs"]
            )

    def test_unreached_sources_is_absent_when_every_file_is_reached(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "crate"
            self._write(crate / "src" / "lib.rs", "pub mod util;\n")
            self._write(crate / "src" / "util.rs", self.MASK)
            self._spec(crate / "specs" / "codec.json", "Codec")

            report = self._extract(crate, workspace)

            self.assertNotIn("unreached_sources", report["attribution_scope"])

    def test_a_second_entry_file_in_the_fallback_is_its_own_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "crate"
            self._write(
                crate / "core" / "lib.rs",
                "pub mod codec;\n" + self.CALLER % "codec::mask(1)",
            )
            self._write(crate / "core" / "codec.rs", self.MASK)
            self._write(crate / "tools" / "gen" / "main.rs", "fn main() {}\n")
            self._write(crate / "tools" / "gen" / "codec.rs", self.MASK)
            self._spec(crate / "specs" / "codec.json", "Codec")

            report = self._extract(crate, workspace)

            self.assertEqual(self._methods(report), [("Codec", "mask")])


class FreeFunctionRoundSevenTest(unittest.TestCase):
    """chainlink #266: same-directory fallback entries, target-relative
    modules for unreached files, no resolution for tests/examples, and a
    deterministic spec tie-break."""

    _spec = FreeFunctionReworkRoundTwoTest._spec
    _write = FreeFunctionReworkRoundTwoTest._write
    _extract = FreeFunctionReworkRoundTwoTest._extract
    _methods = FreeFunctionTargetNamespaceTest._methods

    MASK = FreeFunctionTargetNamespaceTest.MASK
    CALLER = FreeFunctionTargetNamespaceTest.CALLER

    def test_lib_and_main_in_one_fallback_directory_are_separate_targets(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "crate"
            self._write(crate / "core" / "lib.rs", self.MASK)
            self._write(
                crate / "core" / "main.rs",
                "fn mask(x: u32) -> u32 { x }\n" + self.CALLER % "mask(1)" + "fn main() {}\n",
            )
            self._spec(crate / "specs" / "codec.json", "Codec")

            report = self._extract(crate, workspace)

            self.assertEqual(self._methods(report), [("Codec", "mask")])

    def test_a_single_file_bin_does_not_claim_sibling_directories(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "crate"
            self._write(crate / "src" / "lib.rs", self.MASK)
            self._write(crate / "src" / "bin" / "foo.rs", "fn mask(x: u32) -> u32 { x }\nfn main() {}\n")
            self._write(crate / "src" / "bin" / "bar" / "util.rs", self.CALLER % "crate::mask(1)")
            self._spec(crate / "specs" / "codec.json", "Codec")

            report = self._extract(crate, workspace)

            self.assertEqual(report["callsites"], [])
            self.assertEqual(
                report["attribution_scope"]["unreached_sources"],
                ["crate/src/bin/bar/util.rs"],
            )

    def test_integration_tests_and_examples_are_not_resolved_against_the_lib(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "crate"
            self._write(crate / "src" / "lib.rs", self.MASK)
            self._write(crate / "tests" / "t.rs", self.CALLER % "crate::mask(1)")
            self._write(crate / "examples" / "e.rs", self.CALLER % "crate::mask(1)")
            self._spec(crate / "specs" / "codec.json", "Codec")

            report = self._extract(crate, workspace)

            self.assertEqual(report["callsites"], [])
            self.assertEqual(
                report["attribution_scope"]["unreached_sources"],
                ["crate/examples/e.rs", "crate/tests/t.rs"],
            )

    def test_a_no_entry_crate_leaves_tests_and_build_rs_unreached(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "crate"
            self._write(
                crate / "core" / "lib.rs",
                "pub mod codec;\n" + self.CALLER % "codec::mask(1)",
            )
            self._write(crate / "core" / "codec.rs", self.MASK)
            self._write(crate / "tests" / "t.rs", self.CALLER % "crate::mask(1)")
            self._write(crate / "build.rs", "fn main() {}\n")
            self._spec(crate / "specs" / "codec.json", "Codec")

            report = self._extract(crate, workspace)

            self.assertEqual(self._methods(report), [("Codec", "mask")])
            self.assertEqual(
                report["attribution_scope"]["unreached_sources"],
                ["crate/build.rs", "crate/tests/t.rs"],
            )

    def test_a_stray_mod_rs_in_a_fallback_base_is_not_the_root_module(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "crate"
            self._write(crate / "core" / "lib.rs", self.MASK + self.CALLER % "mask(1)")
            self._write(crate / "core" / "mod.rs", self.MASK)
            self._spec(crate / "specs" / "codec.json", "Codec")

            report = self._extract(crate, workspace)

            self.assertEqual(self._methods(report), [("Codec", "mask")])
            self.assertEqual(
                report["attribution_scope"]["unreached_sources"], ["crate/core/mod.rs"]
            )

    def test_equal_specs_tie_break_on_spec_path(self):
        winners = []
        for first, second in (("a.json", "b.json"), ("b.json", "a.json")):
            with tempfile.TemporaryDirectory() as tmp:
                workspace = Path(tmp)
                crate = workspace / "crate"
                self._write(crate / "src" / "lib.rs", self.MASK + self.CALLER % "mask(1)")
                # Same score, both bindable and parseable: only the path differs.
                self._spec(crate / "specs" / first, "Codec", "fn mask(crc: u32) -> u32")
                self._spec(crate / "specs" / second, "Codec", "fn mask(crc: u32) -> u32")
                operations = _concept_operations(crate, workspace, None)
                winners.append([Path(o.spec_path).name for o in operations])
        self.assertEqual(winners, [["a.json"], ["a.json"]])

    def test_a_parseable_spec_beats_an_unparseable_one_at_equal_score(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "crate"
            self._write(crate / "src" / "lib.rs", self.MASK + self.CALLER % "mask(1)")
            self._spec(crate / "specs" / "a.json", "Codec", "fn mask<T: Copy -> u32")
            self._spec(crate / "specs" / "b.json", "Codec", "fn mask(&self, crc: u32) -> u32")
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                report = self._extract(crate, workspace)
            self.assertEqual(caught, [])
            self.assertNotIn("skipped_concept_operations", report["attribution_scope"])

    def test_the_spec_tie_break_does_not_depend_on_file_order(self):
        reports = []
        for first, second in (("a.json", "b.json"), ("b.json", "a.json")):
            with tempfile.TemporaryDirectory() as tmp:
                workspace = Path(tmp)
                crate = workspace / "crate"
                self._write(crate / "src" / "lib.rs", self.MASK + self.CALLER % "mask(1)")
                self._spec(crate / "specs" / first, "Codec", "fn mask<T: Copy -> u32")
                self._spec(crate / "specs" / second, "Codec", "fn mask(&self, crc: u32) -> u32")
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    report = self._extract(crate, workspace)
                reports.append(
                    (
                        self._methods(report),
                        report["attribution_scope"].get("skipped_concept_operations"),
                    )
                )
        self.assertEqual(reports[0], reports[1])


class FreeFunctionRoundNineTest(unittest.TestCase):
    """chainlink #268: the no-entry-point fallback queues only entry files and
    lets the module walk place everything else, so an orphan and a stray
    `mod.rs` are unreached instead of being guessed into a target."""

    _spec = FreeFunctionReworkRoundTwoTest._spec
    _write = FreeFunctionReworkRoundTwoTest._write
    _extract = FreeFunctionReworkRoundTwoTest._extract
    _methods = FreeFunctionTargetNamespaceTest._methods

    MASK = FreeFunctionTargetNamespaceTest.MASK
    CALLER = FreeFunctionTargetNamespaceTest.CALLER

    def test_an_orphan_under_a_custom_lib_path_is_unbound_and_listed(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "crate"
            self._write(crate / "core" / "lib.rs", "pub mod codec;\n")
            self._write(crate / "core" / "codec.rs", self.MASK)
            # No `mod orphan;` declares this file, so no target walks it.
            self._write(
                crate / "core" / "orphan.rs", self.MASK + self.CALLER % "mask(1)"
            )
            self._spec(crate / "specs" / "codec.json", "Codec")

            report = self._extract(crate, workspace)

            self.assertEqual(report["callsites"], [])
            self.assertEqual(
                report["attribution_scope"]["unreached_sources"],
                ["crate/core/orphan.rs"],
            )

    def test_a_stray_mod_rs_outside_entry_directories_is_unreached(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "crate"
            self._write(crate / "core" / "lib.rs", self.MASK)
            # Neither `mod.rs` is declared by the entry file, and neither
            # directory holds an entry file of its own.
            self._write(crate / "mod.rs", self.MASK + self.CALLER % "mask(1)")
            self._write(
                crate / "legacy" / "mod.rs", self.MASK + self.CALLER % "mask(1)"
            )
            self._spec(crate / "specs" / "codec.json", "Codec")

            report = self._extract(crate, workspace)

            self.assertEqual(report["callsites"], [])
            self.assertEqual(
                report["attribution_scope"]["unreached_sources"],
                ["crate/legacy/mod.rs", "crate/mod.rs"],
            )

    def test_a_custom_cargo_lib_path_is_an_entry(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "crate"
            self._write(
                crate / "Cargo.toml",
                '[package]\nname = "c"\n[lib]\npath = "src/mylib.rs"\n',
            )
            self._write(crate / "src" / "mylib.rs", "mod codec;\n")
            self._write(
                crate / "src" / "codec.rs", self.MASK + self.CALLER % "mask(1)"
            )
            self._spec(crate / "specs" / "codec.json", "Codec")

            report = self._extract(crate, workspace)

            self.assertEqual(self._methods(report), [("Codec", "mask")])
            self.assertNotIn("unreached_sources", report["attribution_scope"])

    def test_entry_named_files_in_separate_crate_dirs_are_not_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "crate"
            self._write(crate / "core" / "lib.rs", self.MASK)
            for name in ("examples", "tests", "benches"):
                self._write(
                    crate / name / "demo" / "main.rs",
                    self.MASK + self.CALLER % "mask(1)",
                )
            self._spec(crate / "specs" / "codec.json", "Codec")

            report = self._extract(crate, workspace)

            self.assertEqual(report["callsites"], [])
            self.assertEqual(
                report["attribution_scope"]["unreached_sources"],
                [
                    "crate/benches/demo/main.rs",
                    "crate/examples/demo/main.rs",
                    "crate/tests/demo/main.rs",
                ],
            )

    def test_cargo_paths_add_entries_beside_standard_roots(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "crate"
            self._write(
                crate / "Cargo.toml",
                '[package]\nname = "c"\n[lib]\npath = "src/mylib.rs"\n',
            )
            self._write(crate / "src" / "main.rs", "fn main() {}\n")
            self._write(crate / "src" / "mylib.rs", "mod codec;\n")
            self._write(
                crate / "src" / "codec.rs", self.MASK + self.CALLER % "mask(1)"
            )
            self._spec(crate / "specs" / "codec.json", "Codec")

            report = self._extract(crate, workspace)

            self.assertEqual(self._methods(report), [("Codec", "mask")])

    def test_bad_cargo_paths_are_ignored(self):
        for body in (
            "not toml [[[",
            '[lib]\npath = "a\\u0000b"\n',
            '[lib]\npath = "../outside.rs"\n',
        ):
            with tempfile.TemporaryDirectory() as tmp:
                workspace = Path(tmp)
                crate = workspace / "crate"
                self._write(crate / "Cargo.toml", body)
                self._write(crate / "core" / "lib.rs", self.MASK + self.CALLER % "mask(1)")
                self._spec(crate / "specs" / "codec.json", "Codec")

                report = self._extract(crate, workspace)

                self.assertEqual(self._methods(report), [("Codec", "mask")], body)

    def test_nested_separate_crate_dirs_are_not_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "crate"
            self._write(crate / "core" / "lib.rs", self.MASK)
            self._write(
                crate / "core" / "examples" / "demo" / "main.rs",
                self.MASK + self.CALLER % "mask(1)",
            )
            self._spec(crate / "specs" / "codec.json", "Codec")

            report = self._extract(crate, workspace)

            self.assertEqual(report["callsites"], [])

    def test_a_member_in_a_directory_named_examples_is_an_entry(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "crate"
            self._write(
                crate / "crates" / "examples" / "src" / "lib.rs",
                self.MASK + self.CALLER % "mask(1)",
            )
            self._spec(crate / "specs" / "codec.json", "Codec")

            report = self._extract(crate, workspace)

            self.assertEqual(self._methods(report), [("Codec", "mask")])

    def test_a_cargo_bin_also_declared_as_a_lib_module_is_both(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "crate"
            self._write(
                crate / "Cargo.toml",
                '[[bin]]\nname = "cli"\npath = "src/cli.rs"\n',
            )
            self._write(crate / "src" / "lib.rs", "mod cli;\n")
            self._write(
                crate / "src" / "cli.rs", self.MASK + self.CALLER % "mask(1)"
            )
            self._spec(crate / "specs" / "codec.json", "Codec")

            report = self._extract(crate, workspace)

            self.assertEqual(self._methods(report), [("Codec", "mask")])
            self.assertNotIn("unreached_sources", report["attribution_scope"])

    def test_separate_crate_dirs_under_a_nested_member_are_not_entries(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "crate"
            self._write(crate / "member" / "Cargo.toml", "[package]\n")
            self._write(crate / "member" / "src" / "lib.rs", self.MASK)
            self._write(
                crate / "member" / "tests" / "t" / "main.rs",
                self.MASK + self.CALLER % "mask(1)",
            )
            self._spec(crate / "specs" / "codec.json", "Codec")

            report = self._extract(crate, workspace)

            self.assertEqual(report["callsites"], [])

    def test_a_non_utf8_cargo_toml_is_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "crate"
            crate.mkdir()
            (crate / "Cargo.toml").write_bytes(b"\xff\xfe[lib]\n")
            self._write(crate / "core" / "lib.rs", self.MASK + self.CALLER % "mask(1)")
            self._spec(crate / "specs" / "codec.json", "Codec")

            report = self._extract(crate, workspace)

            self.assertEqual(self._methods(report), [("Codec", "mask")])

    def test_a_symlink_loop_cargo_path_is_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "crate"
            crate.mkdir()
            (crate / "loop").symlink_to(crate / "loop")
            self._write(crate / "Cargo.toml", '[lib]\npath = "loop/lib.rs"\n')
            self._write(crate / "core" / "lib.rs", self.MASK + self.CALLER % "mask(1)")
            self._spec(crate / "specs" / "codec.json", "Codec")

            report = self._extract(crate, workspace)

            self.assertEqual(self._methods(report), [("Codec", "mask")])

    def test_a_crate_with_no_entry_file_has_no_targets(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            crate = workspace / "crate"
            # No lib.rs/main.rs anywhere: there is no target to walk anything.
            self._write(crate / "core" / "alpha.rs", self.MASK + self.CALLER % "mask(1)")
            self._write(crate / "core" / "beta.rs", self.MASK + self.CALLER % "mask(1)")
            self._spec(crate / "specs" / "codec.json", "Codec")

            report = self._extract(crate, workspace)

            self.assertEqual(report["callsites"], [])
            self.assertEqual(
                report["attribution_scope"]["unreached_sources"],
                ["crate/core/alpha.rs", "crate/core/beta.rs"],
            )

    def test_an_unreached_source_outside_the_workspace_matches_a_callsite_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "workspace"
            workspace.mkdir()
            crate = Path(tmp) / "checkout" / "crate"
            self._write(
                crate / "core" / "lib.rs",
                "pub mod codec;\n" + self.CALLER % "codec::mask(1)",
            )
            self._write(crate / "core" / "codec.rs", self.MASK)
            self._write(
                crate / "core" / "orphan.rs", self.MASK + self.CALLER % "mask(1)"
            )
            self._spec(crate / "specs" / "codec.json", "Codec")

            report = extract_crate(
                crate,
                workspace,
                report_id="crate",
                crate_dir="crate",
                config_scope=CONFIG_SCOPE,
            )

            # `_relative` returns an absolute path outside the workspace; the
            # unreached list uses the same form as callsite paths.
            self.assertEqual(
                report["callsites"][0]["source"]["path"],
                str((crate / "core" / "lib.rs").resolve()),
            )
            self.assertEqual(
                report["attribution_scope"]["unreached_sources"],
                [str((crate / "core" / "orphan.rs").resolve())],
            )


if __name__ == "__main__":
    unittest.main()
