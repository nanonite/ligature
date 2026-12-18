from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import input_domain_spec
from input_domain_spec import InputDomainSpecError

PREDICATE = {
    "language": "verus",
    "bindings": [
        {"name": "offset", "type": "usize"},
        {"name": "out_len", "type": "usize"},
    ],
    "expression": "0 < offset && offset <= out_len",
}


def _manifest(predicate=PREDICATE, *, binding=True, label="positive in-bounds copy"):
    assurance = {
        "required_claims": ["postcondition-holds"],
        "accepted_evidence_kinds": ["verus-deductive-check"],
        "minimum_scope": {"input_domain": label},
        "trust_policy": {"assumptions_allowed": []},
    }
    guarantee = {
        "obligation_id": "IncrementalCopySlow.C001",
        "required_assurance": assurance,
        "harness": "verus",
    }
    if predicate is not None:
        assurance["input_domain_predicate"] = predicate
    if binding and predicate is not None:
        guarantee["input_domain_spec"] = input_domain_spec.render_input_domain_spec(
            guarantee["obligation_id"], predicate
        ).as_manifest_binding()
    return {
        "work_package": "WP-SNAPPY-VERUS",
        "definition_of_done": {"provided_guarantees": [guarantee]},
    }


def test_rendering_is_deterministic_named_and_hashed():
    first = input_domain_spec.render_input_domain_spec(
        "IncrementalCopySlow.C001", PREDICATE
    )
    second = input_domain_spec.render_input_domain_spec(
        "IncrementalCopySlow.C001", dict(reversed(list(PREDICATE.items())))
    )

    assert first == second
    assert first.function == "input_domain_IncrementalCopySlow_C001"
    assert first.path == "ci/harness/input_domain_IncrementalCopySlow_C001.rs"
    assert first.sha256.startswith("sha256:")
    assert "pub open spec fn input_domain_IncrementalCopySlow_C001(" in first.source
    assert "    offset: usize,\n    out_len: usize,\n) -> bool {" in first.source
    assert "    0 < offset && offset <= out_len\n" in first.source
    assert "PREDICATE" not in first.source


def test_zero_binding_predicate_renders_a_parameterless_spec_fn():
    spec = input_domain_spec.render_input_domain_spec(
        "Queue.C007",
        {"language": "verus", "bindings": [], "expression": "true"},
    )
    assert "pub open spec fn input_domain_Queue_C007() -> bool {" in spec.source


@pytest.mark.parametrize(
    "expression",
    [
        "queue_len <= 8; assume(false)",
        "queue_len <= 8 { true }",
        "queue_len <= 8 // a comment",
        "queue_len <= 8\n&& true",
        "queue_len <= (8",
        "queue_len <= 8 //",
        "queue_len <= `8`",
    ],
)
def test_expression_envelope_rejects_statements_comments_and_unbalanced_input(expression):
    with pytest.raises(InputDomainSpecError):
        input_domain_spec.render_input_domain_spec(
            "Queue.C007",
            {"language": "verus", "bindings": [{"name": "queue_len", "type": "usize"}], "expression": expression},
        )


def test_bindings_are_named_typed_and_unique():
    with pytest.raises(InputDomainSpecError):
        input_domain_spec.render_input_domain_spec(
            "Queue.C007",
            {
                "language": "verus",
                "bindings": [
                    {"name": "x", "type": "usize"},
                    {"name": "x", "type": "usize"},
                ],
                "expression": "x < 2",
            },
        )
    with pytest.raises(InputDomainSpecError):
        input_domain_spec.render_input_domain_spec(
            "Queue.C007",
            {
                "language": "verus",
                "bindings": [{"name": "X", "type": "usize"}],
                "expression": "X < 2",
            },
        )
    with pytest.raises(InputDomainSpecError):
        input_domain_spec.render_input_domain_spec(
            "Queue.C007",
            {
                "language": "verus",
                "bindings": [{"name": "x", "type": "usize; assume(false)"}],
                "expression": "x < 2",
            },
        )


def _predicate(name, type_name):
    return {
        "language": "verus",
        "bindings": [{"name": name, "type": type_name}],
        "expression": f"{name} < 2" if type_name == "usize" else "true",
    }


def test_path_qualified_types_are_accepted():
    for type_name in ("crate::Width", "vstd::seq::Seq<int>"):
        input_domain_spec.render_input_domain_spec(
            "Queue.C007", _predicate("width", type_name)
        )


def test_verus_clause_words_are_not_binding_names():
    with pytest.raises(InputDomainSpecError):
        input_domain_spec.render_input_domain_spec(
            "Queue.C007", _predicate("invariant", "usize")
        )


@pytest.mark.parametrize(
    "type_name",
    [
        "usize, b: usize",
        "usize, b",
        "usize:usize",
        "crate:::Width",
        "(usize, usize",
        "usize)",
    ],
)
def test_binding_types_reject_separators_colons_and_unbalanced_delimiters(type_name):
    # chainlink #251: a ':' or top-level comma would render as another
    # binding (or split the parameter list), so neither is accepted as a type.
    with pytest.raises(InputDomainSpecError) as error:
        input_domain_spec.render_input_domain_spec(
            "Queue.C007",
            {
                "language": "verus",
                "bindings": [{"name": "x", "type": type_name}],
                "expression": "true",
            },
        )
    assert error.value.code == "invalid-bindings"


def test_binding_names_reject_rust_reserved_words():
    with pytest.raises(InputDomainSpecError) as error:
        input_domain_spec.render_input_domain_spec(
            "Queue.C007",
            {
                "language": "verus",
                "bindings": [{"name": "match", "type": "usize"}],
                "expression": "true",
            },
        )
    assert error.value.code == "invalid-bindings"
    assert "reserved word" in str(error.value)


def test_tuple_binding_type_is_accepted_and_rendered():
    spec = input_domain_spec.render_input_domain_spec(
        "Queue.C007",
        {
            "language": "verus",
            "bindings": [{"name": "range", "type": "(usize, usize)"}],
            "expression": "range.0 < range.1",
        },
    )
    assert "    range: (usize, usize),\n" in spec.source


def test_only_verus_has_a_rendering():
    with pytest.raises(InputDomainSpecError) as error:
        input_domain_spec.render_input_domain_spec(
            "Queue.C007",
            {"language": "creusot", "bindings": [], "expression": "true"},
        )
    assert error.value.code == "unsupported-language"


def test_predicate_requires_a_verus_harness_and_the_human_label():
    assurance = {"minimum_scope": {"input_domain": "queue_len <= 8"}}
    with pytest.raises(InputDomainSpecError) as error:
        input_domain_spec.binding_for_provided_guarantee(
            "Queue.C007", "creusot", {**assurance, "input_domain_predicate": PREDICATE}
        )
    assert error.value.code == "input-domain-not-verus"

    with pytest.raises(InputDomainSpecError) as error:
        input_domain_spec.binding_for_provided_guarantee(
            "Queue.C007", "verus", {"minimum_scope": {}, "input_domain_predicate": PREDICATE}
        )
    assert error.value.code == "input-domain-label-missing"

    assert (
        input_domain_spec.binding_for_provided_guarantee("Queue.C007", "verus", assurance)
        is None
    )


def test_manifest_binding_errors_detects_edited_and_missing_files(tmp_path):
    manifest = _manifest()
    workspace = tmp_path
    spec = input_domain_spec.render_input_domain_spec(
        "IncrementalCopySlow.C001", PREDICATE
    )
    target = workspace / spec.path
    target.parent.mkdir(parents=True)
    target.write_text(spec.source)

    assert input_domain_spec.manifest_binding_errors(
        workspace, "WP-SNAPPY-VERUS", manifest
    ) == []

    target.write_text(spec.source + "// hand edit\n")
    problems = input_domain_spec.manifest_binding_errors(
        workspace, "WP-SNAPPY-VERUS", manifest
    )
    assert any("hashes to" in problem for problem in problems)
    assert any("does not match the source regenerated" in problem for problem in problems)

    target.unlink()
    problems = input_domain_spec.manifest_binding_errors(
        workspace, "WP-SNAPPY-VERUS", manifest
    )
    assert any("cannot read generated input-domain spec" in problem for problem in problems)


def test_manifest_binding_errors_detects_a_predicate_without_a_hash_binding(tmp_path):
    manifest = _manifest(binding=False)
    target = tmp_path / "ci/harness/input_domain_IncrementalCopySlow_C001.rs"
    target.parent.mkdir(parents=True)
    target.write_text(
        input_domain_spec.render_input_domain_spec(
            "IncrementalCopySlow.C001", PREDICATE
        ).source
    )
    problems = input_domain_spec.manifest_binding_errors(
        tmp_path, "WP-SNAPPY-VERUS", manifest
    )
    assert any("binds no input_domain_spec" in problem for problem in problems)


def test_ensure_spec_files_is_idempotent_and_restores_prior_bytes(tmp_path):
    manifest = _manifest()
    spec = input_domain_spec.render_input_domain_spec(
        "IncrementalCopySlow.C001", PREDICATE
    )
    target = tmp_path / spec.path
    target.parent.mkdir(parents=True)
    target.write_text("stale")

    prior = input_domain_spec.ensure_spec_files(tmp_path, manifest)
    assert [(path, old) for path, old in prior] == [(target, b"stale")]
    assert target.read_text() == spec.source

    input_domain_spec.restore_spec_files(prior)
    assert target.read_text() == "stale"

    target.unlink()
    prior = input_domain_spec.ensure_spec_files(tmp_path, manifest)
    assert prior == [(target, None)]
    input_domain_spec.restore_spec_files(prior)
    assert not target.exists()


def test_ensure_spec_files_creates_nothing_for_a_manifest_without_predicates(tmp_path):
    prior = input_domain_spec.ensure_spec_files(tmp_path, {"definition_of_done": {}})
    assert prior == []
    assert not (tmp_path / "ci").exists()


def test_ensure_spec_files_refuses_to_overwrite_an_edited_file_unless_allowed(tmp_path):
    manifest = _manifest()
    spec = input_domain_spec.render_input_domain_spec(
        "IncrementalCopySlow.C001", PREDICATE
    )
    target = tmp_path / spec.path
    target.parent.mkdir(parents=True)
    target.write_text("edited by hand")

    with pytest.raises(input_domain_spec.InputDomainSpecError) as caught:
        input_domain_spec.ensure_spec_files(tmp_path, manifest, overwrite=False)
    assert caught.value.code == "spec-edited"
    assert target.read_text() == "edited by hand"

    input_domain_spec.ensure_spec_files(tmp_path, manifest, overwrite=True)
    assert target.read_text() == spec.source


def test_recognized_spec_paths_accepts_only_the_regenerated_bytes(tmp_path):
    manifest = _manifest()
    spec = input_domain_spec.render_input_domain_spec(
        "IncrementalCopySlow.C001", PREDICATE
    )
    target = tmp_path / spec.path
    target.parent.mkdir(parents=True)
    target.write_text(spec.source)

    assert input_domain_spec.recognized_spec_paths(tmp_path, manifest) == {spec.path}
    target.write_text(spec.source + "// edit\n")
    assert input_domain_spec.recognized_spec_paths(tmp_path, manifest) == set()


def test_crate_identifier_check_only_applies_to_cargo_verifier_manifests():
    from project_descriptor import unresolved_manifest_crate_identifiers

    descriptor = {"crates": [{"crate_dir": "rust/core"}]}
    functions = ["scheduler::TaskQueue::pop_ready"]
    lean = {"functions": functions, "definition_of_done": {"provided_guarantees": [{"harness": "lean"}]}}
    verus = {"functions": functions, "definition_of_done": {"provided_guarantees": [{"harness": "verus"}]}}
    assert unresolved_manifest_crate_identifiers(lean, descriptor) == []
    assert unresolved_manifest_crate_identifiers(verus, descriptor) != []
