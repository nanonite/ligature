"""chainlink #235: the shared structured `next_action` helper.

`scripts/next_action.py` is the single builder `status` guidance and
`check next` share. These tests pin the output shape, the human/agent
supplied_by vocabulary, and the Stage 3-6 guidance that must name the
prerequisite before Stage 7.
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))

import next_action
from schema_utils import make_validator

CONSOLIDATED_CHECK_SCHEMA = json.loads(
    (ROOT / "schemas" / "consolidated-check.schema.json").read_text()
)


class StructuredNextActionTest(unittest.TestCase):
    def test_builder_emits_the_documented_shape(self):
        action = next_action.make_next_action(
            kind="automated-command",
            description="run the refresh",
            missing="C_static reports under ci/results/c_static/",
            supplied_by="agent",
            command="ligature extract-c-static --target x86_64-unknown-linux-gnu",
            action_id="refresh-c-static",
            prerequisite=[
                next_action.make_prerequisite(
                    missing="a target triple",
                    supplied_by="agent",
                    command="ligature toolchain list",
                )
            ],
        )
        self.assertEqual(action["kind"], "automated-command")
        self.assertEqual(action["missing"], "C_static reports under ci/results/c_static/")
        self.assertEqual(action["supplied_by"], "agent")
        self.assertEqual(action["action_id"], "refresh-c-static")
        self.assertEqual(
            action["prerequisite"],
            [
                {
                    "missing": "a target triple",
                    "supplied_by": "agent",
                    "command": "ligature toolchain list",
                }
            ],
        )

    def test_builder_refuses_an_unknown_supplied_by(self):
        with self.assertRaises(ValueError):
            next_action.make_next_action(
                kind="human-decision",
                description="decide",
                missing="a decision",
                supplied_by="robot",
                command=None,
            )

    def test_builder_refuses_an_automated_command_without_its_stable_identity(self):
        for kwargs in (
            {"action_id": None, "command": "ligature check-bridges"},
            {"action_id": "refresh-bridge-checks", "command": None},
        ):
            with self.subTest(**kwargs), self.assertRaises(ValueError):
                next_action.make_next_action(
                    kind="automated-command",
                    description="refresh",
                    missing="bridge checks",
                    supplied_by="agent",
                    **kwargs,
                )

    def test_builder_refuses_an_action_id_on_a_non_command_action(self):
        with self.assertRaises(ValueError):
            next_action.make_next_action(
                kind="human-decision",
                description="decide",
                missing="a decision",
                supplied_by="human",
                command=None,
                action_id="refresh-c-static",
            )

    def test_stage_3_6_detection_counts_present_files_even_if_unapproved(self):
        artifacts = [
            {"kind": "boundary", "lifecycle": "validated"},
            {"kind": "interaction", "lifecycle": "promoted"},
            {"kind": "closure", "lifecycle": "draft"},
            {"kind": "promotion", "lifecycle": "invalid"},
            {"kind": "evidence", "lifecycle": "validated"},
            {"kind": "promotion", "lifecycle": "absent"},
        ]
        self.assertEqual(
            next_action.stage_3_6_artifacts(artifacts),
            [
                {"kind": "boundary", "lifecycle": "validated"},
                {"kind": "interaction", "lifecycle": "promoted"},
                {"kind": "closure", "lifecycle": "draft"},
                {"kind": "promotion", "lifecycle": "invalid"},
            ],
        )

    def test_stage_3_6_guidance_names_the_prerequisite_before_stage_7(self):
        action = next_action.stage_3_6_next_action()
        self.assertEqual(action["kind"], "human-decision")
        self.assertEqual(action["supplied_by"], "human")
        self.assertIsNone(action["command"])
        self.assertNotIn("action_id", action)
        self.assertIn("Stage 3-6 artifacts", action["missing"])
        self.assertIn("No Stage 3 artifacts", action["description"])
        self.assertIn("ligature draft 3 concept-to-code", action["description"])
        self.assertIn("ligature draft 3 boundary-drafting", action["description"])
        self.assertIn("ligature draft 3 interaction-drafting", action["description"])
        self.assertIn("ligature draft 3 closure-profile-drafting", action["description"])
        self.assertIn("ligature approve", action["description"])
        self.assertIn("ligature accept-promotion", action["description"])

        steps = action["prerequisite"]
        self.assertEqual([step["supplied_by"] for step in steps], ["agent", "human", "human"])
        self.assertTrue(all(step["command"] for step in steps))

    def test_stage_3_6_guidance_validates_against_the_next_action_schema(self):
        schema = CONSOLIDATED_CHECK_SCHEMA["$defs"]
        validator = make_validator(
            {
                "$schema": CONSOLIDATED_CHECK_SCHEMA["$schema"],
                "$defs": schema,
                "$ref": "#/$defs/next_action",
            }
        )
        errors = list(validator.iter_errors(next_action.stage_3_6_next_action()))
        self.assertEqual(errors, [], [error.message for error in errors])


class MissingInputNextActionTest(unittest.TestCase):
    """chainlink #236: a missing Stage 7 manifest or promotion receipt
    names what is absent, who supplies it, and the exact command."""

    def _validator(self):
        schema = CONSOLIDATED_CHECK_SCHEMA["$defs"]
        return make_validator(
            {
                "$schema": CONSOLIDATED_CHECK_SCHEMA["$schema"],
                "$defs": schema,
                "$ref": "#/$defs/next_action",
            }
        )

    def test_missing_manifest_routes_to_the_producer_and_exact_path_grant(self):
        action = next_action.work_package_manifest_next_action(
            work_package="WP-DEMO-001"
        )
        self.assertEqual(action["kind"], "human-decision")
        self.assertEqual(action["supplied_by"], "human")
        self.assertIsNone(action["command"])
        self.assertIn("ci/manifest/WP-DEMO-001.json", action["missing"])
        self.assertIn("generate-work-package --plan", action["description"])
        self.assertIn("--issue", action["description"])
        self.assertIn("--toolchain", action["description"])
        self.assertIn("--target", action["description"])
        self.assertIn("authorize-write", action["description"])

        commands = {step["command"] for step in action["prerequisite"]}
        grant = next(
            command for command in commands if command and "authorize-write" in command
        )
        self.assertIn(
            "--path ci/manifest/WP-DEMO-001.json --op write", grant
        )
        generate = next(
            command for command in commands if command and "generate-work-package" in command
        )
        self.assertIn("--plan", generate)
        self.assertIn("--issue", generate)
        self.assertIn("--toolchain", generate)
        self.assertIn("--target", generate)
        errors = list(self._validator().iter_errors(action))
        self.assertEqual(errors, [], [error.message for error in errors])

    def test_missing_promotion_receipt_names_the_human_checkpoint(self):
        action = next_action.promotion_receipt_next_action("scheduler")
        self.assertEqual(action["kind"], "human-decision")
        self.assertEqual(action["supplied_by"], "human")
        self.assertIsNone(action["command"])
        self.assertIn("scheduler", action["missing"])
        self.assertIn("accept-promotion", action["description"])
        self.assertIn("human checkpoint", action["description"])
        self.assertIn("approved Stage 3", action["description"])
        self.assertIn("boundary", action["description"])
        self.assertIn("interaction", action["description"])
        self.assertIn("closure", action["description"])
        self.assertEqual(
            [step["supplied_by"] for step in action["prerequisite"]],
            ["agent", "human", "human"],
        )
        self.assertIn(
            "accept-promotion scheduler", action["prerequisite"][-1]["command"]
        )
        errors = list(self._validator().iter_errors(action))
        self.assertEqual(errors, [], [error.message for error in errors])

    def test_promotion_receipt_required_inputs_are_specific(self):
        inputs = next_action.promotion_receipt_required_inputs("scheduler")
        joined = " ".join(inputs)
        self.assertNotIn(
            "valid canonical closure, promotion, interaction, boundary, and bridge inputs",
            joined,
        )
        self.assertIn("accept-promotion scheduler", joined)
        self.assertIn("human checkpoint", joined)
        self.assertIn("approved Stage 3", joined)
        self.assertIn("boundary", joined)
        self.assertIn("interaction", joined)
        self.assertIn("closure", joined)
        self.assertIn("bridge", joined)

    def test_missing_closure_profile_names_draft_then_human_approve(self):
        """chainlink #237 (parent #234 defect 4): the no-closure-directory
        refusal must name the real commands, not only the profile schema,
        and must say approval is a human checkpoint."""
        action = next_action.closure_profile_next_action()
        self.assertEqual(action["kind"], "human-decision")
        self.assertEqual(action["supplied_by"], "human")
        self.assertIsNone(action["command"])
        self.assertIn("closure profile", action["missing"])
        self.assertIn("specs/_closure/", action["missing"])
        self.assertNotIn("docs/closure-profile-schema.json", action["description"])
        self.assertIn(
            "ligature draft 3 closure-profile-drafting", action["description"]
        )
        self.assertIn("ligature approve", action["description"])
        self.assertIn("human checkpoint", action["description"])

        self.assertEqual(
            [step["supplied_by"] for step in action["prerequisite"]],
            ["agent", "human"],
        )
        draft, approve = action["prerequisite"]
        self.assertIn("closure-profile-drafting", draft["command"])
        self.assertIn("ligature approve", approve["command"])
        self.assertIn("--reviewer", approve["command"])
        errors = list(self._validator().iter_errors(action))
        self.assertEqual(errors, [], [error.message for error in errors])


if __name__ == "__main__":
    unittest.main()
