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


if __name__ == "__main__":
    unittest.main()
