"""Read-only acceptance checks against the tinyxml2-creusot-kani pilot.

Chainlink #221 asks for the unmodified `c5a378d` baseline plus a traceable
migration of its Stage 8A artifacts. These tests never write to the pilot and
never rerun Kani: they load the closure profiles, manifests and C_static
reports through the same G14 readers the release gate uses. The baseline test
is skipped when the pilot is absent or is no longer at c5a378d; the migration
test only asserts the scope result when one has been added and approved.
"""
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import gate_g14  # noqa: E402
import scope_analysis  # noqa: E402
from project_descriptor import load_project_descriptor  # noqa: E402

PILOT = Path(
    os.environ.get(
        "LIGATURE_TINYXML2_PILOT",
        "/home/goya/storage/full-ligature-port-workspace/tinyxml2-creusot-kani",
    )
)
BASELINE = "c5a378d"


def _head(workspace: Path) -> str:
    return subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=workspace,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


@unittest.skipUnless(PILOT.is_dir(), f"tinyxml2 pilot not present at {PILOT}")
class Tinyxml2PilotAcceptanceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not (PILOT / "project-descriptor.json").is_file():
            raise unittest.SkipTest(f"pilot descriptor missing under {PILOT}")

    def outcomes(self):
        descriptor = load_project_descriptor(PILOT / "project-descriptor.json")
        outcomes, workspace_findings = gate_g14.gate_workspace(
            PILOT, descriptor, revalidate_kani=False
        )
        return {outcome.cluster: outcome for outcome in outcomes}, workspace_findings

    def test_c5a378d_baseline_preserves_37_medium_and_cg3_scopes(self):
        try:
            head = _head(PILOT)
        except (OSError, subprocess.CalledProcessError) as exc:
            self.skipTest(f"cannot read the pilot's Git HEAD: {exc}")
        if not head.startswith(BASELINE):
            self.skipTest(f"pilot is no longer at the unmodified {BASELINE} baseline ({head})")
        outcomes, workspace_findings = self.outcomes()
        self.assertEqual(workspace_findings, [])

        creusot = outcomes["tinyxml2-creusot"]
        self.assertEqual(creusot.status, "blocked")
        self.assertEqual(creusot.closure_kind, "partial")
        self.assertEqual(creusot.callsite_scope["state"], "absent")
        self.assertTrue(
            any(
                finding.condition == "unresolved_indirect_calls_at_or_above_medium"
                and "37 unresolved call site(s)" in str(finding)
                for finding in creusot.findings
            ),
            [str(finding) for finding in creusot.findings],
        )
        # CG3 is verified from the Creusot cluster's own evidence; it is not a
        # Creusot blocker at the baseline.
        self.assertTrue(
            any(
                finding.condition == "generic_callees_type_universal_or_creusot_owned"
                and finding.severity == "info"
                and "VERIFIED from artifact data" in str(finding)
                for finding in creusot.findings
            ),
            [str(finding) for finding in creusot.findings],
        )
        self.assertFalse(
            any(
                finding.condition == "generic_callees_type_universal_or_creusot_owned"
                and finding.severity == "error"
                for finding in creusot.findings
            ),
            [str(finding) for finding in creusot.findings],
        )

        kani = outcomes["tinyxml2-kani"]
        self.assertEqual(kani.status, "blocked")
        self.assertEqual(kani.closure_kind, "bounded")
        self.assertTrue(
            any(
                finding.condition == "generic_callees_type_universal_or_creusot_owned"
                and finding.severity == "error"
                for finding in kani.findings
            ),
            [str(finding) for finding in kani.findings],
        )

    def test_a_present_scope_migration_is_recomputed_and_applied(self):
        result_path = scope_analysis.result_path_for(PILOT, "tinyxml2-creusot")
        if not result_path.is_file():
            self.skipTest("the pilot has no tinyxml2-creusot scope result to validate")
        descriptor = load_project_descriptor(PILOT / "project-descriptor.json")
        findings = scope_analysis.validate_scope_result(
            PILOT, "tinyxml2-creusot", result_path, descriptor=descriptor
        )
        self.assertEqual(
            [str(finding) for finding in findings],
            [],
            "the migrated scope result must recompute from its approved declaration",
        )
        result = json.loads(result_path.read_text())
        self.assertEqual(result["summary"]["sites"]["outside"], 37)

        outcomes, _ = self.outcomes()
        creusot = outcomes["tinyxml2-creusot"]
        self.assertEqual(creusot.callsite_scope["state"], "validated")
        self.assertEqual(creusot.callsite_scope["counts"]["excluded"], 37)
        self.assertEqual(creusot.callsite_scope["counts"]["indeterminate"], 0)
        self.assertEqual(creusot.status, "closes")
        self.assertEqual(creusot.closure_kind, "partial")


if __name__ == "__main__":
    unittest.main()
