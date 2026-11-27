import argparse
import io
import json
import os
import re
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import pipeline  # noqa: E402
import draft_templates  # noqa: E402
import review_checkpoint  # noqa: E402
from draft_templates import find as draft_template_find  # noqa: E402
from generate_promotion_receipt import record_ruling  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures" / "boundary_contracts"
PROMPTS = ROOT / "prompts"


def _record_approval(workspace: Path, artifact_path: str, review: dict) -> Path:
    """Append the approval audit entry review_checkpoint.approve() writes
    when an artifact is approved (chainlink #82), so a fixture whose
    review block predates the provenance guard still models an artifact
    that WAS approved. The real write path -- `approve` run through
    pipeline.main() -- is exercised by
    CmdAcceptPromotionProvenanceIntegrationTest below; this is fixture
    setup for tests whose subject is something else."""
    log = workspace / "ci" / "results" / "review_log.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a") as stream:
        stream.write(
            json.dumps(
                {
                    "target_path": str(workspace / artifact_path),
                    "classification": "new",
                    "reviewer": review["reviewer"],
                    "reviewed_at": review["reviewed_at"],
                    "validation": "checked",
                    "logged_at": "2026-09-01T00:00:00+00:00",
                }
            )
            + "\n"
        )
    return log


class RenderPromptTest(unittest.TestCase):
    def test_substitutes_variables(self):
        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as f:
            f.write("Hello {{name}}, your value is {{value}}.")
            path = Path(f.name)
        try:
            out = pipeline.render_prompt(path, {"name": "world", "value": "42"})
            self.assertEqual(out, "Hello world, your value is 42.")
        finally:
            path.unlink()

    def test_malformed_placeholder_raises_instead_of_passing_through_silently(self):
        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as f:
            f.write("Bad placeholder: {{snake_case(name)}}.")
            path = Path(f.name)
        try:
            with self.assertRaises(pipeline.PipelineError):
                pipeline.render_prompt(path, {})
        finally:
            path.unlink()

    def test_undefined_variable_raises(self):
        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as f:
            f.write("Hello {{name}}.")
            path = Path(f.name)
        try:
            with self.assertRaises(pipeline.PipelineError):
                pipeline.render_prompt(path, {})
        finally:
            path.unlink()

    def test_does_not_choke_on_literal_json_braces_in_stage_0_template(self):
        variables = {
            "source_material": "(source)",
            "project_descriptor": "(descriptor)",
            "prior_artifact": "(none)",
            "finding": "(none)",
        }
        out = pipeline.render_prompt(PROMPTS / "stage-0-evidence-intake.md", variables)
        # The embedded worked-example JSON block's own braces/keys must
        # survive untouched -- this is the real risk case, since
        # str.format() would have choked on it (single braces).
        self.assertIn('"semantic_disposition": "required | incidental | bug-compat | unspecified"', out)
        self.assertNotRegex(out, r"\{\{[^}]*\}\}")

    def test_stage_3_template_renders_with_no_leftover_placeholders(self):
        variables = {
            "caller_concept": "Scheduler",
            "caller_method": "dispatch",
            "callee_concept": "TaskQueue",
            "callee_method": "pop_ready",
            "caller_concept_snake": "scheduler",
            "callee_concept_snake": "task_queue",
            "caller_spec": "{}",
            "callee_spec": "{}",
            "reliance_policy": "(policy text)",
            "prior_artifact": "(none)",
            "finding": "(none)",
        }
        out = pipeline.render_prompt(PROMPTS / "stage-3-boundary-drafting.md", variables)
        self.assertNotRegex(out, r"\{\{[^}]*\}\}")
        self.assertIn("scheduler_dispatch__to__task_queue_pop_ready", out)

    def test_stage_3_interaction_template_renders_with_no_leftover_placeholders(self):
        variables = {
            "interaction_id": "I-SCHED-TQ-010",
            "caller_concept": "Scheduler",
            "caller_method": "dispatch",
            "callee_concept": "TaskQueue",
            "callee_method": "pop_ready",
            "caller_spec": "{}",
            "callee_spec": "{}",
            "target_triple": "x86_64-unknown-linux-gnu",
            "verifier_policy": "{}",
            "prior_artifact": "(none)",
            "finding": "(none)",
        }
        out = pipeline.render_prompt(PROMPTS / "stage-3-interaction-drafting.md", variables)
        self.assertNotRegex(out, r"\{\{[^}]*\}\}")
        self.assertIn("I-SCHED-TQ-010.json", out)


class InvokeLlmBackendTest(unittest.TestCase):
    def test_manual_backend_raises(self):
        with self.assertRaises(pipeline.PipelineError):
            pipeline.invoke_llm_backend({"kind": "manual"}, "prompt text")

    def test_pipes_prompt_via_stdin_and_returns_stdout(self):
        captured = {}

        def fake_runner(argv, input, capture_output, text):
            captured["argv"] = argv
            captured["input"] = input
            return SimpleNamespace(returncode=0, stdout='{"ok": true}', stderr="")

        out = pipeline.invoke_llm_backend({"kind": "claude"}, "the prompt", runner=fake_runner)
        self.assertEqual(out, '{"ok": true}')
        self.assertEqual(captured["argv"], ["claude", "-p"])
        self.assertEqual(captured["input"], "the prompt")

    def test_nonzero_exit_raises_with_stderr(self):
        def failing_runner(argv, input, capture_output, text):
            return SimpleNamespace(returncode=1, stdout="", stderr="boom")

        with self.assertRaises(pipeline.PipelineError) as ctx:
            pipeline.invoke_llm_backend({"kind": "codex"}, "prompt", runner=failing_runner)
        self.assertIn("boom", str(ctx.exception))

    def test_custom_command_override_is_used(self):
        captured = {}

        def fake_runner(argv, input, capture_output, text):
            captured["argv"] = argv
            return SimpleNamespace(returncode=0, stdout="{}", stderr="")

        pipeline.invoke_llm_backend({"kind": "claude", "command": "claude -p --model sonnet"}, "x", runner=fake_runner)
        self.assertEqual(captured["argv"], ["claude", "-p", "--model", "sonnet"])


class ParseLlmJsonOutputTest(unittest.TestCase):
    def test_plain_json(self):
        self.assertEqual(pipeline.parse_llm_json_output('{"a": 1}'), {"a": 1})

    def test_json_fenced_output_is_unwrapped(self):
        raw = '```json\n{"a": 1}\n```'
        self.assertEqual(pipeline.parse_llm_json_output(raw), {"a": 1})

    def test_garbage_raises_with_raw_output_included(self):
        with self.assertRaises(pipeline.PipelineError) as ctx:
            pipeline.parse_llm_json_output("not json at all")
        self.assertIn("not json at all", str(ctx.exception))


_STUB_BACKEND_TEMPLATE = """
import json
import re
import sys

prompt = sys.stdin.read()
m = re.search(r"CLAIM_SOURCE: ([^`]+)", prompt)
claim = m.group(1).strip() if m else "MISSING"

record = __FIELDS__
record["claim"] = claim
print("```json")
print(json.dumps(record))
print("```")
"""


class CmdDraftEndToEndTest(unittest.TestCase):
    """Backend-plumbing coverage for cmd_draft: render_prompt ->
    invoke_llm_backend -> parse_llm_json_output -> stage_draft -> the
    immediate G1a/G1b feedback plan.md §6.1 requires ("the output ...
    is immediately run through G1a/G1b for fast local feedback"). Every
    other integration test in this file (CmdApproveIntegrationTest et
    al.) hand-constructs the artifact dict in Python and calls
    stage_draft()/approve() directly, skipping generation entirely --
    this class runs the real chain through a real subprocess
    (llm_backend.kind: claude with a `command` override, the same
    mechanism a real backend would use -- see
    InvokeLlmBackendTest.test_custom_command_override_is_used), with a
    stub script standing in for the model. The stub derives `claim` from
    a marker embedded in the rendered prompt's source_material variable,
    so that one field is proven to have flowed through render_prompt ->
    subprocess stdin -> stdout -> parse_llm_json_output, not asserted
    from a value hardcoded in the test.

    What this class does NOT cover: whether prompts/stage-0-evidence-intake.md's
    documented output contract actually matches docs/evidence-schema.json
    field-for-field -- the stub hardcodes every field but `claim`, so a
    template that drifted from the schema (dropped a required field from
    its own prose, e.g.) would not make these tests fail. See
    EvidenceTemplateSchemaContractTest below for that check. Only
    evidence (#20) has a Stage 0 template today -- the other five
    I-schema types have no draft template yet, tracked as follow-up
    chainlink issues rather than covered here."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.tmp.name)
        (self.workspace / "evidence").mkdir(parents=True)
        self.descriptor_path = self.workspace / "project-descriptor.json"

    def tearDown(self):
        self.tmp.cleanup()

    def _write_stub_backend(self, fields: dict) -> Path:
        script = _STUB_BACKEND_TEMPLATE.replace("__FIELDS__", json.dumps(fields))
        with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as f:
            f.write(script)
            path = Path(f.name)
        self.addCleanup(path.unlink)
        return path

    def _write_descriptor(self, stub_path: Path, write_set: dict | None = None) -> None:
        descriptor = dict(VALID_DESCRIPTOR)
        descriptor["llm_backend"] = {"kind": "claude", "command": f"{sys.executable} {stub_path}"}
        descriptor["write_set"] = write_set or {
            "allowed_roots": ["evidence/**"],
            "protected_roots": [],
        }
        self.descriptor_path.write_text(json.dumps(descriptor))

    def test_closure_profile_draft_requires_explicit_membership(self):
        descriptor = dict(VALID_DESCRIPTOR)
        descriptor["write_set"] = {"allowed_roots": [], "protected_roots": ["specs/_closure/**"]}
        self.descriptor_path.write_text(json.dumps(descriptor))
        target = self.workspace / "specs" / "_closure" / "scheduling.json"
        error = io.StringIO()
        with redirect_stderr(error):
            code = pipeline.main(
                [
                    "--workspace", str(self.workspace),
                    "--descriptor", str(self.descriptor_path),
                    "draft", "3", "closure-profile-drafting", str(target),
                    "--var", "cluster=scheduling",
                ]
            )
        self.assertEqual(code, 1)
        self.assertIn("needs an explicit --var work_packages", error.getvalue())

    def test_closure_profile_draft_rejects_malformed_membership_json(self):
        descriptor = dict(VALID_DESCRIPTOR)
        descriptor["write_set"] = {"allowed_roots": [], "protected_roots": ["specs/_closure/**"]}
        self.descriptor_path.write_text(json.dumps(descriptor))
        target = self.workspace / "specs" / "_closure" / "scheduling.json"
        error = io.StringIO()
        with redirect_stderr(error):
            code = pipeline.main(
                [
                    "--workspace", str(self.workspace),
                    "--descriptor", str(self.descriptor_path),
                    "draft", "3", "closure-profile-drafting", str(target),
                    "--var", "cluster=scheduling",
                    "--var", "work_packages=not-json",
                ]
            )
        self.assertEqual(code, 1)
        self.assertIn("must be a JSON array of WP ids", error.getvalue())

    def test_closure_profile_draft_requires_a_protected_canonical_path(self):
        """chainlink #131: a closure profile is a protected artifact, so its
        canonical path must be in write_set.protected_roots. A descriptor
        that only allows it would make the profile ordinary writable space
        and leave an exact-path grant unable to cover it; refuse before
        rendering the prompt and name the remediation."""
        descriptor = dict(VALID_DESCRIPTOR)
        descriptor["write_set"] = {
            "allowed_roots": ["specs/_closure/**"],
            "protected_roots": [],
        }
        self.descriptor_path.write_text(json.dumps(descriptor))
        target = self.workspace / "specs" / "_closure" / "scheduling.json"
        error = io.StringIO()
        with redirect_stderr(error):
            code = pipeline.main(
                [
                    "--workspace", str(self.workspace),
                    "--descriptor", str(self.descriptor_path),
                    "draft", "3", "closure-profile-drafting", str(target),
                    "--var", "cluster=scheduling",
                    "--var", 'work_packages=["WP-SCHED-001"]',
                ]
            )
        self.assertEqual(code, 1)
        refusal = error.getvalue()
        self.assertIn("write_set.protected_roots", refusal)
        self.assertIn('"specs/_closure/**"', refusal)
        self.assertIn("allowed_roots", refusal)
        self.assertIn("No grant can cover this path", refusal)
        self.assertIn("must not be promoted or hand-written", refusal)
        self.assertFalse(pipeline.draft_path_for(target).exists())

    def _run_draft(self, target: Path) -> int:
        return pipeline.main([
            "--workspace", str(self.workspace),
            "--descriptor", str(self.descriptor_path),
            "draft", "0", "evidence-intake", str(target),
            "--var", "source_material=CLAIM_SOURCE: pop_ready returns None only when no task has deadline <= now",
            "--var", "project_descriptor={}",
            "--var", "prior_artifact=(none)",
            "--var", "finding=(none)",
        ])

    def test_generated_evidence_via_real_subprocess_backend_passes_the_real_validator(self):
        stub = self._write_stub_backend({
            "schema_version": "1.0",
            "id": "E-9001",
            "kind": "source-artifact",
            "origin": {
                "repository": "https://example.com/repro",
                "commit": "a1b2c3d",
                "symbol": "TaskQueue::pop_ready",
                "path": "src/queue.cpp",
                "content_hash": "sha256:" + "0" * 64,
                "line_hint": "118-160",
            },
            "semantic_disposition": "required",
            "lifecycle": "accepted",
            "confidence": "high",
            "mode": "R",
        })
        self._write_descriptor(stub)
        target = self.workspace / "evidence" / "E-9001.json"

        # rc == 0 is itself the assertion that cmd_draft's own immediate
        # G1a/G1b check passed -- not re-derived here via a second,
        # independent validate_data() call (that would test the validator
        # again, not cmd_draft's wiring to it).
        rc = self._run_draft(target)
        self.assertEqual(rc, 0)

        draft_path = target.with_suffix(".json.draft")
        self.assertTrue(draft_path.exists())
        data = json.loads(draft_path.read_text())
        # Proves the claim genuinely flowed prompt -> subprocess -> parsed
        # output, not a value asserted straight from a hand-built fixture.
        self.assertEqual(data["claim"], "pop_ready returns None only when no task has deadline <= now")

    def test_compile_time_evidence_drafts_and_promotes_without_becoming_assurance(self):
        stub = self._write_stub_backend({
            "schema_version": "1.0",
            "id": "E-9002",
            "kind": "compile-time",
            "claim": "The source contains a compile-time assertion for queue capacity",
            "origin": {
                "repository": "https://example.com/repro",
                "commit": "a1b2c3d",
                "symbol": "TaskQueue::CAPACITY_ASSERTION",
                "path": "src/queue.cpp",
                "content_hash": "sha256:" + "1" * 64,
                "line_hint": "24-31",
            },
            "semantic_disposition": "required",
            "lifecycle": "accepted",
            "confidence": "high",
            "mode": "R",
        })
        self._write_descriptor(stub)
        target = self.workspace / "evidence" / "E-9002.json"

        draft_rc = self._run_draft(target)
        self.assertEqual(draft_rc, 0)
        staged = target.with_suffix(".json.draft")
        self.assertTrue(staged.is_file())
        staged_data = json.loads(staged.read_text())
        self.assertEqual(staged_data["kind"], "compile-time")
        self.assertEqual(staged_data["origin"]["commit"], "a1b2c3d")
        self.assertEqual(staged_data["origin"]["content_hash"], "sha256:" + "1" * 64)

        promote_rc = pipeline.main([
            "--workspace", str(self.workspace),
            "--descriptor", str(self.descriptor_path),
            "promote-evidence", str(target),
        ])
        self.assertEqual(promote_rc, 0)
        self.assertFalse(staged.exists())
        promoted = json.loads(target.read_text())
        self.assertEqual(promoted["kind"], "compile-time")
        self.assertNotIn("review", promoted)
        validate_rc = pipeline.main(["--workspace", str(self.workspace), "validate-evidence"])
        self.assertEqual(validate_rc, 0)

    def test_out_of_set_in_crate_target_is_refused_before_prompt_or_backend(self):
        stub = self._write_stub_backend({})
        self._write_descriptor(stub)
        target = self.workspace / "crate_a" / "rogue" / "evil.json"
        with mock.patch.object(pipeline, "render_prompt") as render, mock.patch.object(
            pipeline, "invoke_llm_backend"
        ) as invoke:
            error = io.StringIO()
            with redirect_stderr(error):
                rc = self._run_draft(target)
        self.assertEqual(rc, 1)
        self.assertIn("outside every allowed_roots pattern", error.getvalue())
        render.assert_not_called()
        invoke.assert_not_called()
        self.assertFalse(target.with_suffix(".json.draft").exists())

    def test_protected_canonical_evidence_draft_remains_supported(self):
        stub = self._write_stub_backend({
            "schema_version": "1.0",
            "id": "E-9003",
            "kind": "source-artifact",
            "origin": {
                "repository": "https://example.com/repro",
                "commit": "a1b2c3d",
                "symbol": "TaskQueue::pop_ready",
                "path": "src/queue.cpp",
                "content_hash": "sha256:" + "0" * 64,
                "line_hint": "118-160",
            },
            "semantic_disposition": "required",
            "lifecycle": "accepted",
            "confidence": "high",
            "mode": "R",
        })
        self._write_descriptor(stub, {
            "allowed_roots": [],
            "protected_roots": ["evidence/**"],
        })
        target = self.workspace / "evidence" / "E-9003.json"
        rc = self._run_draft(target)
        self.assertEqual(rc, 0)
        self.assertTrue(target.with_suffix(".json.draft").is_file())

    def test_protected_non_artifact_destination_is_refused_without_generic_grant(self):
        stub = self._write_stub_backend({})
        self._write_descriptor(stub, {
            "allowed_roots": [],
            "protected_roots": ["crate_a/**"],
        })
        target = self.workspace / "crate_a" / "rogue" / "evil.json"
        with mock.patch.object(pipeline, "render_prompt") as render, mock.patch.object(
            pipeline, "invoke_llm_backend"
        ) as invoke:
            error = io.StringIO()
            with redirect_stderr(error):
                rc = self._run_draft(target)
        self.assertEqual(rc, 1)
        self.assertIn("inside protected_roots pattern", error.getvalue())
        self.assertIn("does not consume generic protected-write grants", error.getvalue())
        render.assert_not_called()
        invoke.assert_not_called()
        self.assertFalse(target.with_suffix(".json.draft").exists())

    def test_generated_evidence_missing_required_field_is_rejected_by_cmd_draft_itself(self):
        """External review, high severity: cmd_draft used to stage a draft
        and return 0 unconditionally, never running G1a/G1b at all --
        parse_llm_json_output/stage_draft succeeding was treated as
        success regardless of whether the generated content was
        schema-valid. This reproduced that gap directly (a stub omitting
        `origin`, required by docs/evidence-schema.json, previously
        returned rc == 0 from cmd_draft; only a separate, manual
        validate_data() call in this test ever caught it) before
        _select_draft_validate_fn wired the check into cmd_draft itself.
        Invalid model output must not be left behind with the ordinary
        in-review `.draft` suffix.
        """
        stub = self._write_stub_backend({
            "schema_version": "1.0",
            "id": "E-9002",
            "kind": "source-artifact",
            "semantic_disposition": "required",
            "lifecycle": "accepted",
            "confidence": "high",
            "mode": "R",
        })
        self._write_descriptor(stub)
        target = self.workspace / "evidence" / "E-9002.json"

        rc = self._run_draft(target)
        self.assertEqual(rc, 1)

        draft_path = target.with_suffix(".json.draft")
        self.assertFalse(draft_path.exists(), "invalid output must never be staged")


class DraftTemplateRegistryTest(unittest.TestCase):
    """chainlink #105, second half: the set of draftable templates was
    discoverable only by exhausting names.

    `draft --help` named two of the eleven templates it accepts
    (`e.g. evidence-intake, boundary-drafting`), and an unrecognized name
    was answered with `error: no template at
    /tmp/ligature-data-XXXX/prompts/stage-3-bridge-drafting.md` -- a path
    the caller never typed, in a directory that did not exist when they ran
    the command, listing no alternative. The pilot that reported this had
    to enumerate thirty-one candidate names by hand to learn which
    templates ship.

    scripts/draft_templates.py is now the one registry behind `--help`,
    behind `draft`'s refusal, and behind the prompts `init` copies. These
    tests pin the three properties that make it a registry rather than a
    fourth copy: nothing ships unregistered, nothing is registered without
    shipping, and `--help` names all of it."""

    def test_every_prompt_file_is_registered(self):
        on_disk = {path.name for path in (PROMPTS).glob("stage-*.md")}
        registered = {template.filename for template in draft_templates.DRAFT_TEMPLATES}
        self.assertEqual(
            on_disk - registered, set(),
            "these prompts ship but no registry entry names them, so `draft` refuses them and "
            f"`draft --help` never mentions them: {sorted(on_disk - registered)}",
        )
        self.assertEqual(
            registered - on_disk, set(),
            f"the registry names prompt files that do not exist: {sorted(registered - on_disk)}",
        )

    def test_every_registered_name_is_unique_per_stage(self):
        seen = set()
        for template in draft_templates.DRAFT_TEMPLATES:
            self.assertIn(template.stage, draft_templates.STAGES, template.name)
            key = (template.stage, template.name)
            self.assertNotIn(key, seen, f"duplicate registry entry: {key}")
            seen.add(key)
            # The filename is DERIVED, so a registry entry can never claim a
            # file whose name disagrees with the stage it is registered at.
            self.assertEqual(template.filename, f"stage-{template.stage}-{template.name}.md")

    def test_draft_help_lists_every_template(self):
        # Assert on what argparse actually prints, not on the epilog
        # function's return value, so what is pinned is what a user sees.
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            with self.assertRaises(SystemExit):
                pipeline.build_parser().parse_args(["draft", "--help"])
        printed = buffer.getvalue()
        for template in draft_templates.DRAFT_TEMPLATES:
            with self.subTest(template=template.name):
                self.assertIn(template.name, printed)
                self.assertIn(template.target, printed)
                self.assertIn(template.promoted_by.split(" (")[0], printed)

    def test_each_command_help_keeps_its_own_epilog_and_the_shared_pointer(self):
        # chainlink #184: `build_parser()` stamps a shared "run ligature
        # contract" pointer onto every subcommand's epilog. It used to ASSIGN
        # that pointer, which erased `draft`'s template registry and made
        # `draft --help` stop naming any draftable template -- the failure
        # `test_draft_help_lists_every_template` pins from the user's side.
        # The rule is append: a command's own epilog and the shared pointer
        # both survive, for every command that ships one. Reading the rule off
        # `build_parser()`'s result (rather than a hand-list) also fails when
        # a command's own epilog is overwritten, because its parser is left
        # with the pointer alone and drops out of `own_epilogs`.
        pointer = (
            "Exit codes and JSON support are command-specific. "
            "Only commands whose usage lists --json accept it; "
            "run ligature contract [--json] for the bundled CLI contract."
        )
        parser = pipeline.build_parser()
        own_epilogs = {}
        for command, command_parser in pipeline.registered_commands(parser).items():
            epilog = (command_parser.epilog or "").strip()
            if not epilog or epilog == pointer:
                continue
            self.assertTrue(
                epilog.endswith(pointer),
                f"{command}'s own epilog must keep the shared contract pointer appended, got {epilog!r}",
            )
            own_epilogs[command] = epilog[: -len(pointer)].strip()
        self.assertEqual(set(own_epilogs), {"draft", "check-bridges"})
        for command, own_epilog in own_epilogs.items():
            buffer = io.StringIO()
            with redirect_stdout(buffer), self.assertRaises(SystemExit):
                parser.parse_args([command, "--help"])
            printed = buffer.getvalue()
            with self.subTest(command=command):
                self.assertIn(own_epilog.splitlines()[0], printed)
                self.assertIn(pointer, printed)

    def test_the_help_text_no_longer_offers_a_two_template_illustration(self):
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            with self.assertRaises(SystemExit):
                pipeline.build_parser().parse_args(["draft", "--help"])
        printed = buffer.getvalue()
        self.assertNotIn("e.g. evidence-intake", printed)

    def test_an_unregistered_name_is_refused_with_the_whole_list(self):
        message = draft_templates.unknown_template_error("3", "bridge-spec")
        for template in draft_templates.DRAFT_TEMPLATES:
            if template.stage == "3":
                self.assertIn(template.name, message)
        self.assertIn("stage 0 templates: evidence-intake", message)
        self.assertNotIn("no template at", message)

    def test_a_stage_mismatch_says_which_stage_the_name_belongs_to(self):
        message = draft_templates.unknown_template_error("0", "boundary-drafting")
        self.assertIn("is a stage-3 template, not a stage-0 one", message)
        self.assertEqual(draft_templates.find("0", "boundary-drafting"), None)
        self.assertIsNotNone(draft_templates.find("3", "boundary-drafting"))

    def test_a_known_name_is_found_for_its_own_stage(self):
        for template in draft_templates.DRAFT_TEMPLATES:
            with self.subTest(template=template.name):
                self.assertEqual(draft_template_find(template.stage, template.name), template)

    def test_prompt_filenames_is_the_registry_not_a_second_list(self):
        self.assertEqual(
            set(draft_templates.prompt_filenames()),
            {template.filename for template in draft_templates.DRAFT_TEMPLATES},
        )
        self.assertEqual(len(draft_templates.prompt_filenames()), len(draft_templates.DRAFT_TEMPLATES))


class EvidenceTemplateSchemaContractTest(unittest.TestCase):
    """prompts/stage-0-evidence-intake.md documents its own output
    contract in prose -- nothing mechanically keeps that prose in sync
    with docs/evidence-schema.json. CmdDraftEndToEndTest's stub hardcodes
    every field but `claim`, so a template that silently dropped a
    required field from its own worked-example JSON block would not be
    caught there (external review, medium severity). This checks the
    one thing that matters for that drift: every field
    docs/evidence-schema.json actually requires is still named as a key
    at the correct nesting depth in the template's own "Output contract"
    JSON block.

    External review, low severity, second pass: the first version
    collected every quoted key across the whole fenced block into one
    flat set, so it would have passed even if a required `origin` field
    moved to the top level or appeared under some other unrelated key --
    it checked presence, not structure. Fixed by parsing the fenced block
    as real JSON (every value in it is already a quoted string, including
    the "a | b | c" enum-style placeholders, so it parses as-is) and
    checking each field exists at its actual schema location, not just
    somewhere in the document."""

    def test_template_output_contract_names_every_schema_required_field_at_the_right_nesting(self):
        schema = json.loads((ROOT / "docs" / "evidence-schema.json").read_text())
        template_text = (PROMPTS / "stage-0-evidence-intake.md").read_text()

        fence = re.search(r"```json\n(.*?)\n```", template_text, re.DOTALL)
        self.assertIsNotNone(fence, "template has no fenced output-contract JSON block")
        contract = json.loads(fence.group(1))

        self.assertEqual(
            set(contract["kind"].split(" | ")),
            set(schema["properties"]["kind"]["enum"]),
            "the Stage 0 kind choices must stay aligned with the schema enum",
        )

        for field in schema["required"]:
            self.assertIn(
                field, contract, f"schema requires {field!r} at the top level but the template's contract omits it"
            )
        origin_schema = schema["$defs"]["origin"]
        self.assertIsInstance(
            contract.get("origin"), dict,
            "schema's `origin` is a nested object but the template's contract doesn't nest it under `origin`",
        )
        for field in origin_schema["required"]:
            self.assertIn(
                field, contract["origin"],
                f"schema requires origin.{field!r} but the template contract's origin object omits it",
            )


class SelectDraftValidateFnTest(unittest.TestCase):
    """External review, high severity, second pass: cmd_draft's immediate
    validation (see CmdDraftEndToEndTest) initially delegated every
    non-evidence target to _select_validate_fn, the SAME dispatcher
    approve() uses -- but boundary/interaction/exemption/protocol-debt/
    conflict-resolution schemas all require `review` at the top level,
    and a Stage 0/3 draft never has one yet (review is only attached by
    review_checkpoint.approve(), after a human reviewer signs off). That
    meant EVERY otherwise-valid, review-less draft for those five types
    failed immediate validation unconditionally, and Stage-4-only
    cross-file gates (G2+, G15, G11, cross-references) ran at draft time
    too. Reproduced directly for boundary, interaction, and a resolved
    conflict-resolution draft before _select_draft_validate_fn was given
    dedicated, per-type draft validators (scripts/validate_*.py's own
    validate_draft_data()).

    These tests exercise pipeline._select_draft_validate_fn directly
    rather than through the full cmd_draft CLI, since only evidence and
    boundary (prompts/stage-3-boundary-drafting.md) have a real Stage 0/3
    prompt template today -- interaction/exemption/protocol-debt/
    conflict-resolution templates are #41-#44, follow-up work. See
    CmdDraftBoundaryEndToEndTest below for the CLI-level equivalent of
    the boundary cases here."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.tmp.name)
        specs = self.workspace / "crate_a" / "specs"
        specs.mkdir(parents=True)
        (self.workspace / "crate_a" / "specs" / "_boundaries").mkdir(parents=True)
        (self.workspace / "crate_a" / "specs" / "_interactions").mkdir(parents=True)
        (self.workspace / "crate_a" / "specs" / "_exemptions").mkdir(parents=True)
        (self.workspace / "crate_a" / "specs" / "_protocol_debt").mkdir(parents=True)
        (self.workspace / "crate_a" / "specs" / "_bridges").mkdir(parents=True)
        (self.workspace / "crate_a" / "specs" / "_witnesses").mkdir(parents=True)
        (self.workspace / "evidence").mkdir(parents=True)
        (self.workspace / "specs" / "_conflicts").mkdir(parents=True)
        (self.workspace / "specs" / "_closure").mkdir(parents=True)
        concept = json.loads(
            (ROOT / "tests/fixtures/boundary_contracts/valid_crate/specs/task_queue.json").read_text()
        )
        (self.workspace / "crate_a" / "specs" / "task_queue.json").write_text(json.dumps(concept))
        scheduler = {**concept, "concept": "Scheduler"}
        (self.workspace / "crate_a" / "specs" / "scheduler.json").write_text(json.dumps(scheduler))
        self._write_real_evidence("E-0143")
        self._write_real_evidence("E-0201")

    def tearDown(self):
        self.tmp.cleanup()

    def _write_real_evidence(self, evidence_id: str) -> None:
        (self.workspace / "evidence" / f"{evidence_id}.json").write_text(json.dumps({
            "schema_version": "1.0",
            "id": evidence_id,
            "kind": "source-artifact",
            "claim": "placeholder claim",
            "origin": {
                "repository": "https://example.com/repro",
                "commit": "a1b2c3d",
                "symbol": "TaskQueue::pop_ready",
                "path": "src/queue.cpp",
                "content_hash": "sha256:" + "0" * 64,
                "line_hint": "118-160",
            },
            "semantic_disposition": "required",
            "lifecycle": "accepted",
            "confidence": "high",
            "mode": "R",
        }))

    def _findings(self, target: Path, data: dict):
        validate_fn = pipeline._select_draft_validate_fn(target, self.workspace, VALID_DESCRIPTOR)
        return validate_fn(target, data)

    def test_valid_pre_review_boundary_draft_passes(self):
        """External review's exact repro: 'Boundary draft: rejected
        because review is missing.'"""
        target = self.workspace / "crate_a" / "specs" / "_boundaries" / "scheduler_dispatch__to__task_queue_pop_ready.json"
        data = {
            "schema_version": "1.0",
            "boundary_id": "scheduler_dispatch__to__task_queue_pop_ready",
            "caller": {"concept": "Scheduler", "method": "dispatch"},
            "callee": {"concept": "TaskQueue", "method": "pop_ready"},
            "callee_guarantees": ["TaskQueue.C003"],
        }
        self.assertEqual(self._findings(target, data), [])

    def test_boundary_draft_with_model_supplied_review_is_rejected(self):
        target = self.workspace / "crate_a" / "specs" / "_boundaries" / "scheduler_dispatch__to__task_queue_pop_ready.json"
        data = {
            "schema_version": "1.0",
            "boundary_id": "scheduler_dispatch__to__task_queue_pop_ready",
            "caller": {"concept": "Scheduler", "method": "dispatch"},
            "callee": {"concept": "TaskQueue", "method": "pop_ready"},
            "callee_guarantees": ["TaskQueue.C003"],
            "review": {"reviewer": "a-model-should-not-write-this", "reviewed_at": "2026-09-02"},
        }
        findings = self._findings(target, data)
        self.assertTrue(any("must not include its own" in f.reason for f in findings), [str(f) for f in findings])

    def test_boundary_draft_g2_plus_adversary_case_not_flagged_at_draft_time(self):
        """G2+ needs specs_search_root (cross-file) and is excluded from
        immediate feedback -- an adversary-case guarantee that approve()
        rejects (CmdApproveIntegrationTest.
        test_g2_plus_failure_is_refused_and_writes_nothing) is not this
        function's job."""
        target = self.workspace / "crate_a" / "specs" / "_boundaries" / "scheduler_dispatch__to__task_queue_pop_ready.json"
        data = {
            "schema_version": "1.0",
            "boundary_id": "scheduler_dispatch__to__task_queue_pop_ready",
            "caller": {"concept": "Scheduler", "method": "dispatch"},
            "callee": {"concept": "TaskQueue", "method": "pop_ready"},
            "callee_guarantees": ["TaskQueue.A006"],
        }
        self.assertEqual(self._findings(target, data), [])

    def test_valid_pre_review_interaction_draft_passes(self):
        """External review's exact repro: 'Interaction draft: rejected
        because review is missing.'"""
        target = self.workspace / "crate_a" / "specs" / "_interactions" / "I-SCHED-TQ-001.json"
        data = {
            "schema_version": "1.0",
            "interaction_id": "I-SCHED-TQ-001",
            "caller": {"concept": "Scheduler", "method": "dispatch"},
            "callee": {"concept": "TaskQueue", "method": "pop_ready"},
            "edge_class": ["stateful"],
            "eligibility": "boundary-required",
            "rationale": "dispatch relies on pop_ready's return discipline",
            "protocol_class": "pairwise",
            "realization": REALIZATION,
        }
        self.assertEqual(self._findings(target, data), [])

    def test_interaction_draft_and_approval_dispatchers_enforce_verifier_policy(self):
        """Chainlink #151: both sides of the actual pipeline dispatch must
        pass descriptor policy to the interaction validator. A reliance
        accepting Creusot-only evidence cannot pass when the callee cluster
        is owned by Kani."""
        specs = self.workspace / "crate_a" / "specs"
        concept = json.loads(
            (ROOT / "tests/fixtures/boundary_contracts/valid_crate/specs/task_queue.json").read_text()
        )
        scheduler = {**concept, "concept": "Scheduler", "verifier": "kani"}
        task_queue = {**concept, "concept": "TaskQueue", "verifier": "kani"}
        (specs / "scheduler.json").write_text(json.dumps(scheduler))
        (specs / "task_queue.json").write_text(json.dumps(task_queue))
        descriptor = json.loads(json.dumps(VALID_DESCRIPTOR))
        descriptor["verifier_policy"] = {"default": "kani"}

        target = specs / "_interactions" / "I-SCHED-TQ-001.json"
        interaction = json.loads(
            (ROOT / "tests/fixtures/interactions/valid/specs/_interactions/I-SCHED-TQ-001.json").read_text()
        )
        interaction["reliances"][0]["required_assurance"]["accepted_evidence_kinds"] = [
            "creusot-deductive-check"
        ]
        draft = {key: value for key, value in interaction.items() if key != "review"}

        draft_validate = pipeline._select_draft_validate_fn(target, self.workspace, descriptor)
        draft_findings = draft_validate(target, draft)
        self.assertTrue(
            any(f.gate == "G2-policy" and f.severity == "error" for f in draft_findings),
            [str(f) for f in draft_findings],
        )

        approve_validate = pipeline._select_validate_fn(target, self.workspace, descriptor)
        approve_findings = approve_validate(target, interaction)
        self.assertTrue(
            any(f.gate == "G2-policy" and f.severity == "error" for f in approve_findings),
            [str(f) for f in approve_findings],
        )

    def test_interaction_draft_with_model_supplied_review_is_rejected(self):
        target = self.workspace / "crate_a" / "specs" / "_interactions" / "I-SCHED-TQ-001.json"
        data = {
            "schema_version": "1.0",
            "interaction_id": "I-SCHED-TQ-001",
            "caller": {"concept": "Scheduler", "method": "dispatch"},
            "callee": {"concept": "TaskQueue", "method": "pop_ready"},
            "edge_class": ["stateful"],
            "eligibility": "boundary-required",
            "rationale": "dispatch relies on pop_ready's return discipline",
            "protocol_class": "pairwise",
            "realization": REALIZATION,
            "review": {"reviewer": "a-model-should-not-write-this", "reviewed_at": "2026-09-02"},
        }
        findings = self._findings(target, data)
        self.assertTrue(any("must not include its own" in f.reason for f in findings), [str(f) for f in findings])

    def test_interaction_draft_computed_eligibility_mismatch_still_caught(self):
        """check_computed_eligibility is G1b, self-contained -- still
        part of immediate feedback (plan.md's own "cheap ... eligibility
        checks" language)."""
        target = self.workspace / "crate_a" / "specs" / "_interactions" / "I-SCHED-TQ-001.json"
        data = {
            "schema_version": "1.0",
            "interaction_id": "I-SCHED-TQ-001",
            "caller": {"concept": "Scheduler", "method": "dispatch"},
            "callee": {"concept": "TaskQueue", "method": "pop_ready"},
            "edge_class": ["stateful"],
            "eligibility": "ignore",
            "rationale": "dispatch relies on pop_ready's return discipline",
            "protocol_class": "pairwise",
            "realization": REALIZATION,
        }
        findings = self._findings(target, data)
        self.assertTrue(
            any("does not match the value computed" in f.reason for f in findings), [str(f) for f in findings]
        )

    def test_interaction_draft_non_pairwise_with_no_debt_record_not_flagged_at_draft_time(self):
        """G15 needs cross-file protocol-debt context and is excluded
        from immediate feedback -- approve() still rejects it (see
        test_approve_non_pairwise_interaction_with_no_debt_record_is_refused)."""
        target = self.workspace / "crate_a" / "specs" / "_interactions" / "I-SCHED-TQ-004.json"
        data = {
            "schema_version": "1.0",
            "interaction_id": "I-SCHED-TQ-004",
            "caller": {"concept": "Scheduler", "method": "dispatch"},
            "callee": {"concept": "TaskQueue", "method": "pop_ready"},
            "edge_class": ["stateful"],
            "eligibility": "boundary-required",
            "rationale": "dispatch relies on pop_ready's return discipline",
            "protocol_class": "non-pairwise",
            "realization": REALIZATION,
            "reliances": [{
                "obligation_id": "TaskQueue.C003",
                "required_assurance": {
                    "required_claims": ["postcondition-holds"],
                    "accepted_evidence_kinds": ["creusot-deductive-check"],
                    "minimum_scope": {"input_domain": "queue_len_le_8"},
                    "trust_policy": {"assumptions_allowed": []},
                },
            }],
        }
        findings = self._findings(target, data)
        self.assertFalse(
            [f for f in findings if f.severity == "error" or f.gate == "G15"],
            [str(f) for f in findings],
        )

    def test_valid_pre_review_exemption_draft_passes(self):
        target = self.workspace / "crate_a" / "specs" / "_exemptions" / "I-SCHED-TQ-002.json"
        data = {
            "schema_version": "1.0",
            "interaction_id": "I-SCHED-TQ-002",
            "rationale": "Prototype scaffolding boundary, tracked for removal (chainlink:#41)",
        }
        self.assertEqual(self._findings(target, data), [])

    def test_exemption_draft_with_model_supplied_review_is_rejected(self):
        target = self.workspace / "crate_a" / "specs" / "_exemptions" / "I-SCHED-TQ-002.json"
        data = {
            "schema_version": "1.0",
            "interaction_id": "I-SCHED-TQ-002",
            "rationale": "Prototype scaffolding boundary, tracked for removal (chainlink:#41)",
            "review": {"reviewer": "a-model-should-not-write-this", "reviewed_at": "2026-09-02"},
        }
        findings = self._findings(target, data)
        self.assertTrue(any("must not include its own" in f.reason for f in findings), [str(f) for f in findings])

    def test_valid_pre_review_protocol_debt_draft_passes(self):
        target = self.workspace / "crate_a" / "specs" / "_protocol_debt" / "I-SCHED-TQ-003.json"
        data = {
            "schema_version": "1.0",
            "interaction_id": "I-SCHED-TQ-003",
            "rationale": "Multi-step handshake protocol, not yet modeled",
            "no_promoted_obligation_depends_on_protocol": True,
            "no_work_package_touches_its_path": True,
            "no_release_claim_includes_it": True,
            "tracking_issue": "chainlink:#99",
        }
        self.assertEqual(self._findings(target, data), [])

    def test_protocol_debt_draft_for_nonexistent_interaction_not_flagged_at_draft_time(self):
        """check_interaction_cross_reference needs interactions_by_id
        (cross-file, gate G2) -- not this function's job."""
        target = self.workspace / "crate_a" / "specs" / "_protocol_debt" / "I-DOES-NOT-EXIST.json"
        data = {
            "schema_version": "1.0",
            "interaction_id": "I-DOES-NOT-EXIST",
            "rationale": "Multi-step handshake protocol, not yet modeled",
            "no_promoted_obligation_depends_on_protocol": True,
            "no_work_package_touches_its_path": True,
            "no_release_claim_includes_it": True,
            "tracking_issue": "chainlink:#99",
        }
        self.assertEqual(self._findings(target, data), [])

    def test_valid_pre_review_resolved_conflict_draft_passes(self):
        """External review's exact repro: 'Resolved conflict draft:
        rejected because review is missing' -- the schema's own
        status=='resolved' if/then requires resolution AND review; a
        Stage 3 proposal legitimately has the former without the latter
        yet."""
        target = self.workspace / "specs" / "_conflicts" / "EC-004.json"
        data = {
            "schema_version": "1.0",
            "conflict_id": "EC-004",
            "evidence": ["E-0143", "E-0201"],
            "status": "resolved",
            "resolution": {
                "selected_authority": "E-0201",
                "disposition_of_other": "incidental",
                "rationale": "compatibility policy: do not preserve the legacy defect",
            },
        }
        self.assertEqual(self._findings(target, data), [])

    def test_unresolved_conflict_draft_not_flagged_by_g11_at_draft_time(self):
        """G11 ('only unresolved conflicts block') is plan.md's own Stage
        4 promotion gate -- an unresolved draft is a legitimate Stage 3
        output (surfacing the conflict for a human), not something to
        reject before it's even staged."""
        target = self.workspace / "specs" / "_conflicts" / "EC-004.json"
        data = {
            "schema_version": "1.0",
            "conflict_id": "EC-004",
            "evidence": ["E-0143", "E-0201"],
            "status": "unresolved",
        }
        self.assertEqual(self._findings(target, data), [])

    def test_conflict_draft_with_model_supplied_review_is_rejected(self):
        target = self.workspace / "specs" / "_conflicts" / "EC-004.json"
        data = {
            "schema_version": "1.0",
            "conflict_id": "EC-004",
            "evidence": ["E-0143", "E-0201"],
            "status": "resolved",
            "resolution": {
                "selected_authority": "E-0201",
                "disposition_of_other": "incidental",
                "rationale": "compatibility policy: do not preserve the legacy defect",
            },
            "review": {"reviewer": "a-model-should-not-write-this", "reviewed_at": "2026-09-02"},
        }
        findings = self._findings(target, data)
        self.assertTrue(any("must not include its own" in f.reason for f in findings), [str(f) for f in findings])

    def test_conflict_draft_dangling_evidence_not_flagged_at_draft_time(self):
        """check_evidence_cross_reference needs evidence_ids (cross-file)
        -- not this function's job at draft time; approve() still catches
        it (see test_approve_conflict_resolution_with_dangling_evidence_is_refused)."""
        target = self.workspace / "specs" / "_conflicts" / "EC-005.json"
        data = {
            "schema_version": "1.0",
            "conflict_id": "EC-005",
            "evidence": ["E-9999", "E-0201"],
            "status": "unresolved",
        }
        self.assertEqual(self._findings(target, data), [])

    def test_valid_pre_review_bridge_draft_passes(self):
        target = self.workspace / "crate_a" / "specs" / "_bridges" / "BR-SCHED-TQ-001.json"
        data = {
            "schema_version": "1.0",
            "bridge_id": "BR-SCHED-TQ-001",
            "boundary_id": "scheduler_dispatch__to__task_queue_pop_ready",
            "callee_requirement": "TaskQueue.C003",
            "available_contract_facts": [
                {"obligation_id": "Scheduler.C010", "role": "caller-precondition"},
            ],
            "target_expression": "TaskQueue.pop_ready(args, callee_state)",
            "protocol_class": "pairwise",
            "bridge_logic": {
                "bindings": {"caller_self": "Scheduler"},
                "premises": ["caller_self.ready()"],
                "conclusion": {"obligation_id": "TaskQueue.C003"},
            },
        }
        self.assertEqual(self._findings(target, data), [])

    def test_bridge_draft_with_model_supplied_review_is_rejected(self):
        target = self.workspace / "crate_a" / "specs" / "_bridges" / "BR-SCHED-TQ-001.json"
        data = {
            "schema_version": "1.0",
            "bridge_id": "BR-SCHED-TQ-001",
            "boundary_id": "scheduler_dispatch__to__task_queue_pop_ready",
            "callee_requirement": "TaskQueue.C003",
            "available_contract_facts": [],
            "target_expression": "TaskQueue.pop_ready(args, callee_state)",
            "protocol_class": "pairwise",
            "bridge_logic": {
                "bindings": {"caller_self": "Scheduler"},
                "premises": ["caller_self.ready()"],
                "conclusion": {"obligation_id": "TaskQueue.C003"},
            },
            "review": {"reviewer": "a-model-should-not-write-this", "reviewed_at": "2026-09-02"},
        }
        findings = self._findings(target, data)
        self.assertTrue(any("must not include its own" in f.reason for f in findings), [str(f) for f in findings])

    def test_bridge_draft_conclusion_mismatch_still_caught(self):
        """check_conclusion_consistency is G1b, self-contained -- still
        part of immediate feedback, mirroring
        test_interaction_draft_computed_eligibility_mismatch_still_caught."""
        target = self.workspace / "crate_a" / "specs" / "_bridges" / "BR-SCHED-TQ-001.json"
        data = {
            "schema_version": "1.0",
            "bridge_id": "BR-SCHED-TQ-001",
            "boundary_id": "scheduler_dispatch__to__task_queue_pop_ready",
            "callee_requirement": "TaskQueue.C003",
            "available_contract_facts": [],
            "target_expression": "TaskQueue.pop_ready(args, callee_state)",
            "protocol_class": "pairwise",
            "bridge_logic": {
                "bindings": {"caller_self": "Scheduler"},
                "premises": ["caller_self.ready()"],
                "conclusion": {"obligation_id": "TaskQueue.C099"},
            },
        }
        findings = self._findings(target, data)
        self.assertTrue(
            any("does not match bridge_logic.conclusion.obligation_id" in f.reason for f in findings),
            [str(f) for f in findings],
        )

    def test_bridge_draft_dangling_boundary_not_flagged_at_draft_time(self):
        """G2 needs boundaries_by_id (cross-file) -- not this function's
        job at draft time; validate-bridge still catches it (see
        CmdValidateBridgeIntegrationTest.test_dangling_boundary_fails)."""
        target = self.workspace / "crate_a" / "specs" / "_bridges" / "BR-SCHED-TQ-001.json"
        data = {
            "schema_version": "1.0",
            "bridge_id": "BR-SCHED-TQ-001",
            "boundary_id": "does_not_exist",
            "callee_requirement": "TaskQueue.C003",
            "available_contract_facts": [],
            "target_expression": "TaskQueue.pop_ready(args, callee_state)",
            "protocol_class": "pairwise",
            "bridge_logic": {
                "bindings": {"caller_self": "Scheduler"},
                "premises": ["caller_self.ready()"],
                "conclusion": {"obligation_id": "TaskQueue.C003"},
            },
        }
        self.assertEqual(self._findings(target, data), [])

    def test_valid_pre_review_witness_draft_passes(self):
        """chainlink #31's witness branch was missing from
        _select_draft_validate_fn -- a witness draft would fail with
        'no draft validator recognizes target' even though the approve-time
        dispatcher has recognized witnesses since #31."""
        target = self.workspace / "crate_a" / "specs" / "_witnesses" / "task_queue.load_factor.json"
        data = {
            "schema_version": "1.0",
            "witness_id": "W-TQ-LOAD-FACTOR",
            "concept": "TaskQueue",
            "query": "load_factor",
            "fixture": {
                "fixture_id": "FX-TQ-LOAD-FACTOR-001",
                "seed": 42,
                "description": "A fixture with a known load factor",
            },
            "renderer": "scalar_field_svg",
            "expectation": {
                "renderer": "scalar_field_svg",
                "coverage_region": "full-grid",
                "value_distribution": "must-vary",
                "fixture_family": "FX-TQ-LOAD-FACTOR-001",
            },
            "determinism": {
                "value_hash": "sha256:" + "a" * 64,
                "claim": "byte-identical-across-runs",
                "platforms": ["x86_64-unknown-linux-gnu"],
            },
            "output": {
                "path": "docs/witnesses/task_queue.load_factor.svg",
                "render_hash": "sha256:" + "b" * 64,
                "renderer_actual": "scalar_field_svg",
            },
        }
        self.assertEqual(self._findings(target, data), [])

    def test_witness_draft_with_model_supplied_review_is_rejected(self):
        target = self.workspace / "crate_a" / "specs" / "_witnesses" / "task_queue.load_factor.json"
        data = {
            "schema_version": "1.0",
            "witness_id": "W-TQ-LOAD-FACTOR",
            "concept": "TaskQueue",
            "query": "load_factor",
            "fixture": {
                "fixture_id": "FX-TQ-LOAD-FACTOR-001",
                "seed": 42,
                "description": "A fixture with a known load factor",
            },
            "renderer": "scalar_field_svg",
            "expectation": {
                "renderer": "scalar_field_svg",
                "coverage_region": "full-grid",
                "value_distribution": "must-vary",
                "fixture_family": "FX-TQ-LOAD-FACTOR-001",
            },
            "determinism": {
                "value_hash": "sha256:" + "a" * 64,
                "claim": "byte-identical-across-runs",
                "platforms": ["x86_64-unknown-linux-gnu"],
            },
            "output": {
                "path": "docs/witnesses/task_queue.load_factor.svg",
                "render_hash": "sha256:" + "b" * 64,
                "renderer_actual": "scalar_field_svg",
            },
            "review": {"reviewer": "a-model-should-not-write-this", "reviewed_at": "2026-09-02"},
        }
        findings = self._findings(target, data)
        self.assertTrue(any("must not include its own" in f.reason for f in findings), [str(f) for f in findings])

    def test_witness_draft_renderer_mismatch_still_caught(self):
        """check_renderer_consistency is G1b, self-contained -- still part
        of immediate feedback."""
        target = self.workspace / "crate_a" / "specs" / "_witnesses" / "task_queue.load_factor.json"
        data = {
            "schema_version": "1.0",
            "witness_id": "W-TQ-LOAD-FACTOR",
            "concept": "TaskQueue",
            "query": "load_factor",
            "fixture": {
                "fixture_id": "FX-TQ-LOAD-FACTOR-001",
                "seed": 42,
                "description": "A fixture with a known load factor",
            },
            "renderer": "scalar_field_svg",
            "expectation": {
                "renderer": "text_fallback",
                "coverage_region": "full-grid",
                "value_distribution": "must-vary",
                "fixture_family": "FX-TQ-LOAD-FACTOR-001",
            },
            "determinism": {
                "value_hash": "sha256:" + "a" * 64,
                "claim": "byte-identical-across-runs",
                "platforms": ["x86_64-unknown-linux-gnu"],
            },
            "output": {
                "path": "docs/witnesses/task_queue.load_factor.svg",
                "render_hash": "sha256:" + "b" * 64,
                "renderer_actual": "scalar_field_svg",
            },
        }
        findings = self._findings(target, data)
        self.assertTrue(
            any("does not match renderer" in f.reason for f in findings),
            [str(f) for f in findings],
        )

    def test_valid_pre_review_concept_spec_draft_passes(self):
        """chainlink #80: concept specs had no draft template and no
        draft-time validator -- _select_draft_validate_fn now recognizes
        them at <crate_dir>/specs/<snake_case(concept)>.json."""
        target = self.workspace / "crate_a" / "specs" / "task_queue.json"
        data = {
            "schema_version": "1.0",
            "concept": "TaskQueue",
            "cluster": "data-model",
            "english_description": "A priority queue of tasks ordered by deadline",
            "verifier": "creusot",
            "queries": [
                {
                    "english": "Returns the number of tasks in the queue",
                    "rust_sig": "fn len(&self) -> usize",
                    "pure": True,
                    "witness_required": False,
                },
            ],
            "commands": [
                {
                    "english": "Adds a task to the queue",
                    "rust_sig": "fn push(&mut self, task: Task)",
                },
            ],
            "constraints": [
                {
                    "english": "The queue is never empty after a push",
                    "logic": "self.len() > 0",
                    "kind": "postcondition",
                    "source": "hand",
                    "id": "C001",
                },
            ],
            "adversary_table": [
                {
                    "scenario": "Pushing a task with a deadline in the past",
                    "violates": "deadline ordering",
                    "resolution": "reject",
                },
            ],
        }
        self.assertEqual(self._findings(target, data), [])

    def test_concept_spec_draft_with_model_supplied_review_is_rejected(self):
        target = self.workspace / "crate_a" / "specs" / "task_queue.json"
        data = {
            "schema_version": "1.0",
            "concept": "TaskQueue",
            "cluster": "data-model",
            "english_description": "A priority queue of tasks ordered by deadline",
            "verifier": "creusot",
            "queries": [
                {
                    "english": "Returns the number of tasks in the queue",
                    "rust_sig": "fn len(&self) -> usize",
                    "pure": True,
                },
            ],
            "commands": [
                {
                    "english": "Adds a task to the queue",
                    "rust_sig": "fn push(&mut self, task: Task)",
                },
            ],
            "constraints": [
                {
                    "english": "The queue is never empty after a push",
                    "logic": "self.len() > 0",
                    "kind": "postcondition",
                    "source": "hand",
                },
            ],
            "adversary_table": [
                {
                    "scenario": "Pushing a task with a deadline in the past",
                    "violates": "deadline ordering",
                    "resolution": "reject",
                },
            ],
            "review": {"reviewer": "a-model-should-not-write-this", "reviewed_at": "2026-09-02"},
        }
        findings = self._findings(target, data)
        self.assertTrue(any("must not include its own" in f.reason for f in findings), [str(f) for f in findings])

    def test_concept_spec_draft_named_wrong_is_refused(self):
        """chainlink #105: `<snake_case(concept)>.json` is the name
        concept-to-code itself resolves a concept at (the vendored schema's
        own `implements[].crate` description says so), and the template had
        documented it while nothing enforced it. The approve-time G1b is
        the one that matters -- a promoted spec under the wrong name is a
        spec `spec_workspace.py` will not find -- but draft-time feedback
        is where the author can still act on it."""
        target = self.workspace / "crate_a" / "specs" / "not_the_concept.json"
        data = {
            "schema_version": "1.0",
            "concept": "TaskQueue",
            "cluster": "data-model",
            "english_description": "A priority queue of tasks ordered by deadline",
            "verifier": "creusot",
            "queries": [
                {"english": "Returns the number of tasks", "rust_sig": "fn len(&self) -> usize", "pure": True},
            ],
            "commands": [
                {"english": "Adds a task to the queue", "rust_sig": "fn push(&mut self, task: Task)"},
            ],
            "constraints": [
                {"english": "The queue is never empty", "logic": "self.len() > 0", "kind": "postcondition"},
            ],
            "adversary_table": [
                {"scenario": "A deadline in the past", "violates": "ordering", "resolution": "reject"},
            ],
        }
        findings = self._findings(target, data)
        self.assertTrue(
            any("does not match this spec's own concept" in f.reason for f in findings),
            [str(f) for f in findings],
        )

    def test_a_target_outside_the_declared_search_root_is_refused_not_a_traceback(self):
        """chainlink #105: the concept-spec branch asked
        `is_underscore_artifact_path(target, specs_search_root)`, which
        resolves containment with `Path.relative_to` and therefore raised
        an unhandled ValueError for a target under the crate but NOT under
        the declared search root -- a descriptor may declare one that does
        not contain its crate, and the answer has to be the dispatcher's
        refusal naming what it does validate, never a traceback (chainlink
        #83's rule, on a new input)."""
        descriptor = json.loads(json.dumps(VALID_DESCRIPTOR))
        descriptor["crates"][0]["specs_search_root"] = "elsewhere"
        target = self.workspace / "crate_a" / "specs" / "task_queue.json"
        with self.assertRaises(pipeline.PipelineError) as ctx:
            pipeline._select_draft_validate_fn(target, self.workspace, descriptor)
        self.assertIn("no draft validator recognizes target", str(ctx.exception))
        self.assertIn("concept specs at", str(ctx.exception))

    def test_valid_pre_review_closure_profile_draft_passes(self):
        """Chainlink #98: specs/_closure/ is now wired into
        _select_draft_validate_fn -- before this, hand-writing the file
        directly was the only way a closure profile or degradation record
        could ever come to exist."""
        target = self.workspace / "specs" / "_closure" / "scheduler-core.json"
        data = {
            "schema_version": "1.0",
            "cluster": "scheduler-core",
            "closure_kind": "deductive",
            "work_packages": ["WP-SCHED-001"],
            "conditions": {
                "single_verifier_system": True,
                "owning_verifier": "creusot",
                "protocol_class_all_pairwise": True,
                "unresolved_indirect_calls_at_or_above_medium": 0,
                "generic_callees_type_universal_or_creusot_owned": True,
                "transitive_assumptions_within_policy": True,
                "scc_wellfoundedness_discharged": "not-applicable",
            },
        }
        self.assertEqual(self._findings(target, data), [])

    def test_closure_profile_draft_with_model_supplied_review_is_rejected(self):
        target = self.workspace / "specs" / "_closure" / "scheduler-core.json"
        data = {
            "schema_version": "1.0",
            "cluster": "scheduler-core",
            "closure_kind": "deductive",
            "work_packages": ["WP-SCHED-001"],
            "conditions": {
                "single_verifier_system": True,
                "owning_verifier": "creusot",
                "protocol_class_all_pairwise": True,
                "unresolved_indirect_calls_at_or_above_medium": 0,
                "generic_callees_type_universal_or_creusot_owned": True,
                "transitive_assumptions_within_policy": True,
                "scc_wellfoundedness_discharged": "not-applicable",
            },
            "review": {"reviewer": "a-model-should-not-write-this", "reviewed_at": "2026-09-02"},
        }
        findings = self._findings(target, data)
        self.assertTrue(any("must not include its own" in f.reason for f in findings), [str(f) for f in findings])

    def test_valid_pre_review_degradation_record_draft_passes(self):
        target = self.workspace / "specs" / "_closure" / "scheduler-core.degradation.json"
        data = {
            "schema_version": "1.0",
            "cluster": "scheduler-core",
            "failed_conditions": ["single_verifier_system"],
            "affected_edges": ["scheduler_dispatch__to__task_queue_pop_ready"],
            "ceiling": "harness-tested",
            "capability_gap": "CG1",
            "tracking_issue": "chainlink:713",
        }
        self.assertEqual(self._findings(target, data), [])

    def test_degradation_record_draft_with_model_supplied_review_is_rejected(self):
        """#94's own pilot defect reduced to a draft-time check: a model
        (or a human pasting a hand-written block) cannot assert its own
        sign-off -- only approve() attaches `review`, after a human
        reviewer signs off through the sanctioned path."""
        target = self.workspace / "specs" / "_closure" / "scheduler-core.degradation.json"
        data = {
            "schema_version": "1.0",
            "cluster": "scheduler-core",
            "failed_conditions": ["single_verifier_system"],
            "affected_edges": ["scheduler_dispatch__to__task_queue_pop_ready"],
            "ceiling": "harness-tested",
            "tracking_issue": "chainlink:713",
            "review": {"reviewer": "nobody-reviewed-this", "reviewed_at": "1999-01-01"},
        }
        findings = self._findings(target, data)
        self.assertTrue(any("must not include its own" in f.reason for f in findings), [str(f) for f in findings])

    def test_malformed_degradation_draft_is_flagged_at_draft_time(self):
        """failed_conditions as a string is G1a's own shape check
        (check_failed_conditions_shape), not deferred to approve time --
        immediate Stage 0/3 feedback, plan.md §6.1."""
        target = self.workspace / "specs" / "_closure" / "scheduler-core.degradation.json"
        data = {
            "schema_version": "1.0",
            "cluster": "scheduler-core",
            "failed_conditions": "single_verifier_system",
            "affected_edges": ["scheduler_dispatch__to__task_queue_pop_ready"],
            "ceiling": "harness-tested",
            "tracking_issue": "chainlink:713",
        }
        findings = self._findings(target, data)
        self.assertTrue(any("failed_conditions" in str(f) for f in findings), [str(f) for f in findings])


class CmdDraftBoundaryEndToEndTest(unittest.TestCase):
    """CLI-level counterpart to SelectDraftValidateFnTest's boundary
    cases, exercising the real cmd_draft path (prompts/stage-3-boundary-drafting.md
    already exists, unlike interaction/exemption/protocol-debt/
    conflict-resolution) through a real subprocess stub backend --
    proves the fix holds through the actual entrypoint, not just a
    direct call to the dispatcher."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.tmp.name)
        (self.workspace / "crate_a" / "specs" / "_boundaries").mkdir(parents=True)
        self.descriptor_path = self.workspace / "project-descriptor.json"

    def tearDown(self):
        self.tmp.cleanup()

    def _write_stub_backend(self) -> Path:
        script = (
            "import sys\n"
            "sys.stdin.read()\n"
            'print(\'{"schema_version": "1.0", "boundary_id": '
            '"scheduler_dispatch__to__task_queue_pop_ready", '
            '"caller": {"concept": "Scheduler", "method": "dispatch"}, '
            '"callee": {"concept": "TaskQueue", "method": "pop_ready"}, '
            "\"callee_guarantees\": [\"TaskQueue.C003\"]}')\n"
        )
        with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as f:
            f.write(script)
            path = Path(f.name)
        self.addCleanup(path.unlink)
        return path

    def test_valid_pre_review_boundary_draft_passes_through_cmd_draft_itself(self):
        stub = self._write_stub_backend()
        descriptor = dict(VALID_DESCRIPTOR)
        descriptor["llm_backend"] = {"kind": "claude", "command": f"{sys.executable} {stub}"}
        # `draft` refuses a destination outside allowed_roots unless the
        # destination is a supported artifact route inside a declared
        # protected root. Crate spec trees are protected content in a real
        # descriptor; declare that boundary here so this test exercises the
        # drafting path rather than the write-scope refusal.
        descriptor["write_set"] = {
            "allowed_roots": [],
            "protected_roots": ["crate_a/specs/_boundaries/**"],
        }
        self.descriptor_path.write_text(json.dumps(descriptor))
        target = self.workspace / "crate_a" / "specs" / "_boundaries" / "scheduler_dispatch__to__task_queue_pop_ready.json"

        rc = pipeline.main([
            "--workspace", str(self.workspace),
            "--descriptor", str(self.descriptor_path),
            "draft", "3", "boundary-drafting", str(target),
            "--var", "caller_concept=Scheduler",
            "--var", "caller_method=dispatch",
            "--var", "callee_concept=TaskQueue",
            "--var", "callee_method=pop_ready",
            "--var", "caller_concept_snake=scheduler",
            "--var", "callee_concept_snake=task_queue",
            "--var", "caller_spec={}",
            "--var", "callee_spec={}",
            "--var", "reliance_policy=(policy text)",
            "--var", "prior_artifact=(none)",
            "--var", "finding=(none)",
        ])
        self.assertEqual(rc, 0)
        self.assertTrue(target.with_suffix(".json.draft").exists())


_INTERACTION_STUB_BACKEND_TEMPLATE = """
import json
import re
import sys

prompt = sys.stdin.read()
m = re.search(r"must equal `?([A-Za-z0-9_-]+)\\.json`?", prompt)
interaction_id = m.group(1) if m else "MISSING"

record = __FIELDS__
record["interaction_id"] = interaction_id
print(json.dumps(record))
"""


class CmdDraftInteractionEndToEndTest(unittest.TestCase):
    """CLI-level end-to-end coverage for chainlink #41: cmd_draft's real
    Stage 3 path (prompts/stage-3-interaction-drafting.md) through a real
    subprocess stub backend, mirroring CmdDraftBoundaryEndToEndTest and
    CmdDraftEndToEndTest exactly. The stub derives `interaction_id` from
    a marker the template itself produces after substitution (the
    "Filename" section's "must equal {{interaction_id}}.json exactly"),
    so that field is proven to have flowed through render_prompt ->
    subprocess stdin -> stdout -> parse_llm_json_output, not asserted
    from a value hardcoded in the test.

    cmd_draft's own immediate validation (_select_draft_validate_fn ->
    validate_interaction.validate_draft_data) deliberately excludes G15
    and R2 -- both are cross-file Stage 4 concerns -- so a generated
    interaction draft does not need a covering boundary contract or
    protocol-debt record to pass cmd_draft itself; only G1a/G1b (schema,
    naming, computed eligibility, reliance-obligation uniqueness) apply
    here. Full Stage 4 coverage is exercised separately by
    CmdApproveIntegrationTest's own interaction tests."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.tmp.name)
        (self.workspace / "crate_a" / "specs" / "_interactions").mkdir(parents=True)
        concept = json.loads(
            (ROOT / "tests/fixtures/boundary_contracts/valid_crate/specs/task_queue.json").read_text()
        )
        specs = self.workspace / "crate_a" / "specs"
        (specs / "task_queue.json").write_text(json.dumps(concept))
        (specs / "scheduler.json").write_text(json.dumps({**concept, "concept": "Scheduler"}))
        self.descriptor_path = self.workspace / "project-descriptor.json"

    def tearDown(self):
        self.tmp.cleanup()

    def _write_stub_backend(self, fields: dict) -> Path:
        script = _INTERACTION_STUB_BACKEND_TEMPLATE.replace("__FIELDS__", json.dumps(fields))
        with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as f:
            f.write(script)
            path = Path(f.name)
        self.addCleanup(path.unlink)
        return path

    def _write_descriptor(self, stub_path: Path) -> None:
        descriptor = dict(VALID_DESCRIPTOR)
        descriptor["llm_backend"] = {"kind": "claude", "command": f"{sys.executable} {stub_path}"}
        descriptor["write_set"] = {
            "allowed_roots": [],
            "protected_roots": ["crate_a/specs/**"],
        }
        self.descriptor_path.write_text(json.dumps(descriptor))

    def _run_draft(self, target: Path) -> int:
        return pipeline.main([
            "--workspace", str(self.workspace),
            "--descriptor", str(self.descriptor_path),
            "draft", "3", "interaction-drafting", str(target),
            "--var", f"interaction_id={target.stem}",
            "--var", "caller_concept=Scheduler",
            "--var", "caller_method=dispatch",
            "--var", "callee_concept=TaskQueue",
            "--var", "callee_method=pop_ready",
            "--var", "caller_spec={}",
            "--var", "callee_spec={}",
            "--var", "target_triple=x86_64-unknown-linux-gnu",
            "--var", "prior_artifact=(none)",
            "--var", "finding=(none)",
        ])

    def _linked_interaction_fields(self, evidence_id: str) -> dict:
        return {
            "schema_version": "1.0",
            "caller": {"concept": "Scheduler", "method": "dispatch"},
            "callee": {"concept": "TaskQueue", "method": "pop_ready"},
            "edge_class": ["import-only"],
            "eligibility": "inform",
            "rationale": "the edge consumes a declared data interface",
            "evidence_links": [evidence_id],
            "protocol_class": "pairwise",
            "realization": {
                "requirement": "required",
                "config_scope": {
                    "target": "x86_64-unknown-linux-gnu",
                    "features": ["default"],
                    "cfg": [],
                },
            },
        }

    def _write_valid_evidence(self, evidence_id: str) -> None:
        evidence = self.workspace / "evidence" / f"{evidence_id}.json"
        evidence.parent.mkdir(parents=True, exist_ok=True)
        evidence.write_text(json.dumps({
            "schema_version": "1.0",
            "id": evidence_id,
            "kind": "source-artifact",
            "claim": "the source behavior is recorded",
            "origin": {
                "repository": "https://example.com/repro",
                "commit": "a1b2c3d",
                "symbol": "TaskQueue::pop_ready",
                "path": "src/queue.cpp",
                "content_hash": "sha256:" + "0" * 64,
                "line_hint": "118-160",
            },
            "semantic_disposition": "required",
            "lifecycle": "accepted",
            "confidence": "high",
            "mode": "R",
        }))

    def test_draft_accepts_a_valid_workspace_evidence_reference(self):
        stub = self._write_stub_backend(self._linked_interaction_fields("E-0143"))
        self._write_descriptor(stub)
        self._write_valid_evidence("E-0143")
        target = self.workspace / "crate_a" / "specs" / "_interactions" / "I-SCHED-TQ-020.json"

        rc = self._run_draft(target)
        self.assertEqual(rc, 0)
        self.assertTrue(target.with_suffix(".json.draft").is_file())

    def test_draft_rejects_a_dangling_workspace_evidence_reference_before_staging(self):
        stub = self._write_stub_backend(self._linked_interaction_fields("E-999"))
        self._write_descriptor(stub)
        target = self.workspace / "crate_a" / "specs" / "_interactions" / "I-SCHED-TQ-021.json"
        output = io.StringIO()
        with redirect_stdout(output):
            rc = self._run_draft(target)
        self.assertEqual(rc, 1)
        self.assertIn("[G4/error]", output.getvalue())
        self.assertIn("E-999", output.getvalue())
        self.assertFalse(target.with_suffix(".json.draft").exists())

    def test_draft_does_not_treat_schema_invalid_evidence_as_a_valid_link(self):
        stub = self._write_stub_backend(self._linked_interaction_fields("E-0222"))
        self._write_descriptor(stub)
        invalid = self.workspace / "evidence" / "E-0222.json"
        invalid.parent.mkdir(parents=True, exist_ok=True)
        invalid.write_text(json.dumps({"schema_version": "1.0", "id": "E-0222"}))
        target = self.workspace / "crate_a" / "specs" / "_interactions" / "I-SCHED-TQ-022.json"
        output = io.StringIO()
        with redirect_stdout(output):
            rc = self._run_draft(target)
        self.assertEqual(rc, 1)
        self.assertIn("[G4/error]", output.getvalue())
        self.assertIn("E-0222", output.getvalue())
        self.assertFalse(target.with_suffix(".json.draft").exists())

    def test_generated_boundary_required_interaction_passes_cmd_drafts_own_validation(self):
        stub = self._write_stub_backend({
            "schema_version": "1.0",
            "caller": {"concept": "Scheduler", "method": "dispatch"},
            "callee": {"concept": "TaskQueue", "method": "pop_ready"},
            "edge_class": ["stateful"],
            "eligibility": "boundary-required",
            "rationale": "dispatch's postcondition depends on pop_ready's return discipline",
            "reliances": [
                {
                    "obligation_id": "TaskQueue.C003",
                    "required_assurance": {
                        "required_claims": ["postcondition-holds"],
                        "accepted_evidence_kinds": ["creusot-deductive-check"],
                        "minimum_scope": {"input_domain": "queue_len_le_8"},
                        "trust_policy": {"assumptions_allowed": []},
                    },
                }
            ],
            "protocol_class": "pairwise",
            "realization": {
                "requirement": "required",
                "config_scope": {
                    "target": "x86_64-unknown-linux-gnu",
                    "features": ["default"],
                    "cfg": [],
                },
            },
        })
        self._write_descriptor(stub)
        target = self.workspace / "crate_a" / "specs" / "_interactions" / "I-SCHED-TQ-010.json"

        rc = self._run_draft(target)
        self.assertEqual(rc, 0)

        draft_path = target.with_suffix(".json.draft")
        self.assertTrue(draft_path.exists())
        data = json.loads(draft_path.read_text())
        # Proves interaction_id genuinely flowed prompt -> subprocess ->
        # parsed output, not a value asserted straight from a hand-built
        # fixture.
        self.assertEqual(data["interaction_id"], "I-SCHED-TQ-010")

    def test_generated_interaction_with_computed_eligibility_mismatch_is_rejected_by_cmd_draft_itself(self):
        """Negative control: a stub backend that declares eligibility
        inconsistent with edge_class (G1b's computed-eligibility check,
        plan.md §5.2) must be rejected by cmd_draft's own immediate
        validation, not just by a later manual check -- proves the
        positive test's rc == 0 is a real pass, not a vacuously
        permissive check. Invalid output must not be left behind as a
        staged draft."""
        stub = self._write_stub_backend({
            "schema_version": "1.0",
            "caller": {"concept": "Scheduler", "method": "dispatch"},
            "callee": {"concept": "TaskQueue", "method": "pop_ready"},
            "edge_class": ["stateful"],  # computes to boundary-required
            "eligibility": "ignore",  # deliberately wrong
            "rationale": "dispatch's postcondition depends on pop_ready's return discipline",
            "protocol_class": "pairwise",
            "realization": {
                "requirement": "required",
                "config_scope": {
                    "target": "x86_64-unknown-linux-gnu",
                    "features": ["default"],
                    "cfg": [],
                },
            },
        })
        self._write_descriptor(stub)
        target = self.workspace / "crate_a" / "specs" / "_interactions" / "I-SCHED-TQ-011.json"

        rc = self._run_draft(target)
        self.assertEqual(rc, 1)

        draft_path = target.with_suffix(".json.draft")
        self.assertFalse(draft_path.exists(), "invalid output must never be staged")


class InteractionTemplateSchemaContractTest(unittest.TestCase):
    """prompts/stage-3-interaction-drafting.md documents its own output
    contract in a worked JSON example -- nothing mechanically keeps that
    prose in sync with docs/interaction-schema.json. External review,
    medium severity: the template's own positive E2E test stub supplies
    schema_version directly, so it could not have caught the template
    itself never telling the model to emit it. Mirrors
    EvidenceTemplateSchemaContractTest's parse-the-fence-as-real-JSON,
    check-at-correct-nesting approach, extended for interaction's nested
    realization/reliance structures and its one deliberately omitted
    field."""

    @staticmethod
    def _load_contract() -> dict:
        template_text = (PROMPTS / "stage-3-interaction-drafting.md").read_text()
        fence = re.search(r"```json\n(.*?)\n```", template_text, re.DOTALL)
        assert fence is not None, "template has no fenced output-contract JSON block"
        return json.loads(fence.group(1))

    def test_template_output_contract_names_every_schema_required_field_at_the_right_nesting(self):
        schema = json.loads((ROOT / "docs" / "interaction-schema.json").read_text())
        contract = self._load_contract()

        # `review` is deliberately excluded from model output (see the
        # template's own "review block" section) even though the schema
        # requires it -- review_checkpoint.approve() is the only thing
        # that ever attaches one.
        for field in schema["required"]:
            if field == "review":
                continue
            self.assertIn(
                field, contract, f"schema requires {field!r} at the top level but the template's contract omits it"
            )

        role_schema = schema["$defs"]["role"]
        for role_name in ("caller", "callee"):
            self.assertIsInstance(contract.get(role_name), dict, f"schema's {role_name} is a nested object")
            for field in role_schema["required"]:
                self.assertIn(
                    field, contract[role_name], f"schema requires {role_name}.{field!r}"
                )

        realization_schema = schema["$defs"]["realization"]
        self.assertIsInstance(contract.get("realization"), dict, "schema's realization is a nested object")
        for field in realization_schema["required"]:
            self.assertIn(
                field, contract["realization"], f"schema requires realization.{field!r}"
            )
        config_scope_schema = realization_schema["properties"]["config_scope"]
        self.assertIsInstance(
            contract["realization"].get("config_scope"), dict, "schema's realization.config_scope is a nested object"
        )
        for field in config_scope_schema["required"]:
            self.assertIn(
                field, contract["realization"]["config_scope"],
                f"schema requires realization.config_scope.{field!r}",
            )

        self.assertIsInstance(contract.get("reliances"), list, "schema's reliances is an array")
        self.assertTrue(contract["reliances"], "contract's reliances example must be non-empty to check its shape")
        reliance_example = contract["reliances"][0]
        reliance_schema = schema["$defs"]["reliance"]
        for field in reliance_schema["required"]:
            self.assertIn(field, reliance_example, f"schema requires reliances[].{field!r}")

        required_assurance_schema = schema["$defs"]["required_assurance"]
        self.assertIsInstance(
            reliance_example.get("required_assurance"), dict, "schema's reliances[].required_assurance is a nested object"
        )
        for field in required_assurance_schema["required"]:
            self.assertIn(
                field, reliance_example["required_assurance"],
                f"schema requires reliances[].required_assurance.{field!r}",
            )

        trust_policy_schema = required_assurance_schema["properties"]["trust_policy"]
        self.assertIsInstance(
            reliance_example["required_assurance"].get("trust_policy"), dict,
            "schema's reliances[].required_assurance.trust_policy is a nested object",
        )
        for field in trust_policy_schema["required"]:
            self.assertIn(
                field, reliance_example["required_assurance"]["trust_policy"],
                f"schema requires reliances[].required_assurance.trust_policy.{field!r}",
            )

    def test_template_output_contract_schema_version_matches_the_schemas_const(self):
        """A key named schema_version being present isn't the same claim
        as it holding the value the schema actually pins -- external
        review, low severity: the first version of this test only
        checked presence."""
        schema = json.loads((ROOT / "docs" / "interaction-schema.json").read_text())
        contract = self._load_contract()
        self.assertEqual(contract.get("schema_version"), schema["properties"]["schema_version"]["const"])

    def test_template_does_not_instruct_the_model_to_author_its_own_review_block(self):
        contract = self._load_contract()
        self.assertNotIn("review", contract, "the model must never author its own review block")


class CmdValidateIntegrationTest(unittest.TestCase):
    def test_validate_over_the_valid_fixture_crate(self):
        descriptor = json.loads(
            (ROOT / "schemas" / "examples" / "project-descriptor.greenfield.example.json").read_text()
        )
        descriptor["crates"] = [
            {
                "crate_dir": ".",
                "contracts_crate": "contracts",
                "specs_search_root": "specs",
            }
        ]
        with tempfile.TemporaryDirectory() as tmp:
            descriptor_path = Path(tmp) / "project-descriptor.json"
            descriptor_path.write_text(json.dumps(descriptor))

            args = argparse.Namespace(
                workspace=FIXTURES / "valid_crate",
                descriptor=descriptor_path,
            )
            self.assertEqual(pipeline.cmd_validate(args), 0)

    def test_validate_over_the_adversary_fixture_fails(self):
        descriptor = json.loads(
            (ROOT / "schemas" / "examples" / "project-descriptor.greenfield.example.json").read_text()
        )
        descriptor["crates"] = [
            {"crate_dir": ".", "contracts_crate": "contracts", "specs_search_root": "specs"}
        ]
        with tempfile.TemporaryDirectory() as tmp:
            descriptor_path = Path(tmp) / "project-descriptor.json"
            descriptor_path.write_text(json.dumps(descriptor))

            args = argparse.Namespace(
                workspace=FIXTURES / "g2_plus_adversary_as_guarantee",
                descriptor=descriptor_path,
            )
            self.assertEqual(pipeline.cmd_validate(args), 1)


INTERACTION_FIXTURES = ROOT / "tests" / "fixtures" / "interactions"
EXEMPTION_FIXTURES = ROOT / "tests" / "fixtures" / "exemptions"


def _single_crate_descriptor_path(tmp: str) -> Path:
    """Same greenfield-example-plus-single-dot-crate pattern used by
    CmdValidateIntegrationTest, factored out since both the interaction
    and exemption integration tests below need it too."""
    descriptor = json.loads(
        (ROOT / "schemas" / "examples" / "project-descriptor.greenfield.example.json").read_text()
    )
    descriptor["crates"] = [{"crate_dir": ".", "contracts_crate": "contracts", "specs_search_root": "specs"}]
    descriptor_path = Path(tmp) / "project-descriptor.json"
    descriptor_path.write_text(json.dumps(descriptor))
    return descriptor_path


class CmdValidateInteractionIntegrationTest(unittest.TestCase):
    """Exercised through pipeline.main() end to end from the start, real
    argv included -- an untested CLI entrypoint is exactly how a wiring
    gap ships invisibly regardless of library-level coverage."""

    def _run(self, workspace: Path) -> int:
        with tempfile.TemporaryDirectory() as tmp:
            descriptor_path = _single_crate_descriptor_path(tmp)
            return pipeline.main(
                ["--workspace", str(workspace), "--descriptor", str(descriptor_path), "validate-interaction"]
            )

    def test_valid_fixture_crate_passes(self):
        self.assertEqual(self._run(INTERACTION_FIXTURES / "valid"), 0)

    def test_computed_eligibility_mismatch_fails(self):
        self.assertEqual(self._run(INTERACTION_FIXTURES / "invalid_mismatch"), 1)

    def test_artifact_under_mislocated_directory_is_rejected(self):
        """External review, medium severity, SECOND pass: an earlier fix
        anchored the scan to ONLY the canonical directory, which stopped
        a mislocated artifact from being wrongly validated but also
        stopped it from being examined at all -- a crate with no
        specs/_interactions and a fully schema-valid artifact under
        not_specs/_interactions/ still reported OK, reproducing the same
        zero-findings outcome by omission instead of false acceptance.
        The fixture artifact here is otherwise completely valid (correct
        schema, correct computed eligibility, correct filename) -- only
        its location is wrong, proving location alone causes rejection."""
        self.assertEqual(self._run(INTERACTION_FIXTURES / "mislocated"), 1)

    def test_boundary_required_interaction_with_no_boundary_or_exemption_is_rejected(self):
        """Chainlink #46 (R2), end to end through cmd_validate_interaction:
        a boundary-required interaction with no sibling _boundaries or
        _exemptions directory at all must fail closed, not report OK."""
        self.assertEqual(self._run(INTERACTION_FIXTURES / "uncovered_r2"), 1)

    def test_staged_draft_is_inert_not_a_g1a_error(self):
        """Chainlink #90: the exact pilot repro. `draft 3
        interaction-drafting` stages `<target>.json.draft` without a
        `review` block (only approve/approve-pair adds one), so the
        output the tool prescribes used to come back from Stage 4 as
        [G1a/error] "'review' is a required property", EXIT 1 -- while
        `validate` skipped the equivalent staged boundary draft and
        exited 0. Both validators now use the same `.draft` convention:
        staged drafts are neither reported nor counted."""
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "ws"
            src = INTERACTION_FIXTURES / "valid"
            shutil.copytree(src, workspace)
            draft = json.loads(
                (src / "specs" / "_interactions" / "I-SCHED-TQ-001.json").read_text()
            )
            draft.pop("review")
            (workspace / "specs" / "_interactions" / "I-SCHED-TQ-001.json.draft").write_text(
                json.dumps(draft)
            )
            rc = self._run(workspace)
        self.assertEqual(rc, 0)


class CmdValidateExemptionIntegrationTest(unittest.TestCase):
    def _run(self, workspace: Path) -> int:
        with tempfile.TemporaryDirectory() as tmp:
            descriptor_path = _single_crate_descriptor_path(tmp)
            return pipeline.main(
                ["--workspace", str(workspace), "--descriptor", str(descriptor_path), "validate-exemption"]
            )

    def test_valid_fixture_crate_passes(self):
        self.assertEqual(self._run(EXEMPTION_FIXTURES / "valid"), 0)

    def test_naming_mismatch_fails(self):
        self.assertEqual(self._run(EXEMPTION_FIXTURES / "invalid_naming"), 1)

    def test_artifact_under_mislocated_directory_is_rejected(self):
        """Mirrors CmdValidateInteractionIntegrationTest's equivalent --
        the fixture artifact under not_specs/_exemptions/ is otherwise
        fully valid (correct schema, correct filename); only its
        location is wrong."""
        self.assertEqual(self._run(EXEMPTION_FIXTURES / "mislocated"), 1)


PROTOCOL_DEBT_FIXTURES = ROOT / "tests" / "fixtures" / "protocol_debt"


class CmdValidateProtocolDebtIntegrationTest(unittest.TestCase):
    def _run(self, workspace: Path) -> int:
        with tempfile.TemporaryDirectory() as tmp:
            descriptor_path = _single_crate_descriptor_path(tmp)
            return pipeline.main(
                ["--workspace", str(workspace), "--descriptor", str(descriptor_path), "validate-protocol-debt"]
            )

    def test_valid_fixture_crate_passes(self):
        self.assertEqual(self._run(PROTOCOL_DEBT_FIXTURES / "valid"), 0)

    def test_false_attestation_fails(self):
        self.assertEqual(self._run(PROTOCOL_DEBT_FIXTURES / "invalid_false_attestation"), 1)

    def test_artifact_under_mislocated_directory_is_rejected(self):
        self.assertEqual(self._run(PROTOCOL_DEBT_FIXTURES / "mislocated"), 1)


BRIDGE_FIXTURES = ROOT / "tests" / "fixtures" / "bridges"


class CmdValidateBridgeIntegrationTest(unittest.TestCase):
    def _run(self, workspace: Path) -> int:
        with tempfile.TemporaryDirectory() as tmp:
            descriptor_path = _single_crate_descriptor_path(tmp)
            return pipeline.main(
                ["--workspace", str(workspace), "--descriptor", str(descriptor_path), "validate-bridge"]
            )

    def test_valid_fixture_crate_passes(self):
        self.assertEqual(self._run(BRIDGE_FIXTURES / "valid"), 0)

    def test_dangling_boundary_fails(self):
        self.assertEqual(self._run(BRIDGE_FIXTURES / "dangling_boundary"), 1)

    def test_artifact_under_mislocated_directory_is_rejected(self):
        self.assertEqual(self._run(BRIDGE_FIXTURES / "mislocated"), 1)


EVIDENCE_FIXTURES = ROOT / "tests" / "fixtures" / "evidence"
CONFLICT_RESOLUTION_FIXTURES = ROOT / "tests" / "fixtures" / "conflict_resolution"


class CmdValidateEvidenceIntegrationTest(unittest.TestCase):
    """Evidence is workspace-level, not crate-scoped -- no project
    descriptor is loaded by cmd_validate_evidence at all, so no
    --descriptor flag is needed here (unlike every crate-scoped
    validate-* subcommand above)."""

    def _run(self, workspace: Path) -> int:
        return pipeline.main(["--workspace", str(workspace), "validate-evidence"])

    def test_valid_fixture_passes(self):
        self.assertEqual(self._run(EVIDENCE_FIXTURES / "valid"), 0)

    def test_artifact_under_mislocated_directory_is_rejected(self):
        self.assertEqual(self._run(EVIDENCE_FIXTURES / "mislocated"), 1)

    def test_staged_draft_is_not_a_blocking_finding(self):
        """chainlink #79 core repro: a staged evidence draft must not make
        validate-evidence exit 1. Before the fix, evidence/E-1.json.draft
        produced two G1b findings (suffix '.draft', stem 'E-1.json')."""
        workspace = EVIDENCE_FIXTURES / "valid"
        staged = workspace / "evidence" / "E-9001.json.draft"
        staged.write_text(json.dumps({
            "schema_version": "1.0",
            "id": "E-9001",
            "kind": "source-artifact",
            "claim": "x",
            "origin": {
                "repository": "https://example.com/repro",
                "commit": "a1b2c3d",
                "symbol": "S::f",
                "path": "src/f.cpp",
                "content_hash": "sha256:" + "0" * 64,
                "line_hint": "1-2",
            },
            "semantic_disposition": "required",
            "lifecycle": "accepted",
            "confidence": "high",
            "mode": "R",
        }))
        self.addCleanup(staged.unlink)
        self.assertEqual(self._run(workspace), 0)


class CmdPromoteEvidenceIntegrationTest(unittest.TestCase):
    """chainlink #79: the mechanical evidence-draft promotion path, end to
    end through pipeline.main(). Exercised through the CLI from the start:
    the review chain on validate-work-package found that an untested CLI
    entrypoint is exactly how a wiring gap ships invisibly."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.tmp.name)
        (self.workspace / "evidence").mkdir(parents=True)
        # The descriptor declares compatibility_policy.reliance_policy_path;
        # a missing policy document is a #78 human-decision finding that
        # would outrank the promote-evidence next-action, so create it.
        (self.workspace / "docs").mkdir(parents=True)
        (self.workspace / "docs" / "reliance-policy.md").write_text(
            "# Reliance policy\n\n"
            "Schema version this policy targets: `1.0`.\n"
            "Owner: `platform-team`.\n"
            "Policy version: `reliance-policy@1.2`\n"
        )
        self.descriptor_path = self.workspace / "project-descriptor.json"
        self.descriptor_path.write_text(json.dumps(VALID_DESCRIPTOR))

    def tearDown(self):
        self.tmp.cleanup()

    def _stage_draft(self, evidence_id: str = "E-9001", **overrides) -> Path:
        data = {
            "schema_version": "1.0",
            "id": evidence_id,
            "kind": "source-artifact",
            "claim": "pop_ready returns None only when no task has deadline <= now",
            "origin": {
                "repository": "https://example.com/repro",
                "commit": "a1b2c3d",
                "symbol": "TaskQueue::pop_ready",
                "path": "src/queue.cpp",
                "content_hash": "sha256:" + "0" * 64,
                "line_hint": "118-160",
            },
            "semantic_disposition": "required",
            "lifecycle": "accepted",
            "confidence": "high",
            "mode": "R",
        }
        data.update(overrides)
        draft = self.workspace / "evidence" / f"{evidence_id}.json.draft"
        draft.write_text(json.dumps(data, indent=2) + "\n")
        return draft

    def _run(self, *args) -> int:
        return pipeline.main([
            "--workspace", str(self.workspace),
            "--descriptor", str(self.descriptor_path),
            *args,
        ])

    def test_promote_evidence_end_to_end(self):
        draft = self._stage_draft()
        target = self.workspace / "evidence" / "E-9001.json"
        rc = self._run("promote-evidence", str(target))
        self.assertEqual(rc, 0)
        self.assertTrue(target.is_file())
        self.assertFalse(draft.exists(), "draft must be consumed by the rename")
        self.assertEqual(json.loads(target.read_text())["id"], "E-9001")
        log = self.workspace / "ci" / "results" / "evidence_promotions.jsonl"
        self.assertTrue(log.is_file())
        self.assertEqual(json.loads(log.read_text())["kind"], "evidence-promotion")

    def test_promote_evidence_refuses_a_missing_draft(self):
        target = self.workspace / "evidence" / "E-9001.json"
        rc = self._run("promote-evidence", str(target))
        self.assertEqual(rc, 1)
        self.assertFalse(target.exists())

    def test_promote_evidence_refuses_a_non_evidence_target(self):
        boundary = self.workspace / "crate_a" / "specs" / "_boundaries" / "B-1.json"
        rc = self._run("promote-evidence", str(boundary))
        self.assertEqual(rc, 1)

    def test_promote_evidence_refuses_a_schema_invalid_draft(self):
        draft = self._stage_draft()
        data = json.loads(draft.read_text())
        del data["origin"]
        draft.write_text(json.dumps(data))
        target = self.workspace / "evidence" / "E-9001.json"
        rc = self._run("promote-evidence", str(target))
        self.assertEqual(rc, 1)
        self.assertTrue(draft.exists(), "refused draft is left intact for correction")
        self.assertFalse(target.exists())

    def test_check_next_recommends_promote_evidence_for_a_pending_draft(self):
        """chainlink #79: the agent's loop (status -> check next -> perform
        -> repeat) had no action_id for a pending evidence draft. With the
        draft now inert, check next must name promote-evidence."""
        self._stage_draft()
        document = pipeline.build_consolidated_check(self.workspace, self.descriptor_path)
        action = document["next_action"]
        self.assertIsNotNone(action)
        self.assertEqual(action["kind"], "automated-command")
        self.assertEqual(action["action_id"], "promote-evidence")
        self.assertIn("promote-evidence", action["command"])


class StagedDraftIsInertThroughTheCliTest(unittest.TestCase):
    """Chainlink #110, end to end through pipeline.main() with real argv:
    #90 gave `validate-interaction` and `validate` the `.draft` exclusion
    and left the other four draft-capable kinds collecting their own,
    so the swisstable-verus pilot's in-flight Stage 3 work (6 bridges,
    2 witnesses, 1 conflict resolution) made the owning validator exit 1
    and `check --json` exit 3 on a `human_decision_required` condition
    that no output could distinguish from a genuine schema break. Staging
    a draft is the tool's own sanctioned way to hold an artifact for
    review, so the validator for that kind must skip it -- each row below
    is the real command, over a real fixture crate, with the fixture's own
    approved artifact left in place beside the draft."""

    ROWS = (
        ("validate-bridge", BRIDGE_FIXTURES / "valid", "specs/_bridges/BR-SCHED-TQ-001.json"),
        ("validate-exemption", EXEMPTION_FIXTURES / "valid", "specs/_exemptions/I-SCHED-TQ-001.json"),
        ("validate-protocol-debt", PROTOCOL_DEBT_FIXTURES / "valid",
         "specs/_protocol_debt/I-SCHED-TQ-001.json"),
        ("validate-conflict-resolution", CONFLICT_RESOLUTION_FIXTURES / "valid",
         "specs/_conflicts/EC-004.json"),
    )

    def _run(self, command: str, workspace: Path) -> int:
        with tempfile.TemporaryDirectory() as tmp:
            descriptor_path = _single_crate_descriptor_path(tmp)
            return pipeline.main(
                ["--workspace", str(workspace), "--descriptor", str(descriptor_path), command]
            )

    def test_a_staged_draft_does_not_fail_the_command_that_owns_its_kind(self):
        for command, fixture, relative in self.ROWS:
            with self.subTest(command=command):
                with tempfile.TemporaryDirectory() as tmp:
                    workspace = Path(tmp) / "ws"
                    shutil.copytree(fixture, workspace)
                    artifact = workspace / relative
                    draft = json.loads(artifact.read_text())
                    draft.pop("review")  # exactly what `draft` stages
                    artifact.with_suffix(".json.draft").write_text(json.dumps(draft))
                    rc = self._run(command, workspace)
                self.assertEqual(rc, 0)


class CmdValidateConflictResolutionIntegrationTest(unittest.TestCase):
    def _run(self, workspace: Path) -> int:
        return pipeline.main(["--workspace", str(workspace), "validate-conflict-resolution"])

    def test_valid_resolved_fixture_passes(self):
        self.assertEqual(self._run(CONFLICT_RESOLUTION_FIXTURES / "valid"), 0)

    def test_unresolved_conflict_fails_g11(self):
        self.assertEqual(self._run(CONFLICT_RESOLUTION_FIXTURES / "unresolved"), 1)


WP_FIXTURE_ROOT = ROOT / "tests" / "fixtures" / "work_packages" / "valid"
PROMOTION_FIXTURE_ROOT = ROOT / "tests" / "fixtures" / "promotions" / "valid"


class CmdValidatePromotionIntegrationTest(unittest.TestCase):
    """Exercised through pipeline.main() end to end from the start --
    the review chain on validate-work-package found that an untested CLI
    entrypoint is exactly how a wiring gap ships invisibly regardless of
    how well-tested the underlying library functions are."""

    def _run(self, *args):
        return pipeline.main(["--workspace", str(PROMOTION_FIXTURE_ROOT), "validate-promotion", *args])

    def test_valid_receipt_passes(self):
        receipt = PROMOTION_FIXTURE_ROOT / "specs" / "_promotions" / "scheduling.json"
        rc = self._run(str(receipt))
        self.assertEqual(rc, 0)

    def test_yaml_receipt_passes(self):
        receipt = PROMOTION_FIXTURE_ROOT / "specs" / "_promotions" / "scheduling.yaml"
        rc = self._run(str(receipt))
        self.assertEqual(rc, 0)

    def test_hash_mismatch_fails(self):
        data = json.loads((PROMOTION_FIXTURE_ROOT / "specs" / "_promotions" / "scheduling.json").read_text())
        data["artifact_manifest"][0]["hash"] = "sha256:" + "0" * 64
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(data, f)
            bad_receipt = Path(f.name)
        try:
            rc = self._run(str(bad_receipt))
            self.assertEqual(rc, 1)
        finally:
            bad_receipt.unlink()

    def test_missing_receipt_path_is_a_clean_one_line_error_not_a_traceback(self):
        """chainlink #83 (date-ligature-030): validate-promotion and
        validate-work-package share the same path-loading shape and
        failed identically -- a raw FileNotFoundError traceback with an
        exit code of 1. One shared guard, so this command reports
        `error: receipt not found: <path>` and exits 1 the same way."""
        missing = Path("/tmp/nonexistent-promo.json")
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = self._run(str(missing))
        self.assertEqual(rc, 1)
        self.assertEqual(err.getvalue().strip(), f"error: receipt not found: {missing}")
        self.assertNotIn("Traceback", out.getvalue() + err.getvalue())

    def test_directory_in_place_of_a_receipt_is_a_clean_one_line_error(self):
        """The directory half of the same defect (IsADirectoryError from
        pathlib), reported by the same guard (chainlink #83)."""
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = self._run("/tmp")
        self.assertEqual(rc, 1)
        self.assertEqual(err.getvalue().strip(), "error: receipt path is a directory, expected a file: /tmp")
        self.assertNotIn("Traceback", out.getvalue() + err.getvalue())


class CmdAcceptPromotionIntegrationTest(unittest.TestCase):
    """Exercised through pipeline.main() end to end -- chainlink #45's own
    scope. Uses its own isolated tempdir workspace rather than the shared
    PROMOTION_FIXTURE_ROOT, since accept-promotion writes a real file
    (and a real audit log) and must never touch the checked-in fixture
    tree other tests in this file rely on, or this repository's own
    ci/results/review_log.jsonl."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.tmp.name)
        (self.workspace / "project-descriptor.json").write_text(json.dumps({
            "schema_version": "1.0",
            "project": {"name": "repro", "crate_naming_convention": "^repro-[a-z]+"},
            "mode": "greenfield",
            "crates": [
                {
                    "crate_dir": "crates/scheduler",
                    "contracts_crate": "contracts",
                    "specs_search_root": "crates/scheduler/specs",
                }
            ],
            "verifier_policy": {"default": "creusot"},
            "compatibility_policy": {"reliance_policy_path": "docs/reliance-policy.md"},
            "write_set": {"allowed_roots": [], "protected_roots": []},
            "gate_integrity": [],
            "review": {"reviewer": "repro", "reviewed_at": "2026-08-27"},
        }))
        (self.workspace / "docs").mkdir()
        (self.workspace / "docs" / "reliance-policy.md").write_text(
            "# Reliance policy\n\n"
            "Schema version this policy targets: `1.0`.\n"
            "Owner: `platform-team`.\n"
            "Policy version: `reliance-policy@1.2`\n"
        )
        boundary_dir = self.workspace / "crates" / "scheduler" / "specs" / "_boundaries"
        boundary_dir.mkdir(parents=True)
        self.boundary_artifact = (
            "crates/scheduler/specs/_boundaries/scheduler_dispatch__to__task_queue_pop_ready.json"
        )
        (boundary_dir / "scheduler_dispatch__to__task_queue_pop_ready.json").write_text(json.dumps({
            "schema_version": "1.0",
            "boundary_id": "scheduler_dispatch__to__task_queue_pop_ready",
            "caller": {"concept": "Scheduler", "method": "dispatch"},
            "callee": {"concept": "TaskQueue", "method": "pop_ready"},
            "callee_guarantees": ["TaskQueue.C003"],
            "review": {"reviewer": "alice", "reviewed_at": "2026-08-30"},
        }))
        # The boundary carries its own review block, so it needs the
        # approval entry behind it before any acceptance here can
        # succeed (chainlink #82). The guard itself is exercised by
        # CmdAcceptPromotionProvenanceIntegrationTest below.
        _record_approval(
            self.workspace, self.boundary_artifact, {"reviewer": "alice", "reviewed_at": "2026-08-30"}
        )
        self.artifacts = [
            "docs/reliance-policy.md",
            self.boundary_artifact,
        ]
        # ...and the human-ruling gate (chainlink #82) needs a recorded
        # verdict over that set; the gate's own refusals are exercised by
        # CmdHumanRulingGateIntegrationTest below.
        record_ruling(
            self.workspace,
            self.artifacts,
            reviewer="alice",
            verdict="ratified",
            descriptor_path=self.workspace / "project-descriptor.json",
        )

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, *args):
        return pipeline.main(["--workspace", str(self.workspace), "accept-promotion", *args])

    def test_generates_a_receipt_that_validate_promotion_then_accepts(self):
        rc = self._run(
            "scheduling",
            "--reviewer", "alice",
            "--policy-path", "docs/reliance-policy.md",
            "--artifact", self.artifacts[0],
            "--artifact", self.artifacts[1],
            "--accepted-at", "2026-09-05",
        )
        self.assertEqual(rc, 0)

        receipt_path = self.workspace / "specs" / "_promotions" / "scheduling.json"
        self.assertTrue(receipt_path.exists())
        data = json.loads(receipt_path.read_text())
        self.assertEqual(data["promotion_id"], "PROM-SCHEDULING-001")
        self.assertEqual(data["schema_versions"], {"boundary": "1.0"})
        self.assertEqual(data["policy_version"], "reliance-policy@1.2")

        validate_rc = pipeline.main(
            ["--workspace", str(self.workspace), "validate-promotion", str(receipt_path)]
        )
        self.assertEqual(validate_rc, 0)

    def test_an_approved_concept_spec_can_be_accepted_into_a_promotion(self):
        """chainlink #105: a concept spec carries this pipeline's `review`
        block now, so it is inside chainlink #82's provenance check rather
        than outside it -- and inside it means an unreviewed one is refused
        (second half of this test). plan.md §7.1 already lists concept
        specs among what the manifest covers, so the promotion path is the
        other end of the promotion #105's approve branch made reachable."""
        spec_rel = "crates/scheduler/specs/task_queue.json"
        spec_path = self.workspace / spec_rel
        spec_path.parent.mkdir(parents=True, exist_ok=True)
        # Approved through the real command, so its review block is
        # provenanced by construction -- the point of the whole #105 route.
        draft = {
            "schema_version": "1.0",
            "concept": "TaskQueue",
            "cluster": "data-model",
            "english_description": "A priority queue of tasks ordered by deadline",
            "verifier": "creusot",
            "queries": [
                {
                    "english": "Returns the number of tasks in the queue",
                    "rust_sig": "fn len(&self) -> usize",
                    "pure": True,
                },
            ],
            "commands": [],
            "constraints": [
                {
                    "english": "pop_ready yields a task whenever the queue is non-empty",
                    "logic": "self.len() > 0",
                    "kind": "postcondition",
                    "source": "hand",
                    "id": "C001",
                },
            ],
            "adversary_table": [
                {
                    "scenario": "Pushing a task with a deadline in the past",
                    "violates": "deadline ordering",
                    "resolution": "reject",
                },
            ],
        }
        spec_path.with_suffix(".json.draft").write_text(json.dumps(draft))
        approve_rc = pipeline.main([
            "--workspace", str(self.workspace),
            "approve", str(spec_path), "--reviewer", "alice", "--reviewed-at", "2026-08-30",
        ])
        self.assertEqual(approve_rc, 0)

        # The boundary this class ships references TaskQueue.C003, which
        # the promoted spec does not declare -- so with the spec present,
        # G2+ resolves it and `accept-promotion` refuses the boundary
        # (verified: it did, with `does not match any constraint id in
        # TaskQueue's resolved spec (dangling reference)`). Re-cut to C001,
        # which the spec does declare. That this refusal needed no separate
        # fix is the other half of what #105 restored, so it is recorded
        # here rather than quietly worked around.
        boundary_path = self.workspace / self.boundary_artifact
        boundary = json.loads(boundary_path.read_text())
        boundary["callee_guarantees"] = ["TaskQueue.C001"]
        boundary_path.write_text(json.dumps(boundary))

        artifacts = self.artifacts + [spec_rel]
        record_ruling(
            self.workspace, artifacts, reviewer="alice", verdict="ratified",
            descriptor_path=self.workspace / "project-descriptor.json",
        )
        argv = [
            "scheduling", "--reviewer", "alice",
            "--policy-path", "docs/reliance-policy.md",
        ]
        for artifact in artifacts:
            argv += ["--artifact", artifact]
        self.assertEqual(self._run(*argv), 0)
        receipt = json.loads((self.workspace / "specs" / "_promotions" / "scheduling.json").read_text())
        self.assertIn(spec_rel, [entry["path"] for entry in receipt["artifact_manifest"]])

        # ...and the same spec with a review block nothing approved is
        # refused, which it would NOT have been before #105 (a concept spec
        # had no review block to check).
        spec_path.write_text(json.dumps({**draft, "review": {
            "reviewer": "alice", "reviewed_at": "hand-written",
        }}))
        self.assertEqual(self._run(*argv), 1)
        self.assertFalse((self.workspace / "specs" / "_promotions" / "scheduling-rejected.json").exists())

    def test_audit_log_is_written_inside_the_workspace_not_this_repository(self):
        """External review, medium severity: the CLI used to rely on
        accept_promotion()'s cwd-relative default, so accepting a
        promotion for an external/temporary workspace wrote its audit
        trail into this repository's own ci/results/review_log.jsonl."""
        repo_log = ROOT / "ci" / "results" / "review_log.jsonl"
        repo_log_size_before = repo_log.stat().st_size if repo_log.exists() else None
        workspace_log = self.workspace / "ci" / "results" / "review_log.jsonl"
        workspace_size_before = workspace_log.stat().st_size  # the seeded approval entry

        rc = self._run(
            "scheduling",
            "--reviewer", "alice",
            "--policy-path", "docs/reliance-policy.md",
            "--artifact", self.artifacts[0],
            "--artifact", self.artifacts[1],
        )
        self.assertEqual(rc, 0)

        self.assertTrue(workspace_log.exists())
        self.assertGreater(
            workspace_log.stat().st_size, workspace_size_before,
            "the promotion's own audit entry must be appended to the workspace's log",
        )
        repo_log_size_after = repo_log.stat().st_size if repo_log.exists() else None
        self.assertEqual(repo_log_size_before, repo_log_size_after)

    def test_empty_reviewer_is_refused(self):
        rc = self._run(
            "scheduling",
            "--reviewer", "",
            "--policy-path", "docs/reliance-policy.md",
            "--artifact", self.artifacts[0],
            "--artifact", self.artifacts[1],
        )
        self.assertEqual(rc, 1)
        self.assertFalse((self.workspace / "specs" / "_promotions" / "scheduling.json").exists())

    def test_bad_artifact_path_is_refused(self):
        rc = self._run(
            "scheduling",
            "--reviewer", "alice",
            "--policy-path", "does/not/exist.md",
            "--artifact", "does/not/exist.md",
        )
        self.assertEqual(rc, 1)
        self.assertFalse((self.workspace / "specs" / "_promotions" / "scheduling.json").exists())

    def test_policy_document_with_no_version_marker_is_refused(self):
        """External review, high severity, third pass: a claimed
        policy_version with nothing in the file to back it previously
        passed with zero findings."""
        (self.workspace / "docs" / "reliance-policy.md").write_text("# Reliance policy\n\nNo marker.\n")
        rc = self._run(
            "scheduling",
            "--reviewer", "alice",
            "--policy-path", "docs/reliance-policy.md",
            "--artifact", self.artifacts[0],
            "--artifact", self.artifacts[1],
        )
        self.assertEqual(rc, 1)
        self.assertFalse((self.workspace / "specs" / "_promotions" / "scheduling.json").exists())

    def test_malformed_artifact_under_a_kind_directory_is_refused(self):
        """External review, high severity, third pass: a boundary
        contract containing only {"schema_version": "999.0", "garbage":
        true} previously produced a receipt declaring "boundary":
        "999.0" with zero findings."""
        garbage_path = (
            self.workspace / "crates" / "scheduler" / "specs" / "_boundaries"
            / "scheduler_dispatch__to__task_queue_pop_ready.json"
        )
        garbage_path.write_text(json.dumps({"schema_version": "999.0", "garbage": True}))
        rc = self._run(
            "scheduling",
            "--reviewer", "alice",
            "--policy-path", "docs/reliance-policy.md",
            "--artifact", self.artifacts[0],
            "--artifact", self.artifacts[1],
        )
        self.assertEqual(rc, 1)
        self.assertFalse((self.workspace / "specs" / "_promotions" / "scheduling.json").exists())

    def test_no_recognized_artifact_kind_is_refused(self):
        """schema_versions can't be computed from a set with no
        boundary/interaction/exemption/protocol_debt/evidence/
        conflict_resolution artifact in it."""
        rc = self._run(
            "scheduling",
            "--reviewer", "alice",
            "--policy-path", "docs/reliance-policy.md",
            "--artifact", self.artifacts[0],
        )
        self.assertEqual(rc, 1)
        self.assertFalse((self.workspace / "specs" / "_promotions" / "scheduling.json").exists())

    def test_reviewed_exemption_referencing_a_nonexistent_interaction_is_refused(self):
        """External review, high severity, fourth pass: a hand-authored
        review block on an exemption is not enough -- the interaction it
        names must actually resolve via the real crate's own
        _interactions/ directory, not degrade to a non-blocking info
        finding for lack of cross-file context."""
        exemption_dir = self.workspace / "crates" / "scheduler" / "specs" / "_exemptions"
        exemption_dir.mkdir(parents=True)
        (exemption_dir / "I-DOES-NOT-EXIST.json").write_text(json.dumps({
            "schema_version": "1.0",
            "interaction_id": "I-DOES-NOT-EXIST",
            "rationale": "Prototype scaffolding boundary, tracked for removal (chainlink:#41)",
            "review": {"reviewer": "alice", "reviewed_at": "2026-08-30"},
        }))
        rc = self._run(
            "scheduling",
            "--reviewer", "alice",
            "--policy-path", "docs/reliance-policy.md",
            "--artifact", self.artifacts[0],
            "--artifact", self.artifacts[1],
            "--artifact", "crates/scheduler/specs/_exemptions/I-DOES-NOT-EXIST.json",
        )
        self.assertEqual(rc, 1)
        self.assertFalse((self.workspace / "specs" / "_promotions" / "scheduling.json").exists())

    def test_boundary_at_a_non_canonical_directory_is_not_trusted(self):
        """External review, medium severity, fourth pass: a schema-valid
        boundary at junk/_boundaries/<id>.json -- not the descriptor's
        real crate boundary directory -- must not have its
        schema_version trusted."""
        stray_dir = self.workspace / "junk" / "_boundaries"
        stray_dir.mkdir(parents=True)
        (stray_dir / "scheduler_dispatch__to__task_queue_pop_ready.json").write_text(json.dumps({
            "schema_version": "1.0",
            "boundary_id": "scheduler_dispatch__to__task_queue_pop_ready",
            "caller": {"concept": "Scheduler", "method": "dispatch"},
            "callee": {"concept": "TaskQueue", "method": "pop_ready"},
            "callee_guarantees": ["TaskQueue.C003"],
            "review": {"reviewer": "alice", "reviewed_at": "2026-08-30"},
        }))
        # The stray copy carries the same review block as the real one,
        # so it needs its own approval entry too (chainlink #82) -- a
        # review block must be provenanced wherever the file sits, even
        # where its schema_version is deliberately not trusted.
        _record_approval(
            self.workspace,
            "junk/_boundaries/scheduler_dispatch__to__task_queue_pop_ready.json",
            {"reviewer": "alice", "reviewed_at": "2026-08-30"},
        )
        # ...and a ruling covering the stray copy too (chainlink #82's
        # gate rules over exactly the paths named).
        record_ruling(
            self.workspace,
            self.artifacts + ["junk/_boundaries/scheduler_dispatch__to__task_queue_pop_ready.json"],
            reviewer="alice",
            verdict="ratified",
            descriptor_path=self.workspace / "project-descriptor.json",
        )
        rc = self._run(
            "scheduling",
            "--reviewer", "alice",
            "--policy-path", "docs/reliance-policy.md",
            "--artifact", self.artifacts[0],
            "--artifact", self.artifacts[1],
            "--artifact", "junk/_boundaries/scheduler_dispatch__to__task_queue_pop_ready.json",
        )
        self.assertEqual(rc, 0)
        data = json.loads((self.workspace / "specs" / "_promotions" / "scheduling.json").read_text())
        self.assertEqual(data["schema_versions"], {"boundary": "1.0"})

    def test_policy_path_defaults_to_the_descriptor_declaration(self):
        """chainlink #78: `--policy-path` is no longer required -- it
        defaults to the descriptor's own
        `compatibility_policy.reliance_policy_path`, so a workspace
        promotes against the policy document it declares."""
        rc = self._run(
            "scheduling",
            "--reviewer", "alice",
            "--artifact", self.artifacts[0],
            "--artifact", self.artifacts[1],
        )
        self.assertEqual(rc, 0)
        data = json.loads((self.workspace / "specs" / "_promotions" / "scheduling.json").read_text())
        self.assertEqual(data["policy_version"], "reliance-policy@1.2")

    def test_policy_path_disagreeing_with_the_descriptor_is_refused(self):
        """chainlink #78: an explicit `--policy-path` that disagrees with
        the descriptor's declaration is refused -- a workspace must not be
        able to promote against a different policy document than the one it
        declares."""
        rc = self._run(
            "scheduling",
            "--reviewer", "alice",
            "--policy-path", "docs/other-policy.md",
            "--artifact", self.artifacts[0],
            "--artifact", self.artifacts[1],
        )
        self.assertEqual(rc, 1)
        self.assertFalse((self.workspace / "specs" / "_promotions" / "scheduling.json").exists())


class CmdAcceptPromotionProvenanceIntegrationTest(unittest.TestCase):
    """chainlink #82, through the real CLI: `accept-promotion` must refuse
    to mint a Stage 4.5 receipt over a review block the sanctioned
    approve path never produced, and must still accept one it did. Both
    directions run end to end, which also pins that `approve` records
    its approval entry where `accept-promotion` reads it back from."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.tmp.name)
        (self.workspace / "project-descriptor.json").write_text(json.dumps({
            "schema_version": "1.0",
            "project": {"name": "repro", "crate_naming_convention": "^repro-[a-z]+"},
            "mode": "greenfield",
            "crates": [
                {
                    "crate_dir": "crates/scheduler",
                    "contracts_crate": "contracts",
                    "specs_search_root": "crates/scheduler/specs",
                }
            ],
            "verifier_policy": {"default": "creusot"},
            "compatibility_policy": {"reliance_policy_path": "docs/reliance-policy.md"},
            "write_set": {"allowed_roots": [], "protected_roots": []},
            "gate_integrity": [],
            "review": {"reviewer": "repro", "reviewed_at": "2026-08-27"},
        }))
        (self.workspace / "docs").mkdir()
        (self.workspace / "docs" / "reliance-policy.md").write_text(
            "# Reliance policy\n\n"
            "Schema version this policy targets: `1.0`.\n"
            "Owner: `platform-team`.\n"
            "Policy version: `reliance-policy@1.2`\n"
        )
        boundary_dir = self.workspace / "crates" / "scheduler" / "specs" / "_boundaries"
        boundary_dir.mkdir(parents=True)
        self.boundary_target = boundary_dir / "scheduler_dispatch__to__task_queue_pop_ready.json"
        # What a draft looks like BEFORE approve() runs: no review block
        # at all -- approve() is what writes one, and appending the entry
        # that proves it wrote it.
        self.boundary_payload = {
            "schema_version": "1.0",
            "boundary_id": "scheduler_dispatch__to__task_queue_pop_ready",
            "caller": {"concept": "Scheduler", "method": "dispatch"},
            "callee": {"concept": "TaskQueue", "method": "pop_ready"},
            "callee_guarantees": ["TaskQueue.C003"],
        }
        self.artifacts = [
            "docs/reliance-policy.md",
            "crates/scheduler/specs/_boundaries/scheduler_dispatch__to__task_queue_pop_ready.json",
        ]
        self.workspace_log = self.workspace / "ci" / "results" / "review_log.jsonl"

    def tearDown(self):
        self.tmp.cleanup()

    def _accept(self, reviewer: str = "alice") -> int:
        return pipeline.main(
            [
                "--workspace", str(self.workspace), "accept-promotion", "scheduling",
                "--reviewer", reviewer,
                "--policy-path", "docs/reliance-policy.md",
                "--artifact", self.artifacts[0],
                "--artifact", self.artifacts[1],
            ]
        )

    def _receipt_path(self) -> Path:
        return self.workspace / "specs" / "_promotions" / "scheduling.json"

    def test_a_review_block_that_no_approval_ever_produced_is_refused(self):
        """The defect itself: a schema-valid boundary whose review block
        was typed into the file, plus any `--reviewer` string at all.
        Nothing else about the accepted set is wrong -- hashes, cross
        references and schema versions are all real -- so the refusal is
        the provenance guard and nothing else, and no audit entry is
        appended on the way out."""
        self.boundary_target.write_text(json.dumps({
            **self.boundary_payload,
            "review": {"reviewer": "chainlink-reviewer", "reviewed_at": "2026-09-20"},
        }))
        self.assertEqual(self._accept(reviewer="chainlink-reviewer"), 1)
        self.assertFalse(self._receipt_path().exists())
        self.assertFalse(self.workspace_log.exists())

        # A different --reviewer name changes nothing: the guard is about
        # provenance of the review block, not about who is asking.
        self.assertEqual(self._accept(reviewer="some-human"), 1)
        self.assertFalse(self._receipt_path().exists())
        self.assertFalse(self.workspace_log.exists())

    def test_approving_through_the_pipeline_then_accepting_succeeds(self):
        """The sanctioned path, end to end: `approve` promotes the draft,
        writes the artifact's own review block, and appends the approval
        entry -- into the WORKSPACE's log, not whatever directory the CLI
        ran from -- which is what `accept-promotion` then reads back."""
        repo_log = ROOT / "ci" / "results" / "review_log.jsonl"
        repo_size_before = repo_log.stat().st_size if repo_log.exists() else None

        self.boundary_target.with_suffix(".json.draft").write_text(json.dumps(self.boundary_payload))
        rc = pipeline.main(
            [
                "--workspace", str(self.workspace), "approve", str(self.boundary_target),
                "--reviewer", "alice", "--reviewed-at", "2026-09-10",
            ]
        )
        self.assertEqual(rc, 0)

        repo_size_after = repo_log.stat().st_size if repo_log.exists() else None
        self.assertEqual(
            repo_size_before,
            repo_size_after,
            "approve must record into the workspace's own audit log -- the one accept-promotion reads",
        )
        entry = json.loads(self.workspace_log.read_text().strip().splitlines()[-1])
        self.assertEqual(entry["target_path"], str(self.boundary_target))
        self.assertEqual(entry["reviewer"], "alice")
        self.assertEqual(entry["reviewed_at"], "2026-09-10")

        # Approval alone does not clear Stage 4.5: no human ruling has
        # been recorded for this set yet (chainlink #82's gate), so the
        # promotion is refused -- provenance passed, the gate did not.
        refused = io.StringIO()
        with redirect_stderr(refused):
            self.assertEqual(self._accept(), 1)
        self.assertIn("record-ruling", refused.getvalue())
        self.assertFalse(self._receipt_path().exists())

        # The recorded ruling is what unblocks it.
        self.assertEqual(
            pipeline.main(
                [
                    "--workspace", str(self.workspace), "record-ruling",
                    "--reviewer", "alice", "--verdict", "ratified",
                    "--artifact", self.artifacts[0],
                    "--artifact", self.artifacts[1],
                ]
            ),
            0,
        )
        self.assertEqual(self._accept(), 0)
        receipt = self._receipt_path()
        self.assertTrue(receipt.exists())
        data = json.loads(receipt.read_text())
        self.assertEqual(data["reviewer"], "alice")
        self.assertEqual(len(data["artifact_manifest"]), 2)

    def test_editing_the_review_block_after_approval_is_refused(self):
        """Same workspace, same approval -- then the review block is
        re-written to name someone else. The bytes are still a valid
        boundary contract and the log entry still exists, but no longer
        describes THIS block, so the promotion is refused."""
        self.boundary_target.with_suffix(".json.draft").write_text(json.dumps(self.boundary_payload))
        self.assertEqual(
            pipeline.main(
                [
                    "--workspace", str(self.workspace), "approve", str(self.boundary_target),
                    "--reviewer", "alice", "--reviewed-at", "2026-09-10",
                ]
            ),
            0,
        )
        edited = json.loads(self.boundary_target.read_text())
        edited["review"] = {"reviewer": "someone-else", "reviewed_at": "2026-09-10"}
        self.boundary_target.write_text(json.dumps(edited))

        self.assertEqual(self._accept(reviewer="someone-else"), 1)
        self.assertFalse(self._receipt_path().exists())


class CmdHumanRulingGateIntegrationTest(unittest.TestCase):
    """chainlink #82's second remedy, through the real CLI, in the shape
    the defect was actually filed in: an accepted set whose review blocks
    were approved by an UNATTENDED agent (a matching entry in the audit
    log, so the provenance check passes by design) plus artifacts with no
    `review` block at all (evidence records promoted outside any tool
    path, which provenance cannot see either). Without a recorded human
    ruling, `accept-promotion` must exit 1 and write no receipt -- the
    pilot README's "#14 must not run before rulings 1 and 2 land" made
    mechanically true."""

    def setUp(self):
        sys.path.insert(0, str(ROOT / "tests"))
        from test_validate_evidence import load_valid  # noqa: E402

        self.tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.tmp.name)
        (self.workspace / "project-descriptor.json").write_text(json.dumps({
            "schema_version": "1.0",
            "project": {"name": "repro", "crate_naming_convention": "^repro-[a-z]+"},
            "mode": "greenfield",
            "crates": [
                {
                    "crate_dir": "crates/scheduler",
                    "contracts_crate": "contracts",
                    "specs_search_root": "crates/scheduler/specs",
                }
            ],
            "verifier_policy": {"default": "creusot"},
            "compatibility_policy": {"reliance_policy_path": "docs/reliance-policy.md"},
            "write_set": {"allowed_roots": [], "protected_roots": []},
            "gate_integrity": [],
            "review": {"reviewer": "repro", "reviewed_at": "2026-08-27"},
        }))
        (self.workspace / "docs").mkdir()
        (self.workspace / "docs" / "reliance-policy.md").write_text(
            "# Reliance policy\n\n"
            "Schema version this policy targets: `1.0`.\n"
            "Owner: `platform-team`.\n"
            "Policy version: `reliance-policy@1.2`\n"
        )
        boundary_dir = self.workspace / "crates" / "scheduler" / "specs" / "_boundaries"
        boundary_dir.mkdir(parents=True)
        self.boundary_artifact = (
            "crates/scheduler/specs/_boundaries/scheduler_dispatch__to__task_queue_pop_ready.json"
        )
        # An UNATTENDED AGENT's approve run: the review block and the
        # matching audit entry both say "chainlink-reviewer", exactly as
        # in the date-creusot pilot, so provenance has nothing to object
        # to -- this is the case provenance alone cannot stop.
        (boundary_dir / "scheduler_dispatch__to__task_queue_pop_ready.json").write_text(json.dumps({
            "schema_version": "1.0",
            "boundary_id": "scheduler_dispatch__to__task_queue_pop_ready",
            "caller": {"concept": "Scheduler", "method": "dispatch"},
            "callee": {"concept": "TaskQueue", "method": "pop_ready"},
            "callee_guarantees": ["TaskQueue.C003"],
            "review": {"reviewer": "chainlink-reviewer", "reviewed_at": "2026-09-25"},
        }))
        _record_approval(
            self.workspace,
            self.boundary_artifact,
            {"reviewer": "chainlink-reviewer", "reviewed_at": "2026-09-25"},
        )
        # Evidence records: no `review` block at all (docs/evidence-schema.
        # json declares none) -- promoted by hand in the pilot, invisible
        # to the provenance check by construction.
        self.evidence_artifacts = []
        for record_id in ("E-1", "E-2"):
            record = load_valid()
            record["id"] = record_id
            path = self.workspace / "evidence" / f"{record_id}.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(record))
            self.evidence_artifacts.append(f"evidence/{record_id}.json")
        self.artifacts = ["docs/reliance-policy.md", self.boundary_artifact] + self.evidence_artifacts
        self.ruling_log = self.workspace / "ci" / "results" / "human_rulings.jsonl"
        self.receipt_path = self.workspace / "specs" / "_promotions" / "scheduling.json"

    def tearDown(self):
        self.tmp.cleanup()

    def _accept(self, reviewer: str = "chainlink-reviewer") -> tuple[int, str]:
        """The issue's own command shape: cluster, --reviewer,
        --policy-path, one --artifact per accepted artifact."""
        argv = [
            "--workspace", str(self.workspace), "accept-promotion", "scheduling",
            "--reviewer", reviewer,
            "--policy-path", "docs/reliance-policy.md",
        ]
        for artifact in self.artifacts:
            argv += ["--artifact", artifact]
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            rc = pipeline.main(argv)
        return rc, stderr.getvalue()

    def _record_ruling(self, verdict: str, *artifacts: str) -> int:
        argv = [
            "--workspace", str(self.workspace), "record-ruling",
            "--reviewer", "a-human", "--verdict", verdict,
        ]
        for artifact in (artifacts or self.artifacts):
            argv += ["--artifact", artifact]
        return pipeline.main(argv)

    def test_the_defect_repro_is_refused_while_rulings_are_unrecorded(self):
        """The reviewer's reproduction of the issue: the exact command,
        agent-approved review blocks and all, before any ruling lands.
        Must exit 1 with no receipt -- and the refusal must be the RULING
        gate, not the provenance check, since provenance legitimately
        passes these blocks."""
        rc, stderr = self._accept()
        self.assertEqual(rc, 1, stderr)
        self.assertFalse(self.receipt_path.exists())
        self.assertIn("record-ruling", stderr)
        self.assertNotIn("approval provenance", stderr)
        # Nothing was recorded on the way out, either.
        self.assertFalse(self.ruling_log.exists())

    def test_a_different_reviewer_name_does_not_bypass_the_gate(self):
        rc, _ = self._accept(reviewer="some-human")
        self.assertEqual(rc, 1)
        self.assertFalse(self.receipt_path.exists())

    def test_record_ruling_then_accept_promotion_succeeds(self):
        self.assertEqual(self._record_ruling("ratified"), 0)
        rc, stderr = self._accept(reviewer="a-human")
        self.assertEqual(rc, 0, stderr)
        self.assertTrue(self.receipt_path.exists())
        data = json.loads(self.receipt_path.read_text())
        self.assertEqual(len(data["artifact_manifest"]), len(self.artifacts))
        validate_rc = pipeline.main(
            ["--workspace", str(self.workspace), "validate-promotion", str(self.receipt_path)]
        )
        self.assertEqual(validate_rc, 0)

    def test_a_rejected_ruling_keeps_the_promotion_blocked(self):
        """A recorded NO is not an absence: the promotion stays refused,
        and the message says it was rejected rather than merely
        unruling."""
        self.assertEqual(self._record_ruling("rejected"), 0)
        rc, stderr = self._accept()
        self.assertEqual(rc, 1)
        self.assertFalse(self.receipt_path.exists())
        self.assertIn("REJECTED", stderr)

    def test_a_ruling_over_a_changed_artifact_does_not_carry_over(self):
        """Rulings are bound to the bytes they ruled on: the human rules
        on THIS set, and an edit afterward invalidates the ruling until
        it is re-recorded."""
        self.assertEqual(self._record_ruling("ratified"), 0)
        policy = self.workspace / "docs" / "reliance-policy.md"
        policy.write_text(policy.read_text() + "\nA later edit.\n")
        rc, stderr = self._accept()
        self.assertEqual(rc, 1)
        self.assertFalse(self.receipt_path.exists())
        self.assertIn("different version", stderr)


class AcceptPolicyVersionUnblocksPromotionTest(unittest.TestCase):
    """chainlink #113 end to end through the real CLI, in exactly the shape
    the swisstable-verus pilot filed it (chainlink #114): a REAL
    `ligature init` workspace, so `docs/reliance-policy.md` is the shipped
    template whose `Policy version:` line is still a placeholder; one
    boundary contract approved through the sanctioned `approve` path; a
    recorded human ruling over the accepted set. `accept-promotion` then
    refused the whole promotion -- "must have exactly one ... marker line --
    found 0" -- before the ruling gate even ran, and `accept-policy`, the
    one command whose job is to accept this document, refused it too. The
    document is a `protected_root` in the installed descriptor and the
    hash-pinned skill forbids any agent from writing there, so no agent
    could resolve it at all.

    The fix under test: one human command stamps the marker, and Stage 4.5
    completes."""

    POLICY = "docs/reliance-policy.md"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.tmp.name)
        self._assert_cli(self._run("init", "--mode", "greenfield", "--name", "repro") == 0)
        self.boundary_id = "scheduler_dispatch__to__task_queue_pop_ready"
        self.boundary = f"crates/repro-core/specs/_boundaries/{self.boundary_id}.json"
        draft = Path(self.workspace) / f"{self.boundary}.draft"
        draft.parent.mkdir(parents=True, exist_ok=True)
        draft.write_text(json.dumps({
            "schema_version": "1.0",
            "boundary_id": self.boundary_id,
            "caller": {"concept": "Scheduler", "method": "dispatch"},
            "callee": {"concept": "TaskQueue", "method": "pop_ready"},
            "callee_guarantees": ["TaskQueue.C003"],
        }))
        self._assert_cli(self._run(
            "approve", str(Path(self.workspace) / self.boundary),
            "--reviewer", "alice", "--reviewed-at", "2026-10-02",
        ) == 0)
        self.artifacts = [self.POLICY, self.boundary]
        self.receipt_path = Path(self.workspace) / "specs" / "_promotions" / "scheduling.json"

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, *args) -> int:
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            return pipeline.main(["--workspace", str(self.workspace), *args])

    def _assert_cli(self, condition, message=""):
        if not condition:
            out = io.StringIO()
            with redirect_stdout(out), redirect_stderr(out):
                pipeline.main(["--workspace", str(self.workspace), "check"])
            raise AssertionError(f"{message}\n{out.getvalue()}")

    def _accept(self) -> tuple[int, str]:
        argv = [
            "--workspace", str(self.workspace), "accept-promotion", "scheduling",
            "--reviewer", "a-human",
            "--policy-path", self.POLICY,
        ]
        for artifact in self.artifacts:
            argv += ["--artifact", artifact]
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            rc = pipeline.main(argv)
        return rc, stderr.getvalue()

    def _record_ruling(self) -> int:
        argv = [
            "--workspace", str(self.workspace), "record-ruling",
            "--reviewer", "a-human", "--verdict", "ratified",
        ]
        for artifact in self.artifacts:
            argv += ["--artifact", artifact]
        return pipeline.main(argv)

    def _stamp(self, version: str = "repro-policy@1.0") -> int:
        return self._run("accept-policy", "--reviewer", "a-human", "--version", version)

    def test_the_installed_template_blocks_promotion_until_one_command_stamps_it(self):
        """The pilot's sequence, in order. Every other precondition is
        genuinely satisfied -- the boundary is approved through the
        sanctioned path and the human ruling is recorded -- so the
        refusal is the unstamped marker and nothing else."""
        rc, stderr = self._accept()
        self.assertEqual(rc, 1)
        self.assertFalse(self.receipt_path.exists())
        self.assertIn("Policy version", stderr)
        self.assertIn("found 0", stderr)

        self._assert_cli(self._stamp() == 0)
        self.assertIn("Policy version: `repro-policy@1.0`", (Path(self.workspace) / self.POLICY).read_text())

        # The ruling covers bytes; stamping is an edit, so it is recorded
        # over the stamped document (the same discipline
        # CmdHumanRulingGateIntegrationTest pins for any other edit).
        self._assert_cli(self._record_ruling() == 0)
        rc, stderr = self._accept()
        self.assertEqual(rc, 0, stderr)
        receipt = json.loads(self.receipt_path.read_text())
        self.assertEqual(receipt["policy_version"], "repro-policy@1.0")
        self.assertEqual(
            len(receipt["artifact_manifest"]), len(self.artifacts),
        )
        self._assert_cli(self._run("validate-promotion", str(self.receipt_path)) == 0)

    def test_a_ruling_taken_over_the_placeholder_bytes_does_not_survive_the_stamp(self):
        """The one interaction a workspace must know about: `accept-policy
        --version` changes the policy document, so a ruling recorded over
        the pre-stamp bytes no longer covers it and the promotion is
        refused -- by the ruling gate, naming its own remedy. Ratifying the
        stamped document is what completes the sequence."""
        self._assert_cli(self._record_ruling() == 0)
        rc, _ = self._accept()
        self.assertEqual(rc, 1)  # the unstamped marker, still

        self._assert_cli(self._stamp() == 0)
        rc, stderr = self._accept()
        self.assertEqual(rc, 1)
        self.assertFalse(self.receipt_path.exists())
        self.assertIn("record-ruling", stderr)

        self._assert_cli(self._record_ruling() == 0)
        rc, stderr = self._accept()
        self.assertEqual(rc, 0, stderr)

    def test_doctor_reports_the_blocking_condition_before_stage_45_is_reached(self):
        """The early warning the pilot had none of: the same workspace,
        before any promotion is attempted, already says what is missing
        and which command fixes it."""
        code = self._run("doctor")
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            pipeline.main(["--workspace", str(self.workspace), "doctor"])
        self.assertEqual(code, 1)
        self.assertIn(self.POLICY, stdout.getvalue())
        self.assertIn("accept-policy --reviewer <name> --version", stdout.getvalue())

        self._assert_cli(self._stamp() == 0)
        self._assert_cli(self._run("doctor") == 0)


class CmdAcceptPromotionWitnessIntegrationTest(unittest.TestCase):
    """chainlink #35, exercised end to end through pipeline.main() --
    accept-promotion (witness completeness + promotion-digest hashing)
    then validate-promotion (the same digest, recognized consistently).
    Deliberately no boundary contract in this fixture: validate_boundary_contracts.py's
    own unfiltered concept-spec scan would otherwise also match the
    witness spec's own top-level `concept` field as a second "TaskQueue"
    declaration -- unrelated to this issue, a witness-only accepted set
    is sufficient to exercise every path here."""

    def setUp(self):
        sys.path.insert(0, str(ROOT / "tests"))
        from test_validate_witness import concept_spec, witness_spec  # noqa: E402

        self.tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.tmp.name)
        (self.workspace / "project-descriptor.json").write_text(json.dumps({
            "schema_version": "1.0",
            "project": {"name": "repro", "crate_naming_convention": "^repro-[a-z]+"},
            "mode": "greenfield",
            "crates": [
                {
                    "crate_dir": "crates/scheduler",
                    "contracts_crate": "contracts",
                    "specs_search_root": "crates/scheduler/specs",
                }
            ],
            "verifier_policy": {"default": "creusot"},
            "compatibility_policy": {"reliance_policy_path": "docs/reliance-policy.md"},
            "write_set": {"allowed_roots": [], "protected_roots": []},
            "gate_integrity": [],
            "review": {"reviewer": "repro", "reviewed_at": "2026-08-27"},
        }))
        (self.workspace / "docs").mkdir()
        (self.workspace / "docs" / "reliance-policy.md").write_text(
            "# Reliance policy\n\n"
            "Schema version this policy targets: `1.0`.\n"
            "Owner: `platform-team`.\n"
            "Policy version: `reliance-policy@1.2`\n"
        )
        specs_dir = self.workspace / "crates" / "scheduler" / "specs"
        (specs_dir / "_witnesses").mkdir(parents=True)
        concept = concept_spec()
        concept["queries"][0]["witness_required"] = True
        concept["cluster"] = "scheduling"
        (specs_dir / "task_queue.json").write_text(json.dumps(concept))
        self.witness_path = "crates/scheduler/specs/_witnesses/task_queue.load_factor.json"
        (specs_dir / "_witnesses" / "task_queue.load_factor.json").write_text(json.dumps(witness_spec()))
        # The witness spec carries its own review block, so it needs the
        # approval entry behind it before any acceptance here can
        # succeed (chainlink #82).
        _record_approval(self.workspace, self.witness_path, witness_spec()["review"])
        self.artifacts = ["docs/reliance-policy.md", self.witness_path]
        # ...and the human-ruling gate needs a verdict over that set too.
        record_ruling(
            self.workspace,
            self.artifacts,
            reviewer="alice",
            verdict="ratified",
            descriptor_path=self.workspace / "project-descriptor.json",
        )

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, *args):
        return pipeline.main(["--workspace", str(self.workspace), "accept-promotion", *args])

    def test_accept_then_validate_promotion_recognize_the_witness_consistently(self):
        rc = self._run(
            "scheduling",
            "--reviewer", "alice",
            "--policy-path", "docs/reliance-policy.md",
            "--artifact", self.artifacts[0],
            "--artifact", self.artifacts[1],
            "--accepted-at", "2026-09-08",
        )
        self.assertEqual(rc, 0)

        receipt_path = self.workspace / "specs" / "_promotions" / "scheduling.json"
        data = json.loads(receipt_path.read_text())
        self.assertEqual(data["schema_versions"], {"witness": "1.0"})

        validate_rc = pipeline.main(
            ["--workspace", str(self.workspace), "validate-promotion", str(receipt_path)]
        )
        self.assertEqual(validate_rc, 0)

    def test_omitting_the_witness_from_the_accepted_set_is_refused(self):
        rc = self._run(
            "scheduling",
            "--reviewer", "alice",
            "--policy-path", "docs/reliance-policy.md",
            "--artifact", self.artifacts[0],
        )
        self.assertEqual(rc, 1)
        self.assertFalse((self.workspace / "specs" / "_promotions" / "scheduling.json").exists())

    def test_render_hash_only_change_still_validates_after_acceptance(self):
        rc = self._run(
            "scheduling",
            "--reviewer", "alice",
            "--policy-path", "docs/reliance-policy.md",
            "--artifact", self.artifacts[0],
            "--artifact", self.artifacts[1],
        )
        self.assertEqual(rc, 0)
        receipt_path = self.workspace / "specs" / "_promotions" / "scheduling.json"

        witness_path = self.workspace / self.witness_path
        spec = json.loads(witness_path.read_text())
        spec["output"]["render_hash"] = "sha256:" + "6" * 64
        witness_path.write_text(json.dumps(spec))

        validate_rc = pipeline.main(
            ["--workspace", str(self.workspace), "validate-promotion", str(receipt_path)]
        )
        self.assertEqual(validate_rc, 0)

    def test_fixture_change_after_acceptance_fails_validate_promotion(self):
        rc = self._run(
            "scheduling",
            "--reviewer", "alice",
            "--policy-path", "docs/reliance-policy.md",
            "--artifact", self.artifacts[0],
            "--artifact", self.artifacts[1],
        )
        self.assertEqual(rc, 0)
        receipt_path = self.workspace / "specs" / "_promotions" / "scheduling.json"

        witness_path = self.workspace / self.witness_path
        spec = json.loads(witness_path.read_text())
        spec["fixture"]["fixture_id"] = "FX-CHANGED"
        witness_path.write_text(json.dumps(spec))

        validate_rc = pipeline.main(
            ["--workspace", str(self.workspace), "validate-promotion", str(receipt_path)]
        )
        self.assertEqual(validate_rc, 1)

    def test_hand_editing_the_receipt_to_drop_the_witness_entry_fails_validate_promotion(self):
        """External review, high severity: the completeness calculation
        must be shared with the validator, not enforced only during
        accept-promotion -- a receipt that was complete at generation
        time but is later hand-edited to remove the required witness
        entry must not silently revalidate."""
        rc = self._run(
            "scheduling",
            "--reviewer", "alice",
            "--policy-path", "docs/reliance-policy.md",
            "--artifact", self.artifacts[0],
            "--artifact", self.artifacts[1],
        )
        self.assertEqual(rc, 0)
        receipt_path = self.workspace / "specs" / "_promotions" / "scheduling.json"

        data = json.loads(receipt_path.read_text())
        data["artifact_manifest"] = [
            e for e in data["artifact_manifest"] if e["path"] != self.witness_path
        ]
        receipt_path.write_text(json.dumps(data))

        validate_rc = pipeline.main(
            ["--workspace", str(self.workspace), "validate-promotion", str(receipt_path)]
        )
        self.assertEqual(validate_rc, 1)


class CmdValidateWorkPackageIntegrationTest(unittest.TestCase):
    """Exercised through pipeline.main() end to end, matching the pattern
    used for validate/approve -- not just the underlying library call."""

    def _run(self, *args):
        return pipeline.main(["--workspace", str(WP_FIXTURE_ROOT), "validate-work-package", *args])

    def test_valid_manifest_passes(self):
        manifest = WP_FIXTURE_ROOT / "ci" / "manifest" / "WP-SCHED-001.json"
        rc = self._run(
            str(manifest), "--specs-search-root", str(WP_FIXTURE_ROOT / "crates" / "scheduler" / "specs")
        )
        self.assertEqual(rc, 0)

    def test_omitting_search_root_defaults_to_workspace_and_still_resolves_assumptions(self):
        """Not 'degrades to info and passes anyway' -- omitting
        --specs-search-root defaults it to --workspace (external review,
        high severity: the flag used to default to None, which let
        assumption-ref resolution silently not run at all). The check
        still genuinely executes and succeeds here because the fixture's
        boundary really is reachable from the workspace root."""
        manifest = WP_FIXTURE_ROOT / "ci" / "manifest" / "WP-SCHED-001.json"
        rc = self._run(str(manifest))
        self.assertEqual(rc, 0)

    def test_search_root_pointed_somewhere_the_boundary_cannot_be_found_fails(self):
        """Proves the check actually runs rather than silently passing --
        an empty directory can never contain the referenced boundary."""
        manifest = WP_FIXTURE_ROOT / "ci" / "manifest" / "WP-SCHED-001.json"
        with tempfile.TemporaryDirectory() as empty_dir:
            rc = self._run(str(manifest), "--specs-search-root", empty_dir)
            self.assertEqual(rc, 1)

    def test_manifest_with_bad_gate_hash_fails(self):
        data = json.loads((WP_FIXTURE_ROOT / "ci" / "manifest" / "WP-SCHED-001.json").read_text())
        data["gate_integrity"][0]["hash"] = "sha256:" + "0" * 64
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(data, f)
            bad_manifest = Path(f.name)
        try:
            rc = self._run(str(bad_manifest))
            self.assertEqual(rc, 1)
        finally:
            bad_manifest.unlink()

    def test_manifest_with_witness_mitigation_above_low_risk_fails_through_the_cli(self):
        """plan.md §12/§16.5 (chainlink #36): G6 must be reachable through
        the real pipeline.py CLI path, not just the library-level
        validate_data() call the other tests here exercise."""
        data = json.loads((WP_FIXTURE_ROOT / "ci" / "manifest" / "WP-SCHED-001.json").read_text())
        entry = data["definition_of_done"]["trusted_assumptions"][0]
        entry["risk"] = "high"
        entry["mitigations"] = [
            {"kind": "witness", "reference": "specs/_witnesses/scheduler_dispatch.json"},
            {"kind": "human-risk-acceptance", "reference": "PROM-SCHED-001"},
        ]
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(data, f)
            bad_manifest = Path(f.name)
        try:
            buffer = io.StringIO()
            with redirect_stdout(buffer):
                rc = self._run(
                    str(bad_manifest), "--specs-search-root", str(WP_FIXTURE_ROOT / "crates" / "scheduler" / "specs")
                )
            self.assertEqual(rc, 1)
            self.assertIn("G6", buffer.getvalue())
            self.assertIn("acceptable at risk tier low only", buffer.getvalue())
        finally:
            bad_manifest.unlink()

    def test_missing_manifest_path_is_a_clean_one_line_error_not_a_traceback(self):
        """chainlink #83 (date-ligature-030, found by the date-creusot
        pilot at Stage 7): `validate-work-package <missing path>` used to
        die inside pathlib with a raw FileNotFoundError traceback -- the
        exit code was already 1, but nothing named the offending argument
        or said what the command expected. Now exactly one line on stderr
        carrying both, and still exit 1."""
        missing = Path("/tmp/nonexistent-wp.json")
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = self._run(str(missing))
        self.assertEqual(rc, 1)
        self.assertEqual(
            err.getvalue().splitlines()[0],
            f"error: manifest not found: {missing}",
        )
        self.assertIn("next action (human-decision)", err.getvalue())
        self.assertIn("generate-work-package --plan", err.getvalue())
        self.assertIn(f"--path {missing}", err.getvalue())
        self.assertNotIn("Traceback", out.getvalue() + err.getvalue())

    def test_directory_in_place_of_a_manifest_is_a_clean_one_line_error(self):
        """The same shared path-loading defect's second shape: a
        directory argument used to raise IsADirectoryError with the same
        raw traceback. One guard, both shapes (chainlink #83)."""
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = self._run("/tmp")
        self.assertEqual(rc, 1)
        self.assertEqual(err.getvalue().strip(), "error: manifest path is a directory, expected a file: /tmp")
        self.assertNotIn("Traceback", out.getvalue() + err.getvalue())

    def test_missing_manifest_is_reported_before_the_workspace_descriptor(self):
        """The positional argument is the one the user actually got
        wrong, so it wins the error race: in a workspace with no
        project-descriptor.json (the default --descriptor target), the
        command still reports the bad manifest path rather than
        whatever the workspace happens to lack next."""
        with tempfile.TemporaryDirectory() as workspace:
            missing = Path(workspace) / "wp.json"
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                rc = pipeline.main(["--workspace", workspace, "validate-work-package", str(missing)])
            self.assertEqual(rc, 1)
            self.assertEqual(
                err.getvalue().splitlines()[0],
                f"error: manifest not found: {missing}",
            )
            self.assertIn("next action (human-decision)", err.getvalue())
            self.assertIn("generate-work-package --plan", err.getvalue())
            self.assertNotIn("Traceback", out.getvalue() + err.getvalue())

    def test_missing_default_descriptor_is_a_clean_error_not_a_traceback(self):
        """Same defect class, same command (chainlink #83): a manifest
        that exists but a workspace with no project-descriptor.json used
        to traceback out of load_project_descriptor(). Still fail-closed
        -- the standalone CLI has never had a way to skip canonical-crate
        restriction -- but the error now names the file it wanted."""
        manifest = WP_FIXTURE_ROOT / "ci" / "manifest" / "WP-SCHED-001.json"
        with tempfile.TemporaryDirectory() as workspace:
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                rc = pipeline.main(["--workspace", workspace, "validate-work-package", str(manifest)])
            self.assertEqual(rc, 1)
            self.assertIn("error: cannot read project descriptor", err.getvalue())
            self.assertIn("project-descriptor.json", err.getvalue())
            self.assertNotIn("Traceback", out.getvalue() + err.getvalue())


class LoadProjectDescriptorTest(unittest.TestCase):
    def test_valid_descriptor_loads(self):
        data = pipeline.load_project_descriptor(
            ROOT / "schemas" / "examples" / "project-descriptor.greenfield.example.json"
        )
        self.assertEqual(data["mode"], "greenfield")

    def test_invalid_descriptor_raises_with_message(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump({"schema_version": "1.0"}, f)  # missing everything else required
            path = Path(f.name)
        try:
            with self.assertRaises(pipeline.PipelineError):
                pipeline.load_project_descriptor(path)
        finally:
            path.unlink()

    def test_invalid_descriptor_error_names_the_offending_property(self):
        """chainlink #73: the load error names the offending property with
        its JSON path and the permitted alternatives, so recovering from a
        descriptor typo is not trial and error against an undocumented
        schema."""
        data = json.loads(json.dumps(VALID_DESCRIPTOR))
        data["closure"] = {"kind": "deductive"}  # a near-miss of closure_kind
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(data, f)
        path = Path(f.name)
        try:
            with self.assertRaises(pipeline.PipelineError) as ctx:
                pipeline.load_project_descriptor(path)
            message = str(ctx.exception)
            self.assertIn("unexpected property 'closure'", message)
            self.assertIn("permitted:", message)
            self.assertIn("closure_kind", message)
        finally:
            path.unlink()


class UninitializedWorkspaceTest(unittest.TestCase):
    """chainlink #108, reported from the swisstable-verus pilot
    (`swisstable-verus-mcp-007`): `extract-c-static --target ...` and
    `validate` in a root that was never `init`-ialised died with a raw
    `FileNotFoundError` traceback at exit 1 -- naming neither the file the
    command wanted nor the command that creates it -- while `status`,
    `check` and `doctor` reported the same condition as data and `migrate
    --upgrade` named `ligature init`.

    Every command below loads the descriptor through the same
    `project_descriptor.load_project_descriptor`, so every one of them had
    the identical crash (verified against the pre-#108 tree: all fifteen
    printed a traceback). The guard now lives in the one function that reads
    the file -- `project_descriptor.read_descriptor_text`, which
    `load_project_descriptor` calls -- and these tests pin the whole class
    to the one-line diagnostic so no command can reintroduce the traceback
    behind it."""

    # Each command's first act is the descriptor load, so this is just
    # enough argv for each to reach it inside an empty workspace. The
    # `draft` argv names a REAL registered template (chainlink #105 moved
    # template resolution ahead of the descriptor load, so an unregistered
    # name is refused on its own terms before the descriptor is ever read --
    # which is correct, and is why this list cannot be a throwaway name).
    DESCRIPTOR_COMMANDS = (
        ["validate"],
        ["extract-c-static", "--target", "x86_64-unknown-linux-gnu"],
        ["check-bridges"],
        ["gate-g9"],
        ["gate-g14"],
        ["gate-g18"],
        ["gate-g19"],
        ["gate-g20"],
        ["generate-feature-ledger"],
        ["generate-contact-sheet"],
        ["measure-gold-set"],
        ["select-pilot-cluster"],
        ["draft", "0", "evidence-intake", "evidence/E-1.json"],
        ["approve", "crates/a/specs/thing.json", "--reviewer", "r"],
        ["promote-evidence", "crates/a/specs/thing.json"],
    )

    def _run(self, workspace, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = pipeline.main(["--workspace", workspace, *argv])
        return rc, out.getvalue(), err.getvalue()

    def test_every_descriptor_using_command_reports_it_as_one_line(self):
        """The pilot's expectation: one line on stderr, nothing on stdout,
        no traceback anywhere, and a non-zero exit. The message is
        asserted in full rather than by substring -- a second wording for
        the same condition is exactly the drift the one shared guard
        exists to prevent."""
        with tempfile.TemporaryDirectory() as workspace:
            expected = str(Path(workspace) / "project-descriptor.json")
            for argv in self.DESCRIPTOR_COMMANDS:
                with self.subTest(command=" ".join(argv)):
                    rc, out, err = self._run(workspace, *argv)
                    self.assertEqual(rc, 1)
                    self.assertEqual(out, "")
                    (line,) = err.strip().splitlines()
                    self.assertEqual(
                        line,
                        f"error: cannot read project descriptor {expected}: no such file -- "
                        "run `ligature init --mode <mode>` to create one, or pass "
                        "--descriptor <path> to name a descriptor that exists",
                    )

    def test_it_names_the_same_command_migrate_does(self):
        """`migrate --upgrade` in the same root already said `workspace is
        not initialized; run ligature init ...`. Both conditions are now
        one line naming the command that fixes them, which is what makes
        the pilot's comparison -- `extract-c-static` should behave like
        `migrate`, not like a traceback -- hold."""
        with tempfile.TemporaryDirectory() as workspace:
            for argv in (
                ["migrate", "--upgrade"],
                ["extract-c-static", "--target", "x86_64-unknown-linux-gnu"],
            ):
                with self.subTest(command=argv[0]):
                    rc, _, err = self._run(workspace, *argv)
                    self.assertNotEqual(rc, 0)
                    (line,) = err.strip().splitlines()
                    self.assertIn("ligature init", line)

    def test_the_commands_that_never_crashed_are_untouched(self):
        """`status` reports the absent descriptor as data at exit 0 and
        `check` reports it as `invalid_input` at exit 5. Those are the
        surfaces the pilot used to show the crash was a defect; a guard
        that turned them into errors would have traded one inconsistency
        for another."""
        with tempfile.TemporaryDirectory() as workspace:
            rc, out, _ = self._run(workspace, "status")
            self.assertEqual(rc, 0)
            self.assertIn("descriptor: absent (project-descriptor.json)", out)
            rc, out, _ = self._run(workspace, "check")
            self.assertEqual(rc, 5)
            self.assertIn("no project descriptor present", out)
            rc, _, _ = self._run(workspace, "doctor")
            self.assertEqual(rc, 0)

    def test_a_descriptor_named_by_the_flag_is_reported_as_itself(self):
        """--descriptor selects which file the command is asking for, so a
        bad one is reported as itself and never as the workspace default
        the command would otherwise have used."""
        with tempfile.TemporaryDirectory() as workspace:
            other = Path(workspace) / "elsewhere" / "other-descriptor.json"
            rc, _, err = self._run(
                workspace, "--descriptor", str(other),
                "extract-c-static", "--target", "x86_64-unknown-linux-gnu",
            )
            self.assertEqual(rc, 1)
            self.assertIn(str(other), err)
            self.assertNotIn("project-descriptor.json", err)

    def test_a_descriptor_that_is_a_directory_is_not_reported_as_missing(self):
        """A different condition, so a different line: telling someone to
        run `init` because their `--descriptor` names a directory would
        send them to fix the wrong thing."""
        with tempfile.TemporaryDirectory() as workspace:
            (Path(workspace) / "project-descriptor.json").mkdir()
            rc, _, err = self._run(workspace, "extract-c-static", "--target", "x86_64-unknown-linux-gnu")
            self.assertEqual(rc, 1)
            self.assertIn("is a directory, expected a file", err)
            self.assertNotIn("ligature init", err)


class CmdApproveConceptSpecIntegrationTest(unittest.TestCase):
    """chainlink #105: a concept spec was draftable and not approvable.

    `draft 3 concept-to-code <crate>/specs/<snake>.json` staged
    `<target>.json.draft` and `approve` refused the target verbatim with
    `no validator recognizes target ... -- this pipeline only validates
    boundary contracts at ...`; no `promote-*` verb covered one either. A
    `.draft` suffix matches no consumer's `*.json` glob, so the staged spec
    was invisible to G2+ (`applies_to` unverifiable, info), to witness G2
    (which fails closed: `no concept spec under the search root declares
    concept ...`), and to G18/G19/G20. The only route left was hand-writing
    a file into a `protected_root`, which the installed skill's authority
    boundary 5 forbids.

    These tests run the real `draft` -> `approve` path over the CLI, and
    then measure the consequence the pilot reported: with a promoted spec
    present, a boundary contract whose `callee_guarantee.applies_to` does
    not cover its callee method is REFUSED at exit 1; without one the same
    contract approves at exit 0 and reports the guarantee as merely
    unverifiable. That second case is the defect itself, kept here so the
    first cannot be made to pass by weakening the check."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.tmp.name)
        (self.workspace / "crate_a" / "specs" / "_boundaries").mkdir(parents=True)
        self.descriptor_path = self.workspace / "project-descriptor.json"
        descriptor = json.loads(json.dumps(VALID_DESCRIPTOR))
        descriptor["write_set"]["protected_roots"] = ["crate_a/specs/**"]
        self.descriptor_path.write_text(json.dumps(descriptor))
        self.spec_target = self.workspace / "crate_a" / "specs" / "task_queue.json"
        self.boundary_target = (
            self.workspace / "crate_a" / "specs" / "_boundaries"
            / "scheduler_dispatch__to__task_queue_pop_ready.json"
        )

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, *args) -> int:
        # stdout/stderr are swallowed rather than asserted: the exit code
        # and the files on disk are what these tests are about, and a
        # failing case should not bury them under a rendered prompt.
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            return pipeline.main([
                "--workspace", str(self.workspace),
                "--descriptor", str(self.descriptor_path),
                *args,
            ])

    def _concept_spec(self, **overrides) -> dict:
        data = {
            "schema_version": "1.0",
            "concept": "TaskQueue",
            "cluster": "data-model",
            "english_description": "A priority queue of tasks ordered by deadline",
            "verifier": "creusot",
            "queries": [
                {
                    "english": "Returns the number of tasks in the queue",
                    "rust_sig": "fn len(&self) -> usize",
                    "pure": True,
                    "witness_required": True,
                },
            ],
            "commands": [
                {
                    "english": "Removes and returns the task with the earliest deadline",
                    "rust_sig": "fn pop_ready(&mut self) -> Option<Task>",
                },
            ],
            "constraints": [
                {
                    "english": "pop_ready yields a task whenever the queue is non-empty",
                    "logic": "self.len() > 0",
                    "kind": "postcondition",
                    "source": "hand",
                    "applies_to": ["pop_ready"],
                    "id": "C001",
                },
            ],
            "adversary_table": [
                {
                    "scenario": "Pushing a task with a deadline in the past",
                    "violates": "deadline ordering",
                    "resolution": "reject",
                },
            ],
        }
        data.update(overrides)
        return data

    def _boundary_draft(self) -> None:
        self._write_draft(self.boundary_target, {
            "schema_version": "1.0",
            "boundary_id": "scheduler_dispatch__to__task_queue_pop_ready",
            "caller": {"concept": "Scheduler", "method": "dispatch"},
            "callee": {"concept": "TaskQueue", "method": "pop_ready"},
            "callee_guarantees": ["TaskQueue.C001"],
        })

    def _write_draft(self, target: Path, data: dict) -> None:
        target.with_suffix(target.suffix + ".draft").write_text(json.dumps(data))

    def _draft_via_cli(self, target: Path, data: dict) -> int:
        """The real `draft 3 concept-to-code` command with the model backend
        stubbed by handing the JSON on stdin (llm_backend.kind: manual), so
        this exercises cmd_draft's template resolution, parse_llm_json_
        output, stage_draft and immediate G1a/G1b rather than a
        hand-written .draft."""
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as stream:
            json.dump(data, stream)
            model_output = Path(stream.name)
        self.addCleanup(model_output.unlink)
        with model_output.open() as stdin:
            with mock.patch.object(sys, "stdin", stdin):
                return self._run(
                    "draft", "3", "concept-to-code", str(target),
                    "--var", "concept=TaskQueue",
                    "--var", "cluster=data-model",
                    "--var", "verifier=creusot",
                    "--var", "source_material=a C++ priority queue",
                    "--var", "prior_artifact=",
                    "--var", "finding=",
                )

    def test_a_drafted_concept_spec_is_approved_and_carries_the_review_block(self):
        """The issue's repro, both halves: `draft` stages, then `approve`
        promotes -- where before this fix the second command answered
        `no validator recognizes target`."""
        rc = self._draft_via_cli(self.spec_target, self._concept_spec())
        self.assertEqual(rc, 0)
        draft_path = self.spec_target.with_suffix(".json.draft")
        self.assertTrue(draft_path.is_file())

        rc = self._run("approve", str(self.spec_target), "--reviewer", "alice", "--reviewed-at", "2026-10-02")
        self.assertEqual(rc, 0)
        self.assertFalse(draft_path.exists())
        promoted = json.loads(self.spec_target.read_text())
        self.assertEqual(promoted["review"], {"reviewer": "alice", "reviewed_at": "2026-10-02"})
        # And the approval is in the audit trail #82 reads back, so a
        # promotion that includes this spec can prove it was reviewed.
        log = json.loads(
            (self.workspace / "ci" / "results" / "review_log.jsonl").read_text().splitlines()[0]
        )
        self.assertEqual(log["target_path"], str(self.spec_target))
        self.assertEqual(log["reviewer"], "alice")

    def test_a_concept_spec_with_duplicate_stable_ids_is_not_staged(self):
        data = self._concept_spec()
        duplicate = dict(data["constraints"][0])
        duplicate["english"] = "The queue preserves a second distinct ordering property"
        data["constraints"].append(duplicate)

        rc = self._draft_via_cli(self.spec_target, data)

        self.assertEqual(rc, 1)
        self.assertFalse(self.spec_target.with_suffix(".json.draft").exists())

    def test_approval_rejects_duplicate_stable_ids(self):
        data = self._concept_spec()
        duplicate = dict(data["constraints"][0])
        duplicate["english"] = "The queue preserves a second distinct ordering property"
        data["constraints"].append(duplicate)
        self._write_draft(self.spec_target, data)

        rc = self._run("approve", str(self.spec_target), "--reviewer", "alice")

        self.assertEqual(rc, 1)
        self.assertFalse(self.spec_target.exists())
        self.assertTrue(self.spec_target.with_suffix(".json.draft").exists())

    def test_the_approve_dispatcher_recognizes_a_concept_spec(self):
        """Pinned against the dispatcher's own refusal, since that message
        is what the pilot quoted verbatim."""
        validate_fn = pipeline._select_validate_fn(self.spec_target, self.workspace, VALID_DESCRIPTOR)
        data = self._concept_spec(review={"reviewer": "alice", "reviewed_at": "2026-10-02"})
        self.assertEqual(validate_fn(self.spec_target, data), [])

    def test_a_concept_spec_named_wrong_is_refused_at_approval(self):
        wrong = self.workspace / "crate_a" / "specs" / "queues.json"
        self._write_draft(wrong, self._concept_spec())
        rc = self._run("approve", str(wrong), "--reviewer", "alice")
        self.assertEqual(rc, 1)
        self.assertFalse(wrong.exists())

    def test_a_schema_invalid_concept_spec_is_refused_at_approval(self):
        broken = self._concept_spec()
        del broken["adversary_table"]
        self._write_draft(self.spec_target, broken)
        rc = self._run("approve", str(self.spec_target), "--reviewer", "alice")
        self.assertEqual(rc, 1)
        self.assertFalse(self.spec_target.exists())

    def test_a_promoted_spec_makes_a_boundary_guarantee_resolvable_at_approve_time(self):
        """The promotion path working in the direction it has to work in:
        with the spec promoted, `TaskQueue.C001` resolves and its
        `applies_to` covers the callee method `pop_ready`, so the boundary
        contract promotes -- which could not happen at all before #105."""
        self._write_draft(self.spec_target, self._concept_spec())
        self.assertEqual(self._run("approve", str(self.spec_target), "--reviewer", "alice"), 0)
        self._boundary_draft()
        self.assertEqual(self._run("approve", str(self.boundary_target), "--reviewer", "alice"), 0)

    def test_a_guarantee_whose_applies_to_misses_the_callee_is_now_refused(self):
        """The gate the missing promotion path was hiding. With the spec
        promoted, G2+ resolves `TaskQueue.C001`, finds its `applies_to` is
        `['len']`, and this boundary's callee method is `pop_ready` -- so
        `approve` refuses. The pilot measured four such contracts approving
        at exit 0 while the check was unreachable."""
        spec = self._concept_spec()
        spec["constraints"][0]["applies_to"] = ["len"]
        self._write_draft(self.spec_target, spec)
        self.assertEqual(self._run("approve", str(self.spec_target), "--reviewer", "alice"), 0)
        self._boundary_draft()
        rc = self._run("approve", str(self.boundary_target), "--reviewer", "alice")
        self.assertEqual(rc, 1)
        self.assertFalse(self.boundary_target.exists())

    def test_without_a_promoted_spec_the_same_boundary_approves_silently(self):
        """The condition #105 was reported for, kept so the test above
        cannot pass by weakening G2+ instead of making it reachable: with
        no promoted concept spec there is nothing to resolve `applies_to`
        against, so the check is skipped and reported `unverifiable` at
        info -- and `approve` exits 0."""
        self._boundary_draft()
        rc = self._run("approve", str(self.boundary_target), "--reviewer", "alice")
        self.assertEqual(rc, 0)
        self.assertTrue(self.boundary_target.is_file())

    def test_a_staged_draft_declares_no_feature_until_it_is_approved(self):
        """A `.draft` matches no consumer's `*.json` glob, which is exactly
        why a spec that could not be promoted was invisible rather than
        wrong: it neither resolved a query nor declared a feature -- and
        G18's declared feature set comes from `queries[].witness_required`,
        so an unpromotable spec left G18/G19/G20 measuring nothing. So the
        tests above are about PROMOTION, not about the file existing."""
        from gate_g18 import discover_declared_features
        from select_pilot_cluster import discover_concepts

        self._write_draft(self.spec_target, self._concept_spec())
        resolved, findings = discover_concepts(VALID_DESCRIPTOR, self.workspace)
        self.assertEqual((resolved, findings), ({}, []))
        self.assertEqual(discover_declared_features(self.workspace / "crate_a" / "specs"), [])

        self.assertEqual(self._run("approve", str(self.spec_target), "--reviewer", "alice"), 0)
        resolved, findings = discover_concepts(VALID_DESCRIPTOR, self.workspace)
        self.assertEqual([f.reason for f in findings], [])
        self.assertEqual(sorted(resolved), ["TaskQueue"])
        self.assertEqual(
            [(concept, query) for concept, query, _ in discover_declared_features(
                self.workspace / "crate_a" / "specs"
            )],
            [("TaskQueue", "len")],
            "a promoted concept spec is where G18's declared witness_required set comes from",
        )


class BoundaryDeclaresThePreconditionItsBridgeDischargesTest(unittest.TestCase):
    """chainlink #111 end to end, through the real CLI: the swisstable-verus
    pilot's two shapes, in the order it ran them.

    Shape 1 (what the pilot did): approve the boundary contract, whose
    `callee_guarantees` lists only the callee's postcondition because the
    installed boundary template says a callee precondition does not go
    there -- then approve the bridge that discharges that precondition, and
    be refused at exit 1 by G2 with a message naming an impossibility the
    two installed templates created between them.

    Shape 2 (the fix): the boundary declares the precondition too, as the
    caller obligation the bridge discharges. The same bridge now promotes,
    and `validate-bridge` agrees.

    Shape 1's refusal is kept, deliberately: it is the message an author
    meets when the boundary still omits the obligation, and it must name the
    boundary contract as the remedy rather than leaving the author to guess
    which of the two artifacts is wrong."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.tmp.name)
        self.boundaries = self.workspace / "crate_a" / "specs" / "_boundaries"
        self.bridges = self.workspace / "crate_a" / "specs" / "_bridges"
        self.boundaries.mkdir(parents=True)
        self.bridges.mkdir(parents=True)
        self.descriptor_path = self.workspace / "project-descriptor.json"
        self.descriptor_path.write_text(json.dumps(VALID_DESCRIPTOR))
        self.spec_target = self.workspace / "crate_a" / "specs" / "task_queue.json"
        self.boundary_target = self.boundaries / "scheduler_dispatch__to__task_queue_pop_ready.json"
        self.bridge_target = self.bridges / "BR-SCHED-TQ-001.json"

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, *args):
        """Returns (exit code, everything the commands printed) -- the
        output matters here because the refusal text IS the artifact an
        author acts on."""
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out):
            rc = pipeline.main([
                "--workspace", str(self.workspace),
                "--descriptor", str(self.descriptor_path),
                *args,
            ])
        return rc, out.getvalue()

    def _concept_spec(self) -> dict:
        """A callee declaring one obligation of each role: C001, the
        precondition the caller must establish, and C002, the postcondition
        the caller then relies on."""
        return {
            "schema_version": "1.0",
            "concept": "TaskQueue",
            "cluster": "data-model",
            "english_description": "A priority queue of tasks ordered by deadline",
            "verifier": "creusot",
            "queries": [
                {
                    "english": "Returns the number of tasks in the queue",
                    "rust_sig": "fn len(&self) -> usize",
                    "pure": True,
                    "witness_required": False,
                },
            ],
            "commands": [
                {
                    "english": "Removes and returns the task with the earliest deadline",
                    "rust_sig": "fn pop_ready(&mut self) -> Option<Task>",
                },
            ],
            "constraints": [
                {
                    "english": "pop_ready is called only when a task is due by now",
                    "logic": "self.has_due(self.now())",
                    "kind": "precondition",
                    "source": "hand",
                    "applies_to": ["pop_ready"],
                    "id": "C001",
                },
                {
                    "english": "pop_ready returns the task with the earliest deadline",
                    "logic": "self.len() > 0",
                    "kind": "postcondition",
                    "source": "hand",
                    "applies_to": ["pop_ready"],
                    "id": "C002",
                },
            ],
            "adversary_table": [
                {
                    "scenario": "Pushing a task with a deadline in the past",
                    "violates": "deadline ordering",
                    "resolution": "reject",
                },
            ],
        }

    def _write_draft(self, target: Path, data: dict) -> None:
        target.with_suffix(target.suffix + ".draft").write_text(json.dumps(data))

    def _promote_concept_spec(self) -> None:
        self._write_draft(self.spec_target, self._concept_spec())
        rc, output = self._run("approve", str(self.spec_target), "--reviewer", "alice")
        self.assertEqual(rc, 0, output)

    def _write_boundary_draft(self, guarantees) -> None:
        self._write_draft(self.boundary_target, {
            "schema_version": "1.0",
            "boundary_id": "scheduler_dispatch__to__task_queue_pop_ready",
            "caller": {"concept": "Scheduler", "method": "dispatch"},
            "callee": {"concept": "TaskQueue", "method": "pop_ready"},
            "callee_guarantees": list(guarantees),
        })

    def _write_bridge_draft(self) -> None:
        self._write_draft(self.bridge_target, {
            "schema_version": "1.0",
            "bridge_id": "BR-SCHED-TQ-001",
            "boundary_id": "scheduler_dispatch__to__task_queue_pop_ready",
            "callee_requirement": "TaskQueue.C001",
            "available_contract_facts": [
                {"obligation_id": "Scheduler.C010", "role": "caller-precondition"},
            ],
            "target_expression": "TaskQueue.pop_ready(args, callee_state)",
            "protocol_class": "pairwise",
            "bridge_logic": {
                "bindings": {"caller_self": "Scheduler"},
                "premises": ["caller_self.has_due_task()"],
                "conclusion": {"obligation_id": "TaskQueue.C001"},
            },
        })

    def test_the_pilots_first_shape_is_refused_and_the_remedy_names_the_boundary(self):
        """The boundary declares only the postcondition; the bridge discharges
        the precondition. G2 refuses at exit 1, writes nothing, and says the
        boundary contract is the thing to re-draft."""
        self._promote_concept_spec()
        self._write_boundary_draft(["TaskQueue.C002"])
        rc, output = self._run("approve", str(self.boundary_target), "--reviewer", "alice")
        self.assertEqual(rc, 0, output)
        self.assertTrue(self.boundary_target.is_file())

        self._write_bridge_draft()
        rc, output = self._run("approve", str(self.bridge_target), "--reviewer", "alice")
        self.assertEqual(rc, 1)
        self.assertFalse(self.bridge_target.exists())
        self.assertIn("TaskQueue.C001", output)
        self.assertIn("re-draft the boundary contract", output)

    def test_the_same_bridge_promotes_once_the_boundary_declares_the_precondition(self):
        """The fix, measured where the pilot measured it: the boundary
        template now says a callee precondition belongs here, as the caller
        obligation a bridge discharges, so the pilot's second shape is a
        documented artifact rather than a deviation from the template."""
        self._promote_concept_spec()
        self._write_boundary_draft(["TaskQueue.C001", "TaskQueue.C002"])
        rc, output = self._run("approve", str(self.boundary_target), "--reviewer", "alice")
        self.assertEqual(rc, 0, output)

        self._write_bridge_draft()
        rc, output = self._run("approve", str(self.bridge_target), "--reviewer", "alice")
        self.assertEqual(rc, 0, output)
        promoted = json.loads(self.bridge_target.read_text())
        self.assertEqual(promoted["callee_requirement"], "TaskQueue.C001")
        self.assertEqual(promoted["review"]["reviewer"], "alice")

        # ...and the next command agrees with what approve just promoted.
        rc, output = self._run("validate-bridge")
        self.assertEqual(rc, 0, output)

    def test_the_boundary_gate_reports_the_precondition_as_a_caller_obligation(self):
        """The role distinction is visible where an operator reads it, and
        it does not block: `validate` exits 0 with the entry named as the
        obligation a bridge discharges rather than a guarantee the callee
        provides -- so the role is never read off the field name alone."""
        self._promote_concept_spec()
        self._write_boundary_draft(["TaskQueue.C001", "TaskQueue.C002"])
        rc, output = self._run("approve", str(self.boundary_target), "--reviewer", "alice")
        self.assertEqual(rc, 0, output)

        rc, output = self._run("validate")
        self.assertEqual(rc, 0, output)
        self.assertIn("TaskQueue.C001", output)
        self.assertIn("caller obligation", output)
        self.assertIn("NOT a guarantee the callee provides", output)


VALID_DESCRIPTOR = {    "schema_version": "1.0",
    "project": {"name": "repro", "crate_naming_convention": "^repro-[a-z]+"},
    "mode": "greenfield",
    "crates": [
        {"crate_dir": "crate_a", "contracts_crate": "contracts", "specs_search_root": "crate_a/specs"}
    ],
    "verifier_policy": {"default": "creusot"},
    "compatibility_policy": {"reliance_policy_path": "docs/reliance-policy.md"},
    "write_set": {"allowed_roots": [], "protected_roots": []},
    "gate_integrity": [],
    "review": {"reviewer": "repro", "reviewed_at": "2026-08-27"},
}

REALIZATION = {
    "requirement": "required",
    "config_scope": {"target": "x86_64-unknown-linux-gnu", "features": ["default"], "cfg": []},
}


class CmdApproveIntegrationTest(unittest.TestCase):
    """Requested directly by the third review pass: real cmd_approve
    integration tests for G1a failure, G2+ failure, and a mislocated
    boundary -- the actual reproduction they used (a boundary under a
    typo'd _boundary/ directory, singular, was approved with zero gating
    because the dispatcher fell back to SKIP_VALIDATION for anything it
    didn't recognize)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.tmp.name)
        specs = self.workspace / "crate_a" / "specs"
        (specs / "_boundaries").mkdir(parents=True)
        (specs / "_interactions").mkdir(parents=True)
        (specs / "_exemptions").mkdir(parents=True)
        (specs / "_protocol_debt").mkdir(parents=True)
        # Workspace-level, deliberately NOT under crate_a/ -- proves the
        # dispatcher recognizes it without any crate membership (chainlink
        # #20: conflict-resolution records aren't crate-scoped at all).
        (self.workspace / "evidence").mkdir(parents=True)
        (self.workspace / "specs" / "_conflicts").mkdir(parents=True)
        # Reliance policy is resolved from authoritative concept specs.
        # These integration fixtures exercise approval behavior, so give
        # them the same valid declarations as a real descriptor-rooted
        # project rather than relying on the old implicit verifier guess.
        fixture_spec = ROOT / "tests" / "fixtures" / "boundary_contracts" / "valid_crate" / "specs" / "task_queue.json"
        (specs / "task_queue.json").write_text(fixture_spec.read_text())
        (specs / "scheduler.json").write_text(json.dumps({
            "schema_version": "1.0",
            "concept": "Scheduler",
            "cluster": "scheduling",
            "kind": "struct",
            "english_description": "A component that dispatches ready tasks to execution workers.",
            "verifier": "creusot",
            "queries": [{"english": "How many tasks are awaiting dispatch?", "rust_sig": "fn pending_count(&self) -> usize", "pure": True}],
            "commands": [],
            "constraints": [{"english": "Dispatch does not duplicate a task", "logic": "true", "kind": "invariant"}],
            "adversary_table": [{"scenario": "A worker is unavailable during dispatch", "violates": "progress", "resolution": "leave the task queued"}],
        }))
        self.descriptor_path = self.workspace / "project-descriptor.json"
        self.descriptor_path.write_text(json.dumps(VALID_DESCRIPTOR))

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, *args):
        return pipeline.main(
            ["--workspace", str(self.workspace), "--descriptor", str(self.descriptor_path), *args]
        )

    def test_g1a_failure_is_refused_and_writes_nothing(self):
        target = self.workspace / "crate_a" / "specs" / "_boundaries" / "scheduler_dispatch__to__task_queue_pop_ready.json"
        target.with_suffix(".json.draft").write_text(
            json.dumps({"boundary_id": "broken", "review": {"reviewer": "alice", "reviewed_at": "2026-08-26"}})
        )
        rc = self._run("approve", str(target), "--reviewer", "alice")
        self.assertEqual(rc, 1)
        self.assertFalse(target.exists())

    def test_g2_plus_failure_is_refused_and_writes_nothing(self):
        target = self.workspace / "crate_a" / "specs" / "_boundaries" / "scheduler_dispatch__to__task_queue_pop_ready.json"
        target.with_suffix(".json.draft").write_text(json.dumps({
            "schema_version": "1.0",
            "boundary_id": "scheduler_dispatch__to__task_queue_pop_ready",
            "caller": {"concept": "Scheduler", "method": "dispatch"},
            "callee": {"concept": "TaskQueue", "method": "pop_ready"},
            "callee_guarantees": ["TaskQueue.A006"],
        }))
        rc = self._run("approve", str(target), "--reviewer", "alice")
        self.assertEqual(rc, 1)
        self.assertFalse(target.exists())

    def test_mislocated_boundary_under_typo_directory_is_refused_not_silently_approved(self):
        """The actual reproduction: a boundary artifact placed under
        _boundary/ (singular -- missing the trailing s) used to match
        nothing in the dispatcher, fall back to SKIP_VALIDATION, and
        promote successfully with zero gating. Must now be refused."""
        typo_dir = self.workspace / "crate_a" / "specs" / "_boundary"
        typo_dir.mkdir(parents=True)
        target = typo_dir / "scheduler_dispatch__to__task_queue_pop_ready.json"
        target.with_suffix(".json.draft").write_text(
            json.dumps({"boundary_id": "broken", "review": {"reviewer": "alice", "reviewed_at": "2026-08-26"}})
        )
        rc = self._run("approve", str(target), "--reviewer", "alice")
        self.assertEqual(rc, 1)
        self.assertFalse(target.exists(), "mislocated boundary was promoted with no gate -- the exact bug reported")

    _VALID_PAYLOAD = {
        "schema_version": "1.0",
        "boundary_id": "scheduler_dispatch__to__task_queue_pop_ready",
        "caller": {"concept": "Scheduler", "method": "dispatch"},
        "callee": {"concept": "TaskQueue", "method": "pop_ready"},
        "callee_guarantees": ["TaskQueue.C003"],
    }

    def test_valid_boundary_under_wrong_parent_directory_is_refused(self):
        """Fourth review pass: "_boundaries" in target.parts matched a
        _boundaries component ANYWHERE in the path, not the crate's actual
        declared layout -- crate_a/not_specs/_boundaries/x.json (not even
        under specs/) matched and promoted a structurally valid boundary."""
        wrong_root = self.workspace / "crate_a" / "not_specs" / "_boundaries"
        wrong_root.mkdir(parents=True)
        target = wrong_root / "scheduler_dispatch__to__task_queue_pop_ready.json"
        target.with_suffix(".json.draft").write_text(json.dumps(self._VALID_PAYLOAD))
        rc = self._run("approve", str(target), "--reviewer", "alice")
        self.assertEqual(rc, 1)
        self.assertFalse(target.exists(), "boundary under the wrong parent directory was promoted")

    def test_valid_boundary_under_nested_boundaries_directory_is_refused(self):
        """specs/nested/_boundaries/ -- G1b's own 'flat' check doesn't
        catch this either, since the file DOES sit directly inside a
        directory literally named _boundaries; it has no opinion on where
        that _boundaries directory itself sits relative to specs/."""
        nested_root = self.workspace / "crate_a" / "specs" / "nested" / "_boundaries"
        nested_root.mkdir(parents=True)
        target = nested_root / "scheduler_dispatch__to__task_queue_pop_ready.json"
        target.with_suffix(".json.draft").write_text(json.dumps(self._VALID_PAYLOAD))
        rc = self._run("approve", str(target), "--reviewer", "alice")
        self.assertEqual(rc, 1)
        self.assertFalse(target.exists(), "boundary under a nested _boundaries directory was promoted")

    def test_valid_draft_is_approved(self):
        target = self.workspace / "crate_a" / "specs" / "_boundaries" / "scheduler_dispatch__to__task_queue_pop_ready.json"
        target.with_suffix(".json.draft").write_text(json.dumps({
            "schema_version": "1.0",
            "boundary_id": "scheduler_dispatch__to__task_queue_pop_ready",
            "caller": {"concept": "Scheduler", "method": "dispatch"},
            "callee": {"concept": "TaskQueue", "method": "pop_ready"},
            "callee_guarantees": ["TaskQueue.C003"],
        }))
        rc = self._run("approve", str(target), "--reviewer", "alice", "--reviewed-at", "2026-08-27")
        self.assertEqual(rc, 0)
        self.assertTrue(target.exists())

    def test_approve_valid_interaction_succeeds(self):
        """#16: _select_validate_fn's dispatcher extended to recognize
        interaction targets too, not just boundary contracts -- exercised
        end to end through approve, not just validate_interaction.py
        directly. Includes a reliance since G2++ (#17) requires at least
        one for a boundary-required edge."""
        self._write_promoted_boundary()
        target = self.workspace / "crate_a" / "specs" / "_interactions" / "I-SCHED-TQ-001.json"
        target.with_suffix(".json.draft").write_text(json.dumps({
            "schema_version": "1.0",
            "interaction_id": "I-SCHED-TQ-001",
            "caller": {"concept": "Scheduler", "method": "dispatch"},
            "callee": {"concept": "TaskQueue", "method": "pop_ready"},
            "edge_class": ["stateful"],
            "eligibility": "boundary-required",
            "rationale": "dispatch relies on pop_ready's return discipline",
            "reliances": [
                {
                    "obligation_id": "TaskQueue.C003",
                    "required_assurance": {
                        "required_claims": ["postcondition-holds"],
                        "accepted_evidence_kinds": ["creusot-deductive-check"],
                        "minimum_scope": {"input_domain": "queue_len_le_8"},
                        "trust_policy": {"assumptions_allowed": []},
                    },
                }
            ],
            "protocol_class": "pairwise",
            "realization": REALIZATION,
        }))
        rc = self._run("approve", str(target), "--reviewer", "alice")
        self.assertEqual(rc, 0)
        self.assertTrue(target.exists())

    def test_approve_boundary_required_interaction_without_reliances_is_refused(self):
        """G2++ (#17), exercised end to end through approve: a
        boundary-required interaction declaring no reliances must be
        refused, not silently promoted. realization is present so the
        refusal is unambiguously attributable to the missing reliance,
        not an incidental #18 schema violation."""
        target = self.workspace / "crate_a" / "specs" / "_interactions" / "I-SCHED-TQ-001.json"
        target.with_suffix(".json.draft").write_text(json.dumps({
            "schema_version": "1.0",
            "interaction_id": "I-SCHED-TQ-001",
            "caller": {"concept": "Scheduler", "method": "dispatch"},
            "callee": {"concept": "TaskQueue", "method": "pop_ready"},
            "edge_class": ["stateful"],
            "eligibility": "boundary-required",
            "rationale": "dispatch relies on pop_ready's return discipline",
            "protocol_class": "pairwise",
            "realization": REALIZATION,
        }))
        rc = self._run("approve", str(target), "--reviewer", "alice")
        self.assertEqual(rc, 1)
        self.assertFalse(target.exists())

    def test_approve_interaction_with_wrong_computed_eligibility_is_refused(self):
        target = self.workspace / "crate_a" / "specs" / "_interactions" / "I-SCHED-TQ-001.json"
        target.with_suffix(".json.draft").write_text(json.dumps({
            "schema_version": "1.0",
            "interaction_id": "I-SCHED-TQ-001",
            "caller": {"concept": "Scheduler", "method": "dispatch"},
            "callee": {"concept": "TaskQueue", "method": "pop_ready"},
            "edge_class": ["stateful"],
            "eligibility": "ignore",
            "rationale": "dispatch relies on pop_ready's return discipline",
            "protocol_class": "pairwise",
            "realization": REALIZATION,
        }))
        rc = self._run("approve", str(target), "--reviewer", "alice")
        self.assertEqual(rc, 1)
        self.assertFalse(target.exists())

    def test_approve_interaction_with_reliances_succeeds(self):
        """#17: reliances[].required_assurance, exercised end to end
        through approve, not just the schema/G1b unit tests."""
        self._write_promoted_boundary()
        target = self.workspace / "crate_a" / "specs" / "_interactions" / "I-SCHED-TQ-001.json"
        target.with_suffix(".json.draft").write_text(json.dumps({
            "schema_version": "1.0",
            "interaction_id": "I-SCHED-TQ-001",
            "caller": {"concept": "Scheduler", "method": "dispatch"},
            "callee": {"concept": "TaskQueue", "method": "pop_ready"},
            "edge_class": ["stateful"],
            "eligibility": "boundary-required",
            "rationale": "dispatch relies on pop_ready's return discipline",
            "reliances": [
                {
                    "obligation_id": "TaskQueue.C003",
                    "required_assurance": {
                        "required_claims": ["postcondition-holds"],
                        "accepted_evidence_kinds": ["creusot-deductive-check"],
                        "minimum_scope": {"input_domain": "queue_len_le_8"},
                        "trust_policy": {"assumptions_allowed": []},
                    },
                }
            ],
            "protocol_class": "pairwise",
            "realization": REALIZATION,
        }))
        rc = self._run("approve", str(target), "--reviewer", "alice")
        self.assertEqual(rc, 0)
        self.assertTrue(target.exists())

    def test_approve_interaction_with_dangling_evidence_link_is_refused(self):
        """G4 resolves interaction evidence_links against the real
        workspace evidence directory during approval. This reproduces the
        P2 report's inform-edge case, where R2 coverage cannot mask the
        dangling evidence reference."""
        target = self.workspace / "crate_a" / "specs" / "_interactions" / "I-SCHED-TQ-001.json"
        target.with_suffix(".json.draft").write_text(json.dumps({
            "schema_version": "1.0",
            "interaction_id": "I-SCHED-TQ-001",
            "caller": {"concept": "Scheduler", "method": "dispatch"},
            "callee": {"concept": "TaskQueue", "method": "pop_ready"},
            "edge_class": ["import-only"],
            "eligibility": "inform",
            "rationale": "dispatch imports the pop_ready interface",
            "evidence_links": ["E-999"],
            "protocol_class": "pairwise",
            "realization": REALIZATION,
        }))

        rc = self._run("approve", str(target), "--reviewer", "alice")

        self.assertEqual(rc, 1)
        self.assertFalse(target.exists(), "an interaction with a dangling evidence id was promoted")
        self.assertTrue(target.with_suffix(".json.draft").exists(), "failed approval must retain the reviewable draft")

    def test_approve_boundary_required_interaction_with_no_coverage_is_refused(self):
        """Chainlink #46 (R2), end to end through approve: no covering
        boundary contract or reviewed exemption anywhere in the crate --
        deliberately does NOT call self._write_promoted_boundary()."""
        target = self.workspace / "crate_a" / "specs" / "_interactions" / "I-SCHED-TQ-001.json"
        target.with_suffix(".json.draft").write_text(json.dumps({
            "schema_version": "1.0",
            "interaction_id": "I-SCHED-TQ-001",
            "caller": {"concept": "Scheduler", "method": "dispatch"},
            "callee": {"concept": "TaskQueue", "method": "pop_ready"},
            "edge_class": ["stateful"],
            "eligibility": "boundary-required",
            "rationale": "dispatch relies on pop_ready's return discipline",
            "reliances": [
                {
                    "obligation_id": "TaskQueue.C003",
                    "required_assurance": {
                        "required_claims": ["postcondition-holds"],
                        "accepted_evidence_kinds": ["creusot-deductive-check"],
                        "minimum_scope": {"input_domain": "queue_len_le_8"},
                        "trust_policy": {"assumptions_allowed": []},
                    },
                }
            ],
            "protocol_class": "pairwise",
            "realization": REALIZATION,
        }))
        rc = self._run("approve", str(target), "--reviewer", "alice")
        self.assertEqual(rc, 1)
        self.assertFalse(target.exists())

    def test_approve_interaction_with_type_split_violation_is_refused(self):
        """A verification-method value in required_claims must be
        refused by approve, not just by the standalone validator."""
        target = self.workspace / "crate_a" / "specs" / "_interactions" / "I-SCHED-TQ-001.json"
        target.with_suffix(".json.draft").write_text(json.dumps({
            "schema_version": "1.0",
            "interaction_id": "I-SCHED-TQ-001",
            "caller": {"concept": "Scheduler", "method": "dispatch"},
            "callee": {"concept": "TaskQueue", "method": "pop_ready"},
            "edge_class": ["stateful"],
            "eligibility": "boundary-required",
            "rationale": "dispatch relies on pop_ready's return discipline",
            "reliances": [
                {
                    "obligation_id": "TaskQueue.C003",
                    "required_assurance": {
                        "required_claims": ["kani-bounded-model-check"],
                        "accepted_evidence_kinds": ["creusot-deductive-check"],
                        "minimum_scope": {"input_domain": "queue_len_le_8"},
                        "trust_policy": {"assumptions_allowed": []},
                    },
                }
            ],
            "protocol_class": "pairwise",
            "realization": REALIZATION,
        }))
        rc = self._run("approve", str(target), "--reviewer", "alice")
        self.assertEqual(rc, 1)
        self.assertFalse(target.exists())

    def test_approve_interaction_without_realization_is_refused(self):
        """#18: realization.requirement + config_scope is required on
        every interaction (unlike reliances, unconditionally -- plan.md's
        issue text is 'each interaction edge declares', not conditioned
        on eligibility). Exercised end to end through approve."""
        target = self.workspace / "crate_a" / "specs" / "_interactions" / "I-SCHED-TQ-001.json"
        target.with_suffix(".json.draft").write_text(json.dumps({
            "schema_version": "1.0",
            "interaction_id": "I-SCHED-TQ-001",
            "caller": {"concept": "Scheduler", "method": "dispatch"},
            "callee": {"concept": "TaskQueue", "method": "pop_ready"},
            "edge_class": ["pure-data-type-reference"],
            "eligibility": "inform",
            "rationale": "dispatch relies on pop_ready's return discipline",
        }))
        rc = self._run("approve", str(target), "--reviewer", "alice")
        self.assertEqual(rc, 1)
        self.assertFalse(target.exists())

    def test_approve_valid_exemption_succeeds(self):
        """#16: same dispatcher extension, for exemption targets."""
        self._write_real_interaction("I-SCHED-TQ-002", "pairwise")
        target = self.workspace / "crate_a" / "specs" / "_exemptions" / "I-SCHED-TQ-002.json"
        target.with_suffix(".json.draft").write_text(json.dumps({
            "schema_version": "1.0",
            "interaction_id": "I-SCHED-TQ-002",
            "rationale": "Prototype scaffolding boundary, tracked for removal (chainlink:#41)",
        }))
        rc = self._run("approve", str(target), "--reviewer", "alice")
        self.assertEqual(rc, 0)
        self.assertTrue(target.exists())

    def _write_promoted_boundary(self) -> None:
        """A real, already-promoted (not .draft) boundary contract
        covering Scheduler.dispatch -> TaskQueue.pop_ready -- satisfies
        R2 (chainlink #46) for the boundary-required interaction fixtures
        this class reuses across many tests, all of which declare that
        same edge."""
        target = (
            self.workspace / "crate_a" / "specs" / "_boundaries"
            / "scheduler_dispatch__to__task_queue_pop_ready.json"
        )
        target.write_text(json.dumps({
            "schema_version": "1.0",
            "boundary_id": "scheduler_dispatch__to__task_queue_pop_ready",
            "caller": {"concept": "Scheduler", "method": "dispatch"},
            "callee": {"concept": "TaskQueue", "method": "pop_ready"},
            "callee_guarantees": ["TaskQueue.C003"],
            "review": {"reviewer": "alice", "reviewed_at": "2026-08-30"},
        }))

    def _write_real_interaction(self, interaction_id: str, protocol_class: str) -> None:
        """A real, already-promoted interaction file -- not a .draft --
        for protocol-debt cross-reference tests to resolve against.
        Mirrors how a debt record is normally filed against an
        interaction that already exists on disk."""
        target = self.workspace / "crate_a" / "specs" / "_interactions" / f"{interaction_id}.json"
        target.write_text(json.dumps({
            "schema_version": "1.0",
            "interaction_id": interaction_id,
            "caller": {"concept": "Scheduler", "method": "dispatch"},
            "callee": {"concept": "TaskQueue", "method": "pop_ready"},
            "edge_class": ["stateful"],
            "eligibility": "boundary-required",
            "rationale": "dispatch relies on pop_ready's return discipline",
            "reliances": [
                {
                    "obligation_id": "TaskQueue.C003",
                    "required_assurance": {
                        "required_claims": ["postcondition-holds"],
                        "accepted_evidence_kinds": ["creusot-deductive-check"],
                        "minimum_scope": {"input_domain": "queue_len_le_8"},
                        "trust_policy": {"assumptions_allowed": []},
                    },
                }
            ],
            "protocol_class": protocol_class,
            "realization": REALIZATION,
            "review": {"reviewer": "alice", "reviewed_at": "2026-08-30"},
        }))

    def _stage_non_pairwise_pair(self, interaction_id: str = "I-SCHED-TQ-006") -> tuple[Path, Path]:
        interaction_target = self.workspace / "crate_a" / "specs" / "_interactions" / f"{interaction_id}.json"
        debt_target = self.workspace / "crate_a" / "specs" / "_protocol_debt" / f"{interaction_id}.json"
        interaction_target.with_suffix(".json.draft").write_text(json.dumps({
            "schema_version": "1.0",
            "interaction_id": interaction_id,
            "caller": {"concept": "Scheduler", "method": "dispatch"},
            "callee": {"concept": "TaskQueue", "method": "pop_ready"},
            "edge_class": ["stateful"],
            "eligibility": "boundary-required",
            "rationale": "dispatch relies on pop_ready's return discipline",
            "reliances": [
                {
                    "obligation_id": "TaskQueue.C003",
                    "required_assurance": {
                        "required_claims": ["postcondition-holds"],
                        "accepted_evidence_kinds": ["creusot-deductive-check"],
                        "minimum_scope": {"input_domain": "queue_len_le_8"},
                        "trust_policy": {"assumptions_allowed": []},
                    },
                }
            ],
            "protocol_class": "non-pairwise",
            "realization": REALIZATION,
        }))
        debt_target.with_suffix(".json.draft").write_text(json.dumps({
            "schema_version": "1.0",
            "interaction_id": interaction_id,
            "rationale": "Multi-step handshake protocol, not yet modeled",
            "no_promoted_obligation_depends_on_protocol": True,
            "no_work_package_touches_its_path": True,
            "no_release_claim_includes_it": True,
            "tracking_issue": "chainlink:#99",
        }))
        return interaction_target, debt_target

    def test_approve_pair_bootstraps_non_pairwise_interaction_and_debt_atomically(self):
        """The two new artifacts validate against each other in one
        transaction; neither side must already be approved."""
        self._write_promoted_boundary()
        interaction_target, debt_target = self._stage_non_pairwise_pair()
        rc = self._run(
            "approve-pair",
            str(interaction_target),
            str(debt_target),
            "--reviewer",
            "alice",
            "--reviewed-at",
            "2026-09-01",
        )
        self.assertEqual(rc, 0)
        self.assertTrue(interaction_target.exists())
        self.assertTrue(debt_target.exists())
        self.assertFalse(interaction_target.with_suffix(".json.draft").exists())
        self.assertFalse(debt_target.with_suffix(".json.draft").exists())
        self.assertEqual(json.loads(interaction_target.read_text())["review"]["reviewer"], "alice")
        self.assertEqual(json.loads(debt_target.read_text())["review"]["reviewer"], "alice")

    def test_approve_pair_refuses_the_whole_pair_when_one_draft_is_invalid(self):
        interaction_target, debt_target = self._stage_non_pairwise_pair()
        debt_draft = debt_target.with_suffix(".json.draft")
        debt_data = json.loads(debt_draft.read_text())
        debt_data["no_work_package_touches_its_path"] = False
        debt_draft.write_text(json.dumps(debt_data))

        rc = self._run("approve-pair", str(interaction_target), str(debt_target), "--reviewer", "alice")
        self.assertEqual(rc, 1)
        self.assertFalse(interaction_target.exists())
        self.assertFalse(debt_target.exists())
        self.assertTrue(interaction_target.with_suffix(".json.draft").exists())
        self.assertTrue(debt_target.with_suffix(".json.draft").exists())

    def test_approve_pair_refuses_mismatched_body_ids_before_granting_coverage(self):
        """A debt record for an existing I-B must not be able to cover a
        new I-A merely because both are supplied to the pair command."""
        self._write_real_interaction("I-B", "non-pairwise")
        interaction_target, unused_debt_target = self._stage_non_pairwise_pair("I-A")
        unused_debt_target.with_suffix(".json.draft").unlink()
        debt_target = self.workspace / "crate_a" / "specs" / "_protocol_debt" / "I-B.json"
        debt_target.with_suffix(".json.draft").write_text(json.dumps({
            "schema_version": "1.0",
            "interaction_id": "I-B",
            "rationale": "Multi-step handshake protocol, not yet modeled",
            "no_promoted_obligation_depends_on_protocol": True,
            "no_work_package_touches_its_path": True,
            "no_release_claim_includes_it": True,
            "tracking_issue": "chainlink:#99",
        }))

        rc = self._run("approve-pair", str(interaction_target), str(debt_target), "--reviewer", "alice")
        self.assertEqual(rc, 1)
        self.assertFalse(interaction_target.exists())
        self.assertFalse(debt_target.exists())
        self.assertTrue(interaction_target.with_suffix(".json.draft").exists())
        self.assertTrue(debt_target.with_suffix(".json.draft").exists())

    def _stage_interaction_exemption_pair(self, interaction_id: str = "I-SCHED-TQ-007") -> tuple[Path, Path]:
        """A boundary-required interaction with NO covering boundary
        contract anywhere -- its only possible R2 coverage is the paired
        exemption. Deliberately does NOT call self._write_promoted_boundary()."""
        interaction_target = self.workspace / "crate_a" / "specs" / "_interactions" / f"{interaction_id}.json"
        exemption_target = self.workspace / "crate_a" / "specs" / "_exemptions" / f"{interaction_id}.json"
        interaction_target.with_suffix(".json.draft").write_text(json.dumps({
            "schema_version": "1.0",
            "interaction_id": interaction_id,
            "caller": {"concept": "Scheduler", "method": "dispatch"},
            "callee": {"concept": "TaskQueue", "method": "pop_ready"},
            "edge_class": ["stateful"],
            "eligibility": "boundary-required",
            "rationale": "dispatch relies on pop_ready's return discipline",
            "reliances": [
                {
                    "obligation_id": "TaskQueue.C003",
                    "required_assurance": {
                        "required_claims": ["postcondition-holds"],
                        "accepted_evidence_kinds": ["creusot-deductive-check"],
                        "minimum_scope": {"input_domain": "queue_len_le_8"},
                        "trust_policy": {"assumptions_allowed": []},
                    },
                }
            ],
            "protocol_class": "pairwise",
            "realization": REALIZATION,
        }))
        exemption_target.with_suffix(".json.draft").write_text(json.dumps({
            "schema_version": "1.0",
            "interaction_id": interaction_id,
            "rationale": "Prototype scaffolding boundary, tracked for removal (chainlink:#46)",
        }))
        return interaction_target, exemption_target

    def test_approve_single_interaction_is_refused_when_only_a_reviewed_exemption_would_cover_it(self):
        """External review's exact repro, order 1: R2 requires an
        already-promoted exemption, so a lone interaction approval fails
        closed even though the eventual plan is to cover it by
        exemption, not a boundary."""
        interaction_target, exemption_target = self._stage_interaction_exemption_pair()
        rc = self._run("approve", str(interaction_target), "--reviewer", "alice")
        self.assertEqual(rc, 1)
        self.assertFalse(interaction_target.exists())

    def test_approve_single_exemption_is_refused_without_an_already_promoted_interaction(self):
        """External review's exact repro, order 2: the exemption's own
        cross-reference only ever consults promoted interactions, never a
        draft, so a lone exemption approval fails closed as a dangling
        reference even though the interaction it names is staged right
        alongside it."""
        interaction_target, exemption_target = self._stage_interaction_exemption_pair()
        rc = self._run("approve", str(exemption_target), "--reviewer", "alice")
        self.assertEqual(rc, 1)
        self.assertFalse(exemption_target.exists())

    def test_approve_exemption_pair_bootstraps_interaction_and_exemption_atomically(self):
        """The fix: approve-exemption-pair breaks the cycle the two tests
        above reproduce -- neither artifact is promoted until both
        validate against a transaction view containing the other."""
        interaction_target, exemption_target = self._stage_interaction_exemption_pair()
        rc = self._run(
            "approve-exemption-pair", str(interaction_target), str(exemption_target), "--reviewer", "alice",
            "--reviewed-at", "2026-09-03",
        )
        self.assertEqual(rc, 0)
        self.assertTrue(interaction_target.exists())
        self.assertTrue(exemption_target.exists())
        self.assertFalse(interaction_target.with_suffix(".json.draft").exists())
        self.assertFalse(exemption_target.with_suffix(".json.draft").exists())
        self.assertEqual(json.loads(interaction_target.read_text())["review"]["reviewer"], "alice")
        self.assertEqual(json.loads(exemption_target.read_text())["review"]["reviewer"], "alice")

    def test_approve_exemption_pair_refuses_the_whole_pair_when_the_exemption_draft_is_invalid(self):
        interaction_target, exemption_target = self._stage_interaction_exemption_pair()
        exemption_draft = exemption_target.with_suffix(".json.draft")
        exemption_data = json.loads(exemption_draft.read_text())
        del exemption_data["rationale"]
        exemption_draft.write_text(json.dumps(exemption_data))

        rc = self._run(
            "approve-exemption-pair", str(interaction_target), str(exemption_target), "--reviewer", "alice"
        )
        self.assertEqual(rc, 1)
        self.assertFalse(interaction_target.exists())
        self.assertFalse(exemption_target.exists())
        self.assertTrue(interaction_target.with_suffix(".json.draft").exists())
        self.assertTrue(exemption_target.with_suffix(".json.draft").exists())

    def test_approve_exemption_pair_refuses_mismatched_body_ids_before_granting_coverage(self):
        """An exemption for an existing I-B must not be able to cover a
        new I-A merely because both are supplied to the pair command."""
        self._write_real_interaction("I-B", "pairwise")
        interaction_target, unused_exemption_target = self._stage_interaction_exemption_pair("I-A")
        unused_exemption_target.with_suffix(".json.draft").unlink()
        exemption_target = self.workspace / "crate_a" / "specs" / "_exemptions" / "I-B.json"
        exemption_target.with_suffix(".json.draft").write_text(json.dumps({
            "schema_version": "1.0",
            "interaction_id": "I-B",
            "rationale": "Prototype scaffolding boundary, tracked for removal (chainlink:#46)",
        }))

        rc = self._run(
            "approve-exemption-pair", str(interaction_target), str(exemption_target), "--reviewer", "alice"
        )
        self.assertEqual(rc, 1)
        self.assertFalse(interaction_target.exists())
        self.assertFalse(exemption_target.exists())
        self.assertTrue(interaction_target.with_suffix(".json.draft").exists())
        self.assertTrue(exemption_target.with_suffix(".json.draft").exists())

    def test_approve_valid_protocol_debt_succeeds(self):
        """#19: _select_validate_fn's dispatcher extended to recognize
        protocol-debt targets too, exercised end to end through approve.
        A real, already-promoted non-pairwise interaction exists for it
        to resolve against."""
        self._write_real_interaction("I-SCHED-TQ-003", "non-pairwise")
        target = self.workspace / "crate_a" / "specs" / "_protocol_debt" / "I-SCHED-TQ-003.json"
        target.with_suffix(".json.draft").write_text(json.dumps({
            "schema_version": "1.0",
            "interaction_id": "I-SCHED-TQ-003",
            "rationale": "Multi-step handshake protocol, not yet modeled",
            "no_promoted_obligation_depends_on_protocol": True,
            "no_work_package_touches_its_path": True,
            "no_release_claim_includes_it": True,
            "tracking_issue": "chainlink:#99",
        }))
        rc = self._run("approve", str(target), "--reviewer", "alice")
        self.assertEqual(rc, 0)
        self.assertTrue(target.exists())

    def test_approve_protocol_debt_for_nonexistent_interaction_is_refused(self):
        """External review, high severity: a debt record naming a
        nonexistent interaction previously approved with zero findings.
        No interaction file is written here at all."""
        target = self.workspace / "crate_a" / "specs" / "_protocol_debt" / "I-DOES-NOT-EXIST.json"
        target.with_suffix(".json.draft").write_text(json.dumps({
            "schema_version": "1.0",
            "interaction_id": "I-DOES-NOT-EXIST",
            "rationale": "Multi-step handshake protocol, not yet modeled",
            "no_promoted_obligation_depends_on_protocol": True,
            "no_work_package_touches_its_path": True,
            "no_release_claim_includes_it": True,
            "tracking_issue": "chainlink:#99",
        }))
        rc = self._run("approve", str(target), "--reviewer", "alice")
        self.assertEqual(rc, 1)
        self.assertFalse(target.exists())

    def test_approve_protocol_debt_for_schema_invalid_interaction_is_refused(self):
        """A JSON file with an interaction_id is not enough to satisfy the
        debt cross-reference; the referenced interaction must pass its full
        schema and approval-state checks."""
        interaction = self.workspace / "crate_a" / "specs" / "_interactions" / "I-X-001.json"
        interaction.write_text(json.dumps({"interaction_id": "I-X-001", "protocol_class": "non-pairwise"}))
        target = self.workspace / "crate_a" / "specs" / "_protocol_debt" / "I-X-001.json"
        target.with_suffix(".json.draft").write_text(json.dumps({
            "schema_version": "1.0",
            "interaction_id": "I-X-001",
            "rationale": "Multi-step handshake protocol, not yet modeled",
            "no_promoted_obligation_depends_on_protocol": True,
            "no_work_package_touches_its_path": True,
            "no_release_claim_includes_it": True,
            "tracking_issue": "chainlink:#99",
        }))
        rc = self._run("approve", str(target), "--reviewer", "alice")
        self.assertEqual(rc, 1)
        self.assertFalse(target.exists())

    def test_approve_protocol_debt_for_pairwise_interaction_is_refused(self):
        """External review, high severity: a debt record for what is
        actually a pairwise interaction previously approved with zero
        findings."""
        self._write_real_interaction("I-SCHED-TQ-004", "pairwise")
        target = self.workspace / "crate_a" / "specs" / "_protocol_debt" / "I-SCHED-TQ-004.json"
        target.with_suffix(".json.draft").write_text(json.dumps({
            "schema_version": "1.0",
            "interaction_id": "I-SCHED-TQ-004",
            "rationale": "Multi-step handshake protocol, not yet modeled",
            "no_promoted_obligation_depends_on_protocol": True,
            "no_work_package_touches_its_path": True,
            "no_release_claim_includes_it": True,
            "tracking_issue": "chainlink:#99",
        }))
        rc = self._run("approve", str(target), "--reviewer", "alice")
        self.assertEqual(rc, 1)
        self.assertFalse(target.exists())

    def test_approve_non_pairwise_interaction_with_no_debt_record_is_refused(self):
        """G15, the interaction side of the same cross-reference: a
        non-pairwise interaction with no valid protocol-debt record
        anywhere in the crate must be refused at approve time, not
        silently promoted."""
        target = self.workspace / "crate_a" / "specs" / "_interactions" / "I-SCHED-TQ-005.json"
        target.with_suffix(".json.draft").write_text(json.dumps({
            "schema_version": "1.0",
            "interaction_id": "I-SCHED-TQ-005",
            "caller": {"concept": "Scheduler", "method": "dispatch"},
            "callee": {"concept": "TaskQueue", "method": "pop_ready"},
            "edge_class": ["stateful"],
            "eligibility": "boundary-required",
            "rationale": "dispatch relies on pop_ready's return discipline",
            "reliances": [
                {
                    "obligation_id": "TaskQueue.C003",
                    "required_assurance": {
                        "required_claims": ["postcondition-holds"],
                        "accepted_evidence_kinds": ["creusot-deductive-check"],
                        "minimum_scope": {"input_domain": "queue_len_le_8"},
                        "trust_policy": {"assumptions_allowed": []},
                    },
                }
            ],
            "protocol_class": "non-pairwise",
            "realization": REALIZATION,
        }))
        rc = self._run("approve", str(target), "--reviewer", "alice")
        self.assertEqual(rc, 1)
        self.assertFalse(target.exists())

    def test_approve_protocol_debt_with_false_attestation_is_refused(self):
        target = self.workspace / "crate_a" / "specs" / "_protocol_debt" / "I-SCHED-TQ-003.json"
        target.with_suffix(".json.draft").write_text(json.dumps({
            "schema_version": "1.0",
            "interaction_id": "I-SCHED-TQ-003",
            "rationale": "Multi-step handshake protocol, not yet modeled",
            "no_promoted_obligation_depends_on_protocol": True,
            "no_work_package_touches_its_path": False,
            "no_release_claim_includes_it": True,
            "tracking_issue": "chainlink:#99",
        }))
        rc = self._run("approve", str(target), "--reviewer", "alice")
        self.assertEqual(rc, 1)
        self.assertFalse(target.exists())

    def _write_real_evidence(self, evidence_id: str) -> None:
        (self.workspace / "evidence" / f"{evidence_id}.json").write_text(json.dumps({
            "schema_version": "1.0",
            "id": evidence_id,
            "kind": "source-artifact",
            "claim": "some proposition",
            "origin": {
                "repository": "https://example.com/repo",
                "commit": "a1b2c3d",
                "symbol": "Some::symbol",
                "path": "src/lib.rs",
                "content_hash": "sha256:" + "0" * 64,
                "line_hint": "1-10",
            },
            "semantic_disposition": "required",
            "lifecycle": "accepted",
            "confidence": "high",
            "mode": "P",
        }))

    def test_approve_valid_conflict_resolution_succeeds(self):
        """#20: conflict-resolution records are workspace-level, not
        crate-scoped, deliberately NOT under crate_a/ -- proves the
        dispatcher recognizes the target without any crate membership at
        all (external review lesson from #19's own G15: don't assume a
        single-crate_dir='.' test fixture generalizes)."""
        self._write_real_evidence("E-0143")
        self._write_real_evidence("E-0201")
        target = self.workspace / "specs" / "_conflicts" / "EC-004.json"
        target.with_suffix(".json.draft").write_text(json.dumps({
            "schema_version": "1.0",
            "conflict_id": "EC-004",
            "evidence": ["E-0143", "E-0201"],
            "status": "resolved",
            "resolution": {
                "selected_authority": "E-0201",
                "disposition_of_other": "incidental",
                "rationale": "compatibility policy: do not preserve the legacy defect",
            },
        }))
        rc = self._run("approve", str(target), "--reviewer", "alice")
        self.assertEqual(rc, 0)
        self.assertTrue(target.exists())

    def test_approve_unresolved_conflict_is_refused(self):
        """G11: 'only unresolved conflicts block' -- exercised end to end
        through approve, not just the standalone validator."""
        self._write_real_evidence("E-0143")
        self._write_real_evidence("E-0201")
        target = self.workspace / "specs" / "_conflicts" / "EC-004.json"
        target.with_suffix(".json.draft").write_text(json.dumps({
            "schema_version": "1.0",
            "conflict_id": "EC-004",
            "evidence": ["E-0143", "E-0201"],
            "status": "unresolved",
        }))
        rc = self._run("approve", str(target), "--reviewer", "alice")
        self.assertEqual(rc, 1)
        self.assertFalse(target.exists())

    def test_approve_conflict_resolution_with_dangling_evidence_is_refused(self):
        target = self.workspace / "specs" / "_conflicts" / "EC-004.json"
        target.with_suffix(".json.draft").write_text(json.dumps({
            "schema_version": "1.0",
            "conflict_id": "EC-004",
            "evidence": ["E-0143", "E-0201"],
            "status": "resolved",
            "resolution": {
                "selected_authority": "E-0201",
                "disposition_of_other": "incidental",
                "rationale": "compatibility policy: do not preserve the legacy defect",
            },
        }))
        rc = self._run("approve", str(target), "--reviewer", "alice")
        self.assertEqual(rc, 1)
        self.assertFalse(target.exists())

    def test_approve_refuses_non_json_interaction_target(self):
        """Fifth review pass: a schema-valid interaction approved as
        *.yaml matched the dispatcher by directory alone and was written
        straight through to a non-.json path. Reproduced directly with
        real JSON content saved under a .yaml-suffixed target."""
        target = self.workspace / "crate_a" / "specs" / "_interactions" / "I-SCHED-TQ-001.yaml"
        target.with_suffix(".yaml.draft").write_text(json.dumps({
            "schema_version": "1.0",
            "interaction_id": "I-SCHED-TQ-001",
            "caller": {"concept": "Scheduler", "method": "dispatch"},
            "callee": {"concept": "TaskQueue", "method": "pop_ready"},
            "edge_class": ["stateful"],
            "eligibility": "boundary-required",
            "rationale": "dispatch relies on pop_ready's return discipline",
        }))
        rc = self._run("approve", str(target), "--reviewer", "alice")
        self.assertEqual(rc, 1)
        self.assertFalse(target.exists(), "a non-.json target was approved and written through")


class MissingStagedDraftTest(unittest.TestCase):
    """chainlink #102 (the date-creusot pilot's `date-ligature-101`,
    mirrored from full-ligature-port chainlink #106): every promotion verb
    reads `<target>.draft`, and `approve`, `approve-pair` and
    `approve-exemption-pair` all read it without checking that it was
    there. Each miss came out as a ~15-frame `FileNotFoundError` traceback
    at exit 1 -- nothing on stdout, and a message naming a file the caller
    was never told about, so a typo'd target, a re-run of an approval whose
    draft the first approval consumed, and a record hand-written straight to
    its target path all read as a corrupt installation.

    The refusal is `promote_evidence`'s (chainlink #79) and #83's, one
    wording for the whole class: the pilot's own control was
    `promote-evidence evidence/E-99.json`, which already answered this exact
    condition with `error: no staged draft at <path>.draft -- run ... first`.
    The preflight itself lives in
    `review_checkpoint.require_staged_drafts()`, the one function all three
    promotion paths open with, so these tests pin the verbs to the exact
    line rather than to a substring -- a second wording for one mistake is
    the drift the shared guard exists to prevent."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.tmp.name)
        for relative in ("_boundaries", "_interactions", "_exemptions", "_protocol_debt"):
            (self.workspace / "crate_a" / "specs" / relative).mkdir(parents=True)
        self.descriptor_path = self.workspace / "project-descriptor.json"
        self.descriptor_path.write_text(json.dumps(VALID_DESCRIPTOR))

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = pipeline.main(
                [
                    "--workspace", str(self.workspace),
                    "--descriptor", str(self.descriptor_path),
                    *args,
                ]
            )
        return rc, out.getvalue(), err.getvalue()

    @property
    def _review_log(self) -> Path:
        return self.workspace / "ci" / "results" / "review_log.jsonl"

    def _write_promoted_boundary(self) -> Path:
        """A real promoted (not .draft) boundary contract -- the
        already-promoted case: approving it again is the ordinary
        idempotency question, and its draft was consumed by the promotion
        that created it."""
        target = (
            self.workspace / "crate_a" / "specs" / "_boundaries"
            / "scheduler_dispatch__to__task_queue_pop_ready.json"
        )
        target.write_text(json.dumps({
            "schema_version": "1.0",
            "boundary_id": "scheduler_dispatch__to__task_queue_pop_ready",
            "caller": {"concept": "Scheduler", "method": "dispatch"},
            "callee": {"concept": "TaskQueue", "method": "pop_ready"},
            "callee_guarantees": ["TaskQueue.C003"],
            "review": {"reviewer": "alice", "reviewed_at": "2026-08-30"},
        }))
        return target

    # A protocol-debt record and an exemption record are both named after the
    # interaction they exist for (the pairing convention the pair verbs exist
    # to bootstrap), so all three targets share one interaction id here.
    _PROBE_INTERACTION_ID = "I-PROBE-001"

    def _interaction_target(self) -> Path:
        return (
            self.workspace / "crate_a" / "specs" / "_interactions"
            / f"{self._PROBE_INTERACTION_ID}.json"
        )

    def _debt_target(self) -> Path:
        return (
            self.workspace / "crate_a" / "specs" / "_protocol_debt"
            / f"{self._PROBE_INTERACTION_ID}.json"
        )

    def _exemption_target(self) -> Path:
        return (
            self.workspace / "crate_a" / "specs" / "_exemptions"
            / f"{self._PROBE_INTERACTION_ID}.json"
        )

    def _single_expected_line(self, target: Path) -> str:
        draft = review_checkpoint.draft_path_for(target)
        return (
            f"error: nothing was promoted: no staged draft at {draft} -- this command "
            "promotes an already-staged draft and never writes content itself: stage one "
            f"with `ligature draft <stage> <template> {target}` (`ligature draft --help` "
            f"lists every template), or copy the target itself to {draft}"
        )

    def _paired_expected_line(self, *missing: Path) -> str:
        """The pair verbs' line, naming exactly the drafts that are absent
        (the command promotes two either way, which the sentence says)."""
        drafts = [review_checkpoint.draft_path_for(target) for target in missing]
        return (
            f"error: nothing was promoted: no staged draft at {', '.join(str(d) for d in drafts)}"
            " -- this command promotes all 2 drafts as one transaction and never "
            "writes content itself: stage the missing one with `ligature draft "
            "<stage> <template> <target>` (`ligature draft --help` lists every template)"
        )

    def test_approving_an_already_promoted_artifact_is_one_line_not_a_traceback(self):
        """The pilot's first row: re-running an `approve` whose draft the
        first promotion consumed."""
        target = self._write_promoted_boundary()
        rc, out, err = self._run(
            "approve", str(target), "--reviewer", "alice", "--reviewed-at", "2026-10-01"
        )
        self.assertEqual(rc, 1)
        self.assertEqual(out, "")
        (line,) = err.strip().splitlines()
        self.assertEqual(line, self._single_expected_line(target))
        self.assertNotIn("Traceback", err)

    def test_approving_a_typo_target_is_one_line_not_a_traceback(self):
        """The pilot's second row: a boundary path that does not exist at
        all. The `.draft` sibling of a file that was never written is the
        thing the traceback used to name."""
        target = (
            self.workspace / "crate_a" / "specs" / "_boundaries" / "does-not-exist.json"
        )
        rc, out, err = self._run(
            "approve", str(target), "--reviewer", "alice", "--reviewed-at", "2026-10-01"
        )
        self.assertEqual(rc, 1)
        self.assertEqual(out, "")
        (line,) = err.strip().splitlines()
        self.assertEqual(line, self._single_expected_line(target))
        self.assertFalse(target.exists())

    def test_a_record_hand_written_to_its_target_path_says_so_in_its_own_terms(self):
        """The remediation gate g14 prints (chainlink #94/#97) sends an
        operator to `approve` after a record was written straight to its
        target path, which is where there is no draft to promote. That is
        the same missing draft, so it gets the same line -- and the line's
        own remedy (copy the target to `<target>.draft`) is the way out of
        exactly that state."""
        target = self._write_promoted_boundary()
        rc, _, err = self._run("approve", str(target), "--reviewer", "alice")
        self.assertEqual(rc, 1)
        self.assertIn(f"or copy the target itself to {review_checkpoint.draft_path_for(target)}", err)

    def test_approve_pair_refuses_and_names_every_missing_draft(self):
        """The pilot's fourth row: two nonexistent targets. The pair verbs
        promote all-or-none, so the refusal has to name BOTH absent drafts
        -- stopping at the first would send the operator off to stage one
        artifact, run it again, and be told about the other."""
        interaction, debt = self._interaction_target(), self._debt_target()
        rc, out, err = self._run(
            "approve-pair", str(interaction), str(debt), "--reviewer", "alice",
        )
        self.assertEqual(rc, 1)
        self.assertEqual(out, "")
        (line,) = err.strip().splitlines()
        self.assertEqual(line, self._paired_expected_line(interaction, debt))
        self.assertFalse(interaction.exists())
        self.assertFalse(debt.exists())
        self.assertFalse(self._review_log.exists())

    def test_approve_exemption_pair_refuses_and_names_every_missing_draft(self):
        """The R2 bootstrap path is the last verb that should be opaque, so
        it is pinned identically -- same wording, both drafts named."""
        interaction, exemption = self._interaction_target(), self._exemption_target()
        rc, out, err = self._run(
            "approve-exemption-pair", str(interaction), str(exemption), "--reviewer", "alice",
        )
        self.assertEqual(rc, 1)
        self.assertEqual(out, "")
        (line,) = err.strip().splitlines()
        self.assertEqual(line, self._paired_expected_line(interaction, exemption))
        self.assertFalse(interaction.exists())
        self.assertFalse(exemption.exists())

    def test_a_pair_with_one_staged_draft_promotes_neither_and_keeps_the_staged_one(self):
        """The all-or-none half. One draft present is not a half-promotion
        waiting to happen: the missing one names itself, the staged one is
        left exactly where it was for a retry, and neither target is
        written."""
        interaction, debt = self._interaction_target(), self._debt_target()
        staged = interaction.with_suffix(".json.draft")
        staged.write_text("{}\n")
        rc, _, err = self._run(
            "approve-pair", str(interaction), str(debt), "--reviewer", "alice",
        )
        self.assertEqual(rc, 1)
        self.assertEqual(staged.read_text(), "{}\n")
        self.assertFalse(interaction.exists())
        self.assertFalse(debt.exists())
        self.assertFalse(self._review_log.exists())
        # Only the absent draft is named: the present one is not the problem.
        (line,) = err.strip().splitlines()
        self.assertEqual(line, self._paired_expected_line(debt))

    def test_no_promotion_verb_answers_a_missing_draft_with_a_traceback(self):
        """The whole class at once, including the sibling verb the pilot
        used as its control: `promote-evidence` already refused this exact
        condition in the same release, so all four must share the opening.
        `FileNotFoundError` here is the regression -- it is what the pilot
        saw and what the shared preflight removes."""
        cases = (
            ("approve", (self._write_promoted_boundary(),)),
            ("approve-pair", (self._interaction_target(), self._debt_target())),
            (
                "approve-exemption-pair",
                (self._interaction_target(), self._exemption_target()),
            ),
        )
        for verb, targets in cases:
            with self.subTest(command=verb):
                rc, out, err = self._run(verb, *(str(t) for t in targets), "--reviewer", "alice")
                self.assertEqual(rc, 1)
                self.assertEqual(out, "")
                self.assertIn("error: nothing was promoted: no staged draft at ", err)
                self.assertNotIn("Traceback", err)
                self.assertNotIn("FileNotFoundError", err)

        evidence_dir = self.workspace / "evidence"
        evidence_dir.mkdir()
        evidence = evidence_dir / "E-99.json"
        rc, _, err = self._run("promote-evidence", str(evidence))
        self.assertEqual(rc, 1)
        self.assertIn("no staged draft at", err)
        self.assertNotIn("Traceback", err)

    def test_a_refused_promotion_appends_no_audit_entry(self):
        """The audit trail records review EVENTS. A promotion that never
        happened must not leave one behind, or #82's provenance check would
        later read a review block as provenanced when nothing reviewed it."""
        target = self._write_promoted_boundary()
        self._run("approve", str(target), "--reviewer", "alice")
        self.assertFalse(self._review_log.exists())

    def test_the_remedy_the_message_names_actually_works(self):
        """The control that keeps the diagnostic honest: the advice is not
        decoration. Stage the draft the message asks for and the same
        command promotes it at exit 0."""
        target = self._write_promoted_boundary()
        rc, _, _ = self._run("approve", str(target), "--reviewer", "alice")
        self.assertEqual(rc, 1)

        staged = review_checkpoint.draft_path_for(target)
        staged.write_text(json.dumps({
            "schema_version": "1.0",
            "boundary_id": "scheduler_dispatch__to__task_queue_pop_ready",
            "caller": {"concept": "Scheduler", "method": "dispatch"},
            "callee": {"concept": "TaskQueue", "method": "pop_ready"},
            "callee_guarantees": ["TaskQueue.C004"],
        }))
        rc, out, err = self._run("approve", str(target), "--reviewer", "alice")
        self.assertEqual(rc, 0, err)
        self.assertIn("approved:", out)
        self.assertEqual(json.loads(target.read_text())["callee_guarantees"], ["TaskQueue.C004"])
        self.assertFalse(staged.exists())


class CmdApproveClosureIntegrationTest(unittest.TestCase):
    """Chainlink #98: closure profiles and degradation records, wired
    into `pipeline.py draft`/`approve` for the first time. Before this,
    hand-writing specs/_closure/<cluster>.degradation.json directly was
    the ONLY way either artifact type could exist -- #94's own pilot
    finding was exactly a hand-written, unreviewed degradation record
    (`review: {reviewer: "nobody-reviewed-this", ...}`) releasing a
    cluster, because nothing sanctioned could ever have produced a
    provenanced one. These tests exercise the real `approve` CLI path,
    workspace-level like conflict-resolution (deliberately not under any
    crate), and close the loop with #96/#97: a record approved here must
    leave behind a matching entry in ci/results/review_log.jsonl, the
    exact audit trail review_checkpoint.review_provenance_gaps() (and so
    gate-g14's own provenance check) requires before it may release
    anything."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.tmp.name)
        (self.workspace / "specs" / "_closure").mkdir(parents=True)
        self.descriptor_path = self.workspace / "project-descriptor.json"
        descriptor = dict(VALID_DESCRIPTOR)
        descriptor["write_set"] = {
            "allowed_roots": [],
            "protected_roots": ["specs/_closure/**"],
        }
        self.descriptor_path.write_text(json.dumps(descriptor))

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, *args):
        return pipeline.main(
            ["--workspace", str(self.workspace), "--descriptor", str(self.descriptor_path), *args]
        )

    def _profile_data(self) -> dict:
        return {
            "schema_version": "1.0",
            "cluster": "scheduler-core",
            "closure_kind": "deductive",
            "work_packages": ["WP-SCHED-001"],
            "conditions": {
                "single_verifier_system": True,
                "owning_verifier": "creusot",
                "protocol_class_all_pairwise": True,
                "unresolved_indirect_calls_at_or_above_medium": 0,
                "generic_callees_type_universal_or_creusot_owned": True,
                "transitive_assumptions_within_policy": True,
                "scc_wellfoundedness_discharged": "not-applicable",
            },
        }

    def _degradation_data(self) -> dict:
        return {
            "schema_version": "1.0",
            "cluster": "scheduler-core",
            "failed_conditions": ["single_verifier_system"],
            "affected_edges": ["scheduler_dispatch__to__task_queue_pop_ready"],
            "ceiling": "harness-tested",
            "capability_gap": "CG1",
            "tracking_issue": "chainlink:713",
        }

    def test_approve_valid_closure_profile_succeeds(self):
        """Workspace-level like conflict-resolution: no crate declared
        at all, proving the dispatcher recognizes specs/_closure/ purely
        by location (the same #20 lesson _require_target_in_workspace's
        own docstring already states for conflict-resolution/evidence)."""
        target = self.workspace / "specs" / "_closure" / "scheduler-core.json"
        target.with_suffix(".json.draft").write_text(json.dumps(self._profile_data()))
        rc = self._run("approve", str(target), "--reviewer", "alice")
        self.assertEqual(rc, 0)
        self.assertTrue(target.exists())
        written = json.loads(target.read_text())
        self.assertEqual(written["review"]["reviewer"], "alice")

    def test_approve_refuses_a_closure_profile_on_an_unprotected_path(self):
        """chainlink #131: approval is the human promotion checkpoint, so it
        may not promote a closure artifact the descriptor has not declared
        protected. Staged bytes stay staged and no target appears."""
        descriptor = json.loads(self.descriptor_path.read_text())
        descriptor["write_set"] = {
            "allowed_roots": ["specs/_closure/**"],
            "protected_roots": [],
        }
        self.descriptor_path.write_text(json.dumps(descriptor))
        target = self.workspace / "specs" / "_closure" / "scheduler-core.json"
        draft = target.with_suffix(".json.draft")
        draft.write_text(json.dumps(self._profile_data()))
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = self._run("approve", str(target), "--reviewer", "alice")
        self.assertEqual(rc, 1)
        refusal = err.getvalue()
        self.assertIn("write_set.protected_roots", refusal)
        self.assertIn('"specs/_closure/**"', refusal)
        self.assertIn("must not be promoted or hand-written", refusal)
        self.assertFalse(target.exists())
        self.assertTrue(draft.exists())

    def test_approve_valid_degradation_record_succeeds_with_no_profile_on_disk(self):
        """Approve-time validation for a degradation record is G1a/G1b
        only -- it deliberately does NOT re-check G17 against a sibling
        profile (that is validate-closure's and gate-g14's job, run over
        the whole cluster), so a record may be approved on its own, the
        same way a closure profile may be. A record with no profile
        beside it is simply unusable until one is approved too --
        surfaced by validate-closure, not hidden by refusing the
        approval outright and deadlocking "you need the profile to
        approve the record, and the record to approve the profile" for
        a cluster whose very first profile declares a failing
        condition."""
        target = self.workspace / "specs" / "_closure" / "scheduler-core.degradation.json"
        target.with_suffix(".json.draft").write_text(json.dumps(self._degradation_data()))
        rc = self._run("approve", str(target), "--reviewer", "alice")
        self.assertEqual(rc, 0)
        self.assertTrue(target.exists())

    def test_approve_closes_the_review_provenance_loop(self):
        """The actual #94/#96/#97 regression check: a record approved
        through the sanctioned path must be provenanced -- its `review`
        block must match a real entry review_checkpoint.approve() wrote
        to ci/results/review_log.jsonl, which is exactly what gate-g14's
        check_degradation_provenance() (chainlink #97) requires before a
        degradation record may release anything. A hand-written record
        with the same review block but no log entry remains unprovenanced
        (DegradationProvenanceTest in tests/test_gate_g14.py already
        covers that half; this test covers the half #98 adds: the
        sanctioned path actually produces an entry that matches)."""
        sys.path.insert(0, str(ROOT / "scripts"))
        import review_checkpoint

        target = self.workspace / "specs" / "_closure" / "scheduler-core.degradation.json"
        target.with_suffix(".json.draft").write_text(json.dumps(self._degradation_data()))
        rc = self._run("approve", str(target), "--reviewer", "alice")
        self.assertEqual(rc, 0)

        record = json.loads(target.read_text())
        review_log = self.workspace / "ci" / "results" / "review_log.jsonl"
        self.assertTrue(review_log.exists())
        relative = target.relative_to(self.workspace)
        gaps = review_checkpoint.review_provenance_gaps(
            self.workspace, {str(relative): record["review"]}, review_log
        )
        self.assertEqual(gaps, [])

    def test_approve_refuses_a_schema_invalid_degradation_record(self):
        data = self._degradation_data()
        data["failed_conditions"] = "single_verifier_system"  # must be an array
        target = self.workspace / "specs" / "_closure" / "scheduler-core.degradation.json"
        target.with_suffix(".json.draft").write_text(json.dumps(data))
        rc = self._run("approve", str(target), "--reviewer", "alice")
        self.assertEqual(rc, 1)
        self.assertFalse(target.exists())

    def test_approve_refuses_a_profile_declaring_deductive_over_kani(self):
        """G17's self-contained clause (check_kind_against_owning_
        verifier) still runs at approve time -- it needs no sibling
        artifact, unlike cross-artifact profile/record consistency."""
        data = self._profile_data()
        data["closure_kind"] = "deductive"
        data["conditions"]["owning_verifier"] = "kani"
        target = self.workspace / "specs" / "_closure" / "scheduler-core.json"
        target.with_suffix(".json.draft").write_text(json.dumps(data))
        rc = self._run("approve", str(target), "--reviewer", "alice")
        self.assertEqual(rc, 1)
        self.assertFalse(target.exists())

    def test_approve_refuses_non_json_closure_target(self):
        target = self.workspace / "specs" / "_closure" / "scheduler-core.yaml"
        target.with_suffix(".yaml.draft").write_text(json.dumps(self._profile_data()))
        rc = self._run("approve", str(target), "--reviewer", "alice")
        self.assertEqual(rc, 1)
        self.assertFalse(target.exists())

    def test_a_staged_degradation_draft_is_inert_to_validate_closure(self):
        """Chainlink #98's other half, mirroring #90's own interaction
        regression: a staged `<target>.json.draft` must not be scanned by
        validate-closure (and so not by gate-g14) as though it were the
        real artifact -- it has no `review` yet by construction, so
        without the exclusion this would come back as a G1a/G1b error on
        work staged exactly as the tool prescribes."""
        target = self.workspace / "specs" / "_closure" / "scheduler-core.degradation.json"
        target.with_suffix(".json.draft").write_text(json.dumps(self._degradation_data()))
        rc = self._run("validate-closure")
        self.assertEqual(rc, 0, "a workspace with only a staged draft declares no closure artifacts")


class ClosureArtifactAllowedOverlapTest(unittest.TestCase):
    """chainlink #131 review: `allowed_roots` wins over `protected_roots`
    everywhere the write set is enforced. A descriptor that names the
    canonical closure path under both roots therefore does not protect it:
    `write-set-check` treats the file as ordinary writable space and
    `authorize-write` refuses an exact-path grant. `draft`/`approve` must
    follow the same precedence instead of accepting the target merely
    because a protected pattern also matches it.

    The descriptor loader rejects an overlapping allowed/protected pair
    before these commands normally run, so the command tests patch the
    loader to isolate the guard: if that earlier check ever moves or is
    bypassed, the guard itself must remain correct.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.tmp.name)
        (self.workspace / "specs" / "_closure").mkdir(parents=True)
        self.descriptor_path = self.workspace / "project-descriptor.json"
        self.descriptor = dict(VALID_DESCRIPTOR)
        self.descriptor["write_set"] = {
            "allowed_roots": ["specs/_closure/**"],
            "protected_roots": ["specs/_closure/**"],
        }

    def tearDown(self):
        self.tmp.cleanup()

    def _run_with_guard_bypass(self, *args):
        error = io.StringIO()
        with mock.patch.object(
            pipeline, "load_project_descriptor", return_value=self.descriptor
        ), redirect_stderr(error):
            code = pipeline.main(
                [
                    "--workspace", str(self.workspace),
                    "--descriptor", str(self.descriptor_path),
                    *args,
                ]
            )
        return code, error.getvalue()

    def test_guard_refuses_allowed_coverage_even_when_protected_also_covers(self):
        target = self.workspace / "specs" / "_closure" / "scheduler-core.json"
        with self.assertRaises(pipeline.PipelineError) as raised:
            pipeline._require_closure_artifact_protected(
                target, self.workspace, self.descriptor
            )
        message = str(raised.exception)
        self.assertIn("allowed_roots wins", message)
        self.assertIn("'specs/_closure/**'", message)
        self.assertIn("No grant can cover this path", message)

    def test_draft_refuses_an_allowed_protected_overlap(self):
        target = self.workspace / "specs" / "_closure" / "scheduler-core.json"
        code, error = self._run_with_guard_bypass(
            "draft", "3", "closure-profile-drafting", str(target),
            "--var", "cluster=scheduler-core",
            "--var", 'work_packages=["WP-SCHED-001"]',
        )
        self.assertEqual(code, 1)
        self.assertIn("allowed_roots wins", error)
        self.assertFalse(pipeline.draft_path_for(target).exists())

    def test_approve_refuses_an_allowed_protected_overlap(self):
        target = self.workspace / "specs" / "_closure" / "scheduler-core.json"
        draft = target.with_suffix(".json.draft")
        draft.write_text(json.dumps({"schema_version": "1.0", "cluster": "scheduler-core"}))
        code, error = self._run_with_guard_bypass(
            "approve", str(target), "--reviewer", "alice"
        )
        self.assertEqual(code, 1)
        self.assertIn("allowed_roots wins", error)
        self.assertFalse(target.exists())
        self.assertTrue(draft.exists())


class TargetContainmentTest(unittest.TestCase):
    """Review finding (round 2, medium severity): draft/approve accepted
    args.target verbatim, with no check it belonged to the workspace or
    any declared crate at all."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.tmp.name)
        (self.workspace / "crate_a").mkdir()
        self.descriptor = {
            "crates": [
                {"crate_dir": "crate_a", "contracts_crate": "contracts", "specs_search_root": "crate_a/specs"}
            ]
        }

    def tearDown(self):
        self.tmp.cleanup()

    def test_target_inside_declared_crate_is_accepted(self):
        target = self.workspace / "crate_a" / "specs" / "_boundaries" / "a__to__b.json"
        pipeline._require_target_in_workspace(target, self.workspace, self.descriptor)  # no raise

    def test_target_outside_any_declared_crate_is_refused(self):
        target = self.workspace / "crate_b" / "specs" / "_boundaries" / "a__to__b.json"
        with self.assertRaises(pipeline.PipelineError) as ctx:
            pipeline._require_target_in_workspace(target, self.workspace, self.descriptor)
        self.assertIn("does not belong to any crate", str(ctx.exception))

    def test_target_outside_the_workspace_entirely_is_refused(self):
        outside = self.workspace.parent / "definitely_not_the_workspace" / "x.json"
        with self.assertRaises(pipeline.PipelineError) as ctx:
            pipeline._require_target_in_workspace(outside, self.workspace, self.descriptor)
        self.assertIn("outside the workspace", str(ctx.exception))

    def test_path_traversal_out_of_workspace_is_refused(self):
        traversal = self.workspace / "crate_a" / ".." / ".." / "etc" / "passwd"
        with self.assertRaises(pipeline.PipelineError):
            pipeline._require_target_in_workspace(traversal, self.workspace, self.descriptor)

    def test_workspace_level_conflict_resolution_target_is_accepted(self):
        """Not under crate_a/ at all -- proves the workspace-level
        recognition, not just crate membership."""
        target = self.workspace / "specs" / "_conflicts" / "EC-004.json"
        pipeline._require_target_in_workspace(target, self.workspace, self.descriptor)  # no raise

    def test_workspace_level_evidence_target_is_accepted(self):
        """External review, medium severity: evidence/ was missing from
        this same workspace-level recognition -- draft refused the
        canonical evidence/E-0001.json target with a real (non-'.')
        crate_dir. Reproduced directly before fixing."""
        target = self.workspace / "evidence" / "E-0001.json"
        pipeline._require_target_in_workspace(target, self.workspace, self.descriptor)  # no raise


CALLSITE_FIXTURE = ROOT / "tests" / "fixtures" / "callsites" / "crate_scheduler" / "src" / "lib.rs"


class Stage8aCStaticIntegrationTest(unittest.TestCase):
    """extract-c-static -> validate-callsites -> gate-r1-g16, end to end
    through pipeline.main() (chainlink #24). Exercised through the CLI
    from the start: the validate-work-package review chain found that an
    untested entrypoint is exactly how a wiring gap ships invisibly no
    matter how well tested the library functions underneath are."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmp.name)
        crate_src = self.workspace / "crates" / "scheduler" / "src"
        crate_src.mkdir(parents=True)
        (crate_src / "lib.rs").write_text(CALLSITE_FIXTURE.read_text())
        self.interactions = self.workspace / "crates" / "scheduler" / "specs" / "_interactions"
        self.interactions.mkdir(parents=True)

        descriptor = json.loads(
            (ROOT / "schemas" / "examples" / "project-descriptor.greenfield.example.json").read_text()
        )
        descriptor["crates"] = [
            {"crate_dir": "crates/scheduler", "contracts_crate": "contracts", "specs_search_root": "crates"}
        ]
        self.descriptor_path = self.workspace / "project-descriptor.json"
        self.descriptor_path.write_text(json.dumps(descriptor))

    def tearDown(self):
        self._tmp.cleanup()

    def _run(self, *args) -> int:
        return pipeline.main(
            ["--workspace", str(self.workspace), "--descriptor", str(self.descriptor_path), *args]
        )

    def _report(self) -> dict:
        path = self.workspace / "ci" / "results" / "c_static" / "crates_scheduler.json"
        return json.loads(path.read_text())

    def test_extract_writes_a_report_outside_the_protected_spec_tree(self):
        self.assertEqual(self._run("extract-c-static", "--target", "x86_64-unknown-linux-gnu"), 0)
        report = self._report()
        self.assertEqual(report["crate_dir"], "crates/scheduler")
        self.assertEqual(report["config_scope"]["target"], "x86_64-unknown-linux-gnu")
        self.assertEqual(report["coverage_scope"]["completeness_claim"], "discovered-lower-bound")
        self.assertFalse((self.workspace / "crates" / "scheduler" / "specs" / "_c_static").exists())

    def test_target_is_required_never_defaulted(self):
        with self.assertRaises(SystemExit):
            self._run("extract-c-static")

    def test_extracted_report_passes_validate_callsites(self):
        self._run("extract-c-static", "--target", "x86_64-unknown-linux-gnu")
        self.assertEqual(pipeline.main(["--workspace", str(self.workspace), "validate-callsites"]), 0)

    def test_re_extraction_carries_a_human_risk_tier(self):
        self._run("extract-c-static", "--target", "x86_64-unknown-linux-gnu")
        path = self.workspace / "ci" / "results" / "c_static" / "crates_scheduler.json"
        report = json.loads(path.read_text())
        target = next(c for c in report["callsites"] if c["call_class"] != "definite-direct-call")
        target["risk_tier"] = "low"
        target["risk_tier_source"] = "human"
        target["risk_review"] = {"reviewer": "alice", "reviewed_at": "2026-09-04"}
        path.write_text(json.dumps(report))

        self._run("extract-c-static", "--target", "x86_64-unknown-linux-gnu")
        carried = {c["callsite_id"]: c for c in self._report()["callsites"]}[target["callsite_id"]]
        self.assertEqual(carried["risk_tier"], "low")
        self.assertEqual(carried["risk_tier_source"], "human")

    def test_gate_blocks_on_undeclared_realized_calls(self):
        self._run("extract-c-static", "--target", "x86_64-unknown-linux-gnu")
        self.assertEqual(self._run("gate-r1-g16"), 1)

    def test_gate_without_reports_is_an_error_not_a_pass(self):
        self.assertEqual(self._run("gate-r1-g16"), 1)  # PipelineError -> 1, with an explicit message

    def test_gate_returns_a_decision_code_once_drift_is_declared(self):
        # Declaring every definite cross-concept call removes the R1
        # blockers; the two unresolved sites remain, at the extractor's
        # medium default -- a human decision, never a silent pass.
        for record in [
            _stage8a_interaction("scheduler_dispatch__to__task_queue_pop_ready",
                                 ("Scheduler", "dispatch"), ("TaskQueue", "pop_ready")),
            _stage8a_interaction("scheduler_clone__to__task_queue_new",
                                 ("Scheduler", "clone"), ("TaskQueue", "new")),
        ]:
            (self.interactions / f"{record['interaction_id']}.json").write_text(json.dumps(record))

        self._run("extract-c-static", "--target", "x86_64-unknown-linux-gnu")
        self.assertEqual(self._run("gate-r1-g16"), 3)

    def test_gate_r1_g16_json_works_on_flat_and_nested_routes(self):
        from schema_utils import make_validator

        self._run("extract-c-static", "--target", "x86_64-unknown-linux-gnu")
        schema = json.loads((ROOT / "docs" / "r1-g16-report-schema.json").read_text())
        for args in (("gate-r1-g16", "--json"), ("gate", "r1-g16", "--json")):
            with self.subTest(args=args):
                buffer = io.StringIO()
                with redirect_stdout(buffer):
                    code = self._run(*args)
                payload = json.loads(buffer.getvalue())
                errors = list(make_validator(schema).iter_errors(payload))
                self.assertEqual(errors, [], [error.message for error in errors])
                self.assertEqual(payload["format"], "ligature.r1-g16-report.v1")
                self.assertEqual(payload["exit_code"], code)
                counts = payload["summary"]["counts"]
                self.assertEqual(
                    counts["discovered"],
                    counts["checked"] + counts["unresolved"] + counts["undeclared_warnings"] + counts["undeclared_blocking"],
                )
                self.assertEqual(len(payload["reports"]), 1)
                self.assertEqual(payload["summary"]["discovery_completeness"], "syntactic-lower-bound")

    def test_complete_reconciliation_policy_is_explicit_and_default_remains_risk_tiered(self):
        for record in [
            _stage8a_interaction("scheduler_dispatch__to__task_queue_pop_ready",
                                 ("Scheduler", "dispatch"), ("TaskQueue", "pop_ready")),
            _stage8a_interaction("scheduler_clone__to__task_queue_new",
                                 ("Scheduler", "clone"), ("TaskQueue", "new")),
        ]:
            (self.interactions / f"{record['interaction_id']}.json").write_text(json.dumps(record))
        self._run("extract-c-static", "--target", "x86_64-unknown-linux-gnu")
        self.assertEqual(self._run("gate-r1-g16"), 3)

        descriptor = json.loads(self.descriptor_path.read_text())
        descriptor["interaction_policy"] = {"require_complete_reconciliation": True}
        self.descriptor_path.write_text(json.dumps(descriptor))
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = self._run("gate-r1-g16")
        self.assertEqual(code, 1, buffer.getvalue())
        self.assertIn("policy `interaction_policy.require_complete_reconciliation`", buffer.getvalue())

    def test_doctor_lists_the_new_stage_8a_commands(self):
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            pipeline.main(["--workspace", str(self.workspace), "doctor"])
        printed = buffer.getvalue()
        for command in ("extract-c-static", "validate-callsites", "gate-r1-g16"):
            self.assertIn(command, printed)


class WitnessIntegrationTest(unittest.TestCase):
    """validate-witness through pipeline.main() (chainlink #27), over the
    workspace tests/test_validate_witness.py builds."""

    def setUp(self):
        sys.path.insert(0, str(ROOT / "tests"))
        from test_validate_witness import WorkspaceTest  # noqa: E402

        self._case = WorkspaceTest("run")
        self._case.setUp()
        self.workspace = self._case.workspace
        descriptor = json.loads(
            (ROOT / "schemas" / "examples" / "project-descriptor.greenfield.example.json").read_text()
        )
        descriptor["crates"] = [
            {"crate_dir": "crates/scheduler", "contracts_crate": "contracts", "specs_search_root": "crates"}
        ]
        self.descriptor_path = self.workspace / "project-descriptor.json"
        self.descriptor_path.write_text(json.dumps(descriptor))

    def tearDown(self):
        self._case.tearDown()

    def _run(self, *args) -> tuple[int, str]:
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = pipeline.main([
                "--workspace", str(self.workspace),
                "--descriptor", str(self.descriptor_path),
                *args,
            ])
        return code, buffer.getvalue()

    def test_a_witness_and_its_canonical_result_pass(self):
        code, printed = self._run("validate-witness")
        self.assertEqual(code, 0, printed)
        self.assertIn("(2 discovered)", printed)

    def test_a_non_pure_query_blocks(self):
        # The bundled concept-to-code schema declares `query.pure` as
        # `const: true`, so a `pure: false` query is an invalid concept spec
        # candidate rather than a reachable G2 side-effect verdict: resolution
        # refuses to treat an invalid candidate as authoritative (the same
        # behavior tests/test_validate_witness.py's QueryResolutionTest pins).
        # The query still blocks, with the concrete schema reason named.
        spec_path = self.workspace / "crates" / "scheduler" / "specs" / "task_queue.json"
        spec = json.loads(spec_path.read_text())
        spec["queries"][0]["pure"] = False
        spec_path.write_text(json.dumps(spec))
        code, printed = self._run("validate-witness")
        self.assertEqual(code, 1, printed)
        self.assertIn("concept spec candidate", printed)
        self.assertIn("invalid", printed)
        self.assertIn("True was expected", printed)
        # An invalid candidate must never be treated as authoritative and
        # handed to G2's pure-query verdict; the pre-#34fb1a1 behavior this
        # test used to pin would report a side effect instead.
        self.assertNotIn("observes a side effect", printed)

    def test_a_tampered_result_blocks(self):
        result_path = (
            self.workspace / "ci" / "results" / "witnesses" / "W-TQ-LOAD-FACTOR.json"
        )
        data = json.loads(result_path.read_text())
        data["result"]["cells"][0]["value"] = "0.9"
        result_path.write_text(json.dumps(data))
        code, printed = self._run("validate-witness")
        self.assertEqual(code, 1, printed)
        self.assertIn("is not the hash of this result", printed)

    def test_doctor_lists_the_witness_command(self):
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            pipeline.main(["--workspace", str(self.workspace), "doctor"])
        printed = buffer.getvalue()
        self.assertIn("validate-witness", printed)
        self.assertIn("render-witness", printed)

    def test_render_witness_writes_the_svg_and_prints_the_output_block(self):
        code, printed = self._run("render-witness", "W-TQ-LOAD-FACTOR", "--renderer", "scalar_field_svg")
        self.assertEqual(code, 0, printed)
        output = json.loads(printed)
        self.assertEqual(output["renderer_actual"], "scalar_field_svg")
        self.assertTrue((self.workspace / output["path"]).is_file())

    def test_render_witness_fails_loudly_on_an_incompatible_renderer_and_writes_nothing(self):
        code, printed = self._run("render-witness", "W-TQ-LOAD-FACTOR", "--renderer", "series_svg")
        self.assertEqual(code, 1, printed)
        self.assertFalse((self.workspace / "docs" / "witnesses").exists())


class CmdApproveWitnessIntegrationTest(unittest.TestCase):
    """approve() wired for witness specs (chainlink #31, external review):
    specs/_witnesses/ was not a recognized artifact type at all, so a
    witness could never be promoted through approve(), and G20's own
    "warn now, block at promotion if unresolved" gate-table disposition
    had nothing on the promotion side to plug into. Same underlying
    workspace tests/test_validate_witness.py's WorkspaceTest builds: one
    concept spec, one already-promoted valid witness (varying result,
    matching hash), re-approved here as its own draft."""

    def setUp(self):
        sys.path.insert(0, str(ROOT / "tests"))
        from test_validate_witness import WorkspaceTest, witness_spec  # noqa: E402

        self._case = WorkspaceTest("run")
        self._case.setUp()
        self.workspace = self._case.workspace
        self._witness_spec = witness_spec
        descriptor = json.loads(
            (ROOT / "schemas" / "examples" / "project-descriptor.greenfield.example.json").read_text()
        )
        descriptor["crates"] = [
            {"crate_dir": "crates/scheduler", "contracts_crate": "contracts", "specs_search_root": "crates"}
        ]
        self.descriptor_path = self.workspace / "project-descriptor.json"
        self.descriptor_path.write_text(json.dumps(descriptor))
        self.target = self.workspace / "crates" / "scheduler" / "specs" / "_witnesses" / "task_queue.load_factor.json"

    def tearDown(self):
        self._case.tearDown()

    def _run(self, *args) -> int:
        return pipeline.main([
            "--workspace", str(self.workspace),
            "--descriptor", str(self.descriptor_path),
            *args,
        ])

    def _write_draft(self, spec: dict) -> None:
        draft = dict(spec)
        draft.pop("review", None)
        self.target.with_suffix(".json.draft").write_text(json.dumps(draft))

    def test_a_valid_witness_over_a_varying_result_is_approved(self):
        self._write_draft(self._witness_spec())
        rc = self._run("approve", str(self.target), "--reviewer", "alice", "--reviewed-at", "2026-09-08")
        self.assertEqual(rc, 0)

    def test_a_witness_declaring_must_vary_over_a_constant_result_is_refused(self):
        from witness_result import build_result, encode_grid  # noqa: E402

        constant = build_result(
            witness_id="W-TQ-LOAD-FACTOR", concept="TaskQueue", query="load_factor",
            fixture_id="FX-QUEUE-BOTTOM-ROW", seed=0, renderer_actual="scalar_field_svg",
            result=encode_grid(1, 4, [(0, 0, 0.5), (0, 1, 0.5), (0, 2, 0.5), (0, 3, 0.5)]),
        )
        self._case.write_result(constant)
        self._write_draft(self._witness_spec())
        rc = self._run("approve", str(self.target), "--reviewer", "alice", "--reviewed-at", "2026-09-08")
        self.assertEqual(rc, 1)

    def test_a_schema_invalid_witness_draft_is_refused_before_g20_even_runs(self):
        broken = self._witness_spec()
        del broken["determinism"]
        self._write_draft(broken)
        rc = self._run("approve", str(self.target), "--reviewer", "alice", "--reviewed-at", "2026-09-08")
        self.assertEqual(rc, 1)

    def test_a_witness_under_a_typo_directory_is_refused_not_silently_approved(self):
        typo_dir = self.workspace / "crates" / "scheduler" / "specs" / "_witness"
        typo_dir.mkdir(parents=True)
        target = typo_dir / "task_queue.load_factor.json"
        draft = self._witness_spec()
        draft.pop("review", None)
        target.with_suffix(".json.draft").write_text(json.dumps(draft))
        rc = self._run("approve", str(target), "--reviewer", "alice", "--reviewed-at", "2026-09-08")
        self.assertEqual(rc, 1)

    def test_a_first_time_must_vary_witness_over_a_constant_result_is_refused(self):
        # External review, high severity: the previous validate_fn ran
        # gate_g20.gate_workspace(), which scans whatever is already on
        # disk -- for a FIRST-TIME promotion there is nothing on disk
        # for this witness_id at all, so the candidate was invisible to
        # the scan and a must-vary-over-constant witness was approved
        # with exit code 0. Reproduced here exactly that way: remove the
        # already-promoted target this fixture starts with, then approve
        # a fresh draft as if it had never existed.
        from witness_result import build_result, encode_grid  # noqa: E402

        constant = build_result(
            witness_id="W-TQ-LOAD-FACTOR", concept="TaskQueue", query="load_factor",
            fixture_id="FX-QUEUE-BOTTOM-ROW", seed=0, renderer_actual="scalar_field_svg",
            result=encode_grid(1, 4, [(0, 0, 0.5), (0, 1, 0.5), (0, 2, 0.5), (0, 3, 0.5)]),
        )
        self._case.write_result(constant)
        self.target.unlink()
        self._write_draft(self._witness_spec())
        rc = self._run("approve", str(self.target), "--reviewer", "alice", "--reviewed-at", "2026-09-08")
        self.assertEqual(rc, 1)
        self.assertFalse(self.target.exists())

    def test_a_first_time_witness_conflicting_with_an_existing_peers_family_is_refused(self):
        # A brand-new witness (never before on disk) whose fixture_family
        # matches an EXISTING promoted witness's but declares a
        # different coverage_region. The candidate itself must be
        # checked against its prospective peers directly, not via the
        # pairwise scan that only flags whichever witness sorts second.
        spec = json.loads((self.workspace / "crates" / "scheduler" / "specs" / "task_queue.json").read_text())
        spec["queries"].append(
            {"english": "How deep is the queue right now?", "rust_sig": "fn depth(&self) -> usize", "pure": True}
        )
        (self.workspace / "crates" / "scheduler" / "specs" / "task_queue.json").write_text(json.dumps(spec))

        second = self._witness_spec()
        second["witness_id"] = "W-TQ-DEPTH"
        second["query"] = "depth"
        second["output"]["path"] = "docs/witnesses/task_queue.depth.svg"
        second["expectation"]["coverage_region"] = "full-grid"
        second["expectation"]["fixture_family"] = self._witness_spec()["expectation"]["fixture_family"]
        second_target = self.workspace / "crates" / "scheduler" / "specs" / "_witnesses" / "task_queue.depth.json"
        draft = dict(second)
        draft.pop("review", None)
        second_target.with_suffix(".json.draft").write_text(json.dumps(draft))

        rc = self._run("approve", str(second_target), "--reviewer", "alice", "--reviewed-at", "2026-09-08")
        self.assertEqual(rc, 1)
        self.assertFalse(second_target.exists())

    def test_a_first_time_witness_reusing_an_existing_peers_id_is_refused(self):
        # External review, high severity, second pass: the candidate-aware
        # fix's own first version collapsed the on-disk scan by
        # witness_id BEFORE substituting the candidate --
        # `specs[witness_id] = data` silently overwrote whatever OTHER
        # file already occupied that dict key, so a first-time file
        # reusing an existing peer's witness_id erased that peer from
        # the prospective model instead of colliding with it. Reproduced
        # exactly: a new task_queue.depth.json declares the SAME
        # witness_id the already-promoted task_queue.load_factor.json
        # uses, with constant-allowed so must-vary itself never trips --
        # only the uniqueness check can catch this.
        spec = json.loads((self.workspace / "crates" / "scheduler" / "specs" / "task_queue.json").read_text())
        spec["queries"].append(
            {"english": "How deep is the queue right now?", "rust_sig": "fn depth(&self) -> usize", "pure": True}
        )
        (self.workspace / "crates" / "scheduler" / "specs" / "task_queue.json").write_text(json.dumps(spec))

        second = self._witness_spec()
        second["query"] = "depth"
        second["output"]["path"] = "docs/witnesses/task_queue.depth.svg"
        second["expectation"]["value_distribution"] = "constant-allowed"
        # witness_id left at the default -- the exact id the already-
        # promoted task_queue.load_factor.json also declares.
        second_target = self.workspace / "crates" / "scheduler" / "specs" / "_witnesses" / "task_queue.depth.json"
        draft = dict(second)
        draft.pop("review", None)
        second_target.with_suffix(".json.draft").write_text(json.dumps(draft))

        rc = self._run("approve", str(second_target), "--reviewer", "alice", "--reviewed-at", "2026-09-08")
        self.assertEqual(rc, 1)
        self.assertFalse(second_target.exists())
        self.assertTrue(self.target.exists(), "the existing peer must survive a refused promotion")

    def test_renaming_a_witnesss_own_id_on_reapproval_leaves_no_false_ghost_conflict(self):
        # Inverse of the erasure bug above: excluding by PATH (not by
        # witness_id) means an existing file's OLD on-disk identity is
        # correctly dropped from the prospective set when re-approving
        # it under a NEW witness_id -- it must not linger as a "ghost"
        # peer that spuriously conflicts with the very candidate
        # replacing it.
        renamed = self._witness_spec()
        renamed["witness_id"] = "W-TQ-LOAD-FACTOR-V2"
        renamed["expectation"]["coverage_region"] = "full-grid"
        self._write_draft(renamed)
        rc = self._run("approve", str(self.target), "--reviewer", "alice", "--reviewed-at", "2026-09-08")
        self.assertEqual(rc, 0)


class GoldSetIntegrationTest(unittest.TestCase):
    """validate-gold-set and measure-gold-set through pipeline.main()
    (chainlink #26), over the same workspace tests/test_measure_gold_set.py
    builds."""

    def setUp(self):
        sys.path.insert(0, str(ROOT / "tests"))
        from test_measure_gold_set import MeasurementTestCase  # noqa: E402

        self._case = MeasurementTestCase("run")
        self._case.setUp()
        self.workspace = self._case.workspace
        self.descriptor_path = self.workspace / "project-descriptor.json"

    def tearDown(self):
        self._case.tearDown()

    def _run(self, *args) -> tuple[int, str]:
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = pipeline.main([
                "--workspace", str(self.workspace),
                "--descriptor", str(self.descriptor_path),
                *args,
            ])
        return code, buffer.getvalue()

    def test_validate_gold_set_passes_and_counts_what_it_checked(self):
        code, printed = self._run("validate-gold-set")
        self.assertEqual(code, 0, printed)
        self.assertIn("(1 discovered)", printed)

    def test_measure_gold_set_reports_all_three_metrics(self):
        code, printed = self._run("measure-gold-set")
        self.assertEqual(code, 0, printed)
        self.assertIn("precision=0.5", printed)
        self.assertIn("omission=1/3", printed)
        self.assertIn("OMISSION:", printed)
        self.assertTrue(
            (self.workspace / "ci" / "results" / "gold_set" / "scheduler-core.json").is_file()
        )

    def test_measure_gold_set_fails_closed_with_no_gold_set(self):
        (self.workspace / "specs" / "_gold_sets" / "scheduler-core.json").unlink()
        code, printed = self._run("measure-gold-set")
        self.assertEqual(code, 1, printed)
        self.assertIn("not a good score", printed)

    def test_doctor_lists_the_gold_set_commands(self):
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            pipeline.main(["--workspace", str(self.workspace), "doctor"])
        printed = buffer.getvalue()
        self.assertIn("validate-gold-set", printed)
        self.assertIn("measure-gold-set", printed)


class Stage8aBridgeCheckIntegrationTest(unittest.TestCase):
    """check-bridges and gate-g9 through pipeline.main() (chainlink #47).
    The workspace and the stand-in verifier both come from the test
    modules that own them."""

    def setUp(self):
        sys.path.insert(0, str(ROOT / "tests"))
        from test_gate_g14 import Workspace  # noqa: E402
        from test_gate_g9 import descriptor_with, fake_backend  # noqa: E402

        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmp.name)
        Workspace(self.workspace)
        self.descriptor_path = self.workspace / "project-descriptor.json"
        self.descriptor_path.write_text(json.dumps(descriptor_with(fake_backend())))

    def tearDown(self):
        self._tmp.cleanup()

    def _run(self, *args) -> tuple[int, str]:
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = pipeline.main([
                "--workspace", str(self.workspace),
                "--descriptor", str(self.descriptor_path),
                *args,
            ])
        return code, buffer.getvalue()

    def test_check_bridges_generates_and_dispatches(self):
        code, printed = self._run("check-bridges")
        self.assertEqual(code, 0, printed)
        self.assertTrue((self.workspace / "ci" / "harness" / "BR-SCHED-TQ-001.creusot.rs").is_file())
        self.assertTrue(
            (self.workspace / "ci" / "results" / "bridge_checks" / "BR-SCHED-TQ-001.json").is_file()
        )

    def test_gate_g9_blocks_before_anything_has_been_checked(self):
        code, printed = self._run("gate-g9")
        self.assertEqual(code, 1, printed)
        self.assertIn("no bridge check record", printed)

    def test_gate_g9_passes_once_the_report_is_sourced_from_the_check(self):
        sys.path.insert(0, str(ROOT / "tests"))
        from gate_g9 import bridge_records_for  # noqa: E402

        self._run("check-bridges")
        report_path = self.workspace / "ci" / "results" / "WP-A.json"
        report = json.loads(report_path.read_text())
        report["bridge_records"] = bridge_records_for(self.workspace)
        report_path.write_text(json.dumps(report))

        code, printed = self._run("gate-g9")
        self.assertEqual(code, 0, printed)
        self.assertIn("(1 discovered)", printed)

    def test_doctor_lists_the_new_bridge_commands(self):
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            pipeline.main(["--workspace", str(self.workspace), "doctor"])
        printed = buffer.getvalue()
        self.assertIn("check-bridges", printed)
        self.assertIn("gate-g9", printed)


class Stage8aRelativeWorkspaceRootTest(unittest.TestCase):
    """chainlink #89: `ligature check-bridges` / `ligature gate-g9` run
    from the workspace root with the DEFAULT `--workspace .` used to die
    with an unhandled ValueError ('<abs>/ci/harness/...' is not in the
    subpath of '.') as soon as a bridge was promoted -- harness_dir_for()
    resolves the harness path to absolute while the root stayed the
    literal '.', and pathlib refuses to relativize one against the other.
    The default invocation must behave exactly like an absolute
    `--workspace`."""

    def setUp(self):
        sys.path.insert(0, str(ROOT / "tests"))
        from test_gate_g14 import Workspace  # noqa: E402
        from test_gate_g9 import descriptor_with  # noqa: E402

        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmp.name)
        Workspace(self.workspace)
        # No verifier_backends: the finding whose formatting is what
        # crashed in the report (harness generated for <verifier> at
        # <relative path>), and gate-g9's missing-harness finding.
        self.descriptor_path = self.workspace / "project-descriptor.json"
        self.descriptor_path.write_text(json.dumps(descriptor_with(backends=None)))

    def tearDown(self):
        self._tmp.cleanup()

    def _run_from_root(self, *args) -> tuple[int, str]:
        """Run pipeline.main() with the cwd at the workspace root, i.e.
        with the default `--workspace .`."""
        buffer = io.StringIO()
        errors = io.StringIO()
        original = Path.cwd()
        os.chdir(self.workspace)
        try:
            with redirect_stdout(buffer), redirect_stderr(errors):
                code = pipeline.main(list(args))
        finally:
            os.chdir(original)
        return code, buffer.getvalue() + errors.getvalue()

    def _run_absolute(self, *args) -> tuple[int, str]:
        buffer = io.StringIO()
        errors = io.StringIO()
        with redirect_stdout(buffer), redirect_stderr(errors):
            code = pipeline.main([
                "--workspace", str(self.workspace),
                "--descriptor", str(self.descriptor_path),
                *args,
            ])
        return code, buffer.getvalue() + errors.getvalue()

    def test_check_bridges_under_the_default_workspace_dot_reports_findings(self):
        code, printed = self._run_from_root("check-bridges")
        self.assertEqual(code, 1, printed)
        self.assertNotIn("Traceback", printed)
        self.assertNotIn("ValueError", printed)
        self.assertIn("harness generated for creusot at ci/harness/BR-SCHED-TQ-001.creusot.rs", printed)
        # the harness is written before the finding is built -- it must
        # still be on disk after the run, exactly as with an abs root
        self.assertTrue(
            (self.workspace / "ci" / "harness" / "BR-SCHED-TQ-001.creusot.rs").is_file()
        )

    def test_check_bridges_output_is_identical_for_dot_and_an_absolute_root(self):
        dot_code, dot_printed = self._run_from_root("check-bridges")
        abs_code, abs_printed = self._run_absolute("check-bridges")
        self.assertEqual(dot_code, abs_code)
        self.assertEqual(dot_printed, abs_printed)

    def test_gate_g9_under_the_default_workspace_dot_reports_findings(self):
        code, printed = self._run_from_root("gate-g9")
        self.assertEqual(code, 1, printed)
        self.assertNotIn("Traceback", printed)
        self.assertNotIn("ValueError", printed)
        self.assertIn("no generated harness at ci/harness/BR-SCHED-TQ-001.creusot.rs", printed)

    def test_gate_g9_output_is_identical_for_dot_and_an_absolute_root(self):
        dot_code, dot_printed = self._run_from_root("gate-g9")
        abs_code, abs_printed = self._run_absolute("gate-g9")
        self.assertEqual(dot_code, abs_code)
        self.assertEqual(dot_printed, abs_printed)

    def test_gate_g9_passes_under_the_default_workspace_dot_after_a_relative_root_generate(self):
        from test_gate_g9 import descriptor_with, fake_backend  # noqa: E402
        from gate_g9 import bridge_records_for  # noqa: E402

        # with a backend configured, check-bridges dispatches and records
        descriptor = descriptor_with(fake_backend())
        self.descriptor_path.write_text(json.dumps(descriptor))

        code, printed = self._run_from_root("check-bridges")
        self.assertEqual(code, 0, printed)
        report_path = self.workspace / "ci" / "results" / "WP-A.json"
        report = json.loads(report_path.read_text())
        report["bridge_records"] = bridge_records_for(self.workspace)
        report_path.write_text(json.dumps(report))

        code, printed = self._run_from_root("gate-g9")
        self.assertEqual(code, 0, printed)
        self.assertIn("(1 discovered)", printed)


class Stage8cClosureIntegrationTest(unittest.TestCase):
    """validate-closure and gate-g14 through pipeline.main() (chainlink
    #25). The workspace itself is built by tests/test_gate_g14.py's own
    builder -- one description of what a closable cluster looks like, not
    two."""

    def setUp(self):
        sys.path.insert(0, str(ROOT / "tests"))
        from test_gate_g14 import Workspace  # noqa: E402

        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmp.name)
        self.built = Workspace(self.workspace)

    def tearDown(self):
        self._tmp.cleanup()

    def _run(self, *args) -> tuple[int, str]:
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = pipeline.main(["--workspace", str(self.workspace), *args])
        return code, buffer.getvalue()

    def test_validate_closure_passes_on_a_clean_profile(self):
        code, printed = self._run("validate-closure")
        self.assertEqual(code, 0, printed)
        self.assertIn("(1 discovered)", printed)

    def test_a_partially_verified_closure_kind_is_accepted_end_to_end(self):
        """chainlink #85's own repro shape: a pilot that cannot achieve
        full deductive closure sets closure_kind on its profile and runs
        validate-closure -- the declaration must be accepted instead of
        refused as "is not one of ['deductive', 'bounded']", and gate-g14
        must report the declared kind."""
        profile_path = self.workspace / "specs" / "_closure" / "scheduler-core.json"
        data = json.loads(profile_path.read_text())
        data["closure_kind"] = "partial"
        profile_path.write_text(json.dumps(data))
        code, printed = self._run("validate-closure")
        self.assertEqual(code, 0, printed)
        self.assertNotIn("is not one of", printed)
        code, printed = self._run("gate-g14")
        self.assertEqual(code, 0, printed)
        self.assertIn("closes: closure_kind=partial", printed)

    def test_gate_g14_closes_the_cluster(self):
        code, printed = self._run("gate-g14")
        self.assertEqual(code, 0, printed)
        self.assertIn("closes: closure_kind=deductive", printed)

    def test_gate_g14_versioned_json_is_available_on_flat_and_nested_cli_routes(self):
        for args in (("gate-g14", "--json"), ("gate", "g14", "--json")):
            with self.subTest(args=args):
                code, printed = self._run(*args)
                self.assertEqual(code, 0, printed)
                payload = json.loads(printed)
                self.assertEqual(payload["format"], "ligature.g14-report.v1")
                self.assertEqual(payload["exit_code"], 0)
                self.assertEqual(len(payload["clusters"]), 1)
                cluster = payload["clusters"][0]
                self.assertEqual(cluster["work_packages"], ["WP-A", "WP-B", "WP-C"])
                self.assertEqual(cluster["scope"]["kind"], "obligations-and-bridges")
                self.assertEqual(cluster["scope"]["counts"]["evaluated_obligations"], 3)
                self.assertEqual(len(cluster["evaluated_obligation_records"]), 3)
                self.assertTrue(all(item["proof_artifact_references"] for item in cluster["evaluated_obligation_records"]))

    def test_gate_g14_blocks_when_a_deep_dependency_has_no_record(self):
        (self.workspace / "ci" / "results" / "WP-C.json").unlink()
        code, printed = self._run("gate-g14")
        self.assertEqual(code, 1, printed)
        self.assertIn("BLOCKED", printed)

    def test_gate_g14_fails_closed_with_nothing_to_close(self):
        (self.workspace / "specs" / "_closure" / "scheduler-core.json").unlink()
        (self.workspace / "specs" / "_closure").rmdir()
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = pipeline.main(["--workspace", str(self.workspace), "gate-g14"])
        self.assertEqual(code, 1, out.getvalue() + err.getvalue())
        refusal = err.getvalue()
        self.assertIn("no closure directory", refusal)
        self.assertIn("nothing to close is not a pass", refusal)
        # chainlink #237 (parent #234 defect 4): name the producer commands
        # and the human approval checkpoint, not only the profile schema.
        self.assertNotIn("docs/closure-profile-schema.json", refusal)
        self.assertIn("ligature draft 3 closure-profile-drafting", refusal)
        self.assertIn("ligature approve", refusal)
        self.assertIn("--reviewer <human>", refusal)
        self.assertIn("human checkpoint", refusal)
        self.assertIn("next action (human-decision)", refusal)
        self.assertIn("supplied by human", refusal)

    def test_gate_g14_names_an_invalid_profile_through_the_cli(self):
        """chainlink #49: an invalid closure artifact must be named, not
        silently dropped -- through the real pipeline.py CLI path."""
        profile_path = self.workspace / "specs" / "_closure" / "scheduler-core.json"
        data = json.loads(profile_path.read_text())
        data["conditions"]["owning_verifier"] = "kani"  # G17: deductive + kani is invalid
        profile_path.write_text(json.dumps(data))
        code, printed = self._run("gate-g14")
        self.assertEqual(code, 1, printed)
        self.assertIn("ignored as invalid", printed)
        self.assertIn("pipeline.py validate-closure", printed)

    def test_doctor_lists_the_new_stage_8c_commands(self):
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            pipeline.main(["--workspace", str(self.workspace), "doctor"])
        printed = buffer.getvalue()
        self.assertIn("validate-closure", printed)
        self.assertIn("gate-g14", printed)
        self.assertNotIn("8C", printed.split("Not yet implemented:")[1])

    def test_doctor_distinguishes_plan_driven_generation_from_automatic_synthesis(self):
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            pipeline.main(["--workspace", str(self.workspace), "doctor"])
        printed = buffer.getvalue()
        implemented, not_yet = printed.split("Not yet implemented:", 1)
        self.assertIn("generate-work-package", implemented)
        self.assertIn("plan-driven Stage 7 manifest generation", implemented)
        self.assertIn("automatic promoted-I/O synthesis", not_yet)
        self.assertIn("does not infer package scope", not_yet)
        self.assertNotIn("generator that reads promoted I/O and emits a manifest from it is still not built", printed)

    def test_generate_work_package_help_states_its_explicit_plan_scope(self):
        buffer = io.StringIO()
        with redirect_stdout(buffer), self.assertRaises(SystemExit):
            pipeline.build_parser().parse_args(["generate-work-package", "--help"])
        printed = buffer.getvalue()
        self.assertIn("explicit validated plan", printed)
        self.assertIn("does not infer package scope", printed)


class ContactSheetIntegrationTest(unittest.TestCase):
    """generate-contact-sheet through pipeline.main() (chainlink #32).
    The workspace itself is built by test_generate_feature_ledger.py's
    own Workspace/descriptor_with/happy_path_witness_and_rendering --
    the ledger and the contact sheet are two projections over the
    identical underlying state, the same "one description, not two"
    reasoning Stage8cClosureIntegrationTest above already applies."""

    def setUp(self):
        sys.path.insert(0, str(ROOT / "tests"))
        from test_generate_feature_ledger import Workspace  # noqa: E402
        from test_generate_feature_ledger import happy_path_witness_and_rendering  # noqa: E402
        from test_gate_g19 import PRODUCER_BACKEND  # noqa: E402

        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmp.name)
        self.ws = Workspace(self.workspace)
        # A schema-valid descriptor -- pipeline.py's own cmd_* dispatch
        # (unlike generate_feature_ledger.py's/generate_contact_sheet.py's
        # own standalone main(), which just json.loads it directly) goes
        # through load_project_descriptor(), which validates against the
        # full project-descriptor schema.
        self.descriptor = json.loads(
            (ROOT / "schemas" / "examples" / "project-descriptor.greenfield.example.json").read_text()
        )
        self.descriptor["crates"] = [
            {"crate_dir": "crates/scheduler", "contracts_crate": "contracts", "specs_search_root": "crates"}
        ]
        self.descriptor["witness_backend"] = {"command": PRODUCER_BACKEND}
        (self.workspace / "project-descriptor.json").write_text(json.dumps(self.descriptor))
        self._happy_path = happy_path_witness_and_rendering

    def tearDown(self):
        self._tmp.cleanup()

    def _run(self, *args) -> tuple[int, str]:
        buffer = io.StringIO()
        with redirect_stdout(buffer), redirect_stderr(buffer):
            code = pipeline.main(["--workspace", str(self.workspace), *args])
        return code, buffer.getvalue()

    def test_generate_contact_sheet_writes_the_file_and_reports_the_count(self):
        self.ws.write_concept_spec()
        self._happy_path(self.ws)
        code, printed = self._run("generate-contact-sheet")
        self.assertEqual(code, 0, printed)
        self.assertIn("1 declared feature(s)", printed)
        destination = self.workspace / "docs" / "witnesses" / "_contact_sheet.svg"
        self.assertTrue(destination.is_file())
        self.assertIn("∃-witness evidence — not verification.", destination.read_text())

    def test_generate_contact_sheet_reports_zero_features_honestly(self):
        code, printed = self._run("generate-contact-sheet")
        self.assertEqual(code, 0, printed)
        self.assertIn("0 declared features", printed)
        self.assertIn("nothing to check", printed)

    def test_generate_contact_sheet_fails_closed_on_an_ambiguous_declaration(self):
        self.ws.write_concept_spec()
        self.ws.write_concept_spec(filename="task_queue_dup.json")
        code, printed = self._run("generate-contact-sheet")
        self.assertEqual(code, 1, printed)
        self.assertIn("ambiguous", printed)

    def test_doctor_lists_the_new_command(self):
        code, printed = self._run("doctor")
        self.assertEqual(code, 0, printed)
        self.assertIn("generate-contact-sheet", printed)


def _stage8a_interaction(interaction_id: str, caller: tuple, callee: tuple) -> dict:
    return {
        "schema_version": "1.0",
        "interaction_id": interaction_id,
        "caller": {"concept": caller[0], "method": caller[1]},
        "callee": {"concept": callee[0], "method": callee[1]},
        "edge_class": ["stateful"],
        "eligibility": "boundary-required",
        "rationale": "declared for the Stage 8A integration test",
        "protocol_class": "pairwise",
        "reliances": [
            {
                "obligation_id": "TaskQueue.C003",
                "required_assurance": {
                    "required_claims": ["postcondition-holds"],
                    "accepted_evidence_kinds": ["creusot-deductive-check"],
                    "minimum_scope": {"input_domain": "all"},
                    "trust_policy": {"assumptions_allowed": []},
                },
            }
        ],
        "realization": {
            "requirement": "required",
            "config_scope": {"target": "x86_64-unknown-linux-gnu", "features": [], "cfg": []},
        },
        "review": {"reviewer": "alice", "reviewed_at": "2026-09-04"},
    }


class AssumptionIdentityCollisionIntegrationTest(unittest.TestCase):
    """chainlink #6: composite assumption identity (boundary_id,
    tracking_issue, assumption_hash) is workspace-wide -- through the
    real `pipeline.py validate` CLI path, across two real crates."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _boundary(self, boundary_id: str, caller: str, callee: str, tracking_issue: str, assumption_hash: str) -> dict:
        return {
            "schema_version": "1.0",
            "boundary_id": boundary_id,
            "caller": {"concept": caller, "method": "call"},
            "callee": {"concept": callee, "method": "serve"},
            "callee_guarantees": [f"{callee}.C001"],
            "assumptions": [
                {"boundary_id": boundary_id, "tracking_issue": tracking_issue, "assumption_hash": assumption_hash},
            ],
            "review": {"reviewer": "alice", "reviewed_at": "2026-09-10"},
        }

    def _write(self, relative: str, data: dict) -> None:
        path = self.workspace / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data))

    def _descriptor(self, *crate_dirs: str) -> Path:
        data = {
            "schema_version": "1.0",
            "project": {"name": "example-multi", "crate_naming_convention": "^example-multi-[a-z]+"},
            "mode": "greenfield",
            "crates": [
                {"crate_dir": crate_dir, "contracts_crate": "contracts", "specs_search_root": "crates"}
                for crate_dir in crate_dirs
            ],
            "verifier_policy": {"default": "creusot"},
            "compatibility_policy": {"reliance_policy_path": "docs/reliance-policy.md"},
            "write_set": {"allowed_roots": ["crates/*/src/"], "protected_roots": ["scripts/**"]},
            "gate_integrity": [],
            "llm_backend": {"kind": "manual"},
            "review": {"reviewer": "alice", "reviewed_at": "2026-09-10"},
        }
        path = self.workspace / "project-descriptor.json"
        path.write_text(json.dumps(data))
        return path

    def _run(self, descriptor: Path) -> tuple[int, str]:
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = pipeline.main([
                "--workspace", str(self.workspace), "--descriptor", str(descriptor), "validate",
            ])
        return code, buffer.getvalue()

    def test_the_same_tracking_issue_with_different_hashes_across_crates_fails_the_real_cli(self):
        hash_a = "sha256:" + "1" * 64
        hash_b = "sha256:" + "2" * 64
        self._write(
            "crates/alpha/specs/_boundaries/scheduler_call__to__task_queue_serve.json",
            self._boundary("scheduler_call__to__task_queue_serve", "Scheduler", "TaskQueue", "chainlink:713", hash_a),
        )
        self._write(
            "crates/beta/specs/_boundaries/worker_call__to__logger_serve.json",
            self._boundary("worker_call__to__logger_serve", "Worker", "Logger", "chainlink:713", hash_b),
        )
        descriptor = self._descriptor("crates/alpha", "crates/beta")

        rc, printed = self._run(descriptor)

        self.assertEqual(rc, 1, printed)
        self.assertIn("chainlink:713", printed)
        self.assertIn("2 distinct assumption_hash values", printed)

    def test_the_same_tracking_issue_with_the_same_hash_across_crates_still_passes(self):
        shared_hash = "sha256:" + "1" * 64
        self._write(
            "crates/alpha/specs/_boundaries/scheduler_call__to__task_queue_serve.json",
            self._boundary(
                "scheduler_call__to__task_queue_serve", "Scheduler", "TaskQueue", "chainlink:713", shared_hash
            ),
        )
        self._write(
            "crates/beta/specs/_boundaries/worker_call__to__logger_serve.json",
            self._boundary("worker_call__to__logger_serve", "Worker", "Logger", "chainlink:713", shared_hash),
        )
        descriptor = self._descriptor("crates/alpha", "crates/beta")

        rc, printed = self._run(descriptor)

        self.assertEqual(rc, 0, printed)


if __name__ == "__main__":
    unittest.main()
