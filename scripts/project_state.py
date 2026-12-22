#!/usr/bin/env python3
"""Project-state query and consolidated-check driver (chainlink #56).

This is the real engine behind `ligature status --json` and
`ligature check --json`, computed against the two v1.0 output contracts
chainlink #55 specified but deliberately did not implement:
`schemas/project-state.schema.json` and
`schemas/consolidated-check.schema.json`.

Design rules, taken from the contracts rather than invented here:

* **Read-only.** Neither `project_state.build_project_state()` nor
  `consolidated_check.build_consolidated_check()` writes anything, and
  neither calls `extract-c-static` / `check-bridges` / `render-witness`
  (docs/cli-contract.md §7). A `consolidated-check` document always
  carries `mutated_workspace: false`; the gate functions called here are
  the read-only `gate_workspace` readers, never the writing `check_*`
  entry points.
* **Honest unknown.** Every condition this module cannot determine
  reports `unknown` (or the schema's nearest honest state), never the
  nearest-looking pass value -- matching the schema's own "never omit,
  never collapse" discipline.
* **Witness observations are not assurance.** `generated_observations`
  is populated from witness specs/results only; nothing here ever puts a
  witness into `obligations[].required_assurance`/`achieved_assurance`
  (the schema forbids `dimension == "witness"` structurally).
* **One recommended action, deterministic.** `check` emits exactly zero
  or one `next_action`, chosen by a fixed priority over the gates it ran;
  the stable surface is `action_id`, and `command` is advisory only.

The heavy lifting of finding problems is *not* reimplemented: `check`
calls the same `validate_*.validate()` / `gate_*.gate_workspace()`
functions the flat CLI already exposes, then normalizes their dataclass
findings into `consolidated-check`'s `authority`/`severity` vocabulary.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import adjudicator  # noqa: E402
import resources  # noqa: E402
import scope_reduction  # noqa: E402
import verifier_matrix  # noqa: E402
import verifier_pins  # noqa: E402

import exit_codes  # noqa: E402
from project_descriptor import ProjectDescriptorError  # noqa: E402
from project_descriptor import load_project_descriptor  # noqa: E402
from project_descriptor import crate_root_scope_diagnostics  # noqa: E402
from next_action import make_next_action
from next_action import make_prerequisite
from next_action import stage_3_6_artifacts
from next_action import stage_3_6_next_action
from schema_utils import make_validator  # noqa: E402
from schema_utils import make_validator_without_required  # noqa: E402
import write_set  # noqa: E402
from validate_closure import load_degradation_records  # noqa: E402
from validate_evidence import find_evidence_drafts  # noqa: E402

# Re-exported from the adjudicator, which is the single source of the
# running product's identity (#57). Callers that imported these names from
# project_state keep working.
PRODUCT_NAME = adjudicator.PRODUCT_NAME
PRODUCT_VERSION = adjudicator.PRODUCT_VERSION

ROOT = resources.resource_root()
SCHEMAS = ROOT / "schemas"

# The schema versions this build knows how to emit/consume, used to
# classify an installed manifest as current/incompatible.
KNOWN_SCHEMA_VERSIONS = {
    "project-descriptor": "1.0",
    "project-state": "1.1",
    "consolidated-check": "1.0",
}

# _installed_schema_id maps an artifact-kind to the schema id recorded in
# an installation manifest's installed_schema_versions, so status can tell
# whether the installed contracts match the running product's.
MANIFEST_RELATIVE_PATH = ("ci", "manifest", "installation.json")

# kind -> (schema file, requires_review_to_be_validated, id field)
_ARTIFACT_KINDS: dict[str, tuple[str, bool, str]] = {
    "boundary": ("docs/boundary-contract-schema.json", True, "boundary_id"),
    "interaction": ("docs/interaction-schema.json", True, "interaction_id"),
    "exemption": ("docs/exemption-schema.json", True, "interaction_id"),
    "protocol-debt": ("docs/protocol-debt-schema.json", True, "interaction_id"),
    "bridge": ("docs/bridge-schema.json", True, "bridge_id"),
    "witness": ("docs/witness-spec-schema.json", True, "witness_id"),
    "closure": ("docs/closure-profile-schema.json", True, "cluster"),
    "degradation-record": ("docs/degradation-record-schema.json", True, "cluster"),
    "evidence": ("docs/evidence-schema.json", False, "id"),
    "conflict-resolution": ("docs/conflict-resolution-schema.json", False, "conflict_id"),
    "gold-set": ("docs/gold-set-schema.json", True, "cluster"),
    "callsites": ("docs/callsite-schema.json", False, "report_id"),
    "scope": ("docs/scope-result-schema.json", False, "cluster"),
    "promotion": ("docs/promotion-receipt-schema.json", False, "promotion_id"),
    "work-package": ("docs/work-package-manifest-schema.json", False, "work_package"),
}

# artifact-kind -> project-state.schema.json's `kind` vocabulary. They
# coincide except for degradation records, which the schema folds under
# "closure" (a degradation record is a closure artifact).
_ARTIFACT_KIND_OUT = {
    "degradation-record": "closure",
}

# (subdir under a crate's specs/, artifact-kind)
_CRATE_ARTIFACT_DIRS = (
    ("_boundaries", "boundary"),
    ("_interactions", "interaction"),
    ("_exemptions", "exemption"),
    ("_protocol_debt", "protocol-debt"),
    ("_bridges", "bridge"),
    ("_witnesses", "witness"),
)

# (workspace-relative dir, artifact-kind) for the WORKSPACE-level artifact
# locations. The per-crate ones are _CRATE_ARTIFACT_DIRS under each declared
# crate's crate_dir; `artifact_dirs()` below is the one place both are
# enumerated, because two callers need them and must not disagree:
# `_discover_artifact_files` walks them, and scripts/write_set.py asks them
# where the pipeline writes its own output so a protected root that covers
# such a directory can be enforced (chainlink #103). The list is not
# sufficient on its own -- discovery keeps per-location rules (the
# `*.degradation.json` split in specs/_closure, the work-package
# discriminator in ci/manifest) -- so ArtifactDirectoryConsistencyTest asserts
# that this registry and `_discover_artifact_files` name the same
# directories in both directions.
_WORKSPACE_ARTIFACT_DIRS = (
    ("specs/_closure", "closure"),
    ("specs/_conflicts", "conflict-resolution"),
    ("specs/_gold_sets", "gold-set"),
    ("specs/_promotions", "promotion"),
    ("evidence", "evidence"),
    ("ci/results/c_static", "callsites"),
    ("ci/results/scope", "scope"),
    ("ci/manifest", "work-package"),
)

_SEVERITY_MAP = {
    "critical": "critical",
    "error": "high",
    "high": "high",
    "medium": "medium",
    "decision": "medium",
    "warn": "medium",
    "degraded": "medium",
    "low": "low",
    "info": "info",
}

# chainlink #208: a project that has crates, toolchain selections and/or real
# verifier outputs but no work-package manifest has not reached Stage 7 -- it
# has skipped it. That is a different fact from "this gate does not apply",
# and the whole point of the finding below is that `check` must never let the
# two collapse into a clean, exit-0, no-findings report.
STAGE_7_GATE_ID = "stage-7"

# Directories a verifier writes native proof/report output into. Creusot's
# legacy layout is `<crate>/verif/<crate>_rlib/.../proof.json`, and Creusot
# 0.16 writes native certificates under `<crate>/why3find.proofs/*.json`; the
# other names cover the equivalent project-local output directories a Verus or
# Kani setup uses.
_VERIFIER_OUTPUT_DIR_NAMES = frozenset(
    {
        "verif",
        "verification",
        "verify",
        "proof",
        "proofs",
        "why3find.proofs",
        "creusot",
        "verus",
        "kani",
    }
)

# A JSON file outside a known verifier directory still counts as verifier
# output when its own name identifies it (e.g. `verus.json`,
# `proof-result.json`). This is deliberately narrower than "any JSON in the
# crate": a Cargo manifest, test fixture or config file is not evidence that
# verification ran.
_VERIFIER_OUTPUT_NAME_TOKENS = ("proof", "verus", "creusot", "why3", "kani")

# Trees that can be very large and never hold a verifier's own report.
_VERIFIER_SCAN_SKIP_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "target",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        ".chainlink",
    }
)


class StateError(Exception):
    """Raised when the requested document cannot be produced at all (an
    invalid/absent workspace or descriptor). Maps to exit code 2 per
    docs/exit-code-contract.md when surfaced through `check`."""


def _sha256_file(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def _sha256_text(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def _rel(path: Path, workspace: Path) -> str:
    try:
        return path.resolve().relative_to(workspace.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _read_json(path: Path):
    try:
        return json.loads(path.read_text())
    except (json.JSONDecodeError, OSError, UnicodeDecodeError):
        return None


def _read_yaml(path: Path):
    try:
        import yaml  # type: ignore
    except ImportError:
        return None
    try:
        return yaml.safe_load(path.read_text())
    except Exception:
        return None


def _load_data(path: Path):
    if path.suffix in (".yaml", ".yml"):
        return _read_yaml(path)
    return _read_json(path)


_validator_cache: dict[tuple[str, bool], object] = {}


def _validator_for(schema_file: str, review_required: bool):
    """For a review-required artifact kind, validate against a copy of the
    schema with `review` optional: a boundary/interaction/etc. that is
    otherwise well-formed but not yet approved is a legitimate DRAFT
    (Stage 0/3), not a schema-invalid artifact. Schema validity and
    review presence are then two separate facts, which is exactly the
    distinction the lifecycle enum needs.

    The recursive strip (schema_utils.make_validator_without_required) is
    required, not cosmetic: a resolved conflict-resolution record has its
    own nested `if/then` requiring `review`, so stripping only the
    top-level `required` array would still reject a review-less resolved
    draft."""
    key = (schema_file, review_required)
    if key not in _validator_cache:
        schema = json.loads((ROOT / schema_file).read_text())
        if review_required:
            _validator_cache[key] = make_validator_without_required(schema, "review")
        else:
            _validator_cache[key] = make_validator(schema)
    return _validator_cache[key]


def _schema_ok(kind: str, path: Path, data) -> bool | None:
    """True/False when the kind's schema could be applied, None when the
    data could not even be parsed (a distinct, still-failing state)."""
    if data is None:
        return None
    schema_file, review_required, _ = _ARTIFACT_KINDS[kind]
    validator = _validator_for(schema_file, review_required)
    return not list(validator.iter_errors(data))  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# Promotion receipts
# ---------------------------------------------------------------------------
def _promotion_manifest(workspace: Path) -> dict[str, dict]:
    """workspace-relative path -> {"hash", "cluster"} for every artifact
    listed in any specs/_promotions receipt. Receipts are the only way to
    know an artifact was promoted (an artifact never points at its own
    receipt, by design)."""
    manifest: dict[str, dict] = {}
    promotions = workspace / "specs" / "_promotions"
    if not promotions.is_dir():
        return manifest
    for path in sorted(promotions.iterdir()):
        if path.suffix not in (".json", ".yaml", ".yml") or not path.is_file():
            continue
        data = _load_data(path)
        if not isinstance(data, dict):
            continue
        cluster = data.get("cluster", path.stem)
        for entry in data.get("artifact_manifest", []) or []:
            if not isinstance(entry, dict):
                continue
            rel = entry.get("path")
            if isinstance(rel, str) and isinstance(entry.get("hash"), str):
                manifest[rel] = {"hash": entry["hash"], "cluster": cluster}
    return manifest


# ---------------------------------------------------------------------------
# Installation manifest / gate integrity
# ---------------------------------------------------------------------------
def _installation_manifest(workspace: Path) -> dict:
    path = workspace.joinpath(*MANIFEST_RELATIVE_PATH)
    if not path.is_file():
        return {
            "state": "not-initialized",
            "installed_product_version": None,
            "installed_schema_versions": {},
        }
    data = _read_json(path)
    if not isinstance(data, dict):
        return {
            "state": "unknown",
            "installed_product_version": None,
            "installed_schema_versions": {},
        }
    installed_product = data.get("installed_product_version") or data.get("product_version")
    schema_versions = data.get("installed_schema_versions") or data.get("schema_versions") or {}
    if not isinstance(schema_versions, dict):
        schema_versions = {}
    if installed_product != PRODUCT_VERSION:
        state = "upgradable"
    else:
        incompatible = any(
            name in KNOWN_SCHEMA_VERSIONS and version != KNOWN_SCHEMA_VERSIONS[name]
            for name, version in schema_versions.items()
        )
        state = "incompatible" if incompatible else "current"
    return {
        "state": state,
        "installed_product_version": installed_product if isinstance(installed_product, str) else None,
        "installed_schema_versions": {str(k): str(v) for k, v in schema_versions.items()},
    }


def _installation_gate_hashes(workspace: Path) -> dict:
    """The manifest's recorded gate hashes, read separately from the
    normalized installation_manifest document -- the frozen v1.0
    project-state schema has additionalProperties:false on that object, so
    the extra bookkeeping must not leak into the emitted document."""
    data = _read_json(workspace.joinpath(*MANIFEST_RELATIVE_PATH))
    if isinstance(data, dict) and isinstance(data.get("gate_hashes"), dict):
        return data["gate_hashes"]
    return {}


def _gate_integrity_evaluate(
    workspace: Path,
    descriptor: dict | None,
    installation: dict,
    descriptor_state: str = "absent",
    descriptor_diagnostics: list[str] | None = None,
) -> tuple[str, str, list[str]]:
    """(state, details, problems) for the descriptor's `gate_integrity`
    pins. `problems` is the per-path list (`"<path>: <reason>"` per drifted
    or missing path) that `check`'s installation/gate-integrity finding
    names; it is empty for the verdicts that have no individual path to
    name (`unknown`, `unpinned`)."""
    if descriptor is None:
        if descriptor_state == "present-invalid":
            # The descriptor file exists but failed schema validation; say
            # so, naming the offending property, instead of the old "no
            # project descriptor present" that made a descriptor typo
            # indistinguishable from a missing descriptor (chainlink #73).
            detail = "; ".join(descriptor_diagnostics or []) or "schema-invalid"
            return (
                "unknown",
                f"project descriptor is present but invalid: {detail}",
                [],
            )
        return "unknown", "no project descriptor present", []
    entries = descriptor.get("gate_integrity") or []
    paths = [e.get("path") for e in entries if isinstance(e, dict) and e.get("path")]
    if not paths:
        return "unknown", "descriptor declares no gate_integrity paths", []
    recorded = _installation_gate_hashes(workspace)
    if installation.get("state") == "not-initialized" or not recorded:
        return (
            "unpinned",
            f"{len(paths)} gate path(s) declared; no installation manifest records their hashes",
            [],
        )
    drifted = []
    for rel in paths:
        if rel == adjudicator.ADJUDICATOR_PIN_TOKEN:
            recorded_adj = recorded.get(rel)
            running_hash = adjudicator.current_identity().get("content_hash")
            if recorded_adj is None:
                drifted.append(f"{rel}: no recorded identity")
            elif recorded_adj == adjudicator.UNATTESTED:
                if running_hash is not None:
                    drifted.append(
                        f"{rel}: workspace was initialized by an unattested source checkout, "
                        "but the running executable is a packaged build"
                    )
            elif running_hash is None:
                drifted.append(
                    f"{rel}: workspace pins a packaged executable, but this is an unattested source checkout"
                )
            elif running_hash != recorded_adj:
                drifted.append(
                    f"{rel}: content hash drift (pinned {recorded_adj}, running {running_hash})"
                )
            continue
        target = workspace / rel
        # chainlink #77 (companion evidence on #74): a gate_integrity path
        # that resolves outside the workspace -- absolute, or a ../
        # traversal -- would be checked against someone else's file, which
        # is just as dangerous as not checking at all (the same discipline
        # validate_work_package.check_gate_integrity already applies to
        # work-package manifests). Refuse the path rather than hashing
        # whatever it points at.
        try:
            target.resolve().relative_to(workspace)
        except ValueError:
            drifted.append(f"{rel}: gate_integrity path escapes the workspace")
            continue
        if rel not in recorded:
            drifted.append(f"{rel}: no recorded hash")
        elif not target.is_file():
            drifted.append(f"{rel}: missing")
        elif recorded[rel] != _sha256_file(target):
            drifted.append(f"{rel}: hash drift")
    if drifted:
        return "drifted", "; ".join(drifted), drifted
    return "pinned", f"{len(paths)} gate path(s) match the installed manifest", []


def _gate_integrity(
    workspace: Path,
    descriptor: dict | None,
    installation: dict,
    descriptor_state: str = "absent",
    descriptor_diagnostics: list[str] | None = None,
) -> dict:
    state, details, _problems = _gate_integrity_evaluate(
        workspace, descriptor, installation, descriptor_state, descriptor_diagnostics
    )
    return {"state": state, "details": details}


def _gate_integrity_findings(gate_integrity: dict, problems: list[str]) -> list[NormalizedFinding]:
    """check's installation/gate-integrity gate (chainlink #75): one finding
    per drifted or missing gate path, naming that path, or a single
    workspace-level finding when the verdict is `unknown`/`unpinned` and no
    individual path can be named. High severity: a workspace whose gate
    definitions are tampered with, missing, or unverifiable must never
    read as a clean bill of health."""
    if problems:
        return [
            NormalizedFinding(
                gate_id="gate-integrity",
                severity="high",
                subject=problem.split(": ", 1)[0],
                reason=problem,
                authority="mechanized-gate",
                provenance="scripts/project_state.py:_gate_integrity_findings",
            )
            for problem in problems
        ]
    return [
        NormalizedFinding(
            gate_id="gate-integrity",
            severity="high",
            subject="(workspace)",
            reason=gate_integrity["details"],
            authority="mechanized-gate",
            provenance="scripts/project_state.py:_gate_integrity_findings",
        )
    ]


def _normative_drift_records(workspace: Path) -> list[dict]:
    """The drift records behind check's policy-drift gate (chainlink #78),
    computed by ligature_install (which owns the registry of normative
    user-owned documents and the manifest's recorded hashes). Imported
    lazily to avoid the import cycle (`ligature_install` imports this module
    at load time) -- the same pattern `_descriptor_placeholder_findings`
    already uses. Any failure to compute yields no records rather than an
    exception, so a corrupt manifest degrades to honest-unknown instead of
    crashing the check run."""
    try:
        from ligature_install import normative_drift_records
    except ImportError:
        return []
    try:
        return normative_drift_records(workspace)
    except Exception:
        return []


def _policy_marker_records(workspace: Path) -> list[dict]:
    """The unfilled-marker records behind check's policy-version-marker
    gate (chainlink #113), computed by ligature_install (which owns the
    registry of normative user-owned documents and the marker convention
    both accept commands read). Lazily imported and exception-tolerant for
    the same two reasons as `_normative_drift_records` above: the import
    cycle, and a corrupt manifest degrading to honest-unknown rather than
    crashing the run."""
    try:
        from ligature_install import policy_marker_records
    except ImportError:
        return []
    try:
        return policy_marker_records(workspace)
    except Exception:
        return []


def _policy_marker_findings(records: list[dict]) -> list[NormalizedFinding]:
    """check's policy-version-marker gate (chainlink #113): one
    high-severity finding per normative user-owned document whose own
    `Policy version:` marker line cannot yield a policy_version.

    `init` installs the reliance policy as a template whose marker line is
    still the `<policy-name>@<major>.<minor>` placeholder, and both accept
    commands refuse such a document -- so a completely correct Stage 4.5
    sequence died at `accept-promotion` (before the human-ruling gate even
    ran), and `accept-policy`, the one command whose job is to accept this
    document, refused it too. High severity and blocking because it is not
    a quality signal but a hard stop in the pipeline: no promotion receipt
    can be minted, and this finding is what reports it at `check`/`status`
    time instead of forty-eight artifacts later. The remedy is a human
    checkpoint (`accept-policy --version`, named in the reason), which is
    why this is a finding and not a `next_action` the agent may perform.

    A missing document is deliberately absent here: that is
    `policy-drift`'s own signal (#78), and two findings for one defect
    would read as two problems."""
    findings: list[NormalizedFinding] = []
    for record in records:
        findings.append(
            NormalizedFinding(
                gate_id="policy-version-marker",
                severity="high",
                subject=record["path"],
                reason=(
                    f"{record['reason']} -- until it carries a version, `accept-promotion` refuses "
                    "the whole promotion (it reads this document to compute the receipt's "
                    "`policy_version`) and no Stage 4.5 receipt can be minted (chainlink #113)"
                ),
                authority="mechanized-gate",
                provenance="scripts/ligature_install.py:policy_marker_records",
            )
        )
    return findings


def _policy_drift_findings(records: list[dict]) -> list[NormalizedFinding]:
    """check's policy-drift gate (chainlink #78): one high-severity finding
    per normative user-owned document (the reliance policy) that is missing
    from the workspace or whose on-disk content differs from the reviewed
    hash the ownership manifest records. High severity, blocking: the
    reliance policy is the standing governance document Stage 3 boundary
    drafting applies its resolution rule from, so an unreviewed edit that
    inverts the rule it exists to enforce must never read as a clean bill
    of health. The finding names the accept path, so the fix is one
    command away."""
    findings: list[NormalizedFinding] = []
    for record in records:
        if record["state"] == "missing":
            reason = (
                f"normative user-owned document {record['path']} is missing from the workspace; "
                "restore it (or accept its removal deliberately) -- `ligature accept-policy "
                "--reviewer <name>` records a reviewed policy document"
            )
        else:
            reason = (
                f"normative user-owned document {record['path']} has drifted from its reviewed "
                f"content (recorded {record['recorded_hash']}, current {record['current_hash']}); "
                "review the change and record it with `ligature accept-policy --reviewer <name>` "
                "(chainlink #78)"
            )
        findings.append(
            NormalizedFinding(
                gate_id="policy-drift",
                severity="high",
                subject=record["path"],
                reason=reason,
                authority="mechanized-gate",
                provenance="scripts/ligature_install.py:normative_drift_records",
            )
        )
    return findings


def _descriptor_policy_path_findings(descriptor: dict | None, workspace: Path) -> list[NormalizedFinding]:
    """chainlink #78: the descriptor's
    `compatibility_policy.reliance_policy_path` was read by nothing -- a
    pointer that named a nonexistent file, or a path outside the project
    root, validated as `present-valid` and left `check` exit 0. The field
    is the project's own declaration of where its policy lives, so the
    validation is semantic (existence + containment), not schema: the
    schema stays a stable public contract, and `check` remains the detail
    surface. High severity: a workspace whose declared policy document is
    missing or unreachable cannot drift-check or promote against it."""
    if descriptor is None:
        return []
    compat = descriptor.get("compatibility_policy")
    if not isinstance(compat, dict):
        return []
    rel = compat.get("reliance_policy_path")
    if not isinstance(rel, str) or not rel:
        return []
    try:
        target = workspace / rel
        target.resolve().relative_to(workspace)
    except (ValueError, OSError):
        return [
            NormalizedFinding(
                gate_id="P0",
                severity="high",
                subject=str(rel),
                reason=(
                    f"compatibility_policy.reliance_policy_path {rel!r} resolves outside the "
                    "project root; fix the declaration to name the policy document inside the "
                    "workspace (chainlink #78)"
                ),
                authority="mechanized-gate",
                provenance="scripts/project_state.py:_descriptor_policy_path_findings",
            )
        ]
    if not target.is_file():
        return [
            NormalizedFinding(
                gate_id="P0",
                severity="high",
                subject=str(rel),
                reason=(
                    f"compatibility_policy.reliance_policy_path {rel!r} names a file that does "
                    "not exist in the workspace; restore the policy document or fix the "
                    "declaration (chainlink #78)"
                ),
                authority="mechanized-gate",
                provenance="scripts/project_state.py:_descriptor_policy_path_findings",
            )
        ]
    return []


# ---------------------------------------------------------------------------
# Artifact discovery + lifecycle
# ---------------------------------------------------------------------------
def _looks_like_work_package_manifest(data) -> bool:
    """Whether parsed ci/manifest/ content is a work-package manifest
    rather than one of the other, unrelated files that share the
    directory -- in particular the ownership manifest `ligature init`
    installs at ci/manifest/installation.json (chainlink #66, #72).

    Reuses gate_g14's discriminator so `status` and the closure gate
    cannot drift apart on what a work-package manifest is: a work-package
    manifest always carries at least one of the `work_package` or
    `definition_of_done` top-level keys, and the ownership manifest
    carries neither."""
    import gate_g14

    return gate_g14.looks_like_work_package_manifest(data)


def artifact_dirs(workspace: Path, descriptor: dict | None) -> list[tuple[str, str]]:
    """Every (workspace-relative directory, artifact-kind) the pipeline
    writes its own artifacts into, whether or not any artifact is in it
    yet.

    A directory is the pipeline's own even when it is empty -- `ci/manifest/`
    holding only the ownership manifest is still the directory the pipeline
    puts work-package manifests in, which is exactly what scripts/write_set.py
    needs to tell a hand-placed `ci/manifest/PROBE.json` from pipeline
    output (chainlink #103). Returns relative posix paths, so a caller
    comparing against a workspace-relative file path never has to resolve.
    """
    dirs: list[tuple[str, str]] = []
    if descriptor is not None:
        for crate in descriptor.get("crates", []):
            if not isinstance(crate, dict):
                continue
            crate_dir = crate.get("crate_dir")
            if not isinstance(crate_dir, str) or not crate_dir:
                continue
            base = f"{crate_dir.rstrip('/')}/specs"
            for dirname, kind in _CRATE_ARTIFACT_DIRS:
                dirs.append((f"{base}/{dirname}", kind))
    dirs.extend(_WORKSPACE_ARTIFACT_DIRS)
    return dirs


def _discover_artifact_files(workspace: Path, descriptor: dict | None) -> list[tuple[str, Path]]:
    found: list[tuple[str, Path]] = []

    def _walk(directory: Path, kind: str):
        if not directory.is_dir():
            return
        for path in sorted(directory.iterdir()):
            if not path.is_file():
                continue
            if path.suffix not in (".json", ".yaml", ".yml"):
                continue
            found.append((kind, path))

    if descriptor is not None:
        for crate in descriptor.get("crates", []):
            crate_dir = crate.get("crate_dir")
            if not crate_dir:
                continue
            specs = workspace / crate_dir / "specs"
            for dirname, kind in _CRATE_ARTIFACT_DIRS:
                _walk(specs / dirname, kind)

    closure = workspace / "specs" / "_closure"
    if closure.is_dir():
        for path in sorted(closure.iterdir()):
            if not path.is_file() or path.suffix not in (".json", ".yaml", ".yml"):
                continue
            kind = "degradation-record" if path.name.endswith(".degradation.json") else "closure"
            found.append((kind, path))

    _walk(workspace / "evidence", "evidence")
    _walk(workspace / "specs" / "_conflicts", "conflict-resolution")
    _walk(workspace / "specs" / "_gold_sets", "gold-set")
    _walk(workspace / "specs" / "_promotions", "promotion")
    _walk(workspace / "ci" / "results" / "c_static", "callsites")
    _walk(workspace / "ci" / "results" / "scope", "scope")
    # ci/manifest/ holds work-package manifests AND the ownership manifest
    # `ligature init` installs at ci/manifest/installation.json; only the
    # former are work-package artifacts. A file that parses but is
    # recognizably not a work-package manifest is skipped, while one that
    # cannot be parsed at all stays in the discovery set so status can
    # report it honestly as an invalid work-package (chainlink #66/#72).
    manifest_dir = workspace / "ci" / "manifest"
    if manifest_dir.is_dir():
        for path in sorted(manifest_dir.iterdir()):
            if not path.is_file() or path.suffix not in (".json", ".yaml", ".yml"):
                continue
            data = _load_data(path)
            if data is not None and not _looks_like_work_package_manifest(data):
                continue
            found.append(("work-package", path))
    return found


def _current_promotion_hash(kind: str, path: Path, data) -> str:
    """The hash a receipt would record for this artifact. Ordinary
    artifacts hash their bytes; a witness spec hashes its canonical
    promotion digest (render_hash excluded), exactly like
    generate_promotion_receipt does."""
    if kind == "witness" and isinstance(data, dict):
        try:
            from validate_witness import witness_promotion_digest

            return witness_promotion_digest(data)
        except Exception:
            pass
    return _sha256_file(path)


def _artifact_record(kind: str, path: Path, workspace: Path, promotions: dict) -> dict:
    data = _load_data(path)
    schema_ok = _schema_ok(kind, path, data)
    review_required = _ARTIFACT_KINDS[kind][1]
    rel = _rel(path, workspace)
    receipt = promotions.get(rel)
    promoted_hash = receipt["hash"] if receipt else None
    current_hash = _current_promotion_hash(kind, path, data)

    if receipt is not None:
        lifecycle = "promoted" if current_hash == promoted_hash else "stale-by-hash-drift"
    elif schema_ok is None or schema_ok is False:
        lifecycle = "invalid"
    elif review_required and not (isinstance(data, dict) and "review" in data):
        lifecycle = "draft"
    else:
        lifecycle = "validated"

    artifact_id_field = _ARTIFACT_KINDS[kind][2]
    artifact_id = None
    if isinstance(data, dict) and isinstance(data.get(artifact_id_field), str):
        artifact_id = data[artifact_id_field]
    if not artifact_id:
        artifact_id = path.stem

    record = {
        "artifact_id": artifact_id,
        "kind": _ARTIFACT_KIND_OUT.get(kind, kind),
        "path": rel,
        "content_hash": current_hash if lifecycle != "absent" else None,
        "lifecycle": lifecycle,
    }
    if lifecycle in ("promoted", "stale-by-hash-drift"):
        record["promoted_hash"] = promoted_hash
    return record


def _absent_artifact_record(rel: str) -> dict:
    return {
        "artifact_id": Path(rel).stem,
        "kind": _kind_from_path(rel),
        "path": rel,
        "content_hash": None,
        "lifecycle": "absent",
    }


def _kind_from_path(rel: str) -> str:
    parts = Path(rel).parts
    for part in parts:
        if part == "_boundaries":
            return "boundary"
        if part == "_interactions":
            return "interaction"
        if part == "_exemptions":
            return "exemption"
        if part == "_protocol_debt":
            return "protocol-debt"
        if part == "_bridges":
            return "bridge"
        if part == "_witnesses":
            return "witness"
        if part == "_closure":
            return "closure"
        if part == "_conflicts":
            return "conflict-resolution"
        if part == "_gold_sets":
            return "gold-set"
        if part == "_promotions":
            return "promotion"
        if part == "evidence":
            return "evidence"
    if "c_static" in parts:
        return "callsites"
    if "manifest" in parts:
        return "work-package"
    return "boundary"


def _artifacts(workspace: Path, descriptor: dict | None, promotions: dict) -> list[dict]:
    seen_paths: set[str] = set()
    records: list[dict] = []
    for kind, path in _discover_artifact_files(workspace, descriptor):
        rel = _rel(path, workspace)
        seen_paths.add(rel)
        records.append(_artifact_record(kind, path, workspace, promotions))
    # A receipt path that is no longer on disk is a recognized artifact
    # in lifecycle 'absent' -- the only way an absent artifact can be known.
    for rel in sorted(promotions):
        if rel in seen_paths:
            continue
        if not any(marker in Path(rel).parts for marker in (
            "_boundaries", "_interactions", "_exemptions", "_protocol_debt",
            "_bridges", "_witnesses", "_closure", "evidence",
        )):
            continue
        records.append(_absent_artifact_record(rel))
    records.sort(key=lambda r: (r["kind"], r["artifact_id"], r["path"]))
    return records


def _scope_reduction_obligation_map(scope_reductions: list[dict] | None) -> dict[str, dict]:
    """obligation id -> the active reduction whose region names it.

    First ledger entry wins, deterministically. A reduction that names only
    functions has no obligation id and therefore annotates no obligation
    row; it still appears in the cluster and top-level scope-reduction
    surfaces."""
    mapping: dict[str, dict] = {}
    for reduction in scope_reductions or []:
        for obligation in reduction.get("obligation_ids") or []:
            mapping.setdefault(str(obligation), reduction)
    return mapping


def _obligation_scope_reduction(reduction: dict) -> dict:
    """The compact scope-reduced marker carried on one obligation row.

    It names the reduction id, verifier, pinned tool version and capability
    gap exactly as the ledger recorded them; it is deliberately not an
    assurance dimension and never makes an obligation count as achieved."""
    return {
        "reduction_id": reduction["reduction_id"],
        "cluster": reduction["cluster"],
        "work_package": reduction["work_package"],
        "verifier": reduction["verifier"],
        "tool_version": reduction["tool_version"],
        "capability_gap": reduction["capability_gap"],
    }


# ---------------------------------------------------------------------------
# Obligations (required from interaction reliances, achieved from reports)
# ---------------------------------------------------------------------------
def _obligations(
    workspace: Path,
    descriptor: dict | None,
    *,
    scope_reductions: list[dict] | None = None,
) -> list[dict]:
    required: dict[str, set[str]] = {}
    achieved: dict[str, dict[str, str]] = {}
    declared_domains: dict[str, dict] = {}
    reduced_by = _scope_reduction_obligation_map(scope_reductions)

    if descriptor is not None:
        for crate in descriptor.get("crates", []):
            crate_dir = crate.get("crate_dir")
            if not crate_dir:
                continue
            interactions = workspace / crate_dir / "specs" / "_interactions"
            if not interactions.is_dir():
                continue
            for path in sorted(interactions.glob("*.json")):
                data = _read_json(path)
                if not isinstance(data, dict):
                    continue
                for reliance in data.get("reliances", []) or []:
                    if not isinstance(reliance, dict):
                        continue
                    obligation_id = reliance.get("obligation_id")
                    assurance = reliance.get("required_assurance")
                    if not isinstance(obligation_id, str) or not isinstance(assurance, dict):
                        continue
                    dims = assurance.get("accepted_evidence_kinds") or []
                    bucket = required.setdefault(obligation_id, set())
                    for dim in dims:
                        if isinstance(dim, str):
                            bucket.add(dim)

    # Achieved assurance records live in a work package's report.emit file.
    manifests_dir = workspace / "ci" / "manifest"
    report_paths: list[Path] = []
    if manifests_dir.is_dir():
        for manifest_path in sorted(manifests_dir.iterdir()):
            if manifest_path.suffix not in (".json", ".yaml", ".yml"):
                continue
            manifest = _load_data(manifest_path)
            if not isinstance(manifest, dict):
                continue
            if not _looks_like_work_package_manifest(manifest):
                continue
            emit = (manifest.get("report") or {}).get("emit")
            if isinstance(emit, str):
                report_paths.append(workspace / emit)
    for report_path in report_paths:
        report = _read_json(report_path)
        if not isinstance(report, dict):
            continue
        for entry in report.get("obligation_records", []) or []:
            if not isinstance(entry, dict):
                continue
            obligation_id = entry.get("obligation_id")
            record = entry.get("record")
            if not isinstance(obligation_id, str) or not isinstance(record, dict):
                continue
            evidence = record.get("evidence") or {}
            support = record.get("support") or {}
            dim = evidence.get("kind")
            if not isinstance(dim, str):
                continue
            status = "achieved" if support.get("status") == "supported" else "missing"
            achieved.setdefault(obligation_id, {})[dim] = status
            # chainlink #248: a Verus input domain is a human declaration,
            # never a verifier-derived fact. Report it with the provenance the
            # record carries so status cannot present it as machine-checked
            # coverage. A legacy record without the marker reports null
            # provenance; G14 flags it for re-recording. A non-supported
            # record has no achieved domain to report at all.
            scope = evidence.get("scope") or {}
            if (
                support.get("status") == "supported"
                and evidence.get("verifier") == "verus"
                and isinstance(scope, dict)
                and isinstance(scope.get("input_domain"), str)
            ):
                recorded_provenance = scope.get("input_domain_provenance")
                declared_domains[obligation_id] = {
                    "value": scope["input_domain"],
                    "provenance": (
                        recorded_provenance
                        if isinstance(recorded_provenance, str)
                        else None
                    ),
                    "declared_by": (
                        scope.get("input_domain_declared_by")
                        if isinstance(scope.get("input_domain_declared_by"), str)
                        else None
                    ),
                    "sha256": (
                        scope.get("input_domain_sha256")
                        if isinstance(scope.get("input_domain_sha256"), str)
                        else None
                    ),
                }

    obligations: list[dict] = []
    for obligation_id in sorted(set(required) | set(achieved) | set(reduced_by)):
        req_dims = sorted(required.get(obligation_id, set()))
        ach = achieved.get(obligation_id, {})
        reduction = reduced_by.get(obligation_id)
        required_assurance = []
        achieved_assurance = []
        for dim in req_dims:
            if reduction is not None:
                # chainlink #240: a region is never covered. The dimension is
                # reported as scope-reduced, not achieved, even when a stale
                # report on disk still carries a supported record.
                required_assurance.append(
                    {"dimension": dim, "status": "scope-reduced"}
                )
                continue
            status = ach.get(dim, "missing")
            required_assurance.append({"dimension": dim, "status": status})
            if status == "achieved":
                achieved_assurance.append({"dimension": dim, "status": "achieved"})
        if reduction is None:
            # achieved dimensions with no declared requirement are still real
            for dim, status in sorted(ach.items()):
                if dim not in req_dims:
                    achieved_assurance.append({"dimension": dim, "status": status})
        entry = {
            "obligation_id": obligation_id,
            "required_assurance": required_assurance,
            "achieved_assurance": achieved_assurance,
        }
        if obligation_id in declared_domains and reduction is None:
            entry["declared_input_domain"] = declared_domains[obligation_id]
        if reduction is not None:
            entry["scope_reduced"] = _obligation_scope_reduction(reduction)
        obligations.append(entry)
    return obligations


# ---------------------------------------------------------------------------
# Clusters
# ---------------------------------------------------------------------------
def _closure_profiles(workspace: Path) -> list[Path]:
    closure = workspace / "specs" / "_closure"
    if not closure.is_dir():
        return []
    return [
        p
        for p in sorted(closure.iterdir())
        if p.is_file()
        and p.suffix in (".json", ".yaml", ".yml")
        and not p.name.endswith(".degradation.json")
    ]


def _clusters(
    workspace: Path,
    descriptor: dict | None,
    *,
    gate_outcomes: list[object] | None = None,
    scope_reductions: list[dict] | None = None,
) -> list[dict]:
    profiles = _closure_profiles(workspace)
    if not profiles:
        return []
    # chainlink #101: a degradation RECORD is read only through
    # validate_closure.load_degradation_records() -- chainlink #99's one
    # validated discovery-and-validation path, and the same one gate-g14
    # consumes (chainlink #100). `_clusters` used to open
    # `<cluster>.degradation.json` beside the profile and take whatever
    # parsed, so `ligature status` reported limitations, and a `degraded`
    # state, that `validate-closure` failed at 1 and gate-g14 refused to
    # release on. `records.valid` is the only source of an accepted
    # record: a refused one is not a weaker limitation but none at all,
    # and the reason it was refused is already reported by the two
    # commands that do the refusing (`validate-closure` runs in
    # _run_standalone_validators, gate-g14 in _run_gates), so nothing is
    # lost by not repeating it as a limitation here.
    records = load_degradation_records(workspace)
    outcomes: dict[str, object] = {
        getattr(outcome, "cluster"): outcome
        for outcome in (gate_outcomes or [])
        if isinstance(getattr(outcome, "cluster", None), str)
    }
    if gate_outcomes is None and descriptor is not None:
        try:
            import gate_g14

            cluster_outcomes, _ = gate_g14.gate_workspace(
                workspace, descriptor, revalidate_kani=False
            )
            outcomes = {o.cluster: o for o in cluster_outcomes}
        except Exception:
            outcomes = {}
    result = []
    for path in profiles:
        data = _read_json(path)
        cluster = None
        closure_kind = "unknown"
        if isinstance(data, dict):
            cluster = data.get("cluster")
            closure_kind = data.get("closure_kind", "unknown")
        if not isinstance(cluster, str):
            cluster = path.stem
        # `None` here means either "this cluster declares no degradation"
        # or "the one it declares may not be acted on" -- both report no
        # accepted degradation, and `records.invalid` (consumed by the
        # validators above) is what tells the two apart. Only a cluster's
        # own gate outcome can still move it off `unknown`.
        degradation = records.record_for(cluster)
        outcome = outcomes.get(cluster)
        reduction_views: list[dict] = []
        outcome_reductions = (
            getattr(outcome, "scope_reductions", None) if outcome is not None else None
        )
        if outcome_reductions:
            reduction_views = [
                {**dict(item), "applies_to_cluster": cluster}
                for item in outcome_reductions
            ]
        else:
            reduction_views = [
                {
                    **scope_reduction.describe_reduction(reduction),
                    "applies_to_cluster": cluster,
                }
                for reduction in (scope_reductions or [])
                if reduction.get("cluster") == cluster
            ]
        if outcome is not None:
            state = getattr(outcome, "status", "unknown")
        elif degradation is not None:
            state = "degraded"
        else:
            state = "unknown"
        if reduction_views:
            # chainlink #240: a cluster with an active unverifiable region is
            # never fully closed. The gate already made this decision when
            # it ran; this fallback only matters when an outcome was not
            # available, and it fails closed the same way.
            if state == "closes":
                state = "degraded" if degradation is not None else "blocked"
            elif state == "unknown":
                state = "degraded" if degradation is not None else "blocked"
        limitations: list[str] = []
        if degradation is not None:
            # #99 guarantees `failed_conditions` on a valid record is an
            # array of condition-key strings, so this iteration reads
            # condition names. It used to read whatever sat on disk: a
            # record whose failed_conditions was the string
            # "single_verifier_system" became one limitation per letter.
            limitations = [str(c) for c in degradation.get("failed_conditions") or []]
        if not limitations and outcome is not None:
            for finding in getattr(outcome, "findings", []) or []:
                condition = getattr(finding, "condition", None)
                # chainlink #93: an info note tagged with a condition is
                # a REPORTED state, not a limitation -- CG3's own
                # `VERIFIED from artifact data` note used to be listed
                # under `limitations=` by a cluster the same output
                # called closed. Only findings that still limit the
                # cluster (error/degraded) count; a degradation record's
                # own failed_conditions, above, already lists the
                # accepted ones.
                if condition and getattr(finding, "severity", "error") != "info":
                    limitations.append(str(condition))
        scope = getattr(outcome, "callsite_scope", None) if outcome is not None else None
        entry = {
            "cluster": cluster,
            "closure_kind": closure_kind,
            "state": state,
            "limitations": limitations,
        }
        if reduction_views:
            reduced_obligations = sorted({
                str(obligation)
                for reduction in reduction_views
                for obligation in reduction.get("obligation_ids") or []
            })
            reduced_functions = sorted({
                str(function)
                for reduction in reduction_views
                for function in reduction.get("functions") or []
            })
            entry["scope_reductions"] = reduction_views
            entry["scope_reduced"] = {
                "obligations": reduced_obligations,
                "functions": reduced_functions,
                "count": len(reduced_obligations) + len(reduced_functions),
            }
        if isinstance(scope, dict):
            observations = [
                observation
                for observation in scope.get("observations") or []
                if isinstance(observation, dict)
            ]
            entry["callsite_scope"] = {
                "state": scope.get("state", "absent"),
                "result": scope.get("result"),
                "counts": dict(scope.get("counts") or {}),
                "uncertainty": list(scope.get("uncertainty") or []),
                "in_scope_callers": sorted({
                    str(observation.get("caller"))
                    for observation in observations
                    if observation.get("classification") == "reachable"
                }),
                "excluded_callers": sorted({
                    str(observation.get("caller"))
                    for observation in observations
                    if observation.get("classification") == "outside"
                }),
                "indeterminate_callers": sorted({
                    str(observation.get("caller"))
                    for observation in observations
                    if observation.get("classification") == "indeterminate"
                }),
            }
        result.append(entry)
    result.sort(key=lambda c: c["cluster"])
    return result


# ---------------------------------------------------------------------------
# Generated (observation-only) data
# ---------------------------------------------------------------------------
def _observations(workspace: Path, descriptor: dict | None) -> dict:
    summaries = []
    if descriptor is not None:
        for crate in descriptor.get("crates", []):
            crate_dir = crate.get("crate_dir")
            if not crate_dir:
                continue
            witnesses = workspace / crate_dir / "specs" / "_witnesses"
            if not witnesses.is_dir():
                continue
            for path in sorted(witnesses.glob("*.json")):
                data = _read_json(path)
                if not isinstance(data, dict):
                    continue
                wid = data.get("witness_id", path.stem)
                declared = (data.get("determinism") or {}).get("class") if isinstance(
                    data.get("determinism"), dict
                ) else data.get("determinism")
                determinism = declared if declared in ("deterministic", "nondeterministic") else "unknown"
                summaries.append(
                    {"witness_id": str(wid), "determinism": determinism, "degeneracy": "unknown"}
                )
    summaries.sort(key=lambda s: s["witness_id"])
    generated_at = None
    ledger = _read_json(workspace / "ci" / "results" / "feature_ledger.json")
    if isinstance(ledger, dict):
        value = ledger.get("generated_at")
        if isinstance(value, str):
            generated_at = value
    return {"witness_summaries": summaries, "feature_ledger_generated_at": generated_at}


# ---------------------------------------------------------------------------
# Findings / gate runs
# ---------------------------------------------------------------------------
@dataclass
class NormalizedFinding:
    gate_id: str
    severity: str
    subject: str
    reason: str
    authority: str
    provenance: str
    condition: str | None = None

    def as_dict(self) -> dict:
        reason = self.reason
        if self.condition:
            reason = f"[{self.condition}] {reason}"
        dedup = _sha256_text(f"{self.gate_id}|{self.subject}|{reason}")[7:39]
        return {
            "dedup_key": dedup,
            "gate_id": self.gate_id,
            "severity": self.severity,
            "subject": self.subject or "(workspace)",
            "reason": reason,
            "authority": self.authority,
            "provenance": self.provenance,
        }


def _normalize_finding(finding, gate_id: str, provenance: str, authority: str = "mechanized-gate") -> NormalizedFinding:
    subject = getattr(finding, "subject", None) or getattr(finding, "path", "")
    severity = _SEVERITY_MAP.get(str(getattr(finding, "severity", "error")), "medium")
    reason = str(getattr(finding, "reason", ""))
    raw_severity = str(getattr(finding, "severity", ""))
    if severity == "medium" and raw_severity == "decision":
        authority = "human-decision-pending"
    # An otherwise well-formed artifact that merely lacks a top-level
    # `review` block is a legitimate Stage 0/3 draft, not a mechanized
    # failure -- the strict G1a validator sees it as a required-property
    # error, but the honest framing is "a human checkpoint is pending"
    # (approve it or discard it), which is exit code 3, not a blocking
    # finding. Match the exact jsonschema message, not a substring: a
    # `review` block that is present but malformed (e.g. a missing
    # `reviewer`) must stay a real blocking schema error.
    if reason == "'review' is a required property":
        authority = "human-decision-pending"
        severity = "medium"
    return NormalizedFinding(
        gate_id=gate_id,
        severity=severity,
        subject=str(subject),
        reason=str(getattr(finding, "reason", "")),
        authority=authority,
        provenance=provenance,
        condition=getattr(finding, "condition", None),
    )


@dataclass
class Analysis:
    workspace: Path
    descriptor: dict | None
    descriptor_state: str
    descriptor_error: str | None
    artifacts: list[dict]
    obligations: list[dict]
    clusters: list[dict]
    findings: list[NormalizedFinding]
    gate_runs: list[dict]
    installation: dict
    gate_integrity: dict
    write_set: dict
    observations: dict
    conditions: set[str] = field(default_factory=set)
    descriptor_diagnostics: list[str] = field(default_factory=list)
    pending_evidence_drafts: list[Path] = field(default_factory=list)
    missing_crate_roots: list[str] = field(default_factory=list)
    scope_reductions: list[dict] = field(default_factory=list)
    issue: int | None = None
    work_package_stage: dict | None = None

    @property
    def descriptor_rel(self) -> str:
        return "project-descriptor.json"


_VALIDATE_MODULES = (
    ("validate_boundary_contracts", "G1a/G1b/G2+ boundary contracts"),
    ("validate_interaction", "G1a/G1b + eligibility interactions"),
    ("validate_exemption", "G1a/G1b exemptions"),
    ("validate_protocol_debt", "G1a/G1b protocol debt"),
    ("validate_bridge", "G1a/G1b/G2 bridges"),
    ("validate_evidence", "G1a/G1b evidence"),
    ("validate_conflict_resolution", "G1a/G1b/G11 conflicts"),
    ("validate_callsites", "G1a/G1b C_static reports"),
    ("validate_witness", "G1a/G1b/G2 witnesses"),
    ("validate_gold_set", "G1a/G1b gold sets"),
    ("validate_closure", "G1a/G1b/G17 closure"),
)


def _validate_boundaries_with_descriptor(
    workspace: Path, descriptor: dict | None
) -> list[NormalizedFinding]:
    """Run validate_boundary_contracts with the descriptor's own
    crates[].specs_search_root (chainlink #81).

    Mirrors cmd_validate's own per-crate iteration: each crate's boundaries
    are scanned under that crate's crate_dir and its callee_guarantees ids
    are resolved against that crate's specs_search_root -- the same
    per-crate resolution cmd_validate_interaction and cmd_validate_bridge
    already apply. Without a descriptor (absent/invalid/unreadable) the scan
    falls back to the unanchored workspace-wide walk with no search root,
    so the applies_to check degrades to its info-severity "unverifiable"
    finding exactly as before (a missing descriptor is not a boundary-
    contract defect, and every other command already reports it)."""
    import validate_boundary_contracts

    if descriptor is None:
        try:
            raw = validate_boundary_contracts.validate(workspace)
        except FileNotFoundError:
            return []
        return [
            _normalize_finding(
                f,
                str(getattr(f, "gate", "") or "G1a/G1b/G2+"),
                "scripts/validate_boundary_contracts.py:validate",
            )
            for f in raw
        ]

    findings: list[NormalizedFinding] = []
    for crate in descriptor.get("crates", []):
        crate_dir = crate.get("crate_dir")
        specs_root = crate.get("specs_search_root")
        if not crate_dir or not specs_root:
            continue
        try:
            raw = validate_boundary_contracts.validate(
                workspace / crate_dir, workspace / specs_root, workspace
            )
        except FileNotFoundError:
            continue
        findings.extend(
            _normalize_finding(
                f,
                str(getattr(f, "gate", "") or "G1a/G1b/G2+"),
                "scripts/validate_boundary_contracts.py:validate",
            )
            for f in raw
        )
    return findings


def _validate_interactions_with_descriptor(
    workspace: Path, descriptor: dict | None
) -> list[NormalizedFinding]:
    """Pass project ownership policy into the interaction scan when available."""
    import validate_interaction

    try:
        raw = validate_interaction.validate(
            workspace, descriptor=descriptor, workspace_root=workspace if descriptor is not None else None
        )
    except FileNotFoundError:
        return []
    return [
        _normalize_finding(
            finding, str(getattr(finding, "gate", "") or "G1a/G1b"),
            "scripts/validate_interaction.py:validate",
        )
        for finding in raw
    ]


def _validate_witnesses_with_descriptor(
    workspace: Path, descriptor: dict | None
) -> list[NormalizedFinding]:
    """Run witness G2 against each crate's declared concept search root.

    The standalone witness validator has no project descriptor and therefore
    cannot choose a root. `status` and `check` do have one; forwarding it here
    keeps their cross-reference behavior aligned with `validate-witness` and
    prevents an omitted descriptor argument from degrading every query check
    to an informational no-root result.
    """
    import validate_witness

    if descriptor is None:
        try:
            raw = validate_witness.validate(workspace)
        except FileNotFoundError:
            return []
        return [
            _normalize_finding(
                finding, str(getattr(finding, "gate", "") or "G1a/G1b/G2"),
                "scripts/validate_witness.py:validate",
            )
            for finding in raw
        ]

    findings: list[NormalizedFinding] = []
    for crate in descriptor.get("crates", []):
        crate_dir = crate.get("crate_dir")
        specs_root = crate.get("specs_search_root")
        if not crate_dir or not specs_root:
            continue
        try:
            raw = validate_witness.validate_crate(
                workspace / crate_dir,
                validate_witness.witness_dir_for(crate, workspace),
                workspace / specs_root,
                workspace,
            )
        except FileNotFoundError:
            continue
        findings.extend(
            _normalize_finding(
                finding, str(getattr(finding, "gate", "") or "G1a/G1b/G2"),
                "scripts/validate_witness.py:validate_crate",
            )
            for finding in raw
        )
    return findings


def _run_standalone_validators(workspace: Path, descriptor: dict | None = None) -> list[NormalizedFinding]:
    findings: list[NormalizedFinding] = []
    for module_name, _ in _VALIDATE_MODULES:
        if module_name == "validate_boundary_contracts":
            # chainlink #81: G2+'s applies_to check needs the descriptor's
            # crates[].specs_search_root; pass it per-crate, the same way
            # cmd_validate/cmd_validate_interaction/cmd_validate_bridge do.
            findings.extend(_validate_boundaries_with_descriptor(workspace, descriptor))
            continue
        if module_name == "validate_interaction":
            findings.extend(_validate_interactions_with_descriptor(workspace, descriptor))
            continue
        if module_name == "validate_witness":
            findings.extend(_validate_witnesses_with_descriptor(workspace, descriptor))
            continue
        try:
            module = __import__(module_name)
        except Exception:
            continue
        func = getattr(module, "validate", None)
        if func is None:
            continue
        try:
            raw = func(workspace)
        except FileNotFoundError:
            continue
        except Exception:
            continue
        for finding in raw:
            gate_id = str(getattr(finding, "gate", "") or module_name.replace("validate_", "").upper())
            findings.append(
                _normalize_finding(finding, gate_id, f"scripts/{module_name}.py:validate")
            )
    # chainlink #59's G21 gate is workspace-level, not per-artifact, so it is
    # not one of the module `validate()` entry points above; surface it here
    # too so `check` (the loop driver) reports missing/ambiguous/
    # hash-disagreeing/dangling assumption-registry references.
    try:
        import assumption_registry

        for finding in assumption_registry.check_assumption_registry(workspace):
            findings.append(
                _normalize_finding(
                    finding, finding.gate, "scripts/assumption_registry.py:check_assumption_registry"
                )
            )
    except Exception:
        pass
    return findings


def _descriptor_placeholder_findings(
    descriptor: dict | None, descriptor_state: str, descriptor_path: Path
) -> list[NormalizedFinding]:
    """A descriptor that is still the Stage P0 template `init` wrote is a
    real, mechanized fact with a human-only resolution, so it is reported
    as a finding rather than folded into the installation report's
    managed-file vocabulary (which classifies product-owned files, not a
    user-owned file nobody has edited yet). `ligature_install` owns the
    example fixtures and `_render_descriptor`, so the comparison lives
    there and is imported lazily to avoid the import cycle (`ligature_install`
    imports this module at load time) -- chainlink #67."""
    if descriptor is None or descriptor_state != "present-valid":
        return []
    try:
        from ligature_install import descriptor_placeholder_fields
    except ImportError:
        return []
    fields = descriptor_placeholder_fields(descriptor)
    if not fields:
        return []
    replace_only = [field for field in fields if field in {"review.reviewer", "port_source.repository"}]
    reviewable = [field for field in fields if field not in replace_only]
    details = []
    if replace_only:
        details.append("replace sentinel value(s): " + ", ".join(replace_only))
    if reviewable:
        details.append(
            "replace or explicitly accept unchanged value(s): " + ", ".join(reviewable)
            + "; use `ligature accept-fixture-value --path <field> --reviewer <name>` "
            "to record a hash-bound human decision"
        )
    return [
        NormalizedFinding(
            gate_id="P0",
            severity="high",
            subject=str(descriptor_path),
            reason=(
                "project descriptor retains shipped example-fixture value(s): "
                + "; ".join(details)
                + " before running any stage (chainlink #67/#145)"
            ),
            authority="human-decision-pending",
            provenance="scripts/ligature_install.py:descriptor_placeholder_fields",
        )
    ]


def _descriptor_invalid_findings(
    descriptor_state: str, descriptor_diagnostics: list[str], descriptor_path: Path
) -> list[NormalizedFinding]:
    """A descriptor that fails schema or workspace-semantic validation is
    a user-fixable input error, so the command names the offending property
    or crate root -- JSON path, what was
    wrong, and the permitted alternatives -- instead of reporting an
    empty findings list next to `conditions: [invalid_input]`, and
    `status` carries it as an open finding (chainlink #73).

    The finding is mechanized (the schema validator is a deterministic,
    recomputed fact) even though only a human can fix it; the matching
    next_action is the human-decision kind, since no CLI command can
    repair a descriptor."""
    if descriptor_state != "present-invalid":
        return []
    diagnostics = [line for line in descriptor_diagnostics if line]
    if not diagnostics:
        return []
    return [
        NormalizedFinding(
            gate_id="P0",
            severity="high",
            subject=str(descriptor_path),
            reason=(
                "project descriptor is invalid: "
                + "; ".join(diagnostics)
                + " (chainlink #73)"
            ),
            authority="mechanized-gate",
            provenance="scripts/project_descriptor.py:descriptor_validation",
        )
    ]


def _has_c_static(workspace: Path) -> bool:
    directory = workspace / "ci" / "results" / "c_static"
    return directory.is_dir() and any(directory.glob("*.json"))


def _has_work_package_manifest(workspace: Path) -> bool:
    """Whether `ci/manifest/` holds a work-package manifest.

    The ownership manifest `installation.json` shares this directory and is
    never a work package (chainlink #66/#72), so it is excluded by name. Any
    other JSON/YAML file is a manifest candidate: a parseable non-manifest is
    skipped exactly like artifact discovery skips it, while an unreadable
    candidate counts as present -- "there is a manifest here, but it is
    broken" must not be reported as "Stage 7 never started".
    """
    directory = workspace / "ci" / "manifest"
    if not directory.is_dir():
        return False
    for path in sorted(directory.iterdir()):
        if not path.is_file() or path.suffix not in (".json", ".yaml", ".yml"):
            continue
        if path.name == "installation.json":
            continue
        data = _load_data(path)
        if data is None:
            return True
        if isinstance(data, dict) and _looks_like_work_package_manifest(data):
            return True
    return False


def _verifier_output_evidence(workspace: Path, descriptor: dict) -> list[str]:
    """Describe verifier output files that already exist under a crate root.

    Read-only and deliberately heuristic: Ligature does not own a verifier's
    output layout, so the test is "a JSON report under a directory named for
    verification, or a JSON file whose own name names a verifier/proof". A
    proof file left by Creusot, a Verus result, or a Kani record is enough
    evidence that verification work exists; no file contents are trusted as
    assurance here.
    """
    roots: list[str] = []
    for crate in descriptor.get("crates", []):
        crate_dir = crate.get("crate_dir") if isinstance(crate, dict) else None
        if isinstance(crate_dir, str) and crate_dir:
            roots.append(crate_dir)
    for toolchain in descriptor.get("toolchains", []) or []:
        if not isinstance(toolchain, dict):
            continue
        project_root = toolchain.get("project_root")
        if isinstance(project_root, str) and project_root:
            roots.append(project_root)

    evidence: list[str] = []
    seen_roots: set[str] = set()
    for root in sorted(set(roots)):
        if root in seen_roots:
            continue
        seen_roots.add(root)
        base = workspace / root
        try:
            base.resolve().relative_to(workspace.resolve())
        except (ValueError, OSError):
            continue
        if not base.is_dir():
            continue

        counts: dict[str, int] = {}
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(
                name for name in dirnames if name not in _VERIFIER_SCAN_SKIP_DIRS
            )
            current = Path(dirpath)
            try:
                relative_parts = current.relative_to(base).parts
            except ValueError:
                continue
            in_verifier_dir = any(
                part.lower() in _VERIFIER_OUTPUT_DIR_NAMES for part in relative_parts
            )
            for name in filenames:
                lower = name.lower()
                if not lower.endswith((".json", ".jsonl")):
                    continue
                if not (
                    in_verifier_dir
                    or any(token in lower for token in _VERIFIER_OUTPUT_NAME_TOKENS)
                ):
                    continue
                try:
                    key = current.relative_to(workspace).as_posix()
                except ValueError:
                    key = _rel(current, workspace)
                counts[key] = counts.get(key, 0) + 1
        for path in sorted(counts):
            evidence.append(
                f"verifier output files exist under {path} ({counts[path]} JSON file(s))"
            )
    # Keep the report readable even on a large workspace; the point is that
    # verification output was found, not an exhaustive listing.
    if len(evidence) > 3:
        remaining = len(evidence) - 3
        evidence = evidence[:3] + [f"and {remaining} more verifier output location(s)"]
    return evidence


def _stage_7_evidence(workspace: Path, descriptor: dict) -> list[str]:
    """Evidence that the project has advanced far enough that Stage 7 is the
    missing step -- beyond a merely initialized workspace with no work done.

    Toolchain selections and real verifier output are the pilot's own
    signature (crates + toolchains + proofs, no work package). C_static and
    bridge-check results are Stage 8A work, which cannot legitimately precede
    a work package; a promotion receipt means Stage 4.5 is done and the
    manifest is next. A bare `crates[]` declaration is deliberately not
    enough -- every valid descriptor has one, including `init`'s untouched
    template -- and neither are ordinary unapproved drafts: a project at
    Stage 3 is not "Stage 7 not started" in the sense this finding reports,
    and its own pending-decision findings already say what to do next.
    """
    evidence: list[str] = []
    toolchains = descriptor.get("toolchains") or []
    if isinstance(toolchains, list) and toolchains:
        evidence.append(f"the descriptor declares {len(toolchains)} toolchain selection(s)")
    evidence.extend(_verifier_output_evidence(workspace, descriptor))
    promotions = workspace / "specs" / "_promotions"
    if promotions.is_dir():
        receipts = sorted(
            path
            for path in promotions.iterdir()
            if path.is_file() and path.suffix in (".json", ".yaml", ".yml")
        )
        if receipts:
            evidence.append(
                f"{len(receipts)} promotion receipt(s) exist under specs/_promotions"
            )
    if _has_c_static(workspace):
        evidence.append("C_static reports exist under ci/results/c_static")
    if _has_bridge_checks(workspace):
        evidence.append("bridge-check results exist under ci/results/bridge_checks")
    return evidence


def _work_package_stage(
    workspace: Path, descriptor: dict | None, artifacts: list[dict] | None = None
) -> dict | None:
    """The not-yet-started Stage 7 position, or None when it does not apply.

    The finding this drives exists because a workspace with real verification
    output and no `ci/manifest/WP-*.json` used to produce `status`/`check`
    output indistinguishable from a finished project. The returned detail
    names the stage, the missing artifact, the evidence, and the sanctioned
    sequence -- not a bare "not applicable".

    chainlink #235: "past a blank workspace" is not the same as "ready for
    Stage 7".  A pilot with verifier output but no boundary, interaction,
    closure profile, or promotion receipt file at all cannot reach
    `generate-work-package` -- it validates those Stage 3-6 inputs before
    the Stage 7 grant.  In that state the detail and next action name the
    Stage 3-6 prerequisite first, and `status` says "No Stage 3
    artifacts", never "Stage 7 not started".
    """
    if descriptor is None or _has_work_package_manifest(workspace):
        return None
    evidence = _stage_7_evidence(workspace, descriptor)
    if not evidence:
        return None
    if not stage_3_6_artifacts(artifacts or []):
        action = stage_3_6_next_action()
        detail = action["description"]
        if evidence:
            detail += " Workspace evidence: " + "; ".join(evidence) + "."
        return {
            "stage": "3-6",
            "state": "prerequisite-missing",
            "missing": action["missing"],
            "evidence": evidence,
            "detail": detail,
            "next_action": action,
        }
    detail = (
        "Stage 7 not started: no ci/manifest/WP-*.json; "
        + "; ".join(evidence)
        + "; next: draft plan -> authorize-write -> generate-work-package "
        "(`ligature authorize-write --issue <N> --path ci/manifest/<WP>.json --op write "
        "--issuer <human>` then `ligature generate-work-package --plan <plan> --issue <N> "
        "--toolchain <value> --target <triple>`)."
    )
    action = make_next_action(
        kind="human-decision",
        description=(
            f"{detail} The Stage 7 plan is drafted by the operator or LLM side; no CLI "
            "command can invent it, and `authorize-write` is a human checkpoint, so check "
            "cannot automate this step."
        ),
        missing="ci/manifest/WP-*.json",
        supplied_by="human",
        command=None,
        prerequisite=[
            make_prerequisite(
                missing="a Stage 7 plan",
                supplied_by="human",
                command=None,
            ),
            make_prerequisite(
                missing="an issue-scoped exact-path write grant",
                supplied_by="human",
                command=(
                    "ligature authorize-write --issue <N> --path "
                    "ci/manifest/<WP>.json --op write --issuer <human>"
                ),
            ),
        ],
    )
    return {
        "stage": "7",
        "state": "not-started",
        "missing": "ci/manifest/WP-*.json",
        "evidence": evidence,
        "detail": detail,
        "next_action": action,
    }


def _work_package_stage_finding(stage: dict) -> NormalizedFinding:
    return NormalizedFinding(
        gate_id=STAGE_7_GATE_ID,
        severity="medium",
        subject="ci/manifest",
        reason=stage["detail"],
        authority="mechanized-gate",
        provenance="scripts/project_state.py:_work_package_stage",
    )


def _missing_crate_roots(workspace: Path, descriptor: dict | None) -> list[str]:
    """Return descriptor-declared crate roots that are not directories.

    `extract-c-static` resolves each declared crate root before scanning, so
    recommending it before a missing root is created produces a command that
    cannot run. Keep the check read-only and report paths in descriptor order.
    """
    if descriptor is None:
        return []
    missing = []
    for crate in descriptor.get("crates", []):
        crate_dir = crate.get("crate_dir") if isinstance(crate, dict) else None
        if isinstance(crate_dir, str) and crate_dir and not (workspace / crate_dir).is_dir():
            missing.append(crate_dir)
    return missing


def _has_bridges(workspace: Path, descriptor: dict | None) -> bool:
    return _any_artifact_file(workspace, descriptor, "_bridges")


def _has_bridge_checks(workspace: Path) -> bool:
    directory = workspace / "ci" / "results" / "bridge_checks"
    return directory.is_dir() and any(directory.glob("*.json"))


def _has_witnesses(workspace: Path, descriptor: dict | None) -> bool:
    return _any_artifact_file(workspace, descriptor, "_witnesses")


def _any_artifact_file(workspace: Path, descriptor: dict | None, dirname: str) -> bool:
    if descriptor is not None:
        for crate in descriptor.get("crates", []):
            crate_dir = crate.get("crate_dir")
            if crate_dir and (workspace / crate_dir / "specs" / dirname).is_dir():
                if any((workspace / crate_dir / "specs" / dirname).glob("*.json")):
                    return True
    return False


def _not_reached_reason(base_reason: str, stage: dict) -> str:
    """A gate whose prerequisite artifacts cannot exist yet is `skipped`,
    not `not-applicable` (chainlink #208): the distinction is what stops a
    report with no work package from reading as "these gates do not apply to
    this project" when the truth is "Stage 7 has not started"."""
    missing = stage.get("missing") or "ci/manifest/WP-*.json"
    return (
        f"not yet reached: {base_reason}; {missing} is absent, so Stage 7 "
        "has not started and this gate is downstream of an unfrozen write set"
    )


def _record_unrun_gate(
    runs: list[dict],
    gate_id: str,
    base_reason: str,
    stage: dict | None,
) -> None:
    """Record one gate check did not run, keeping the two reasons distinct."""
    if stage is not None:
        runs.append(
            {
                "gate_id": gate_id,
                "outcome": "skipped",
                "reason": _not_reached_reason(base_reason, stage),
            }
        )
    else:
        runs.append({"gate_id": gate_id, "outcome": "not-applicable", "reason": base_reason})


def _run_gates(
    workspace: Path,
    descriptor: dict | None,
    *,
    missing_crate_roots: list[str] | None = None,
    revalidate_kani: bool = True,
    g14_outcomes: list[object] | None = None,
    work_package_stage: dict | None = None,
):
    """Run the six §3 gates read-only, returning (gate_runs, findings)."""
    runs: list[dict] = []
    findings: list[NormalizedFinding] = []
    if descriptor is None:
        for gate_id in ("r1-g16", "g9", "g14", "g18", "g19", "g20"):
            runs.append(
                {"gate_id": gate_id, "outcome": "not-applicable", "reason": "no valid project descriptor"}
            )
        return runs, findings, None

    # r1-g16
    if not _has_c_static(workspace):
        missing_roots = (
            missing_crate_roots
            if missing_crate_roots is not None
            else _missing_crate_roots(workspace, descriptor)
        )
        reason = "no C_static reports at ci/results/c_static/ -- run extract-c-static first"
        if missing_roots:
            roots = ", ".join(missing_roots)
            reason = (
                f"declared crate root(s) {roots} do not exist or are not directories; "
                "create or scaffold them before running extract-c-static; "
                "no C_static reports at ci/results/c_static/"
            )
        runs.append(
            {
                "gate_id": "r1-g16",
                "outcome": "blocked",
                "reason": reason,
            }
        )
    else:
        try:
            import gate_r1_g16

            interaction_dirs = {
                crate["crate_dir"]: workspace / crate["crate_dir"] / "specs" / "_interactions"
                for crate in descriptor.get("crates", [])
                if crate.get("crate_dir")
            }
            raw, _ = gate_r1_g16.gate_workspace(
                workspace,
                interaction_dirs,
                require_complete_reconciliation=descriptor.get("interaction_policy", {}).get(
                    "require_complete_reconciliation", False
                ),
            )
            runs.append({"gate_id": "r1-g16", "outcome": "executed"})
            for f in raw:
                findings.append(_normalize_finding(f, "r1-g16", "scripts/gate_r1_g16.py:gate_workspace"))
        except Exception as exc:  # noqa: BLE001 - reported, never swallowed silently
            runs.append({"gate_id": "r1-g16", "outcome": "blocked", "reason": str(exc)})

    # g9
    if not _has_bridges(workspace, descriptor):
        _record_unrun_gate(
            runs,
            "g9",
            "no bridge specifications present in this workspace",
            work_package_stage,
        )
    elif not _has_bridge_checks(workspace):
        runs.append(
            {
                "gate_id": "g9",
                "outcome": "blocked",
                "reason": "check-bridges has not run: no ci/results/bridge_checks/ directory",
            }
        )
    else:
        try:
            import gate_g9

            raw, _ = gate_g9.gate_workspace(workspace, descriptor)
            runs.append({"gate_id": "g9", "outcome": "executed"})
            for f in raw:
                findings.append(_normalize_finding(f, "g9", "scripts/gate_g9.py:gate_workspace"))
        except Exception as exc:  # noqa: BLE001
            runs.append({"gate_id": "g9", "outcome": "blocked", "reason": str(exc)})

    # g14
    if not _closure_profiles(workspace):
        _record_unrun_gate(
            runs, "g14", "no closure profiles present", work_package_stage
        )
    else:
        try:
            import gate_g14

            outcomes, raw = gate_g14.gate_workspace(
                workspace, descriptor, revalidate_kani=revalidate_kani
            )
            if g14_outcomes is not None:
                g14_outcomes.extend(outcomes)
            runs.append({"gate_id": "g14", "outcome": "executed"})
            for outcome in outcomes:
                for f in outcome.findings:
                    findings.append(_normalize_finding(f, "g14", "scripts/gate_g14.py:gate_workspace"))
            for f in raw:
                findings.append(_normalize_finding(f, "g14", "scripts/gate_g14.py:gate_workspace"))
        except Exception as exc:  # noqa: BLE001
            runs.append({"gate_id": "g14", "outcome": "blocked", "reason": str(exc)})

    has_witnesses = _has_witnesses(workspace, descriptor)
    witness_backend = descriptor.get("witness_backend")

    # g18
    if not has_witnesses:
        _record_unrun_gate(
            runs, "g18", "no witness specifications present", work_package_stage
        )
    else:
        try:
            import gate_g18

            raw, _ = gate_g18.gate_workspace(workspace, descriptor)
            runs.append({"gate_id": "g18", "outcome": "executed"})
            for f in raw:
                findings.append(_normalize_finding(f, "g18", "scripts/gate_g18.py:gate_workspace"))
        except Exception as exc:  # noqa: BLE001
            runs.append({"gate_id": "g18", "outcome": "blocked", "reason": str(exc)})

    # g19
    if not has_witnesses:
        _record_unrun_gate(
            runs, "g19", "no witness specifications present", work_package_stage
        )
    elif not witness_backend:
        runs.append(
            {
                "gate_id": "g19",
                "outcome": "blocked",
                "reason": "no witness backend configured in the project descriptor",
            }
        )
    else:
        try:
            import gate_g19

            raw, _ = gate_g19.gate_workspace(workspace, descriptor)
            runs.append({"gate_id": "g19", "outcome": "executed"})
            for f in raw:
                findings.append(_normalize_finding(f, "g19", "scripts/gate_g19.py:gate_workspace"))
        except Exception as exc:  # noqa: BLE001
            runs.append({"gate_id": "g19", "outcome": "blocked", "reason": str(exc)})

    # g20
    if not has_witnesses:
        _record_unrun_gate(
            runs, "g20", "no witness specifications present", work_package_stage
        )
    else:
        try:
            import gate_g20

            raw, _ = gate_g20.gate_workspace(workspace, descriptor)
            runs.append({"gate_id": "g20", "outcome": "executed"})
            for f in raw:
                findings.append(_normalize_finding(f, "g20", "scripts/gate_g20.py:gate_workspace"))
        except Exception as exc:  # noqa: BLE001
            runs.append({"gate_id": "g20", "outcome": "blocked", "reason": str(exc)})

    return runs, findings, witness_backend


def _relativize(subject: str, workspace: Path) -> str:
    """Findings whose subject is an absolute path become workspace-relative,
    so the same workspace produces the same document wherever it lives."""
    try:
        path = Path(subject)
        if path.is_absolute():
            return path.resolve().relative_to(workspace.resolve()).as_posix()
    except (ValueError, OSError):
        pass
    return subject


def _lifecycle_findings(artifacts: list[dict]) -> list[NormalizedFinding]:
    """State transitions the schema-based validators cannot see: a
    promoted artifact whose bytes changed after promotion, and a receipt
    entry whose file no longer exists. Both are real, mechanized facts."""
    findings: list[NormalizedFinding] = []
    for artifact in artifacts:
        if artifact["lifecycle"] == "stale-by-hash-drift":
            findings.append(
                NormalizedFinding(
                    gate_id="promotion-integrity",
                    severity="high",
                    subject=artifact["path"],
                    reason=(
                        "promoted artifact has changed on disk since promotion "
                        f"(recorded {artifact.get('promoted_hash')}, current {artifact.get('content_hash')})"
                    ),
                    authority="mechanized-gate",
                    provenance="scripts/project_state.py:_lifecycle_findings",
                )
            )
        elif artifact["lifecycle"] == "absent":
            findings.append(
                NormalizedFinding(
                    gate_id="promotion-integrity",
                    severity="medium",
                    subject=artifact["path"],
                    reason="a promotion receipt lists this artifact but it is absent from the workspace",
                    authority="mechanized-gate",
                    provenance="scripts/project_state.py:_lifecycle_findings",
                )
            )
    return findings


def _approval_checkpoint_findings(
    workspace: Path, artifacts: list[dict]
) -> list[NormalizedFinding]:
    """Report reviewed artifacts that still need a human approval decision.

    A JSON `review` object is only a claim. First compare it with the
    workspace-scoped approval audit trail; only then check whether a
    hash-bound human ruling covers the current artifact bytes. This keeps a
    self-authored reviewer name from being treated as an approval and keeps
    a sanctioned `approve` event from being mistaken for the separate human
    ratification required before Stage 4.5.
    """
    reviewed_kinds = {
        kind for kind, (_schema, review_required, _id_field) in _ARTIFACT_KINDS.items()
        if review_required
    }
    candidates = [
        artifact for artifact in artifacts
        if artifact["kind"] in reviewed_kinds
        and artifact["lifecycle"] in ("validated", "promoted")
        and isinstance(artifact.get("content_hash"), str)
    ]
    if not candidates:
        return []

    try:
        import generate_promotion_receipt as promotion_receipts
        import review_checkpoint

        review_log = review_checkpoint.review_log_path(workspace)
        ruling_log = promotion_receipts.ruling_log_path(workspace)
        blocks = promotion_receipts.collect_review_blocks(
            workspace, [artifact["path"] for artifact in candidates]
        )
    except (ImportError, OSError, ValueError):
        return []

    findings: list[NormalizedFinding] = []
    for artifact in candidates:
        rel = artifact["path"]
        review = blocks.get(rel)
        if not isinstance(review, dict):
            continue
        provenance_gaps = promotion_receipts.review_provenance_gaps(
            workspace, {rel: review}, review_log
        )
        if provenance_gaps:
            findings.append(NormalizedFinding(
                gate_id="review-provenance",
                severity="medium",
                subject=rel,
                reason=(
                    f"{rel} carries a reviewer field but has no matching sanctioned approval "
                    f"entry: {provenance_gaps[0]}; an authorized human must review and promote "
                    "the staged artifact through `ligature approve`"
                ),
                authority="human-decision-pending",
                provenance="scripts/generate_promotion_receipt.py:review_provenance_gaps",
            ))
            continue

        ruling_gaps = promotion_receipts.ruling_gaps(
            workspace,
            [{"path": rel, "hash": artifact["content_hash"]}],
            ruling_log,
        )
        if not ruling_gaps:
            continue
        gap = ruling_gaps[0]
        # A rejection is already a recorded human decision. It must not be
        # re-labelled as pending approval; accept-promotion reports it if
        # someone attempts to include the artifact in an accepted set.
        if "a human ruling REJECTED" in gap:
            continue
        findings.append(NormalizedFinding(
            gate_id="human-ruling",
            severity="medium",
            subject=rel,
            reason=(
                f"{rel} has sanctioned approval provenance but no current ratified human ruling "
                f"for its exact content hash: {gap}; an authorized human must review the artifact "
                "and record `ligature record-ruling --reviewer <your-name> "
                "--verdict ratified|rejected --artifact <path>` before Stage 4.5"
            ),
            authority="human-decision-pending",
            provenance="scripts/generate_promotion_receipt.py:ruling_gaps",
        ))
    return findings


def analyze(
    workspace: Path,
    descriptor_path: Path,
    *,
    issue: int | None = None,
    revalidate_kani: bool = True,
) -> Analysis:
    workspace = workspace.resolve()
    descriptor: dict | None = None
    descriptor_state = "absent"
    descriptor_error: str | None = None
    descriptor_diagnostics: list[str] = []
    if descriptor_path.is_file():
        try:
            descriptor = load_project_descriptor(descriptor_path)
            crate_diagnostics = crate_root_scope_diagnostics(workspace, descriptor)
            if crate_diagnostics:
                descriptor_state = "present-invalid"
                descriptor_error = "; ".join(crate_diagnostics)
                descriptor_diagnostics = crate_diagnostics
                descriptor = None
            else:
                descriptor_state = "present-valid"
        except (ProjectDescriptorError, ValueError) as exc:
            descriptor_state = "present-invalid"
            descriptor_error = str(exc)
            descriptor_diagnostics = list(getattr(exc, "diagnostics", []) or [])
        except OSError as exc:
            descriptor_state = "unknown"
            descriptor_error = str(exc)

    missing_crate_roots = _missing_crate_roots(workspace, descriptor)
    # chainlink #208: Stage 7's own position, computed before the gates so a
    # gate whose input cannot exist yet is reported `skipped`/`not yet
    # reached` rather than silently `not-applicable` -- the exact reading that
    # made an unstarted Stage 7 look like a finished project.  chainlink #235:
    # artifact discovery happens first too, because the Stage 7 position now
    # depends on whether any approved Stage 3-6 artifact exists.
    promotions = _promotion_manifest(workspace)
    artifacts = _artifacts(workspace, descriptor, promotions)
    work_package_stage = _work_package_stage(workspace, descriptor, artifacts)
    g14_outcomes: list[object] = []
    gate_runs, gate_findings, witness_backend = _run_gates(
        workspace,
        descriptor,
        missing_crate_roots=missing_crate_roots,
        revalidate_kani=revalidate_kani,
        g14_outcomes=g14_outcomes,
        work_package_stage=work_package_stage,
    )
    installation = _installation_manifest(workspace)
    # chainlink #78: the normative user-owned documents' drift records (the
    # reliance policy's on-disk content vs. the manifest's reviewed hash),
    # computed once here and consumed by both the installation state and
    # the policy-drift findings below.
    policy_drift_records = _normative_drift_records(workspace)
    # chainlink #113: the same normative documents' `Policy version:` marker
    # state -- the placeholder `init` ships, which both accept commands
    # refuse. Kept out of `installation_manifest.state` deliberately: an
    # unfilled template is incomplete governance content, not installation
    # drift (nothing conflicted, nothing was modified), so `init` and a
    # `doctor` inventory line still report a current installation. The
    # blocking signal is the finding below, which both `check` and `status`
    # carry.
    policy_marker_records = _policy_marker_records(workspace)
    # chainlink #240: active unverifiable regions are read once and shared by
    # the obligations and cluster surfaces. An unreadable ledger is a
    # blocking finding (the chain proves nothing), never an empty scope.
    scope_reduction_error: str | None = None
    try:
        scope_reductions = scope_reduction.active_scope_reductions(workspace)
    except scope_reduction.ScopeReductionError as exc:
        scope_reductions = []
        scope_reduction_error = f"scope-reduction ledger is not usable: {exc}"
    obligations = _obligations(
        workspace, descriptor, scope_reductions=scope_reductions
    )
    clusters = _clusters(
        workspace,
        descriptor,
        gate_outcomes=g14_outcomes if descriptor is not None else None,
        scope_reductions=scope_reductions,
    )
    observations = _observations(workspace, descriptor)
    gate_state, gate_details, gate_problems = _gate_integrity_evaluate(
        workspace, descriptor, installation, descriptor_state, descriptor_diagnostics
    )
    gate_integrity = {"state": gate_state, "details": gate_details}
    # chainlink #77: the descriptor's write_set is the enforcement boundary
    # for where the implementing agent may write -- and until now it was
    # consumed by no command and mentioned in no generated file. The same
    # run reports it here (status carries the state, check carries the
    # findings) so the boundary is machine-checked, not merely declared.
    # chainlink #114: `issue` scopes the write grants this run honors -- a
    # grant authorizes its own issue only, so `status --issue N`,
    # `check --issue N` and `write-set-check --issue N` agree by
    # construction, and with no issue named none is consulted (which leaves
    # the pre-#114 verdict intact rather than inventing a permissive one).
    write_set_state = write_set.check_write_set(
        workspace, descriptor, descriptor_path, issue=issue
    )
    write_set_doc = {"state": write_set_state.state, "details": write_set_state.details}
    # chainlink #75: installation_manifest.state must not read "current"
    # while the gate definitions it pins are drifted or unverifiable --
    # a consumer reading only `status --json` was told the installation is
    # current in a workspace whose gate definitions had been altered.
    # chainlink #78 extends the same fail-closed discipline to the
    # normative user-owned documents (the reliance policy): a consumer
    # reading only `status --json` must not be told the installation is
    # current while the governance document it pins is missing or edited.
    if installation["state"] == "current":
        if gate_state == "drifted" or policy_drift_records:
            installation["state"] = "drifted"
        elif gate_state != "pinned":
            installation["state"] = "unknown"

    findings = _run_standalone_validators(workspace, descriptor)
    if scope_reduction_error is not None:
        findings.append(
            NormalizedFinding(
                gate_id="g14",
                severity="high",
                subject=str(scope_reduction.ledger_path(workspace)),
                reason=scope_reduction_error,
                authority="mechanized-gate",
                provenance="scripts/scope_reduction.py:active_scope_reductions",
            )
        )
    if work_package_stage is not None:
        findings.append(_work_package_stage_finding(work_package_stage))
    for crate_dir in missing_crate_roots:
        findings.append(
            NormalizedFinding(
                gate_id="crate-prerequisite",
                severity="high",
                subject=crate_dir,
                reason=(
                    f"declared crate root {crate_dir} does not exist or is not a directory; "
                    "create or scaffold it before running extract-c-static"
                ),
                authority="mechanized-gate",
                provenance="scripts/project_state.py:_missing_crate_roots",
            )
        )
    # chainlink #79: a staged evidence draft is inert (validate-evidence skips
    # *.draft), so it produces no finding -- but it is still a pending artifact
    # the agent must promote. Track it here so `check next` can recommend
    # `promote-evidence` (the action_id the issue found missing) instead of
    # leaving the agent with no machine-consumable next step for it.
    pending_evidence_drafts = find_evidence_drafts(workspace)
    if gate_integrity["state"] != "pinned":
        findings.extend(_gate_integrity_findings(gate_integrity, gate_problems))
    # chainlink #78: one high-severity finding per normative user-owned
    # document that is missing or drifted from its reviewed content.
    findings.extend(_policy_drift_findings(policy_drift_records))
    # chainlink #113: one high-severity finding per normative user-owned
    # document whose `Policy version:` marker is not stamped.
    findings.extend(_policy_marker_findings(policy_marker_records))
    # chainlink #77: one high-severity finding per write-set violation (an
    # out-of-set file, or a vacuous declaration that enforces nothing).
    # High severity: a file no declaration accounts for, or a write set
    # that declares no boundary, is exactly the enforcement-boundary
    # violation this check exists to catch -- it blocks. The
    # protected-surface audit (protected_unvouched) is deliberately not a
    # check finding: it is non-blocking and lives in the dedicated
    # `write-set-check` command's own report.
    for violation in write_set_state.violations:
        findings.append(
            NormalizedFinding(
                gate_id="write-set",
                severity="high",
                subject=violation.path,
                reason=violation.reason,
                authority="mechanized-gate",
                provenance="scripts/write_set.py:check_write_set",
            )
        )
    findings.extend(_descriptor_placeholder_findings(descriptor, descriptor_state, descriptor_path))
    findings.extend(_descriptor_invalid_findings(descriptor_state, descriptor_diagnostics, descriptor_path))
    # chainlink #78: the descriptor's reliance_policy_path pointer is
    # validated (exists + inside the project root) rather than advisory --
    # see _descriptor_policy_path_findings.
    findings.extend(_descriptor_policy_path_findings(descriptor, workspace))
    findings.extend(gate_findings)
    findings.extend(_lifecycle_findings(artifacts))
    findings.extend(_approval_checkpoint_findings(workspace, artifacts))
    for finding in findings:
        finding.subject = _relativize(finding.subject, workspace)

    conditions: set[str] = set()
    if descriptor_state in ("absent", "present-invalid", "unknown"):
        conditions.add("invalid_input")
    if gate_integrity["state"] != "pinned":
        # chainlink #75: check fails closed on installation integrity -- a
        # gate definition that is drifted, missing, or unverifiable means
        # the check's own basis cannot be trusted, so the run reports the
        # gate-integrity condition regardless of what else it found.
        conditions.add("gate_integrity_failed")
    if any(f.severity in ("critical", "high") for f in findings):
        conditions.add("blocking_findings")
    if any(r.get("outcome") == "blocked" and "backend" in str(r.get("reason", "")) for r in gate_runs):
        conditions.add("backend_unavailable")
    if any(f.authority == "human-decision-pending" for f in findings):
        conditions.add("human_decision_required")

    return Analysis(
        workspace=workspace,
        descriptor=descriptor,
        descriptor_state=descriptor_state,
        descriptor_error=descriptor_error,
        descriptor_diagnostics=descriptor_diagnostics,
        artifacts=artifacts,
        obligations=obligations,
        clusters=clusters,
        findings=findings,
        gate_runs=gate_runs,
        installation=installation,
        gate_integrity=gate_integrity,
        write_set=write_set_doc,
        observations=observations,
        conditions=conditions,
        pending_evidence_drafts=pending_evidence_drafts,
        missing_crate_roots=missing_crate_roots,
        scope_reductions=scope_reductions,
        issue=issue,
        work_package_stage=work_package_stage,
    )


# ---------------------------------------------------------------------------
# Document builders
# ---------------------------------------------------------------------------
def _document_scope_reductions(
    clusters: list[dict], active_reductions: list[dict] | None = None
) -> list[dict]:
    """The top-level view of every active region as each cluster sees it.

    The same reduction appears once for its owner and once for each
    downstream cluster whose required guarantees it intersects, because
    "who must accept this" differs by cluster. Each entry keeps the
    reduction's own cluster in `cluster` and names the affected cluster in
    `applies_to_cluster`; `relation` is `own` or `downstream`. Raw ledger
    entries are included even when no closure profile was discovered, so a
    region cannot disappear from status/check merely because the gate did
    not run."""
    entries: list[dict] = []
    seen: set[tuple[str, str, str]] = set()

    def add(view: dict) -> None:
        key = (
            view["applies_to_cluster"],
            view["reduction_id"],
            view.get("relation", "own"),
        )
        if key in seen:
            return
        seen.add(key)
        entries.append(view)

    for cluster in clusters:
        cluster_name = cluster["cluster"]
        for reduction in cluster.get("scope_reductions") or []:
            entry = dict(reduction)
            entry["applies_to_cluster"] = cluster_name
            add(entry)
    for reduction in active_reductions or []:
        view = scope_reduction.describe_reduction(reduction)
        view["applies_to_cluster"] = reduction["cluster"]
        add(view)
    entries.sort(
        key=lambda entry: (
            entry["applies_to_cluster"],
            entry["cluster"],
            entry["reduction_id"],
        )
    )
    return entries


def build_project_state(
    workspace: Path,
    descriptor_path: Path,
    *,
    issue: int | None = None,
    revalidate_kani: bool = False,
) -> dict:
    analysis = analyze(
        workspace, descriptor_path, issue=issue, revalidate_kani=revalidate_kani
    )
    descriptor = analysis.descriptor
    path = _rel(descriptor_path, workspace) if descriptor_path.is_absolute() else str(descriptor_path)

    descriptor_doc = {
        "state": analysis.descriptor_state,
        "path": path,
    }
    if analysis.descriptor_state in ("present-valid", "present-invalid"):
        descriptor_doc["mode"] = descriptor.get("mode") if descriptor else None
        descriptor_doc["schema_version"] = descriptor.get("schema_version") if descriptor else None
        # The declared closure_kind intent, read back here so it is visible
        # in status output rather than living only in the descriptor file
        # (chainlink #73). null when absent, invalid, or undeclared.
        descriptor_doc["closure_kind"] = descriptor.get("closure_kind") if descriptor else None
        # The effective verifier policy, read back here so a pilot's core
        # declaration is observable in status output (chainlink #76) --
        # previously no command reported it: `status --json` and
        # `check --json` contained zero occurrences of the string
        # "verifier" in either the valid or the invalid case, so the value
        # domain (creusot | verus | kani) and the per-cluster overrides
        # were discoverable only by opening the descriptor file or probing
        # the schema by trial and error. Reported in the shape gate g9
        # consumes (it resolves `clusters.get(cluster, default)`),
        # chainlink #104: `default`, the per-cluster overrides under
        # `clusters`, and the declared multi-verifier composition under
        # `supporting`. Before #104 this normalization was also how a
        # typo'd key stayed invisible -- any key that was not `default` or
        # `supporting` was echoed under `clusters` as though it named a
        # cluster -- so it now reads the declared `clusters` object and
        # emits `{}` for a policy that declares none, rather than
        # re-deriving the object from "everything else". null when the
        # descriptor is present but invalid; omitted when it is absent or
        # unreadable, matching mode/schema_version/closure_kind.
        policy = descriptor.get("verifier_policy") if descriptor is not None else None
        if isinstance(policy, dict):
            descriptor_doc["verifier_policy"] = {
                "default": policy.get("default"),
                "clusters": dict(policy.get("clusters") or {}),
                "supporting": policy.get("supporting", []),
            }
        else:
            descriptor_doc["verifier_policy"] = None

    open_findings: dict[str, dict] = {}
    human_decisions: dict[str, dict] = {}
    for f in analysis.findings:
        normalized = f.as_dict()
        open_findings.setdefault(
            normalized["dedup_key"],
            {
                "dedup_key": normalized["dedup_key"],
                "gate_id": f.gate_id,
                "severity": f.severity,
                "subject": f.subject or "(workspace)",
                "summary": f.reason,
            },
        )
        if f.authority == "human-decision-pending":
            human_decisions.setdefault(
                normalized["dedup_key"],
                {
                    "decision_id": normalized["dedup_key"],
                    "subject": f.subject or "(workspace)",
                    "status": "pending",
                    "gate_id": f.gate_id,
                },
            )
    change_requests = _change_request_stubs(analysis)
    identity = adjudicator.current_identity()

    return {
        "schema_version": "1.1",
        "product": {"name": PRODUCT_NAME, "version": PRODUCT_VERSION},
        "installation_manifest": analysis.installation,
        "descriptor": descriptor_doc,
        "binary_identity": {
            "verified": identity["verified"],
            "content_hash": identity["content_hash"],
            "version": PRODUCT_VERSION,
        },
        "artifacts": analysis.artifacts,
        "obligations": analysis.obligations,
        "clusters": analysis.clusters,
        "scope_reductions": _document_scope_reductions(analysis.clusters, analysis.scope_reductions),
        "open_findings": [open_findings[key] for key in sorted(open_findings)],
        "human_decisions": [human_decisions[key] for key in sorted(human_decisions)],
        "change_requests": change_requests,
        "gate_integrity": analysis.gate_integrity,
        "write_set": analysis.write_set,
        "verification": {
            "mode": "revalidation-enabled" if revalidate_kani else "recorded",
            "kani_revalidation_enabled": revalidate_kani,
            "source_and_harness_freshness": "checked",
        },
        "generated_observations": analysis.observations,
    }


def _change_request_stubs(analysis: Analysis) -> list[dict]:
    stubs = []
    for cluster in analysis.clusters:
        if cluster["state"] in ("degraded", "blocked", "unknown"):
            if cluster["state"] == "unknown":
                continue
            stubs.append(
                {
                    "change_request_id": f"CR-{cluster['cluster']}-closure",
                    "status": "proposed",
                    "target": f"specs/_closure/{cluster['cluster']}.json",
                    "summary": (
                        f"cluster {cluster['cluster']!r} is {cluster['state']} under limitations "
                        f"{cluster['limitations']!r}; a human must decide whether to re-decompose, "
                        f"accept the degradation, or supply the missing evidence"
                    ),
                }
            )
    stubs.sort(key=lambda s: s["change_request_id"])
    return stubs


# ---------------------------------------------------------------------------
# Next-action selection (deterministic)
# ---------------------------------------------------------------------------
_REFRESH_BY_GATE = {
    "r1-g16": ("refresh-c-static", "ligature extract-c-static --target <target-triple>"),
    "g9": ("refresh-bridge-checks", "ligature check-bridges"),
    "g19": ("refresh-witness", "ligature render-witness <witness_id> --renderer <declared-renderer>"),
}

_REFRESH_MISSING = {
    "refresh-c-static": "C_static reports under ci/results/c_static/",
    "refresh-bridge-checks": "bridge-check results under ci/results/bridge_checks/",
    "refresh-witness": "the witness render named by its declared output.path",
}


def _next_action(analysis: Analysis) -> dict | None:
    if analysis.descriptor is None:
        if analysis.descriptor_state == "present-invalid":
            # A user-fixable input error: name the offending property and
            # the fix, rather than the old honest-null that left a
            # descriptor typo with no recovery path at all (chainlink #73).
            # kind is human-decision (not automated-command): no CLI
            # command can repair a descriptor -- a person must edit it.
            detail = (
                "; ".join(analysis.descriptor_diagnostics)
                or analysis.descriptor_error
                or "schema-invalid"
            )
            return make_next_action(
                kind="human-decision",
                description=(
                    f"project descriptor is invalid: {detail}. "
                    "Fix project-descriptor.json, then re-run check."
                ),
                missing="a valid project-descriptor.json",
                supplied_by="human",
                command=None,
            )
        # No project descriptor at all: nothing mechanized can be
        # recommended, and the action_id enum has no "init". Honest null.
        return None

    # 0. A descriptor that is still the Stage P0 template makes every
    #    downstream recommendation premature: the project hasn't been
    #    described yet. This outranks the refresh recommendations below,
    #    which would otherwise point at an artifact of an undescribed
    #    project (chainlink #67).
    for f in analysis.findings:
        if f.gate_id == "P0":
            return make_next_action(
                kind="human-decision",
                description=f"{f.reason} (subject: {f.subject})",
                missing=f"review of the project descriptor field(s): {f.subject}",
                supplied_by="human",
                command=None,
            )

    # An artifact's reviewer text is not human authority. Before recommending
    # extraction or authoring, surface a pending approval/ruling only when the
    # audit ledgers establish the exact checkpoint that remains outstanding.
    approval_findings = [
        f for f in analysis.findings
        if f.gate_id in {"review-provenance", "human-ruling"}
        and f.authority == "human-decision-pending"
    ]
    if approval_findings:
        detail = " ".join(
            f"{finding.subject}: {finding.reason}"
            for finding in sorted(approval_findings, key=lambda item: (item.subject, item.gate_id))[:5]
        )
        if len(approval_findings) > 5:
            detail += f" and {len(approval_findings) - 5} more artifact(s)"
        missing = (
            f"human approval/ruling for {len(approval_findings)} artifact(s): "
            + ", ".join(sorted({finding.subject for finding in approval_findings}))
        )
        return make_next_action(
            kind="human-decision",
            description=(
                f"Human approval is the next required action. {detail} The reviewer named in an "
                "artifact is not proof of human review; the authorized human must make this decision."
            ),
            missing=missing,
            supplied_by="human",
            command=None,
        )

    # 0.5. A staged evidence draft is inert (validate-evidence skips *.draft,
    #    chainlink #79) so it raises no finding -- but it is a ready,
    #    already-validated Stage 0 artifact, and the agent's loop (status ->
    #    check next -> perform -> repeat) had no action_id for it: `check
    #    next` named `refresh-c-static` (a Stage 8A refresh) and said
    #    nothing about the pending draft. Recommend the mechanical promotion
    #    ahead of the gate refreshes below, which are about missing
    #    prerequisites for LATER stages, not a task that is ready now. It
    #    still sits below the invalid-descriptor and P0 checks above, which
    #    are about the project being undescribed.
    if analysis.pending_evidence_drafts:
        draft = analysis.pending_evidence_drafts[0]
        target = draft.with_suffix("")  # strip the .draft staging suffix
        return make_next_action(
            kind="automated-command",
            action_id="promote-evidence",
            description=(
                f"staged evidence draft {draft.name} is pending promotion; "
                f"run `ligature promote-evidence {target}` to make it a real evidence record"
            ),
            missing=f"promoted evidence record at {target}",
            supplied_by="agent",
            command=f"ligature promote-evidence {target}",
        )

    if analysis.missing_crate_roots:
        roots = ", ".join(analysis.missing_crate_roots)
        if analysis.descriptor and analysis.descriptor.get("mode") == "port":
            issue = analysis.issue if analysis.issue is not None else "<N>"
            scaffold = "; then ".join(
                f"`ligature scaffold-crate --issue {issue} --crate {root}`"
                for root in analysis.missing_crate_roots
            )
            scaffold_guidance = (
                f" In a port workspace, run {scaffold} when an active issue-scoped write grant "
                "exists for each crate's Cargo.toml."
            )
        else:
            scaffold_guidance = " Use the workspace's approved crate-creation process."
        return make_next_action(
            kind="human-decision",
            description=(
                f"declared crate root(s) {roots} are missing. Create or scaffold them before "
                "running C_static extraction, then re-run check." + scaffold_guidance
            ),
            missing=f"declared crate root(s): {roots}",
            supplied_by="human",
            command=None,
        )

    # 0.6. Stage 7 outranks every Stage 8A refresh below: a workspace with
    #    verifier output but no work package has not frozen its write set,
    #    so recommending extract-c-static or check-bridges would point at a
    #    later stage than the one actually missing (chainlink #208).
    #    chainlink #235: `_work_package_stage` now distinguishes "Stage 7 is
    #    next" from "the Stage 3-6 artifacts that Stage 7 validates do not
    #    exist yet"; both carry their own structured next_action.
    if analysis.work_package_stage is not None:
        stage_action = analysis.work_package_stage.get("next_action")
        if stage_action is not None:
            return stage_action
        detail = analysis.work_package_stage["detail"]
        return make_next_action(
            kind="human-decision",
            description=(
                f"{detail} The Stage 7 plan is drafted by the operator or LLM side; no CLI "
                "command can invent it, and `authorize-write` is a human checkpoint, so check "
                "cannot automate this step."
            ),
            missing=analysis.work_package_stage.get("missing", "ci/manifest/WP-*.json"),
            supplied_by="human",
            command=None,
        )

    # chainlink #240: an active unverifiable region is a human release
    # decision, not a mechanical refresh. Recommend that decision through
    # the shared builder so check/status never invent a second action shape.
    # Only reductions on a cluster that is not yet released as degraded still
    # need this decision; once its degradation record is accepted the human
    # has decided, and the mechanized steps below must surface again.
    released = {
        cluster.get("cluster")
        for cluster in analysis.clusters
        if isinstance(cluster, dict) and cluster.get("state") == "degraded"
    }
    pending_reductions = [
        reduction
        for reduction in analysis.scope_reductions
        if reduction.get("cluster") not in released
    ]
    if pending_reductions:
        details = "; ".join(
            f"{reduction['reduction_id']} on {reduction['cluster']} "
            f"({reduction['work_package']}, verifier={reduction['verifier']}, "
            f"tool_version={reduction['tool_version']}, "
            f"capability_gap={reduction['capability_gap']})"
            for reduction in pending_reductions[:5]
        )
        if len(pending_reductions) > 5:
            details += f" and {len(pending_reductions) - 5} more"
        affected_clusters = ", ".join(
            sorted({reduction["cluster"] for reduction in pending_reductions})
        )
        return make_next_action(
            kind="human-decision",
            description=(
                "Active unverifiable region(s) are scope-reduced and never count as covered: "
                f"{details}. A human must either accept a degradation record for each affected "
                "cluster or widen the scope with `restore-scope` under a strictly newer tool "
                "pin. Neither is an agent decision and no CLI command can make it."
            ),
            missing=(
                f"an accepted degradation record for cluster(s) {affected_clusters}, "
                "or a reviewed restore-scope decision"
            ),
            supplied_by="human",
            command=None,
            prerequisite=[
                make_prerequisite(
                    missing=(
                        "a reviewed degradation record for each affected cluster "
                        "(specs/_closure/<cluster>.degradation.json)"
                    ),
                    supplied_by="human",
                    command="ligature approve specs/_closure/<cluster>.degradation.json --reviewer <human>",
                ),
                make_prerequisite(
                    missing="a human ratified ruling over the record's exact bytes",
                    supplied_by="human",
                    command=(
                        "ligature record-ruling --reviewer <human> --verdict ratified "
                        "--artifact specs/_closure/<cluster>.degradation.json"
                    ),
                ),
            ],
        )

    # 1. A blocked gate whose missing prerequisite is one of the three
    #    internal refresh operations check may recommend but never runs.
    for run in analysis.gate_runs:
        if run.get("outcome") == "blocked" and run["gate_id"] in _REFRESH_BY_GATE:
            action_id, command = _REFRESH_BY_GATE[run["gate_id"]]
            return make_next_action(
                kind="automated-command",
                action_id=action_id,
                description=run["reason"],
                missing=_REFRESH_MISSING[action_id],
                supplied_by="agent",
                command=command,
            )

    # 2. An undeclared cross-concept call is an authoring gap, not a refresh.
    for f in analysis.findings:
        if f.gate_id == "r1-g16" and "interaction" in f.reason.lower():
            return make_next_action(
                kind="automated-command",
                action_id="author-interaction",
                description=(
                    f"{f.reason}. Author or update the interaction spec covering {f.subject}, "
                    "then re-run gate r1-g16."
                ),
                missing=f"interaction spec covering {f.subject}",
                supplied_by="agent",
                command=f"ligature draft interaction {f.subject}",
            )

    # 3. Nothing mechanized is outstanding -- a human decision is next.
    for f in analysis.findings:
        if f.authority == "human-decision-pending":
            return make_next_action(
                kind="human-decision",
                description=f"{f.reason} (subject: {f.subject}); a human risk disposition is required",
                missing=f"human risk disposition for {f.subject}",
                supplied_by="human",
                command=None,
            )

    for f in analysis.findings:
        if f.authority == "external-authority-missing":
            return make_next_action(
                kind="external-authority-missing",
                description=f"{f.reason} (subject: {f.subject})",
                missing=f"external authority for {f.subject}",
                supplied_by="human",
                command=None,
            )

    return None


def _verifier_version_findings(
    workspace: Path, descriptor: dict | None
) -> list[NormalizedFinding]:
    """One blocking finding per used verifier that is absent or not pinned.

    Every verifier the project declares -- descriptor backends, toolchain
    selections, or work-package harnesses -- must be installed at exactly a
    supported version. A project that declares none is never asked to
    install anything. A matrix that cannot be read is reported by its own
    integrity check, so this surface stays an honest empty list rather than
    turning a data error into a second, misleading finding.
    """
    if descriptor is None:
        return []
    try:
        observations = verifier_pins.evaluate_verifiers(workspace, descriptor)
    except verifier_matrix.MatrixError:
        return []
    return [
        NormalizedFinding(
            gate_id="verifier-version",
            severity="high",
            subject=observation.verifier,
            reason=observation.message,
            authority="mechanized-gate",
            provenance="scripts/verifier_pins.py:evaluate_verifiers",
        )
        for observation in observations
        if not observation.ok and observation.enforced
    ]


def build_consolidated_check(
    workspace: Path,
    descriptor_path: Path,
    *,
    issue: int | None = None,
    revalidate_kani: bool = True,
) -> dict:
    analysis = analyze(
        workspace,
        descriptor_path,
        issue=issue,
        revalidate_kani=revalidate_kani,
    )
    findings = [f.as_dict() for f in analysis.findings]
    version_findings = _verifier_version_findings(workspace, analysis.descriptor)
    findings.extend(finding.as_dict() for finding in version_findings)
    conditions = set(analysis.conditions)
    if version_findings:
        # A used verifier that is absent or not exactly a supported version
        # is a blocking finding, so the exit code must say so (#245).
        conditions.add("blocking_findings")
    # Consolidate by dedup_key without double-counting; keep first
    # provenance (deterministic because findings are produced in a fixed
    # module/gate order).
    deduped: dict[str, dict] = {}
    for finding in findings:
        deduped.setdefault(finding["dedup_key"], finding)
    consolidated = sorted(deduped.values(), key=lambda f: (f["gate_id"], f["subject"], f["dedup_key"]))

    next_action = _next_action(analysis)
    return {
        "schema_version": "1.0",
        "mutated_workspace": False,
        "gates": analysis.gate_runs,
        "findings": consolidated,
        "callsite_scope": [
            {
                "cluster": cluster["cluster"],
                **cluster["callsite_scope"],
            }
            for cluster in analysis.clusters
            if isinstance(cluster.get("callsite_scope"), dict)
        ],
        "scope_reductions": _document_scope_reductions(analysis.clusters, analysis.scope_reductions),
        "next_action": next_action,
        "change_request_stubs": _change_request_stubs(analysis),
        "result": {
            "exit_code": exit_codes.resolve(conditions),
            "conditions": sorted(conditions),
        },
    }


def canonical_json(document: dict) -> str:
    """The bytes both schemas' determinism guarantees are stated against:
    sort_keys, compact separators, trailing newline."""
    return json.dumps(document, sort_keys=True, separators=(",", ":")) + "\n"


# ---------------------------------------------------------------------------
# Human renderers
# ---------------------------------------------------------------------------
def render_status_text(document: dict) -> str:
    lines = [
        f"{document['product']['name']} {document['product']['version']} -- project state",
        f"descriptor: {document['descriptor']['state']} ({document['descriptor']['path']})",
        f"installation manifest: {document['installation_manifest']['state']}",
        f"gate integrity: {document['gate_integrity']['state']}"
        + (f" -- {document['gate_integrity']['details']}" if document['gate_integrity'].get('details') else ""),
    ]
    # chainlink #208: naming the stage is the point of this line -- a project
    # with crates/toolchains/proofs but no work package must not print a
    # state that reads like a finished one. The same text is an open finding
    # in the JSON document, so the terminal and machine surfaces agree.
    stage = next(
        (finding for finding in document["open_findings"] if finding["gate_id"] == STAGE_7_GATE_ID),
        None,
    )
    if stage is not None:
        lines.append(f"pipeline stage: {stage['summary']}")
    by_lifecycle: dict[str, int] = {}
    for artifact in document["artifacts"]:
        by_lifecycle[artifact["lifecycle"]] = by_lifecycle.get(artifact["lifecycle"], 0) + 1
    if by_lifecycle:
        rendered = ", ".join(f"{name}={count}" for name, count in sorted(by_lifecycle.items()))
        lines.append(f"artifacts ({len(document['artifacts'])}): {rendered}")
    else:
        lines.append("artifacts: none discovered")
    unmet = [
        o
        for o in document["obligations"]
        if any(d["status"] != "achieved" for d in o["required_assurance"])
    ]
    lines.append(f"obligations: {len(document['obligations'])} declared, {len(unmet)} with an unmet required dimension")
    # chainlink #248: a Verus input domain is a human declaration, not
    # verifier output. Give it its own line and label so status never
    # presents the scope claim as machine-verified.
    declared_domains = [
        obligation
        for obligation in document["obligations"]
        if obligation.get("declared_input_domain")
    ]
    if declared_domains:
        lines.append(
            f"declared Verus input domains: {len(declared_domains)} "
            "(human-declared, not machine-verified)"
        )
        for obligation in declared_domains:
            declared = obligation["declared_input_domain"]
            attributed = declared.get("declared_by") or "declared-by not recorded (legacy record)"
            lines.append(f"  - {obligation['obligation_id']}: {declared['value']} ({attributed})")
    # chainlink #240: an active unverifiable region is named on its own
    # surface, never folded into the obligations/achieved counts. The
    # obligation rows already carry `scope_reduced`, but a region may also
    # name only functions, so status lists the regions explicitly.
    scope_reductions = document.get("scope_reductions") or []
    if scope_reductions:
        lines.append(f"unverifiable regions: {len(scope_reductions)} active (scope-reduced)")
        for reduction in scope_reductions:
            members = ", ".join(
                list(reduction.get("obligation_ids") or [])
                + list(reduction.get("functions") or [])
            )
            lines.append(
                f"  - {reduction['reduction_id']} [{reduction['relation']} on "
                f"{reduction['applies_to_cluster']}]: {members} "
                f"(verifier={reduction['verifier']} tool_version={reduction['tool_version']} "
                f"capability_gap={reduction['capability_gap']})"
            )
    for cluster in document["clusters"]:
        lines.append(
            f"cluster {cluster['cluster']}: {cluster['state']} (closure_kind={cluster['closure_kind']})"
            + (f" limitations={cluster['limitations']}" if cluster["limitations"] else "")
            + (
                f" scope_reduced={cluster['scope_reduced']['count']}"
                if cluster.get("scope_reduced")
                else ""
            )
        )
    lines.append(f"open findings: {len(document['open_findings'])}")
    for finding in document["open_findings"][:10]:
        lines.append(f"  - [{finding['severity']}] {finding['gate_id']}: {finding['summary']}")
    lines.append(f"human decisions pending: {len([d for d in document['human_decisions'] if d['status'] == 'pending'])}")
    lines.append(f"change requests: {len(document['change_requests'])}")
    for stub in document["change_requests"]:
        lines.append(f"  - {stub['change_request_id']}: {stub['target']}")
    return "\n".join(lines) + "\n"


def render_check_text(document: dict) -> str:
    lines = ["consolidated check"]
    for run in document["gates"]:
        outcome = run["outcome"]
        suffix = f" -- {run['reason']}" if run.get("reason") else ""
        lines.append(f"  gate {run['gate_id']}: {outcome}{suffix}")
    # chainlink #240: active unverifiable regions are reported as
    # scope-reduced, never as covered. They also appear as G14 findings;
    # this summary makes the region set visible before the bounded finding
    # preview.
    scope_reductions = document.get("scope_reductions") or []
    if scope_reductions:
        lines.append(f"scope-reduced obligations: {len(scope_reductions)} active region(s)")
        for reduction in scope_reductions:
            members = ", ".join(
                list(reduction.get("obligation_ids") or [])
                + list(reduction.get("functions") or [])
            )
            lines.append(
                f"  - {reduction['reduction_id']} [{reduction['relation']} on "
                f"{reduction['applies_to_cluster']}]: {members} "
                f"(verifier={reduction['verifier']} tool_version={reduction['tool_version']} "
                f"capability_gap={reduction['capability_gap']})"
            )
    # chainlink #225: the preview used to be the first 20 findings in the
    # consolidated (gate_id, subject, dedup_key) order, so a blocking
    # write-set finding sorted after a long run of info findings was absent
    # from the only text a pilot reads. A failing `check` then named an
    # unrelated medium G14 finding and nothing that explained exit 1. Keep
    # the preview bounded, but list every blocking finding first and say how
    # many findings were omitted.
    findings = document["findings"]
    blocking = [f for f in findings if f["severity"] in ("critical", "high")]
    preview = 20
    shown = blocking[:preview]
    remaining = [f for f in findings if f["severity"] not in ("critical", "high")]
    shown.extend(remaining[: max(preview - len(shown), 0)])
    lines.append(
        f"findings: {len(findings)}"
        + (f" ({len(blocking)} blocking)" if blocking else "")
    )
    for finding in shown:
        lines.append(
            f"  - [{finding['severity']}/{finding['authority']}] {finding['gate_id']}: "
            f"{finding['subject']}: {finding['reason']}"
        )
    omitted = len(findings) - len(shown)
    if omitted:
        omitted_blocking = len(blocking) - len([f for f in shown if f["severity"] in ("critical", "high")])
        lines.append(
            f"  ... {omitted} more finding(s)"
            + (f" ({omitted_blocking} blocking)" if omitted_blocking else "")
            + "; run with --json for the full list"
        )
    action = document["next_action"]
    if action is None:
        lines.append("next action: (none)")
    elif action["kind"] == "automated-command":
        lines.append(f"next action: [{action['action_id']}] {action['description']}")
        lines.append(f"  run: {action['command']}")
        lines.append(f"  missing: {action['missing']} (supplied by {action['supplied_by']})")
    else:
        lines.append(f"next action ({action['kind']}): {action['description']}")
        lines.append(f"  missing: {action['missing']} (supplied by {action['supplied_by']})")
    for prerequisite in action.get("prerequisite", []) if action else []:
        command = f" -- {prerequisite['command']}" if prerequisite.get("command") else ""
        lines.append(
            f"  prerequisite ({prerequisite['supplied_by']}): "
            f"{prerequisite['missing']}{command}"
        )
    lines.append(f"change-request stubs: {len(document['change_request_stubs'])}")
    lines.append(f"result: exit_code={document['result']['exit_code']} conditions={document['result']['conditions']}")
    return "\n".join(lines) + "\n"


def render_next_action_text(document: dict) -> str:
    action = document["next_action"]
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
