#!/usr/bin/env python3
"""Reviewed cluster scope and Rust caller attribution (plan.md §8.6 steps 1-2).

Chainlink #218. A closure profile may carry a promoted `scope` declaration:
the cluster's entry points, shared supporting code and validated boundaries
under one pinned build configuration. This module is the deterministic half
that turns that declaration into a source- and configuration-bound result.

The contract, in one place
--------------------------

* **Identity is Cargo + Rust, never a basename.** ``cargo metadata`` supplies
  the Cargo package, declared target list and effective feature closure,
  including explicit ``[lib]``/``[[bin]]``/``[[test]]``/``[[example]]``/
  ``[[bench]]`` source paths. An explicit target path is the crate root, not a
  module named after the file. Every item is a qualified Rust path resolved
  against the pinned sources, so a free function, an inherent method and a
  same-named method on another type are three different items. A selector that
  cannot be resolved exactly is a refusal, not a quiet narrowing of the cluster.
* **Reachability is walked, not guessed.** Starting from the declared roots,
  every direct call into an indexed body is followed, including an unowned
  helper. Root and supporting selectors are resolved before any walk starts.
* **Exclusion needs positive, reproduced evidence.** The syntactic walk can
  establish what it observed; it cannot establish absence. A caller is
  ``outside`` only when either (a) a reviewed compiler-analysis declaration
  pins the producer and executing it reproduces a fresh semantic payload whose
  source/config digest matches this run, whose supported-form claim is sound
  and whose unresolved count is zero, or (b) a reviewed boundary's check is
  executed against this source and emits a receipt bound to the current
  boundary, caller/callee, source digest and build, and that boundary actually
  discharges the caller package's manifest requirement with current
  provider-assurance or sanctioned bridge evidence. A passing runner receipt
  is evidence that the check ran, never a substitute for the required
  assurance, and an unrelated or missing guarantee is never reported as
  discharged. A JSON file that merely
  names a tool or a boundary whose command text and file hash match but were
  never executed never establishes exclusion. A sibling package, an unmatched
  caller, a missing observation, an indirect target, a macro expansion or a
  cfg gap also stay ``indeterminate``. The declaration and every boundary
  contract it names must first prove sanctioned approval -- a matching approval
  audit entry plus a ``ratified`` human ruling over the exact current bytes --
  or nothing they name is executed and no exclusion is established; an edit
  after approval makes the old ruling stale rather than reusable.
* **Freshness is a recomputation, not a hash echo.** The result pins the
  promoted declaration digest, every scanned Rust file's bytes, the Cargo
  manifest, lockfile, toolchain and configuration, the Cargo-selected targets
  and effective feature closure, the target, features, cfg and toolchain, plus
  the compiler/boundary evidence identities it used. Reopening a stored result
  re-walks the cluster from those exact inputs and refuses any classification,
  site, count or binding that differs: input hashes authenticate inputs, never
  the derived output.

The result is an observation, never a normative artifact: it carries no
``review`` block and is not routed through draft/approve.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

sys.path.insert(0, str(Path(__file__).resolve().parent))

import resources
from extract_c_static import (
    ITEM_KEYWORDS,
    NON_CALL_IDENTS,
    Token,
    _expression_text,
    _find_body,
    _in_ranges,
    _local_bindings,
    _matching_brace,
    _walk_back_turbofish,
    attribute_ranges,
    strip_noncode,
    tokenize,
)
from schema_utils import make_validator
from validate_closure import load_cluster_artifacts

EXTRACTOR_NAME = "syntactic-scope-walk"
EXTRACTOR_VERSION = "0.1.0"
EXTRACTOR_BACKING = "syntactic"
COMPLETENESS_CLAIM = "discovered-lower-bound"
RESULT_SCHEMA_VERSION = "1.0"
RESULT_DIR = Path("ci/results/scope")

REACHABLE = "reachable"
OUTSIDE = "outside"
INDETERMINATE = "indeterminate"
CLASSIFICATIONS = (REACHABLE, OUTSIDE, INDETERMINATE)

_FUNCTION_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*(?:::[a-zA-Z_][a-zA-Z0-9_]*)+$")
_CRATE_IDENT = re.compile(r"^[a-z_][a-z0-9_]*$")
_WP_RE = re.compile(r"^WP-[A-Z][A-Z0-9-]*$")


class ScopeError(Exception):
    """A scope declaration/result cannot be established safely."""


# ---------------------------------------------------------------------------
# Small shared helpers
# ---------------------------------------------------------------------------


def canonical_path(path: str | Path) -> PurePosixPath:
    return PurePosixPath(str(path).replace("\\", "/"))


def sha256_file(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def canonical_json_digest(data: object) -> str:
    encoded = json.dumps(
        data, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _display_path(workspace: Path, path: Path) -> str:
    """A stable workspace-relative identity for an evidence file.

    A stored result must not change merely because the same checkout was
    reached through a different absolute prefix, and ``--check`` has to be
    able to reopen the file. Absolute paths escape the workspace only when the
    declaration itself points outside it, which is recorded honestly."""
    resolved = path.resolve()
    try:
        return resolved.relative_to(workspace.resolve()).as_posix()
    except ValueError:
        return resolved.as_posix()


def _evidence_path(workspace: Path, recorded: object) -> Path:
    path = Path(str(recorded or ""))
    return path if path.is_absolute() else workspace / path


def _command_argv(command: object, label: str) -> list[str]:
    """Split a reviewed command into argv without a shell.

    A string is split with :mod:`shlex` (so quoting works but shell
    metacharacters do not); a list is taken literally. The check is executed,
    never handed to a shell, so the command text can only name a program and
    its arguments."""
    if isinstance(command, str):
        argv = shlex.split(command)
    elif isinstance(command, list) and all(isinstance(part, str) for part in command):
        argv = list(command)
    else:
        raise ScopeError(f"{label} has no reproducible command (expected a string or argv list)")
    if not argv:
        raise ScopeError(f"{label} has an empty reproducible command")
    return argv


def _run_command(
    argv: list[str],
    workspace: Path,
    runner,
    *,
    timeout: int,
    label: str,
    env: dict[str, str] | None = None,
) -> tuple[subprocess.CompletedProcess | None, str]:
    """Run one reviewed command and return (completed, error).

    Failure is data, not an exception: callers must decide whether an
    unproduced check withholds exclusion or refuses the declaration. Nothing
    here writes to the workspace; only stdout/stderr are captured. The
    current run's source/build binding is exported in the environment so a
    reviewed check can bind its receipt to the exact inputs without
    guessing."""
    child_env = None
    if env is not None:
        child_env = dict(os.environ)
        child_env.update(env)
    try:
        completed = runner(
            argv,
            cwd=workspace,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=child_env,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, f"{label} could not be executed: {exc}"
    return completed, ""


def _scope_env(source_digest: str, build: dict, **extra: str) -> dict[str, str]:
    env = {
        "LIGATURE_SCOPE_SOURCE_DIGEST": source_digest,
        "LIGATURE_SCOPE_BUILD": json.dumps(
            _build_payload(build), sort_keys=True, separators=(",", ":")
        ),
    }
    env.update(extra)
    return env


def _build_payload(build: dict) -> dict:
    return {
        "target": build["target"],
        "features": sorted(build["features"]),
        "cfg": sorted(build["cfg"]),
        "toolchain": build["toolchain"],
    }


def _declared_compiler_analysis(scope: dict) -> dict | None:
    """The reviewed compiler-analysis declaration, or None when absent.

    An evidence file on its own is not a trust anchor: its tool name,
    soundness claim and coverage are all self-declared. A declaration in the
    promoted scope block is what lets the pipeline execute a pinned
    producer and require it to reproduce that payload exactly."""
    declaration = scope.get("compiler_analysis")
    if declaration is None:
        return None
    if not isinstance(declaration, dict):
        raise ScopeError("scope.compiler_analysis must be an object")
    tool = declaration.get("tool")
    if (
        not isinstance(tool, dict)
        or not isinstance(tool.get("name"), str)
        or not isinstance(tool.get("version"), str)
        or not isinstance(tool.get("sha256"), str)
    ):
        raise ScopeError(
            "scope.compiler_analysis has no pinned tool {name, version, sha256} identity"
        )
    _command_argv(declaration.get("command"), "scope.compiler_analysis")
    for form_field in ("supported_call_forms", "unsupported_call_forms"):
        value = declaration.get(form_field)
        if not isinstance(value, list) or any(not isinstance(entry, str) for entry in value):
            raise ScopeError(f"scope.compiler_analysis.{form_field} must be an array of strings")
    timeout = declaration.get("timeout_seconds", 600)
    if not isinstance(timeout, int) or not (1 <= timeout <= 3600):
        raise ScopeError("scope.compiler_analysis.timeout_seconds must be an integer in 1..3600")
    runner = declaration.get("runner")
    if runner is not None and (
        not isinstance(runner, dict)
        or not isinstance(runner.get("path"), str)
        or not isinstance(runner.get("sha256"), str)
    ):
        raise ScopeError(
            "scope.compiler_analysis.runner must be a {path, sha256} pin when present"
        )
    return declaration


def _resolve_command_executable(argv: list[str], workspace: Path) -> Path | None:
    head = argv[0]
    candidate = Path(head)
    if candidate.is_absolute() or "/" in head or "\\" in head:
        path = candidate if candidate.is_absolute() else workspace / candidate
        try:
            return path.resolve() if path.exists() else None
        except OSError:
            return None
    found = shutil.which(head)
    return Path(found).resolve() if found else None


def _runner_reference_error(
    argv: list[str], runner_path: Path, workspace: Path, label: str
) -> str | None:
    """Require the executed command to actually run the pinned runner.

    Pinning bytes is meaningless if the command runs some other program. The
    pinned file may be ``argv[0]`` directly, or the script an interpreter is
    handed as ``argv[1]`` (``python3 checks/boundary_check.py``), so a reviewed
    check script stays the thing whose hash matters. A bare executable name is
    resolved on PATH and hashed through the same pin."""
    resolved = runner_path.resolve()
    executable = _resolve_command_executable(argv, workspace)
    if executable is not None and executable == resolved:
        return None
    if len(argv) >= 2:
        script = Path(argv[1])
        script = script if script.is_absolute() else workspace / script
        try:
            if script.exists() and script.resolve() == resolved:
                return None
        except OSError:
            pass
    return (
        f"{label} command {argv!r} does not execute the pinned runner {resolved}; "
        "a command that bypasses the reviewed producer cannot establish evidence"
    )


def _verify_runner_pin(
    declaration: dict, argv: list[str], workspace: Path, label: str
) -> str | None:
    """Verify the pinned executable/script identity and that it is executed."""
    runner = declaration.get("runner")
    if runner is None:
        return f"{label} has no pinned runner {{path, sha256}}; command text alone is not evidence"
    path = _evidence_path(workspace, runner.get("path"))
    if not path.is_file():
        return f"{label} pinned runner {path} does not exist"
    actual = sha256_file(path)
    if actual != runner.get("sha256"):
        return (
            f"{label} pinned runner {path} has hash {actual}, not the declared "
            f"{runner.get('sha256')!r}"
        )
    return _runner_reference_error(argv, path, workspace, label)


def declaration_digest(profile: dict) -> str:
    """Digest the reviewed fields a scope result depends on.

    The whole profile is deliberately not hashed: ``review`` changes when a
    human re-signs an unchanged declaration, and that must not stale a result.
    Every field that changes what is in scope *does* participate, so adding a
    work package or moving a root does."""
    conditions = profile.get("conditions") if isinstance(profile.get("conditions"), dict) else {}
    payload = {
        "cluster": profile.get("cluster"),
        "work_packages": sorted(profile.get("work_packages") or []),
        "closure_kind": profile.get("closure_kind"),
        "owning_verifier": conditions.get("owning_verifier"),
        "scope": profile.get("scope"),
    }
    return canonical_json_digest(payload)


def _result_dir_for(workspace: Path) -> Path:
    return workspace / RESULT_DIR


def result_path_for(workspace: Path, cluster: str) -> Path:
    return _result_dir_for(workspace) / f"{cluster}.json"


# ---------------------------------------------------------------------------
# Manifest / descriptor loading
# ---------------------------------------------------------------------------


def _load_manifests(workspace: Path) -> dict[str, dict]:
    directory = workspace / "ci" / "manifest"
    if not directory.is_dir():
        return {}
    schema = json.loads(
        resources.resource_path("docs", "work-package-manifest-schema.json").read_text()
    )
    validator = make_validator(schema)
    manifests: dict[str, dict] = {}
    for path in sorted(directory.glob("WP-*.json")):
        try:
            data = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        if data.get("schema") != "work-package-manifest/1.0":
            continue
        if list(validator.iter_errors(data)):
            continue
        work_package = data.get("work_package")
        if work_package != path.stem:
            continue
        manifests[work_package] = data
    return manifests


def _crate_dirs_for_cluster(
    profile: dict,
    manifests: dict[str, dict],
    descriptor: dict,
    extra_selectors: list[str] | None = None,
    *,
    workspace: Path | None = None,
    build: dict | None = None,
) -> list[str]:
    """Map each manifest/selector crate identifier to its Cargo crate_dir.

    Cargo, not a directory basename, owns target names: an explicit
    ``[lib] name`` or a ``[[bin]] name`` is the Rust crate identifier and may
    differ from both the package and its directory. The basename mapping is
    kept as the cheap initial index (and as a fallback when a descriptor crate
    cannot be read), then every descriptor crate's declared Cargo targets are
    added so a root can name a bin/test/example target by its real crate name.
    """
    declared: dict[str, set[str]] = {}
    for crate in descriptor.get("crates") or []:
        if not isinstance(crate, dict):
            continue
        directory = canonical_path(crate.get("crate_dir", "")).as_posix()
        if directory and directory != ".":
            identifier = directory.rsplit("/", 1)[-1].replace("-", "_")
            declared.setdefault(identifier, set()).add(directory)
    if workspace is not None and build is not None:
        workspace = workspace.resolve()
        # Target discovery does not depend on feature selection, and asking a
        # sibling crate for the cluster's feature names can make an otherwise
        # readable manifest fail. This map is only about names; the effective
        # feature set is resolved later for the cluster's own crates.
        cache: dict[str, CargoMetadata | str] = {}
        for crate in descriptor.get("crates") or []:
            if not isinstance(crate, dict):
                continue
            directory = canonical_path(crate.get("crate_dir", "")).as_posix()
            if not directory or directory == ".":
                continue
            if not (workspace / directory / "Cargo.toml").is_file():
                continue
            if directory not in cache:
                try:
                    cache[directory] = _load_cargo_metadata(
                        workspace, directory, [], build["target"]
                    )
                except ScopeError as exc:
                    cache[directory] = str(exc)
            metadata = cache[directory]
            if isinstance(metadata, str):
                # The basename index still lets a conventional descriptor work;
                # an identifier that only the unreadable crate declares remains
                # unresolved and is refused below.
                continue
            for target in metadata.targets:
                declared.setdefault(target.crate, set()).add(directory)
    result: list[str] = []
    for work_package in profile.get("work_packages") or []:
        manifest = manifests.get(work_package)
        if manifest is None:
            raise ScopeError(
                f"cluster {profile.get('cluster')!r} names work package {work_package!r}, "
                "but no schema-valid manifest for it exists in ci/manifest"
            )
        for function in manifest.get("functions") or []:
            if not isinstance(function, str) or "::" not in function:
                continue
            identifier = function.split("::", 1)[0]
            directories = sorted(declared.get(identifier) or [])
            if not directories:
                raise ScopeError(
                    f"work package {work_package} names crate identifier {identifier!r}, "
                    "which no descriptor crates[].crate_dir normalizes to"
                )
            if len(directories) > 1:
                raise ScopeError(
                    f"crate identifier {identifier!r} is ambiguous: descriptor directories "
                    f"{', '.join(directories)} all normalize to it, so a manifest function path "
                    "cannot identify one Cargo package"
                )
            if directories[0] not in result:
                result.append(directories[0])
    for selector in extra_selectors or []:
        if not isinstance(selector, str) or "::" not in selector:
            continue
        identifier = selector.split("::", 1)[0]
        directories = sorted(declared.get(identifier) or [])
        if len(directories) > 1:
            raise ScopeError(
                f"supporting selector {selector!r} names crate identifier {identifier!r}, which "
                f"is ambiguous across descriptor crates {', '.join(directories)}"
            )
        if directories and directories[0] not in result:
            result.append(directories[0])
    if not result:
        raise ScopeError(
            f"cluster {profile.get('cluster')!r} declares no work package function that ties it "
            "to a Cargo package"
        )
    return sorted(result)


def _manifest_build(profile: dict, manifests: dict[str, dict]) -> dict:
    values: list[tuple[str, dict]] = []
    for work_package in profile.get("work_packages") or []:
        manifest = manifests.get(work_package)
        if manifest is None:
            raise ScopeError(
                f"cluster {profile.get('cluster')!r} names work package {work_package!r}, "
                "but no schema-valid manifest for it exists in ci/manifest"
            )
        provenance = manifest.get("provenance")
        if not isinstance(provenance, dict):
            raise ScopeError(f"work package {work_package} has no provenance block")
        values.append((work_package, provenance))
    if not values:
        raise ScopeError(f"cluster {profile.get('cluster')!r} names no work package")

    def _one(field: str, work_package: str, provenance: dict):
        value = provenance.get(field)
        if value is None or value == "":
            raise ScopeError(
                f"work package {work_package} provenance.{field} is absent; a scope result "
                "cannot be bound to an unpinned build configuration"
            )
        return value

    first_wp, first = values[0]
    target = _one("target", first_wp, first)
    toolchain = _one("toolchain", first_wp, first)
    features = sorted(_one("features", first_wp, first))
    for work_package, provenance in values[1:]:
        if provenance.get("target") != target:
            raise ScopeError(
                "cluster work packages disagree about provenance.target: "
                f"{first_wp}={target!r}, {work_package}={provenance.get('target')!r}"
            )
        if provenance.get("toolchain") != toolchain:
            raise ScopeError(
                "cluster work packages disagree about provenance.toolchain: "
                f"{first_wp}={toolchain!r}, {work_package}={provenance.get('toolchain')!r}"
            )
        if sorted(provenance.get("features") or []) != features:
            raise ScopeError(
                "cluster work packages disagree about provenance.features: "
                f"{first_wp}={features!r}, {work_package}={sorted(provenance.get('features') or [])!r}"
            )
    return {"target": target, "features": features, "cfg": [], "toolchain": toolchain}


def _resolve_build(profile: dict, manifests: dict[str, dict]) -> dict:
    derived = _manifest_build(profile, manifests)
    declared = ((profile.get("scope") or {}).get("build")) if isinstance(profile.get("scope"), dict) else None
    if declared is None:
        return derived
    if not isinstance(declared, dict):
        raise ScopeError("scope.build must be an object")
    normalized = {
        "target": declared.get("target"),
        "features": sorted(declared.get("features") or []),
        "cfg": sorted(declared.get("cfg") or []),
        "toolchain": declared.get("toolchain"),
    }
    if normalized["target"] != derived["target"]:
        raise ScopeError(
            "scope.build.target disagrees with the cluster manifests' pinned target: "
            f"{normalized['target']!r} != {derived['target']!r}"
        )
    if normalized["toolchain"] != derived["toolchain"]:
        raise ScopeError(
            "scope.build.toolchain disagrees with the cluster manifests' pinned toolchain: "
            f"{normalized['toolchain']!r} != {derived['toolchain']!r}"
        )
    if normalized["features"] != derived["features"]:
        raise ScopeError(
            "scope.build.features disagrees with the cluster manifests' pinned features: "
            f"{normalized['features']!r} != {derived['features']!r}"
        )
    return normalized


# ---------------------------------------------------------------------------
# Cargo package/target identity
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CargoPackage:
    crate_dir: str
    package: str
    crate: str
    target_kind: str
    target_name: str

    @property
    def label(self) -> str:
        return f"{self.package}:{self.target_kind}:{self.target_name}"


@dataclass(frozen=True)
class CargoTarget:
    """One target Cargo itself declares for a package."""

    kind: str
    name: str
    src_path: Path

    @property
    def crate(self) -> str:
        return self.name.replace("-", "_")


@dataclass(frozen=True)
class CargoMetadata:
    crate_dir: str
    package: str
    targets: tuple[CargoTarget, ...]
    features: tuple[str, ...]
    build_scripts: tuple[Path, ...] = ()
    workspace_root: Path | None = None


_TARGET_KINDS = ("lib", "bin", "test", "example", "bench")
_TARGET_KIND_PRIORITY = {kind: index for index, kind in enumerate(_TARGET_KINDS)}
# Kinds Cargo reports that are not Rust item targets. A custom-build target is
# the build script: its bytes are a build input, never cluster code.
_NON_ITEM_TARGET_KINDS = {"custom-build"}
# Only cfg values fixed by the target triple are taken from rustc. Profile- or
# flag-dependent values (debug_assertions, panic, target_feature) and build
# script cfgs remain unknown when the pinned declaration does not set them.
_TARGET_CFG_KEYS = {
    "target_abi",
    "target_arch",
    "target_endian",
    "target_env",
    "target_family",
    "target_has_atomic",
    "target_has_atomic_primitive_alignment",
    "target_os",
    "target_pointer_width",
    "target_vendor",
}
_TARGET_BOOL_CFG = {"unix", "windows"}


def _selected_feature_closure(
    definitions: dict, selected: list[str]
) -> list[str]:
    """Cargo's feature closure for one package from its declared feature map.

    Used only when ``cargo metadata`` ran with ``--no-deps`` (there is no
    lockfile to pin and we must not create one). Cargo has already validated
    the selected names; this expands ``default`` and feature-to-feature edges
    exactly as the resolver would for this package's own ``cfg(feature)``
    predicates. Dependency activators (``dep:`` and ``pkg/feat``) do not name
    features of this package and are deliberately not added.
    """
    enabled: set[str] = set()
    stack = [feature for feature in selected if isinstance(feature, str)]
    while stack:
        feature = stack.pop()
        if feature in enabled or feature not in definitions:
            continue
        enabled.add(feature)
        for dependency in definitions.get(feature) or []:
            if not isinstance(dependency, str):
                continue
            if dependency.startswith("dep:") or "/" in dependency:
                continue
            dependency = dependency.removesuffix("?")
            if dependency in definitions and dependency not in enabled:
                stack.append(dependency)
    return sorted(enabled)


def _cargo_lock_path(manifest: Path, workspace: Path) -> Path | None:
    """The lockfile Cargo would use, without asking Cargo to write one."""
    current = manifest.parent
    workspace = workspace.resolve()
    while True:
        candidate = current / "Cargo.lock"
        if candidate.is_file():
            return candidate
        if current == workspace or current.parent == current:
            return None
        current = current.parent


def _load_cargo_metadata(
    workspace: Path, crate_dir: str, selected_features: list[str], target: str
) -> CargoMetadata:
    """Resolve a package's declared targets and effective features with Cargo.

    ``cargo metadata`` is the authority for the package/target identity and the
    feature graph. When a lockfile exists the run is ``--locked`` so reading
    identity can never rewrite it; without a lockfile it is ``--no-deps`` and
    the package's own feature closure is expanded from Cargo's declared graph,
    so no ``Cargo.lock`` is created as a side effect of a scope read.
    """
    workspace = workspace.resolve()
    manifest = (workspace / crate_dir / "Cargo.toml").resolve()
    if not manifest.is_file():
        raise ScopeError(
            f"declared crate {crate_dir!r} has no Cargo.toml at {manifest}; canonical Cargo "
            "package/target identity cannot be established"
        )
    lock = _cargo_lock_path(manifest, workspace)
    argv = [
        "cargo",
        "metadata",
        "--format-version",
        "1",
        "--offline",
        "--manifest-path",
        str(manifest),
        "--filter-platform",
        target,
    ]
    if lock is not None:
        argv.append("--locked")
    else:
        argv.append("--no-deps")
    features = sorted({feature for feature in selected_features if isinstance(feature, str)})
    if "default" not in features:
        argv.append("--no-default-features")
    explicit_features = [feature for feature in features if feature != "default"]
    if explicit_features:
        argv += ["--features", ",".join(explicit_features)]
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
        raise ScopeError(
            f"cannot establish canonical Cargo identity for {crate_dir!r}: "
            f"cargo metadata could not run: {exc}"
        ) from exc
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()
        raise ScopeError(
            f"cannot establish canonical Cargo identity for {crate_dir!r}: "
            f"cargo metadata failed: {detail[:800]}"
        )
    try:
        data = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise ScopeError(
            f"cannot establish canonical Cargo identity for {crate_dir!r}: "
            f"cargo metadata returned invalid JSON: {exc}"
        ) from exc
    packages = data.get("packages") if isinstance(data, dict) else None
    if not isinstance(packages, list):
        raise ScopeError(f"cargo metadata for {crate_dir!r} returned no package list")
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
        raise ScopeError(
            f"cargo metadata for {crate_dir!r} did not report {manifest} as a package; "
            "canonical Cargo package identity is unresolved"
        )
    name = package.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ScopeError(f"cargo metadata for {crate_dir!r} reports no package name")

    resolve = data.get("resolve")
    node_features: list[str] | None = None
    if isinstance(resolve, dict):
        for node in resolve.get("nodes") or []:
            if isinstance(node, dict) and node.get("id") == package.get("id"):
                values = node.get("features")
                if isinstance(values, list) and all(isinstance(value, str) for value in values):
                    node_features = sorted(set(values))
                break
    if node_features is None:
        definitions = package.get("features")
        if not isinstance(definitions, dict):
            raise ScopeError(
                f"cargo metadata for {crate_dir!r} reports no feature graph; the effective "
                "feature set cannot be established"
            )
        node_features = _selected_feature_closure(definitions, features)

    targets: list[CargoTarget] = []
    build_scripts: list[Path] = []
    for entry in package.get("targets") or []:
        if not isinstance(entry, dict):
            continue
        kinds = entry.get("kind") or []
        target_name = entry.get("name")
        src_path = entry.get("src_path")
        if not isinstance(src_path, str) or not src_path.strip():
            raise ScopeError(
                f"cargo metadata for {crate_dir!r} reports a target without a source path"
            )
        resolved = Path(src_path).resolve()
        if any(kind in _NON_ITEM_TARGET_KINDS for kind in kinds):
            if resolved.is_file():
                build_scripts.append(resolved)
            continue
        kind = next((candidate for candidate in _TARGET_KINDS if candidate in kinds), None)
        if kind is None:
            continue
        if not isinstance(target_name, str) or not target_name.strip():
            raise ScopeError(f"cargo metadata for {crate_dir!r} reports a target without a name")
        if not resolved.is_file():
            raise ScopeError(
                f"cargo metadata for {crate_dir!r} reports target {target_name!r} source "
                f"{resolved}, which does not exist"
            )
        targets.append(CargoTarget(kind, target_name, resolved))
    if not targets:
        raise ScopeError(
            f"cargo metadata for {crate_dir!r} declares no lib/bin/test/example/bench target; "
            "canonical Rust item identity is unresolved"
        )
    targets.sort(key=lambda item: (_TARGET_KIND_PRIORITY[item.kind], item.name, str(item.src_path)))
    workspace_root = data.get("workspace_root")
    return CargoMetadata(
        crate_dir=crate_dir,
        package=name,
        targets=tuple(targets),
        features=tuple(node_features),
        build_scripts=tuple(sorted(set(build_scripts))),
        workspace_root=(
            Path(workspace_root).resolve()
            if isinstance(workspace_root, str) and workspace_root
            else None
        ),
    )


def _load_cargo_metadata_for_crates(
    workspace: Path, crate_dirs: list[str], selected_features: list[str], target: str
) -> dict[str, CargoMetadata]:
    return {
        crate_dir: _load_cargo_metadata(workspace, crate_dir, selected_features, target)
        for crate_dir in crate_dirs
    }


def _module_from_relative(relative: Path) -> tuple[str, ...]:
    parts = list(relative.parts)
    if not parts:
        return ()
    leaf = parts[-1]
    if leaf in ("lib.rs", "main.rs", "mod.rs"):
        parts = parts[:-1]
    else:
        parts[-1] = leaf.removesuffix(".rs")
    return tuple(part for part in parts if part not in ("", "."))


_STANDARD_SOURCE_DIRS = {"src", "tests", "examples", "benches"}


def _associate_targets(
    path: Path, targets: tuple[CargoTarget, ...], crate_root: Path
) -> list[tuple[CargoTarget, tuple[str, ...]]]:
    """Declare every Cargo target and Rust module that can own one source file.

    An exact target source path wins. Otherwise only the most specific target
    root directory that contains the file is used. Two targets can share that
    root (a lib and a bin both rooted at ``src``): the file may belong to
    either, so it is indexed under both declared identities instead of one
    invented choice. A file under ``src/`` is not silently adopted by a target
    rooted at the crate directory (an explicit ``[lib] path``), and a stray
    ``lib.rs``/``main.rs`` that is no target's root is not turned into a crate
    root. Files that no declared target can reach get no identity.
    """
    exact = [target for target in targets if target.src_path == path]
    if exact:
        exact.sort(
            key=lambda item: (_TARGET_KIND_PRIORITY[item.kind], item.name)
        )
        return [(exact[0], ())]
    if path.name in ("lib.rs", "main.rs"):
        return []
    matches: list[tuple[int, int, str, CargoTarget, Path]] = []
    for target in targets:
        base = target.src_path.parent
        try:
            relative = path.relative_to(base)
        except ValueError:
            continue
        if relative == Path("."):
            continue
        if (
            base == crate_root
            and len(relative.parts) > 1
            and relative.parts[0] in _STANDARD_SOURCE_DIRS
        ):
            continue
        matches.append(
            (
                len(base.parts),
                -_TARGET_KIND_PRIORITY[target.kind],
                target.name,
                target,
                relative,
            )
        )
    if not matches:
        return []
    best = max(match[0] for match in matches)
    associations: list[tuple[CargoTarget, tuple[str, ...]]] = []
    seen: set[tuple[str, str, tuple[str, ...]]] = set()
    for depth, _, _, target, relative in sorted(matches, key=lambda item: item[:3]):
        if depth != best:
            continue
        module = _module_from_relative(relative)
        key = (target.kind, target.name, module)
        if key in seen:
            continue
        seen.add(key)
        associations.append((target, module))
    return associations


def _source_entries(
    workspace: Path,
    crate_dir: str,
    metadata: CargoMetadata,
) -> list[tuple[Path, CargoPackage, tuple[str, ...]]]:
    """Every indexed source file and the Cargo target/module it belongs to."""
    workspace = workspace.resolve()
    crate_root = (workspace / crate_dir).resolve()
    candidates: set[Path] = set()
    for path in crate_root.glob("**/*.rs"):
        relative = path.relative_to(crate_root)
        if relative.parts and relative.parts[0] == "target":
            continue
        candidates.add(path.resolve())
    build_scripts = set(metadata.build_scripts)
    for target in metadata.targets:
        candidates.add(target.src_path)
        base = target.src_path.parent
        if base != crate_root:
            try:
                base.relative_to(workspace)
            except ValueError:
                continue
            for path in base.glob("*.rs"):
                candidates.add(path.resolve())
    entries: list[tuple[Path, CargoPackage, tuple[str, ...]]] = []
    for path in sorted(candidates):
        if not path.is_file() or path in build_scripts:
            continue
        if path.parent == crate_root and path.name == "build.rs":
            continue
        for target, module in _associate_targets(path, metadata.targets, crate_root):
            package = CargoPackage(
                crate_dir,
                metadata.package,
                target.crate,
                target.kind,
                target.name,
            )
            entries.append((path, package, module))
    return entries


# ---------------------------------------------------------------------------
# Rust item index
# ---------------------------------------------------------------------------


@dataclass
class RustItem:
    package: CargoPackage
    module: tuple[str, ...]
    name: str
    owner: str | None
    trait: str | None
    kind: str
    tokens: list[Token]
    source_path: str
    line: int
    start: int
    end: int
    sig_start: int
    syntax_hash: str
    cfg_state: str
    uses: dict[str, tuple[str, ...]]
    attributes: tuple[str, ...] = ()

    @property
    def rust_path(self) -> str:
        segments = [*self.module, *([self.owner] if self.owner else []), self.name]
        return "::".join(segments)

    @property
    def selector(self) -> str:
        return f"{self.package.crate}::{self.rust_path}"

    @property
    def identity(self) -> str:
        return f"{self.package.label}::{self.rust_path}"

    @property
    def symbol(self) -> str:
        return f"{self.owner}::{self.name}" if self.owner else self.rust_path

    @property
    def role(self) -> dict | None:
        """The C_static `{concept, method}` role when this item has one.

        Free functions deliberately have none: inventing a concept for them
        would fabricate the very identity plan.md §9 says C_static cannot
        observe."""
        if not self.owner or not self.owner[:1].isupper():
            return None
        if not re.fullmatch(r"[a-z][a-z0-9_]*", self.name):
            return None
        return {"concept": self.owner, "method": self.name}

    def ref(self) -> dict:
        record = {
            "selector": self.selector,
            "identity": self.identity,
            "package": self.package.package,
            "target": {"kind": self.package.target_kind, "name": self.package.target_name},
            "kind": self.kind,
            "source": {
                "path": self.source_path,
                "symbol": self.symbol,
                "line": self.line,
                "syntax_hash": self.syntax_hash,
            },
        }
        role = self.role
        if role is not None:
            record["role"] = role
        return record


@dataclass
class ScopeIndex:
    items: list[RustItem]
    packages: list[CargoPackage]
    crates_by_identifier: dict[str, list[CargoPackage]]

    def by_selector(self, selector: str) -> list[RustItem]:
        return [item for item in self.items if item.selector == selector]

    def by_crate(self, crate: str) -> list[RustItem]:
        return [item for item in self.items if item.package.crate == crate]


def _method_syntax_hash(tokens: list[Token], start: int, end: int) -> str:
    joined = " ".join(t.text for t in tokens[start:end + 1])
    return "sha256:" + hashlib.sha256(joined.encode()).hexdigest()


def _cfg_tokens(tokens: list[Token]) -> tuple[str | None, int]:
    """The expression inside a leading ``cfg(...)`` attribute, or None."""
    for token in tokens:
        if token.text != "cfg":
            continue
        return "cfg", 0
    text = "".join(t.text for t in tokens)
    match = re.fullmatch(r"cfg\((.*)\)", text)
    return match.group(1), 0 if match else -1


def _eval_cfg(expression: str, build: dict) -> bool | None:
    """Evaluate a cfg expression without turning ignorance into exclusion.

    The feature graph is resolved by Cargo, so an absent ``feature = "x"`` is
    decisively false. Other cfg keys are only decisive when the pinned build
    actually enumerated that key: a value key is false for any other value
    once the key is present, and an enabled bare key is true. A bare key or a
    key the build never resolved (``test``, a build script's
    ``cargo:rustc-cfg``, an unmodeled target cfg) is *unknown*, never false,
    because absence of evidence is not evidence of absence.
    """
    configured = {value for value in (build.get("cfg") or []) if isinstance(value, str)}
    enabled = set(configured)
    features = {feature for feature in (build.get("features") or []) if isinstance(feature, str)}
    for feature in features:
        enabled.add(f'feature="{feature}"')
    keys = {value.split("=", 1)[0] for value in configured if "=" in value}
    tokens = re.findall(
        r'[A-Za-z_][A-Za-z0-9_]*|"[^"]*"|[(),=]', expression
    )
    position = 0

    def take(text: str | None = None) -> str | None:
        nonlocal position
        if position >= len(tokens):
            return None
        value = tokens[position]
        if text is not None and value != text:
            return None
        position += 1
        return value

    def parse() -> bool | None:
        nonlocal position
        name = take()
        if name is None or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            return None
        if name in ("all", "any", "not"):
            if take("(") is None:
                return None
            values: list[bool | None] = []
            while True:
                value = parse()
                if value is None:
                    return None
                values.append(value)
                separator = take()
                if separator == ")":
                    break
                if separator != ",":
                    return None
            if name == "all":
                if any(value is False for value in values):
                    return False
                return True if all(value is True for value in values) else None
            if name == "any":
                if any(value is True for value in values):
                    return True
                return False if all(value is False for value in values) else None
            return None if values[0] is None else not values[0]
        if take("=") is not None:
            value = take()
            if value is None or not (value.startswith('"') and value.endswith('"')):
                return None
            if name == "feature":
                return f"feature={value}" in enabled
            if f"{name}={value}" in enabled:
                return True
            if name in keys:
                return False
            return None
        if name in enabled:
            return True
        return None

    try:
        result = parse()
    except (IndexError, TypeError):
        return None
    return result if position == len(tokens) else None


def _item_cfg(attributes: list[tuple[str, str]], build: dict) -> str:
    state = "enabled"
    for name, expression in attributes:
        if name != "cfg":
            continue
        value = _eval_cfg(expression, build)
        if value is False:
            return "disabled"
        if value is None:
            state = "unknown"
    return state


def _read_attributes(
    tokens: list[Token], index: int, raw: str = ""
) -> tuple[list[tuple[str, str]], int]:
    """Read contiguous ``#[...]`` attributes before an item.

    Expressions are sliced from ``raw`` rather than rebuilt from the lexed
    tokens: the structural lexer blanks string literals so a ``feature =
    "x"`` predicate would otherwise lose its value and become merely
    "unknown". The raw slice keeps cfg evaluation honest."""
    attributes: list[tuple[str, str]] = []
    i = index
    while i < len(tokens) and tokens[i].text == "#":
        j = i + 1
        if j < len(tokens) and tokens[j].text == "!":
            j += 1
        if j >= len(tokens) or tokens[j].text != "[":
            break
        depth = 0
        k = j
        while k < len(tokens):
            if tokens[k].text == "[":
                depth += 1
            elif tokens[k].text == "]":
                depth -= 1
                if depth == 0:
                    break
            k += 1
        name = ""
        expression = ""
        if raw:
            start = tokens[i].start
            stop = tokens[k].start + len(tokens[k].text)
            match = re.match(
                r"#!?\[\s*([A-Za-z_][A-Za-z0-9_]*)\s*(.*?)\]\s*$",
                raw[start:stop], re.DOTALL,
            )
            if match:
                name = match.group(1)
                expression = match.group(2).strip()
        if not name:
            inner = tokens[j + 1:k]
            if inner:
                name = inner[0].text
                expression = "".join(t.text for t in inner[1:])
        if expression.startswith("(") and expression.endswith(")"):
            expression = expression[1:-1].strip()
        attributes.append((name, expression))
        i = k + 1
    return attributes, i


def _parse_use_tree(text: str) -> dict[str, tuple[str, ...]]:
    text = text.strip()
    if not text:
        return {}
    if text.endswith("::*"):
        return {"*": tuple(text[:-3].split("::"))}
    if "{" in text:
        before, inside = text.split("{", 1)
        inside = inside.rsplit("}", 1)[0]
        base = tuple(segment for segment in before.split("::") if segment)
        result: dict[str, tuple[str, ...]] = {}
        parts: list[str] = []
        depth = 0
        current: list[str] = []
        for char in inside:
            if char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
            if char == "," and depth == 0:
                parts.append("".join(current))
                current = []
            else:
                current.append(char)
        if current:
            parts.append("".join(current))
        for part in parts:
            subtree = _parse_use_tree(part)
            for alias, path in subtree.items():
                result[alias] = base + path
        return result
    if " as " in text:
        path, alias = text.split(" as ", 1)
        return {alias.strip(): tuple(path.strip().split("::"))}
    segments = tuple(segment for segment in text.split("::") if segment)
    return {segments[-1]: segments} if segments else {}


def _normalize_use_path(
    path: tuple[str, ...], module: tuple[str, ...]
) -> tuple[str, ...]:
    if not path:
        return path
    if path[0] == "crate":
        return path[1:]
    if path[0] == "self":
        return module + path[1:]
    if path[0] == "super":
        base = module
        index = 0
        while index < len(path) and path[index] == "super":
            base = base[:-1]
            index += 1
        return base + path[index:]
    return path


def _impl_header(
    tokens: list[Token], index: int, end: int
) -> tuple[str | None, str | None, int]:
    """(trait name, type name, opening brace index) for an ``impl`` item."""
    j = index + 1
    angle = 0
    if j < len(tokens) and tokens[j].text == "<":
        angle = 1
        j += 1
        while j < len(tokens) and angle:
            if tokens[j].text == "<":
                angle += 1
            elif tokens[j].text == ">":
                angle -= 1
            elif tokens[j].text == ">>":
                angle -= 2
            j += 1
    header_start = j
    brace = -1
    for_at = -1
    angle = 0
    k = j
    while k < end:
        text = tokens[k].text
        if text == "<":
            angle += 1
        elif text == ">":
            angle -= 1
        elif text == "for" and angle == 0 and for_at == -1:
            for_at = k
        elif text == "{" and angle == 0:
            brace = k
            break
        elif text == ";" and angle == 0:
            return None, None, -1
        k += 1
    if brace == -1:
        return None, None, -1

    def last_type_name(start: int, stop: int) -> str | None:
        name: str | None = None
        k = start
        while k < stop:
            if tokens[k].kind == "ident":
                name = tokens[k].text
                if k + 1 < stop and tokens[k + 1].text == "::":
                    k += 2
                    continue
                break
            k += 1
        return name

    trait = last_type_name(header_start, for_at) if for_at != -1 else None
    type_name = last_type_name(for_at + 1 if for_at != -1 else header_start, brace)
    return trait, type_name, brace



def _skip_modifiers(tokens: list[Token], index: int, end: int) -> int:
    """Skip visibility/qualifier tokens between attributes and an item."""
    i = index
    while i < end and tokens[i].text in {"pub", "unsafe", "async", "const", "extern", "default"}:
        i += 1
        if i < end and tokens[i].text == "(":
            depth = 0
            while i < end:
                if tokens[i].text == "(":
                    depth += 1
                elif tokens[i].text == ")":
                    depth -= 1
                    if depth == 0:
                        i += 1
                        break
                i += 1
    return i


def _collect_items(
    tokens: list[Token],
    start: int,
    end: int,
    module: tuple[str, ...],
    package: CargoPackage,
    source_path: str,
    workspace: Path,
    build: dict,
    inherited_cfg: str,
    uses: dict[str, tuple[str, ...]],
    items: list[RustItem],
    raw: str = "",
) -> None:
    i = start
    while i < end:
        attrs, next_index = _read_attributes(tokens, i, raw)
        if next_index != i:
            i = next_index
        i = _skip_modifiers(tokens, i, end)
        if i >= end:
            break
        token = tokens[i]
        text = token.text

        if text == "mod" and i + 1 < end and tokens[i + 1].kind == "ident":
            name = tokens[i + 1].text
            j = i + 2
            if j < end and tokens[j].text == "{":
                close = _matching_brace(tokens, j)
                cfg = _item_cfg(attrs, build)
                child_cfg = inherited_cfg if cfg == "enabled" else ("disabled" if cfg == "disabled" or inherited_cfg == "disabled" else "unknown")
                child_uses = dict(uses)
                _collect_items(
                    tokens, j + 1, close, module + (name,), package, source_path,
                    workspace, build, child_cfg, child_uses, items, raw,
                )
                # A `use` inside an inline module belongs to that module; the
                # outer scope does not inherit it.
                i = close + 1
                continue
            i = j + 1
            continue

        if text == "use":
            j = i + 1
            statement: list[Token] = []
            depth = 0
            while j < end:
                if tokens[j].text == "{":
                    depth += 1
                elif tokens[j].text == "}":
                    depth -= 1
                elif tokens[j].text == ";" and depth == 0:
                    break
                statement.append(tokens[j])
                j += 1
            rendered = "".join(t.text for t in statement)
            for alias, path in _parse_use_tree(rendered).items():
                normalized = _normalize_use_path(path, module)
                if alias == "*":
                    uses.setdefault("*", normalized)
                else:
                    uses[alias] = normalized
            i = j + 1
            continue

        if text == "impl":
            trait, owner, brace = _impl_header(tokens, i, end)
            if brace != -1:
                close = _matching_brace(tokens, brace)
                if owner is not None:
                    cfg = _item_cfg(attrs, build)
                    child_cfg = inherited_cfg if cfg == "enabled" else ("disabled" if cfg == "disabled" or inherited_cfg == "disabled" else "unknown")
                    _collect_impl_methods(
                        tokens, brace + 1, close, module, owner, trait, package,
                        source_path, build, child_cfg, uses, items, raw,
                    )
                i = close + 1
                continue

        if text == "trait" and i + 1 < end and tokens[i + 1].kind == "ident":
            name = tokens[i + 1].text
            j = i + 2
            angle = 0
            brace = -1
            while j < end:
                if tokens[j].text == "<":
                    angle += 1
                elif tokens[j].text == ">":
                    angle -= 1
                elif tokens[j].text == "{" and angle == 0:
                    brace = j
                    break
                elif tokens[j].text == ";" and angle == 0:
                    break
                j += 1
            if brace != -1:
                close = _matching_brace(tokens, brace)
                cfg = _item_cfg(attrs, build)
                child_cfg = inherited_cfg if cfg == "enabled" else ("disabled" if cfg == "disabled" or inherited_cfg == "disabled" else "unknown")
                _collect_trait_methods(
                    tokens, brace + 1, close, module, name, package, source_path,
                    build, child_cfg, uses, items, raw,
                )
                i = close + 1
                continue

        if text == "fn" and i + 1 < end and tokens[i + 1].kind == "ident":
            name = tokens[i + 1].text
            body = _find_body(tokens, i + 2, end)
            cfg = _item_cfg(attrs, build)
            child_cfg = inherited_cfg if cfg == "enabled" else ("disabled" if cfg == "disabled" or inherited_cfg == "disabled" else "unknown")
            if body != -1:
                close = _matching_brace(tokens, body)
                items.append(
                    RustItem(
                        package=package,
                        module=module,
                        name=name,
                        owner=None,
                        trait=None,
                        kind="free-function",
                        tokens=tokens,
                        source_path=source_path,
                        line=token.line,
                        start=body,
                        end=close,
                        sig_start=i,
                        syntax_hash=_method_syntax_hash(tokens, body, close),
                        cfg_state=child_cfg,
                        uses=dict(uses),
                        attributes=tuple(name for name, _ in attrs),
                    )
                )
                i = close + 1
                continue
            i = body if body != -1 else i + 1
            continue

        if text in ("struct", "enum", "union", "type", "const", "static"):
            j = i + 1
            depth = 0
            while j < end:
                if tokens[j].text == "{":
                    close = _matching_brace(tokens, j)
                    j = close + 1
                    break
                if tokens[j].text == ";" and depth == 0:
                    j += 1
                    break
                j += 1
            i = j
            continue

        i += 1


def _collect_impl_methods(
    tokens: list[Token],
    start: int,
    end: int,
    module: tuple[str, ...],
    owner: str,
    trait: str | None,
    package: CargoPackage,
    source_path: str,
    build: dict,
    inherited_cfg: str,
    uses: dict[str, tuple[str, ...]],
    items: list[RustItem],
    raw: str = "",
) -> None:
    i = start
    while i < end:
        attrs, next_index = _read_attributes(tokens, i, raw)
        if next_index != i:
            i = next_index
        i = _skip_modifiers(tokens, i, end)
        if i >= end:
            break
        if tokens[i].text == "fn" and i + 1 < end and tokens[i + 1].kind == "ident":
            name = tokens[i + 1].text
            body = _find_body(tokens, i + 2, end)
            cfg = _item_cfg(attrs, build)
            child_cfg = inherited_cfg if cfg == "enabled" else ("disabled" if cfg == "disabled" or inherited_cfg == "disabled" else "unknown")
            if body != -1:
                close = _matching_brace(tokens, body)
                items.append(
                    RustItem(
                        package=package,
                        module=module,
                        name=name,
                        owner=owner,
                        trait=trait,
                        kind="trait-impl-method" if trait else "inherent-method",
                        tokens=tokens,
                        source_path=source_path,
                        line=tokens[i].line,
                        start=body,
                        end=close,
                        sig_start=i,
                        syntax_hash=_method_syntax_hash(tokens, body, close),
                        cfg_state=child_cfg,
                        uses=dict(uses),
                        attributes=tuple(name for name, _ in attrs),
                    )
                )
                i = close + 1
                continue
            i = body if body != -1 else i + 1
            continue
        if tokens[i].text in ("{",):
            i = _matching_brace(tokens, i) + 1
            continue
        i += 1


def _collect_trait_methods(
    tokens: list[Token],
    start: int,
    end: int,
    module: tuple[str, ...],
    trait: str,
    package: CargoPackage,
    source_path: str,
    build: dict,
    inherited_cfg: str,
    uses: dict[str, tuple[str, ...]],
    items: list[RustItem],
    raw: str = "",
) -> None:
    i = start
    while i < end:
        attrs, next_index = _read_attributes(tokens, i, raw)
        if next_index != i:
            i = next_index
        i = _skip_modifiers(tokens, i, end)
        if i >= end:
            break
        if tokens[i].text == "fn" and i + 1 < end and tokens[i + 1].kind == "ident":
            name = tokens[i + 1].text
            body = _find_body(tokens, i + 2, end)
            cfg = _item_cfg(attrs, build)
            child_cfg = inherited_cfg if cfg == "enabled" else ("disabled" if cfg == "disabled" or inherited_cfg == "disabled" else "unknown")
            if body != -1:
                close = _matching_brace(tokens, body)
                items.append(
                    RustItem(
                        package=package,
                        module=module,
                        name=name,
                        owner=trait,
                        trait=trait,
                        kind="trait-method",
                        tokens=tokens,
                        source_path=source_path,
                        line=tokens[i].line,
                        start=body,
                        end=close,
                        sig_start=i,
                        syntax_hash=_method_syntax_hash(tokens, body, close),
                        cfg_state=child_cfg,
                        uses=dict(uses),
                        attributes=tuple(name for name, _ in attrs),
                    )
                )
                i = close + 1
                continue
            i = body if body != -1 else i + 1
            continue
        i += 1


def build_index(
    workspace: Path,
    descriptor: dict,
    crate_dirs: list[str],
    build: dict,
    metadata: dict[str, CargoMetadata] | None = None,
) -> ScopeIndex:
    workspace = workspace.resolve()
    if metadata is None:
        metadata = _load_cargo_metadata_for_crates(
            workspace, crate_dirs, list(build.get("features") or []), build["target"]
        )
    packages: list[CargoPackage] = []
    items: list[RustItem] = []
    by_identifier: dict[str, list[CargoPackage]] = {}
    for crate_dir in crate_dirs:
        crate_metadata = metadata[crate_dir]
        crate_packages: list[CargoPackage] = []
        for target in crate_metadata.targets:
            package = CargoPackage(
                crate_dir,
                crate_metadata.package,
                target.crate,
                target.kind,
                target.name,
            )
            crate_packages.append(package)
            packages.append(package)
            by_identifier.setdefault(package.crate, []).append(package)
        package_build = {
            **build,
            "features": list(crate_metadata.features),
        }
        for path, target_package, module in _source_entries(
            workspace, crate_dir, crate_metadata
        ):
            try:
                text = path.read_text()
            except (OSError, UnicodeDecodeError) as exc:
                raise ScopeError(f"cannot read Rust source {path}: {exc}") from exc
            source_path = _display_path(workspace, path)
            tokens = tokenize(strip_noncode(text))
            _collect_items(
                tokens, 0, len(tokens), module, target_package, source_path,
                workspace, package_build, "enabled", {}, items, text,
            )
    return ScopeIndex(items, packages, by_identifier)


# ---------------------------------------------------------------------------
# Selector resolution and ownership
# ---------------------------------------------------------------------------


def _module_matches(item: RustItem, prefix: tuple[str, ...]) -> bool:
    return item.module[: len(prefix)] == prefix


def resolve_selector(index: ScopeIndex, selector: str) -> list[RustItem]:
    """Resolve one declaration selector to concrete items.

    An exact item selector must match exactly one item. A selector ending in
    ``::*`` expands every item under that module. A bare module path expands
    only when it matches no exact item -- so a module selector can never
    silently win over a same-named item."""
    if not isinstance(selector, str) or not selector.strip():
        raise ScopeError("scope selector is empty")
    if not _FUNCTION_RE.fullmatch(selector.rstrip("*").rstrip(":")) and not selector.endswith("::*"):
        raise ScopeError(f"scope selector {selector!r} is not a Rust path")
    segments = tuple(segment for segment in selector.split("::") if segment)
    if not segments:
        raise ScopeError(f"scope selector {selector!r} names nothing")
    crate = segments[0]
    packages = index.crates_by_identifier.get(crate) or []
    if not packages:
        raise ScopeError(
            f"scope selector {selector!r} names crate {crate!r}, which is not one of this "
            "cluster's Cargo packages"
        )
    if len({(package.crate_dir, package.package) for package in packages}) > 1:
        raise ScopeError(
            f"scope selector {selector!r} names crate identifier {crate!r}, which is ambiguous "
            "across the cluster's Cargo packages"
        )
    rest = segments[1:]
    wildcard = bool(rest and rest[-1] == "*")
    if wildcard:
        rest = rest[:-1]
    candidates = [item for item in index.by_crate(crate)]
    if rest:
        exact = [item for item in candidates if tuple(item.rust_path.split("::")) == rest]
        if exact and not wildcard:
            if len(exact) != 1:
                raise ScopeError(
                    f"scope selector {selector!r} resolves to {len(exact)} same-named items; "
                    "the selector is ambiguous rather than a unique Rust item"
                )
            return exact
        module = [item for item in candidates if _module_matches(item, rest)]
        if module:
            return module
        raise ScopeError(
            f"scope selector {selector!r} resolves to no concrete item under the pinned source "
            "and build configuration"
        )
    # A crate-root selector is only meaningful when used as a module group.
    if wildcard or candidates:
        return candidates
    raise ScopeError(f"scope selector {selector!r} resolves to no concrete item")


def _owned_by(manifests: dict[str, dict], index: ScopeIndex) -> dict[str, set[str]]:
    owners: dict[str, set[str]] = {}
    for work_package, manifest in manifests.items():
        for function in manifest.get("functions") or []:
            if not isinstance(function, str):
                continue
            try:
                resolved = resolve_selector(index, function)
            except ScopeError:
                continue
            for item in resolved:
                owners.setdefault(item.identity, set()).add(work_package)
    return owners


def _artifact_approval_gaps(
    workspace: Path,
    artifact_path: Path,
    data: dict,
    descriptor: dict | None = None,
) -> list[str]:
    """Prove that an exact reviewed declaration was sanctioned.

    A schema-valid ``review`` block is self-asserted data: writing
    ``{"reviewer": ..., "reviewed_at": ...}`` into a JSON file is byte-identical
    to a block the sanctioned ``approve`` path wrote. Two independent facts make
    a declaration usable here, and both are the mechanisms Stage 4.5 already
    uses for every promotion:

    * the block has a matching entry in ``ci/results/review_log.jsonl`` (the
      append-only audit trail ``review_checkpoint.approve`` writes), and
    * a ``ratified`` human ruling covers the file's *current bytes* in
      ``ci/results/human_rulings.jsonl`` (``record-ruling``).

    The second is what makes a later edit stop reusing the earlier approval: it
    is hash-bound through ``compute_artifact_manifest``, the same routine the
    ruling writer and ``accept-promotion`` use. Without it a review block could
    be approved once and then silently carry a different scope, boundary or
    check declaration forever.

    Returns one message per gap; an empty list means the exact file is
    sanctioned. Fail-closed: a missing, unreadable or damaged log proves
    nothing.
    """
    from generate_promotion_receipt import (
        compute_artifact_manifest,
        ruling_gaps,
        ruling_log_path,
    )
    from review_checkpoint import review_log_path, review_provenance_gaps

    workspace = workspace.resolve()
    resolved = artifact_path.resolve()
    try:
        relative = resolved.relative_to(workspace).as_posix()
    except ValueError:
        return [f"{resolved}: artifact is outside the workspace, so its approval cannot be proven"]

    review = data.get("review")
    if (
        not isinstance(review, dict)
        or not isinstance(review.get("reviewer"), str)
        or not review.get("reviewer")
        or not isinstance(review.get("reviewed_at"), str)
        or not review.get("reviewed_at")
    ):
        return [
            (
                f"{relative}: no usable review block (reviewer/reviewed_at), so no "
                "sanctioned review of this exact declaration can be proven"
            )
        ]

    gaps = review_provenance_gaps(
        workspace, {relative: review}, review_log_path(workspace)
    )
    try:
        manifest = compute_artifact_manifest(workspace, [relative], descriptor)
    except Exception as exc:  # noqa: BLE001 -- a manifest failure is itself a trust gap
        gaps.append(
            f"{relative}: cannot compute the exact-byte artifact manifest needed to check "
            f"the human ruling: {exc}"
        )
    else:
        gaps.extend(ruling_gaps(workspace, manifest, ruling_log_path(workspace)))
    return gaps


def _resolve_boundary_contracts(
    workspace: Path, descriptor: dict, crate_dirs: list[str]
) -> tuple[dict[str, dict], dict[str, list[str]]]:
    """Resolve valid boundary contracts and separate the unreviewed ones.

    A boundary contract is not trusted merely because it is schema-valid: its
    own ``review`` block must be provenanced and an exact-byte human ruling must
    cover it, exactly like the scope declaration itself. Untrusted contracts are
    returned with the reasons rather than silently dropped, so the caller can
    report why the requested boundary cannot establish exclusion and, critically,
    never execute its check.
    """
    from validate_boundary_contracts import load_boundaries_by_id

    boundaries: dict[str, dict] = {}
    duplicate: set[str] = set()
    for crate in descriptor.get("crates") or []:
        if not isinstance(crate, dict):
            continue
        crate_dir = canonical_path(crate.get("crate_dir", "")).as_posix()
        if crate_dir not in crate_dirs:
            continue
        directory = (workspace / crate_dir / "specs" / "_boundaries").resolve()
        lookup = load_boundaries_by_id(directory, workspace_root=workspace)
        for boundary_id, data in lookup.items():
            if boundary_id in boundaries:
                duplicate.add(boundary_id)
            else:
                boundaries[boundary_id] = data
    for boundary_id in duplicate:
        boundaries.pop(boundary_id, None)

    trusted: dict[str, dict] = {}
    untrusted: dict[str, list[str]] = {}
    for boundary_id, data in boundaries.items():
        try:
            contract_path = _boundary_contract_path(workspace, crate_dirs, boundary_id)
        except ScopeError as exc:
            untrusted[boundary_id] = [str(exc)]
            continue
        gaps = _artifact_approval_gaps(workspace, contract_path, data, descriptor)
        if gaps:
            untrusted[boundary_id] = gaps
        else:
            trusted[boundary_id] = data
    return trusted, untrusted


@dataclass(frozen=True)
class RequiredGuarantee:
    """One requirement a caller's manifest actually makes on the callee.

    ``bridge_id`` is set when the requirement is a caller obligation a bridge
    discharges (a callee precondition declared in ``callee_guarantees``); it is
    absent for an ordinary callee postcondition/invariant, whose provider
    records the achieved assurance.
    """

    work_package: str
    obligation_id: str
    required_assurance: dict
    bridge_id: str | None = None


@dataclass(frozen=True)
class GuaranteeDischarge:
    """The concrete, current evidence that discharges one required guarantee.

    ``kind`` is ``provider-assurance`` (the providing work package's own
    obligation record satisfies the caller's ``required_assurance``) or
    ``bridge-check`` (a reviewed bridge declaration and a passing bridge check
    record establish the caller obligation the boundary names). The boundary
    check receipt itself is evidence that the call body may be replaced; it is
    never used as a substitute for this guarantee evidence.
    """

    obligation_id: str
    work_package: str
    required_assurance: dict
    kind: str
    path: str
    sha256: str
    provider_work_package: str | None = None
    bridge_id: str | None = None
    declaration_path: str | None = None
    declaration_sha256: str | None = None

    def record(self) -> dict:
        record = {
            "obligation_id": self.obligation_id,
            "work_package": self.work_package,
            "required_assurance": self.required_assurance,
            "kind": self.kind,
            "evidence": {"path": self.path, "sha256": self.sha256},
        }
        if self.provider_work_package is not None:
            record["provider_work_package"] = self.provider_work_package
        if self.bridge_id is not None:
            record["bridge_id"] = self.bridge_id
        if self.declaration_path is not None:
            record["declaration"] = {
                "path": self.declaration_path,
                "sha256": self.declaration_sha256,
            }
        return record


@dataclass
class ValidatedBoundary:
    boundary_id: str
    caller: RustItem
    callee: RustItem
    guarantees: tuple[str, ...]
    declared_guarantees: tuple[str, ...]
    discharges: tuple[GuaranteeDischarge, ...]
    command: str
    evidence_path: str
    evidence_sha256: str
    contract_path: str
    contract_sha256: str
    exit_code: int
    source_digest: str


_BOUNDARY_RECEIPT_REQUIRED = {
    "schema_version",
    "kind",
    "boundary_id",
    "caller",
    "callee",
    "source_digest",
    "build",
    "result",
}


def _boundary_receipt_error(
    receipt: object,
    boundary_id: str,
    caller: RustItem,
    callee: RustItem,
    source_digest: str,
    build: dict,
) -> str | None:
    if not isinstance(receipt, dict):
        return "check output is not a JSON object"
    missing = sorted(_BOUNDARY_RECEIPT_REQUIRED - set(receipt))
    if missing:
        return f"check receipt is missing {', '.join(missing)}"
    if receipt.get("schema_version") != "1.0" or receipt.get("kind") != "boundary-check-receipt":
        return "check receipt does not declare schema_version '1.0' and kind 'boundary-check-receipt'"
    if receipt.get("boundary_id") != boundary_id:
        return f"check receipt names boundary {receipt.get('boundary_id')!r}, not {boundary_id!r}"
    if receipt.get("caller") != caller.selector:
        return f"check receipt names caller {receipt.get('caller')!r}, not {caller.selector!r}"
    if receipt.get("callee") != callee.selector:
        return f"check receipt names callee {receipt.get('callee')!r}, not {callee.selector!r}"
    if receipt.get("source_digest") != source_digest:
        return (
            f"check receipt is bound to source {receipt.get('source_digest')!r}, not this run's "
            f"{source_digest!r}"
        )
    if receipt.get("build") != _build_payload(build):
        return "check receipt was produced for a different pinned build"
    if receipt.get("result") != "pass":
        return f"check receipt result is {receipt.get('result')!r}, not 'pass'"
    return None


def _boundary_contract_path(
    workspace: Path, crate_dirs: list[str], boundary_id: str
) -> Path:
    for crate_dir in crate_dirs:
        directory = workspace / crate_dir / "specs" / "_boundaries"
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*.json")):
            try:
                data = json.loads(path.read_text())
            except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                continue
            if isinstance(data, dict) and data.get("boundary_id") == boundary_id:
                return path
    raise ScopeError(
        f"scope boundary {boundary_id!r} has no contract file in the cluster crates"
    )


def _load_json_object(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _schema_validator(relative: str):
    schema = json.loads(resources.resource_path("docs", relative).read_text())
    return make_validator(schema)


def _load_bridge_specs(
    workspace: Path, crate_dirs: list[str], descriptor: dict
) -> tuple[dict[str, dict], dict[str, Path], dict[str, str]]:
    """Resolve bridge declarations that may discharge a caller obligation.

    Only the descriptor's canonical ``<crate>/specs/_bridges`` directories are
    read. A bridge whose ``bridge_id`` appears in more than one crate is
    ambiguous and therefore resolved by nobody, and a schema-valid bridge is
    still only a claim until it passes the same sanction check as the boundary
    contract: a matching approval-audit entry plus an exact-byte human ruling.
    """
    validator = _schema_validator("bridge-schema.json")
    found: dict[str, list[tuple[Path, dict]]] = {}
    for crate_dir in crate_dirs:
        directory = workspace / crate_dir / "specs" / "_bridges"
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*.json")):
            data = _load_json_object(path)
            if data is None or data.get("bridge_id") != path.stem:
                continue
            if list(validator.iter_errors(data)):
                continue
            found.setdefault(path.stem, []).append((path, data))
    resolved: dict[str, dict] = {}
    resolved_paths: dict[str, Path] = {}
    ambiguous: dict[str, str] = {}
    for bridge_id, entries in found.items():
        if len(entries) != 1:
            ambiguous[bridge_id] = (
                f"bridge {bridge_id!r} is declared in more than one crate, so no single "
                "declaration can supply the caller's obligation"
            )
            continue
        path, data = entries[0]
        gaps = _artifact_approval_gaps(workspace, path, data, descriptor)
        if gaps:
            ambiguous[bridge_id] = (
                f"bridge {bridge_id!r} is not a sanctioned, exact-byte-approved declaration -- "
                + "; ".join(gaps)
            )
            continue
        resolved[bridge_id] = data
        resolved_paths[bridge_id] = path
    return resolved, resolved_paths, ambiguous


def _provider_index(manifests: dict[str, dict]) -> tuple[dict[str, str], dict[str, str]]:
    """Map each provided obligation to its unique work package, or a conflict."""
    providers: dict[str, str] = {}
    conflicts: dict[str, str] = {}
    for work_package, manifest in manifests.items():
        done = (manifest.get("definition_of_done") or {})
        for entry in done.get("provided_guarantees") or []:
            if not isinstance(entry, dict):
                continue
            obligation_id = entry.get("obligation_id")
            if not isinstance(obligation_id, str):
                continue
            previous = providers.get(obligation_id)
            if previous is not None and previous != work_package:
                conflicts[obligation_id] = (
                    f"obligation {obligation_id} is provided by both {previous} and "
                    f"{work_package}, so its provider is ambiguous"
                )
            else:
                providers[obligation_id] = work_package
    return providers, conflicts


def _report_path(workspace: Path, manifest: dict) -> tuple[Path | None, str | None]:
    emit = (manifest.get("report") or {}).get("emit")
    if not isinstance(emit, str) or not emit:
        return None, "its manifest declares no report.emit path"
    path = (workspace / emit).resolve()
    if not path.is_relative_to(workspace):
        return None, f"its report.emit path {emit!r} escapes the workspace"
    return path, None


def _boundary_requirements(
    work_packages: set[str],
    manifests: dict[str, dict],
    bridges: dict[str, dict],
    bridge_ambiguity: dict[str, str],
    boundary_id: str,
) -> tuple[list[RequiredGuarantee], list[str]]:
    """The caller packages' actual requirements that this call can discharge.

    ``required_guarantees`` are ordinary provider-backed assumptions.
    ``required_preconditions_to_establish`` are bridge-backed caller
    obligations; a bridge is relevant only when it names this boundary and a
    concrete callee requirement. A bridge declaration that cannot be resolved
    is reported, never used to manufacture a match.
    """
    requirements: list[RequiredGuarantee] = []
    gaps: list[str] = []
    for work_package in sorted(work_packages):
        manifest = manifests.get(work_package)
        if manifest is None:
            gaps.append(f"{work_package} has no schema-valid manifest")
            continue
        done = manifest.get("definition_of_done") or {}
        for entry in done.get("required_guarantees") or []:
            if not isinstance(entry, dict):
                continue
            obligation_id = entry.get("obligation_id")
            assurance = entry.get("required_assurance")
            if isinstance(obligation_id, str) and isinstance(assurance, dict):
                requirements.append(
                    RequiredGuarantee(work_package, obligation_id, assurance)
                )
        for entry in done.get("required_preconditions_to_establish") or []:
            if not isinstance(entry, dict):
                continue
            bridge_id = entry.get("bridge_id")
            assurance = entry.get("required_assurance")
            if not isinstance(bridge_id, str) or not isinstance(assurance, dict):
                continue
            if bridge_id in bridge_ambiguity:
                gaps.append(bridge_ambiguity[bridge_id])
                continue
            bridge = bridges.get(bridge_id)
            if bridge is None:
                gaps.append(
                    f"{work_package} requires bridge {bridge_id!r}, but no single "
                    "schema-valid bridge declaration resolves it"
                )
                continue
            if bridge.get("boundary_id") != boundary_id:
                continue
            obligation_id = bridge.get("callee_requirement")
            if isinstance(obligation_id, str):
                requirements.append(
                    RequiredGuarantee(
                        work_package,
                        obligation_id,
                        assurance,
                        bridge_id=bridge_id,
                    )
                )
    return requirements, gaps


def _provider_discharge(
    workspace: Path,
    requirement: RequiredGuarantee,
    providers: dict[str, str],
    provider_conflicts: dict[str, str],
    manifests: dict[str, dict],
) -> tuple[GuaranteeDischarge | None, str | None]:
    obligation_id = requirement.obligation_id
    conflict = provider_conflicts.get(obligation_id)
    if conflict is not None:
        return None, conflict
    provider = providers.get(obligation_id)
    if provider is None:
        return None, (
            f"no work package provides {obligation_id}, so {requirement.work_package} has "
            "no achieved assurance behind its required guarantee"
        )
    if provider == requirement.work_package:
        return None, (
            f"{requirement.work_package} is the only provider of its own required guarantee "
            f"{obligation_id}; a package cannot discharge its own requirement"
        )
    manifest = manifests.get(provider)
    if manifest is None:
        return None, f"provider {provider} has no schema-valid manifest"
    path, error = _report_path(workspace, manifest)
    if path is None or error is not None:
        return None, f"provider {provider} has no readable assurance report: {error}"
    if not path.is_file():
        return None, (
            f"provider {provider} recorded no achieved assurance at its manifest's "
            f"report.emit path ({manifest['report']['emit']}), so {obligation_id} is unmet"
        )
    report = _load_json_object(path)
    if report is None:
        return None, f"provider {provider}'s assurance report {path} is not readable JSON"
    report_errors = list(_schema_validator("assurance-report-schema.json").iter_errors(report))
    if report_errors:
        return None, (
            f"provider {provider}'s assurance report is not schema-valid: "
            f"{report_errors[0].message}"
        )
    if report.get("work_package") != provider:
        return None, (
            f"provider {provider}'s assurance report declares work_package "
            f"{report.get('work_package')!r}"
        )
    record = next(
        (
            entry.get("record")
            for entry in report.get("obligation_records") or []
            if isinstance(entry, dict) and entry.get("obligation_id") == obligation_id
        ),
        None,
    )
    if not isinstance(record, dict):
        return None, (
            f"provider {provider}'s assurance report contains no achieved record for "
            f"{obligation_id}"
        )
    from satisfies import satisfies

    result = satisfies(requirement.required_assurance, record)
    if not result:
        return None, (
            f"provider {provider}'s achieved record for {obligation_id} does not satisfy "
            f"{requirement.work_package}'s required_assurance: " + "; ".join(result.reasons)
        )
    return (
        GuaranteeDischarge(
            obligation_id=obligation_id,
            work_package=requirement.work_package,
            required_assurance=requirement.required_assurance,
            kind="provider-assurance",
            path=_display_path(workspace, path),
            sha256=sha256_file(path),
            provider_work_package=provider,
        ),
        None,
    )


def _bridge_discharge(
    workspace: Path,
    requirement: RequiredGuarantee,
    boundary_id: str,
    bridges: dict[str, dict],
    bridge_paths: dict[str, Path],
) -> tuple[GuaranteeDischarge | None, str | None]:
    bridge_id = requirement.bridge_id
    if bridge_id is None:
        return None, None
    bridge = bridges.get(bridge_id)
    if bridge is None:
        return None, f"bridge {bridge_id!r} does not resolve to one schema-valid declaration"
    bridge_path = bridge_paths.get(bridge_id)
    if bridge_path is None:
        return None, f"bridge {bridge_id!r} has no bound declaration path"
    if bridge.get("boundary_id") != boundary_id:
        return None, (
            f"bridge {bridge_id!r} names boundary {bridge.get('boundary_id')!r}, not "
            f"{boundary_id!r}"
        )
    if bridge.get("callee_requirement") != requirement.obligation_id:
        return None, (
            f"bridge {bridge_id!r} discharges {bridge.get('callee_requirement')!r}, not the "
            f"required {requirement.obligation_id!r}"
        )
    path = workspace / "ci" / "results" / "bridge_checks" / f"{bridge_id}.json"
    if not path.is_file():
        return None, (
            f"bridge {bridge_id!r} has no passing check record at "
            f"ci/results/bridge_checks/{bridge_id}.json"
        )
    check = _load_json_object(path)
    if check is None:
        return None, f"bridge {bridge_id!r}'s check record is not readable JSON"
    check_errors = list(_schema_validator("bridge-check-schema.json").iter_errors(check))
    if check_errors:
        return None, (
            f"bridge {bridge_id!r}'s check record is not schema-valid: "
            f"{check_errors[0].message}"
        )
    if check.get("bridge_id") != bridge_id:
        return None, (
            f"bridge check file names {check.get('bridge_id')!r}, not {bridge_id!r}"
        )
    dispatch = check.get("dispatch") if isinstance(check.get("dispatch"), dict) else {}
    if dispatch.get("exit_code") != 0:
        return None, (
            f"bridge {bridge_id!r}'s recorded dispatch exited "
            f"{dispatch.get('exit_code')!r}, not 0"
        )
    verifier = check.get("verifier")
    from bridge_harness import CompileError, compile_bridge

    try:
        harness = compile_bridge(bridge, verifier)
    except (CompileError, KeyError, TypeError, ValueError) as exc:
        return None, (
            f"bridge {bridge_id!r}'s reviewed declaration does not compile for the "
            f"recorded verifier {verifier!r}: {exc}"
        )
    if (check.get("harness") or {}).get("sha256") != harness.sha256:
        return None, (
            f"bridge {bridge_id!r}'s check records harness "
            f"{(check.get('harness') or {}).get('sha256')!r}, but the current declaration "
            f"compiles to {harness.sha256}; the result is about a different harness"
        )
    record = check.get("record")
    if not isinstance(record, dict):
        return None, f"bridge {bridge_id!r}'s check record carries no achieved record"
    record_evidence = record.get("evidence") if isinstance(record.get("evidence"), dict) else {}
    record_scope = (
        record_evidence.get("scope") if isinstance(record_evidence.get("scope"), dict) else {}
    )
    if record_evidence.get("harness") != harness.name:
        return None, (
            f"bridge {bridge_id!r}'s achieved record names harness "
            f"{record_evidence.get('harness')!r}, not the generated {harness.name!r}"
        )
    if record_scope.get("harness_hash") != harness.sha256:
        return None, (
            f"bridge {bridge_id!r}'s achieved record binds harness_hash "
            f"{record_scope.get('harness_hash')!r}, not the current {harness.sha256}"
        )
    from satisfies import satisfies

    result = satisfies(requirement.required_assurance, record)
    if not result:
        return None, (
            f"bridge {bridge_id!r}'s achieved record does not satisfy "
            f"{requirement.work_package}'s required_assurance: " + "; ".join(result.reasons)
        )
    return (
        GuaranteeDischarge(
            obligation_id=requirement.obligation_id,
            work_package=requirement.work_package,
            required_assurance=requirement.required_assurance,
            kind="bridge-check",
            path=_display_path(workspace, path),
            sha256=sha256_file(path),
            bridge_id=bridge_id,
            declaration_path=_display_path(workspace, bridge_path),
            declaration_sha256=sha256_file(bridge_path),
        ),
        None,
    )


def _trace_boundary_discharge(
    workspace: Path,
    boundary_id: str,
    caller: RustItem,
    declared_guarantees: tuple[str, ...],
    owners: dict[str, set[str]],
    manifests: dict[str, dict],
    bridges: dict[str, dict],
    bridge_paths: dict[str, Path],
    bridge_ambiguity: dict[str, str],
) -> tuple[tuple[str, ...], tuple[GuaranteeDischarge, ...], list[str]]:
    """Prove that this boundary discharges the caller's own requirement.

    The reviewed contract's ``callee_guarantees`` are a claim about the call,
    not a licence to replace any body. The caller's manifest must actually
    require one of those obligations, and the requirement's own assurance must
    be established by current provider/bridge evidence. An unrelated claim
    (the review's ``Inner.C999`` beside a required ``Inner.C001``), a missing
    requirement, an unresolved provider and a passing-but-unrelated boundary
    receipt all fail closed: the callee body is walked normally instead.
    """
    work_packages = owners.get(caller.identity) or set()
    if not work_packages:
        return (), (), [
            (
                f"boundary {boundary_id!r} cannot establish exclusion: caller "
                f"{caller.selector!r} has no owning work package, so there is no manifest "
                "requirement this boundary could discharge"
            )
        ]
    requirements, gaps = _boundary_requirements(
        work_packages, manifests, bridges, bridge_ambiguity, boundary_id
    )
    declared = set(declared_guarantees)
    matching = [
        requirement
        for requirement in requirements
        if requirement.obligation_id in declared
    ]
    if not matching:
        required_ids = sorted({requirement.obligation_id for requirement in requirements})
        return (), (), gaps + [
            (
                f"boundary {boundary_id!r} cannot establish exclusion: it declares "
                f"{sorted(declared) or 'no guarantees'}, but caller {caller.selector!r} in "
                f"{', '.join(sorted(work_packages))} requires "
                f"{required_ids or 'no guarantee at all'}; a passing check receipt cannot "
                "substitute for discharging the caller's actual required guarantee"
            )
        ]
    providers, provider_conflicts = _provider_index(manifests)
    discharges: list[GuaranteeDischarge] = []
    failures: list[str] = list(gaps)
    for requirement in matching:
        if requirement.bridge_id is not None:
            discharge, error = _bridge_discharge(
                workspace, requirement, boundary_id, bridges, bridge_paths
            )
        else:
            discharge, error = _provider_discharge(
                workspace, requirement, providers, provider_conflicts, manifests
            )
        if error is not None:
            failures.append(error)
        if discharge is not None:
            discharges.append(discharge)
    if failures:
        return (), (), [
            f"boundary {boundary_id!r} cannot establish exclusion: "
            + "; ".join(dict.fromkeys(failures))
        ]
    discharged = tuple(sorted({discharge.obligation_id for discharge in discharges}))
    return discharged, tuple(discharges), []


def _validate_boundaries(
    declaration: dict,
    index: ScopeIndex,
    workspace: Path,
    descriptor: dict,
    crate_dirs: list[str],
    build: dict,
    source_digest: str,
    runner,
    *,
    owners: dict[str, set[str]],
    manifests: dict[str, dict],
) -> tuple[list[ValidatedBoundary], list[str]]:
    requested = declaration.get("boundaries") or []
    if not requested:
        return [], []
    contracts, untrusted_contracts = _resolve_boundary_contracts(
        workspace, descriptor, crate_dirs
    )
    bridges, bridge_paths, bridge_ambiguity = _load_bridge_specs(
        workspace, crate_dirs, descriptor
    )
    validated: list[ValidatedBoundary] = []
    unverified: list[str] = []
    for entry in requested:
        if not isinstance(entry, dict):
            raise ScopeError("scope.boundaries entry is not an object")
        boundary_id = entry.get("boundary_id")
        contract = contracts.get(boundary_id)
        if contract is None:
            if boundary_id in untrusted_contracts:
                unverified.append(
                    f"boundary {boundary_id!r} cannot establish exclusion: its contract is not a "
                    "sanctioned, exact-byte-approved declaration -- "
                    + "; ".join(untrusted_contracts[boundary_id])
                )
                continue
            raise ScopeError(
                f"scope boundary {boundary_id!r} does not resolve to a valid, reviewed boundary "
                "contract in one of this cluster's crates"
            )
        callers = resolve_selector(index, entry.get("caller", ""))
        callees = resolve_selector(index, entry.get("callee", ""))
        if len(callers) != 1 or len(callees) != 1:
            raise ScopeError(
                f"scope boundary {boundary_id!r} caller/callee must each resolve to exactly one "
                "concrete Rust item"
            )
        caller, callee = callers[0], callees[0]
        for item, label in ((caller, "caller"), (callee, "callee")):
            role = item.role
            if role is None:
                raise ScopeError(
                    f"scope boundary {boundary_id!r} {label} {item.selector!r} is not a method; "
                    "a boundary contract names a concept method, not a free function"
                )
        for item, side in ((caller, "caller"), (callee, "callee")):
            declared_role = contract.get(side) or {}
            if declared_role.get("concept") != item.owner or declared_role.get("method") != item.name:
                raise ScopeError(
                    f"scope boundary {boundary_id!r} {side} role disagrees with the resolved "
                    f"item {item.selector!r}"
                )
        check = entry.get("check") or {}
        evidence = Path(str(check.get("path") or ""))
        if not str(evidence):
            raise ScopeError(f"scope boundary {boundary_id!r} has no reproducible check evidence")
        evidence_path = evidence if evidence.is_absolute() else workspace / evidence
        if not evidence_path.is_file():
            raise ScopeError(
                f"scope boundary {boundary_id!r} check evidence {evidence_path} does not exist"
            )
        actual = sha256_file(evidence_path)
        if actual != check.get("sha256"):
            raise ScopeError(
                f"scope boundary {boundary_id!r} check evidence {evidence_path} has hash {actual}, "
                f"not the declared {check.get('sha256')!r}"
            )
        command = check.get("command")
        argv = _command_argv(command, f"scope boundary {boundary_id!r} check")
        runner_pin = check.get("runner")
        if (
            not isinstance(runner_pin, dict)
            or not isinstance(runner_pin.get("path"), str)
            or not isinstance(runner_pin.get("sha256"), str)
        ):
            unverified.append(
                f"boundary {boundary_id!r} cannot establish exclusion: its check has no "
                "hash-pinned runner, so command text and a file hash alone were not reproduced"
            )
            continue
        timeout = check.get("timeout_seconds", 600)
        if not isinstance(timeout, int) or not (1 <= timeout <= 3600):
            raise ScopeError(
                f"scope boundary {boundary_id!r} check timeout_seconds must be an integer in 1..3600"
            )
        pin_error = _verify_runner_pin(
            {"runner": runner_pin}, argv, workspace, f"scope boundary {boundary_id!r} check"
        )
        if pin_error is not None:
            unverified.append(
                f"boundary {boundary_id!r} cannot establish exclusion: {pin_error}"
            )
            continue
        completed, error = _run_command(
            argv,
            workspace,
            runner,
            timeout=timeout,
            label=f"scope boundary {boundary_id!r} check",
            env=_scope_env(
                source_digest,
                build,
                LIGATURE_SCOPE_BOUNDARY_ID=boundary_id,
                LIGATURE_SCOPE_CALLER=caller.selector,
                LIGATURE_SCOPE_CALLEE=callee.selector,
            ),
        )
        if completed is None:
            unverified.append(
                f"boundary {boundary_id!r} was not executed, so it cannot establish exclusion: {error}"
            )
            continue
        if completed.returncode != 0:
            unverified.append(
                f"boundary {boundary_id!r} check exited {completed.returncode}, so it cannot "
                f"establish exclusion: {(completed.stderr or '').strip()[:300]}"
            )
            continue
        try:
            executed_receipt = json.loads((completed.stdout or "").strip())
        except json.JSONDecodeError as exc:
            unverified.append(
                f"boundary {boundary_id!r} check did not emit a reproducible JSON receipt: {exc}"
            )
            continue
        try:
            file_receipt = json.loads(evidence_path.read_text())
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            unverified.append(
                f"boundary {boundary_id!r} check evidence is not a readable JSON receipt: {exc}"
            )
            continue
        if canonical_json_digest(executed_receipt) != canonical_json_digest(file_receipt):
            unverified.append(
                f"boundary {boundary_id!r} check output does not reproduce the declared evidence "
                "receipt"
            )
            continue
        receipt_error = _boundary_receipt_error(
            executed_receipt, boundary_id, caller, callee, source_digest, build
        )
        if receipt_error is not None:
            unverified.append(
                f"boundary {boundary_id!r} check receipt is not current: {receipt_error}"
            )
            continue
        declared_guarantees = tuple(
            entry for entry in contract.get("callee_guarantees") or [] if isinstance(entry, str)
        )
        guarantees, discharges, discharge_gaps = _trace_boundary_discharge(
            workspace,
            boundary_id,
            caller,
            declared_guarantees,
            owners,
            manifests,
            bridges,
            bridge_paths,
            bridge_ambiguity,
        )
        if discharge_gaps:
            # A reproducible check receipt establishes that the declared check
            # ran; it says nothing about which obligation the call discharges.
            # Without the caller's actual requirement backed by current
            # provider/bridge evidence, the callee body is walked normally.
            unverified.extend(discharge_gaps)
            continue
        contract_path = _boundary_contract_path(workspace, crate_dirs, boundary_id)
        validated.append(
            ValidatedBoundary(
                boundary_id=boundary_id,
                caller=caller,
                callee=callee,
                guarantees=guarantees,
                declared_guarantees=declared_guarantees,
                discharges=discharges,
                command=(
                    command if isinstance(command, str) else shlex.join([str(part) for part in argv])
                ),
                evidence_path=evidence.as_posix(),
                evidence_sha256=actual,
                contract_path=contract_path.relative_to(workspace).as_posix(),
                contract_sha256=sha256_file(contract_path),
                exit_code=completed.returncode,
                source_digest=source_digest,
            )
        )
    return validated, unverified


# ---------------------------------------------------------------------------
# Call-site walk
# ---------------------------------------------------------------------------


@dataclass
class CallSite:
    caller: RustItem
    target: RustItem | None
    callee_name: str | None
    expression: str
    line: int
    syntax_hash: str
    kind: str  # direct | ambiguous | indirect | external


@dataclass
class ItemAnalysis:
    calls: list[CallSite] = field(default_factory=list)
    uncertainty: list[str] = field(default_factory=list)


def _path_segments(tokens: list[Token], head_index: int) -> tuple[str, ...]:
    segments = [tokens[head_index].text]
    index = head_index
    while index >= 2 and tokens[index - 1].text == "::" and tokens[index - 2].kind == "ident":
        segments.insert(0, tokens[index - 2].text)
        index -= 2
    return tuple(segments)


def _resolve_use_checked(
    index: ScopeIndex, item: RustItem, path: tuple[str, ...]
) -> tuple[list[RustItem], bool]:
    """Resolve a use/path, distinguishing absence from an ambiguous identity."""
    if not path:
        return [], False
    crate = item.package.crate
    normalized = path
    if path[0] in ("crate", "self", "super"):
        relative = _normalize_use_path(path, item.module)
        normalized = (crate, *relative)
    elif path[0] not in index.crates_by_identifier and len(path) > 1:
        # A relative path whose first segment is a local module, not a crate.
        normalized = (crate, *path)
    selector = "::".join(normalized)
    try:
        return resolve_selector(index, selector), False
    except ScopeError as exc:
        message = str(exc)
        return [], "ambiguous" in message or "same-named" in message


def _resolve_bare(
    index: ScopeIndex, item: RustItem, name: str
) -> tuple[list[RustItem], bool]:
    if name in item.uses:
        return _resolve_use_checked(index, item, item.uses[name])
    wildcard = item.uses.get("*")
    if wildcard:
        resolved, ambiguous = _resolve_use_checked(index, item, (*wildcard, name))
        if resolved or ambiguous:
            return resolved, ambiguous
    same_module = [
        candidate
        for candidate in index.items
        if candidate.package.crate == item.package.crate
        and candidate.kind == "free-function"
        and candidate.module == item.module
        and candidate.name == name
    ]
    if same_module:
        return same_module, len(same_module) > 1
    crate_root = [
        candidate
        for candidate in index.items
        if candidate.package.crate == item.package.crate
        and candidate.kind == "free-function"
        and candidate.module == ()
        and candidate.name == name
    ]
    if crate_root:
        return crate_root, len(crate_root) > 1
    anywhere = [
        candidate
        for candidate in index.items
        if candidate.package.crate == item.package.crate
        and candidate.kind == "free-function"
        and candidate.name == name
    ]
    if len(anywhere) == 1:
        return anywhere, False
    return [], len(anywhere) > 1


def _resolve_method(
    index: ScopeIndex, item: RustItem, owner: str | None, method: str
) -> list[RustItem]:
    if owner in (None, "Self", "self"):
        owner = item.owner
    if owner is None:
        return []
    owner_name = owner.split("::")[-1]
    candidates = [
        candidate
        for candidate in index.items
        if candidate.package.crate == item.package.crate
        and candidate.owner == owner_name
        and candidate.name == method
    ]
    if not candidates:
        return []
    same_module = [candidate for candidate in candidates if candidate.module == item.module]
    if len(same_module) == 1:
        return same_module
    return candidates if len(candidates) == 1 else []


def _calls_in_item(index: ScopeIndex, item: RustItem) -> ItemAnalysis:
    analysis = ItemAnalysis()
    tokens = item.tokens
    attributes = attribute_ranges(tokens)
    bindings = _local_bindings(tokens, _span_for(item))
    for i in range(item.start + 1, item.end):
        if tokens[i].text != "(" or _in_ranges(i, attributes):
            continue
        head_index = _walk_back_turbofish(tokens, i - 1)
        if head_index < 0:
            continue
        head = tokens[head_index]
        expression = _expression_text(tokens, head_index, i)
        if tokens[i - 1].text == "!":
            continue
        if head.kind != "ident" or head.text in NON_CALL_IDENTS:
            continue
        previous = tokens[head_index - 1].text if head_index >= 1 else ""
        if previous in ITEM_KEYWORDS:
            continue
        name = head.text

        if previous == "::":
            path = _path_segments(tokens, head_index)
            if not path:
                continue
            ambiguous_use = False
            if path[0] == "Self":
                targets = _resolve_method(index, item, item.owner, name)
            elif len(path) == 2:
                targets = _resolve_method(index, item, path[0], name)
                if not targets:
                    targets, ambiguous_use = _resolve_use_checked(index, item, path)
            else:
                targets, ambiguous_use = _resolve_use_checked(index, item, path)
            if len(targets) == 1:
                analysis.calls.append(
                    CallSite(item, targets[0], targets[0].name, expression, head.line,
                             item.syntax_hash, "direct")
                )
            elif len(targets) > 1 or ambiguous_use:
                analysis.calls.append(
                    CallSite(item, None, name, expression, head.line, item.syntax_hash, "ambiguous")
                )
                detail = (
                    f"{len(targets)} same-named items"
                    if len(targets) > 1
                    else "multiple same-named items across modules or targets"
                )
                analysis.uncertainty.append(
                    f"{item.selector}: call {expression!r} resolves to {detail}"
                )
            else:
                analysis.calls.append(
                    CallSite(item, None, name, expression, head.line, item.syntax_hash, "external")
                )
            continue

        if previous == ".":
            receiver = tokens[head_index - 2] if head_index >= 2 else None
            if receiver is not None and receiver.text in ("self", "Self"):
                targets = _resolve_method(index, item, item.owner, name)
            else:
                targets = []
            if len(targets) == 1:
                analysis.calls.append(
                    CallSite(item, targets[0], targets[0].name, expression, head.line,
                             item.syntax_hash, "direct")
                )
            elif len(targets) > 1:
                analysis.calls.append(
                    CallSite(item, None, name, expression, head.line, item.syntax_hash, "ambiguous")
                )
                analysis.uncertainty.append(
                    f"{item.selector}: receiver method {name!r} is ambiguous"
                )
            else:
                analysis.calls.append(
                    CallSite(item, None, name, expression, head.line, item.syntax_hash, "indirect")
                )
                analysis.uncertainty.append(
                    f"{item.selector}: dynamic/indirect call {expression!r} cannot be bounded "
                    "without compiler-backed analysis"
                )
            continue

        if name in bindings:
            analysis.calls.append(
                CallSite(item, None, name, expression, head.line, item.syntax_hash, "indirect")
            )
            analysis.uncertainty.append(
                f"{item.selector}: call through value {name!r} is an unbounded indirect target"
            )
            continue
        targets, ambiguous_bare = _resolve_bare(index, item, name)
        if len(targets) == 1:
            analysis.calls.append(
                CallSite(item, targets[0], targets[0].name, expression, head.line,
                         item.syntax_hash, "direct")
            )
        elif len(targets) > 1 or ambiguous_bare:
            analysis.calls.append(
                CallSite(item, None, name, expression, head.line, item.syntax_hash, "ambiguous")
            )
            detail = (
                f"{len(targets)} local free functions"
                if len(targets) > 1
                else "multiple same-named items across modules or targets"
            )
            analysis.uncertainty.append(
                f"{item.selector}: call {name!r} matches {detail}"
            )
        else:
            analysis.calls.append(
                CallSite(item, None, name, expression, head.line, item.syntax_hash, "external")
            )

    macro_count = sum(
        1
        for i in range(item.start + 1, item.end)
        if tokens[i].text == "!"
        and tokens[i - 1].kind == "ident"
        and i + 1 < item.end
        and tokens[i + 1].text in {"(", "[", "{"}
        and not _in_ranges(i, attributes)
    )
    if macro_count:
        analysis.uncertainty.append(
            f"{item.selector}: {macro_count} macro invocation(s) may expand to calls absent from "
            "the token stream"
        )
    body_cfg = 0
    for i in range(item.start + 1, item.end):
        if tokens[i].text != "#" or _in_ranges(i, attributes):
            continue
        j = i + 1
        if j < item.end and tokens[j].text == "!":
            j += 1
        if j >= item.end or tokens[j].text != "[":
            continue
        depth = 0
        k = j
        while k < item.end:
            if tokens[k].text == "[":
                depth += 1
            elif tokens[k].text == "]":
                depth -= 1
                if depth == 0:
                    break
            k += 1
        if any(tokens[n].text == "cfg" for n in range(j + 1, k)):
            body_cfg += 1
    if body_cfg:
        analysis.uncertainty.append(
            f"{item.selector}: {body_cfg} cfg-gated body region(s) cannot be fully attributed "
            "by the syntactic walk"
        )
    return analysis


class _Span:
    def __init__(self, item: RustItem):
        self.sig_start = item.sig_start
        self.start = item.start
        self.end = item.end


def _span_for(item: RustItem) -> _Span:
    return _Span(item)


# ---------------------------------------------------------------------------
# Compiler evidence
# ---------------------------------------------------------------------------

_COMPILER_REQUIRED = {
    "schema_version",
    "kind",
    "tool",
    "completeness_claim",
    "supported_call_forms",
    "unsupported_call_forms",
    "unresolved_sites",
    "source",
    "build",
    "covered_items",
}


def _compiler_payload(data: dict) -> dict:
    """The semantic fields a fresh compiler run must reproduce.

    Timestamps, host names, run IDs and other provenance decoration are
    deliberately excluded: they are not the observation. Everything that
    affects an exclusion decision -- tool identity, completeness claim,
    supported/unsupported forms, unresolved count, the covered/reachable sets,
    source binding and build pin -- must match the evidence file byte-for-byte
    after canonicalisation."""
    tool = data.get("tool") if isinstance(data.get("tool"), dict) else {}
    return {
        "schema_version": data.get("schema_version"),
        "kind": data.get("kind"),
        "tool": {
            "name": tool.get("name"),
            "version": tool.get("version"),
            "sha256": tool.get("sha256"),
        },
        "completeness_claim": data.get("completeness_claim"),
        "supported_call_forms": data.get("supported_call_forms"),
        "unsupported_call_forms": data.get("unsupported_call_forms"),
        "unresolved_sites": data.get("unresolved_sites"),
        "covered_items": data.get("covered_items"),
        "reachable_items": data.get("reachable_items") or [],
        "source": data.get("source"),
        "build": data.get("build"),
    }


def _load_compiler_evidence(
    path: Path,
    index: ScopeIndex,
    source_digest: str,
    build: dict,
    crate_dirs: list[str],
    *,
    workspace: Path,
    declaration: dict | None,
    runner,
) -> dict:
    """Load and, when a reviewed declaration exists, reproduce evidence.

    The file alone is an unverified claim: any JSON can name a tool, claim
    soundness and list a coverage set. Exclusion is therefore withheld unless
    the promoted scope declaration pins the producer and executing that
    producer reproduces the exact semantic payload. A file with no declaration
    is still parsed and bound (so a stale or malformed artifact is visible),
    but it is marked ``verified: false`` and can never produce ``outside``."""
    if not path.is_file():
        raise ScopeError(f"compiler evidence {path} does not exist")
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ScopeError(f"compiler evidence {path} is not readable JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ScopeError(f"compiler evidence {path} is not a JSON object")
    missing = sorted(_COMPILER_REQUIRED - set(data))
    if missing:
        raise ScopeError(
            f"compiler evidence {path} is missing {', '.join(missing)}; an evidence file without "
            "these cannot establish exclusion"
        )
    if data.get("schema_version") != "1.0" or data.get("kind") != "compiler-analysis":
        raise ScopeError(
            f"compiler evidence {path} must declare schema_version '1.0' and kind "
            "'compiler-analysis'"
        )
    tool = data.get("tool")
    if not isinstance(tool, dict) or not isinstance(tool.get("name"), str) or not isinstance(tool.get("version"), str):
        raise ScopeError(f"compiler evidence {path} has no tool name/version identity")
    source = data.get("source")
    if not isinstance(source, dict) or source.get("digest") != source_digest:
        raise ScopeError(
            f"compiler evidence {path} is stale: its source digest "
            f"{source.get('digest') if isinstance(source, dict) else None!r} does not match this "
            f"run's {source_digest!r}"
        )
    evidence_build = data.get("build")
    if evidence_build != build:
        raise ScopeError(
            f"compiler evidence {path} was produced for build {evidence_build!r}, but this run's "
            f"pinned build is {build!r}"
        )
    if data.get("completeness_claim") != "sound-for-supported-forms":
        raise ScopeError(
            f"compiler evidence {path} claims {data.get('completeness_claim')!r}; only "
            "'sound-for-supported-forms' can establish exclusion"
        )
    supported = data.get("supported_call_forms")
    if not isinstance(supported, list) or not supported:
        raise ScopeError(f"compiler evidence {path} declares no supported call forms")
    unsupported = data.get("unsupported_call_forms")
    if not isinstance(unsupported, list):
        raise ScopeError(f"compiler evidence {path} has no unsupported_call_forms list")
    unresolved = data.get("unresolved_sites")
    if not isinstance(unresolved, int) or unresolved < 0:
        raise ScopeError(f"compiler evidence {path} has no non-negative unresolved_sites count")
    covered_raw = data.get("covered_items")
    reachable_raw = data.get("reachable_items") or []
    if not isinstance(covered_raw, list) or not isinstance(reachable_raw, list):
        raise ScopeError(f"compiler evidence {path} covered_items/reachable_items must be arrays")
    package_crates = {package.crate for package in index.packages}
    covered = []
    reachable = []
    for selector in covered_raw:
        try:
            items = resolve_selector(index, selector)
        except ScopeError as exc:
            raise ScopeError(f"compiler evidence {path}: {exc}") from exc
        for item in items:
            if item.package.crate not in package_crates:
                raise ScopeError(
                    f"compiler evidence {path} covers {item.selector!r} outside this cluster's "
                    "Cargo packages; a sibling package's evidence cannot establish exclusion here"
                )
            covered.append(item)
    for selector in reachable_raw:
        try:
            items = resolve_selector(index, selector)
        except ScopeError as exc:
            raise ScopeError(f"compiler evidence {path}: {exc}") from exc
        for item in items:
            if item.package.crate not in package_crates:
                raise ScopeError(
                    f"compiler evidence {path} reaches {item.selector!r} outside this cluster's "
                    "Cargo packages"
                )
            reachable.append(item)

    verified = False
    verification_reason = (
        "no reviewed scope.compiler_analysis declaration pins this producer; a self-declared "
        "tool identity, soundness claim and coverage set cannot establish exclusion"
    )
    verification: dict | None = None
    if declaration is not None:
        declared_tool = declaration["tool"]
        problems: list[str] = []
        if tool.get("name") != declared_tool.get("name"):
            problems.append(
                f"tool name {tool.get('name')!r} does not match the declaration's "
                f"{declared_tool.get('name')!r}"
            )
        if tool.get("version") != declared_tool.get("version"):
            problems.append(
                f"tool version {tool.get('version')!r} does not match the declaration's "
                f"{declared_tool.get('version')!r}"
            )
        if tool.get("sha256") != declared_tool.get("sha256"):
            problems.append(
                "the evidence does not pin the declaration's tool sha256"
            )
        if list(supported) != list(declaration.get("supported_call_forms") or []):
            problems.append("supported_call_forms disagree with the reviewed declaration")
        if list(unsupported) != list(declaration.get("unsupported_call_forms") or []):
            problems.append("unsupported_call_forms disagree with the reviewed declaration")
        if problems:
            raise ScopeError(
                f"compiler evidence {path} does not match the reviewed "
                f"scope.compiler_analysis declaration: {'; '.join(problems)}"
            )
        argv = _command_argv(declaration.get("command"), "scope.compiler_analysis")
        pin_error = _verify_runner_pin(
            declaration, argv, workspace, "scope.compiler_analysis"
        )
        if pin_error is not None:
            verification_reason = pin_error
        else:
            timeout = declaration.get("timeout_seconds", 600)
            completed, error = _run_command(
                argv,
                workspace,
                runner,
                timeout=timeout,
                label="compiler analysis",
                env=_scope_env(source_digest, build),
            )
            if completed is None:
                verification_reason = error
            elif completed.returncode != 0:
                verification_reason = (
                    f"compiler analysis command exited {completed.returncode}: "
                    f"{(completed.stderr or '').strip()[:300]}"
                )
            else:
                try:
                    reproduced = json.loads((completed.stdout or "").strip())
                except json.JSONDecodeError as exc:
                    reproduced = None
                    verification_reason = (
                        f"compiler analysis command did not emit JSON evidence: {exc}"
                    )
                if isinstance(reproduced, dict):
                    if canonical_json_digest(_compiler_payload(reproduced)) != canonical_json_digest(
                        _compiler_payload(data)
                    ):
                        verification_reason = (
                            "the declared compiler analysis did not reproduce the evidence "
                            "payload (tool identity, coverage, source or build differs)"
                        )
                    else:
                        verified = True
                        verification_reason = ""
                        verification = {
                            "command": argv,
                            "exit_code": completed.returncode,
                            "stdout_sha256": "sha256:"
                            + hashlib.sha256((completed.stdout or "").encode()).hexdigest(),
                        }
                elif reproduced is not None:
                    verification_reason = "compiler analysis command emitted a non-object JSON document"

    complete = not unsupported and unresolved == 0
    return {
        "path": path,
        "sha256": sha256_file(path),
        "tool": {
            "name": tool["name"],
            "version": tool["version"],
            "sha256": tool.get("sha256"),
        },
        "completeness_claim": data["completeness_claim"],
        "supported_call_forms": list(supported),
        "unsupported_call_forms": list(unsupported),
        "unresolved_sites": unresolved,
        "covered": covered,
        "reachable": reachable,
        "complete": complete,
        "verified": verified,
        "verification": verification,
        "verification_reason": verification_reason,
        "source": source,
        "build": evidence_build,
    }


# ---------------------------------------------------------------------------
# Source binding
# ---------------------------------------------------------------------------


def _resolve_target_cfg(build: dict) -> list[str] | None:
    """Enumerate the pinned target's built-in cfg with the pinned toolchain.

    Only an actually executable toolchain may answer. Falling back to an
    unrelated ambient compiler would silently attribute its cfg to the pin, so
    an unavailable toolchain returns ``None`` and every non-feature cfg stays
    indeterminate instead of being treated as false.
    """
    target = build.get("target")
    toolchain = build.get("toolchain")
    if not isinstance(target, str) or not target or not isinstance(toolchain, str) or not toolchain:
        return None
    if shutil.which("rustup") is None:
        return None
    try:
        completed = subprocess.run(
            ["rustup", "run", toolchain, "rustc", "--print", "cfg", "--target", target],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if completed.returncode != 0:
        return None
    values = []
    for line in completed.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*(?:="[^"]*")?', line):
            return None
        if "=" in line:
            key = line.split("=", 1)[0]
            if key not in _TARGET_CFG_KEYS:
                # debug_assertions, panic and target_feature depend on the
                # selected profile/flags, not just the target triple. They
                # stay unknown rather than becoming a fabricated true value.
                continue
        elif line not in _TARGET_BOOL_CFG:
            continue
        values.append(line)
    return sorted(set(values)) or None


def _effective_build(
    workspace: Path,
    crate_dirs: list[str],
    pinned: dict,
    metadata: dict[str, CargoMetadata] | None = None,
) -> dict:
    """The actual feature/cfg set Cargo selects under the pinned declaration."""
    if metadata is None:
        metadata = _load_cargo_metadata_for_crates(
            workspace, crate_dirs, list(pinned.get("features") or []), pinned["target"]
        )
    features: set[str] = set()
    for crate_metadata in metadata.values():
        features.update(crate_metadata.features)
    cfg = {value for value in (pinned.get("cfg") or []) if isinstance(value, str)}
    resolved_cfg = _resolve_target_cfg(pinned)
    if resolved_cfg is not None:
        cfg.update(resolved_cfg)
    return {
        "target": pinned["target"],
        "features": sorted(features),
        "cfg": sorted(cfg),
        "toolchain": pinned["toolchain"],
    }


_BUILD_INPUT_NAMES = (
    "Cargo.toml",
    "Cargo.lock",
    "build.rs",
    "rust-toolchain",
    "rust-toolchain.toml",
)
_BUILD_INPUT_RELATIVE = (".cargo/config", ".cargo/config.toml")


def _build_input_paths(
    workspace: Path, crate_dir: str, metadata: CargoMetadata
) -> list[Path]:
    workspace = workspace.resolve()
    crate_root = (workspace / crate_dir).resolve()
    roots = {crate_root, workspace}
    if metadata.workspace_root is not None:
        roots.add(metadata.workspace_root)
    paths: set[Path] = set()
    for root in sorted(roots):
        for name in _BUILD_INPUT_NAMES:
            candidate = root / name
            if candidate.is_file():
                paths.add(candidate.resolve())
        for relative in _BUILD_INPUT_RELATIVE:
            candidate = root / relative
            if candidate.is_file():
                paths.add(candidate.resolve())
    for script in metadata.build_scripts:
        if script.is_file():
            paths.add(script)
    return sorted(paths)


def _file_record(workspace: Path, path: Path) -> dict:
    return {
        "path": _display_path(workspace, path),
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
    }


def _source_binding(
    workspace: Path,
    crate_dirs: list[str],
    build: dict,
    metadata: dict[str, CargoMetadata] | None = None,
) -> dict:
    """Hash every input the scope walk actually read.

    Rust source bytes are necessary but not sufficient: the package manifest,
    lockfile, toolchain file, Cargo configuration and build script all change
    the effective target/feature/cfg set without touching a single ``.rs``
    file. The resolved target list and effective feature set are bound too, so
    editing a feature graph or a ``[lib] path`` cannot leave a stored result
    looking current.
    """
    workspace = workspace.resolve()
    if metadata is None:
        metadata = _load_cargo_metadata_for_crates(
            workspace, crate_dirs, list(build.get("features") or []), build["target"]
        )
    crates = []
    for crate_dir in crate_dirs:
        crate_metadata = metadata[crate_dir]
        files = [
            _file_record(workspace, path)
            for path in sorted(
                {
                    path
                    for path, _, _ in _source_entries(
                        workspace, crate_dir, crate_metadata
                    )
                }
            )
        ]
        crates.append(
            {
                "crate_dir": crate_dir,
                "package": crate_metadata.package,
                "features": sorted(crate_metadata.features),
                "targets": [
                    {
                        "kind": target.kind,
                        "name": target.name,
                        "path": _display_path(workspace, target.src_path),
                        "sha256": hashlib.sha256(target.src_path.read_bytes()).hexdigest(),
                    }
                    for target in crate_metadata.targets
                ],
                "build_inputs": [
                    _file_record(workspace, path)
                    for path in _build_input_paths(workspace, crate_dir, crate_metadata)
                ],
                "source_files": files,
            }
        )
    normalized = {
        "scope_source_binding": RESULT_SCHEMA_VERSION,
        "build": {
            "target": build["target"],
            "features": sorted(build["features"]),
            "cfg": sorted(build["cfg"]),
            "toolchain": build["toolchain"],
        },
        "crates": crates,
    }
    encoded = json.dumps(normalized, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return {
        "algorithm": "sha256",
        "digest": "sha256:" + hashlib.sha256(encoded).hexdigest(),
        "file_count": sum(
            len(crate["source_files"]) + len(crate["build_inputs"]) for crate in crates
        ),
    }


# ---------------------------------------------------------------------------
# Computation
# ---------------------------------------------------------------------------


def _load_cluster_profile(workspace: Path, cluster: str) -> tuple[Path, dict]:
    """Load a cluster profile only when its exact declaration is sanctioned.

    ``validate_closure.load_cluster_artifacts`` proves schema and naming, not
    provenance: any schema-valid ``review`` block is indistinguishable on disk
    from one ``approve`` wrote. The scope declaration lives inside this file,
    so trusting it before checking the approval audit trail and an exact-byte
    human ruling would let a hand-authored file declare roots, supporting code,
    boundaries and a compiler producer that no human ever reviewed -- and the
    scope walk would then execute those producers. This is the same pair of
    facts Stage 4.5 requires for a promotion receipt (chainlink #82); a stale
    ruling after an edit is a refusal, never silent reuse of the old approval.
    """
    artifacts = load_cluster_artifacts(workspace)
    entry = artifacts.get(cluster, {}).get("profile")
    if entry is None:
        raise ScopeError(
            f"no valid closure profile for cluster {cluster!r} exists in specs/_closure"
        )
    profile_path, profile = entry
    gaps = _artifact_approval_gaps(workspace, profile_path, profile)
    if gaps:
        workspace = workspace.resolve()
        try:
            display = profile_path.resolve().relative_to(workspace).as_posix()
        except ValueError:
            display = profile_path.as_posix()
        raise ScopeError(
            f"cluster {cluster!r} scope declaration {display} is not sanctioned: "
            + "; ".join(gaps)
            + ". A scope declaration is trusted only after the sanctioned `approve` path records "
            "its review in ci/results/review_log.jsonl and a `ratified` human ruling covers its "
            "exact current bytes in ci/results/human_rulings.jsonl; re-approve and re-rule after "
            "any edit so an earlier approval cannot carry a changed declaration."
        )
    return entry


def _declared_scope(profile: dict) -> dict:
    scope = profile.get("scope")
    if scope is None:
        raise ScopeError(
            f"cluster {profile.get('cluster')!r} has no promoted `scope` declaration; "
            "reachability cannot be inferred from work-package functions alone"
        )
    if not isinstance(scope, dict):
        raise ScopeError(f"cluster {profile.get('cluster')!r} scope declaration is not an object")
    return scope


def _other_profiles(workspace: Path, cluster: str) -> list[tuple[Path, dict]]:
    artifacts = load_cluster_artifacts(workspace)
    others = []
    for name, kinds in artifacts.items():
        if name == cluster:
            continue
        entry = kinds.get("profile")
        if entry is not None:
            others.append(entry)
    return others


def _validate_other_root_conflicts(
    workspace: Path,
    profile: dict,
    scope: dict,
    index: ScopeIndex,
    workspace_manifests: dict[str, dict],
) -> None:
    own_roots: dict[str, RustItem] = {}
    for entry in scope.get("roots") or []:
        for item in resolve_selector(index, entry.get("selector", "")):
            own_roots[item.identity] = item
    verifier = ((profile.get("conditions") or {}).get("owning_verifier"))
    for path, other in _other_profiles(workspace, profile.get("cluster")):
        other_scope = other.get("scope")
        if not isinstance(other_scope, dict):
            continue
        other_verifier = ((other.get("conditions") or {}).get("owning_verifier"))
        for entry in other_scope.get("roots") or []:
            if not isinstance(entry, dict):
                continue
            try:
                items = resolve_selector(index, entry.get("selector", ""))
            except ScopeError:
                continue
            for item in items:
                if item.identity in own_roots and (
                    other.get("cluster") != profile.get("cluster")
                    or other_verifier != verifier
                ):
                    raise ScopeError(
                        f"conflicting proof owners for {item.selector!r}: this cluster "
                        f"{profile.get('cluster')!r} ({verifier}) and {other.get('cluster')!r} "
                        f"({other_verifier}) both declare it as a root"
                    )


def _validate_declaration(
    profile: dict,
    scope: dict,
    index: ScopeIndex,
    owners: dict[str, set[str]],
    workspace_manifests: dict[str, dict],
) -> tuple[list[dict], list[dict]]:
    cluster_packages = {work_package for work_package in profile.get("work_packages") or []}
    roots: list[dict] = []
    seen_roots: dict[str, str] = {}
    for entry in scope.get("roots") or []:
        if not isinstance(entry, dict):
            raise ScopeError("scope.roots entry is not an object")
        selector = entry.get("selector")
        work_package = entry.get("work_package")
        if not isinstance(work_package, str) or not _WP_RE.fullmatch(work_package):
            raise ScopeError(f"scope root {selector!r} has no valid work_package owner")
        if work_package not in cluster_packages:
            raise ScopeError(
                f"scope root {selector!r} declares owner {work_package!r}, which is not a work "
                "package of this cluster"
            )
        items = resolve_selector(index, selector)
        for item in items:
            if item.cfg_state == "disabled":
                raise ScopeError(
                    f"scope root {selector!r} resolves to {item.selector!r}, which is disabled "
                    "under the pinned cfg set"
                )
            if item.cfg_state == "unknown":
                raise ScopeError(
                    f"scope root {selector!r} resolves to {item.selector!r}, whose cfg gate cannot "
                    "be evaluated under the pinned cfg set"
                )
            if item.identity in seen_roots and seen_roots[item.identity] != work_package:
                raise ScopeError(
                    f"scope root {item.selector!r} is declared twice with conflicting owners "
                    f"{seen_roots[item.identity]!r} and {work_package!r}"
                )
            seen_roots[item.identity] = work_package
            declared_owners = owners.get(item.identity) or set()
            if declared_owners != {work_package}:
                raise ScopeError(
                    f"scope root {item.selector!r} has conflicting proof owners: declared "
                    f"{work_package!r}, manifest-derived {', '.join(sorted(declared_owners)) or '(none)'} "
                    "-- a root must resolve to exactly one item owned by exactly one cluster package"
                )
        roots.append(
            {
                "declared": selector,
                "resolved": [item.ref() for item in items],
                "work_packages": [work_package],
            }
        )

    supporting: list[dict] = []
    for entry in scope.get("supporting") or []:
        if not isinstance(entry, dict):
            raise ScopeError("scope.supporting entry is not an object")
        selector = entry.get("selector")
        items = resolve_selector(index, selector)
        requested = entry.get("work_packages") or []
        if not isinstance(requested, list) or any(
            not isinstance(work_package, str) or not _WP_RE.fullmatch(work_package)
            for work_package in requested
        ):
            raise ScopeError(f"scope supporting {selector!r} has an invalid work_packages list")
        for work_package in requested:
            if work_package not in workspace_manifests:
                raise ScopeError(
                    f"scope supporting {selector!r} names work package {work_package!r}, which "
                    "has no schema-valid manifest"
                )
            for item in items:
                if work_package not in (owners.get(item.identity) or set()):
                    raise ScopeError(
                        f"scope supporting {selector!r} declares owner {work_package!r}, but that "
                        f"package's manifest functions do not resolve to {item.selector!r}"
                    )
        for item in items:
            derived = owners.get(item.identity) or set()
            supporting.append(
                {
                    "declared": selector,
                    "resolved": [item.ref()],
                    "work_packages": sorted(requested or derived),
                }
            )
    return roots, supporting


def compute_scope(
    workspace: Path,
    cluster: str,
    *,
    descriptor: dict | None = None,
    compiler_evidence_path: Path | None = None,
    runner=None,
) -> dict:
    """Compute one cluster's fresh scope result, or raise ScopeError.

    Fails closed on every unresolved selector, build disagreement, ambiguous
    identity, stale evidence or absent declaration. The result never claims
    ``outside`` from a missing observation. ``runner`` is the command runner
    used to reproduce reviewed boundary checks and compiler evidence; it
    defaults to :func:`subprocess.run` and exists so tests can exercise the
    trust boundary without invoking real compilers."""
    if runner is None:
        runner = subprocess.run
    workspace = workspace.resolve()
    profile_path, profile = _load_cluster_profile(workspace, cluster)
    scope = _declared_scope(profile)
    workspace_manifests = _load_manifests(workspace)
    if descriptor is None:
        from project_descriptor import load_project_descriptor

        descriptor = load_project_descriptor(workspace / "project-descriptor.json")
    pinned_build = _resolve_build(profile, workspace_manifests)
    extra_selectors = [
        entry.get("selector")
        for entry in (scope.get("roots") or []) + (scope.get("supporting") or [])
        if isinstance(entry, dict)
    ]
    crate_dirs = _crate_dirs_for_cluster(
        profile,
        workspace_manifests,
        descriptor,
        extra_selectors,
        workspace=workspace,
        build=pinned_build,
    )
    metadata = _load_cargo_metadata_for_crates(
        workspace,
        crate_dirs,
        list(pinned_build.get("features") or []),
        pinned_build["target"],
    )
    build = _effective_build(workspace, crate_dirs, pinned_build, metadata)
    index = build_index(workspace, descriptor, crate_dirs, build, metadata)
    owners = _owned_by(workspace_manifests, index)
    _validate_other_root_conflicts(workspace, profile, scope, index, workspace_manifests)
    roots, supporting = _validate_declaration(
        profile, scope, index, owners, workspace_manifests
    )
    binding = _source_binding(workspace, crate_dirs, build, metadata)
    compiler_analysis = _declared_compiler_analysis(scope)
    boundaries, boundary_uncertainty = _validate_boundaries(
        scope,
        index,
        workspace,
        descriptor,
        crate_dirs,
        build,
        binding["digest"],
        runner,
        owners=owners,
        manifests=workspace_manifests,
    )
    compiler = None
    if compiler_evidence_path is not None:
        compiler = _load_compiler_evidence(
            compiler_evidence_path,
            index,
            binding["digest"],
            build,
            crate_dirs,
            workspace=workspace,
            declaration=compiler_analysis,
            runner=runner,
        )

    analyses = {item.identity: _calls_in_item(index, item) for item in index.items}
    by_identity = {item.identity: item for item in index.items}
    root_items = [
        item
        for entry in roots
        for ref in entry["resolved"]
        for item in [by_identity[ref["identity"]]]
    ]
    boundary_map = {
        (boundary.caller.identity, boundary.callee.identity): boundary
        for boundary in boundaries
    }

    reachable: set[str] = {item.identity for item in root_items}
    reachable_from: dict[str, set[str]] = {}
    for item in root_items:
        reachable_from.setdefault(item.identity, set()).add(item.identity)
    uncertainty: list[str] = list(boundary_uncertainty)
    for identity, analysis in analyses.items():
        if identity in reachable:
            uncertainty.extend(analysis.uncertainty)

    frontier = list(reachable)
    boundary_sealed: set[str] = set()
    boundary_by_callee: dict[str, ValidatedBoundary] = {}
    while frontier:
        identity = frontier.pop(0)
        item = by_identity.get(identity)
        if item is None:
            continue
        analysis = analyses.get(identity)
        if analysis is None:
            continue
        for call in analysis.calls:
            target = call.target
            if target is None:
                continue
            boundary = boundary_map.get((item.identity, target.identity))
            if boundary is not None:
                boundary_sealed.add(target.identity)
                boundary_by_callee.setdefault(target.identity, boundary)
                continue
            if target.cfg_state == "disabled":
                continue
            if target.cfg_state == "unknown":
                uncertainty.append(
                    f"{target.selector}: cfg gate cannot be evaluated under the pinned cfg set, "
                    "so its reachability is indeterminate"
                )
                continue
            if target.identity not in reachable:
                reachable.add(target.identity)
                frontier.append(target.identity)
                reachable_from.setdefault(target.identity, set()).update(
                    reachable_from.get(item.identity, {item.identity})
                )
                uncertainty.extend(analyses[target.identity].uncertainty)

    # A boundary seals a body only when that body is not independently
    # reachable. Descendants reached only through a sealed body are outside
    # too, because the sealed body's own contract replaces it.
    sealed_descendants: set[str] = set()
    sealed_by: dict[str, ValidatedBoundary] = {}
    sealed_frontier: list[tuple[str, ValidatedBoundary]] = [
        (identity, boundary_by_callee[identity])
        for identity in sorted(boundary_sealed)
        if identity not in reachable
    ]
    sealed_seen = {identity for identity, _ in sealed_frontier}
    while sealed_frontier:
        identity, sealing_boundary = sealed_frontier.pop()
        sealed_descendants.add(identity)
        sealed_by[identity] = sealing_boundary
        for call in analyses.get(identity, ItemAnalysis()).calls:
            target = call.target
            if target is None:
                continue
            if target.identity not in reachable and target.identity not in sealed_seen:
                sealed_seen.add(target.identity)
                sealed_frontier.append((target.identity, sealing_boundary))

    compiler_reachable: set[str] = set()
    compiler_outside: set[str] = set()
    trusted_compiler = bool(
        compiler is not None and compiler["verified"] and compiler["complete"]
    )
    if compiler is not None:
        if not compiler["verified"]:
            uncertainty.append(
                "compiler evidence was not reproduced by a reviewed, executed analysis "
                f"declaration, so it cannot establish exclusion: {compiler['verification_reason']}"
            )
        elif not compiler["complete"]:
            uncertainty.append(
                "compiler evidence is incomplete (unsupported call forms or unresolved sites), "
                "so it cannot establish exclusion"
            )
    walk_reachable = set(reachable)
    if trusted_compiler:
        compiler_reachable = {item.identity for item in compiler["reachable"]}
        reachable |= compiler_reachable
        covered = {item.identity for item in compiler["covered"]}
        compiler_outside = covered - reachable

    boundary_outside = sealed_descendants - reachable
    # A macro or indirect call in a reachable body could itself reach a
    # boundary callee without going through the declared edge. Unless fresh
    # compiler coverage resolves that uncertainty, a boundary cannot
    # establish the body's absence from the closure.
    if boundary_outside and not trusted_compiler:
        reachable_uncertainty = [
            reason
            for identity in reachable
            for reason in analyses.get(identity, ItemAnalysis()).uncertainty
        ]
        if reachable_uncertainty:
            boundary_outside = set()
            uncertainty.append(
                "boundary exclusion withheld: indirect/macro/cfg uncertainty in a reachable "
                "caller could reach the sealed body without the declared boundary edge"
            )
    caller_records = []
    for item in index.items:
        if item.identity in walk_reachable:
            classification = REACHABLE
            reason = "caller is a declared root or a body reached by walking direct calls from one"
            evidence = {
                "kind": "syntactic-walk",
                "identity": item.syntax_hash,
                "description": f"reachable bodies: {', '.join(sorted(reachable_from.get(item.identity, {item.identity})))}",
            }
        elif item.identity in compiler_reachable:
            classification = REACHABLE
            reason = (
                "a fresh compiler-backed analysis with sound supported-form coverage and zero "
                "unresolved sites reaches this item from the declared roots"
            )
            evidence = {
                "kind": "compiler-analysis",
                "identity": compiler["sha256"],
                "description": f"{compiler['tool']['name']} {compiler['tool']['version']}",
            }
        elif item.identity in boundary_outside:
            boundary = sealed_by.get(item.identity)
            identity_evidence = (
                f"{boundary.boundary_id}:{boundary.evidence_sha256}"
                if boundary is not None
                else "validated-boundary"
            )
            classification = OUTSIDE
            guarantees = boundary.guarantees if boundary is not None else ()
            reason = (
                "reached only through a validated, reviewed boundary whose reproducible check "
                "matches the declared digest, so the callee body is outside this cluster's closure"
                + (
                    f"; the boundary discharges {', '.join(guarantees)}"
                    if guarantees
                    else "; the boundary contract explicitly declares no callee guarantee"
                )
            )
            evidence = {
                "kind": "validated-boundary",
                "identity": identity_evidence,
                "description": "boundary seals the body; its descendants are not part of this closure",
            }
        elif item.identity in compiler_outside:
            classification = OUTSIDE
            reason = (
                "a fresh compiler-backed analysis with sound supported-form coverage and zero "
                "unresolved sites covers this item and does not reach it from the declared roots"
            )
            evidence = {
                "kind": "compiler-analysis",
                "identity": compiler["sha256"],
                "description": f"{compiler['tool']['name']} {compiler['tool']['version']}",
            }
        else:
            classification = INDETERMINATE
            reason = (
                "the caller is not reachable by the syntactic walk, and no fresh compiler-backed "
                "coverage or validated boundary establishes that the closure cannot reach it"
            )
            evidence = {
                "kind": "syntactic-walk",
                "identity": item.syntax_hash,
                "description": "absence of an observed path is not absence of a path",
            }
        record = {
            "item": item.ref(),
            "classification": classification,
            "reason": reason,
            "evidence": evidence,
        }
        if item.identity in reachable_from:
            record["reachable_from"] = sorted(reachable_from[item.identity])
        caller_records.append(record)

    site_records = []
    for item in index.items:
        caller_record = next(
            (record for record in caller_records if record["item"]["identity"] == item.identity),
            None,
        )
        if caller_record is None:
            continue
        for call in analyses[item.identity].calls:
            site_key = canonical_json_digest(
                {"caller": item.identity, "line": call.line, "expression": call.expression}
            )
            site_records.append(
                {
                    "site_id": "SITE-" + site_key.removeprefix("sha256:")[:12],
                    "caller": item.ref(),
                    "callee": call.target.ref() if call.target is not None else None,
                    "callee_name": call.callee_name,
                    "expression": call.expression,
                    "source": {
                        "path": item.source_path,
                        "symbol": item.symbol,
                        "line": call.line,
                        "syntax_hash": call.syntax_hash,
                    },
                    "classification": caller_record["classification"],
                    "reason": caller_record["reason"],
                    "evidence": caller_record["evidence"],
                }
            )
    site_records.sort(key=lambda record: (record["source"]["path"], record["source"]["line"], record["site_id"]))

    boundary_records = [
        {
            "boundary_id": boundary.boundary_id,
            "caller": boundary.caller.ref(),
            "callee": boundary.callee.ref(),
            "guarantees": list(boundary.guarantees),
            "declared_guarantees": list(boundary.declared_guarantees),
            "discharge": [discharge.record() for discharge in boundary.discharges],
            "contract": {
                "path": boundary.contract_path,
                "sha256": boundary.contract_sha256,
            },
            "check": {
                "command": boundary.command,
                "path": boundary.evidence_path,
                "sha256": boundary.evidence_sha256,
                "exit_code": boundary.exit_code,
                "source_digest": boundary.source_digest,
            },
        }
        for boundary in boundaries
    ]
    compiler_record = None
    if compiler is not None:
        compiler_tool = {"name": compiler["tool"]["name"], "version": compiler["tool"]["version"]}
        if isinstance(compiler["tool"].get("sha256"), str):
            compiler_tool["sha256"] = compiler["tool"]["sha256"]
        compiler_record = {
            "path": _display_path(workspace, compiler["path"]),
            "sha256": compiler["sha256"],
            "tool": compiler_tool,
            "completeness_claim": compiler["completeness_claim"],
            "supported_call_forms": compiler["supported_call_forms"],
            "unsupported_call_forms": compiler["unsupported_call_forms"],
            "unresolved_sites": compiler["unresolved_sites"],
            "covered": [item.ref() for item in compiler["covered"]],
            "reachable": [item.ref() for item in compiler["reachable"]],
            "source": compiler["source"],
            "build": compiler["build"],
            "verified": compiler["verified"],
        }
        if compiler["verification"] is not None:
            compiler_record["verification"] = compiler["verification"]
        if compiler["verification_reason"]:
            compiler_record["verification_reason"] = compiler["verification_reason"]

    def counts(records: list[dict]) -> dict:
        return {
            classification: sum(
                1 for record in records if record["classification"] == classification
            )
            for classification in CLASSIFICATIONS
        }

    result = {
        "schema_version": RESULT_SCHEMA_VERSION,
        "cluster": cluster,
        "binding": {
            "manifests": sorted(
                (
                    {
                        "work_package": work_package,
                        "path": f"ci/manifest/{work_package}.json",
                        "sha256": sha256_file(workspace / "ci" / "manifest" / f"{work_package}.json"),
                    }
                    for work_package in profile.get("work_packages") or []
                ),
                key=lambda entry: entry["work_package"],
            ),
            "declaration": {
                "path": (
                    profile_path.relative_to(workspace).as_posix()
                    if profile_path.is_relative_to(workspace)
                    else profile_path.as_posix()
                ),
                "sha256": sha256_file(profile_path),
                "digest": declaration_digest(profile),
            },
            "build": build,
            "source": binding,
        },
        "extractor": {
            "name": EXTRACTOR_NAME,
            "version": EXTRACTOR_VERSION,
            "backing": EXTRACTOR_BACKING,
            "completeness_claim": COMPLETENESS_CLAIM,
        },
        "packages": [
            {
                "crate_dir": package.crate_dir,
                "package": package.package,
                "target": {"kind": package.target_kind, "name": package.target_name},
            }
            for package in index.packages
        ],
        "roots": roots,
        "supporting": supporting,
        "boundaries": boundary_records,
        "compiler_evidence": compiler_record,
        "callers": caller_records,
        "sites": site_records,
        "uncertainty": sorted(set(uncertainty)),
        "summary": {"callers": counts(caller_records), "sites": counts(site_records)},
    }
    validate_result_data(result)
    return result


# ---------------------------------------------------------------------------
# Result validation / staleness
# ---------------------------------------------------------------------------


@dataclass
class Finding:
    gate: str
    path: Path
    reason: str
    severity: str = "error"

    def __str__(self) -> str:
        return f"[{self.gate}/{self.severity}] {self.path}: {self.reason}"


def _result_validator():
    schema = json.loads(resources.resource_path("docs", "scope-result-schema.json").read_text())
    return make_validator(schema)


def validate_result_data(result: dict) -> None:
    errors = list(_result_validator().iter_errors(result))
    if errors:
        raise ScopeError(
            "scope result does not satisfy docs/scope-result-schema.json: "
            + "; ".join(error.message for error in errors[:5])
        )


def validate_scope_result(
    workspace: Path,
    cluster: str,
    result_path: Path | None = None,
    *,
    descriptor: dict | None = None,
    runner=None,
) -> list[Finding]:
    """Re-open a stored result and fail closed on any stale or altered output.

    A matching input binding is necessary but not sufficient: hashes of the
    inputs cannot authenticate the classifications, reason strings, site set,
    per-class counts or completeness of the observation derived from them. The
    validator therefore recomputes the walk from the same declaration, source,
    build, manifests and evidence, and refuses a stored result that differs in
    any field. A modified classification, a deleted caller or site, a forged
    summary or a dropped binding entry is a finding rather than a fresh-looking
    result. ``runner`` is forwarded to the recomputation so reviewed evidence
    checks are re-executed the same way."""
    if runner is None:
        runner = subprocess.run
    workspace = workspace.resolve()
    result_path = result_path or result_path_for(workspace, cluster)
    path = result_path
    findings: list[Finding] = []
    try:
        result = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        return [Finding("scope", path, f"result is not readable JSON: {exc}")]
    try:
        validate_result_data(result)
    except ScopeError as exc:
        return [Finding("scope", path, str(exc))]
    if result.get("cluster") != cluster:
        findings.append(
            Finding("scope", path, f"result declares cluster {result.get('cluster')!r}, not {cluster!r}")
        )
    try:
        profile_path, profile = _load_cluster_profile(workspace, cluster)
    except ScopeError as exc:
        return findings + [Finding("scope", path, str(exc))]
    binding = result.get("binding") or {}
    declaration = binding.get("declaration") or {}
    if declaration.get("digest") != declaration_digest(profile):
        findings.append(
            Finding("scope", path, "stale declaration binding: the promoted scope declaration changed")
        )
    if declaration.get("sha256") != sha256_file(profile_path):
        findings.append(
            Finding("scope", path, "stale declaration bytes: the closure profile file changed")
        )
    workspace_manifests = _load_manifests(workspace)
    try:
        pinned_build = _resolve_build(profile, workspace_manifests)
    except ScopeError as exc:
        return findings + [Finding("scope", path, str(exc))]
    if descriptor is None:
        from project_descriptor import load_project_descriptor

        try:
            descriptor = load_project_descriptor(workspace / "project-descriptor.json")
        except Exception as exc:  # noqa: BLE001 -- descriptor errors become scope findings
            return findings + [Finding("scope", path, f"cannot load project descriptor: {exc}")]
    try:
        scope_block = profile.get("scope") if isinstance(profile.get("scope"), dict) else {}
        extra_selectors = [
            entry.get("selector")
            for entry in (scope_block.get("roots") or []) + (scope_block.get("supporting") or [])
            if isinstance(entry, dict)
        ]
        crate_dirs = _crate_dirs_for_cluster(
            profile,
            workspace_manifests,
            descriptor,
            extra_selectors,
            workspace=workspace,
            build=pinned_build,
        )
        metadata = _load_cargo_metadata_for_crates(
            workspace,
            crate_dirs,
            list(pinned_build.get("features") or []),
            pinned_build["target"],
        )
        build = _effective_build(workspace, crate_dirs, pinned_build, metadata)
    except ScopeError as exc:
        return findings + [Finding("scope", path, str(exc))]
    if binding.get("build") != build:
        findings.append(
            Finding(
                "scope", path,
                f"stale build binding: result was computed for {binding.get('build')!r}, current "
                f"effective build is {build!r}",
            )
        )
    current_source = _source_binding(workspace, crate_dirs, build, metadata)
    if binding.get("source") != current_source:
        findings.append(
            Finding(
                "scope", path,
                "stale source binding: the scanned Rust sources, Cargo manifest/lock/toolchain/"
                "configuration/build-script input, target list or resolved feature graph changed",
            )
        )
    for record in binding.get("manifests") or []:
        manifest_path = _evidence_path(workspace, record.get("path"))
        if not manifest_path.is_file():
            findings.append(Finding("scope", manifest_path, "bound work-package manifest no longer exists"))
        elif sha256_file(manifest_path) != record.get("sha256"):
            findings.append(
                Finding("scope", manifest_path, "stale manifest binding: work-package ownership changed")
            )
    for boundary in result.get("boundaries") or []:
        contract = boundary.get("contract") or {}
        contract_path = _evidence_path(workspace, contract.get("path"))
        if not contract_path.is_file():
            findings.append(
                Finding(
                    "scope", contract_path,
                    f"boundary {boundary.get('boundary_id')!r} contract no longer exists",
                )
            )
        elif sha256_file(contract_path) != contract.get("sha256"):
            findings.append(
                Finding(
                    "scope", contract_path,
                    f"boundary {boundary.get('boundary_id')!r} contract changed after the result",
                )
            )
    compiler = result.get("compiler_evidence")
    if compiler is not None:
        evidence_path = _evidence_path(workspace, compiler.get("path"))
        if not evidence_path.is_file():
            findings.append(
                Finding("scope", evidence_path, f"compiler evidence {evidence_path} no longer exists")
            )
        elif sha256_file(evidence_path) != compiler.get("sha256"):
            findings.append(
                Finding("scope", evidence_path, f"compiler evidence {evidence_path} changed after the result")
            )
    for boundary in result.get("boundaries") or []:
        check = boundary.get("check") or {}
        evidence_path = _evidence_path(workspace, check.get("path"))
        if not evidence_path.is_file():
            findings.append(
                Finding(
                    "scope", evidence_path,
                    f"boundary {boundary.get('boundary_id')!r} check evidence {evidence_path} no longer exists",
                )
            )
        elif sha256_file(evidence_path) != check.get("sha256"):
            findings.append(
                Finding(
                    "scope", evidence_path,
                    f"boundary {boundary.get('boundary_id')!r} check evidence changed after the result",
                )
            )
        for discharge in boundary.get("discharge") or []:
            evidence = discharge.get("evidence") or {}
            guarantee_path = _evidence_path(workspace, evidence.get("path"))
            if not guarantee_path.is_file():
                findings.append(
                    Finding(
                        "scope", guarantee_path,
                        f"boundary {boundary.get('boundary_id')!r} guarantee evidence "
                        f"{guarantee_path} for {discharge.get('obligation_id')!r} no longer exists",
                    )
                )
            elif sha256_file(guarantee_path) != evidence.get("sha256"):
                findings.append(
                    Finding(
                        "scope", guarantee_path,
                        f"boundary {boundary.get('boundary_id')!r} guarantee evidence for "
                        f"{discharge.get('obligation_id')!r} changed after the result",
                    )
                )
            declaration = discharge.get("declaration") or {}
            if declaration:
                declaration_path = _evidence_path(workspace, declaration.get("path"))
                if not declaration_path.is_file():
                    findings.append(
                        Finding(
                            "scope", declaration_path,
                            f"boundary {boundary.get('boundary_id')!r} guarantee declaration "
                            f"{declaration_path} for {discharge.get('obligation_id')!r} no "
                            "longer exists",
                        )
                    )
                elif sha256_file(declaration_path) != declaration.get("sha256"):
                    findings.append(
                        Finding(
                            "scope", declaration_path,
                            f"boundary {boundary.get('boundary_id')!r} guarantee declaration for "
                            f"{discharge.get('obligation_id')!r} changed after the result",
                        )
                    )

    compiler_evidence_path = None
    if compiler is not None and compiler.get("path"):
        compiler_evidence_path = _evidence_path(workspace, compiler.get("path"))
    if findings:
        # The binding is already known stale/invalid. Recomputing would only
        # re-execute reviewed checks against inputs the stored result never
        # described; the findings here already refuse it.
        return findings
    try:
        fresh = compute_scope(
            workspace,
            cluster,
            descriptor=descriptor,
            compiler_evidence_path=compiler_evidence_path,
            runner=runner,
        )
    except ScopeError as exc:
        findings.append(
            Finding(
                "scope", path,
                f"the stored result cannot be reproduced from the current inputs: {exc}",
            )
        )
        return findings
    if canonical_json_digest(result) != canonical_json_digest(fresh):
        findings.append(
            Finding(
                "scope", path,
                "stored scope result does not match a fresh recomputation: a classification, "
                "reason, evidence identity, caller/site set, summary count or binding field was "
                "altered after the walk",
            )
        )
    return findings


def write_scope_result(
    workspace: Path, cluster: str, result: dict, out_path: Path | None = None
) -> Path:
    from atomic_write import write_atomically

    path = out_path or result_path_for(workspace, cluster)
    write_atomically(path, json.dumps(result, indent=2, sort_keys=False) + "\n")
    return path


def main(argv: list[str]) -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--workspace", type=Path, default=Path("."))
    parser.add_argument("--cluster", required=True)
    parser.add_argument("--descriptor", type=Path, default=None)
    parser.add_argument("--compiler-evidence", type=Path, default=None)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args(argv)
    workspace = args.workspace.resolve()
    descriptor = None
    if args.descriptor is not None:
        from project_descriptor import load_project_descriptor

        descriptor = load_project_descriptor(args.descriptor)
    if args.check:
        findings = validate_scope_result(
            workspace, args.cluster, args.out, descriptor=descriptor
        )
        if findings:
            for finding in findings:
                print(f"FAIL: {finding}")
            return 1
        print(f"OK: scope result for {args.cluster} is fresh and internally consistent")
        return 0
    try:
        result = compute_scope(
            workspace,
            args.cluster,
            descriptor=descriptor,
            compiler_evidence_path=args.compiler_evidence,
        )
    except ScopeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    path = write_scope_result(workspace, args.cluster, result, args.out)
    print(
        f"wrote {path}: {result['summary']['sites']['reachable']} reachable, "
        f"{result['summary']['sites']['outside']} outside, "
        f"{result['summary']['sites']['indeterminate']} indeterminate site(s)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
