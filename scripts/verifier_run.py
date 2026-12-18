#!/usr/bin/env python3
"""Isolated verifier runs for shared Cargo crates and workspaces.

Plan.md §8.6 step 3 / chainlink #219. A verifier run is resolved from a work
package's manifest and an explicitly selected verifier, not from whatever
Cargo happens to discover in the current directory:

* the Cargo package and target come from ``cargo metadata`` for the crate the
  manifest's own ``functions[]`` name;
* the toolchain, target triple and feature set come from the manifest's
  ``provenance`` block and are passed explicitly;
* every run starts in the crate directory, so the crate's
  ``.cargo/config.toml`` is both applied by Cargo and pinned as an input;
* a Creusot run requires the crate-root ``why3find.json`` that cargo-creusot
  checks for (why3find has no config-path flag). The stable
  ``verif/why3find.json`` source is pinned by SHA-256; the crate-root copy must
  match it when execution starts, but is not itself pinned, so the pilot's
  documented cleanup after the proof does not invalidate the record. The run
  refuses with a clear error when the source or staged copy is absent or they
  differ; run-verifier never writes the staged or source config;
* the pinned cargo-kani has no ``--target`` and ignores ``CARGO_BUILD_TARGET``
  (verified against the pinned release), so a Kani run whose provenance target
  is not the Cargo host triple is refused instead of recording a pin that does
  nothing;
* the lockfile, runner executable, Cargo manifests/configuration and source
  files are pinned by SHA-256 in the run's evidence record;
* every run gets its own build, proof/output, temporary and verifier-config
  directories, so two runs can use different feature sets or toolchains in
  the same workspace without rewriting the other's mutable state;
* the invocation and the input hashes are checked again before the run is
  published, and the final ``run.json`` is written atomically. A shared build
  input that changes during the run fails the run instead of being recorded as
  a clean result.

The module never writes a shared Cargo file. ``configure-crate`` remains the
sanctioned writer for those files; this command only reads and hashes them and
reports an audited build-file drift before invoking Cargo when the workspace
has configure-crate audit events.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

sys.path.insert(0, str(Path(__file__).resolve().parent))

import adjudicator  # noqa: E402
import next_action  # noqa: E402
import resources  # noqa: E402
from atomic_write import write_atomically  # noqa: E402
from project_descriptor import (  # noqa: E402
    ProjectDescriptorError,
    crate_directories_by_identifier,
    load_project_descriptor,
)
from extract_c_static import strip_noncode  # noqa: E402
from schema_utils import make_validator  # noqa: E402
from validate_work_package import gate_g1a, load_validator  # noqa: E402
import verifier_matrix  # noqa: E402
import verifier_pins  # noqa: E402
from verus_binary import verus_binary_sha256  # noqa: E402

RUN_SCHEMA_VERSION = "1.0"
RUN_KIND = "verifier-run"
# Bumped whenever the recorded invocation shape changes. A record published
# under another shape cannot be compared with the current command builder, so
# --check asks for a re-run instead of reporting a misleading flag mismatch.
# Manifest feature "default" is resolved as Cargo's default set for Creusot
# and Verus (#228). That does not bump the shape: only a record whose recorded
# command forwards a literal `default` feature is stale, and --check names it.
# Shape 3 adds Verus's `-- --output-json` forwarding and the captured
# `proof/verus.json` output (chainlink #222), so a shape-2 record has no
# machine-readable Verus result and must be re-run.
RUN_COMMAND_SHAPE = 3
# Bumped whenever the recorded Cargo fetch shape changes. A cache fetched by
# an older shape cannot satisfy the current verifier's offline resolution, so
# execution refuses it and --check asks for a refresh instead of accepting it.
# Shape 1 fetches the whole locked graph (`cargo fetch --locked` without
# `--target`); the pre-#229 shape passed the manifest's target triple.
CACHE_FETCH_SHAPE = 1
CACHE_METADATA_FILENAME = ".ligature-cache.json"
DEFAULT_OUTPUT_ROOT = Path("ci/results/verifier-runs")
CACHE_ROOT = Path("ci/cache/cargo-home")
VERIFIERS = ("creusot", "verus", "kani")
_EXCLUDED_ROOT_DIRS = {".git", "vendor", "node_modules", "target", "verif"}
_EXCLUDED_ANYWHERE_DIRS = {"verifier-runs"}
_AMBIENT_ALLOWLIST = (
    "PATH",
    "HOME",
    "RUSTUP_HOME",
    "LANG",
    "LC_ALL",
    "TZ",
    "USER",
    "LOGNAME",
    "SHELL",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "ALL_PROXY",
    "CC",
    "CXX",
    "AR",
    "CFLAGS",
    "CXXFLAGS",
    "LDFLAGS",
    "PKG_CONFIG_PATH",
)
_TARGET_TRIPLE_SUFFIX = re.compile(
    r"-(?:x86_64|aarch64|i686|armv7|riscv64|powerpc64|s390x|wasm32|loongarch64)-.+$"
)
_MOD_DECL = re.compile(
    r'(?:#\s*\[\s*path\s*=\s*"(?P<path>[^"]+)"\s*\]\s*)?'
    r'(?:pub(?:\s*\([^)]*\))?\s+)?mod\s+(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*;'
)
_INCLUDE_CALL = re.compile(
    r'\binclude(?:_str|_bytes)?!\s*\(\s*"(?P<path>[^"]+)"\s*\)'
)
_NONLITERAL_PATH_ATTR = re.compile(r'#\s*\[\s*path\s*=\s*[^"\s]')
_NONLITERAL_INCLUDE = re.compile(r'\binclude(?:_str|_bytes)?!\s*\(\s*[^"\s)]')
# cargo-verus exits 0 and prints only this warning when no crate opted into
# verification. A run that proves nothing must never become completed evidence
# (chainlink #243). The prefix is stable across the Verus versions captured in
# the pilots; match it case-insensitively on the full captured output, not the
# 4000-character tails.
_NO_CRATE_OPT_IN_PREFIX = "did not find any crates that opted into verification"
_NO_VERIFICATION_REASON = (
    "verus verified no crates: cargo verus reported that it "
    f"'{_NO_CRATE_OPT_IN_PREFIX}'. Add [package.metadata.verus] verify = true "
    "(or the workspace's) Cargo.toml before treating this run as "
    "verification evidence"
)
_VERUS_OPT_IN_PENDING = (
    "cargo metadata reports no [package.metadata.verus] verify = true for "
    "package {package!r}; cargo verus will verify no crates until the opt-in "
    "is added to {crate_dir}/Cargo.toml (or the proofs are placed in verus! "
    "blocks)"
)
_EXECUTABLE_PASSTHROUGH = {"Z3_EXE", "VERUS_Z3_PATH"}
_VERIFIER_PASSTHROUGH = {
    "creusot": ("WHY3CONFIG", "Z3_EXE", "LD_LIBRARY_PATH"),
    "verus": ("VERUS_Z3_PATH", "Z3_EXE", "LD_LIBRARY_PATH"),
    "kani": ("KANI_HOME", "LD_LIBRARY_PATH"),
}
_TARGET_SELECTORS = {
    "lib": "--lib",
    "bin": "--bin",
    "test": "--test",
    "example": "--example",
    "bench": "--bench",
}


class VerifierRunError(Exception):
    """A refusal before or during a verifier run."""

    def __init__(
        self,
        code: str,
        message: str,
        required_inputs: list[str] | None = None,
        next_action: dict | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.required_inputs = list(required_inputs or [])
        self.next_action = next_action


@dataclass(frozen=True)
class VerifierRun:
    """A fully resolved run, before execution."""

    workspace: Path
    work_package: str
    obligations: tuple[str, ...]
    verifier: str
    run_id: str
    run_root: Path
    output_root: str
    cwd: Path
    package: str
    crate_dir: str
    target_kind: str
    target_name: str
    cargo_manifest: str
    cargo: str
    target: str
    features: tuple[str, ...]
    cfg: tuple[str, ...]
    toolchain: str
    lockfile: str
    lockfile_sha256: str
    toolchain_file: str | None
    matrix_entry: str | None
    command: tuple[str, ...]
    extra_args: tuple[str, ...]
    environment: dict[str, str]
    passthrough_names: tuple[str, ...]
    passthrough_hashes: dict[str, str]
    cargo_config_note: str | None
    cache_key: str
    cache_path: str
    cache_listing_sha256: str | None
    cache_file_count: int
    source_files: tuple[str, ...]
    source_scan: dict
    input_hashes: dict[str, str]
    config_digest: str
    config_file: str
    why3find: dict | None = None
    verus_binary_sha256: str | None = None
    # The installed verifier's exact reported version when a supported pin
    # was observed (chainlink #245). Additive: absent on older records and
    # when no executable resolves in an unenforced test harness.
    verifier_version: str | None = None
    # A pending absence/unsupported/binary mismatch, reported by --dry-run
    # and refused only when execution starts. Keeping it on the resolved run
    # (rather than raising during resolution) lets --dry-run and
    # --fetch-cache report the same condition without creating anything.
    verifier_version_problem: dict | None = None
    # None when metadata does not apply (non-Verus) or could not tell; False
    # when cargo metadata reports no verus opt-in. --dry-run reports False as a
    # pending requirement; the authoritative check is the post-run warning.
    verus_opt_in: bool | None = None

    @property
    def build_dir(self) -> Path:
        return self.run_root / "target"

    @property
    def proof_dir(self) -> Path:
        return self.run_root / "proof"

    @property
    def temp_dir(self) -> Path:
        return self.run_root / "tmp"

    @property
    def local_config_dir(self) -> Path:
        return self.run_root / "config"

    @property
    def record_path(self) -> Path:
        return self.run_root / "run.json"

    def with_command_executable(self, executable: str) -> VerifierRun:
        """Return a copy whose recorded argv[0] is ``executable``.

        Test harnesses and embedding callers that substitute a runner use this
        hook instead of editing ``command[0]`` behind ``--check``'s back. The
        substitution becomes part of the record: ``cargo`` (which ``--check``
        compares against ``command[0]``) and the executable input hash both
        name the substituted program, and the configuration digest is
        recomputed over it.
        """
        argv, hash_path = _resolve_cargo(self.workspace, executable)
        command = (argv, *self.command[1:])
        input_hashes = dict(self.input_hashes)
        old_key = _display_path(self.workspace, Path(self.cargo).resolve())
        input_hashes.pop(old_key, None)
        new_key = _display_path(self.workspace, hash_path)
        if hash_path.is_file() and not hash_path.is_symlink():
            input_hashes[new_key] = _sha256_file(hash_path)
        candidate = replace(
            self,
            cargo=argv,
            command=command,
            input_hashes=input_hashes,
            # A substituted runner owns execution in a test harness or an
            # embedding caller; the real verifier plugin's version probe no
            # longer describes what runs. Keep a successfully observed
            # version in the record, but do not block the substituted run on
            # an absent/unsupported plugin the caller deliberately replaced.
            verifier_version_problem=None,
        )
        digest = _canonical_digest(_configuration_payload_for_run(candidate))
        return replace(candidate, config_digest=digest)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def _canonical_digest(payload: object) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _display_path(workspace: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(workspace.resolve()).as_posix()
    except (OSError, ValueError):
        return path.as_posix()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _resolve_cargo(workspace: Path, cargo: str) -> tuple[str, Path]:
    candidate = Path(cargo)
    if candidate.is_absolute() or "/" in cargo:
        path = candidate if candidate.is_absolute() else workspace / candidate
        if not path.is_file():
            raise VerifierRunError(
                "cargo-unavailable",
                f"the selected Cargo executable {path} does not exist",
                [str(path)],
            )
        # Keep the path the caller named (a symlinked rustup proxy
        # dispatches on argv[0]); resolve only for hashing the real target.
        absolute = path.absolute()
        return str(absolute), absolute.resolve()
    found = shutil.which(cargo)
    if found is None:
        raise VerifierRunError(
            "cargo-unavailable",
            f"no {cargo!r} executable was found on PATH",
        )
    path = Path(found)
    return found, path.resolve()


def _host_target_triple(
    cargo: str,
    toolchain: str,
    *,
    cwd: Path,
    environment: dict[str, str],
) -> str:
    """The target triple of the Cargo executable's own host.

    The pinned cargo-kani has no ``--target`` and, as an experiment on a
    scratch crate confirmed, ignores ``CARGO_BUILD_TARGET``; it always builds
    for the host triple of the selected Cargo/toolchain. A Kani run whose
    manifest provenance names a different triple therefore cannot be honoured.

    The probe mirrors the real run exactly: it selects ``+toolchain``, starts
    in the crate directory and uses the isolated allowlisted environment, not
    the ambient one, so a different toolchain or a leaked ``RUSTUP_TOOLCHAIN``
    cannot report a host the verifier would not actually use.
    """
    probe_environment = {
        name: value
        for name, value in environment.items()
        if name != "RUSTUP_TOOLCHAIN"
    }
    try:
        completed = subprocess.run(
            [cargo, f"+{toolchain}", "-vV"],
            cwd=str(cwd),
            env=probe_environment,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise VerifierRunError(
            "target-unsupported",
            f"cannot determine the Cargo host target from {cargo!r} with "
            f"toolchain {toolchain!r}: {exc}",
        ) from exc
    if completed.returncode == 0:
        for line in completed.stdout.splitlines():
            if line.startswith("host:"):
                host = line.split(":", 1)[1].strip()
                if host:
                    return host
    raise VerifierRunError(
        "target-unsupported",
        f"cannot determine the Cargo host target from {cargo!r} with "
        f"toolchain {toolchain!r}: "
        + (completed.stderr.strip() or completed.stdout.strip() or f"exit {completed.returncode}"),
    )


def _load_manifest(workspace: Path, work_package: str) -> tuple[Path, dict]:
    path = workspace / "ci" / "manifest" / f"{work_package}.json"
    if not path.is_file():
        display = _display_path(workspace, path)
        raise VerifierRunError(
            "manifest-missing",
            f"no work-package manifest at {display}",
            next_action=next_action.work_package_manifest_next_action(
                work_package=work_package,
                manifest_path=display,
            ),
        )
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise VerifierRunError(
            "manifest-unreadable", f"{_display_path(workspace, path)} is not readable JSON: {exc}"
        ) from exc
    if not isinstance(data, dict):
        raise VerifierRunError(
            "manifest-unreadable", f"{_display_path(workspace, path)} is not a JSON object"
        )
    findings = gate_g1a(path, data, load_validator())
    if findings:
        raise VerifierRunError(
            "manifest-invalid",
            f"{_display_path(workspace, path)} is not a valid work-package manifest: "
            + "; ".join(str(finding) for finding in findings),
        )
    if data.get("work_package") != work_package:
        raise VerifierRunError(
            "manifest-mismatch",
            f"{_display_path(workspace, path)} declares {data.get('work_package')!r}, not "
            f"{work_package!r}",
        )
    return path, data


def _manifest_verifiers(manifest: dict) -> tuple[set[str], list[str]]:
    from bridge_harness import verifier_for_manifest_harness

    verifiers: set[str] = set()
    unknown: list[str] = []
    guarantees = (
        manifest.get("definition_of_done", {}).get("provided_guarantees") or []
    )
    for entry in guarantees:
        if not isinstance(entry, dict):
            continue
        harness = entry.get("harness")
        if not isinstance(harness, str) or not harness:
            continue
        verifier = verifier_for_manifest_harness(harness)
        if verifier in VERIFIERS:
            verifiers.add(verifier)
        else:
            unknown.append(harness)
    return verifiers, unknown


def _selected_verifier(manifest: dict, verifier: str | None) -> str:
    declared, unknown = _manifest_verifiers(manifest)
    if verifier is not None:
        if verifier not in VERIFIERS:
            raise VerifierRunError(
                "verifier-unsupported",
                f"unsupported verifier {verifier!r}; expected one of {', '.join(VERIFIERS)}",
            )
        if declared and verifier not in declared:
            raise VerifierRunError(
                "verifier-mismatch",
                f"the selected verifier {verifier!r} does not match the manifest's declared "
                f"harness verifier(s) {', '.join(sorted(declared))}",
            )
        return verifier
    if unknown:
        raise VerifierRunError(
            "verifier-unsupported",
            "the manifest declares unrecognized guarantee harness(es) "
            f"{', '.join(sorted(unknown))}; expected creusot, verus or a kani_* harness",
        )
    if len(declared) == 1:
        inferred = next(iter(declared))
        if inferred not in VERIFIERS:
            raise VerifierRunError(
                "verifier-unsupported",
                f"the manifest's inferred verifier {inferred!r} is not supported",
            )
        return inferred
    if not declared:
        raise VerifierRunError(
            "verifier-required",
            "the manifest declares no provided guarantee harness, so --verifier is required",
        )
    raise VerifierRunError(
        "verifier-ambiguous",
        "the manifest declares guarantees from more than one verifier "
        f"({', '.join(sorted(declared))}); --verifier is required",
    )


def _crate_directories(descriptor: dict) -> dict[str, tuple[str, ...]]:
    return crate_directories_by_identifier(descriptor)


def _manifest_crate_dir(
    workspace: Path, manifest: dict, descriptor: dict
) -> tuple[str, Path]:
    declared = _crate_directories(descriptor)
    all_directories = {
        directory for matches in declared.values() for directory in matches
    }
    directories: set[str] = set()
    for function in manifest.get("functions") or []:
        if not isinstance(function, str):
            continue
        identifier = function.split("::", 1)[0]
        matches = declared.get(identifier)
        if not matches:
            if all_directories == {"."}:
                # A single-crate workspace can declare its crate at the
                # workspace root. The manifest function's crate identifier is
                # then the package/target name, not a directory basename.
                directories.add(".")
                continue
            raise VerifierRunError(
                "crate-unresolved",
                f"manifest function {function!r} names crate identifier {identifier!r}, "
                "which no descriptor crate directory normalizes to",
            )
        if len(matches) > 1:
            raise VerifierRunError(
                "crate-ambiguous",
                f"manifest function {function!r} names crate identifier {identifier!r}, "
                f"but the descriptor crates {', '.join(matches)} all normalize to it",
            )
        directories.add(matches[0])
    if not directories:
        if all_directories == {"."}:
            # A single-crate workspace can declare its crate at the workspace
            # root. The manifest function's crate identifier is then the
            # package/target name, not a directory basename; accept "." when
            # that is the only declared root.
            directories.add(".")
    if len(directories) != 1:
        raise VerifierRunError(
            "crate-ambiguous",
            "a verifier run must resolve exactly one Cargo crate; the manifest's functions "
            f"name {', '.join(sorted(directories)) or 'none'}",
        )
    crate_dir = next(iter(directories))
    return crate_dir, workspace / crate_dir / "Cargo.toml"


def _metadata(cargo: str, workspace: Path, manifest_path: Path) -> dict:
    command = [
        cargo,
        "metadata",
        "--locked",
        "--no-deps",
        "--format-version",
        "1",
        "--manifest-path",
        str(manifest_path),
    ]
    completed = subprocess.run(
        command,
        cwd=workspace,
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    if completed.returncode != 0:
        raise VerifierRunError(
            "cargo-metadata-failed",
            "cargo metadata --locked --no-deps failed before the verifier run: "
            + (completed.stderr.strip() or completed.stdout.strip() or f"exit {completed.returncode}"),
            [str(manifest_path)],
        )
    try:
        data = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise VerifierRunError(
            "cargo-metadata-invalid", f"cargo metadata did not print JSON: {exc}"
        ) from exc
    if not isinstance(data, dict):
        raise VerifierRunError(
            "cargo-metadata-invalid", "cargo metadata printed a non-object JSON value"
        )
    return data


def _package_for_manifest(metadata: dict, manifest_path: Path) -> tuple[dict, dict]:
    target = manifest_path.resolve()
    matches = [
        package
        for package in metadata.get("packages") or []
        if isinstance(package, dict)
        and isinstance(package.get("manifest_path"), str)
        and Path(package["manifest_path"]).resolve() == target
    ]
    if len(matches) != 1:
        raise VerifierRunError(
            "package-unresolved",
            f"cargo metadata found {len(matches)} package(s) for {manifest_path}; expected exactly one",
        )
    package = matches[0]
    name = package.get("name")
    if not isinstance(name, str) or not name:
        raise VerifierRunError("package-unresolved", "the resolved Cargo package has no name")
    targets = [item for item in package.get("targets") or [] if isinstance(item, dict)]
    lib = next((item for item in targets if "lib" in (item.get("kind") or [])), None)
    binary = next((item for item in targets if "bin" in (item.get("kind") or [])), None)
    selected = lib or binary
    if selected is None:
        raise VerifierRunError(
            "target-unresolved",
            f"Cargo package {name!r} has no lib or bin target to run a verifier against",
        )
    if not isinstance(selected.get("name"), str) or not isinstance(selected.get("kind"), list):
        raise VerifierRunError(
            "target-unresolved", f"Cargo package {name!r} has an unreadable target record"
        )
    kind = "lib" if "lib" in selected["kind"] else "bin"
    return package, {
        "kind": kind,
        "name": selected["name"],
        "src_path": selected.get("src_path"),
    }


def _verus_opt_in(package: dict, workspace_metadata: dict | None = None) -> bool | None:
    """Whether ``cargo metadata`` shows the package's Verus opt-in.

    cargo-verus verifies a package only when ``[package.metadata.verus]
    verify = true`` is set on the package, or a workspace-level
    ``[workspace.metadata.verus]`` table sets it.  The metadata table is enough to warn before a run; it is deliberately not
    a refusal, because the post-run warning is authoritative and an unusual
    opt-in must not be rejected on a guess (chainlink #243).
    """
    for source in (package.get("metadata"), workspace_metadata):
        verus = source.get("verus") if isinstance(source, dict) else None
        if isinstance(verus, dict) and verus.get("verify") is True:
            return True
    return False


def _lockfile(workspace: Path, metadata: dict, crate_dir: str) -> Path:
    candidates: list[Path] = []
    workspace_root = metadata.get("workspace_root")
    if isinstance(workspace_root, str) and workspace_root:
        candidates.append(Path(workspace_root) / "Cargo.lock")
    candidates.append(workspace / crate_dir / "Cargo.lock")
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    raise VerifierRunError(
        "lockfile-missing",
        "no Cargo.lock exists for the selected crate; a verifier run is pinned to an exact "
        "lockfile and will not create one",
        [str(path) for path in candidates],
    )


def _toolchain_file(workspace: Path, crate_dir: str, metadata: dict) -> Path | None:
    candidates = [workspace / crate_dir / "rust-toolchain.toml"]
    workspace_root = metadata.get("workspace_root")
    if isinstance(workspace_root, str) and workspace_root:
        candidates.append(Path(workspace_root) / "rust-toolchain.toml")
    candidates.append(workspace / "rust-toolchain.toml")
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    return None


def _normalise_channel(channel: str) -> str:
    """A toolchain channel without a host-target suffix.

    Rust distribution files spell the same pin both ways:
    ``1.75.0`` and ``1.75.0-x86_64-unknown-linux-gnu``. The suffix is a host
    detail, not a different pin, so strip it before comparing. Everything else
    must match exactly: ``1.7`` is not ``1.75.0`` and ``nightly`` is not a
    dated nightly.
    """
    return _TARGET_TRIPLE_SUFFIX.sub("", channel.strip())


def _check_toolchain_file(path: Path | None, toolchain: str) -> None:
    if path is None:
        return
    try:
        data = tomllib.loads(path.read_text())
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise VerifierRunError(
            "toolchain-unreadable", f"{path} is not a readable rust-toolchain.toml: {exc}"
        ) from exc
    channel = data.get("toolchain", {}).get("channel") if isinstance(data.get("toolchain"), dict) else None
    if not isinstance(channel, str) or not channel:
        return
    if _normalise_channel(toolchain) != _normalise_channel(channel):
        raise VerifierRunError(
            "toolchain-mismatch",
            f"manifest provenance pins toolchain {toolchain!r}, but {path} names channel "
            f"{channel!r}; configure-crate must reconcile them before a run",
            [str(path)],
        )


def _matrix_entry(
    descriptor: dict, crate_dir: str, verifier: str
) -> str | None:
    selections = descriptor.get("toolchains") or []
    if not selections:
        return None
    for entry in selections:
        if not isinstance(entry, dict) or entry.get("verifier") != verifier:
            continue
        root = entry.get("project_root")
        if not isinstance(root, str):
            continue
        canonical = PurePosixPath(root).as_posix()
        if canonical in (".", "") or crate_dir == canonical or crate_dir.startswith(canonical + "/"):
            matrix_entry = entry.get("matrix_entry")
            return str(matrix_entry) if isinstance(matrix_entry, str) else None
    raise VerifierRunError(
        "toolchain-selection-missing",
        f"the descriptor declares toolchain selections but none covers crate {crate_dir!r} "
        f"for verifier {verifier!r}",
    )


def _path_token_matches(text: str, value: str) -> bool:
    """Whether `value` appears as a path, not as an arbitrary substring."""
    pattern = r"(?<![\w./-])" + re.escape(value) + r"(?![\w./-])"
    return re.search(pattern, text) is not None


def _basename_token_matches(text: str, name: str) -> bool:
    """Whether a file basename appears inside a path, not as a substring."""
    pattern = r"(?<![\w.-])" + re.escape(name) + r"(?![\w.-])"
    return re.search(pattern, text) is not None


def _audit_drift(workspace: Path, descriptor: dict, crate_dir: str) -> list[str]:
    try:
        from configure_crate_profile import profile_build_file_errors
    except Exception as exc:  # noqa: BLE001 -- an unavailable audit is a refusal, not a pass
        raise VerifierRunError(
            "build-file-audit-unavailable",
            f"cannot load the configure-crate audit reader: {exc}",
        ) from exc
    try:
        errors = profile_build_file_errors(workspace, descriptor)
    except FileNotFoundError as exc:
        # An absent ledger is the ordinary no-grant state. A FileNotFoundError
        # while the ledger exists means a recorded build file (or the reader's
        # view of it) disappeared; that is real drift, not "no audit".
        from write_authorization import grant_ledger_path

        if not grant_ledger_path(workspace).exists():
            return []
        raise VerifierRunError(
            "build-file-audit-unreadable",
            f"a recorded build file is missing or unreadable while the audit ledger exists: {exc}",
        ) from exc
    except Exception as exc:  # noqa: BLE001
        raise VerifierRunError(
            "build-file-audit-unreadable",
            f"cannot read the configure-crate audit ledger: {exc}",
        ) from exc
    relevant = []
    for error in errors:
        if crate_dir in (".", ""):
            relevant.append(error)
            continue
        if (
            error.startswith(f"{crate_dir} (")
            or _path_token_matches(error, crate_dir)
            or _basename_token_matches(error, "Cargo.lock")
            or _basename_token_matches(error, "rust-toolchain.toml")
            or _basename_token_matches(error, "rust-toolchain")
        ):
            relevant.append(error)
    return relevant


def _ancestor_cargo_configs(start: Path) -> list[Path]:
    """Cargo reads .cargo/config.toml from every ancestor of its cwd."""
    configs: list[Path] = []
    current = start.resolve()
    while True:
        for name in (".cargo/config.toml", ".cargo/config"):
            candidate = current / name
            if candidate.is_file():
                configs.append(candidate.resolve())
        parent = current.parent
        if parent == current:
            break
        current = parent
    return configs


def _pinned_cargo_configs(
    workspace: Path, crate_dir: str, cwd: Path
) -> list[Path]:
    """The Cargo config files that apply to a run started in ``cwd``.

    Every verifier run starts in the crate directory, so the crate's
    ``.cargo/config.toml`` is loaded by Cargo and is pinned alongside the
    workspace layer and any ancestor configs. Pinning a crate-dir config for a
    run that started elsewhere would hash a file Cargo never read.
    """
    configs: list[Path] = []
    seen: set[Path] = set()
    candidates = [
        workspace / ".cargo" / "config.toml",
        workspace / ".cargo" / "config",
        workspace / crate_dir / ".cargo" / "config.toml",
        workspace / crate_dir / ".cargo" / "config",
        *_ancestor_cargo_configs(cwd),
    ]
    for candidate in candidates:
        if not candidate.is_file():
            continue
        resolved = candidate.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        configs.append(resolved)
    return configs


def _creusot_why3find_paths(workspace: Path, crate_dir: str) -> tuple[Path, Path]:
    """The stable Creusot config source and the crate-root copy cargo-creusot reads.

    cargo-creusot 0.16 checks the crate-root ``why3find.json`` before it invokes
    the prover, and why3find has no config-path flag. The pilot's documented
    procedure copies ``verif/why3find.json`` there for the proof and removes the
    copy afterwards. The source file is therefore the stable pinned input; the
    root copy must equal it when the run starts but is not itself pinned, so a
    completed run still validates after the documented cleanup.
    """
    crate = workspace / crate_dir
    return crate / "verif" / "why3find.json", crate / "why3find.json"


def _creusot_why3find_state(workspace: Path, crate_dir: str) -> dict:
    """Record the why3find source/staged pair without requiring either file."""
    source, staged = _creusot_why3find_paths(workspace, crate_dir)
    digest = (
        _sha256_file(source)
        if source.is_file() and not source.is_symlink()
        else None
    )
    return {
        "source": _display_path(workspace, source),
        "staged": _display_path(workspace, staged),
        "sha256": digest,
    }


def _creusot_generated_paths(run: "VerifierRun") -> tuple[Path, Path]:
    """The exact crate-local paths cargo-creusot 0.16 writes for this target.

    Creusot always compiles to ``verif/<target>_<kind>/`` relative to the
    crate root. ``why3find`` reads that same directory, so a run cannot point
    Creusot's ``OUTPUT_DIR`` at the run's proof directory and still prove: the
    prover would look in a missing ``verif/`` tree. The run therefore lets the
    tool write where it expects, then relocates only the artifacts this run
    produced into the per-run proof directory.
    """
    suffix = {
        "lib": "rlib",
        "rlib": "rlib",
        "bin": "bin",
        "staticlib": "staticlib",
        "cdylib": "cdylib",
        "dylib": "dylib",
    }.get(run.target_kind)
    if suffix is None:
        raise VerifierRunError(
            "creusot-target-kind-unsupported",
            f"cannot locate cargo-creusot's output for target kind {run.target_kind!r}; "
            "supported kinds: lib, rlib, bin, staticlib, cdylib, dylib.",
        )
    crate = run.workspace / run.crate_dir
    directory = f"{run.target_name.replace('-', '_')}_{suffix}"
    return crate / "verif" / directory, crate / "why3find.proofs"


def _remove_path(path: Path) -> bool:
    """Best-effort removal of a file, symlink or directory tree.

    Returns False (after a stderr line) when the path could not be removed.
    A path that cannot even be inspected counts as not removed.
    """
    try:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        elif os.path.lexists(path):
            path.unlink()
    except OSError as exc:
        print(f"could not remove leftover Creusot output {path}: {exc}", file=sys.stderr)
        return False
    try:
        os.lstat(path)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


#: How long (seconds) a run waits for another Creusot run on the same crate.
CREUSOT_LOCK_WAIT_SECONDS = 3600 + 120


@contextlib.contextmanager
def _creusot_crate_lock(run: "VerifierRun", *, wait: float | None = None):
    """Serialise Creusot runs on one crate: they share crate-local output.

    The lock file lives in a per-user, owner-only directory under the system
    temp directory, keyed by the crate path, so it never writes into the
    shared crate. A second run on the same crate waits for the first to finish
    relocating its artifacts, so concurrent runs still all complete but never
    see or move each other's output. Serialisation holds for one user and one
    ``TMPDIR`` on one machine.
    """
    crate = (run.workspace / run.crate_dir).resolve()
    key = hashlib.sha256(str(crate).encode()).hexdigest()[:24]
    lock_dir = Path(tempfile.gettempdir()) / f"ligature-locks-{os.getuid()}"
    try:
        lock_dir.mkdir(mode=0o700, exist_ok=True)
        if lock_dir.stat().st_uid != os.getuid() or lock_dir.is_symlink():
            raise OSError(f"{lock_dir} is not an owner-only directory")
        if stat.S_IMODE(lock_dir.stat().st_mode) & 0o077:
            os.chmod(lock_dir, 0o700)
        descriptor = os.open(
            lock_dir / f"creusot-{key}.lock",
            os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW,
            0o600,
        )
    except OSError as exc:
        raise VerifierRunError(
            "creusot-lock-unavailable",
            f"cannot take the per-crate Creusot run lock: {exc}",
        ) from exc
    try:
        deadline = time.monotonic() + (CREUSOT_LOCK_WAIT_SECONDS if wait is None else wait)
        announced = False
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as exc:
                if time.monotonic() >= deadline:
                    raise VerifierRunError(
                        "creusot-lock-unavailable",
                        f"timed out waiting for another Creusot run on {run.crate_dir} "
                        "to finish; retry once it has ended",
                    ) from exc
                if not announced:
                    print(
                        f"waiting for another Creusot run on {run.crate_dir} to finish",
                        file=sys.stderr,
                    )
                    announced = True
                time.sleep(0.2)
            except OSError as exc:
                raise VerifierRunError(
                    "creusot-lock-unavailable",
                    f"cannot take the per-crate Creusot run lock: {exc}",
                ) from exc
        yield
    finally:
        os.close(descriptor)


def _relocate_creusot_outputs(run: "VerifierRun") -> None:
    """Move this run's Creusot proof artifacts into ``run.proof_dir``.

    The run refuses to start when either crate-local path already exists and
    holds the per-crate lock, so anything found here was produced by this run,
    unless something outside Ligature (a manual ``cargo creusot``) wrote to the
    same crate meanwhile; that cannot be detected. If a move fails, the
    leftovers are removed so they cannot block the next run.
    """
    target, proofs = _creusot_generated_paths(run)
    try:
        if target.is_dir():
            destination = run.proof_dir / "verif" / target.name
            if destination.exists():
                shutil.rmtree(destination)
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(target), str(destination))
        if proofs.is_dir():
            destination = run.proof_dir / "why3find.proofs"
            if destination.exists():
                shutil.rmtree(destination)
            shutil.move(str(proofs), str(destination))
        for leftover in (target, proofs):
            if os.path.lexists(leftover):
                removed = _remove_path(leftover)
                raise OSError(
                    f"unexpected non-directory Creusot output {leftover.name}"
                    + (" was removed" if removed else "")
                )
    except OSError as exc:
        stuck = [p.name for p in (target, proofs) if not _remove_path(p)]
        if stuck:
            raise OSError(
                f"{exc}; leftover {', '.join(stuck)} could not be removed and will "
                "block the next run until it is deleted"
            ) from exc
        raise


def _require_creusot_why3find(workspace: Path, crate_dir: str) -> Path:
    """Refuse unless the crate-root copy currently matches the stable source."""
    source, staged = _creusot_why3find_paths(workspace, crate_dir)
    source_rel = _display_path(workspace, source)
    staged_rel = _display_path(workspace, staged)
    if not source.is_file() or source.is_symlink():
        raise VerifierRunError(
            "why3find-config-missing",
            f"Creusot requires the regular file {source_rel} (the stable source "
            "config) before it can run why3find. Add the crate's verif/why3find.json "
            "to the shared crate directory; run-verifier never writes it.",
            [source_rel, staged_rel],
        )
    if not staged.is_file() or staged.is_symlink():
        raise VerifierRunError(
            "why3find-config-missing",
            f"Creusot requires the regular file {staged_rel} at the crate root: "
            "cargo-creusot 0.16 checks for it before it runs why3find, and why3find "
            f"has no config-path flag. Stage it with `cp {source_rel} {staged_rel}` "
            "before the run (the pilot's documented step); run-verifier never writes "
            "the staged config itself.",
            [staged_rel, source_rel],
        )
    if _sha256_file(source) != _sha256_file(staged):
        raise VerifierRunError(
            "why3find-config-mismatch",
            f"{staged_rel} does not match the stable source {source_rel}; refresh "
            f"the staged copy with `cp {source_rel} {staged_rel}` before the run.",
            [staged_rel, source_rel],
        )
    return source


def _source_files(
    workspace: Path,
    crate_dir: str,
    output_root: Path | None = None,
) -> list[Path]:
    root = (workspace / crate_dir).resolve()
    excluded_root = output_root.resolve() if output_root is not None else None
    files: list[Path] = []
    for path in sorted(root.rglob("*.rs")):
        if not path.is_file() or path.is_symlink():
            continue
        relative = path.relative_to(root)
        parts = relative.parts
        if parts and parts[0] in _EXCLUDED_ROOT_DIRS:
            continue
        if any(part in _EXCLUDED_ANYWHERE_DIRS for part in parts):
            continue
        if excluded_root is not None and (
            path == excluded_root or excluded_root in path.parents
        ):
            continue
        files.append(path)
    return files


def _cache_key(lockfile_sha256: str) -> str:
    return lockfile_sha256.removeprefix("sha256:")


def _cache_root_for(workspace: Path, cache_key: str) -> Path:
    return workspace / CACHE_ROOT / cache_key


def _cache_entries(cache_root: Path) -> list[dict]:
    entries: list[dict] = []
    if not cache_root.is_dir():
        return entries
    for path in sorted(cache_root.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        entries.append(
            {
                "path": path.relative_to(cache_root).as_posix(),
                "size": path.stat().st_size,
            }
        )
    return entries


def _cache_listing_digest(entries: list[dict]) -> str:
    return _canonical_digest(entries)


def _cache_fetch_shape(cache_root: Path) -> int | None:
    """Return the recorded fetch shape of a pinned cache, or None when absent.

    A cache without readable metadata predates the all-target fetch shape (or
    was produced by something else), so it is reported stale rather than
    silently accepted for an offline verifier run.
    """
    metadata_path = cache_root / CACHE_METADATA_FILENAME
    try:
        payload = json.loads(metadata_path.read_text())
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    shape = payload.get("fetch_shape")
    if not isinstance(shape, int) or isinstance(shape, bool):
        return None
    return shape


def _cache_pending_problem(
    run: VerifierRun, cache_root: Path
) -> tuple[str, str] | None:
    """Return the (code, message) execution refuses the pinned cache with, if any.

    Shared by execution and ``--dry-run`` so the two cannot drift (#233).
    """
    if not cache_root.is_dir() or run.cache_listing_sha256 is None:
        return (
            "cache-missing",
            f"no pinned Cargo cache exists for lockfile {run.lockfile_sha256} at "
            f"{run.cache_path}; run `ligature run-verifier --fetch-cache "
            f"--work-package {run.work_package} --verifier {run.verifier}` first",
        )
    if _cache_fetch_shape(cache_root) != CACHE_FETCH_SHAPE:
        return ("cache-stale", _cache_stale_message(run))
    return None


def _cache_stale_message(run: VerifierRun) -> str:
    """The refusal/pending text for a cache fetched by an older shape.

    Shared so --dry-run's pending warning and execute's refusal name the same
    exact refresh command.
    """
    return (
        f"the pinned Cargo cache {run.cache_path} was not fetched with the "
        f"current command shape (the whole locked graph, including "
        f"dependencies reachable only on other targets); refresh it with "
        f"`ligature run-verifier --fetch-cache "
        f"--work-package {run.work_package} --verifier {run.verifier}` first"
    )


def _write_cache_metadata(cache_root: Path) -> None:
    # Keep this file byte-identical across repeated fetches: the listing
    # digest covers names and sizes, so verifier-specific content here would
    # make one verifier's refresh invalidate another verifier's record.
    payload = {
        "schema": "ligature-cargo-cache/1",
        "fetch_shape": CACHE_FETCH_SHAPE,
    }
    write_atomically(
        cache_root / CACHE_METADATA_FILENAME,
        json.dumps(payload, indent=2, sort_keys=True) + "\n",
    )


def _cache_state(workspace: Path, lockfile_sha256: str) -> tuple[str, Path, list[dict], str | None]:
    key = _cache_key(lockfile_sha256)
    root = _cache_root_for(workspace, key)
    entries = _cache_entries(root)
    return key, root, entries, (_cache_listing_digest(entries) if root.is_dir() else None)



def _is_code_position(stripped: str, index: int) -> bool:
    return index < len(stripped) and stripped[index] not in (" ", "\n", "\t", "\r")


def _first_code_match(pattern: re.Pattern[str], text: str, stripped: str):
    """First match in `text` whose start is code in the blanked `stripped`."""
    for match in pattern.finditer(text):
        if _is_code_position(stripped, match.start()):
            return match
    return None


def _module_base(file: Path) -> Path:
    if file.name in ("lib.rs", "main.rs", "mod.rs"):
        return file.parent
    return file.parent / file.stem


def _resolve_module_file(
    current: Path, name: str, path_attr: str | None
) -> Path | None:
    if path_attr:
        candidate = current.parent / path_attr
        choices = [candidate]
        if not candidate.suffix:
            choices.extend([candidate.with_suffix(".rs"), candidate / "mod.rs"])
        for choice in choices:
            if choice.is_file():
                return choice.resolve()
        return None
    base = _module_base(current)
    for candidate in (base / f"{name}.rs", base / name / "mod.rs"):
        if candidate.is_file():
            return candidate.resolve()
    return None


def _module_tree_files(start: Path, package_root: Path) -> tuple[set[Path], str | None]:
    """Follow statically resolvable `mod`/`include!` edges from one target."""
    files: set[Path] = set()
    stack = [start.resolve()]
    fallback: str | None = None
    while stack:
        file = stack.pop()
        if file in files:
            continue
        if not file.is_file():
            fallback = f"module target {file} does not exist"
            break
        files.add(file)
        try:
            text = file.read_text()
        except (OSError, UnicodeDecodeError) as exc:
            fallback = f"cannot read {file}: {exc}"
            break
        stripped = strip_noncode(text)
        # Scan the original text for these guards and use `stripped` only to
        # reject matches inside a comment or literal. `strip_noncode` blanks
        # the value of a literal `#[path = "..."]`, which made the guard match
        # the closing `]` and forced a directory fallback for every real
        # `#[path]` module (chainlink #222).
        if _first_code_match(_NONLITERAL_PATH_ATTR, text, stripped):
            fallback = f"{file} has a non-literal #[path] attribute"
            break
        if _first_code_match(_NONLITERAL_INCLUDE, text, stripped):
            fallback = f"{file} has a non-literal include! target"
            break
        if re.search(r"\bmod\s+[A-Za-z_][A-Za-z0-9_]*\s*\{", stripped):
            fallback = f"{file} contains an inline module whose submodules are not statically followed"
            break
        for match in _MOD_DECL.finditer(text):
            if not _is_code_position(stripped, match.start()):
                continue
            resolved = _resolve_module_file(
                file, match.group("name"), match.group("path")
            )
            if resolved is None:
                fallback = (
                    f"{file} declares mod {match.group('name')} but no source file "
                    "resolves statically"
                )
                break
            stack.append(resolved)
        if fallback:
            break
        for match in _INCLUDE_CALL.finditer(text):
            if not _is_code_position(stripped, match.start()):
                continue
            included = (file.parent / match.group("path")).resolve()
            if not included.is_file():
                fallback = f"{file} includes {match.group('path')} but it does not exist"
                break
            files.add(included)
    return files, fallback


def _dependency_tables(data: dict) -> list[dict]:
    tables: list[dict] = []
    for key in ("dependencies", "dev-dependencies", "build-dependencies"):
        value = data.get(key)
        if isinstance(value, dict):
            tables.append(value)
    targets = data.get("target")
    if isinstance(targets, dict):
        for entry in targets.values():
            if not isinstance(entry, dict):
                continue
            for key in ("dependencies", "dev-dependencies", "build-dependencies"):
                value = entry.get(key)
                if isinstance(value, dict):
                    tables.append(value)
    workspace = data.get("workspace")
    if isinstance(workspace, dict):
        value = workspace.get("dependencies")
        if isinstance(value, dict):
            tables.append(value)
    patch = data.get("patch")
    if isinstance(patch, dict):
        for value in patch.values():
            if isinstance(value, dict):
                tables.append(value)
    return tables


def _toml_path_dependencies(manifest: Path) -> list[Path]:
    try:
        data = tomllib.loads(manifest.read_text())
    except (OSError, tomllib.TOMLDecodeError):
        return []
    dependencies: list[Path] = []
    bases: list[tuple[dict, Path]] = [(data, manifest.parent)]
    configs = [
        manifest.parent / ".cargo/config.toml",
        manifest.parent / ".cargo/config",
    ]
    configs.extend(_ancestor_cargo_configs(manifest.parent))
    seen_configs: set[Path] = set()
    for config in configs:
        config = config.resolve()
        if config in seen_configs or not config.is_file():
            continue
        seen_configs.add(config)
        try:
            config_data = tomllib.loads(config.read_text())
        except (OSError, tomllib.TOMLDecodeError):
            continue
        bases.append((config_data, config.parent))
    for data, base in bases:
        for table in _dependency_tables(data):
            for entry in table.values():
                if not isinstance(entry, dict):
                    continue
                path = entry.get("path")
                if not isinstance(path, str) or not path:
                    continue
                for candidate in (
                    (base / path / "Cargo.toml").resolve(),
                    (manifest.parent / path / "Cargo.toml").resolve(),
                ):
                    if candidate.is_file():
                        dependencies.append(candidate)
                        break
    return dependencies


def _toml_package(manifest: Path) -> dict:
    data = tomllib.loads(manifest.read_text())
    package = data.get("package") if isinstance(data.get("package"), dict) else {}
    name = package.get("name") if isinstance(package.get("name"), str) else manifest.parent.name
    lib = data.get("lib") if isinstance(data.get("lib"), dict) else {}
    lib_path = lib.get("path") if isinstance(lib.get("path"), str) else "src/lib.rs"
    source = (manifest.parent / lib_path).resolve()
    targets = []
    if source.is_file():
        targets.append(
            {
                "kind": ["lib"],
                "name": lib.get("name") if isinstance(lib.get("name"), str) else name,
                "src_path": str(source),
            }
        )
    build_value = package.get("build")
    if isinstance(build_value, str) and build_value:
        build_path = (manifest.parent / build_value).resolve()
    else:
        build_path = manifest.parent / "build.rs"
    return {
        "name": name,
        "manifest_path": str(manifest.resolve()),
        "targets": targets,
        "build_path": str(build_path) if build_path.is_file() else None,
    }


def _collect_path_packages(
    workspace: Path, metadata: dict, selected_package: dict
) -> list[dict]:
    by_manifest = {
        str(Path(package["manifest_path"]).resolve()): package
        for package in metadata.get("packages") or []
        if isinstance(package, dict) and isinstance(package.get("manifest_path"), str)
    }
    packages: list[dict] = []
    seen: set[str] = set()

    def add(package: dict) -> None:
        manifest = str(Path(package["manifest_path"]).resolve())
        if manifest in seen:
            return
        seen.add(manifest)
        packages.append(package)
        for dependency in package.get("dependencies") or []:
            if not isinstance(dependency, dict):
                continue
            path = dependency.get("path")
            if not isinstance(path, str) or not path:
                continue
            dependency_manifest = (Path(manifest).parent / path / "Cargo.toml").resolve()
            if not dependency_manifest.is_file():
                continue
            dependency_package = by_manifest.get(str(dependency_manifest))
            if dependency_package is None:
                dependency_package = _toml_package(dependency_manifest)
            add(dependency_package)

    add(selected_package)
    # A path dependency outside the selected package's workspace is not in
    # `cargo metadata --no-deps`; recurse through its TOML tables.
    index = 0
    while index < len(packages):
        package = packages[index]
        index += 1
        manifest = Path(package["manifest_path"]).resolve()
        for dependency_manifest in _toml_path_dependencies(manifest):
            if str(dependency_manifest) in seen:
                continue
            dependency_package = by_manifest.get(str(dependency_manifest))
            if dependency_package is None:
                try:
                    dependency_package = _toml_package(dependency_manifest)
                except (OSError, tomllib.TOMLDecodeError):
                    continue
            add(dependency_package)
    return packages


def _source_scan(
    workspace: Path,
    metadata: dict,
    selected_package: dict,
    selected_target: dict,
    output_root: Path,
) -> tuple[list[Path], dict]:
    packages = _collect_path_packages(workspace, metadata, selected_package)
    files: set[Path] = set()
    records: list[dict] = []
    fallbacks: list[dict] = []
    for package in packages:
        manifest = Path(package["manifest_path"]).resolve()
        package_root = manifest.parent
        if package is selected_package:
            targets = [selected_target]
        else:
            targets = [
                target
                for target in package.get("targets") or []
                if isinstance(target, dict)
                and any(kind in ("lib", "proc-macro") for kind in target.get("kind") or [])
            ]
        if not targets:
            targets = [
                target for target in package.get("targets") or [] if isinstance(target, dict)
            ][:1]
        package_files: set[Path] = set()
        fallback: str | None = None
        for target in targets:
            source = target.get("src_path")
            if not isinstance(source, str) or not Path(source).is_file():
                fallback = f"{package.get('name')} has no resolvable target source"
                break
            target_files, target_fallback = _module_tree_files(
                Path(source), package_root
            )
            package_files.update(target_files)
            if target_fallback:
                fallback = target_fallback
                break
        build_path = package.get("build_path")
        if fallback is None and isinstance(build_path, str) and Path(build_path).is_file():
            build_files, build_fallback = _module_tree_files(
                Path(build_path), package_root
            )
            package_files.update(build_files)
            if build_fallback:
                fallback = build_fallback
        if fallback is not None:
            package_files = set(
                _source_files(workspace, str(package_root), output_root)
            )
            if isinstance(build_path, str) and Path(build_path).is_file():
                package_files.add(Path(build_path).resolve())
            fallbacks.append(
                {"package": str(package.get("name")), "reason": fallback}
            )
        files.update(package_files)
        records.append(
            {
                "package": str(package.get("name")),
                "manifest": _display_path(workspace, manifest),
                "crate_dir": _display_path(workspace, package_root),
                "files": sorted(
                    _display_path(workspace, path) for path in package_files
                ),
                "fallback": fallback,
            }
        )
    if fallbacks and len(fallbacks) == len(records):
        mode = "directory-fallback"
    elif fallbacks:
        mode = "mixed"
    else:
        mode = "module-tree"
    return sorted(files), {
        "mode": mode,
        "packages": records,
        "fallbacks": fallbacks,
    }


def _input_hashes(
    workspace: Path,
    manifest_path: Path,
    crate_dir: str,
    lockfile: Path,
    toolchain_file: Path | None,
    cargo_path: Path,
    config_files: list[Path],
    output_root: Path | None = None,
    source_files: list[Path] | None = None,
    extra_files: list[Path] | None = None,
) -> dict[str, str]:
    paths: list[Path] = [
        manifest_path,
        workspace / crate_dir / "Cargo.toml",
        lockfile,
        cargo_path,
    ]
    descriptor_path = workspace / "project-descriptor.json"
    if descriptor_path.is_file():
        paths.append(descriptor_path)
    workspace_manifest = workspace / "Cargo.toml"
    if workspace_manifest.is_file() and workspace_manifest.resolve() != (workspace / crate_dir / "Cargo.toml").resolve():
        paths.append(workspace_manifest)
    if toolchain_file is not None:
        paths.append(toolchain_file)
    paths.extend(config_files)
    build_script = workspace / crate_dir / "build.rs"
    if build_script.is_file():
        paths.append(build_script)
    if source_files is None:
        paths.extend(_source_files(workspace, crate_dir, output_root))
    else:
        paths.extend(source_files)
    paths.extend(extra_files or [])
    hashes: dict[str, str] = {}
    for path in paths:
        if path.is_file() and not path.is_symlink():
            hashes[_display_path(workspace, path)] = _sha256_file(path)
    return hashes


def _configuration_payload(
    *,
    package: str,
    crate_dir: str,
    target_kind: str,
    target_name: str,
    cargo_manifest: str,
    target: str,
    features: tuple[str, ...],
    cfg: tuple[str, ...],
    toolchain: str,
    lockfile: str,
    lockfile_sha256: str,
    cargo: str,
    matrix_entry: str | None,
    extra_args: tuple[str, ...] = (),
    why3find: dict | None = None,
) -> dict:
    payload = {
        "package": package,
        "crate_dir": crate_dir,
        "target": {"kind": target_kind, "name": target_name},
        "cargo_manifest": cargo_manifest,
        "target_triple": target,
        "features": list(features),
        "cfg": list(cfg),
        "toolchain": toolchain,
        "lockfile": {"path": lockfile, "sha256": lockfile_sha256},
        "cargo": cargo,
        "matrix_entry": matrix_entry,
    }
    # Only explicit --extra-arg values are recorded; an ordinary run keeps the
    # same digest shape as before this field existed.
    if extra_args:
        payload["extra_args"] = list(extra_args)
    if why3find is not None:
        payload["why3find"] = dict(why3find)
    return payload


def _configuration_payload_for_run(run: "VerifierRun") -> dict:
    return _configuration_payload(
        package=run.package,
        crate_dir=run.crate_dir,
        target_kind=run.target_kind,
        target_name=run.target_name,
        cargo_manifest=run.cargo_manifest,
        target=run.target,
        features=run.features,
        cfg=run.cfg,
        toolchain=run.toolchain,
        lockfile=run.lockfile,
        lockfile_sha256=run.lockfile_sha256,
        cargo=run.cargo,
        matrix_entry=run.matrix_entry,
        extra_args=run.extra_args,
        why3find=run.why3find,
    )


def _resolve_executable(workspace: Path, value: str) -> Path | None:
    candidate = Path(value)
    if candidate.is_absolute() or "/" in value:
        path = candidate if candidate.is_absolute() else workspace / candidate
        path = path.resolve()
        return path if path.is_file() and os.access(path, os.X_OK) else None
    found = shutil.which(value)
    if found is None:
        return None
    path = Path(found).resolve()
    return path if path.is_file() and os.access(path, os.X_OK) else None


def _passthrough_binary_hashes(
    workspace: Path, environment: dict[str, str], names: tuple[str, ...]
) -> dict[str, str]:
    hashes: dict[str, str] = {}
    for name in names:
        if name not in _EXECUTABLE_PASSTHROUGH:
            continue
        value = environment.get(name)
        if value is None:
            continue
        path = _resolve_executable(workspace, value)
        if path is None:
            raise VerifierRunError(
                "passthrough-unresolved",
                f"{name} is set but does not resolve to an executable file",
            )
        hashes[name] = _sha256_file(path)
    return hashes


def _cargo_config_note() -> str | None:
    source = os.environ.get("CARGO_HOME")
    if source is None:
        home = os.environ.get("HOME")
        if not home:
            return None
        source = str(Path(home) / ".cargo")
    for name in ("config.toml", "config"):
        candidate = Path(source) / name
        if candidate.is_file():
            return (
                f"{candidate} exists and is not loaded because CARGO_HOME is per-run"
            )
    return None


def _isolated_environment(
    run_root: Path,
    *,
    verifier: str,
    passthrough: tuple[str, ...],
    **extra: str,
) -> dict[str, str]:
    """Build the child environment from an explicit allowlist.

    Ambient ``CARGO_*``/rustc variables (``RUSTFLAGS``, ``CARGO_BUILD_TARGET``,
    ``RUSTC_WRAPPER``, ...) are deliberately not copied. ``PATH``, ``HOME`` and
    ``RUSTUP_HOME`` are the deliberate exceptions rustup needs; they are
    recorded in the run's environment. ``CARGO_HOME`` is a fresh per-run
    directory so the user's ``~/.cargo/config.toml`` cannot change the build.
    The verifier's own tool variables are passed only when named in the
    per-verifier list, and their names (not values) are recorded on the run.
    ``XDG_*`` directories are per-run, not inherited.
    """
    environment = {
        name: os.environ[name]
        for name in _AMBIENT_ALLOWLIST
        if name in os.environ
    }
    for name in passthrough:
        if name in os.environ:
            environment[name] = os.environ[name]
    source = os.environ.get("CARGO_HOME")
    if source is None and environment.get("HOME"):
        source = str(Path(environment["HOME"]) / ".cargo")
    if source:
        environment["LIGATURE_CARGO_HOME_SOURCE"] = source
    environment["CARGO_HOME"] = str(run_root / "cargo-home")
    environment["XDG_CONFIG_HOME"] = str(run_root / "xdg" / "config")
    environment["XDG_CACHE_HOME"] = str(run_root / "xdg" / "cache")
    environment["XDG_DATA_HOME"] = str(run_root / "xdg" / "data")
    environment.update(extra)
    return environment


def _cargo_feature_flags(features: tuple[str, ...]) -> list[str]:
    """Resolve manifest features into Cargo's feature-selection flags.

    ``default`` names Cargo's default feature set, which is already enabled
    when ``--no-default-features`` is absent; it is not a feature a package
    must declare. Forwarding it literally makes Cargo refuse a package with no
    ``[features]`` table ("does not contain this feature: default"). Creusot
    and Verus therefore follow the documented policy: with ``default`` present,
    omit ``--no-default-features`` and pass only the remaining explicit
    features; without it, disable the default set and pass the explicit list.
    """
    if "default" in features:
        explicit = [feature for feature in features if feature != "default"]
        return ["--features", ",".join(explicit)] if explicit else []
    flags = ["--no-default-features"]
    if features:
        flags.extend(["--features", ",".join(features)])
    return flags


def _verifier_command(
    *,
    cargo: str,
    verifier: str,
    toolchain: str,
    config_file: Path,
    cargo_manifest: str,
    package: str,
    target_kind: str,
    target_name: str,
    target: str,
    build_dir: Path,
    features: tuple[str, ...],
    extra_args: tuple[str, ...],
) -> list[str]:
    argv = [
        cargo,
        f"+{toolchain}",
        "--config",
        str(config_file),
        verifier,
    ]
    if verifier == "kani":
        argv.extend(["-Z", "unstable-options"])
    elif verifier == "verus":
        argv.append("verify")
    selector = _TARGET_SELECTORS.get(target_kind)
    if selector is None:
        raise VerifierRunError(
            "target-unsupported", f"unsupported target kind {target_kind!r} for a verifier run"
        )
    target_args = [selector]
    if target_kind != "lib":
        target_args.append(target_name)
    if verifier == "creusot":
        # cargo-creusot 0.16 takes its own options before `--` and forwards
        # Cargo flags after it. It writes proof artifacts to the crate-local
        # verif/ tree that its why3find step reads, so the run relocates them
        # into the per-run proof directory after the verifier exits.
        cargo_flags = [
            "--package", package,
            *target_args,
            "--target", target,
            "--target-dir", str(build_dir),
            "--locked",
            "--offline",
            *_cargo_feature_flags(features),
        ]
        argv.extend(["--", *cargo_flags, *extra_args])
        return argv
    if verifier == "kani":
        # The pinned cargo-kani has no --target or --locked, and run-verifier
        # deliberately does not forward Kani feature flags. A non-default
        # feature set is refused instead of silently running a different
        # configuration.
        unsupported = [feature for feature in features if feature != "default"]
        if unsupported:
            raise VerifierRunError(
                "features-unsupported",
                "run-verifier cannot select Kani feature(s) "
                f"{', '.join(unsupported)} explicitly; run the package with its "
                "default feature set",
            )
        argv.extend([
            "--manifest-path", cargo_manifest,
            "--package", package,
            *target_args,
            "--target-dir", str(build_dir),
            "--output-format", "regular",
            "--output-into-files",
        ])
        argv.extend(extra_args)
        return argv
    # cargo-verus refuses any Verus-irrelevant argument that precedes a
    # Cargo-forwarded one. Its own recognised options (manifest/package/
    # target-dir/locked/offline/features/config) therefore come first, and
    # the `--lib`/`--bin` selector last. `--target` is not one of its
    # recognised options, so the target triple is pinned through
    # `--config build.target=...`. The machine-readable result is requested
    # from the Verus binary (not cargo-verus) after the selector with
    # `-- --output-json`; cargo-verus rejects it before the `--`
    # (chainlink #222, measured on swisstable-verus/icl-creusot-verus).
    if "--output-json" in extra_args:
        raise VerifierRunError(
            "output-json-reserved",
            "--output-json is reserved by run-verifier for the Verus result it "
            "captures to proof/verus.json; remove it from --extra-arg",
        )
    argv.extend([
        "--manifest-path", cargo_manifest,
        "--package", package,
        "--target-dir", str(build_dir),
        "--locked",
        "--offline",
        *_cargo_feature_flags(features),
    ])
    argv.extend(["--config", f'build.target="{target}"'])
    argv.extend(target_args)
    argv.extend(extra_args)
    argv.extend(["--", "--output-json"])
    return argv

def resolve_verifier_run(
    workspace: Path,
    work_package: str,
    verifier: str | None = None,
    *,
    run_id: str | None = None,
    output_root: Path | None = None,
    descriptor: dict | None = None,
    cargo: str = "cargo",
    extra_args: tuple[str, ...] = (),
) -> VerifierRun:
    """Resolve one verifier run from the work package and selected verifier."""
    workspace = workspace.resolve()
    manifest_path, manifest = _load_manifest(workspace, work_package)
    selected = _selected_verifier(manifest, verifier)
    if descriptor is None:
        descriptor = load_project_descriptor(workspace / "project-descriptor.json")
    crate_dir, cargo_manifest = _manifest_crate_dir(workspace, manifest, descriptor)
    # Canonicalise once: the command and the record must carry the same form,
    # otherwise a symlinked crate directory makes --check compare the resolved
    # record path with an unresolved command path.
    cargo_manifest = cargo_manifest.resolve()
    if not cargo_manifest.is_file():
        raise VerifierRunError(
            "cargo-manifest-missing",
            f"the descriptor's crate {crate_dir!r} has no Cargo.toml at "
            f"{_display_path(workspace, cargo_manifest)}",
        )
    cargo_argv, cargo_path = _resolve_cargo(workspace, cargo)
    verus_binary_hash = (
        verus_binary_sha256(workspace, descriptor) if selected == "verus" else None
    )
    metadata = _metadata(cargo_argv, workspace, cargo_manifest)
    package, target = _package_for_manifest(metadata, cargo_manifest)
    verus_opt_in = (
        _verus_opt_in(package, metadata.get("metadata"))
        if selected == "verus"
        else None
    )
    provenance = manifest.get("provenance") or {}
    if not isinstance(provenance, dict):
        raise VerifierRunError("provenance-missing", "the manifest has no provenance object")
    toolchain = provenance.get("toolchain")
    target_triple = provenance.get("target")
    features_value = provenance.get("features")
    if not isinstance(toolchain, str) or not toolchain:
        raise VerifierRunError("provenance-missing", "manifest provenance.toolchain is missing")
    if not isinstance(target_triple, str) or not target_triple:
        raise VerifierRunError("provenance-missing", "manifest provenance.target is missing")
    if not isinstance(features_value, list) or any(
        not isinstance(feature, str) or not feature for feature in features_value
    ):
        raise VerifierRunError(
            "provenance-missing", "manifest provenance.features must be an array of strings"
        )
    features = tuple(sorted(set(features_value)))
    lockfile = _lockfile(workspace, metadata, crate_dir)
    lockfile_sha = _sha256_file(lockfile)
    cache_key, cache_root, cache_entries, cache_digest = _cache_state(workspace, lockfile_sha)
    toolchain_file = _toolchain_file(workspace, crate_dir, metadata)
    _check_toolchain_file(toolchain_file, toolchain)
    matrix_entry = _matrix_entry(descriptor, crate_dir, selected)
    # chainlink #245: resolve the exact installed version now, but do not
    # refuse resolution: --dry-run/--fetch-cache must be able to report the
    # condition as pending, exactly like the cache and why3find checks.
    # execute_verifier_run refuses before creating anything or invoking the
    # verifier. with_command_executable() clears the problem for a
    # test/embedding runner that substitutes the executable.
    try:
        version_observation = verifier_pins.observe(
            selected,
            workspace,
            descriptor,
            matrix_entry=matrix_entry,
        )
    except verifier_matrix.MatrixError as exc:  # pragma: no cover - bundled matrix is valid
        version_observation = verifier_pins.Observation(
            verifier=selected,
            state=verifier_pins.UNAVAILABLE,
            code=verifier_pins.PROBLEM_UNAVAILABLE,
            message=f"cannot read the verifier compatibility matrix: {exc}",
        )
    verifier_version = (
        version_observation.observed_version if version_observation.ok else None
    )
    version_problem = (
        None
        if version_observation.ok or not version_observation.enforced
        else {
            "code": version_observation.code or verifier_pins.PROBLEM_UNSUPPORTED,
            "message": version_observation.message,
            "required_inputs": [
                (
                    f"install exactly a supported {selected} version "
                    f"({', '.join(version_observation.required_versions) or 'see the matrix'}) "
                    "or update the descriptor's toolchains[] selection"
                )
            ],
        }
    )
    audit_errors = _audit_drift(workspace, descriptor, crate_dir)
    if audit_errors:
        raise VerifierRunError(
            "build-file-drift",
            "the crate's audited build files do not match the current configuration: "
            + "; ".join(audit_errors),
        )

    run_id = run_id or (
        datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
    )
    if not all(character.isalnum() or character in "-_." for character in run_id):
        raise VerifierRunError(
            "run-id-invalid", f"run id {run_id!r} may contain only letters, digits, '-', '_' and '.'"
        )
    if run_id in (".", "..") or run_id.startswith("."):
        raise VerifierRunError(
            "run-id-invalid", f"run id {run_id!r} must not be a dot path component"
        )
    root = (output_root or DEFAULT_OUTPUT_ROOT)
    if not root.is_absolute():
        root = workspace / root
    run_root = root / work_package / selected / run_id
    if run_root.exists():
        raise VerifierRunError(
            "run-root-exists",
            f"refusing to reuse the existing verifier run root {_display_path(workspace, run_root)}",
        )

    # Without a --target flag cargo-kani always builds for its own host, so a
    # non-host provenance target is refused above. All verifiers start in the
    # crate directory; the manifest is passed as its canonical absolute path.
    cwd = workspace / crate_dir
    config_files = _pinned_cargo_configs(workspace, crate_dir, cwd)
    why3find: dict | None = None
    why3find_source: Path | None = None
    if selected == "creusot":
        # Resolve even when the requirement is not met: --dry-run and
        # --fetch-cache must still report the pending requirement, and the
        # missing/stale crate-root copy is refused only when executing.
        why3find = _creusot_why3find_state(workspace, crate_dir)
        source, _staged = _creusot_why3find_paths(workspace, crate_dir)
        if source.is_file() and not source.is_symlink():
            why3find_source = source
    build_dir = run_root / "target"
    proof_dir = run_root / "proof"
    config_file = run_root / "config" / "cargo-config.toml"
    command = _verifier_command(
        cargo=cargo_argv,
        verifier=selected,
        toolchain=toolchain,
        config_file=config_file,
        cargo_manifest=str(cargo_manifest),
        package=str(package["name"]),
        target_kind=target["kind"],
        target_name=target["name"],
        target=target_triple,
        build_dir=build_dir,
        features=features,
        extra_args=extra_args,
    )
    config_payload = _configuration_payload(
        package=str(package["name"]),
        crate_dir=crate_dir,
        target_kind=target["kind"],
        target_name=target["name"],
        cargo_manifest=_display_path(workspace, cargo_manifest),
        target=target_triple,
        features=features,
        cfg=(),
        toolchain=toolchain,
        lockfile=_display_path(workspace, lockfile),
        lockfile_sha256=lockfile_sha,
        cargo=cargo_argv,
        matrix_entry=matrix_entry,
        extra_args=extra_args,
        why3find=why3find,
    )
    passthrough = tuple(
        name
        for name in _VERIFIER_PASSTHROUGH.get(selected, ())
        if name in os.environ
    )
    environment = _isolated_environment(
        run_root,
        verifier=selected,
        passthrough=passthrough,
        CARGO_TARGET_DIR=str(build_dir),
        TMPDIR=str(run_root / "tmp"),
        LIGATURE_RUN_ID=run_id,
        LIGATURE_RUN_ROOT=str(run_root),
        LIGATURE_VERIFIER=selected,
        LIGATURE_WORK_PACKAGE=work_package,
        CARGO_NET_OFFLINE="true",
    )
    passthrough_hashes = _passthrough_binary_hashes(workspace, environment, passthrough)
    if selected == "kani":
        # Probe exactly as the real Kani run will run: the pinned toolchain,
        # the crate directory and the isolated environment. The pinned
        # cargo-kani has no --target flag and does not honour
        # CARGO_BUILD_TARGET (verified experimentally); the environment pin
        # would silently do nothing, so refuse instead of recording it.
        host_target = _host_target_triple(
            cargo_argv,
            toolchain,
            cwd=cwd,
            environment=environment,
        )
        if target_triple != host_target:
            raise VerifierRunError(
                "target-unsupported",
                "cargo-kani cannot build the manifest's provenance target "
                f"{target_triple!r}: it has no --target option and ignores "
                f"CARGO_BUILD_TARGET, so it always builds for its host target "
                f"{host_target!r}. Run Kani on a host-target manifest or use a "
                "Kani version that accepts --target.",
            )
    source_files, source_scan = _source_scan(
        workspace, metadata, package, target, root
    )
    package_manifests = [
        Path(record["manifest"])
        if Path(record["manifest"]).is_absolute()
        else workspace / record["manifest"]
        for record in source_scan["packages"]
    ]
    if why3find_source is not None:
        package_manifests.append(why3find_source)
    input_hashes = _input_hashes(
        workspace,
        manifest_path,
        crate_dir,
        lockfile,
        toolchain_file,
        cargo_path,
        config_files,
        output_root=root,
        source_files=source_files,
        extra_files=package_manifests,
    )
    return VerifierRun(
        workspace=workspace,
        work_package=work_package,
        obligations=tuple(
            sorted(
                str(obligation)
                for obligation in manifest.get("obligations") or []
                if isinstance(obligation, str)
            )
        ),
        verifier=selected,
        run_id=run_id,
        run_root=run_root,
        output_root=_display_path(workspace, root),
        cwd=cwd,
        package=str(package["name"]),
        crate_dir=crate_dir,
        target_kind=target["kind"],
        target_name=target["name"],
        cargo_manifest=_display_path(workspace, cargo_manifest),
        cargo=cargo_argv,
        target=target_triple,
        features=features,
        cfg=(),
        toolchain=toolchain,
        lockfile=_display_path(workspace, lockfile),
        lockfile_sha256=lockfile_sha,
        toolchain_file=(
            _display_path(workspace, toolchain_file) if toolchain_file is not None else None
        ),
        matrix_entry=matrix_entry,
        command=tuple(command),
        extra_args=tuple(extra_args),
        environment=environment,
        passthrough_names=passthrough,
        passthrough_hashes=passthrough_hashes,
        cargo_config_note=_cargo_config_note(),
        cache_key=cache_key,
        cache_path=_display_path(workspace, cache_root),
        cache_listing_sha256=cache_digest,
        cache_file_count=len(cache_entries),
        source_files=tuple(_display_path(workspace, path) for path in source_files),
        source_scan=source_scan,
        input_hashes=input_hashes,
        config_digest=_canonical_digest(config_payload),
        config_file=_display_path(workspace, config_file),
        why3find=why3find,
        verus_binary_sha256=verus_binary_hash,
        verifier_version=verifier_version,
        verifier_version_problem=version_problem,
        verus_opt_in=verus_opt_in,
    )


def _run_schema() -> dict:
    return json.loads(resources.resource_path("docs", "verifier-run-schema.json").read_text())


PRODUCER_PROVENANCE_FILENAME = "producer-provenance.json"


def _producer_provenance() -> dict | None:
    """Run-linked identity of the build producing this record, or None.

    Only a packaged build that verifies its own archive says which build
    actually ran (scripts/adjudicator.py). A source checkout is unattested by
    construction (`verified: "unknown"`), and a packaged build whose running
    bytes do not match its embedded manifest must not donate its identity to
    the record either: both publish no provenance output.

    The record binds this document as an ordinary v1.0 ``outputs`` entry, so
    no schema change is needed and no caller supplies a provenance file.
    """
    try:
        info = adjudicator.current_identity()
    except Exception:  # noqa: BLE001 -- identity is optional run metadata
        return None
    if not adjudicator.identity_ok(info):
        return None
    provenance = {
        "schema": "ligature-producer-provenance/1.0",
        "product_name": info.get("product_name"),
        "product_version": info.get("version"),
        "content_hash": info.get("content_hash"),
    }
    if info.get("source_commit") is not None:
        provenance["source_commit"] = info["source_commit"]
    if info.get("source_dirty") is not None:
        provenance["source_dirty"] = info["source_dirty"]
        if info["source_dirty"] is True and info.get("working_tree_diff_hash") is not None:
            provenance["working_tree_diff_hash"] = info["working_tree_diff_hash"]
    return provenance


def _output_files(run_root: Path, proof_dir: Path) -> list[dict]:
    files: list[dict] = []
    if not proof_dir.is_dir():
        return files
    for path in sorted(proof_dir.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        files.append(
            {
                "path": path.relative_to(run_root).as_posix(),
                "sha256": _sha256_file(path),
            }
        )
    return files


def _tail(text: str, limit: int = 4000) -> str:
    return text[-limit:] if len(text) > limit else text


def _verus_json_documents(text: str) -> tuple[list[dict], str | None]:
    """Decode the JSON document stream ``cargo verus ... -- --output-json`` prints.

    A real workspace emits more than one concatenated document: the
    toolchain/vstd pass first, the crate result last (#252). Each document is
    decoded separately so the second is not rejected as ``Extra data``.
    """
    decoder = json.JSONDecoder()
    documents: list[dict] = []
    index = 0
    while True:
        while index < len(text) and text[index] in " \t\r\n":
            index += 1
        if index >= len(text):
            return documents, None
        try:
            document, index = decoder.raw_decode(text, index)
        except json.JSONDecodeError as exc:
            return documents, str(exc)
        if not isinstance(document, dict):
            return documents, "printed a JSON value that is not a Verus JSON object"
        documents.append(document)


def _crate_verus_document(documents: list[dict]) -> dict | None:
    """The crate result from a Verus document stream (last qualifying one).

    A document qualifies only with both ``verification-results`` and
    ``func-details``. The release object (``verus``) is copied from an earlier
    document when the crate document lacks it, so the captured file keeps the
    version record-assurance needs.
    """
    for index in range(len(documents) - 1, -1, -1):
        document = documents[index]
        if "verification-results" in document and "func-details" in document:
            if not isinstance(document.get("verus"), dict):
                for earlier in reversed(documents[:index]):
                    if isinstance(earlier.get("verus"), dict):
                        document = {**document, "verus": earlier["verus"]}
                        break
            return document
    return None


def _verification_evidence(verifier: str, stdout: str, stderr: str) -> dict | None:
    """Structured evidence about whether the verifier checked anything.

    Only Verus has a captured, stable zero-work signature: the opt-in warning
    (chainlink #243). Kani and Creusot keep the field absent until real captured
    output with an equally stable signature exists.
    """
    if verifier != "verus":
        return None
    return {
        "no_crates_opted_in": _NO_CRATE_OPT_IN_PREFIX in (stdout + "\n" + stderr).lower()
    }


def _recorded_no_verification(record: dict) -> str | None:
    """Return a --check finding when a record cannot be verification evidence.

    Both the structured flag and the recorded output tails are inspected, so a
    legacy 1.6.3 record that still says ``completed`` is rejected without a
    schema change.
    """
    process = record.get("process")
    if not isinstance(process, dict):
        return None
    evidence = process.get("verification_evidence")
    flagged = (
        isinstance(evidence, dict)
        and evidence.get("no_crates_opted_in") is True
    )
    warned = any(
        isinstance(process.get(key), str)
        and _NO_CRATE_OPT_IN_PREFIX in process[key].lower()
        for key in ("stdout_tail", "stderr_tail")
    )
    if not flagged and not warned:
        return None
    return (
        "the record is a run that verified nothing: cargo verus reported that "
        f"it '{_NO_CRATE_OPT_IN_PREFIX}'; add [package.metadata.verus] "
        "verify = true to the crate's (or the workspace's) Cargo.toml and "
        "re-run the verifier to publish a new record"
    )


def _record(
    run: VerifierRun,
    *,
    status: str,
    started_at: str,
    ended_at: str,
    process: dict,
    outputs: list[dict],
    reason: str | None,
    input_hashes: dict[str, str],
) -> dict:
    return {
        "schema_version": RUN_SCHEMA_VERSION,
        "kind": RUN_KIND,
        "run_id": run.run_id,
        "work_package": run.work_package,
        "obligations": list(run.obligations),
        "verifier": run.verifier,
        "status": status,
        "reason": reason,
        "started_at": started_at,
        "ended_at": ended_at,
        "run_root": _display_path(run.workspace, run.run_root),
        "environment_passthrough": list(run.passthrough_names),
        "environment_passthrough_hashes": dict(run.passthrough_hashes),
        **(
            {"verus_binary_sha256": run.verus_binary_sha256}
            if run.verus_binary_sha256 is not None
            else {}
        ),
        **(
            {"verifier_version": run.verifier_version}
            if run.verifier_version is not None
            else {}
        ),
        "cache": {
            "key": run.cache_key,
            "path": run.cache_path,
            "listing_sha256": run.cache_listing_sha256,
            "file_count": run.cache_file_count,
            "fetch_shape": CACHE_FETCH_SHAPE,
        },
        "source_scan": run.source_scan,
        "configuration": {
            "package": run.package,
            "crate_dir": run.crate_dir,
            "target": {"kind": run.target_kind, "name": run.target_name},
            "cargo_manifest": run.cargo_manifest,
            "target_triple": run.target,
            "features": list(run.features),
            "cfg": list(run.cfg),
            "toolchain": run.toolchain,
            "lockfile": {"path": run.lockfile, "sha256": run.lockfile_sha256},
            "cargo": run.cargo,
            "matrix_entry": run.matrix_entry,
            **({"extra_args": list(run.extra_args)} if run.extra_args else {}),
            "command": list(run.command),
            "cwd": _display_path(run.workspace, run.cwd),
            "environment": {
                name: value
                for name, value in run.environment.items()
                if name not in run.passthrough_names
            },
            "cargo_config_note": run.cargo_config_note,
            "config_file": run.config_file,
            "config_digest": run.config_digest,
            "command_shape": RUN_COMMAND_SHAPE,
            **({"why3find": dict(run.why3find)} if run.why3find is not None else {}),
        },
        "input_hashes": dict(input_hashes),
        "outputs": outputs,
        "process": process,
    }


def _run_output_root(run: VerifierRun) -> Path:
    path = Path(run.output_root)
    return path if path.is_absolute() else run.workspace / path


def _current_input_hashes(run: VerifierRun) -> dict[str, str]:
    config_paths = _pinned_cargo_configs(run.workspace, run.crate_dir, run.cwd)
    output_root = _run_output_root(run)
    source_files = [
        Path(path) if Path(path).is_absolute() else run.workspace / path
        for path in run.source_files
    ]
    for package in run.source_scan.get("packages") or []:
        if not isinstance(package, dict) or package.get("fallback") is None:
            continue
        crate_dir = package.get("crate_dir")
        if isinstance(crate_dir, str) and crate_dir:
            source_files.extend(_source_files(run.workspace, crate_dir, output_root))
    extra_files = [
        Path(package["manifest"])
        if Path(package["manifest"]).is_absolute()
        else run.workspace / package["manifest"]
        for package in run.source_scan.get("packages") or []
        if isinstance(package, dict) and isinstance(package.get("manifest"), str)
    ]
    if run.verifier == "creusot":
        source, _staged = _creusot_why3find_paths(run.workspace, run.crate_dir)
        if source.is_file() and not source.is_symlink():
            extra_files.append(source)
    return _input_hashes(
        run.workspace,
        run.workspace / "ci" / "manifest" / f"{run.work_package}.json",
        run.crate_dir,
        run.workspace / run.lockfile,
        run.workspace / run.toolchain_file if run.toolchain_file else None,
        Path(run.cargo).resolve(),
        config_paths,
        output_root=output_root,
        source_files=source_files,
        extra_files=extra_files,
    )


def _as_text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _kill_process_group(process) -> None:
    try:
        os.killpg(os.getpgid(process.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def _run_process(
    command: list[str],
    *,
    workspace: Path,
    environment: dict[str, str],
    timeout: int,
) -> tuple[int | None, str, str, bool]:
    """Run in a new session and kill the whole process group on any failure."""
    process = subprocess.Popen(
        command,
        cwd=workspace,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=environment,
        start_new_session=True,
    )
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except BaseException as exc:
        _kill_process_group(process)
        # An escaped descendant can keep the pipes open; never let cleanup
        # hang after the kill. Two bounded attempts, then force the direct
        # child and accept the captured prefix.
        try:
            stdout, stderr = process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            try:
                stdout, stderr = process.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                stdout, stderr = "", ""
        if isinstance(exc, subprocess.TimeoutExpired):
            return None, _as_text(stdout), _as_text(stderr), True
        raise
    else:
        return process.returncode, _as_text(stdout), _as_text(stderr), False
    finally:
        if process.poll() is None:
            _kill_process_group(process)


def execute_verifier_run(
    run: VerifierRun,
    *,
    runner=subprocess.run,
    timeout: int = 3600,
) -> dict:
    """Execute a resolved run, publish its record atomically and return it.

    Creusot runs on one crate are serialised: the lock is taken before any
    pre-flight check, so a run that waited re-validates its pinned inputs
    against what the earlier run left behind, and is always released.
    """
    if run.verifier == "creusot":
        with _creusot_crate_lock(
            run, wait=max(timeout + 300, CREUSOT_LOCK_WAIT_SECONDS)
        ):
            return _execute_verifier_run_locked(run, runner=runner, timeout=timeout)
    return _execute_verifier_run_locked(run, runner=runner, timeout=timeout)


def _execute_verifier_run_locked(
    run: VerifierRun,
    *,
    runner=subprocess.run,
    timeout: int = 3600,
) -> dict:
    # chainlink #245: refuse an absent/unsupported verifier before creating
    # anything or invoking Cargo. --dry-run reports the same condition as a
    # pending warning, and with_command_executable() clears it for a
    # substituted test/embedding runner.
    if run.verifier_version_problem is not None:
        problem = run.verifier_version_problem
        raise VerifierRunError(
            str(problem["code"]),
            str(problem["message"]),
            list(problem.get("required_inputs") or []),
        )
    if run.run_root.exists():
        raise VerifierRunError(
            "run-root-exists",
            f"refusing to reuse the existing verifier run root {run.run_root}",
        )
    if run.verifier == "creusot":
        # Checked before anything is created, so a refusal leaves no run root.
        for existing in _creusot_generated_paths(run):
            if os.path.lexists(existing):
                raise VerifierRunError(
                    "creusot-output-exists",
                    f"{_display_path(run.workspace, existing)} already exists; "
                    "cargo-creusot would write into it and the run could not "
                    "tell its artifacts from the old ones. Move or remove it first.",
                    [_display_path(run.workspace, existing)],
                )
    # B4: enforce the pins taken at resolve time BEFORE creating anything or
    # invoking the verifier. A changed lockfile/configuration is a refusal,
    # not a run that later reports "input changed".
    current = _current_input_hashes(run)
    if current != run.input_hashes:
        changed = sorted(
            path for path in set(current) & set(run.input_hashes)
            if current[path] != run.input_hashes[path]
        )
        added = sorted(set(current) - set(run.input_hashes))
        removed = sorted(set(run.input_hashes) - set(current))
        raise VerifierRunError(
            "input-changed",
            "a pinned verifier input changed between resolve and execute"
            + (f": changed {', '.join(changed)}" if changed else "")
            + (f"; added {', '.join(added)}" if added else "")
            + (f"; removed {', '.join(removed)}" if removed else ""),
        )
    if _sha256_file(run.workspace / run.lockfile) != run.lockfile_sha256:
        raise VerifierRunError(
            "input-changed",
            f"the pinned lockfile {run.lockfile} changed between resolve and execute",
        )
    if _canonical_digest(_configuration_payload_for_run(run)) != run.config_digest:
        raise VerifierRunError(
            "configuration-changed",
            "the resolved verifier configuration no longer matches its pinned digest",
        )
    if run.verifier == "creusot":
        # The stable verif/why3find.json is the pinned input, but cargo-creusot
        # reads the crate-root copy. Require the documented staged copy now,
        # and only now: --dry-run/--fetch-cache report it as pending instead.
        _require_creusot_why3find(run.workspace, run.crate_dir)
    try:
        current_passthrough = _passthrough_binary_hashes(
            run.workspace, run.environment, run.passthrough_names
        )
    except VerifierRunError as exc:
        raise VerifierRunError("passthrough-changed", str(exc)) from exc
    if current_passthrough != run.passthrough_hashes:
        raise VerifierRunError(
            "passthrough-changed",
            "an executable verifier-tool passthrough changed between resolve and execute",
        )
    cache_root = run.workspace / run.cache_path
    problem = _cache_pending_problem(run, cache_root)
    if problem is not None:
        raise VerifierRunError(*problem)
    cache_entries = _cache_entries(cache_root)
    if _cache_listing_digest(cache_entries) != run.cache_listing_sha256:
        raise VerifierRunError(
            "cache-changed",
            f"the pinned Cargo cache {run.cache_path} changed after resolve; "
            "re-run the command or refresh it with --fetch-cache",
        )
    run.run_root.mkdir(parents=True)
    (run.run_root / ".incomplete").write_text("verifier run in progress\n")
    for directory in (
        run.build_dir,
        run.proof_dir,
        run.temp_dir,
        run.local_config_dir,
        run.run_root / "xdg" / "config",
        run.run_root / "xdg" / "cache",
        run.run_root / "xdg" / "data",
    ):
        directory.mkdir(parents=True, exist_ok=True)
    cargo_home = Path(run.environment.get("CARGO_HOME") or (run.run_root / "cargo-home"))
    cargo_home.mkdir(parents=True, exist_ok=True)
    try:
        shutil.copytree(cache_root, cargo_home, dirs_exist_ok=True)
    except OSError as exc:
        raise VerifierRunError(
            "cache-copy-failed",
            f"cannot seed the per-run CARGO_HOME from {run.cache_path}: {exc}",
        ) from exc
    config_path = run.run_root / "config" / "cargo-config.toml"
    write_atomically(
        config_path,
        "[build]\n"
        f"target-dir = {json.dumps(str(run.build_dir))}\n"
        f"# ligature verifier run {run.run_id}\n",
    )
    before = dict(current)
    before[run.config_file] = _sha256_file(config_path)
    try:
        started_at = _now()
        environment = dict(run.environment)
        if runner is subprocess.run:
            timed_out = False
            try:
                # All verifiers run from the crate directory, so Cargo discovers
                # that crate's `.cargo/config.toml` (a `[patch.crates-io]` entry,
                # for example) and the pinned configuration is actually applied.
                exit_code, stdout, stderr, timed_out = _run_process(
                    list(run.command),
                    workspace=run.cwd,
                    environment=environment,
                    timeout=timeout,
                )
            except OSError as exc:
                exit_code = None
                stdout = ""
                stderr = f"verifier run could not be executed: {exc}"
            except Exception as exc:  # noqa: BLE001 -- publish a failed record, never a traceback-only root
                exit_code = None
                stdout = ""
                stderr = f"verifier run failed before completion: {exc}"
        else:
            timed_out = False
            try:
                completed = runner(
                    list(run.command),
                    cwd=run.cwd,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    env=environment,
                    start_new_session=True,
                )
                exit_code = completed.returncode
                stdout = _as_text(completed.stdout)
                stderr = _as_text(completed.stderr)
            except subprocess.TimeoutExpired as exc:
                timed_out = True
                exit_code = None
                stdout = _as_text(
                    exc.stdout if getattr(exc, "stdout", None) is not None else getattr(exc, "output", None)
                )
                stderr = _as_text(exc.stderr)
                stderr += f"\nverifier run timed out after {timeout}s"
            except OSError as exc:
                exit_code = None
                stdout = ""
                stderr = f"verifier run could not be executed: {exc}"
            except Exception as exc:  # noqa: BLE001 -- publish a failed record, never a traceback-only root
                exit_code = None
                stdout = ""
                stderr = f"verifier run failed before completion: {exc}"
        ended_at = _now()

        relocation_error: str | None = None
        if run.verifier == "creusot":
            try:
                _relocate_creusot_outputs(run)
            except OSError as exc:
                relocation_error = f"could not relocate Creusot outputs into the run root: {exc}"
                stderr += f"\n{relocation_error}"
    except BaseException:
        # An interrupt (Ctrl-C, SIGTERM) or an unexpected error after cargo-creusot
        # may have started writing: remove its crate-local output so the next
        # run is not refused by creusot-output-exists, then re-raise.
        if run.verifier == "creusot":
            for leftover in _creusot_generated_paths(run):
                if not _remove_path(leftover):
                    print(
                        f"leftover Creusot output {leftover} could not be removed and "
                        "will block the next run until it is deleted",
                        file=sys.stderr,
                    )
            # The run root and its `.incomplete` marker stay as evidence of the
            # aborted run (every verifier); a retry uses a new run id.
        raise

    # chainlink #222: cargo-verus's --output-json is forwarded to the Verus
    # binary, which prints a JSON document stream on stdout. Capture the crate
    # result under the run's own proof directory so record-assurance can read
    # it from a path bound to run.json (outputs carries its SHA-256).
    verus_json_path = run.proof_dir / "verus.json"
    verus_json_error: str | None = None
    if run.verifier == "verus":
        documents, parse_error = _verus_json_documents(stdout)
        crate_document = _crate_verus_document(documents)
        if crate_document is not None:
            write_atomically(
                verus_json_path,
                json.dumps(crate_document, indent=2, sort_keys=True) + "\n",
            )
        elif parse_error is not None:
            verus_json_error = (
                "cargo-verus's -- --output-json output is not readable JSON: "
                + parse_error
            )
        elif documents:
            verus_json_error = (
                "cargo-verus printed JSON but no crate result (a document with "
                "`verification-results` and `func-details`)"
            )
        else:
            verus_json_error = (
                "cargo-verus printed no JSON document on stdout despite "
                "-- --output-json"
            )

    after = _current_input_hashes(run)
    after[run.config_file] = _sha256_file(config_path)
    changed = sorted(
        path for path in set(before) & set(after) if before[path] != after[path]
    )
    added = sorted(set(after) - set(before))
    removed = sorted(set(before) - set(after))
    evidence = _verification_evidence(run.verifier, stdout, stderr)
    reason = None
    if changed or added or removed:
        reason = (
            "a shared verifier input changed during the run"
            + (f": changed {', '.join(changed)}" if changed else "")
            + (f"; added {', '.join(added)}" if added else "")
            + (f"; removed {', '.join(removed)}" if removed else "")
        )
        status = "failed"
    elif relocation_error is not None:
        status = "failed"
        reason = relocation_error
    elif timed_out:
        status = "failed"
        reason = f"verifier run timed out after {timeout}s"
    elif evidence is not None and evidence["no_crates_opted_in"]:
        # cargo-verus exits 0 with this warning when it verified no crate. The
        # record is still published (it is evidence of what happened), but it
        # is a failed run and --check refuses it as verification evidence.
        status = "failed"
        reason = _NO_VERIFICATION_REASON
    elif exit_code != 0:
        status = "failed"
        reason = f"verifier command exited {exit_code}"
    elif verus_json_error is not None:
        # A completed Verus run must carry the machine-readable result the
        # command requested; otherwise record-assurance has nothing to
        # consume and --check has no hashed output (chainlink #222).
        status = "failed"
        reason = (
            verus_json_error
            + "; the run is not verification evidence until it publishes "
            "proof/verus.json"
        )
    else:
        status = "completed"
    outputs = _output_files(run.run_root, run.proof_dir)
    provenance = _producer_provenance()
    if provenance is not None:
        provenance_path = run.run_root / PRODUCER_PROVENANCE_FILENAME
        write_atomically(
            provenance_path,
            json.dumps(provenance, indent=2, sort_keys=True) + "\n",
        )
        outputs.append(
            {
                "path": PRODUCER_PROVENANCE_FILENAME,
                "sha256": _sha256_file(provenance_path),
            }
        )
    process = {
        "exit_code": exit_code,
        "timed_out": timed_out,
        "stdout_tail": _tail(stdout),
        "stderr_tail": _tail(stderr),
    }
    if evidence is not None:
        process["verification_evidence"] = evidence
    record = _record(
        run,
        status=status,
        started_at=started_at,
        ended_at=ended_at,
        process=process,
        outputs=outputs,
        reason=reason,
        input_hashes=after,
    )
    errors = list(make_validator(_run_schema()).iter_errors(record))
    if errors:
        raise VerifierRunError(
            "run-record-invalid",
            "the verifier run record is not schema-valid: "
            + "; ".join(error.message for error in errors[:5]),
        )
    write_atomically(run.record_path, json.dumps(record, indent=2, sort_keys=True) + "\n")
    incomplete = run.run_root / ".incomplete"
    if incomplete.exists():
        incomplete.unlink()
    return record


def _run_root_for_record(workspace: Path, record: dict) -> Path:
    run_root = record.get("run_root")
    if not isinstance(run_root, str) or not run_root:
        raise VerifierRunError("run-record-invalid", "the run record has no run_root")
    path = Path(run_root)
    return path if path.is_absolute() else workspace / path


def _expected_command(
    workspace: Path,
    verifier: str,
    configuration: dict,
    run_root: Path,
) -> list[str]:
    """Rebuild the exact invocation the command builder emits for a record.

    ``_verifier_command`` is the single source of truth for each verifier's
    flag set and flag order. ``--check`` compares the recorded command with
    this rebuilt command using exact string values, so dropping a flag or
    changing a value (Creusot's --offline and resolved feature flags, Kani's
    output mode, any pinned target) is a finding rather than a substring hit.
    The record's explicit --extra-arg values are replayed from the record.

    Derivable state is derived rather than trusted from the record: the build
    directory and --config file come from ``run_root`` and the manifest comes
    from ``crate_dir``. Editing those record fields consistently can therefore
    not hide a changed invocation.
    """
    build_dir = run_root / "target"
    config_file = run_root / "config" / "cargo-config.toml"
    crate_dir = configuration.get("crate_dir")
    if not isinstance(crate_dir, str) or not crate_dir:
        raise VerifierRunError(
            "run-record-invalid", "the record has no readable crate_dir"
        )
    manifest_path = (workspace / crate_dir / "Cargo.toml").resolve()
    target = configuration.get("target")
    if not isinstance(target, dict):
        raise VerifierRunError(
            "run-record-invalid", "the record has no readable target"
        )
    features = configuration.get("features")
    if not isinstance(features, list) or any(
        not isinstance(feature, str) for feature in features
    ):
        raise VerifierRunError(
            "run-record-invalid", "the record has no readable feature set"
        )
    extra_args = configuration.get("extra_args") or []
    if not isinstance(extra_args, list) or any(
        not isinstance(argument, str) for argument in extra_args
    ):
        raise VerifierRunError(
            "run-record-invalid", "the record has no readable extra-argument set"
        )
    return _verifier_command(
        cargo=str(configuration.get("cargo")),
        verifier=verifier,
        toolchain=str(configuration.get("toolchain")),
        config_file=config_file,
        cargo_manifest=str(manifest_path),
        package=str(configuration.get("package")),
        target_kind=str(target.get("kind")),
        target_name=str(target.get("name")),
        target=str(configuration.get("target_triple")),
        build_dir=build_dir,
        features=tuple(features),
        extra_args=tuple(extra_args),
    )


def check_next_action(workspace: Path, record_path: Path) -> dict | None:
    """Structured guidance when `--check` finds the work-package manifest gone.

    `--check` reports every inconsistency as a string, but a missing producer
    artifact has one concrete route: the plan -> exact-path grant ->
    `generate-work-package` sequence.  Return that shared action only for
    that condition; any unreadable record yields no action because there is
    no work-package id to route from (chainlink #236).
    """
    workspace = workspace.resolve()
    path = record_path / "run.json" if record_path.is_dir() else record_path
    try:
        record = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(record, dict):
        return None
    work_package = record.get("work_package")
    if not isinstance(work_package, str) or not work_package:
        return None
    manifest_path = workspace / "ci" / "manifest" / f"{work_package}.json"
    if manifest_path.is_file():
        return None
    return next_action.work_package_manifest_next_action(
        work_package=work_package,
        manifest_path=_display_path(workspace, manifest_path),
    )


def validate_verifier_run(workspace: Path, record_path: Path) -> list[str]:
    """Revalidate a published run against its current inputs and outputs."""
    workspace = workspace.resolve()
    path = record_path
    if path.is_dir():
        path = path / "run.json"
    try:
        record = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        return [f"{path} is not readable JSON: {exc}"]
    errors = list(make_validator(_run_schema()).iter_errors(record))
    if errors:
        return [f"{path} is not a valid verifier-run record: {error.message}" for error in errors[:5]]
    errors = []
    # chainlink #245: a record that names the verified version must still
    # name a supported/pinned one. Legacy records without the additive field
    # stay valid.
    recorded_version = record.get("verifier_version")
    if recorded_version is not None:
        descriptor = None
        descriptor_file = workspace / "project-descriptor.json"
        if descriptor_file.is_file():
            try:
                descriptor = load_project_descriptor(descriptor_file)
            except (ProjectDescriptorError, OSError):
                descriptor = None
        try:
            _normalized, version_problem = verifier_pins.check_evidence_version(
                str(record.get("verifier")),
                recorded_version,
                workspace,
                descriptor,
            )
        except verifier_matrix.MatrixError as exc:
            version_problem = None
            errors.append(f"cannot verify the recorded verifier version: {exc}")
        else:
            if version_problem is not None:
                errors.append(
                    f"{path} records verifier version {recorded_version!r}, which is not a "
                    f"supported pin: {version_problem.message}"
                )
    # A run that verified nothing is not evidence, whatever its status says.
    # This is checked before the command-shape gates so a legacy 1.6.3 record
    # that still says completed is rejected without a schema change (#243).
    no_verification = _recorded_no_verification(record)
    if no_verification is not None:
        errors.append(no_verification)
    configuration = record.get("configuration") or {}
    # A record published by an older command builder cannot be compared with
    # the current one. Say so explicitly instead of reporting a misleading
    # flag mismatch or digest failure; the record must be re-published.
    recorded_shape = configuration.get("command_shape")
    if recorded_shape != RUN_COMMAND_SHAPE:
        errors.append(
            f"{path} predates the current verifier command shape "
            f"(record command_shape {recorded_shape!r}, current "
            f"{RUN_COMMAND_SHAPE!r}); re-run the verifier to publish a current record"
        )
        return errors
    recorded_command = configuration.get("command")
    if isinstance(recorded_command, list):
        for index, token in enumerate(recorded_command[:-1]):
            if token == "--features" and "default" in str(recorded_command[index + 1]).split(","):
                errors.append(
                    f"{path} records a command that forwards the literal feature "
                    "`default` (Ligature 1.6.1 command builder); re-run the verifier "
                    "to publish a record built with the resolved default feature set"
                )
                return errors
    target = configuration.get("target") if isinstance(configuration.get("target"), dict) else {}
    lockfile = configuration.get("lockfile") if isinstance(configuration.get("lockfile"), dict) else {}
    expected_digest = _canonical_digest(
        _configuration_payload(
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
    )
    if configuration.get("config_digest") != expected_digest:
        errors.append("configuration digest does not match the record's own configuration")
    run_root = _run_root_for_record(workspace, record)
    cache = record.get("cache") if isinstance(record.get("cache"), dict) else {}
    lockfile_sha = lockfile.get("sha256")
    if isinstance(lockfile_sha, str):
        expected_key = _cache_key(lockfile_sha)
        if cache.get("key") != expected_key:
            errors.append("cache key does not match the recorded lockfile sha256")
    cache_path = cache.get("path")
    if not isinstance(cache_path, str) or not cache_path:
        errors.append("the record has no pinned cache path")
    else:
        cache_root = workspace / cache_path
        if not cache_root.is_dir():
            errors.append(f"pinned Cargo cache {cache_path} is missing")
        else:
            recorded_fetch_shape = cache.get("fetch_shape")
            if (
                recorded_fetch_shape != CACHE_FETCH_SHAPE
                or _cache_fetch_shape(cache_root) != CACHE_FETCH_SHAPE
            ):
                errors.append(
                    f"pinned Cargo cache {cache_path} predates the current "
                    f"all-target fetch shape (record fetch_shape "
                    f"{recorded_fetch_shape!r}, current {CACHE_FETCH_SHAPE}); "
                    "refresh it with --fetch-cache and publish a new run record"
                )
            entries = _cache_entries(cache_root)
            if _cache_listing_digest(entries) != cache.get("listing_sha256"):
                errors.append(f"pinned Cargo cache {cache_path} changed after the run")
    command = configuration.get("command")
    environment = configuration.get("environment")
    if not isinstance(command, list) or not all(isinstance(item, str) for item in command):
        errors.append("the record has no readable verifier command")
    elif not isinstance(environment, dict):
        errors.append("the record has no readable environment")
    else:
        derived_build_dir = run_root / "target"
        derived_config_file = run_root / "config" / "cargo-config.toml"
        if environment.get("CARGO_TARGET_DIR") != str(derived_build_dir):
            errors.append(
                "CARGO_TARGET_DIR is not the run root's target directory"
            )
        if configuration.get("config_file") != _display_path(
            workspace, derived_config_file
        ):
            errors.append(
                "config_file is not the run root's cargo-config.toml"
            )
        crate_dir = configuration.get("crate_dir")
        if isinstance(crate_dir, str) and crate_dir:
            derived_manifest = (workspace / crate_dir / "Cargo.toml").resolve()
            if configuration.get("cargo_manifest") != _display_path(
                workspace, derived_manifest
            ):
                errors.append(
                    "cargo_manifest is not the manifest of the recorded crate_dir"
                )
            derived_cwd = (workspace / crate_dir).resolve()
            if configuration.get("cwd") != _display_path(workspace, derived_cwd):
                errors.append(
                    "cwd is not the recorded crate_dir, so the run did not "
                    "start where Cargo applies that crate's configuration"
                )
        try:
            expected = _expected_command(
                workspace,
                str(record.get("verifier")),
                configuration,
                run_root,
            )
        except VerifierRunError as exc:
            errors.append(exc.message)
        else:
            # Compare list positions and values, not substrings: the rebuilt
            # command is exactly what _verifier_command emits, including the
            # recorded --extra-arg values. A dropped, reordered, re-valued or
            # appended flag fails, and position 0 must be the executable
            # recorded as configuration.cargo (the same argv the input hash
            # pins). A substituted runner must be recorded through
            # VerifierRun.with_command_executable, not hidden from --check.
            if command[0] != configuration.get("cargo"):
                errors.append(
                    "the recorded invocation's executable is not "
                    "configuration.cargo"
                )
            if command != expected:
                errors.append(
                    "the recorded invocation does not pin the "
                    f"{record.get('verifier')} command builder's flags exactly: "
                    "expected " + " ".join(expected)
                )
        if "--target-dir" in command:
            index = command.index("--target-dir")
            if index + 1 >= len(command):
                errors.append("the recorded invocation has no --target-dir value")
            elif environment.get("CARGO_TARGET_DIR") != command[index + 1]:
                errors.append(
                    "CARGO_TARGET_DIR does not match the recorded --target-dir"
                )
    if record.get("verifier") == "creusot":
        why3find = configuration.get("why3find")
        crate_dir = configuration.get("crate_dir")
        if not isinstance(why3find, dict):
            errors.append("the Creusot record has no why3find source/staged binding")
        elif not isinstance(crate_dir, str) or not crate_dir:
            errors.append("the Creusot record has no readable crate_dir")
        else:
            source, staged = _creusot_why3find_paths(workspace, crate_dir)
            source_rel = _display_path(workspace, source)
            if why3find.get("source") != source_rel:
                errors.append(
                    "the why3find binding is not the crate's verif/why3find.json"
                )
            if why3find.get("staged") != _display_path(workspace, staged):
                errors.append(
                    "the why3find binding is not the crate root's why3find.json"
                )
            pinned = (record.get("input_hashes") or {}).get(source_rel)
            if pinned is None:
                errors.append(
                    f"the record does not pin the why3find source {source_rel}"
                )
            elif why3find.get("sha256") != pinned:
                errors.append(
                    "the why3find source hash does not match its pinned input"
                )
    passthrough_hashes = record.get("environment_passthrough_hashes") or {}
    if isinstance(passthrough_hashes, dict):
        for name, expected in passthrough_hashes.items():
            if not isinstance(name, str) or not isinstance(expected, str):
                errors.append("the record has an invalid executable passthrough hash")
                continue
            value = os.environ.get(name)
            if value is None:
                errors.append(
                    f"{name} is not set; cannot verify its recorded executable hash"
                )
                continue
            path = _resolve_executable(workspace, value)
            if path is None:
                errors.append(f"{name} no longer resolves to an executable file")
            elif _sha256_file(path) != expected:
                errors.append(f"{name} executable hash changed after the run")
    recorded_verus_hash = record.get("verus_binary_sha256")
    if recorded_verus_hash is not None:
        if record.get("verifier") != "verus":
            errors.append("a Verus binary hash was recorded for a non-Verus run")
        elif not isinstance(recorded_verus_hash, str):
            errors.append("the record has an invalid Verus binary hash")
        else:
            descriptor = None
            descriptor_file = workspace / "project-descriptor.json"
            if descriptor_file.is_file():
                try:
                    descriptor = load_project_descriptor(descriptor_file)
                except ProjectDescriptorError:
                    descriptor = None
            current_verus_hash = verus_binary_sha256(workspace, descriptor)
            if current_verus_hash is None:
                errors.append(
                    "the record pins a Verus binary hash, but no Verus executable is "
                    "resolvable in this workspace"
                )
            elif current_verus_hash != recorded_verus_hash:
                errors.append(
                    "the Verus binary changed after the run "
                    f"(recorded {recorded_verus_hash}, found {current_verus_hash})"
                )
    for relative, expected in (record.get("input_hashes") or {}).items():
        input_path = workspace / relative
        if not input_path.is_file() or input_path.is_symlink():
            errors.append(f"input {relative} is missing or a symlink")
        elif _sha256_file(input_path) != expected:
            errors.append(f"input {relative} changed after the run")
    manifest_path = workspace / "ci" / "manifest" / f"{record.get('work_package')}.json"
    if not manifest_path.is_file():
        errors.append("the work-package manifest no longer exists")
    else:
        try:
            manifest = json.loads(manifest_path.read_text())
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            errors.append(f"the work-package manifest is not readable: {exc}")
        else:
            current = sorted(
                obligation
                for obligation in manifest.get("obligations") or []
                if isinstance(obligation, str)
            )
            if current != sorted(record.get("obligations") or []):
                errors.append(
                    "the work-package manifest's obligation set changed after the run"
                )
    for output in record.get("outputs") or []:
        relative = output.get("path") if isinstance(output, dict) else None
        expected = output.get("sha256") if isinstance(output, dict) else None
        if not isinstance(relative, str) or not isinstance(expected, str):
            errors.append("run record has an invalid output entry")
            continue
        output_path = run_root / relative
        if not output_path.is_file() or output_path.is_symlink():
            errors.append(f"output {relative} is missing or a symlink")
        elif _sha256_file(output_path) != expected:
            errors.append(f"output {relative} changed after the run")
    if record.get("verifier") == "verus" and record.get("status") == "completed":
        # chainlink #222: a Verus record is only consumable by
        # record-assurance --verus-json when the captured crate document is
        # listed and therefore hash-checked. The output entry was just
        # validated by the loop above; this only requires its presence.
        verus_outputs = [
            output
            for output in record.get("outputs") or []
            if isinstance(output, dict) and output.get("path") == "proof/verus.json"
        ]
        if not verus_outputs:
            errors.append(
                "the Verus record has no hashed proof/verus.json output; the "
                "machine-readable result is not bound to run.json, so "
                "record-assurance cannot use it -- re-run the verifier "
                "with the current command shape"
            )
        else:
            verus_path = run_root / "proof" / "verus.json"
            try:
                document = json.loads(verus_path.read_text())
            except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
                errors.append(
                    f"the Verus result proof/verus.json is not readable JSON: {exc}"
                )
            else:
                if not isinstance(document, dict):
                    errors.append(
                        "the Verus result proof/verus.json is not a JSON object"
                    )
    if record.get("status") == "completed" and not (run_root / "run.json").is_file():
        errors.append("the published run record is not present in its run root")
    return errors


def _cache_warm_command(run: VerifierRun, target_dir: Path) -> tuple[list[str], Path] | None:
    selector = _TARGET_SELECTORS.get(run.target_kind)
    if selector is None:
        return None
    target_args = [selector]
    if run.target_kind != "lib":
        target_args.append(run.target_name)
    if run.verifier == "creusot":
        command = [
            run.cargo,
            f"+{run.toolchain}",
            "creusot",
            "--dry-run-why3find",
            "--",
            "--package",
            run.package,
            *target_args,
            "--target",
            run.target,
            "--target-dir",
            str(target_dir),
            "--locked",
            *_cargo_feature_flags(run.features),
        ]
        return command, run.cwd
    if run.verifier == "kani":
        unsupported = [feature for feature in run.features if feature != "default"]
        if unsupported:
            return None
        # The warm step starts in the same crate directory as the run, so the
        # manifest is re-anchored and canonicalised to its absolute path.
        manifest_path = Path(run.cargo_manifest)
        if not manifest_path.is_absolute():
            manifest_path = run.workspace / manifest_path
        manifest_path = manifest_path.resolve()
        command = [
            run.cargo,
            f"+{run.toolchain}",
            "kani",
            "-Z",
            "unstable-options",
            "--only-codegen",
            "--manifest-path",
            str(manifest_path),
            "--package",
            run.package,
            *target_args,
            "--target-dir",
            str(target_dir),
        ]
        return command, run.cwd
    return None


def fetch_cargo_cache(
    run: VerifierRun,
    *,
    runner=subprocess.run,
    timeout: int = 3600,
) -> dict:
    """Explicitly fetch the selected package's dependencies into the shared cache.

    This is the only network-capable step. It fetches the whole locked graph
    (no ``--target`` filter), because a verifier's offline Cargo invocation --
    cargo-verus runs ``cargo metadata`` without ``--filter-platform`` -- resolves
    crates that are reachable only for other targets. It writes only under
    ``ci/cache/cargo-home/<lockfile-sha256>/`` and never into a run root.
    """
    cache_root = run.workspace / run.cache_path
    cache_root.mkdir(parents=True, exist_ok=True)
    # `run.cargo_manifest` is the canonical record path (workspace-relative or
    # absolute). Re-anchor it to the workspace and resolve it because the fetch
    # starts in `run.cwd`, not the workspace root.
    manifest_path = Path(run.cargo_manifest)
    if not manifest_path.is_absolute():
        manifest_path = run.workspace / manifest_path
    manifest_path = manifest_path.resolve()
    command = [
        run.cargo,
        f"+{run.toolchain}",
        "fetch",
        "--locked",
        "--manifest-path",
        str(manifest_path),
    ]
    environment = dict(os.environ)
    environment["CARGO_HOME"] = str(cache_root)
    environment["RUSTFLAGS"] = f"--cfg {run.verifier}"
    environment.pop("CARGO_NET_OFFLINE", None)
    try:
        completed = runner(
            command,
            # Same cwd as the run itself: Cargo reads `.cargo/config.toml`
            # from the working directory's ancestors, and a Creusot crate's
            # `[patch.crates-io]` lives in its own `.cargo/` directory.
            cwd=run.cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=environment,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise VerifierRunError(
            "cache-fetch-failed", f"cargo fetch could not be executed: {exc}"
        ) from exc
    if completed.returncode != 0:
        raise VerifierRunError(
            "cache-fetch-failed",
            "cargo fetch --locked failed: "
            + (completed.stderr.strip() or completed.stdout.strip() or f"exit {completed.returncode}"),
        )
    # `cargo fetch` does not enable optional, verifier-only dependencies
    # (Creusot's uuid is one). A compile-only warm step downloads exactly what
    # the selected verifier will compile, still into the shared cache, with a
    # disposable target directory outside it.
    with tempfile.TemporaryDirectory(prefix="ligature-cache-warm-") as warm_target:
        warm = _cache_warm_command(run, Path(warm_target))
        if warm is not None:
            warm_command, warm_cwd = warm
            warm_env = dict(os.environ)
            warm_env["CARGO_HOME"] = str(cache_root)
            warm_env.pop("CARGO_NET_OFFLINE", None)
            if run.verifier == "creusot":
                warm_env["OUTPUT_DIR"] = str(Path(warm_target) / "proof")
            try:
                warmed = runner(
                    warm_command,
                    cwd=warm_cwd,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    env=warm_env,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise VerifierRunError(
                    "cache-fetch-failed", f"cache warm step could not run: {exc}"
                ) from exc
            if warmed.returncode != 0:
                raise VerifierRunError(
                    "cache-fetch-failed",
                    "cache warm step failed: "
                    + (warmed.stderr.strip() or warmed.stdout.strip() or f"exit {warmed.returncode}"),
                )
    _write_cache_metadata(cache_root)
    entries = _cache_entries(cache_root)
    return {
        "key": run.cache_key,
        "path": run.cache_path,
        "listing_sha256": _cache_listing_digest(entries),
        "file_count": len(entries),
        "fetch_shape": CACHE_FETCH_SHAPE,
        "stdout_tail": _as_text(completed.stdout)[-4000:],
        "stderr_tail": _as_text(completed.stderr)[-4000:],
    }


def _report_refusal(exc: VerifierRunError, *, as_json: bool) -> int:
    """Print one refusal with the shared structured next action."""
    if as_json:
        document = {
            "error": {
                "code": exc.code,
                "message": exc.message,
                "required_inputs": list(exc.required_inputs),
            }
        }
        if exc.next_action is not None:
            document["next_action"] = exc.next_action
        print(json.dumps(document, indent=2, sort_keys=True))
    else:
        print(f"error: {exc}", file=sys.stderr)
        if exc.next_action is not None:
            sys.stderr.write(next_action.render_next_action_text(exc.next_action))
    return 2


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--workspace", type=Path, default=Path("."))
    parser.add_argument("--descriptor", type=Path, default=None)
    parser.add_argument(
        "--work-package",
        default=None,
        help="work-package manifest id; required unless --check is used",
    )
    parser.add_argument("--verifier", choices=VERIFIERS, default=None)
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--output-root", type=Path, default=None)
    parser.add_argument("--cargo", default="cargo")
    parser.add_argument("--extra-arg", action="append", default=[])
    parser.add_argument("--timeout", type=int, default=3600)
    parser.add_argument("--fetch-cache", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--check", type=Path, default=None)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    workspace = args.workspace.resolve()
    if args.check is not None:
        check_path = args.check if args.check.is_absolute() else workspace / args.check
        errors = validate_verifier_run(workspace, check_path)
        action = check_next_action(workspace, check_path)
        if args.json:
            payload = {"valid": not errors, "errors": errors}
            if action is not None:
                payload["next_action"] = action
            print(json.dumps(payload, indent=2, sort_keys=True))
        elif errors:
            print(f"FAIL: {len(errors)} finding(s)")
            for error in errors:
                print(f"  - {error}")
            if action is not None:
                sys.stderr.write(next_action.render_next_action_text(action))
        else:
            print(f"OK: {args.check} is fresh and internally consistent")
        return 1 if errors else 0
    if not args.work_package:
        print("error: --work-package is required unless --check is used", file=sys.stderr)
        return 2
    descriptor = None
    if args.descriptor is not None:
        descriptor_path = (
            args.descriptor if args.descriptor.is_absolute() else workspace / args.descriptor
        )
        descriptor = load_project_descriptor(descriptor_path)
    as_json = bool(args.json or args.dry_run)
    try:
        run = resolve_verifier_run(
            workspace,
            args.work_package,
            args.verifier,
            run_id=args.run_id,
            output_root=args.output_root,
            descriptor=descriptor,
            cargo=args.cargo,
            extra_args=tuple(args.extra_arg),
        )
    except VerifierRunError as exc:
        return _report_refusal(exc, as_json=as_json)
    if args.fetch_cache:
        try:
            cache = fetch_cargo_cache(run, timeout=args.timeout)
        except VerifierRunError as exc:
            return _report_refusal(exc, as_json=args.json)
        print(json.dumps(cache, indent=2, sort_keys=True))
        return 0
    if args.dry_run:
        warnings = []
        if run.verifier == "creusot":
            try:
                _require_creusot_why3find(run.workspace, run.crate_dir)
            except VerifierRunError as exc:
                # Resolution is still useful (and --fetch-cache may run), so a
                # missing/stale staged copy is reported as a pending
                # requirement here and refused only when executing.
                warnings.append({"code": exc.code, "message": exc.message})
        if run.verifier == "verus" and run.verus_opt_in is False:
            # The post-run warning is authoritative; this is an early
            # pending requirement, not a refusal, so an unusual opt-in the
            # metadata table does not show is still allowed to run (#243).
            warnings.append(
                {
                    "code": "no-verification-opt-in",
                    "message": _VERUS_OPT_IN_PENDING.format(
                        package=run.package, crate_dir=run.crate_dir
                    ),
                }
            )
        if run.verifier_version_problem is not None:
            # chainlink #245: the real run refuses this before invoking the
            # verifier; --dry-run names it as a pending requirement.
            warnings.append(
                {
                    "code": str(run.verifier_version_problem["code"]),
                    "message": str(run.verifier_version_problem["message"]),
                }
            )
        # The same condition the real run refuses on (cache-missing or
        # cache-stale), reported as a pending requirement (#233).
        problem = _cache_pending_problem(run, run.workspace / run.cache_path)
        if problem is not None:
            warnings.append({"code": problem[0], "message": problem[1]})
        payload = {
            "work_package": run.work_package,
            "verifier": run.verifier,
            "run_id": run.run_id,
            "run_root": _display_path(workspace, run.run_root),
            "command": list(run.command),
            "cwd": _display_path(run.workspace, run.cwd),
            "environment": run.environment,
            **(
                {"verus_binary_sha256": run.verus_binary_sha256}
                if run.verus_binary_sha256 is not None
                else {}
            ),
            **(
                {"verifier_version": run.verifier_version}
                if run.verifier_version is not None
                else {}
            ),
            "configuration": {
                "package": run.package,
                "crate_dir": run.crate_dir,
                "target": run.target,
                "features": list(run.features),
                "toolchain": run.toolchain,
                "lockfile": run.lockfile,
                "lockfile_sha256": run.lockfile_sha256,
                "config_digest": run.config_digest,
                "matrix_entry": run.matrix_entry,
                "why3find": run.why3find,
            },
            "warnings": warnings,
            "input_hashes": run.input_hashes,
        }
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0
    try:
        record = execute_verifier_run(run, timeout=args.timeout)
    except VerifierRunError as exc:
        return _report_refusal(exc, as_json=args.json)
    if args.json:
        print(json.dumps({
            "status": record["status"],
            "run_id": record["run_id"],
            "record": _display_path(workspace, run.record_path),
            "reason": record.get("reason"),
        }, indent=2, sort_keys=True))
    else:
        print(
            f"{record['status'].upper()}: {record['run_id']} "
            f"({record['work_package']}, {record['verifier']}) -> "
            f"{_display_path(workspace, run.record_path)}"
        )
        if record.get("reason"):
            print(f"  reason: {record['reason']}")
    return 0 if record["status"] == "completed" else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
