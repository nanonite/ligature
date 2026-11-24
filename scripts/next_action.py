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
        "`ligature draft 3 closure-profile-drafting <target>`. "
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
            make_prerequisite(
                missing=(
                    "agent-drafted Stage 3 concept, boundary, interaction, and "
                    "closure-profile artifacts"
                ),
                supplied_by="agent",
                command="ligature draft 3 boundary-drafting <target>",
            ),
            make_prerequisite(
                missing="human approval of each Stage 3 artifact",
                supplied_by="human",
                command="ligature approve <target> --reviewer <human>",
            ),
            make_prerequisite(
                missing="Stage 4.5 promotion receipt",
                supplied_by="human",
                command=(
                    "ligature accept-promotion <cluster> --reviewer <human> "
                    "--policy-path <policy> --artifact <path>"
                ),
            ),
        ],
    )
