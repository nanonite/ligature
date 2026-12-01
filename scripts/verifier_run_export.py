#!/usr/bin/env python3
"""Read-only export and evidence check for one published verifier run.

Pilot for chainlink #256. A native ``run.json`` (docs/verifier-run-schema.json,
scripts/verifier_run.py) is a complete historical record already: it pins the
Cargo package/target, toolchain, lockfile, invocation, configuration digest,
input hashes and every produced output. What it does not do is separate two
questions that later comparisons must keep apart:

* what artifact is this, in this workspace? (``artifact_id``)
* which producer build wrote it? (``producer_version``/``producer``)

This module answers both without modifying the record or its evidence, and
adds an *evidence check* that recomputes everything the record already claims:
the raw ``run.json`` digest, the native configuration digest, file-backed input,
lockfile, output and producer-provenance bytes, and the Cargo cache listing.

Deliberate limits:

* The export is a description, not an approval. It never calls the current
  ``run-verifier --check`` policy, never decides whether the run is admissible
  evidence, and never changes verifier/toolchain pins, release behavior gates
  or the human release review. A historical record that fails today's policy
  still exports, because a version record's first job is to be read later.
* ``producer_version`` is populated only from the run's own, digest-matching
  ``producer-provenance.json`` output. The exporter's own build, a neighboring
  ``dist/PROVENANCE.json``, and the verifier/toolchain versions say nothing
  about who produced *this* run.
* A raw ``run.json`` digest computed now is a baseline. It supports a prior
  integrity claim only when compared with a digest retained from an earlier
  export.
* The cache listing digest covers sorted relative names and file sizes only.
  A same-size content edit leaves it unchanged; a match never implies content
  verification.
* Every missing, unreadable, symlinked or escaping reference is ``unavailable``
  -- never ``match``. Mismatch and unavailable stay distinct.

Both commands are read-only with respect to the selected record and evidence.
``write_export`` creates a new destination only: it refuses the record, every
recorded input/lockfile/output/configuration/producer-provenance path (present
or missing), anything inside the Cargo cache, and any existing file, then
publishes through an atomic exclusive link so a racing creation cannot be
replaced.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import resources  # noqa: E402
import verifier_run  # noqa: E402
from atomic_write import write_atomically_exclusive  # noqa: E402
from schema_utils import make_validator  # noqa: E402

EXPORT_SCHEMA = "ligature-verifier-run-export/1.0"
EXPORT_KIND = "verifier-run-export"
PRODUCER_PROVENANCE_FILENAME = verifier_run.PRODUCER_PROVENANCE_FILENAME
SUPPORTED_NATIVE_VERSIONS = frozenset({verifier_run.RUN_SCHEMA_VERSION})

# Outcomes are deliberately three-valued. "baseline" is where a check had no
# retained expectation to compare against; it is not a match.
MATCH = "match"
MISMATCH = "mismatch"
UNAVAILABLE = "unavailable"
BASELINE = "baseline"


class ExportError(Exception):
    """A record/export could not be read or validated (usage-class failure)."""


def _sha256_bytes(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _run_record_path(workspace: Path, run: Path) -> Path:
    path = run if run.is_absolute() else workspace / run
    return path / "run.json" if path.is_dir() else path


def _export_schema() -> dict:
    return json.loads(
        resources.resource_path("docs", "verifier-run-export-schema.json").read_text()
    )


def _schema_errors(document: dict, schema: dict, label: str) -> list[str]:
    return [
        f"{label} is not a valid {schema.get('title', 'document')}: {error.message}"
        for error in list(make_validator(schema).iter_errors(document))[:5]
    ]


def _load_native_record(path: Path) -> tuple[bytes, dict]:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ExportError(f"{path} cannot be read: {exc}") from exc
    try:
        record = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ExportError(f"{path} is not readable JSON: {exc}") from exc
    if not isinstance(record, dict):
        raise ExportError(f"{path} is not a JSON object")
    return raw, record


def _validate_native(record: dict, path: Path) -> None:
    errors = _schema_errors(record, verifier_run._run_schema(), str(path))
    if errors:
        raise ExportError("; ".join(errors))
    version = record.get("schema_version")
    if version not in SUPPORTED_NATIVE_VERSIONS:
        raise ExportError(
            f"{path} uses unsupported native schema_version {version!r}; "
            f"supported: {', '.join(sorted(SUPPORTED_NATIVE_VERSIONS))}"
        )


def _native_revision(record: dict) -> str | None:
    """The record format's own revision, when it defines one.

    v1.0 has no native revision (its only version marker is ``schema_version``),
    so the export says ``null`` rather than inventing an exporter revision.
    """
    revision = record.get("revision")
    return revision if isinstance(revision, str) and revision else None


def _reference_base(recorded_path: str) -> str:
    return "absolute" if Path(recorded_path).is_absolute() else "workspace"


def _artifact_id(workspace: Path, native: dict, run: dict) -> str:
    """A stable identity for one run artifact inside one selected workspace.

    The recorded ``run_root`` is used verbatim: an absolute custom output root
    is part of the artifact's identity, not a path to be normalised away. The
    same ``run_id`` under another work package, verifier or output root is a
    different artifact; the workspace scopes the comparison.
    """
    identity = {
        "workspace": str(workspace),
        "native_schema_version": native["schema_version"],
        "native_revision": native["revision"],
        "run_root": run["run_root"],
        "work_package": run["work_package"],
        "verifier": run["verifier"],
        "run_id": run["run_id"],
    }
    return _sha256_bytes(
        json.dumps(identity, sort_keys=True, separators=(",", ":")).encode("utf-8")
    )


def _probe(candidate: Path, base: Path | None, *, directory: bool = False) -> str | None:
    """Return why ``candidate`` is unavailable evidence, or None when readable.

    The verifier's own rule is ``is_file() and not is_symlink()`` for every
    hashed input/output (scripts/verifier_run.py). A relative reference that
    resolves outside its resolution base is likewise not the recorded
    evidence, so it is unavailable rather than silently read from elsewhere.
    """
    if candidate.is_symlink():
        return "is a symlink, which the verifier excludes from evidence"
    if base is not None:
        try:
            candidate.resolve().relative_to(base.resolve())
        except (OSError, ValueError):
            return "escapes its resolution base"
    if directory:
        if not candidate.is_dir():
            return "does not exist or is not a directory"
    elif not candidate.is_file():
        return "does not exist or is not a regular file"
    return None


def _resolve_reference(
    workspace: Path,
    run_dir: Path,
    recorded: object,
    *,
    bases: tuple[str, ...] = ("workspace", "run"),
    directory: bool = False,
) -> tuple[Path | None, str | None]:
    """Resolve one recorded reference, preserving its recorded spelling.

    Absolute paths are used exactly as recorded (native records may point at
    tools outside the workspace). Workspace-relative paths resolve under the
    selected workspace; a generated run input may instead live under the
    selected run directory, so that base is tried second.
    """
    if not isinstance(recorded, str) or not recorded:
        return None, "the record names no path"
    path = Path(recorded)
    if path.is_absolute():
        return path, _probe(path, None, directory=directory)
    problems: list[str] = []
    for label in bases:
        base = workspace if label == "workspace" else run_dir
        problem = _probe(base / path, base, directory=directory)
        if problem is None:
            return base / path, None
        problems.append(f"{label}: {problem}")
    return None, "; ".join(dict.fromkeys(problems))


def _digest(path: Path) -> tuple[str | None, str | None]:
    try:
        return verifier_run._sha256_file(path), None
    except OSError as exc:
        return None, f"cannot be read: {exc}"


def _configuration_payload(record: dict) -> dict:
    """The native configuration payload, under the run writer's own rules.

    The optional ``extra_args``/``why3find`` members are included only when the
    record carries them, exactly as ``_configuration_payload`` does for the
    writer, so the recomputed digest and the recorded digest share one shape.
    """
    configuration = record.get("configuration") or {}
    target = configuration.get("target") or {}
    lockfile = configuration.get("lockfile") or {}
    return verifier_run._configuration_payload(
        package=configuration.get("package"),
        crate_dir=configuration.get("crate_dir"),
        target_kind=target.get("kind"),
        target_name=target.get("name"),
        cargo_manifest=configuration.get("cargo_manifest"),
        target=configuration.get("target_triple"),
        features=tuple(configuration.get("features") or ()),
        cfg=tuple(configuration.get("cfg") or ()),
        toolchain=configuration.get("toolchain"),
        lockfile=lockfile.get("path"),
        lockfile_sha256=lockfile.get("sha256"),
        cargo=configuration.get("cargo"),
        matrix_entry=configuration.get("matrix_entry"),
        extra_args=tuple(configuration.get("extra_args") or ()),
        why3find=configuration.get("why3find"),
    )


def _recomputed_configuration_digest(record: dict) -> tuple[str | None, str | None]:
    try:
        payload = _configuration_payload(record)
        return verifier_run._canonical_digest(payload), None
    except (AttributeError, TypeError, ValueError) as exc:
        return None, f"the configuration payload is not recomputable: {exc}"


def _producer_state(record: dict, run_dir: Path) -> dict:
    """Read the run-linked producer provenance, if the record binds one.

    Only a listed output whose bytes still match its recorded SHA-256 supplies
    identity. A missing entry/file is unavailable; an altered file is a
    mismatch; a digest-matching file that does not name a product version is
    unavailable because it provides no identity either.
    """
    block = {
        "status": UNAVAILABLE,
        "output_path": None,
        "recorded_sha256": None,
        "actual_sha256": None,
        "product_version": None,
        "content_hash": None,
        "source_commit": None,
        "source_dirty": None,
        "working_tree_diff_hash": None,
        "reason": None,
    }
    outputs = record.get("outputs")
    entry = None
    if isinstance(outputs, list):
        for item in outputs:
            if isinstance(item, dict) and item.get("path") == PRODUCER_PROVENANCE_FILENAME:
                entry = item
                break
    if entry is None:
        block["reason"] = (
            "the record has no run-linked producer-provenance.json output; "
            "no producer identity is available"
        )
        return block

    block["output_path"] = entry.get("path")
    block["recorded_sha256"] = entry.get("sha256")
    path, problem = _resolve_reference(
        run_dir, run_dir, PRODUCER_PROVENANCE_FILENAME, bases=("run",)
    )
    if problem is not None:
        block["reason"] = f"producer provenance {problem}"
        return block
    actual, problem = _digest(path)
    block["actual_sha256"] = actual
    if problem is not None:
        block["reason"] = f"producer provenance {problem}"
        return block
    if actual != block["recorded_sha256"]:
        block["status"] = MISMATCH
        block["reason"] = (
            "producer-provenance.json does not match the SHA-256 bound in the "
            "record's outputs list"
        )
        return block
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        block["reason"] = f"producer provenance is not readable JSON: {exc}"
        return block
    product_version = payload.get("product_version") if isinstance(payload, dict) else None
    if not isinstance(product_version, str) or not product_version:
        block["reason"] = "producer provenance does not name a product_version"
        return block

    def _text(name: str) -> str | None:
        value = payload.get(name) if isinstance(payload, dict) else None
        return value if isinstance(value, str) and value else None

    source_dirty = payload.get("source_dirty") if isinstance(payload, dict) else None
    if not isinstance(source_dirty, bool):
        source_dirty = None
    block.update(
        {
            "status": MATCH,
            "product_version": product_version,
            "content_hash": _text("content_hash"),
            "source_commit": _text("source_commit"),
            "source_dirty": source_dirty,
            "working_tree_diff_hash": _text("working_tree_diff_hash"),
        }
    )
    return block


def export_run(workspace: Path, run: Path) -> dict:
    """Export one schema-valid native run record as a version-record artifact."""
    workspace = workspace.resolve()
    record_path = _run_record_path(workspace, run)
    run_dir = record_path.parent
    raw, record = _load_native_record(record_path)
    _validate_native(record, record_path)

    native = {
        "schema_version": record["schema_version"],
        "revision": _native_revision(record),
    }
    identity = {
        "run_root": record["run_root"],
        "work_package": record["work_package"],
        "verifier": record["verifier"],
        "run_id": record["run_id"],
    }
    configuration = record.get("configuration") or {}
    lockfile = configuration.get("lockfile") or {}
    inputs = [
        {
            "path": path,
            "sha256": digest,
            "base": _reference_base(path),
        }
        for path, digest in sorted((record.get("input_hashes") or {}).items())
    ]
    cache = record.get("cache")
    cache_export = None
    if isinstance(cache, dict):
        cache_path = cache.get("path")
        cache_export = {
            "key": cache.get("key"),
            "path": cache_path,
            "base": _reference_base(cache_path) if isinstance(cache_path, str) else None,
            "listing_sha256": cache.get("listing_sha256"),
            "file_count": cache.get("file_count"),
            "fetch_shape": cache.get("fetch_shape"),
        }
    producer = _producer_state(record, run_dir)
    export = {
        "format": EXPORT_SCHEMA,
        "kind": EXPORT_KIND,
        "schema_version": native["schema_version"],
        "revision": native["revision"],
        "workspace": str(workspace),
        "artifact_id": _artifact_id(workspace, native, identity),
        "run_root": identity["run_root"],
        "work_package": identity["work_package"],
        "verifier": identity["verifier"],
        "run_id": identity["run_id"],
        "record": {"sha256": _sha256_bytes(raw)},
        "verifier_version": record.get("verifier_version"),
        "toolchain": configuration.get("toolchain"),
        "producer_version": (
            producer["product_version"] if producer["status"] == MATCH else None
        ),
        "producer": producer,
        "configuration": {
            "digest": configuration.get("config_digest"),
            "lockfile": {
                "path": lockfile.get("path"),
                "sha256": lockfile.get("sha256"),
                "base": (
                    _reference_base(lockfile["path"])
                    if isinstance(lockfile.get("path"), str)
                    else None
                ),
            },
        },
        "inputs": inputs,
        "cache": cache_export,
    }
    errors = _schema_errors(export, _export_schema(), "the exported artifact")
    if errors:
        raise ExportError("; ".join(errors))
    return export


def _resolved_for_comparison(path: Path) -> Path:
    """One canonical spelling for an evidence/output comparison.

    ``resolve(strict=False)`` normalizes ``.``/``..`` and follows every
    symlink that already exists, while still resolving a path whose final
    component is missing. That is what makes a missing recorded input or
    output, a symlinked parent directory and an ordinary ``..`` alias all
    compare equal to the evidence they name. A symlink loop is unreadable
    input: fail closed rather than guess.
    """
    try:
        return path.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise ExportError(f"{path} cannot be resolved safely: {exc}") from exc


def _evidence_targets(
    workspace: Path, record_path: Path, record: dict
) -> tuple[list[tuple[str, Path]], list[tuple[str, Path]]]:
    """Every file and directory subtree an export must never write over.

    Paths come from the record, not from the filesystem, so a recorded input
    or output that is currently missing is protected exactly like a present
    one. Each reference keeps the same resolution bases the evidence check
    uses: inputs and the lockfile resolve under the workspace and then the run
    directory, outputs and producer provenance resolve under the run
    directory, and an absolute reference is used verbatim (a custom output
    root outside the workspace is ordinary evidence).
    """
    run_dir = record_path.parent
    files: list[tuple[str, Path]] = [("run record", record_path)]
    subtrees: list[tuple[str, Path]] = []

    def add_file(label: str, recorded: object, bases: tuple[Path, ...]) -> None:
        if not isinstance(recorded, str) or not recorded:
            return
        candidate = Path(recorded)
        if candidate.is_absolute():
            files.append((label, candidate))
            return
        for base in bases:
            files.append((label, base / candidate))

    configuration = record.get("configuration") or {}
    lockfile = configuration.get("lockfile") or {}
    add_file(
        "configuration lockfile",
        lockfile.get("path"),
        (workspace, run_dir),
    )
    add_file(
        "configuration file",
        configuration.get("config_file"),
        (workspace, run_dir),
    )
    for recorded in sorted(record.get("input_hashes") or {}):
        add_file("recorded input", recorded, (workspace, run_dir))
    add_file(
        "producer provenance",
        PRODUCER_PROVENANCE_FILENAME,
        (run_dir,),
    )
    for item in record.get("outputs") or []:
        if isinstance(item, dict):
            add_file("recorded output", item.get("path"), (run_dir,))

    cache = record.get("cache")
    if isinstance(cache, dict):
        recorded = cache.get("path")
        if isinstance(recorded, str) and recorded:
            candidate = Path(recorded)
            subtrees.append(
                (
                    "Cargo cache directory",
                    candidate if candidate.is_absolute() else workspace / candidate,
                )
            )
    return files, subtrees


def _refuse_protected_destination(
    workspace: Path, record_path: Path, record: dict, destination: Path
) -> None:
    """Fail closed before any write reaches recorded evidence (#257).

    Protection is decided on resolved real paths, so ``..``/``.`` aliases,
    symlinks to a recorded file and symlinked parent directories cannot
    disguise the destination. Missing recorded paths are compared the same
    way, so a path the record names but the filesystem does not currently
    contain is still off limits.
    """
    resolved_destination = _resolved_for_comparison(destination)
    files, subtrees = _evidence_targets(workspace, record_path, record)
    for label, candidate in files:
        resolved_candidate = _resolved_for_comparison(candidate)
        if (
            resolved_destination == resolved_candidate
            or resolved_candidate in resolved_destination.parents
            or resolved_destination in resolved_candidate.parents
        ):
            raise ExportError(
                f"refusing to write the export to {destination}: it is, is "
                f"inside, or would block this run's {label} ({candidate}); "
                "choose a new file outside the recorded evidence"
            )
    for label, candidate in subtrees:
        resolved_candidate = _resolved_for_comparison(candidate)
        if (
            resolved_destination == resolved_candidate
            or resolved_candidate in resolved_destination.parents
            or resolved_destination in resolved_candidate.parents
        ):
            raise ExportError(
                f"refusing to write the export to {destination}: it is, is "
                f"inside, or would block this run's {label} ({candidate}); "
                "choose a new file outside the recorded evidence"
            )


def write_export(workspace: Path, run: Path, out: Path, document: dict) -> Path:
    """Create one new export file without ever touching recorded evidence.

    The export is read-only with respect to the selected run, so its output
    is a *new* file under a fail-closed policy (#257):

    * the destination must not be the run record, a recorded input, the
      lockfile, a recorded output, the run-linked producer provenance or the
      recorded configuration file -- including when that file is currently
      missing;
    * it must not be inside the run's Cargo cache directory;
    * it must not already exist, whether as a regular file, directory or
      symlink, which also protects unrelated files from being clobbered.

    Evidence checks use resolved real paths (aliases, ``..``, symlinks and
    custom absolute roots all compare correctly), and creation itself uses an
    atomic exclusive link, so a destination that appears after the check is
    still refused rather than replaced. Any failure leaves the record and its
    evidence byte-for-byte untouched and writes no partial export.
    """
    workspace = workspace.resolve()
    record_path = _run_record_path(workspace, run)
    _raw, record = _load_native_record(record_path)
    _validate_native(record, record_path)
    _refuse_protected_destination(workspace, record_path, record, out)
    if os.path.lexists(out):
        raise ExportError(
            f"refusing to overwrite existing file {out}; choose a new export "
            "destination"
        )
    try:
        write_atomically_exclusive(
            out, json.dumps(document, indent=2, sort_keys=True) + "\n"
        )
    except FileExistsError as exc:
        # The destination appeared after the pre-check (or is a dangling
        # symlink the pre-check could not see): the exclusive link refused it.
        raise ExportError(
            f"refusing to overwrite existing file {out}; choose a new export "
            "destination"
        ) from exc
    except OSError as exc:
        raise ExportError(f"cannot write the export to {out}: {exc}") from exc
    return out



def _check(
    check: str,
    outcome: str,
    *,
    expected: object = None,
    actual: object = None,
    message: str | None = None,
    claimed: bool = True,
    **extra: object,
) -> dict:
    entry = {
        "check": check,
        "outcome": outcome,
        "claimed": claimed,
        "expected": expected,
        "actual": actual,
    }
    if message is not None:
        entry["message"] = message
    entry.update(extra)
    return entry


def _reference_checks(
    workspace: Path,
    run_dir: Path,
    references: list[tuple[str, object, object]],
    *,
    bases: tuple[str, ...] = ("workspace", "run"),
    category: str,
    base_label: str = "workspace",
) -> list[dict]:
    checks: list[dict] = []
    for label, recorded, expected in references:
        path, problem = _resolve_reference(
            workspace, run_dir, recorded, bases=bases
        )
        base = (
            "absolute"
            if isinstance(recorded, str) and Path(recorded).is_absolute()
            else base_label
        )
        if problem is not None:
            checks.append(
                _check(
                    category,
                    UNAVAILABLE,
                    expected=expected,
                    actual=None,
                    message=problem,
                    path=recorded,
                    base=base,
                    label=label,
                )
            )
            continue
        actual, problem = _digest(path)
        if problem is not None:
            checks.append(
                _check(
                    category,
                    UNAVAILABLE,
                    expected=expected,
                    actual=None,
                    message=problem,
                    path=recorded,
                    base=base,
                    label=label,
                )
            )
            continue
        checks.append(
            _check(
                category,
                MATCH if actual == expected else MISMATCH,
                expected=expected,
                actual=actual,
                path=recorded,
                base=base,
                label=label,
            )
        )
    return checks


def _cache_check(workspace: Path, record: dict) -> dict:
    cache = record.get("cache")
    if not isinstance(cache, dict):
        return _check(
            "cache",
            UNAVAILABLE,
            message="the record carries no Cargo cache metadata",
            path=None,
            expected=None,
            actual=None,
            claimed=False,
        )
    recorded_path = cache.get("path")
    expected = cache.get("listing_sha256")
    path, problem = _resolve_reference(
        workspace,
        workspace,
        recorded_path,
        bases=("workspace",),
        directory=True,
    )
    if problem is None and path.is_symlink():
        problem = "is a symlink, which the verifier excludes from evidence"
    if problem is not None:
        return _check(
            "cache",
            UNAVAILABLE,
            expected=expected,
            actual=None,
            message=problem,
            path=recorded_path,
            base=(
                _reference_base(recorded_path)
                if isinstance(recorded_path, str)
                else None
            ),
        )
    entries = verifier_run._cache_entries(path)
    actual = verifier_run._cache_listing_digest(entries)
    return _check(
        "cache",
        MATCH if actual == expected else MISMATCH,
        expected=expected,
        actual=actual,
        path=recorded_path,
        base=(
            _reference_base(recorded_path)
            if isinstance(recorded_path, str)
            else None
        ),
        file_count=len(entries),
    )


def check_run(workspace: Path, run: Path, expected: dict | None = None) -> dict:
    """Recompute one run's evidence and compare it with a retained export."""
    workspace = workspace.resolve()
    record_path = _run_record_path(workspace, run)
    run_dir = record_path.parent
    raw, record = _load_native_record(record_path)
    _validate_native(record, record_path)
    if expected is not None:
        errors = _schema_errors(expected, _export_schema(), "the expected export")
        if errors:
            raise ExportError("; ".join(errors))

    checks: list[dict] = []
    record_digest = _sha256_bytes(raw)
    if expected is None:
        checks.append(
            _check(
                "record",
                BASELINE,
                expected=None,
                actual=record_digest,
                message=(
                    "no expected export was supplied; this digest is only a "
                    "baseline for a later comparison and claims no prior integrity"
                ),
            )
        )
    else:
        retained = expected["record"]["sha256"]
        checks.append(
            _check(
                "record",
                MATCH if retained == record_digest else MISMATCH,
                expected=retained,
                actual=record_digest,
            )
        )

    native = {
        "schema_version": record["schema_version"],
        "revision": _native_revision(record),
    }
    identity = {
        "run_root": record["run_root"],
        "work_package": record["work_package"],
        "verifier": record["verifier"],
        "run_id": record["run_id"],
    }
    actual_artifact = _artifact_id(workspace, native, identity)
    if expected is None:
        checks.append(
            _check(
                "artifact",
                BASELINE,
                expected=None,
                actual=actual_artifact,
                message="no expected export was supplied for artifact identity",
            )
        )
    else:
        checks.append(
            _check(
                "artifact",
                MATCH if expected["artifact_id"] == actual_artifact else MISMATCH,
                expected=expected["artifact_id"],
                actual=actual_artifact,
            )
        )

    configuration = record.get("configuration") or {}
    recorded_digest = configuration.get("config_digest")
    recomputed, problem = _recomputed_configuration_digest(record)
    checks.append(
        _check(
            "configuration",
            (
                UNAVAILABLE
                if problem is not None
                else (MATCH if recomputed == recorded_digest else MISMATCH)
            ),
            expected=recorded_digest,
            actual=recomputed,
            message=problem,
        )
    )

    lockfile = configuration.get("lockfile") or {}
    checks.extend(
        _reference_checks(
            workspace,
            run_dir,
            [("lockfile", lockfile.get("path"), lockfile.get("sha256"))],
            category="lockfile",
        )
    )

    input_references = [
        (path, path, digest)
        for path, digest in sorted((record.get("input_hashes") or {}).items())
    ]
    checks.extend(
        _reference_checks(
            workspace, run_dir, input_references, category="input"
        )
    )

    output_references = []
    for item in record.get("outputs") or []:
        if isinstance(item, dict):
            output_references.append(
                (item.get("path"), item.get("path"), item.get("sha256"))
            )
    checks.extend(
        _reference_checks(
            workspace,
            run_dir,
            output_references,
            bases=("run",),
            category="output",
            base_label="run",
        )
    )

    producer = _producer_state(record, run_dir)
    producer_outcome = {
        MATCH: MATCH,
        MISMATCH: MISMATCH,
        UNAVAILABLE: UNAVAILABLE,
    }[producer["status"]]
    checks.append(
        _check(
            "producer_provenance",
            producer_outcome,
            expected=producer["recorded_sha256"],
            actual=producer["actual_sha256"],
            message=producer["reason"],
            path=producer["output_path"],
            producer_version=producer["product_version"],
            claimed=producer["output_path"] is not None,
        )
    )

    checks.append(_cache_check(workspace, record))

    if any(entry["outcome"] == MISMATCH for entry in checks):
        overall = MISMATCH
    elif any(
        entry["outcome"] == BASELINE
        or (entry["outcome"] == UNAVAILABLE and entry["claimed"])
        for entry in checks
    ):
        overall = "incomplete"
    else:
        overall = MATCH

    return {
        "schema": "ligature-verifier-run-evidence/1.0",
        "workspace": str(workspace),
        "record": str(record_path),
        "artifact_id": actual_artifact,
        "record_sha256": record_digest,
        "expected_export": expected is not None,
        "overall": overall,
        "checks": checks,
    }


def render_check(report: dict) -> str:
    lines = [
        (
            f"{report['overall'].upper()}: {report['artifact_id']} "
            f"(run.json {report['record_sha256']})"
        )
    ]
    for entry in report["checks"]:
        detail = ""
        if entry.get("path") is not None:
            detail = f" {entry['path']}"
        if entry.get("message"):
            detail += f" -- {entry['message']}"
        lines.append(f"  {entry['check']}: {entry['outcome']}{detail}")
    return "\n".join(lines) + "\n"


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    export_parser = sub.add_parser(
        "export", help="export one native run.json (or its run directory)"
    )
    export_parser.add_argument("--workspace", type=Path, default=Path("."))
    export_parser.add_argument("--run", type=Path, required=True)
    export_parser.add_argument("--out", type=Path, default=None)

    check_parser = sub.add_parser(
        "check", help="recompute one run's evidence and compare with an export"
    )
    check_parser.add_argument("--workspace", type=Path, default=Path("."))
    check_parser.add_argument("--run", type=Path, required=True)
    check_parser.add_argument("--expected", type=Path, default=None)
    check_parser.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    try:
        if args.command == "export":
            document = export_run(args.workspace, args.run)
            if args.out is None:
                print(json.dumps(document, indent=2, sort_keys=True))
                return 0
            out = args.out if args.out.is_absolute() else args.workspace / args.out
            try:
                write_export(args.workspace, args.run, out, document)
            except ExportError as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 2
            print(out)
            return 0
        expected = None
        if args.expected is not None:
            expected_path = (
                args.expected
                if args.expected.is_absolute()
                else args.workspace / args.expected
            )
            try:
                expected = json.loads(expected_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ExportError(f"{expected_path} is not readable JSON: {exc}") from exc
            if not isinstance(expected, dict):
                raise ExportError(f"{expected_path} is not a JSON object")
        report = check_run(args.workspace, args.run, expected)
    except ExportError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        sys.stdout.write(render_check(report))
    return 0 if report["overall"] == MATCH else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
