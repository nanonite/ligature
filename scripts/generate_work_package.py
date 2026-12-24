#!/usr/bin/env python3
"""Authorized Stage 7 work-package generation (chainlink #122).

The command boundary lives here rather than in the derivation module:
``work_package_manifest`` is pure, while this module loads validated
workspace authority, checks an issue-scoped capability, writes one canonical
manifest atomically, and appends the protected-write audit event.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import stat
import subprocess
import sys
try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib  # type: ignore[no-redef]
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))

import input_domain_spec
import next_action
import resources
import scope_reduction
import validate_boundary_contracts
import validate_bridge
import validate_closure
import validate_concept_spec
import validate_exemption
import validate_interaction
import validate_promotion_receipt
import validate_protocol_debt
import validate_work_package
import work_package_manifest
import write_authorization
from atomic_write import write_atomically
from manifest_input import ManifestInputError, read_manifest_text
from project_descriptor import (
    boundary_dir_for,
    boundary_dirs_for_descriptor,
    bridge_dir_for,
    exemption_dir_for,
    interaction_dir_for,
    load_project_descriptor,
    protocol_debt_dir_for,
)
from schema_utils import make_validator

AUDIT_EVENT = "work-package-generation"
AUDIT_SCHEMA_VERSION = "1.0"
MANIFEST_DIR = "ci/manifest"
HASH_PREFIX = "sha256:"


class GenerationError(Exception):
    """User-facing refusal with a stable JSON error code."""

    def __init__(
        self,
        code: str,
        message: str,
        required_inputs: list[str] | None = None,
        next_action: dict | None = None,
    ):
        super().__init__(message)
        self.code = code
        self.required_inputs = required_inputs or []
        self.next_action = next_action


@dataclass(frozen=True)
class GenerationResult:
    record: dict[str, Any]
    manifest: dict[str, Any]
    findings: list[Any]


def _is_error(finding: Any) -> bool:
    return getattr(finding, "severity", "error") == "error"


def _finding_text(findings: list[Any]) -> str:
    return "; ".join(str(finding) for finding in findings[:8])


def _git_head(workspace: Path) -> str:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel", "HEAD"],
            cwd=workspace,
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GenerationError(
            "git-head-unavailable",
            f"cannot read repository HEAD for {workspace}: {exc}",
            ["a Git workspace with a committed HEAD"],
        ) from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise GenerationError(
            "git-head-unavailable",
            f"cannot read repository HEAD for {workspace}"
            + (f": {detail[-500:]!r}" if detail else ""),
            ["a Git workspace with a committed HEAD"],
        )
    lines = result.stdout.splitlines()
    if len(lines) != 2 or Path(lines[0]).resolve() != workspace.resolve():
        raise GenerationError(
            "workspace-not-git-root",
            f"--workspace must be the Git repository root (resolved Git root: "
            f"{lines[0] if lines else '(unavailable)'})",
            ["--workspace set to the repository root"],
        )
    commit = lines[1].strip().lower()
    if not commit or any(char not in "0123456789abcdef" for char in commit):
        raise GenerationError(
            "git-head-unavailable", "Git returned an invalid HEAD commit"
        )
    return commit


def _load_plan(path: Path) -> work_package_manifest.WorkPackageRequest:
    try:
        text = read_manifest_text(path, "work-package plan")
    except (ManifestInputError, UnicodeDecodeError) as exc:
        raise GenerationError(
            "invalid-plan-path", str(exc), ["--plan <JSON-or-YAML-file>"]
        ) from exc
    try:
        if path.suffix.lower() in {".yaml", ".yml"}:
            import yaml

            data = yaml.safe_load(text)
        else:
            data = json.loads(text)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise GenerationError(
            "invalid-plan",
            f"cannot parse plan {path}: {exc}",
            ["a valid JSON or YAML plan"],
        ) from exc
    except Exception as exc:
        # PyYAML exposes YAML errors from a separate package-specific type;
        # keep parser exceptions out of the CLI traceback surface.
        if exc.__class__.__module__.startswith("yaml"):
            raise GenerationError(
                "invalid-plan",
                f"cannot parse plan {path}: {exc}",
                ["a valid JSON or YAML plan"],
            ) from exc
        raise
    try:
        return work_package_manifest.WorkPackageRequest.from_mapping(data)
    except work_package_manifest.ManifestDerivationError as exc:
        raise GenerationError(
            exc.code, str(exc), ["a schema-shaped Stage 7 plan"]
        ) from exc


def _load_approved_concept_specs(
    workspace: Path, descriptor: dict[str, Any]
) -> list[dict[str, Any]]:
    """Every genuinely *approved* concept spec under the descriptor's own
    `specs_search_root`s.

    Approval is the point: a standalone obligation's assurance requirement is
    read from a reviewed constraint, so an unreviewed or schema-invalid spec
    must never become an authoritative source (chainlink #162). Deprecated
    artifact directories (`_interactions`, `_boundaries`, ...) are skipped the
    same way every other discovery pass skips them, so a witness or boundary
    file's top-level `concept` field can never masquerade as a concept spec.
    Discovery is permissive on absence: a project with no concept specs simply
    has no standalone source, and the derivation refuses by name if an
    obligation needs one."""
    validator = validate_concept_spec.load_validator()
    roots = sorted(
        {
            (workspace / crate["specs_search_root"]).resolve()
            for crate in descriptor.get("crates", [])
        }
    )
    specs: list[dict[str, Any]] = []
    for root in roots:
        if not root.is_dir():
            continue
        for path in sorted(root.glob("**/*.json")):
            relative_parts = path.relative_to(root).parts[:-1]
            if any(part.startswith("_") for part in relative_parts):
                continue
            try:
                data = json.loads(path.read_text())
            except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                continue
            if not isinstance(data, dict) or not isinstance(data.get("concept"), str):
                continue
            if list(validator.iter_errors(data)):
                continue
            specs.append(data)
    return specs


def _load_authoritative_state(
    workspace: Path,
    descriptor_path: Path,
    *,
    toolchain: str,
    target: str,
    features: list[str],
) -> work_package_manifest.AuthoritativeState:
    """Load only canonical artifacts accepted by their existing validators."""
    workspace = workspace.resolve()
    try:
        descriptor = load_project_descriptor(descriptor_path)
    except Exception as exc:
        raise GenerationError(
            "invalid-descriptor",
            f"cannot load project descriptor: {exc}",
            ["a valid --descriptor"],
        ) from exc

    closure_dir = workspace / "specs" / "_closure"
    try:
        closure_findings = validate_closure.validate_workspace(workspace, closure_dir)
        closure_artifacts = validate_closure.load_cluster_artifacts(workspace)
    except (OSError, ValueError) as exc:
        raise GenerationError(
            "invalid-closure-input", f"cannot validate closure inputs: {exc}"
        ) from exc
    closure_errors = [finding for finding in closure_findings if _is_error(finding)]
    if closure_errors:
        raise GenerationError("invalid-closure-input", _finding_text(closure_errors))
    closure_profiles = tuple(
        value
        for cluster in sorted(closure_artifacts)
        for kind, (_path, value) in sorted(closure_artifacts[cluster].items())
        if kind == "profile"
    )

    promotion_dir = workspace / "specs" / "_promotions"
    promotion_receipts: list[dict[str, Any]] = []
    if promotion_dir.exists():
        if not promotion_dir.is_dir():
            raise GenerationError(
                "invalid-promotion-input",
                f"promotion path is not a directory: {promotion_dir}",
            )
        validator = validate_promotion_receipt.load_validator()
        for path in sorted(
            p
            for p in promotion_dir.iterdir()
            if p.is_file() and p.suffix.lower() in {".json", ".yaml", ".yml"}
        ):
            findings = validate_promotion_receipt.validate_file(
                path, validator, workspace, descriptor
            )
            receipt_errors = [finding for finding in findings if _is_error(finding)]
            if receipt_errors:
                raise GenerationError(
                    "invalid-promotion-input",
                    f"promotion receipt {path} is invalid: {_finding_text(receipt_errors)}",
                )
            try:
                data = validate_promotion_receipt._load_receipt(path)
            except (
                OSError,
                UnicodeDecodeError,
                json.JSONDecodeError,
                yaml.YAMLError,
            ) as exc:
                raise GenerationError(
                    "invalid-promotion-input",
                    f"cannot read validated promotion receipt {path}: {exc}",
                ) from exc
            if isinstance(data, dict):
                promotion_receipts.append(data)

    concept_specs = _load_approved_concept_specs(workspace, descriptor)

    boundaries: list[dict[str, Any]] = []
    interactions: list[dict[str, Any]] = []
    bridges: list[dict[str, Any]] = []
    for crate in descriptor.get("crates", []):
        crate_root = workspace / crate["crate_dir"]
        try:
            crate_root.resolve().relative_to(workspace)
            (workspace / crate["specs_search_root"]).resolve().relative_to(workspace)
        except (OSError, RuntimeError, ValueError) as exc:
            raise GenerationError(
                "unsafe-descriptor-path",
                f"crate or specs_search_root for {crate['crate_dir']!r} resolves outside the workspace",
            ) from exc
        if not crate_root.is_dir():
            continue
        specs_root = workspace / crate["specs_search_root"]
        boundary_dir = boundary_dir_for(crate, workspace)
        interaction_dir = interaction_dir_for(crate, workspace)
        exemption_dir = exemption_dir_for(crate, workspace)
        debt_dir = protocol_debt_dir_for(crate, workspace)
        bridge_dir = bridge_dir_for(crate, workspace)

        boundary_lookup = validate_boundary_contracts.load_boundaries_by_id(
            boundary_dir, specs_root, workspace
        )
        boundaries.extend(boundary_lookup.values())
        interaction_lookup = validate_interaction.load_interactions_by_id(
            interaction_dir
        )
        debt_ids = validate_protocol_debt.valid_interaction_ids_from_crate(
            crate_root, debt_dir, interaction_lookup
        )
        exemption_ids = validate_exemption.valid_exemption_interaction_ids_from_crate(
            crate_root, exemption_dir, interaction_lookup
        )
        boundary_edges = validate_boundary_contracts.valid_boundary_edges_from_crate(
            crate_root, boundary_dir, specs_root, workspace
        )
        interaction_findings = validate_interaction.validate_crate(
            crate_root, interaction_dir, debt_ids, boundary_edges, exemption_ids
        )
        invalid_interactions = {
            Path(finding.path).resolve()
            for finding in interaction_findings
            if _is_error(finding) and getattr(finding, "path", None) is not None
        }
        if interaction_dir.is_dir():
            for path in sorted(interaction_dir.iterdir()):
                if (
                    not path.is_file()
                    or path.suffix.lower() != ".json"
                    or path.resolve() in invalid_interactions
                ):
                    continue
                if path.stem not in interaction_lookup:
                    continue
                try:
                    data = json.loads(path.read_text())
                except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                    continue
                if isinstance(data, dict):
                    interactions.append(data)

        bridge_findings = validate_bridge.validate_crate(
            crate_root, bridge_dir, boundary_lookup
        )
        invalid_bridges = {
            Path(finding.path).resolve()
            for finding in bridge_findings
            if _is_error(finding) and getattr(finding, "path", None) is not None
        }
        if bridge_dir.is_dir():
            for path in sorted(bridge_dir.iterdir()):
                if (
                    not path.is_file()
                    or path.suffix.lower() != ".json"
                    or path.resolve() in invalid_bridges
                ):
                    continue
                try:
                    data = json.loads(path.read_text())
                except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                    continue
                if isinstance(data, dict):
                    bridges.append(data)

    return work_package_manifest.AuthoritativeState(
        descriptor=descriptor,
        closure_profiles=tuple(closure_profiles),
        promotion_receipts=tuple(promotion_receipts),
        boundary_contracts=tuple(boundaries),
        interactions=tuple(interactions),
        bridge_specs=tuple(bridges),
        concept_specs=tuple(concept_specs),
        base_commit=_git_head(workspace),
        toolchain=toolchain,
        target=target,
        features=tuple(sorted(set(features))),
        workspace_root=workspace,
    )


def _package_crate_dirs(
    descriptor: dict[str, Any], functions: tuple[str, ...] | list[str]
) -> list[str]:
    """Crates whose Rust identifiers the plan's function paths begin with."""
    by_name: dict[str, str] = {}
    for crate in descriptor.get("crates") or []:
        if not isinstance(crate, dict):
            continue
        crate_dir = crate.get("crate_dir")
        if not isinstance(crate_dir, str) or not crate_dir:
            continue
        by_name.setdefault(Path(crate_dir).name.replace("-", "_"), crate_dir)
    return sorted(
        {
            by_name[function.split("::", 1)[0]]
            for function in functions
            if isinstance(function, str)
            and "::" in function
            and function.split("::", 1)[0] in by_name
        }
    )


def _metadata_package_features(
    data: Any, manifest: Path, crate_dir: str
) -> tuple[str, ...]:
    """Declared feature names for the package whose manifest is ``manifest``.

    Cargo's metadata ``features`` map is the authority. It also lists the
    implicit features generated for optional dependencies, so those names are
    accepted without a literal ``[features]`` entry.
    """
    packages = data.get("packages") if isinstance(data, dict) else None
    if not isinstance(packages, list):
        raise GenerationError(
            "feature-metadata-unavailable",
            f"cargo metadata for crate {crate_dir!r} returned no package list",
        )
    package = next(
        (
            entry
            for entry in packages
            if isinstance(entry, dict)
            and Path(str(entry.get("manifest_path", ""))).resolve() == manifest
        ),
        None,
    )
    if package is None:
        raise GenerationError(
            "feature-metadata-unavailable",
            f"cargo metadata for crate {crate_dir!r} did not report {manifest} as a package",
        )
    declared = package.get("features")
    if not isinstance(declared, dict):
        return ()
    return tuple(
        sorted(name for name in declared if isinstance(name, str) and name)
    )


def _cargo_declared_features(
    workspace: Path, crate_dir: str, target: str
) -> tuple[str, ...]:
    """Read one crate's declared Cargo feature names without resolving deps.

    ``--offline --no-deps`` makes the read safe for an installed CLI: it cannot
    create or update ``Cargo.lock`` and never contacts a registry.
    """
    workspace = workspace.resolve()
    manifest = (workspace / crate_dir / "Cargo.toml").resolve()
    if not manifest.is_file():
        raise GenerationError(
            "feature-metadata-unavailable",
            f"cannot validate --feature for crate {crate_dir!r}: no Cargo.toml at {manifest}",
            [f"a Cargo.toml for crate {crate_dir!r}"],
        )
    argv = [
        "cargo",
        "metadata",
        "--format-version",
        "1",
        "--offline",
        "--no-deps",
        "--filter-platform",
        target,
        "--manifest-path",
        str(manifest),
    ]
    try:
        completed = subprocess.run(
            argv,
            cwd=str(manifest.parent),
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GenerationError(
            "feature-metadata-unavailable",
            f"cannot read Cargo features for crate {crate_dir!r}: "
            f"cargo metadata could not run: {exc}",
            ["cargo on PATH", f"a readable Cargo.toml for crate {crate_dir!r}"],
        ) from exc
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()
        raise GenerationError(
            "feature-metadata-unavailable",
            f"cannot read Cargo features for crate {crate_dir!r}: "
            f"cargo metadata failed: {detail[:800]}",
            ["a readable Cargo.toml", "cargo metadata succeeding offline"],
        )
    try:
        data = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise GenerationError(
            "feature-metadata-unavailable",
            f"cannot read Cargo features for crate {crate_dir!r}: "
            f"cargo metadata returned invalid JSON: {exc}",
        ) from exc
    return _metadata_package_features(data, manifest, crate_dir)


def _validate_requested_features(
    workspace: Path,
    descriptor: dict[str, Any],
    functions: tuple[str, ...] | list[str],
    features: list[str],
    target: str,
) -> None:
    """Refuse a ``--feature`` no package crate declares, before any write.

    ``default`` is not a literal feature a crate has to declare: it names
    Cargo's default set (see ``verifier_run._cargo_feature_flags``), so it is
    always accepted and never sent to ``cargo metadata``. Any other name must
    be declared by every crate the plan's functions belong to; the
    metadata feature graph includes optional-dependency implicit features.
    """
    # `dep/feature` and `dep?/feature` forward a feature to a dependency; the
    # offline no-deps metadata cannot check them, so they are not validated here.
    explicit = sorted(
        {feature for feature in features if feature != "default" and "/" not in feature}
    )
    if not explicit:
        return
    crate_dirs = _package_crate_dirs(descriptor, functions)
    if not crate_dirs:
        # The manifest derivation owns the dangling-function refusal; there is
        # no crate here whose features could be checked.
        return
    declared = {
        crate_dir: _cargo_declared_features(workspace, crate_dir, target)
        for crate_dir in crate_dirs
    }
    # The verifier later runs one crate at a time, so a feature must be
    # declared by EVERY crate the plan's functions belong to.
    unknown = [
        feature
        for feature in explicit
        if any(feature not in names for names in declared.values())
    ]
    if not unknown:
        return
    described = "; ".join(
        f"{crate_dir} declares "
        + (", ".join(names) if names else "no [features] entries")
        for crate_dir, names in sorted(declared.items())
    )
    raise GenerationError(
        "unknown-feature",
        f"unknown --feature value(s) {', '.join(repr(name) for name in unknown)}: "
        f"{described}; each --feature must be declared by every crate the plan "
        f"covers ('default' is always accepted)",
    )


def _ledger_path(workspace: Path) -> Path:
    path = write_authorization.grant_ledger_path(workspace)
    resolved_root = workspace.resolve()
    try:
        path.resolve().relative_to(resolved_root)
        canonical_path = path.resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise GenerationError(
            "unsafe-ledger-path", f"write-grant ledger escapes the workspace: {path}"
        ) from exc
    if path.is_symlink():
        raise GenerationError(
            "unsafe-ledger-path", f"write-grant ledger must not be a symlink: {path}"
        )
    if canonical_path != workspace / write_authorization.GRANT_LEDGER_REL:
        raise GenerationError(
            "unsafe-ledger-path",
            f"write-grant ledger path has symlinked components: {path}",
        )
    return path


def _active_scope_reductions(workspace: Path) -> list[dict[str, Any]]:
    """Read #238's hash-chained unverifiable-region ledger.

    Generation must never narrow a manifest on the strength of a ledger it
    could not verify: a malformed line, an edited entry or a broken chain is
    a refusal, not an empty set. A missing ledger is the common, unchanged
    case and yields no reductions, so workspaces that never reduced scope
    generate byte-identically to before #239.
    """
    try:
        return scope_reduction.active_scope_reductions(workspace)
    except scope_reduction.ScopeReductionError as exc:
        raise GenerationError(
            "scope-reduction-ledger-invalid",
            f"cannot read the unverifiable-region ledger for {workspace}: {exc}",
            ["a verifiable ci/results/scope_reductions.jsonl (docs/scope-reduction-schema.json)"],
        ) from exc


def _read_ledger(
    fd: int, path: Path
) -> tuple[list[dict[str, Any]], write_authorization.GrantLedger]:
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        chunks = []
        while True:
            chunk = os.read(fd, 1024 * 1024)
            if not chunk:
                break
            chunks.append(chunk)
        raw = b"".join(chunks).decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise GenerationError(
            "ledger-unreadable", f"cannot read protected-write ledger {path}: {exc}"
        ) from exc
    rows: list[dict[str, Any]] = []
    ledger = write_authorization.GrantLedger(path=path)
    for number, line in enumerate(raw.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError as exc:
            raise GenerationError(
                "ledger-invalid",
                f"protected-write ledger line {number} is invalid JSON: {exc}",
            ) from exc
        if not isinstance(row, dict):
            raise GenerationError(
                "ledger-invalid",
                f"protected-write ledger line {number} is not an object",
            )
        rows.append(row)
        if row.get("event") != "grant":
            ledger.ignored += 1
            continue
        grant, reason = write_authorization.parse_grant(row, number)
        if grant is None:
            ledger.rejected.append(
                write_authorization.RejectedGrant(
                    number, reason or "unusable grant record"
                )
            )
        else:
            ledger.entries.append(grant)
    return rows, ledger


def _validate_audit_row(row: dict[str, Any], line: int) -> None:
    if row.get("event") == AUDIT_EVENT and (
        (row.get("result") == "upgraded" and row.get("command") != "migrate-work-package")
        or (row.get("result") != "upgraded" and row.get("command") != "generate-work-package")
    ):
        raise GenerationError(
            "ledger-invalid",
            f"protected-write ledger line {line} has a command/result mismatch",
        )
    if row.get("event") != AUDIT_EVENT:
        return
    schema = json.loads(
        resources.resource_path(
            "docs", "work-package-generation-audit-schema.json"
        ).read_text()
    )
    errors = sorted(
        make_validator(schema).iter_errors(row), key=lambda error: list(error.path)
    )
    if errors:
        details = "; ".join(error.message for error in errors[:4])
        raise GenerationError(
            "ledger-invalid",
            f"protected-write ledger line {line} has an invalid generation audit event: {details}",
        )
    expected_path = f"{MANIFEST_DIR}/{row['work_package']}.json"
    if row["path"] != expected_path:
        raise GenerationError(
            "ledger-invalid",
            f"protected-write ledger line {line} path does not match work_package",
        )


def _generation_history(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    history = []
    for line, row in enumerate(rows, start=1):
        _validate_audit_row(row, line)
        if row.get("event") == AUDIT_EVENT:
            history.append(row)
    return history


def _grant_for_generation(
    ledger: write_authorization.GrantLedger,
    descriptor: dict[str, Any],
    issue: int,
    target_rel: str,
    expected_grant_id: str | None,
    rows: list[dict[str, Any]],
    workspace: Path,
) -> write_authorization.Grant:
    write_set = descriptor.get("write_set") or {}
    protected_roots = (
        [
            value
            for value in write_set.get("protected_roots", [])
            if isinstance(value, str)
        ]
        if isinstance(write_set, dict)
        else []
    )
    allowed_roots = (
        [
            value
            for value in write_set.get("allowed_roots", [])
            if isinstance(value, str)
        ]
        if isinstance(write_set, dict)
        else []
    )
    if write_authorization.protecting_pattern(allowed_roots, target_rel) is not None:
        raise GenerationError(
            "target-already-allowed",
            f"{target_rel} is already under allowed_roots; a protected-write grant cannot authorize an allowed path",
        )
    protected_by = write_authorization.protecting_pattern(protected_roots, target_rel)
    if protected_by is None:
        raise GenerationError(
            "target-not-protected",
            f"no declared protected_roots pattern covers {target_rel}; the generator only consumes grants for protected writes",
        )
    protected_by = write_authorization.ledger_protected_by(
        protected_roots, write_authorization.GRANT_LEDGER_REL
    )
    if protected_by:
        raise GenerationError(
            "ledger-protected",
            f"write-grant ledger is inside protected root {protected_by!r}; it cannot authorize or audit a write",
        )
    statuses = ledger.statuses(
        issue=issue,
        supervisors=write_authorization.supervisor_authorities(descriptor),
        verifiers=write_authorization.verifier_agents(descriptor),
        ledger_protected=None,
        verification_ids=write_authorization.passing_verification_ids(workspace, descriptor),
    )
    duplicate_ids = {
        grant.grant_id
        for grant, status in statuses
        if status == write_authorization.STATUS_DUPLICATE and grant.covers(target_rel)
    }
    if duplicate_ids:
        raise GenerationError(
            "duplicate-grant",
            "duplicate grant record(s) cannot authorize generation: "
            + ", ".join(sorted(duplicate_ids)),
            ["one unique authorize-write record for the canonical target"],
        )
    active_exact = [
        grant
        for grant, status in statuses
        if status == write_authorization.STATUS_ACTIVE
        and grant.path_kind == write_authorization.PATH_KIND_EXACT
        and grant.path == target_rel
        and grant.op == write_authorization.OP_WRITE
    ]
    grant = active_exact[-1] if active_exact else None
    if grant is None:
        reasons = [
            f"{item.grant_id} ({status}, {item.op}, {item.path_kind})"
            for item, status in statuses
            if item.covers(target_rel)
        ]
        detail = "; nearby records: " + ", ".join(reasons) if reasons else ""
        raise GenerationError(
            "missing-or-invalid-grant",
            f"no active exact-path write grant for issue {issue} covers {target_rel}{detail}",
            [
                f"authorize-write --issue {issue} --path {target_rel} --op write --issuer <name>"
            ],
        )
    if expected_grant_id and grant.grant_id != expected_grant_id:
        raise GenerationError(
            "grant-id-mismatch",
            f"--grant-id {expected_grant_id!r} does not identify the active grant {grant.grant_id!r}",
        )
    prior = [
        entry
        for entry in _generation_history(rows)
        if entry["grant_id"] == grant.grant_id
    ]
    if any(entry["path"] != target_rel or entry["issue"] != issue for entry in prior):
        raise GenerationError(
            "grant-replayed",
            f"grant {grant.grant_id} already appears in a generation audit for another issue or path",
        )
    return grant


def _hash(raw: bytes | None) -> str | None:
    if raw is None:
        return None
    return HASH_PREFIX + hashlib.sha256(raw).hexdigest()


def _require_generated_manifest(
    existing: bytes, request: work_package_manifest.WorkPackageRequest, rel: str
) -> None:
    """`--regenerate` may only replace this package's own generated manifest.

    A hand-edited or unrelated file at the canonical path is not a generated
    manifest, and replacing it would launder an edit into the audit trail
    (chainlink #164). This checks *identity only*: the document parses as
    JSON, declares the manifest schema, and names the same work package the
    target path is derived from -- so a second package identity cannot be
    substituted for this one. The caller must additionally bind the exact
    existing bytes to the latest grant-backed generation event
    (`_prior_generation`); identity alone would accept a same-package edit."""
    try:
        data = json.loads(existing.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        data = None
    if (
        not isinstance(data, dict)
        or data.get("schema") != work_package_manifest.SCHEMA_ID
        or data.get("work_package") != request.work_package
    ):
        raise GenerationError(
            "target-not-generated",
            f"{rel} already exists but is not a generated work-package-manifest/1.0 for "
            f"{request.work_package!r}; --regenerate only replaces this package's own generated "
            "manifest, and the existing bytes were left untouched",
            [
                "an existing manifest generated by this command",
                "a different work-package id for a new package",
            ],
        )


def _prior_generation(
    history: list[dict[str, Any]],
    rows: list[dict[str, Any]],
    descriptor: dict[str, Any],
    rel: str,
) -> dict[str, Any] | None:
    """The latest grant-backed *write* to ``rel``, or ``None`` when none exists.

    Regeneration integrity rests on the workspace's append-only audit ledger
    (chainlink #164). Only an event that actually produced the manifest --
    ``created``, ``regenerated`` or ``adopted`` -- establishes provenance; an
    ``unchanged`` no-op cannot, because it writes no bytes and would otherwise
    let a run that merely observed an edited file bless it. The *latest* such
    event is authoritative, so restoring an older generated byte string (whose
    hash once matched an earlier event) cannot authorize a rollback.

    The latest write must be backed by exactly one preceding grant that
    covered its exact path and issue *at the recorded instant*. The grant may
    have expired since -- historical provenance is judged against
    ``recorded_at``, not the clock now -- but a ledger row naming a generation
    that no matching grant ever authorized is an orphan record, not
    provenance, and is refused. The ledger is trusted workspace audit state,
    not a cryptographically signed history: an actor who can forge both the
    ledger and the manifest is outside this hash-consistency check's boundary.
    """
    writes = [
        row
        for row in history
        if row["path"] == rel
        and row["result"] in {"created", "regenerated", "adopted", "upgraded"}
    ]
    if not writes:
        return None
    prior = writes[-1]
    index = next(i for i, row in enumerate(rows) if row is prior)
    grants: list[write_authorization.Grant] = []
    for line, row in enumerate(rows[:index], start=1):
        if row.get("event") != "grant" or row.get("grant_id") != prior["grant_id"]:
            continue
        grant, _reason = write_authorization.parse_grant(row, line)
        if grant is not None:
            grants.append(grant)
    if len(grants) != 1:
        raise GenerationError(
            "target-provenance-invalid",
            f"the latest generation audit for {rel} has no unique preceding "
            "exact-path grant; the existing bytes were left untouched",
        )
    grant = grants[0]
    recorded = datetime.fromisoformat(prior["recorded_at"].replace("Z", "+00:00"))
    if not (
        grant.path == rel
        and grant.path_kind == write_authorization.PATH_KIND_EXACT
        and grant.op == write_authorization.OP_WRITE
        and grant.issue == prior["issue"]
        and datetime.fromisoformat(grant.issued_at)
        <= recorded
        < datetime.fromisoformat(grant.expires_at)
        and (
            grant.issuer_kind == write_authorization.ISSUER_KIND_HUMAN
            or grant.issuer in write_authorization.supervisor_authorities(descriptor)
        )
    ):
        raise GenerationError(
            "target-provenance-invalid",
            f"the latest generation audit for {rel} is not backed by an "
            "exact-path grant valid for its issue at the recorded time; the "
            "existing bytes were left untouched",
        )
    return prior


def _restore_manifest(destination: Path, prior: bytes | None) -> None:
    """Put back exactly what was at `destination` before a failed write: the
    prior bytes when there were any, or nothing when the file is new. Every
    regeneration refusal path must preserve the old manifest."""
    try:
        if prior is None:
            destination.unlink()
        else:
            write_atomically(destination, prior.decode("utf-8"))
    except (OSError, UnicodeDecodeError):
        pass


def _append_audit(fd: int, record: dict[str, Any]) -> None:
    encoded = (
        json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        + "\n"
    ).encode("utf-8")
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("ledger is not a regular file")
        view = memoryview(encoded)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("ledger append made no progress")
            view = view[written:]
        os.fsync(fd)
    except OSError as exc:
        raise GenerationError(
            "audit-write-failed", f"cannot append protected-write audit record: {exc}"
        ) from exc


def generate(
    *,
    workspace: Path,
    descriptor_path: Path,
    plan_path: Path,
    issue: int,
    toolchain: str,
    target: str,
    features: list[str],
    grant_id: str | None = None,
    regenerate: bool = False,
    adopt_existing: bool = False,
) -> GenerationResult:
    """Generate one validated, authorized canonical Stage 7 manifest.

    With ``regenerate=True`` an existing *generated* manifest at the canonical
    path may be atomically replaced when the derived candidate differs
    (chainlink #164). The candidate is validated in full before any write, the
    existing bytes are kept if any step refuses, the prior identity must match
    this package, and the existing bytes must match the latest grant-backed
    generation event for this exact path -- so a same-package edit, a rollback
    to older generated bytes, a deletion, or a silently adopted no-op all fail
    closed. ``adopt_existing=True`` is the sanctioned path for a legacy
    manifest with no generation provenance: it records an ``adopted`` event
    only when the existing bytes are byte-identical to the fully validated
    candidate, never rewrites them, and cannot bless an arbitrary edit. A
    grant that already authorized a change to this path cannot authorize
    another -- so a regeneration is as grant-bound and as auditable as the
    original creation."""
    workspace = workspace.resolve()
    if issue < 1:
        raise GenerationError(
            "invalid-issue", "--issue must be a positive integer", ["--issue N"]
        )
    if not toolchain.strip() or not target.strip():
        raise GenerationError(
            "missing-configuration",
            "toolchain and target must be non-empty",
            ["--toolchain VALUE", "--target TRIPLE"],
        )
    if len(features) != len(set(features)):
        raise GenerationError("duplicate-feature", "--feature values must be unique")

    request = _load_plan(plan_path)
    if request.issue != f"chainlink:{issue}":
        raise GenerationError(
            "issue-mismatch",
            f"plan issue {request.issue!r} does not match --issue {issue}",
            ["a plan whose issue equals --issue N"],
        )
    scope_reductions = _active_scope_reductions(workspace)
    state = _load_authoritative_state(
        workspace,
        descriptor_path,
        toolchain=toolchain,
        target=target,
        features=features,
    )
    _validate_requested_features(
        workspace, state.descriptor, request.functions, features, target
    )
    try:
        manifest = work_package_manifest.derive_manifest(
            request, state, scope_reductions=scope_reductions
        )
        rendered = work_package_manifest.render_manifest(manifest)
    except work_package_manifest.ManifestDerivationError as exc:
        message = str(exc)
        if exc.code == "missing-source" and "no promotion receipt found for" in message:
            # chainlink #236: name the human accept-promotion checkpoint and
            # the approved Stage 3 artifacts it consumes, instead of a
            # generic five-input list a worker cannot act on.
            action = next_action.promotion_receipt_next_action(request.cluster)
            required_inputs = next_action.promotion_receipt_required_inputs(
                request.cluster
            )
        else:
            action = None
            required_inputs = [
                "valid canonical closure, promotion, interaction, boundary, and bridge inputs"
            ]
        raise GenerationError(
            exc.code,
            message,
            required_inputs,
            next_action=action,
        ) from exc
    findings = work_package_manifest.validate_derived_manifest(
        manifest,
        workspace,
        specs_search_root=workspace,
        allowed_boundary_dirs=boundary_dirs_for_descriptor(state.descriptor, workspace),
    )
    errors = [finding for finding in findings if _is_error(finding)]
    if errors:
        raise GenerationError(
            "derived-manifest-invalid",
            _finding_text(errors),
            ["a derived manifest that passes validate-work-package"],
        )

    rel = f"{MANIFEST_DIR}/{request.work_package}.json"
    destination = workspace / rel
    try:
        destination.parent.resolve().relative_to(workspace)
    except ValueError as exc:
        raise GenerationError(
            "unsafe-target", f"canonical target escapes the workspace: {destination}"
        ) from exc
    if destination.parent.resolve() != workspace / MANIFEST_DIR:
        raise GenerationError(
            "unsafe-target",
            f"canonical target directory has symlinked components: {destination.parent}",
        )
    if destination.is_symlink():
        raise GenerationError(
            "unsafe-target", f"canonical target must not be a symlink: {destination}"
        )

    ledger_path = _ledger_path(workspace)
    try:
        ledger_fd = os.open(
            ledger_path, os.O_RDWR | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        )
    except FileNotFoundError as exc:
        raise GenerationError(
            "missing-or-invalid-grant",
            f"no protected-write ledger exists, so no grant can authorize {rel}",
            [
                f"authorize-write --issue {issue} --path {rel} --op write --issuer <name>"
            ],
        ) from exc
    except OSError as exc:
        raise GenerationError(
            "ledger-unreadable",
            f"cannot open protected-write ledger {ledger_path}: {exc}",
            ["an active write grant in ci/results/protected-writes.jsonl"],
        ) from exc
    try:
        fcntl.flock(ledger_fd, fcntl.LOCK_EX)
        if not stat.S_ISREG(os.fstat(ledger_fd).st_mode):
            raise GenerationError(
                "unsafe-ledger-path",
                f"protected-write ledger is not a regular file: {ledger_path}",
            )
        ledger_stat = os.stat(ledger_path, follow_symlinks=False)
        fd_stat = os.fstat(ledger_fd)
        if (ledger_stat.st_dev, ledger_stat.st_ino) != (fd_stat.st_dev, fd_stat.st_ino):
            raise GenerationError(
                "unsafe-ledger-path",
                f"protected-write ledger changed while opening it: {ledger_path}",
            )
        if os.fstat(ledger_fd).st_nlink != 1:
            raise GenerationError(
                "unsafe-ledger-path",
                f"protected-write ledger has multiple hard links: {ledger_path}",
            )
        rows, ledger = _read_ledger(ledger_fd, ledger_path)
        grant = _grant_for_generation(
            ledger, state.descriptor, issue, rel, grant_id, rows, workspace
        )
        try:
            existing = destination.read_bytes()
        except FileNotFoundError:
            existing = None
        except OSError as exc:
            raise GenerationError(
                "target-unreadable",
                f"cannot read canonical target {destination}: {exc}",
            ) from exc

        existing_hash = _hash(existing)
        after_hash = _hash(rendered)
        changes_existing = existing is not None and existing != rendered
        if changes_existing and not regenerate:
            raise GenerationError(
                "target-conflict",
                f"{rel} already exists with different bytes; it was left untouched",
                [
                    "a new work-package id or operator review of the existing manifest",
                    f"`generate-work-package --regenerate` to update {rel} in place under a fresh grant",
                ],
            )
        history = _generation_history(rows)
        prior = _prior_generation(history, rows, state.descriptor, rel)
        if existing is not None:
            _require_generated_manifest(existing, request, rel)
            if prior is None:
                if not adopt_existing:
                    raise GenerationError(
                        "target-provenance-missing",
                        f"{rel} has no prior generation provenance, so its bytes cannot be "
                        "trusted; the existing bytes were left untouched",
                        [
                            f"restore the last generated bytes for {rel}, or",
                            f"`generate-work-package --adopt-existing` under a fresh exact-path "
                            f"grant when the existing bytes are exactly the fully validated candidate",
                        ],
                    )
            elif existing_hash != prior["after_hash"]:
                raise GenerationError(
                    "target-provenance-mismatch",
                    f"{rel} does not match its latest generation provenance "
                    f"(recorded {prior['after_hash']}, found {existing_hash}); the bytes were "
                    "edited or rolled back after generation and were left untouched",
                    [
                        "restore the last generated bytes for this canonical path",
                        "review the conflict instead of regenerating over it",
                    ],
                )
        if adopt_existing and (existing is None or prior is not None or changes_existing):
            raise GenerationError(
                "target-adoption-refused",
                "--adopt-existing requires an existing manifest without prior generation "
                "provenance whose bytes exactly equal the fully validated candidate; no "
                "manifest or audit record was changed",
            )
        used = [entry for entry in history if entry["grant_id"] == grant.grant_id]
        if (existing is None or changes_existing or adopt_existing) and used:
            raise GenerationError(
                "grant-replayed",
                f"grant {grant.grant_id} already authorized a prior write to {rel}; "
                "each creation or regeneration needs a fresh grant",
            )
        if existing is None and prior is not None:
            raise GenerationError(
                "target-generation-missing",
                f"{rel} was previously generated but is now missing; deletion cannot bypass "
                "provenance, so the file was left absent",
                [
                    f"restore the last generated bytes for {rel} before regenerating",
                ],
            )

        if adopt_existing:
            outcome = "adopted"
        elif existing is None:
            outcome = "created"
        elif changes_existing:
            outcome = "regenerated"
        else:
            outcome = "unchanged"
        record = {
            "event": AUDIT_EVENT,
            "schema_version": AUDIT_SCHEMA_VERSION,
            "issue": issue,
            "work_package": request.work_package,
            "grant_id": grant.grant_id,
            "path": rel,
            "before_hash": existing_hash,
            "after_hash": after_hash,
            "result": outcome,
            "command": "generate-work-package",
            "command_result": 0,
            "recorded_at": datetime.now(timezone.utc)
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z"),
        }
        reduced_ids = manifest["provenance"].get("scope_reductions")
        if reduced_ids:
            record["scope_reductions"] = reduced_ids
        _validate_audit_row(record, 0)
        if existing is None or changes_existing:
            try:
                write_atomically(destination, rendered.decode("utf-8"))
            except OSError as exc:
                raise GenerationError(
                    "atomic-write-failed", f"could not atomically write {rel}: {exc}"
                ) from exc
        prior_specs: list[tuple[Path, bytes | None]] = []
        try:
            prior_specs = input_domain_spec.ensure_spec_files(
                workspace,
                manifest,
                overwrite=existing is None or changes_existing or regenerate,
            )
        except input_domain_spec.InputDomainSpecError as exc:
            if existing is None or changes_existing:
                _restore_manifest(destination, existing)
            raise GenerationError(
                "input-domain-spec-write-failed", str(exc)
            ) from exc
        except OSError as exc:
            if existing is None or changes_existing:
                _restore_manifest(destination, existing)
            raise GenerationError(
                "input-domain-spec-write-failed",
                f"could not write the generated input-domain spec: {exc}",
            ) from exc
        try:
            written_bytes = destination.read_bytes()
        except OSError as exc:
            _restore_manifest(destination, existing)
            input_domain_spec.restore_spec_files(prior_specs)
            raise GenerationError(
                "write-verification-failed",
                f"cannot verify generated file {rel}: {exc}",
            ) from exc
        if written_bytes != rendered:
            _restore_manifest(destination, existing)
            input_domain_spec.restore_spec_files(prior_specs)
            raise GenerationError(
                "write-verification-failed",
                f"bytes at {rel} differ from the canonical renderer output; refusing to audit them",
            )
        record["after_hash"] = _hash(written_bytes)
        try:
            _append_audit(ledger_fd, record)
        except GenerationError:
            try:
                if (
                    destination.is_file()
                    and _hash(destination.read_bytes()) == after_hash
                ):
                    _restore_manifest(destination, existing)
            except OSError:
                pass
            input_domain_spec.restore_spec_files(prior_specs)
            raise
        return GenerationResult(record=record, manifest=manifest, findings=findings)
    finally:
        try:
            fcntl.flock(ledger_fd, fcntl.LOCK_UN)
        finally:
            os.close(ledger_fd)


def upgrade_legacy_functions(
    *, workspace: Path, descriptor_path: Path, issue: int,
    grant_id: str | None = None,
) -> GenerationResult:
    """Qualify legacy bare functions under an exact-path grant.

    The crate is inferred only when the manifest's allowed write roots select
    one descriptor crate (or the descriptor has one crate). Any ambiguity
    refuses. No obligation, assurance or requires/ensures field is derived or
    edited; the candidate is validated before the atomic write and audit.
    """
    workspace = workspace.resolve()
    if issue < 1:
        raise GenerationError("invalid-issue", "--issue must be a positive integer")
    descriptor = load_project_descriptor(descriptor_path)
    manifest_dir = workspace / MANIFEST_DIR
    if manifest_dir.is_symlink() or manifest_dir.resolve() != manifest_dir:
        raise GenerationError("unsafe-target", "manifest directory has symlinked components")
    matches = []
    for path in sorted(manifest_dir.glob("WP-*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if isinstance(data, dict) and data.get("issue") == f"chainlink:{issue}":
            matches.append((path, data))
    if len(matches) != 1:
        raise GenerationError(
            "manifest-ambiguous",
            f"issue {issue} must identify exactly one WP manifest; found {len(matches)}",
        )
    path, original = matches[0]
    rel = path.relative_to(workspace).as_posix()
    if original.get("schema") != work_package_manifest.SCHEMA_ID:
        raise GenerationError("invalid-manifest", "unsupported work-package manifest schema")
    functions = original.get("functions")
    if not isinstance(functions, list) or any(not isinstance(name, str) for name in functions):
        raise GenerationError("invalid-manifest", "functions must be an array of strings")
    if not any("::" not in name for name in functions):
        raise GenerationError("no-legacy-functions", "manifest has no bare function names")

    allowed = ((original.get("write_policy") or {}).get("allowed_write_set") or [])
    crates = descriptor.get("crates", [])
    def crate_identifier(crate_dir: str) -> str:
        if crate_dir != ".":
            return Path(crate_dir).name.replace("-", "_")
        try:
            cargo_data = tomllib.loads(
                (workspace / "Cargo.toml").read_text(encoding="utf-8")
            )
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
            return ""
        package_name = (cargo_data.get("package") or {}).get("name")
        return package_name.replace("-", "_") if isinstance(package_name, str) else ""

    candidates = []
    for crate in crates:
        crate_dir = crate.get("crate_dir")
        if not isinstance(crate_dir, str):
            continue
        crate_name = crate_identifier(crate_dir)
        if crate_dir == ".":
            matches_allowed_root = any(
                isinstance(pattern, str) and pattern and not pattern.startswith("../")
                for pattern in allowed
            )
        else:
            matches_allowed_root = any(
                isinstance(pattern, str)
                and (pattern == crate_dir or pattern.startswith(crate_dir.rstrip("/") + "/"))
                for pattern in allowed
            )
        if matches_allowed_root and crate_name:
            candidates.append(crate_name)
    if not candidates and len(crates) == 1 and isinstance(crates[0].get("crate_dir"), str):
        crate_name = crate_identifier(crates[0]["crate_dir"])
        candidates = [crate_name] if crate_name else []
    candidates = sorted(set(candidates))
    if len(candidates) != 1:
        raise GenerationError(
            "function-crate-ambiguous",
            "allowed_write_set does not identify one crate for legacy functions: "
            + (", ".join(candidates) or "none"),
        )
    crate_id = candidates[0]
    candidate = json.loads(json.dumps(original))
    candidate["functions"] = [
        f"{crate_id}::{name}" if "::" not in name else name for name in functions
    ]
    if len(candidate["functions"]) != len(set(candidate["functions"])):
        raise GenerationError("duplicate-function", "upgrade creates duplicate functions")
    for field in ("obligations", "definition_of_done", "trusted_assumptions"):
        if candidate.get(field) != original.get(field):
            raise GenerationError("migration-scope-changed", f"upgrade changed {field}")

    findings = validate_work_package.validate_data(
        path, candidate, validate_work_package.load_validator(), workspace,
        specs_search_root=workspace,
        allowed_boundary_dirs=boundary_dirs_for_descriptor(descriptor, workspace),
        descriptor=descriptor,
    )
    errors = [finding for finding in findings if _is_error(finding)]
    if errors:
        raise GenerationError("upgraded-manifest-invalid", _finding_text(errors))

    ledger_path = _ledger_path(workspace)
    try:
        fd = os.open(ledger_path, os.O_RDWR | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError as exc:
        raise GenerationError(
            "missing-or-invalid-grant",
            f"no protected-write ledger exists, so no grant can authorize {rel}",
            [f"authorize-write --issue {issue} --path {rel} --op write --issuer <name>"],
        ) from exc
    except OSError as exc:
        raise GenerationError("ledger-unreadable", f"cannot open protected-write ledger: {exc}") from exc
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        rows, ledger = _read_ledger(fd, ledger_path)
        grant = _grant_for_generation(ledger, descriptor, issue, rel, grant_id, rows, workspace)
        if any(entry["grant_id"] == grant.grant_id for entry in _generation_history(rows)):
            raise GenerationError("grant-replayed", f"grant {grant.grant_id} already authorized a manifest write")
        prior = path.read_bytes()
        rendered = work_package_manifest.render_manifest(candidate)
        record = {
            "event": AUDIT_EVENT, "schema_version": AUDIT_SCHEMA_VERSION,
            "issue": issue, "work_package": original["work_package"],
            "grant_id": grant.grant_id, "path": rel, "before_hash": _hash(prior),
            "after_hash": _hash(rendered), "result": "upgraded",
            "command": "migrate-work-package", "command_result": 0,
            "recorded_at": datetime.now(timezone.utc).replace(microsecond=0)
                .isoformat().replace("+00:00", "Z"),
        }
        _validate_audit_row(record, 0)
        write_atomically(path, rendered.decode("utf-8"))
        try:
            if path.read_bytes() != rendered:
                raise GenerationError("write-verification-failed", "upgraded bytes differ from candidate")
            _append_audit(fd, record)
        except Exception:
            _restore_manifest(path, prior)
            raise
        return GenerationResult(record=record, manifest=candidate, findings=findings)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def error_document(error: GenerationError) -> dict[str, Any]:
    document: dict[str, Any] = {
        "event": AUDIT_EVENT,
        "schema_version": AUDIT_SCHEMA_VERSION,
        "state": "refused",
        "command_result": 2,
        "error": {
            "code": error.code,
            "message": str(error),
            "required_inputs": error.required_inputs,
        },
    }
    if error.next_action is not None:
        document["next_action"] = error.next_action
    return document
