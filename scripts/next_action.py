"""The one structured `next_action` shape shared by `status` and `check`.

`ligature check --json` has always emitted exactly one `next_action`
object; this module is the single builder for it (chainlink #235, child of
#234's pilot guidance report).  The pre-#235 object carried `kind`,
`description`, `action_id` and `command`; the additions here answer the
pilot's three questions directly:

* `missing`     -- what is absent, in words a worker can act on;
* `supplied_by` -- ``"human"`` or ``"agent"``: who can supply it.  A
                   command that only a human may run (approve,
                   accept-promotion, authorize-write) is therefore never
                   offered as agent work;
* `prerequisite` -- optional ordered list of the same
                   ``{missing, supplied_by, command}`` records, for a gap
                   whose remedy is a sequence rather than one command.

The shape is intentionally small and JSON-serializable.  It is extended,
not forked: `scripts/project_state.py` builds every next action through
`make_next_action()` so `status`'s stage guidance and `check next` cannot
drift apart (both derive from the same Stage 3-6 guidance text below).
"""
from __future__ import annotations

from collections.abc import Iterable

SUPPLIED_BY = ("human", "agent")

# Artifact kinds that prove a workspace has moved past an empty Stage 3-6.
# The pilot in #234 had verifier output but none of these -- so Stage 7's
# `authorize-write` -> `generate-work-package` route was advertised while
# `generate-work-package` still lacked every Stage 3-6 input it validates.
STAGE_3_6_ARTIFACT_KINDS = frozenset({"boundary", "interaction", "closure", "promotion"})

# A staged ``.draft`` never reaches this list (project-state discovery
# skips the suffix); an absent record is the only entry that is not a real
# file on disk.  Any discovered artifact of a Stage 3-6 kind means the
# workspace has started that stage, even if the artifact is still a draft,
# invalid, or drifted -- those states have their own findings and must not
# be misreported as "no Stage 3 artifacts".
_STAGE_3_6_ABSENT = "absent"

_STAGE_3_6_MISSING = (
    "approved Stage 3-6 artifacts: a boundary contract, an interaction spec, "
    "a closure profile, and a Stage 4.5 promotion receipt"
)


def make_next_action(
    *,
    kind: str,
    description: str,
    missing: str,
    supplied_by: str,
    command: str | None = None,
    action_id: str | None = None,
    prerequisite: Iterable[dict] | None = None,
) -> dict:
    """Build one `next_action` object in the documented shape.

    Refuses the combinations the JSON schema also refuses, at the point a
    caller would introduce them: an automated command without its stable
    `action_id`/literal command, or a non-command action carrying one.
    """
    if supplied_by not in SUPPLIED_BY:
        raise ValueError(f"supplied_by must be one of {SUPPLIED_BY}, got {supplied_by!r}")
    if not isinstance(missing, str) or not missing:
        raise ValueError("missing must be a non-empty string")
    if not isinstance(description, str) or not description:
        raise ValueError("description must be a non-empty string")
    if kind == "automated-command":
        if not action_id:
            raise ValueError("automated-command next_action requires action_id")
        if not command:
            raise ValueError("automated-command next_action requires a non-empty command")
    elif action_id is not None:
        raise ValueError(f"action_id is only valid for automated-command, not {kind!r}")

    action: dict = {
        "kind": kind,
        "description": description,
        "missing": missing,
        "supplied_by": supplied_by,
        "command": command,
    }
    if action_id is not None:
        action["action_id"] = action_id
    if prerequisite is not None:
        action["prerequisite"] = list(prerequisite)
    return action


def make_prerequisite(
    *, missing: str, supplied_by: str, command: str | None = None
) -> dict:
    """One ordered step of a multi-step prerequisite."""
    if supplied_by not in SUPPLIED_BY:
        raise ValueError(f"supplied_by must be one of {SUPPLIED_BY}, got {supplied_by!r}")
    if not isinstance(missing, str) or not missing:
        raise ValueError("missing must be a non-empty string")
    if command is not None and (not isinstance(command, str) or not command):
        raise ValueError("command must be a non-empty string or null")
    return {"missing": missing, "supplied_by": supplied_by, "command": command}


def stage_3_6_artifacts(artifacts: Iterable[dict]) -> list[dict]:
    """The Stage 3-6 artifact files a workspace already has on disk."""
    return [
        artifact
        for artifact in artifacts
        if artifact.get("kind") in STAGE_3_6_ARTIFACT_KINDS
        and artifact.get("lifecycle") != _STAGE_3_6_ABSENT
    ]


def _draft_stage_3_prerequisite() -> dict:
    """Agent work: the Stage 3 drafts a human then approves."""
    return make_prerequisite(
        missing=(
            "agent-drafted Stage 3 concept, boundary, interaction, and "
            "closure-profile artifacts"
        ),
        supplied_by="agent",
        command="ligature draft 3 boundary-drafting <target>",
    )


def _approve_stage_3_prerequisite() -> dict:
    """The human checkpoint that turns drafts into approved Stage 3 artifacts."""
    return make_prerequisite(
        missing="human approval of each Stage 3 artifact",
        supplied_by="human",
        command="ligature approve <target> --reviewer <human>",
    )


def _accept_promotion_prerequisite(cluster: str | None = None) -> dict:
    """The human checkpoint that mints the Stage 4.5 promotion receipt."""
    label = cluster or "<cluster>"
    return make_prerequisite(
        missing=f"Stage 4.5 promotion receipt for cluster {label!r}",
        supplied_by="human",
        command=(
            f"ligature accept-promotion {label} --reviewer <human> "
            "--policy-path <policy> --artifact <path>"
        ),
    )


def stage_3_6_next_action() -> dict:
    """Guidance for a workspace with no Stage 3-6 artifacts at all.

    Stage 7 was previously advertised here.  `generate-work-package`
    validates the promotion receipt, interaction, boundary and closure
    inputs *before* the Stage 7 grant, so that advertised route refused
    immediately.  The text names the prerequisite first and separates
    agent drafting from the two human checkpoints that actually supply
    approval authority.
    """
    description = (
        "No Stage 3 artifacts: no approved boundary contract, interaction spec, "
        "closure profile, or Stage 4.5 promotion receipt exists yet, so Stage 7 "
        "(`authorize-write` -> `generate-work-package`) would refuse. "
        "Agent work: `ligature draft 3 concept-to-code <target>`, "
        "`ligature draft 3 boundary-drafting <target>`, "
        "`ligature draft 3 interaction-drafting <target>`, and "
        "`ligature draft 3 closure-profile-drafting <target> --var work_packages=<JSON array of WP ids>`. "
        "Human checkpoints: `ligature approve <target> --reviewer <human>` "
        "(or `ligature approve-pair <interaction> <protocol-debt> "
        "--reviewer <human>`) approves each Stage 3 artifact, and "
        "`ligature accept-promotion <cluster> --reviewer <human> "
        "--policy-path <policy> --artifact <path>` mints the Stage 4.5 "
        "promotion receipt. Only after those exist should Stage 7 be "
        "drafted, authorized (`ligature authorize-write ...`), and generated "
        "(`ligature generate-work-package ...`)."
    )
    return make_next_action(
        kind="human-decision",
        description=description,
        missing=_STAGE_3_6_MISSING,
        supplied_by="human",
        command=None,
        prerequisite=[
            _draft_stage_3_prerequisite(),
            _approve_stage_3_prerequisite(),
            _accept_promotion_prerequisite(),
        ],
    )


def promotion_receipt_next_action(cluster: str) -> dict:
    """Guidance when `generate-work-package` finds no promotion receipt.

    The receipt is not an agent draft: only `accept-promotion` mints it, and
    only a human may run that checkpoint.  It also cannot exist until the
    Stage 3 boundary, interaction and closure artifacts have been approved,
    so this action names that prerequisite instead of leaving the worker to
    infer it from the generic "valid canonical inputs" list (chainlink #236,
    parent #234 defects 2).
    """
    label = cluster or "<cluster>"
    description = (
        f"No Stage 4.5 promotion receipt exists for cluster {label!r}. The receipt is "
        "minted by `ligature accept-promotion "
        f"{label} --reviewer <human> --policy-path <policy> --artifact <path>`, "
        "which is a human checkpoint, not an agent command. It requires approved "
        "Stage 3 artifacts first: a boundary contract, an interaction spec, and a "
        "closure profile. Agent work: draft them with `ligature draft 3 ...`; a human "
        "then approves each with `ligature approve <target> --reviewer <human>` before "
        "accept-promotion. `generate-work-package` cannot invent or accept an "
        "agent-authored receipt."
    )
    return make_next_action(
        kind="human-decision",
        description=description,
        missing=f"a Stage 4.5 promotion receipt for cluster {label!r}",
        supplied_by="human",
        command=None,
        prerequisite=[
            _draft_stage_3_prerequisite(),
            _approve_stage_3_prerequisite(),
            _accept_promotion_prerequisite(cluster),
        ],
    )


def closure_profile_next_action() -> dict:
    """Guidance when `gate-g14` finds no closure directory to close.

    A closure profile is agent-drafted and then promoted by the human
    `approve` checkpoint -- not hand-authored against
    `docs/closure-profile-schema.json`.  `gate-g14` refuses an empty
    closure rather than passing over nothing, so the refusal must name the
    real producer commands and mark approval as human work (chainlink #237,
    parent #234 defect 4).
    """
    draft = "ligature draft 3 closure-profile-drafting <target> --var work_packages=<JSON array of WP ids>"
    approve = "ligature approve <target> --reviewer <human>"
    description = (
        "No closure profile exists, so there is no cluster to close and "
        "`gate-g14` refuses rather than pass over an empty closure. Agent work: "
        f"draft one profile per cluster with `{draft}` (the target is "
        "specs/_closure/<cluster>.json). Approval is a human checkpoint: "
        f"`{approve}` approves each drafted profile; `gate-g14` cannot accept "
        "an unapproved profile."
    )
    return make_next_action(
        kind="human-decision",
        description=description,
        missing="an approved closure profile for each cluster under specs/_closure/",
        supplied_by="human",
        command=None,
        prerequisite=[
            make_prerequisite(
                missing="agent-drafted closure profiles under specs/_closure/",
                supplied_by="agent",
                command=draft,
            ),
            make_prerequisite(
                missing="human approval of each closure profile",
                supplied_by="human",
                command=approve,
            ),
        ],
    )


def promotion_receipt_required_inputs(cluster: str) -> list[str]:
    """Concrete inputs for the missing-promotion-receipt refusal.

    Replaces the pre-#236 generic list ("valid canonical closure, promotion,
    interaction, boundary, and bridge inputs") with the specific human
    checkpoint and the approved artifacts it consumes.
    """
    label = cluster or "<cluster>"
    return [
        (
            f"a Stage 4.5 promotion receipt for cluster {label!r}: run "
            f"`ligature accept-promotion {label} --reviewer <human> "
            "--policy-path <policy> --artifact <path>` (a human checkpoint)"
        ),
        (
            f"approved Stage 3 artifacts for cluster {label!r}: a boundary contract, "
            "an interaction spec, and a closure profile"
        ),
        (
            "bridge specifications for the plan's required obligations, when the "
            "closure declares required bridges"
        ),
    ]


def work_package_manifest_next_action(
    *,
    work_package: str | None = None,
    manifest_path: str | None = None,
) -> dict:
    """Guidance when a Stage 7 work-package manifest is missing.

    `validate-work-package`, `run-verifier` and `record-assurance` only consume
    a generated manifest, so a refusal there has to route back to the producer:
    author a plan, take the human exact-path `authorize-write` grant, then run
    `generate-work-package` (chainlink #236, parent #234 defect 3).
    """
    name = work_package or "<WP>"
    path = manifest_path or f"ci/manifest/{name}.json"
    plan = "<plan>"
    generate = (
        f"ligature generate-work-package --plan {plan} --issue <N> "
        "--toolchain <value> --target <triple>"
    )
    grant = (
        f"ligature authorize-write --issue <N> --path {path} --op write "
        "--issuer <human>"
    )
    description = (
        f"No work-package manifest at {path}. A work-package manifest is generated, "
        "never hand-authored. Author a Stage 7 plan, then a human grants the exact "
        f"canonical path with `{grant}`, then run `{generate}`. "
        "`validate-work-package`, `run-verifier`, and `record-assurance` only read a "
        "generated manifest; none of them can create one."
    )
    return make_next_action(
        kind="human-decision",
        description=description,
        missing=f"the Stage 7 work-package manifest {path}",
        supplied_by="human",
        command=None,
        prerequisite=[
            make_prerequisite(
                missing=f"a Stage 7 plan for {name}",
                supplied_by="human",
                command=None,
            ),
            make_prerequisite(
                missing=f"an issue-scoped exact-path write grant for {path}",
                supplied_by="human",
                command=grant,
            ),
            make_prerequisite(
                missing=f"the generated canonical manifest {path}",
                supplied_by="agent",
                command=generate,
            ),
        ],
    )


def verus_input_domain_next_action(
    *,
    work_package: str,
    obligation: str,
    verus_json: str,
    functions: Iterable[str],
    required_domain: str,
    declared_domain: str | None = None,
) -> dict:
    """Guidance when a Verus record cannot satisfy ``minimum_scope.input_domain``.

    The pinned Verus ``--output-json`` result exposes no ``requires`` clause
    (chainlink #242), so Ligature cannot derive the proof's input domain from
    the evidence.  A human must state it explicitly with the same
    repeatable mapping shape Kani uses, and the declared value is compared
    exactly with the manifest's requirement (chainlink #246).
    """
    function_args = " ".join(
        f"--verus-function {obligation}={function}" for function in functions
    )
    command = (
        f"ligature record-assurance {work_package} --verus-json {verus_json} "
        f"{function_args} --verus-input-domain {obligation}=<the domain the verified "
        "function assumes>"
    )
    if declared_domain is None:
        description = (
            f"{obligation} needs the proof's input domain, but Verus's official "
            "`--output-json` exposes no `requires` clause, so record-assurance cannot "
            "derive it. A human must state the domain the verified function assumes "
            f"with `--verus-input-domain {obligation}=<domain>`; the declared text is "
            f"then compared exactly with the manifest's required {required_domain!r}."
        )
        missing = (
            f"the declared Verus input domain for {obligation} "
            f"(manifest requires {required_domain!r})"
        )
    else:
        description = (
            f"The declared Verus input domain for {obligation} is {declared_domain!r}, "
            f"which does not match the manifest's required {required_domain!r}. State the "
            "domain the verified function actually assumes with "
            f"`--verus-input-domain {obligation}=<domain>`; a mismatching declaration is "
            "refused, never adjusted to fit."
        )
        missing = (
            f"a declared Verus input domain for {obligation} matching the manifest's "
            f"required {required_domain!r} (declared {declared_domain!r} does not match)"
        )
    return make_next_action(
        kind="human-decision",
        description=description,
        missing=missing,
        supplied_by="human",
        command=command,
    )


def render_next_action_text(action: dict | None) -> str:
    """Render one structured action for a human-facing CLI refusal.

    The same text `status`/`check` print, shared here so every command that
    emits the structured shape renders it identically (chainlink #236).
    """
    if action is None:
        return "next action: (none)\n"
    if action["kind"] == "automated-command":
        lines = [
            f"next action: [{action['action_id']}] {action['command']}",
            f"  missing: {action['missing']} (supplied by {action['supplied_by']})",
        ]
    else:
        lines = [
            f"next action ({action['kind']}): {action['description']}",
            f"  missing: {action['missing']} (supplied by {action['supplied_by']})",
        ]
    for prerequisite in action.get("prerequisite", []):
        command = f" -- {prerequisite['command']}" if prerequisite.get("command") else ""
        lines.append(
            f"  prerequisite ({prerequisite['supplied_by']}): "
            f"{prerequisite['missing']}{command}"
        )
    return "\n".join(lines) + "\n"
