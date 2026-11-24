#!/usr/bin/env python3
"""The unverifiable-region ledger (chainlink #232 slice A, #238).

A cluster initialised with an ownership hypothesis sometimes turns out to
contain a function or obligation its pinned verifier cannot handle. The
honest response is neither a hand-edit of a protected manifest nor a
silent drop: it is a named, reviewed, append-only *scope reduction* that
keeps the region visible as unverified.

`ligature reduce-scope` appends one `reduce` entry to
`ci/results/scope_reductions.jsonl` naming the functions and/or
obligation ids, the work package, the pinned verifier and tool version,
the reviewed reason, the capability gap, and the evidence the human ruled
on. `ligature restore-scope` appends a `restore` entry that widens the
named region back, but only when the new tool version is strictly newer
than the reduction's: Ligature supports verifier upgrades, not
downgrades, so a widened claim must be made under a strictly newer pin.
Neither verb edits a manifest -- `generate-work-package --regenerate`
subtracts the active regions and records the reduction id (#239), and
`check`/`status`/`gate g14` report them as scope-reduced, never as
covered (#240).

Both verbs are human checkpoints on the same terms as
`record-ruling`/`accept-policy`: `--reviewer` is required, has no
default, and is never an LLM-supplied value.

The ledger is an audit trail, not a signature. It adds one guarantee the
other ledgers do not: every entry is hash-chained to its predecessor
(`prev_entry_hash` -> `entry_hash`), so an entry edited, or removed from
the middle of the chain, after it was written is detectable when the ledger
is read, and an append is only made to a chain that verifies first. The chain
has no externally pinned head: deleting the final entry, or the whole file,
still verifies, so protect the ledger with version control like the other
`ci/results` ledgers.

What the commands validate before writing anything:

  * the work package exists at `ci/manifest/<WP>.json`, is a
    `work-package-manifest/1.0` document for that package, and really
    declares every named function and obligation id;
  * the evidence path is workspace-relative, does not escape the
    workspace, exists, and its SHA-256 is recorded;
  * a region is not already active in another reduction for the same
    cluster/work package;
  * a restore names an existing, still-active `reduce` entry, the
    reduction's own evidence still hashes to the recorded value, and the
    supplied tool version is strictly newer than the reduction's;
  * the existing ledger chain verifies, and the entry being appended
    validates against `docs/scope-reduction-schema.json`.
"""

from __future__ import annotations

import contextlib
import fcntl
import functools
import hashlib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import resources
from schema_utils import make_validator

LEDGER_RELATIVE = Path("ci") / "results" / "scope_reductions.jsonl"
SCHEMA_RELATIVE = ("docs", "scope-reduction-schema.json")
ENTRY_KIND = "scope-reduction"
ACTIONS = ("reduce", "restore")
VERIFIERS = ("creusot", "kani", "verus")

CLUSTER_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
WORK_PACKAGE_RE = re.compile(r"^WP-[A-Z][A-Z0-9-]*$")
FUNCTION_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*(?:::[a-zA-Z_][a-zA-Z0-9_]*)+$")
SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
REDUCTION_ID_RE = re.compile(r"^SR-[0-9a-f]{16}$")

_EVIDENCE_PATH_RE = re.compile(r"^[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*$")
_VERSION_RE = re.compile(r"(?<!\d)(\d+(?:[.\-]\d+)*)(?:[-~]([0-9A-Za-z.]+))?")
_VALIDATOR = None


class ScopeReductionError(ValueError):
    """A refusal from `reduce-scope`/`restore-scope` or an unreadable
    scope-reduction ledger."""


def ledger_path(workspace_root: Path) -> Path:
    """Where reductions live. Workspace-scoped, never cwd-relative, on the
    same lesson every other workspace ledger in this codebase applies."""
    return Path(workspace_root) / LEDGER_RELATIVE


def _validator():
    global _VALIDATOR
    if _VALIDATOR is None:
        schema = json.loads(resources.resource_path(*SCHEMA_RELATIVE).read_text())
        _VALIDATOR = make_validator(schema)
    return _VALIDATOR


def _canonical(document: Any) -> str:
    return json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def entry_hash(entry: dict) -> str:
    """SHA-256 over every field of `entry` except `entry_hash` itself,
    including `prev_entry_hash` -- the one value that makes each entry's
    hash bind it to the whole chain before it."""
    payload = {key: value for key, value in entry.items() if key != "entry_hash"}
    return "sha256:" + hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()


def _timestamp() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_functions(functions: list[str]) -> list[str]:
    normalized: list[str] = []
    for function in functions:
        if not isinstance(function, str) or not FUNCTION_RE.match(function):
            raise ScopeReductionError(
                f"--function {function!r} is not a qualified Rust path such as "
                "scheduler::TaskQueue::pop_ready"
            )
        normalized.append(function)
    return sorted(set(normalized))


def _normalize_obligations(obligation_ids: list[str]) -> list[str]:
    normalized: list[str] = []
    for obligation in obligation_ids:
        if not isinstance(obligation, str) or not obligation.strip():
            raise ScopeReductionError("--obligation requires a non-empty obligation or bridge id")
        normalized.append(obligation.strip())
    return sorted(set(normalized))


def _require_text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ScopeReductionError(f"{label} requires a non-empty value")
    return value.strip()


def _manifest_region(workspace_root: Path, work_package: str) -> tuple[set[str], set[str]]:
    """Every function and obligation id a canonical work-package manifest
    actually declares. Obligation ids are collected from the flat
    `obligations` index AND the definition-of-done blocks, so a manifest
    whose detailed obligations are not duplicated into the flat index is
    still checked against what it really promises."""
    if not WORK_PACKAGE_RE.match(work_package):
        raise ScopeReductionError(
            f"--work-package {work_package!r} is not a canonical work-package id such as WP-SCHED-001"
        )
    manifest_path = Path(workspace_root) / "ci" / "manifest" / f"{work_package}.json"
    try:
        raw = manifest_path.read_text()
    except FileNotFoundError:
        raise ScopeReductionError(
            f"no work-package manifest at {manifest_path} -- a scope reduction must name a region "
            "of a generated ci/manifest/<work_package>.json"
        )
    except OSError as exc:
        raise ScopeReductionError(f"cannot read work-package manifest {manifest_path}: {exc}")
    try:
        manifest = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ScopeReductionError(f"work-package manifest {manifest_path} is not valid JSON: {exc}")
    if not isinstance(manifest, dict) or manifest.get("schema") != "work-package-manifest/1.0":
        raise ScopeReductionError(
            f"{manifest_path} is not a work-package-manifest/1.0 document"
        )
    if manifest.get("work_package") != work_package:
        raise ScopeReductionError(
            f"{manifest_path} declares work_package {manifest.get('work_package')!r}, "
            f"not {work_package!r}"
        )

    functions = manifest.get("functions")
    if not isinstance(functions, list) or not all(isinstance(item, str) for item in functions):
        raise ScopeReductionError(f"{manifest_path} has no valid functions[] list")
    obligation_ids = manifest.get("obligations")
    if not isinstance(obligation_ids, list) or not all(isinstance(item, str) for item in obligation_ids):
        raise ScopeReductionError(f"{manifest_path} has no valid obligations[] list")

    # Only ids that regeneration can subtract are reducible: the package's own
    # provided guarantees. A required guarantee belongs to another package and
    # a bridge precondition is not a provided obligation, so reducing either
    # would be recorded but change nothing in the regenerated manifest.
    declared_obligations: set[str] = set()
    dod = manifest.get("definition_of_done")
    rows = dod.get("provided_guarantees") if isinstance(dod, dict) else None
    if isinstance(rows, list):
        for row in rows:
            if isinstance(row, dict) and isinstance(row.get("obligation_id"), str):
                declared_obligations.add(row["obligation_id"])
    return set(functions), declared_obligations


def _check_cluster_owns_work_package(workspace_root: Path, cluster: str, work_package: str) -> None:
    """Refuse a reduction filed against a cluster that does not own the
    work package: regeneration matches on the cluster, so a typo here would
    be recorded but never subtracted."""
    profile_path = Path(workspace_root) / "specs" / "_closure" / f"{cluster}.json"
    try:
        profile = json.loads(profile_path.read_text())
    except FileNotFoundError:
        raise ScopeReductionError(
            f"--cluster {cluster!r} has no closure profile at {profile_path}; a reduction must "
            "name an existing cluster"
        )
    except (OSError, json.JSONDecodeError) as exc:
        raise ScopeReductionError(f"cannot read closure profile {profile_path}: {exc}")
    packages = profile.get("work_packages") if isinstance(profile, dict) else None
    if not isinstance(packages, list) or work_package not in packages:
        raise ScopeReductionError(
            f"cluster {cluster!r} does not own work package {work_package!r} "
            f"(its closure profile lists {packages if isinstance(packages, list) else 'none'})"
        )


def _check_region_in_manifest(
    workspace_root: Path,
    work_package: str,
    functions: list[str],
    obligation_ids: list[str],
) -> None:
    declared_functions, declared_obligations = _manifest_region(workspace_root, work_package)
    unknown_functions = [function for function in functions if function not in declared_functions]
    unknown_obligations = [
        obligation for obligation in obligation_ids if obligation not in declared_obligations
    ]
    if unknown_functions:
        raise ScopeReductionError(
            f"{work_package} does not declare function(s) {unknown_functions!r} -- a reduction "
            "may only narrow a region the work-package manifest actually owns"
        )
    if unknown_obligations:
        raise ScopeReductionError(
            f"{work_package} does not provide obligation id(s) {unknown_obligations!r} -- a "
            "reduction may only narrow a provided guarantee the work-package manifest owns "
            "(required guarantees and bridge preconditions are not reducible)"
        )


def _resolve_evidence(workspace_root: Path, evidence_path: str) -> tuple[str, Path, str]:
    """Resolve and hash a workspace-relative evidence file. Returns
    (recorded posix-relative path, resolved path, sha256)."""
    evidence_path = _require_text(evidence_path, "--evidence")
    path = Path(evidence_path)
    if path.is_absolute() or ".." in path.parts:
        raise ScopeReductionError(
            f"--evidence {evidence_path!r} must be a workspace-relative path without .. segments"
        )
    if not _EVIDENCE_PATH_RE.match(path.as_posix()):
        raise ScopeReductionError(
            f"--evidence {evidence_path!r} may contain only letters, digits, '.', '_', '-' and '/' "
            "(docs/scope-reduction-schema.json)"
        )
    workspace_root = Path(workspace_root)
    resolved = (workspace_root / path).resolve()
    try:
        resolved.relative_to(workspace_root.resolve())
    except ValueError:
        raise ScopeReductionError(f"--evidence {evidence_path!r} resolves outside the workspace")
    if not resolved.is_file():
        raise ScopeReductionError(f"--evidence {evidence_path!r} does not exist or is not a regular file")
    digest = "sha256:" + hashlib.sha256(resolved.read_bytes()).hexdigest()
    return path.as_posix(), resolved, digest


def _verify_recorded_evidence(workspace_root: Path, entry: dict) -> None:
    evidence = entry.get("evidence")
    if not isinstance(evidence, dict):
        raise ScopeReductionError(f"reduction {entry.get('reduction_id')!r} has no evidence record")
    recorded_path = evidence.get("path")
    recorded_hash = evidence.get("sha256")
    if not isinstance(recorded_path, str) or not isinstance(recorded_hash, str):
        raise ScopeReductionError(f"reduction {entry.get('reduction_id')!r} has a malformed evidence record")
    try:
        _path, _resolved, actual = _resolve_evidence(workspace_root, recorded_path)
    except ScopeReductionError as exc:
        raise ScopeReductionError(
            f"reduction {entry.get('reduction_id')!r} evidence cannot be re-read: {exc}"
        )
    if actual != recorded_hash:
        raise ScopeReductionError(
            f"reduction {entry.get('reduction_id')!r} evidence {recorded_path!r} no longer matches "
            f"its recorded hash (recorded {recorded_hash!r}, current {actual!r}) -- the evidence was "
            "edited after the reduction was ruled on"
        )


def version_key(value: str) -> tuple:
    """A deterministic, comparable key for a pinned tool version.

    Extracts the first numeric dotted/dashed version in the string, so
    `0.67.0`, `kani 0.67.0 / CBMC 6.8.0`, and `v0.67.0` all compare by
    `0.67.0`; dates such as `nightly-2026-05-01` compare by their numeric
    components. Trailing zero components are trimmed so `1.0` and `1.0.0`
    are equal. A prerelease suffix (`0.68.0-rc1`) sorts below the same
    release. Raises when no version is present -- an unorderable version
    can never establish that a restore is an upgrade.
    """
    text = _require_text(value, "--tool-version")
    match = _VERSION_RE.search(text)
    if match is None:
        raise ScopeReductionError(
            f"--tool-version {value!r} has no comparable numeric version; upgrade-only restores "
            "need a version such as 0.68.0 or 2026-05-01"
        )
    # Every numeric component in order, so a bump in ANY pinned part of a
    # compound pin ('kani 0.67.0 / CBMC 6.8.0') is an upgrade, and prerelease
    # tags compare numerically where they are numeric (rc2 < rc10).
    components = []
    for found in _VERSION_RE.finditer(text):
        numbers = [int(part) for part in re.split(r"[.\-]", found.group(1))]
        while len(numbers) > 1 and numbers[-1] == 0:
            numbers.pop()
        prerelease = found.group(2)
        tag = tuple(
            (0, int(part), "") if part.isdigit() else (1, 0, part)
            for part in re.findall(r"\d+|[A-Za-z]+", prerelease or "")
        )
        components.append((tuple(numbers), (0 if prerelease else 1), tag))
    return tuple(components)


def _require_strictly_newer(new_version: str, old_version: str) -> None:
    new_key = version_key(new_version)
    old_key = version_key(old_version)
    if new_key <= old_key:
        raise ScopeReductionError(
            f"--tool-version {new_version!r} is not strictly newer than the reduction's pinned "
            f"tool version {old_version!r}; Ligature is upgrade-only -- restoring (widening) a "
            "region requires evidence under a strictly newer pin, never an equal or older one"
        )


def _validate_entry(entry: dict, context: str) -> None:
    errors = sorted(_validator().iter_errors(entry), key=lambda error: list(error.path))
    if errors:
        details = "; ".join(error.message for error in errors)
        raise ScopeReductionError(f"{context} does not satisfy docs/scope-reduction-schema.json: {details}")


def read_ledger(workspace_root: Path) -> list[dict]:
    """Read and verify the whole chain. Returns the entries in order.

    A malformed line, an entry shape the schema rejects, a recomputed
    `entry_hash` that differs, or a `prev_entry_hash` that does not match
    the preceding entry is a hard refusal for the ledger: this is the
    authority a restore reads, and a chain that cannot be verified proves
    nothing. A missing ledger is an empty chain.
    """
    path = ledger_path(workspace_root)
    try:
        text = path.read_text()
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise ScopeReductionError(f"cannot read scope-reduction ledger {path}: {exc}")

    entries: list[dict] = []
    previous_hash: str | None = None
    for lineno, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ScopeReductionError(
                f"scope-reduction ledger {path} line {lineno} is not valid JSON: {exc}"
            )
        if not isinstance(entry, dict) or entry.get("kind") != ENTRY_KIND:
            raise ScopeReductionError(
                f"scope-reduction ledger {path} line {lineno} is not a {ENTRY_KIND!r} entry"
            )
        _validate_entry(entry, f"scope-reduction ledger {path} line {lineno}")
        if entry.get("prev_entry_hash") != previous_hash:
            raise ScopeReductionError(
                f"scope-reduction ledger {path} line {lineno} does not chain to the preceding "
                f"entry (declared {entry.get('prev_entry_hash')!r}, expected {previous_hash!r})"
            )
        recomputed = entry_hash(entry)
        if entry.get("entry_hash") != recomputed:
            raise ScopeReductionError(
                f"scope-reduction ledger {path} line {lineno} does not hash to its own content "
                f"(recorded {entry.get('entry_hash')!r}, recomputed {recomputed!r}) -- the entry "
                "was edited after it was recorded"
            )
        previous_hash = entry["entry_hash"]
        entries.append(entry)
    return entries


def _derive_reduction_id(
    *,
    action: str,
    cluster: str,
    work_package: str,
    functions: list[str],
    obligation_ids: list[str],
    reason: str,
    capability_gap: str,
    evidence: dict,
    verifier: str,
    tool_version: str,
    reviewer: str,
    timestamp: str,
    prev_entry_hash: str | None,
    restores: str | None,
) -> str:
    payload = {
        "action": action,
        "cluster": cluster,
        "work_package": work_package,
        "functions": functions,
        "obligation_ids": obligation_ids,
        "reason": reason,
        "capability_gap": capability_gap,
        "evidence": evidence,
        "verifier": verifier,
        "tool_version": tool_version,
        "reviewer": reviewer,
        "timestamp": timestamp,
        "prev_entry_hash": prev_entry_hash,
        "restores": restores,
    }
    digest = hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()
    return f"SR-{digest[:16]}"


def _active_reductions(entries: list[dict]) -> dict[str, dict]:
    """Fold the ledger into the set of reduce entries not yet restored."""
    active: dict[str, dict] = {}
    for entry in entries:
        if entry["action"] == "reduce":
            active[entry["reduction_id"]] = entry
        else:
            active.pop(entry["restores"], None)
    return active


def _active_region_owners(entries: list[dict]) -> dict[tuple[str, str, str, str], str]:
    """(cluster, work_package, kind, value) -> reduction_id for every
    currently active named region."""
    owners: dict[tuple[str, str, str, str], str] = {}
    for reduction in _active_reductions(entries).values():
        for function in reduction["functions"]:
            owners[(reduction["cluster"], reduction["work_package"], "function", function)] = (
                reduction["reduction_id"]
            )
        for obligation in reduction["obligation_ids"]:
            owners[(reduction["cluster"], reduction["work_package"], "obligation", obligation)] = (
                reduction["reduction_id"]
            )
    return owners


@contextlib.contextmanager
def _ledger_lock(workspace_root: Path):
    """Exclusive lock across a whole read-verify-append, so two concurrent
    verbs cannot both chain to the same predecessor and fork the ledger."""
    path = ledger_path(workspace_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(str(path) + ".lock", "a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _locked(function):
    @functools.wraps(function)
    def wrapper(*args, **kwargs):
        with _ledger_lock(Path(kwargs["workspace_root"])):
            return function(*args, **kwargs)

    return wrapper


def _append_entry(workspace_root: Path, entry: dict) -> None:
    _validate_entry(entry, "new scope-reduction entry")
    path = ledger_path(workspace_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as stream:
        stream.write(json.dumps(entry, sort_keys=True) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


@_locked
def reduce_scope(
    *,
    workspace_root: Path,
    cluster: str,
    work_package: str,
    functions: list[str] | None = None,
    obligation_ids: list[str] | None = None,
    reason: str,
    capability_gap: str,
    evidence_path: str,
    verifier: str,
    tool_version: str,
    reviewer: str,
    timestamp: str | None = None,
) -> dict:
    """Append one reviewed `reduce` entry. Writes nothing else -- no
    manifest is edited, and no region is silently dropped."""
    cluster = _require_text(cluster, "--cluster")
    if not CLUSTER_RE.match(cluster):
        raise ScopeReductionError(f"--cluster {cluster!r} is not a valid cluster name")
    work_package = _require_text(work_package, "--work-package")
    functions = _normalize_functions(list(functions or []))
    obligation_ids = _normalize_obligations(list(obligation_ids or []))
    if not functions and not obligation_ids:
        raise ScopeReductionError(
            "reduce-scope requires at least one --function or --obligation naming the region"
        )
    reason = _require_text(reason, "--reason")
    capability_gap = _require_text(capability_gap, "--capability-gap")
    reviewer = _require_text(reviewer, "--reviewer")
    if verifier not in VERIFIERS:
        raise ScopeReductionError(
            f"--verifier {verifier!r} must be one of: {', '.join(VERIFIERS)}"
        )
    tool_version = _require_text(tool_version, "--tool-version")
    version_key(tool_version)  # reject an unorderable pin up front
    recorded_path, _resolved, digest = _resolve_evidence(workspace_root, evidence_path)
    _check_cluster_owns_work_package(Path(workspace_root), cluster, work_package)

    previous = read_ledger(workspace_root)
    owners = _active_region_owners(previous)
    overlap: list[str] = []
    for function in functions:
        owner = owners.get((cluster, work_package, "function", function))
        if owner is not None:
            overlap.append(f"function {function} (already reduced by {owner})")
    for obligation in obligation_ids:
        owner = owners.get((cluster, work_package, "obligation", obligation))
        if owner is not None:
            overlap.append(f"obligation {obligation} (already reduced by {owner})")
    if overlap:
        raise ScopeReductionError(
            "region is already reduced: " + "; ".join(overlap)
            + " -- restore it with `restore-scope --reduction-id <id>` before reducing it again"
        )
    _check_region_in_manifest(workspace_root, work_package, functions, obligation_ids)

    timestamp = timestamp or _timestamp()
    evidence = {"path": recorded_path, "sha256": digest}
    prev_entry_hash = previous[-1]["entry_hash"] if previous else None
    reduction_id = _derive_reduction_id(
        action="reduce",
        cluster=cluster,
        work_package=work_package,
        functions=functions,
        obligation_ids=obligation_ids,
        reason=reason,
        capability_gap=capability_gap,
        evidence=evidence,
        verifier=verifier,
        tool_version=tool_version,
        reviewer=reviewer,
        timestamp=timestamp,
        prev_entry_hash=prev_entry_hash,
        restores=None,
    )
    entry = {
        "kind": ENTRY_KIND,
        "action": "reduce",
        "reduction_id": reduction_id,
        "cluster": cluster,
        "work_package": work_package,
        "functions": functions,
        "obligation_ids": obligation_ids,
        "reason": reason,
        "capability_gap": capability_gap,
        "evidence": evidence,
        "verifier": verifier,
        "tool_version": tool_version,
        "reviewer": reviewer,
        "timestamp": timestamp,
        "prev_entry_hash": prev_entry_hash,
    }
    entry["entry_hash"] = entry_hash(entry)
    _append_entry(Path(workspace_root), entry)
    return entry


@_locked
def restore_scope(
    *,
    workspace_root: Path,
    reduction_id: str,
    evidence_path: str,
    tool_version: str,
    reviewer: str,
    timestamp: str | None = None,
) -> dict:
    """Append one reviewed `restore` entry widening a previously reduced
    region back.

    Refuses for an unknown id, an id naming a restore entry rather than a
    reduction, an already-restored reduction, a reduction whose recorded
    evidence no longer hashes to its pinned value, or a `--tool-version`
    that is not strictly newer than the reduction's. The region, cluster,
    work package, verifier and capability gap are copied from the
    reduction so the restore cannot silently widen a different region.
    """
    workspace_root = Path(workspace_root)
    reduction_id = _require_text(reduction_id, "--reduction-id")
    if not REDUCTION_ID_RE.match(reduction_id):
        raise ScopeReductionError(
            f"--reduction-id {reduction_id!r} is not a scope-reduction id such as SR-0123456789abcdef"
        )
    reviewer = _require_text(reviewer, "--reviewer")
    tool_version = _require_text(tool_version, "--tool-version")
    version_key(tool_version)

    entries = read_ledger(workspace_root)
    by_id = {entry["reduction_id"]: entry for entry in entries}
    reduction = by_id.get(reduction_id)
    if reduction is None:
        raise ScopeReductionError(
            f"--reduction-id {reduction_id!r} names no entry in {ledger_path(workspace_root)}"
        )
    if reduction["action"] != "reduce":
        raise ScopeReductionError(
            f"--reduction-id {reduction_id!r} names a restore entry; restore-scope widens a reduction"
        )
    already_restored = [
        entry for entry in entries
        if entry["action"] == "restore" and entry["restores"] == reduction_id
    ]
    if already_restored:
        raise ScopeReductionError(
            f"reduction {reduction_id!r} was already restored by "
            f"{already_restored[0]['reduction_id']!r} -- a region is restored at most once"
        )

    _require_strictly_newer(tool_version, reduction["tool_version"])
    _verify_recorded_evidence(workspace_root, reduction)
    recorded_path, _resolved, digest = _resolve_evidence(workspace_root, evidence_path)

    timestamp = timestamp or _timestamp()
    evidence = {"path": recorded_path, "sha256": digest}
    prev_entry_hash = entries[-1]["entry_hash"] if entries else None
    restore_id = _derive_reduction_id(
        action="restore",
        cluster=reduction["cluster"],
        work_package=reduction["work_package"],
        functions=reduction["functions"],
        obligation_ids=reduction["obligation_ids"],
        reason=f"restore {reduction_id}: verifier capability widened under {reduction['verifier']} "
        f"{tool_version} (was {reduction['tool_version']})",
        capability_gap=reduction["capability_gap"],
        evidence=evidence,
        verifier=reduction["verifier"],
        tool_version=tool_version,
        reviewer=reviewer,
        timestamp=timestamp,
        prev_entry_hash=prev_entry_hash,
        restores=reduction_id,
    )
    entry = {
        "kind": ENTRY_KIND,
        "action": "restore",
        "reduction_id": restore_id,
        "restores": reduction_id,
        "cluster": reduction["cluster"],
        "work_package": reduction["work_package"],
        "functions": reduction["functions"],
        "obligation_ids": reduction["obligation_ids"],
        "reason": f"restore {reduction_id}: verifier capability widened under {reduction['verifier']} "
        f"{tool_version} (was {reduction['tool_version']})",
        "capability_gap": reduction["capability_gap"],
        "evidence": evidence,
        "verifier": reduction["verifier"],
        "tool_version": tool_version,
        "reviewer": reviewer,
        "timestamp": timestamp,
        "prev_entry_hash": prev_entry_hash,
    }
    entry["entry_hash"] = entry_hash(entry)
    _append_entry(workspace_root, entry)
    return entry


def active_scope_reductions(workspace_root: Path) -> list[dict]:
    """The reduce entries currently narrowing scope, in ledger order.

    This is the read side #239/#240 consume: a region appears here until a
    later restore entry names its reduction id, at which point it is no
    longer reduced. Reading verifies the full chain first."""
    return list(_active_reductions(read_ledger(workspace_root)).values())


def describe_reduction(
    reduction: dict,
    *,
    relation: str = "own",
    affected_obligations: list[str] | None = None,
) -> dict:
    """The public, read-only view of an active unverifiable region.

    `check`, `status` and `gate-g14` share this shape so the same region is
    named with the same reduction id, verifier, pinned tool version and
    capability gap everywhere. `relation` is ``own`` for the cluster whose
    work package owns the region and ``downstream`` for a cluster that
    requires a guarantee in it; a downstream view names the specific
    required obligations it intersects. Nothing here is an assurance
    record: this view exists so the region can NEVER be read as covered.
    """
    view = {
        "reduction_id": reduction["reduction_id"],
        "cluster": reduction["cluster"],
        "work_package": reduction["work_package"],
        "verifier": reduction["verifier"],
        "tool_version": reduction["tool_version"],
        "capability_gap": reduction["capability_gap"],
        "reason": reduction["reason"],
        "functions": list(reduction["functions"]),
        "obligation_ids": list(reduction["obligation_ids"]),
        "relation": relation,
    }
    if relation == "downstream":
        view["affected_obligations"] = sorted(set(affected_obligations or []))
    return view


def entry_schema() -> dict:
    """The bundled schema as a dict (tests and downstream consumers)."""
    return json.loads(resources.resource_path(*SCHEMA_RELATIVE).read_text())
