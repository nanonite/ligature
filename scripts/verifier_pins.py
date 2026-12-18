#!/usr/bin/env python3
"""Pin and enforce the exact supported verifier versions (chainlink #245).

The versioned tested-verifier compatibility matrix is the single source of
truth for *which* verifier versions Ligature supports.  This module turns
that data into an enforcement surface:

* it derives the supported table from the matrix's tested, selectable
  entries (no second hand-maintained list);
* it discovers the verifiers a project actually uses -- a
  ``verifier_backends`` entry, a ``toolchains[]`` selection, or a
  work-package manifest harness -- so a project that does not use Verus is
  never blocked for lacking ``cargo-verus``;
* it probes the installed executable's own reported version and compares it
  exactly against a supported entry (and, when the matrix declares one, its
  binary SHA-256);
* it refuses to guess: an unreadable/unavailable probe is a finding, never
  a crash and never an assumed pass.

The table only moves forward with a Ligature release.  There is no
downgrade path here or anywhere else: a project must upgrade to a newer
supported pin, and an older installed verifier is unsupported, not
"compatible enough".
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass, replace
from pathlib import Path

import verifier_matrix
from bridge_harness import verifier_for_manifest_harness
from verus_binary import resolve_verus_binary

VERIFIERS = ("creusot", "kani", "verus")

# The executable cargo would dispatch to for each plugin.  The Creusot
# plugin answers its ``version`` subcommand (cargo-creusot rejects
# ``--version``); Kani and Verus answer ``--version``.
_EXECUTABLE_NAMES = {
    "creusot": ("cargo-creusot",),
    "kani": ("cargo-kani", "kani"),
    "verus": ("verus",),
}

_CREUSOT_VERSION_RE = re.compile(r"(?m)^cargo-creusot[ \t]+(\S+)[ \t\r]*$")
# Kani's ``--version`` output has two shapes in the wild: the release banner
# ``Kani Rust Verifier 0.68.0 (cargo plugin)`` (with an optional build id
# before the plugin tag) and the legacy ``cargo-kani 0.68.0`` / standalone
# ``kani 0.68.0`` line. The CBMC line that follows the banner is not a Kani
# version and must not be mistaken for one.
_KANI_VERSION_RE = re.compile(
    r"(?m)^(?:cargo-kani|kani)[ \t]+(\S+)[ \t\r]*$"
    r"|^(?:Kani Rust Verifier)[ \t]+(\S+)(?:[ \t]+\([^)\r\n]*\))*[ \t\r]*$"
)
#: Shared with configure-crate so both probes accept the same banner shapes.
KANI_VERSION_RE = _KANI_VERSION_RE
_VERSION_TOKEN_RE = re.compile(
    r"^[0-9]+(?:\.[0-9]+){1,4}(?:[-+.][0-9A-Za-z._+-]+)?$"
)

ABSENT = "absent"
UNSUPPORTED = "unsupported"
BINARY_MISMATCH = "binary-mismatch"
UNAVAILABLE = "version-unavailable"
SUPPORTED = "supported"

PROBLEM_ABSENT = "verifier-version-unsupported"
PROBLEM_UNSUPPORTED = "verifier-version-unsupported"
PROBLEM_BINARY = "verifier-binary-unsupported"
PROBLEM_UNAVAILABLE = "verifier-version-unavailable"


@dataclass(frozen=True)
class SupportedPin:
    """One exact verifier version the running Ligature supports."""

    verifier: str
    version: str
    matrix_entry: str
    binary_sha256: str | None = None


@dataclass(frozen=True)
class Observation:
    """What was observed for one used verifier, and whether it is acceptable."""

    verifier: str
    state: str
    message: str
    executable: str | None = None
    observed_version: str | None = None
    binary_sha256: str | None = None
    required_versions: tuple[str, ...] = ()
    required_entries: tuple[str, ...] = ()
    sources: tuple[str, ...] = ()
    code: str | None = None
    # An absent verifier is blocking when the project explicitly declares a
    # verifier surface (a backend or toolchain selection, or any used
    # verifier does). A manifest-only fixture with no local verifier keeps
    # that absence visible here but does not invent an install requirement.
    enforced: bool = True

    @property
    def ok(self) -> bool:
        return self.state == SUPPORTED


def _matrix(matrix: dict | None) -> dict:
    return matrix if matrix is not None else verifier_matrix.load_matrix()


def _pin_from_entry(verifier: str, entry: dict, primary: dict) -> SupportedPin | None:
    version = primary.get("version")
    if not isinstance(version, str) or not version:
        return None
    binary_sha256 = entry.get("binary_sha256")
    if not isinstance(binary_sha256, str):
        binary_sha256 = primary.get("binary_sha256")
    return SupportedPin(
        verifier=verifier,
        version=version,
        matrix_entry=str(entry["id"]),
        binary_sha256=binary_sha256 if isinstance(binary_sha256, str) else None,
    )


def supported_pins(matrix: dict | None = None) -> dict[str, list[SupportedPin]]:
    """The supported-version table, derived from the compatibility matrix.

    Only a tested, selectable entry is supported.  The unverified declared
    shell in the matrix is deliberately not supported, and an entry's
    optional ``binary_sha256`` is carried when present -- never required.
    """
    document = _matrix(matrix)
    table: dict[str, list[SupportedPin]] = {verifier: [] for verifier in VERIFIERS}
    for entry in document["entries"]:
        if entry.get("status") != "tested" or not entry.get("selectable"):
            continue
        verifier = entry.get("verifier")
        primary = (entry.get("toolchain") or {}).get("primary") or {}
        if verifier not in table:
            continue
        pin = _pin_from_entry(verifier, entry, primary)
        if pin is not None:
            table[verifier].append(pin)
    for pins in table.values():
        pins.sort(key=lambda pin: (pin.version, pin.matrix_entry))
    return table


def supported_version_table(matrix: dict | None = None) -> dict[str, list[str]]:
    """JSON-safe ``{verifier: [exact version, ...]}`` for doctor/version output."""
    return {
        verifier: sorted({pin.version for pin in pins})
        for verifier, pins in supported_pins(matrix).items()
    }


def verifier_for_harness(harness: object) -> str | None:
    """Map a work-package harness declaration to a verifier, else None.

    Uses ``bridge_harness.verifier_for_manifest_harness`` so this module and
    the bridge compiler cannot drift apart on what a harness name means."""
    if not isinstance(harness, str):
        return None
    verifier = verifier_for_manifest_harness(harness)
    return verifier if verifier in VERIFIERS else None


def used_verifiers(
    workspace: Path, descriptor: dict | None
) -> dict[str, tuple[str, ...]]:
    """The verifiers this project actually uses, with the declaring sources.

    A project is not required to install a verifier it never declares.  The
    three declaration surfaces are the descriptor's ``verifier_backends``,
    its ``toolchains[]`` selections, and work-package manifest harnesses.
    Malformed or unrelated files are ignored here; they are reported by the
    validators that own them, not turned into a version-probe crash.
    """
    workspace = Path(workspace)
    found: dict[str, list[str]] = {verifier: [] for verifier in VERIFIERS}

    if isinstance(descriptor, dict):
        backends = descriptor.get("verifier_backends")
        if isinstance(backends, dict):
            for verifier in VERIFIERS:
                backend = backends.get(verifier)
                if (
                    isinstance(backend, dict)
                    and isinstance(backend.get("command"), str)
                    and backend["command"].strip()
                ):
                    found[verifier].append("verifier_backends")
        selections = descriptor.get("toolchains")
        if isinstance(selections, list):
            for selection in selections:
                if not isinstance(selection, dict):
                    continue
                verifier = selection.get("verifier")
                if verifier in found:
                    root = selection.get("project_root")
                    found[verifier].append(
                        f"toolchains[{root}]" if isinstance(root, str) else "toolchains"
                    )

    manifest_dir = workspace / "ci" / "manifest"
    if manifest_dir.is_dir():
        for path in sorted(manifest_dir.glob("*.json")):
            if path.name == "installation.json":
                continue
            try:
                document = json.loads(path.read_text())
            except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                continue
            if not isinstance(document, dict):
                continue
            definition = document.get("definition_of_done")
            if not isinstance(definition, dict):
                continue
            for field_name in (
                "provided_guarantees",
                "required_preconditions_to_establish",
            ):
                entries = definition.get(field_name)
                if not isinstance(entries, list):
                    continue
                for entry in entries:
                    if not isinstance(entry, dict):
                        continue
                    verifier = verifier_for_harness(entry.get("harness"))
                    if verifier is not None:
                        source = f"manifest:{path.name}"
                        if source not in found[verifier]:
                            found[verifier].append(source)

    return {verifier: tuple(sources) for verifier, sources in found.items() if sources}


def selected_pins(
    workspace: Path, descriptor: dict | None, matrix: dict | None = None
) -> dict[str, list[SupportedPin]]:
    """Exact pins a descriptor's ``toolchains[]`` selections add per verifier.

    A selection is stricter than "any supported version": the project has
    already named the matrix entry it reviewed, so that entry's version is
    the required one.  An invalid or unknown selection is left to
    ``toolchain check`` / ``doctor`` to report, not probed as a version.
    """
    pins: dict[str, list[SupportedPin]] = {verifier: [] for verifier in VERIFIERS}
    if not isinstance(descriptor, dict):
        return pins
    selections = descriptor.get("toolchains")
    if not isinstance(selections, list):
        return pins
    by_id = verifier_matrix.entries_by_id(_matrix(matrix))
    for selection in selections:
        if not isinstance(selection, dict):
            continue
        verifier = selection.get("verifier")
        entry = by_id.get(str(selection.get("matrix_entry")))
        if verifier not in pins or not isinstance(entry, dict):
            continue
        if entry.get("verifier") != verifier:
            continue
        if entry.get("status") != "tested" or not entry.get("selectable"):
            continue
        primary = (entry.get("toolchain") or {}).get("primary") or {}
        pin = _pin_from_entry(verifier, entry, primary)
        if pin is not None:
            pins[verifier].append(pin)
    return {verifier: value for verifier, value in pins.items() if value}


def normalize_version(verifier: str, text: object) -> str | None:
    """Reduce a reported version string to the exact matrix version token."""
    if not isinstance(text, str) or not text.strip():
        return None
    stripped = text.strip()
    if verifier == "creusot":
        match = _CREUSOT_VERSION_RE.search(stripped)
        if match is not None:
            return match.group(1)
    if verifier == "kani":
        match = _KANI_VERSION_RE.search(stripped)
        if match is not None:
            return match.group(1) or match.group(2)
    if verifier == "verus":
        # ``verus --version --output-json`` is parsed separately; a plain
        # ``verus 0.2026.12.06.d8ac11a`` line is also accepted here.
        match = re.search(r"(?m)^(?:verus\s+)?(\S+)\s*$", stripped)
        if match is not None and _VERSION_TOKEN_RE.match(match.group(1)):
            return match.group(1)
        try:
            document = json.loads(stripped)
        except (json.JSONDecodeError, TypeError):
            document = None
        if isinstance(document, dict):
            version = _document_version(document)
            if version is not None:
                return version
    if _VERSION_TOKEN_RE.match(stripped):
        return stripped
    return None


def _document_version(document: dict) -> str | None:
    lowered = {
        str(key).lower().replace("_", "").replace("-", ""): value
        for key, value in document.items()
    }
    for key in ("version", "verusversion"):
        value = lowered.get(key)
        if isinstance(value, str) and value:
            return value
    nested = lowered.get("verus")
    if isinstance(nested, dict):
        nested_lowered = {
            str(key).lower().replace("_", "").replace("-", ""): value
            for key, value in nested.items()
        }
        value = nested_lowered.get("version")
        if isinstance(value, str) and value:
            return value
    return None


def _sha256_file(path: Path) -> str | None:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1 << 20), b""):
                digest.update(chunk)
    except OSError:
        return None
    return "sha256:" + digest.hexdigest()


def _backend_command(descriptor: dict | None, verifier: str) -> str | None:
    if not isinstance(descriptor, dict):
        return None
    backends = descriptor.get("verifier_backends")
    if not isinstance(backends, dict):
        return None
    backend = backends.get(verifier)
    if not isinstance(backend, dict):
        return None
    command = backend.get("command")
    return command if isinstance(command, str) else None


def _word_is_executable(word: str, workspace: Path) -> Path | None:
    candidate = Path(word)
    if candidate.name not in {name for names in _EXECUTABLE_NAMES.values() for name in names}:
        return None
    if candidate.is_absolute():
        path = candidate
    elif "/" in word:
        path = workspace / candidate
    else:
        found = shutil.which(word)
        if found is None:
            return None
        path = Path(found)
    if path.is_file() and os.access(path, os.X_OK):
        return path.resolve()
    return None


def _executable(
    verifier: str,
    workspace: Path,
    descriptor: dict | None,
    matrix: dict | None = None,
) -> Path | None:
    """Resolve the installed executable whose version is authoritative.

    A declared ``verifier_backends.<verifier>.command`` word wins, then the
    plugin name on ``PATH``.  For Creusot the selected matrix wrapper is a
    last resort, so a project that has not activated the wrapper still gets
    its exact store identity checked instead of a spurious "absent".
    """
    if verifier == "verus":
        return resolve_verus_binary(workspace, descriptor)
    command = _backend_command(descriptor, verifier)
    if command is not None:
        try:
            words = shlex.split(command)
        except ValueError:
            words = []
        declared_name_seen = False
        for word in words:
            candidate = Path(word)
            if candidate.name in _EXECUTABLE_NAMES[verifier]:
                declared_name_seen = True
            path = _word_is_executable(word, workspace)
            if path is not None:
                return path
        if declared_name_seen:
            # The descriptor named a verifier executable that does not
            # resolve. Do not silently substitute a different one from PATH:
            # that would hide the exact pin the project declared.
            return None
    for name in _EXECUTABLE_NAMES[verifier]:
        found = shutil.which(name)
        if found is not None:
            path = Path(found)
            if path.is_file() and os.access(path, os.X_OK):
                return path.resolve()
    if verifier == "creusot":
        # Only when a selection names a Creusot wrapper; this mirrors the
        # existing configure-crate fallback without inventing a binary.
        for pin in selected_pins(workspace, descriptor, matrix).get("creusot", []):
            entry = verifier_matrix.entries_by_id(_matrix(matrix)).get(pin.matrix_entry) or {}
            wrapper = ((entry.get("nix") or {}).get("store") or {}).get("wrapper") or {}
            raw = wrapper.get("path")
            if not isinstance(raw, str):
                continue
            candidate = Path(raw) / "bin" / "cargo-creusot"
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return candidate.resolve()
    return None


def _probe_output(verifier: str, executable: Path, workspace: Path) -> tuple[int, str]:
    argv = [str(executable), "--version"]
    if verifier == "creusot":
        argv = [str(executable), "creusot", "version"]
    elif verifier == "verus":
        argv = [str(executable), "--version", "--output-json"]
    try:
        result = subprocess.run(
            argv,
            cwd=workspace,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except FileNotFoundError:
        return 127, ""
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 126, str(exc)
    output = (result.stdout or "") + (result.stderr or "")
    if verifier == "verus" and result.returncode != 0:
        # Older wrappers reject --output-json; a plain version line still
        # identifies the build.
        try:
            fallback = subprocess.run(
                [str(executable), "--version"],
                cwd=workspace,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return result.returncode, output
        return fallback.returncode, (fallback.stdout or "") + (fallback.stderr or "")
    return result.returncode, output


def _reported_version(verifier: str, output: str) -> str | None:
    if verifier == "creusot":
        match = _CREUSOT_VERSION_RE.search(output)
        if match is not None:
            return match.group(1)
    if verifier == "kani":
        match = _KANI_VERSION_RE.search(output)
        if match is not None:
            return match.group(1) or match.group(2)
    if verifier == "verus":
        try:
            document = json.loads(output.strip())
        except (json.JSONDecodeError, TypeError):
            document = None
        if isinstance(document, dict):
            version = _document_version(document)
            if version is not None:
                return version
        for line in output.splitlines():
            key, separator, value = line.partition(":")
            if separator and key.strip().lower() in {"version", "verus version", "verus-version"}:
                candidate = value.strip().strip('"')
                if _VERSION_TOKEN_RE.match(candidate):
                    return candidate
    return normalize_version(verifier, output)


def _explicitly_declared(sources: tuple[str, ...]) -> bool:
    return any(
        source == "verifier_backends" or source.startswith("toolchains")
        for source in sources
    )


def _required_pins(
    verifier: str,
    workspace: Path,
    descriptor: dict | None,
    matrix: dict | None,
    matrix_entry: str | None = None,
) -> list[SupportedPin]:
    pins = selected_pins(workspace, descriptor, matrix).get(verifier, [])
    if matrix_entry is not None:
        pins = [pin for pin in pins if pin.matrix_entry == matrix_entry] or pins
    if pins:
        return pins
    if _has_toolchain_selection(descriptor, verifier):
        # The project named a matrix entry for this verifier but it resolves
        # to no pin (unknown, untested, not selectable or for another
        # verifier). Widening to every supported version would silently
        # drop the reviewed pin, so nothing is accepted until the selection
        # is fixed (`toolchain check` names the cause).
        return []
    return supported_pins(matrix).get(verifier, [])


def _has_toolchain_selection(descriptor: dict | None, verifier: str) -> bool:
    selections = descriptor.get("toolchains") if isinstance(descriptor, dict) else None
    return isinstance(selections, list) and any(
        isinstance(selection, dict) and selection.get("verifier") == verifier
        for selection in selections
    )


def observe(
    verifier: str,
    workspace: Path,
    descriptor: dict | None,
    *,
    matrix: dict | None = None,
    matrix_entry: str | None = None,
) -> Observation:
    """Probe one verifier and compare it exactly with its required pin(s)."""
    pins = _required_pins(verifier, workspace, descriptor, matrix, matrix_entry)
    required_versions = tuple(sorted({pin.version for pin in pins}))
    required_entries = tuple(sorted({pin.matrix_entry for pin in pins}))
    sources = used_verifiers(workspace, descriptor).get(verifier, ())
    executable = _executable(verifier, workspace, descriptor, matrix)
    if executable is None:
        return Observation(
            verifier=verifier,
            state=ABSENT,
            code=PROBLEM_ABSENT,
            message=(
                f"{verifier} is used but no executable resolves; install exactly a supported "
                f"version ({', '.join(required_versions) or 'none declared'}) or point "
                f"verifier_backends.{verifier}.command at it"
            ),
            required_versions=required_versions,
            required_entries=required_entries,
            sources=sources,
            enforced=_explicitly_declared(sources),
        )
    returncode, output = _probe_output(verifier, executable, workspace)
    observed = _reported_version(verifier, output) if returncode == 0 else None
    if observed is None:
        detail = " ".join(output.split())[-500:]
        return Observation(
            verifier=verifier,
            state=UNAVAILABLE,
            code=PROBLEM_UNAVAILABLE,
            executable=str(executable),
            message=(
                f"cannot establish the installed {verifier} version from {executable}"
                + (f": {detail!r}" if detail else " (no version reported)")
                + f"; Ligature requires exactly {', '.join(required_versions) or 'a supported version'}"
            ),
            required_versions=required_versions,
            required_entries=required_entries,
            sources=sources,
        )
    binary_sha256 = _sha256_file(executable)
    matched = next((pin for pin in pins if pin.version == observed), None)
    if matched is None:
        return Observation(
            verifier=verifier,
            state=UNSUPPORTED,
            code=PROBLEM_UNSUPPORTED,
            executable=str(executable),
            observed_version=observed,
            binary_sha256=binary_sha256,
            message=(
                f"installed {verifier} at {executable} reports {observed!r}; Ligature supports "
                f"exactly {', '.join(required_versions) or 'no version'} "
                f"(matrix entries {', '.join(required_entries) or 'none'}). Upgrade to a "
                "supported pin; Ligature never downgrades"
            ),
            required_versions=required_versions,
            required_entries=required_entries,
            sources=sources,
        )
    if (
        matched.binary_sha256 is not None
        and binary_sha256 is not None
        and binary_sha256 != matched.binary_sha256
    ):
        return Observation(
            verifier=verifier,
            state=BINARY_MISMATCH,
            code=PROBLEM_BINARY,
            executable=str(executable),
            observed_version=observed,
            binary_sha256=binary_sha256,
            message=(
                f"installed {verifier} at {executable} reports supported version {observed!r} "
                f"but its binary sha256 is {binary_sha256}, not the pinned "
                f"{matched.binary_sha256} for matrix entry {matched.matrix_entry}"
            ),
            required_versions=required_versions,
            required_entries=required_entries,
            sources=sources,
        )
    return Observation(
        verifier=verifier,
        state=SUPPORTED,
        executable=str(executable),
        observed_version=observed,
        binary_sha256=binary_sha256,
        message=(
            f"{verifier} {observed} from {executable} matches supported matrix entry "
            f"{matched.matrix_entry}"
        ),
        required_versions=required_versions,
        required_entries=required_entries,
        sources=sources,
    )


def evaluate_verifiers(
    workspace: Path, descriptor: dict | None, *, matrix: dict | None = None
) -> list[Observation]:
    """Probe every verifier the project uses, in stable verifier order."""
    if descriptor is None:
        return []
    used = used_verifiers(workspace, descriptor)
    observations = [
        observe(verifier, workspace, descriptor, matrix=matrix)
        for verifier in VERIFIERS
        if verifier in used
    ]
    if any(_explicitly_declared(observation.sources) for observation in observations):
        # The project has stated a verifier configuration, so every
        # manifest-declared verifier is part of that same workflow: an
        # absent one is a blocking finding too, not merely informational.
        observations = [
            replace(observation, enforced=True)
            if observation.state == ABSENT
            else observation
            for observation in observations
        ]
    return observations


def check_evidence_version(
    verifier: str,
    version: object,
    workspace: Path,
    descriptor: dict | None,
    *,
    matrix: dict | None = None,
    matrix_entry: str | None = None,
) -> tuple[str | None, Observation | None]:
    """Validate an evidence-reported version against the supported/pinned set.

    Returns ``(normalized_version, None)`` when acceptable, or
    ``(None, observation)`` with a clear reason.  A missing version for a
    verifier whose evidence is required to carry one is handled by the
    caller (record-assurance) as its own refusal.
    """
    normalized = normalize_version(verifier, version)
    if normalized is None:
        return None, Observation(
            verifier=verifier,
            state=UNAVAILABLE,
            code=PROBLEM_UNAVAILABLE,
            message=(
                f"the {verifier} evidence does not record a readable exact version "
                f"({version!r}); a supported pin cannot be established"
            ),
        )
    pins = _required_pins(verifier, workspace, descriptor, matrix, matrix_entry)
    required_versions = tuple(sorted({pin.version for pin in pins}))
    required_entries = tuple(sorted({pin.matrix_entry for pin in pins}))
    if not any(pin.version == normalized for pin in pins):
        return None, Observation(
            verifier=verifier,
            state=UNSUPPORTED,
            code=PROBLEM_UNSUPPORTED,
            observed_version=normalized,
            required_versions=required_versions,
            required_entries=required_entries,
            message=(
                f"the {verifier} evidence reports version {normalized!r}; Ligature supports "
                f"exactly {', '.join(required_versions) or 'no version'} "
                f"(matrix entries {', '.join(required_entries) or 'none'}). Re-run the "
                "supported verifier and record assurance again"
            ),
        )
    return normalized, None
