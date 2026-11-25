"""Regression pins for the chainlink #250 Verus coverage-lemma research.

The captured probes under
``docs/verifier-compatibility-evidence/verus-input-domain-coverage/`` are the
ground truth for the decision to keep the declared ``--verus-input-domain``
path. They are real output from the pinned Verus build, so they must not drift
into a shape that would suggest a mechanical route exists.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EVIDENCE = ROOT / "docs" / "verifier-compatibility-evidence" / "verus-input-domain-coverage"
sys.path.insert(0, str(ROOT / "scripts"))

import input_domain_spec


def _result(name: str) -> dict:
    return json.loads((EVIDENCE / f"{name}.stdout.json").read_text())


def _note_entry(result: dict, suffix: str) -> dict:
    matches = [
        details
        for key, details in result["func-details"].items()
        if key.endswith(suffix)
    ]
    assert len(matches) == 1, (suffix, sorted(result["func-details"]))
    return matches[0]


def test_captured_results_show_why_a_generated_lemma_cannot_derive_the_domain():
    # The only lemma that verified copied the target's requires text into the
    # lemma; the generated-call_requires shape failed.
    copied = _result("coverage_copied_requires")
    assert copied["verification-results"]["success"] is True
    assert copied["verification-results"]["errors"] == 0
    copied_lemma = _note_entry(copied, "::domain_covered_Test_C001")
    assert copied_lemma == {
        "obligation_proof_notes": ["ligature:Test.C001"],
        "failed_proof_notes": [],
    }

    generated = _result("coverage_call_requires")
    assert generated["verification-results"]["success"] is False
    assert generated["verification-results"]["errors"] == 1
    generated_lemma = _note_entry(generated, "::domain_covered_Test_C001")
    assert generated_lemma["obligation_proof_notes"] == ["ligature:Test.C001"]
    assert generated_lemma["failed_proof_notes"] == ["ligature:Test.C001"]

    # A failed internal assertion does not necessarily add the note to
    # failed_proof_notes: whole-run success/errors is the only safe signal.
    internal = _result("coverage_internal_assert")
    assert internal["verification-results"]["success"] is False
    assert internal["verification-results"]["errors"] == 1
    internal_lemma = _note_entry(internal, "::domain_covered_Test_C001")
    assert internal_lemma == {
        "obligation_proof_notes": ["ligature:Test.C001"],
        "failed_proof_notes": [],
    }


def test_captured_output_json_has_no_requires_or_ensures_expression():
    for name in (
        "coverage_copied_requires",
        "coverage_call_requires",
        "coverage_internal_assert",
    ):
        result = _result(name)
        for details in result["func-details"].values():
            assert set(details) == {"obligation_proof_notes", "failed_proof_notes"}
            assert "requires" not in details
            assert "ensures" not in details


def test_the_one_way_call_requires_axiom_is_pinned_by_the_probes():
    forward = _result("call_requires_forward")
    assert forward["verification-results"]["success"] is True
    reverse = _result("call_requires_reverse")
    assert reverse["verification-results"]["success"] is False
    trait_reverse = _result("trait_requires_reverse")
    assert trait_reverse["verification-results"]["success"] is False


def test_vir_and_export_are_internal_not_a_json_contract():
    vir = (EVIDENCE / "vir-target-require.txt").read_text()
    assert ":require (" in vir
    assert "ReadPlace" in vir
    assert "obligation_proof_notes" not in vir
    export = (EVIDENCE / "export-file.txt").read_text()
    assert "copied.export: data" in export
    assert "JSON" not in export


def test_rendered_input_domain_spec_is_not_a_coverage_proof():
    spec = input_domain_spec.render_input_domain_spec(
        "IncrementalCopySlow.C001",
        {
            "language": "verus",
            "bindings": [
                {"name": "offset", "type": "usize"},
                {"name": "out_len", "type": "usize"},
            ],
            "expression": "0 < offset && offset <= out_len",
        },
    )
    assert "pub open spec fn input_domain_IncrementalCopySlow_C001(" in spec.source
    assert "proof fn" not in spec.source
    assert "proof_note" not in spec.source
    assert "requires" not in spec.source
