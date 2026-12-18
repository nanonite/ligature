#!/usr/bin/env python3
"""Cross-release behavior diff gate (chainlink #227).

Run the pinned pilot corpus through two released ``ligature.pyz`` bundles and
report, per project, every difference in ``check --json``'s observable
behavior:

* the process exit code,
* ``result.conditions``, and
* each finding's ``(severity, gate_id, subject, dedup_key)``.

The pilots are exported read-only with ``git archive`` into a fresh temporary
directory per binary, so revalidation writes can never leak between the two
runs and the pilot working trees are never written to. Roots live in the
corpus file (or in an environment variable it names); no local pilot path is
hardcoded in this repository.

Any difference must be mapped by an allowlist entry to a changelog entry or a
decision record. An unmapped difference exits nonzero and blocks the release.
Expensive Kani/Verus revalidation is off by default: this command passes
``--no-revalidate`` to ``check`` when the bundle advertises it, and only
``--revalidate`` opts back in.

Corpus shape (a bare list, or ``{"schema_version": "1.0", "projects": [...]}``)::

    [
      {"name": "crypto-mixed",
       "root_env": "LIGATURE_PILOT_CRYPTO_MIXED",
       "commit": "fb63f8e",
       "descriptor": "project-descriptor.json"},
      {"name": "tinyxml2-creusot-kani",
       "root": "../pilots/tinyxml2-creusot-kani",
       "commit": "c5a378d"},
      {"name": "alpha",
       "root": "alpha",
       "commit": "HEAD",
       "reinstall": {"mode": "port", "name": "alpha"}}
    ]

``root`` may be absolute, relative to the corpus file, or contain ``$VAR`` /
``${VAR}`` references. ``root_env`` names the variable holding the root and is
checked first. A corpus file is release input, not a source-checkout file: the
checked-in example under ``tests/fixtures/release_diff/`` uses environment
variables only.

``reinstall`` (optional) runs the bundle's own install step in that bundle's
fresh export *before* ``check``. Because ``ci/manifest/installation.json`` pins
the installing release, comparing an installed workspace across two releases
without reinstalling reports ``gate_integrity_failed`` in both directions. A
``{"mode": "port", "name": "alpha"}`` entry runs
``<bundle> --workspace <export> init --mode port --name alpha``; an
``{"upgrade": true}`` entry runs ``migrate --upgrade``. An export that already
contains ``ci/manifest/installation.json`` is re-pinned automatically with
``migrate --upgrade`` by the running bundle when that bundle advertises the
command, unless ``reinstall`` says otherwise. An explicit ``"reinstall": null``
or ``{"mode": "none"}`` opts out of the automatic re-pin for that export, so
the comparison measures policy rather than which bundle installed the
workspace while still allowing a corpus entry to test an untouched install.
If a bundle does not advertise ``migrate --upgrade``, or the ``migrate
--help`` probe fails, the skipped re-pin is recorded under the project's
``reinstall_skipped`` entries with a distinct ``not-advertised`` or
``probe-failed`` reason instead of disappearing silently.

Allowlist shape (a bare list, or ``{"schema_version": "1.0", "entries": [...]}``)::

    {"schema_version": "1.0",
     "scope": "pilot",
     "entries": [
       {"id": "226-g1b-rationale",
        "project": "icl-creusot-verus",
        "kind": "severity-change",
        "gate_id": "g1b",
        "subject": "crate::item",
        "dedup_key": "g1b:...",
        "from": "info", "to": "high",
        "changelog": "1.6.0",
        "decision_record": "docs/decisions/0001-breaking-change-policy.md",
        "note": "why this difference is deliberate"}
     ]}

Every entry must name at least a ``changelog`` or a ``decision_record``.
Fields that are present constrain the match; absent fields are wildcards.
The optional file-level ``scope`` is ``pilot`` (the default for this gate and
for legacy files without a scope, including bare lists) or ``repo-corpus``
(used by ``release_diff_corpus.py``); an unknown or mismatched scope is a
configuration error (exit 2).

If any project errored, allowlist entries that matched nothing are reported as
``unevaluated_allowlist_entries`` instead of ``unused_allowlist_entries``: the
run error still blocks the release, and stale-entry detection resumes on the
next clean run.

Exit codes: 0 no unmapped difference and no unused allowlist entry; 1 an
unmapped difference, a pilot-run/reinstall failure, or an unused allowlist
entry; 2 usage, corpus, allowlist, or input-bundle error.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

SCHEMA_VERSION = "1.0"
ALLOWLIST_SCOPES = ("pilot", "repo-corpus")
NO_REVALIDATE_FLAG = "--no-revalidate"
SEVERITY_RANK = {"info": 0, "low": 1, "medium": 2, "high": 3, "critical": 4}
_ENV_RE = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")


class ReleaseDiffError(Exception):
    """A configuration or input error that must not be confused with a diff."""


@dataclass(frozen=True)
class ReinstallStep:
    mode: str | None = None
    name: str | None = None
    upgrade: bool = False

    def argv(self, workspace: Path) -> list[str]:
        base = ["--workspace", str(workspace)]
        if self.upgrade:
            return base + ["migrate", "--upgrade"]
        assert self.mode is not None and self.name is not None
        return base + ["init", "--mode", self.mode, "--name", self.name]


@dataclass(frozen=True)
class MigrateUpgradeProbe:
    supported: bool
    reason: str
    detail: str = ""

    def __bool__(self) -> bool:
        return self.supported


@dataclass(frozen=True)
class CorpusEntry:
    name: str
    commit: str
    descriptor: str
    root: Path | None = None
    root_env: str | None = None
    reinstall: ReinstallStep | None = None
    reinstall_opt_out: bool = False

    def resolved_root(self, corpus_dir: Path, environ: Mapping[str, str]) -> Path:
        if self.root_env:
            value = environ.get(self.root_env)
            if not value:
                raise ReleaseDiffError(
                    f"project {self.name!r}: environment variable {self.root_env} is not set"
                )
            raw = value
        elif self.root is not None:
            raw = str(self.root)
        else:
            raise ReleaseDiffError(f"project {self.name!r}: no root or root_env")
        expanded = _expand_env(raw, environ)
        path = Path(expanded)
        if not path.is_absolute():
            path = corpus_dir / path
        return path.resolve()


@dataclass(frozen=True)
class Bundle:
    path: Path
    version: str | None
    sha256: str = ""
    content_hash: str | None = None

    def command(self) -> list[str]:
        """How to execute this bundle.

        ``.pyz``/``.py`` files run through the current interpreter (the product
        contract is ``python3 ligature.pyz``). Any other executable file runs
        directly, which lets tests use small fake shell binaries.
        """
        if self.path.suffix in (".pyz", ".py"):
            return [sys.executable, str(self.path)]
        if os.access(self.path, os.X_OK):
            return [str(self.path)]
        return [sys.executable, str(self.path)]


def _expand_env(value: str, environ: Mapping[str, str]) -> str:
    def replace(match: re.Match[str]) -> str:
        name = match.group(1) or match.group(2)
        if name not in environ:
            raise ReleaseDiffError(f"environment variable {name} is not set")
        return environ[name]

    return _ENV_RE.sub(replace, value)


def _load_json(path: Path) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ReleaseDiffError(f"cannot read {path}: {exc}") from exc
    except UnicodeDecodeError as exc:
        raise ReleaseDiffError(f"{path} is not valid UTF-8: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ReleaseDiffError(f"{path} is not valid JSON: {exc}") from exc
    except ValueError as exc:
        raise ReleaseDiffError(f"{path} is not valid JSON: {exc}") from exc


def _parse_reinstall(
    project: str, raw: object, *, present: bool
) -> tuple[ReinstallStep | None, bool]:
    """Parse one corpus entry's ``reinstall`` value.

    Returns ``(step, opt_out)``. A missing key leaves automatic re-pinning
    enabled; an explicit JSON ``null`` or ``{"mode": "none"}`` opts out.
    """
    if not present:
        return None, False
    if raw is None:
        return None, True
    if not isinstance(raw, dict):
        raise ReleaseDiffError(f"project {project!r}: 'reinstall' must be an object or null")
    allowed = {"mode", "name", "upgrade"}
    unexpected = set(raw) - allowed
    if unexpected:
        raise ReleaseDiffError(
            f"project {project!r}: 'reinstall' has unknown field(s): {sorted(unexpected)}"
        )
    if raw.get("mode") == "none":
        if set(raw) != {"mode"}:
            raise ReleaseDiffError(
                f"project {project!r}: 'reinstall' mode 'none' takes no other fields"
            )
        return None, True
    if raw.get("upgrade") is True:
        if "mode" in raw or "name" in raw:
            raise ReleaseDiffError(
                f"project {project!r}: 'reinstall' must name either an init mode/name or upgrade, not both"
            )
        return ReinstallStep(upgrade=True), False
    if "upgrade" in raw and raw.get("upgrade") is not False:
        raise ReleaseDiffError(f"project {project!r}: 'reinstall.upgrade' must be true or false")
    mode = raw.get("mode")
    name = raw.get("name")
    if not isinstance(mode, str) or mode not in ("greenfield", "port"):
        raise ReleaseDiffError(
            f"project {project!r}: 'reinstall.mode' must be 'greenfield', 'port' or 'none'"
        )
    if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9-]*", name):
        raise ReleaseDiffError(
            f"project {project!r}: 'reinstall.name' must match ^[a-z][a-z0-9-]*$"
        )
    return ReinstallStep(mode=mode, name=name), False


def load_corpus(path: Path) -> list[CorpusEntry]:
    document = _load_json(path)
    if isinstance(document, dict):
        projects = document.get("projects")
    else:
        projects = document
    if not isinstance(projects, list) or not projects:
        raise ReleaseDiffError(f"{path}: corpus must contain a non-empty project list")
    entries: list[CorpusEntry] = []
    seen: set[str] = set()
    for index, raw in enumerate(projects):
        if not isinstance(raw, dict):
            raise ReleaseDiffError(f"{path}: project #{index} is not an object")
        name = raw.get("name")
        commit = raw.get("commit")
        if not isinstance(name, str) or not name:
            raise ReleaseDiffError(f"{path}: project #{index} has no name")
        if name in seen:
            raise ReleaseDiffError(f"{path}: duplicate project name {name!r}")
        if name in (".", "..") or "/" in name or "\\" in name or "\0" in name:
            raise ReleaseDiffError(
                f"{path}: project name {name!r} must be a simple name (no path separators)"
            )
        seen.add(name)
        if not isinstance(commit, str) or not commit:
            raise ReleaseDiffError(f"project {name!r}: 'commit' must be a non-empty string")
        root_env = raw.get("root_env")
        if root_env is not None and (not isinstance(root_env, str) or not root_env):
            raise ReleaseDiffError(f"project {name!r}: 'root_env' must be a non-empty string")
        root = raw.get("root")
        if root is not None and (not isinstance(root, str) or not root):
            raise ReleaseDiffError(f"project {name!r}: 'root' must be a non-empty string")
        if root is None and root_env is None:
            raise ReleaseDiffError(f"project {name!r}: one of 'root' or 'root_env' is required")
        descriptor = raw.get("descriptor", "project-descriptor.json")
        if not isinstance(descriptor, str) or not descriptor:
            raise ReleaseDiffError(f"project {name!r}: 'descriptor' must be a non-empty string")
        descriptor_path = Path(descriptor)
        if descriptor_path.is_absolute() or ".." in descriptor_path.parts:
            raise ReleaseDiffError(
                f"project {name!r}: 'descriptor' must be a workspace-relative path inside the export"
            )
        reinstall, reinstall_opt_out = _parse_reinstall(
            name, raw.get("reinstall"), present="reinstall" in raw
        )
        entries.append(
            CorpusEntry(
                name=name,
                commit=commit,
                descriptor=descriptor,
                root=Path(root) if root is not None else None,
                root_env=root_env,
                reinstall=reinstall,
                reinstall_opt_out=reinstall_opt_out,
            )
        )
    return entries


def load_allowlist(path: Path | None, *, scope: str = "pilot") -> list[dict]:
    if path is None:
        return []
    if scope not in ALLOWLIST_SCOPES:
        raise ReleaseDiffError(f"unknown allowlist scope {scope!r}")
    document = _load_json(path)
    if isinstance(document, dict):
        declared_scope = document.get("scope")
        if declared_scope is not None and declared_scope not in ALLOWLIST_SCOPES:
            raise ReleaseDiffError(
                f"{path}: allowlist scope {declared_scope!r} is unknown "
                f"(expected one of {', '.join(ALLOWLIST_SCOPES)})"
            )
        # Missing scope is the legacy shape and is pilot-only, including bare
        # lists. A mismatched scope is refused even when the file has no
        # entries, so swapped allowlist files cannot silently pass.
        effective_scope = declared_scope if declared_scope is not None else "pilot"
        if effective_scope != scope:
            raise ReleaseDiffError(
                f"{path}: allowlist scope {effective_scope!r} does not match "
                f"this gate's expected scope {scope!r}"
            )
        entries = document.get("entries")
    else:
        if scope != "pilot":
            raise ReleaseDiffError(
                f"{path}: unscoped legacy allowlist is pilot-only and does not match "
                f"this gate's expected scope {scope!r}"
            )
        entries = document
    if entries is None:
        entries = []
    if not isinstance(entries, list):
        raise ReleaseDiffError(f"{path}: allowlist 'entries' must be a list")
    validated: list[dict] = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise ReleaseDiffError(f"{path}: allowlist entry #{index} is not an object")
        if not entry.get("changelog") and not entry.get("decision_record"):
            raise ReleaseDiffError(
                f"{path}: allowlist entry #{index} must name a 'changelog' or 'decision_record'"
            )
        if not any(entry.get(key) for key in ("project", "kind", "gate_id", "condition")):
            raise ReleaseDiffError(
                f"{path}: allowlist entry #{index} must name at least one of "
                "'project', 'kind', 'gate_id' or 'condition' (an entry with only a "
                "changelog reference would allow every difference)"
            )
        validated.append(dict(entry))
    return validated


def bundle_from_path(path: Path) -> Bundle:
    if not path.is_file():
        raise ReleaseDiffError(f"release bundle not found: {path}")
    version = None
    content_hash = None
    provenance = path.parent / "PROVENANCE.json"
    if provenance.is_file():
        try:
            document = json.loads(provenance.read_text(encoding="utf-8"))
        except OSError as exc:
            raise ReleaseDiffError(
                f"cannot read release provenance {provenance}: {exc}"
            ) from exc
        except UnicodeDecodeError as exc:
            raise ReleaseDiffError(
                f"release provenance {provenance} is not valid UTF-8: {exc}"
            ) from exc
        except json.JSONDecodeError as exc:
            raise ReleaseDiffError(
                f"release provenance {provenance} is not valid JSON: {exc}"
            ) from exc
        except ValueError as exc:
            raise ReleaseDiffError(
                f"release provenance {provenance} is not valid JSON: {exc}"
            ) from exc
        if not isinstance(document, dict):
            raise ReleaseDiffError(
                f"release provenance {provenance} must be a JSON object, got "
                f"{type(document).__name__}"
            )
        value = document.get("product_version")
        if isinstance(value, str):
            version = value
        recorded = document.get("content_hash")
        if isinstance(recorded, str):
            content_hash = recorded
    if version is None:
        version = path.parent.name.removeprefix("v") or None
    try:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError as exc:
        raise ReleaseDiffError(f"cannot read release bundle {path}: {exc}") from exc
    return Bundle(
        path=path.resolve(),
        version=version,
        sha256=f"sha256:{digest}",
        content_hash=content_hash,
    )


def _safe_extract(archive: bytes, destination: Path) -> None:
    destination = destination.resolve()
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as tar:
        for member in tar.getmembers():
            target = (destination / member.name).resolve()
            try:
                target.relative_to(destination)
            except ValueError as exc:
                raise ReleaseDiffError(f"git archive member escapes the export root: {member.name}") from exc
            if member.issym() or member.islnk():
                link = Path(member.linkname)
                if link.is_absolute():
                    raise ReleaseDiffError(
                        f"git archive member {member.name!r} has an absolute link target"
                    )
                linked = (target.parent / link).resolve()
                try:
                    linked.relative_to(destination)
                except ValueError as exc:
                    raise ReleaseDiffError(
                        f"git archive member {member.name!r} links outside the export root"
                    ) from exc
        try:
            tar.extractall(destination, filter="data")
        except TypeError:  # Python 3.10/3.11 before the extraction filter backport
            tar.extractall(destination)


def export_pilot(entry: CorpusEntry, root: Path, destination: Path) -> None:
    """Export one pinned commit with ``git archive``.

    The export is read-only with respect to the pilot: ``git archive`` reads
    objects and writes only to this process's temporary destination.
    """
    if not root.is_dir():
        raise ReleaseDiffError(f"project {entry.name!r}: pilot root does not exist: {root}")
    completed = subprocess.run(
        ["git", "-C", str(root), "archive", "--format=tar", entry.commit],
        capture_output=True,
        check=False,
    )
    if completed.returncode != 0:
        detail = completed.stderr.decode("utf-8", "replace").strip()
        raise ReleaseDiffError(
            f"project {entry.name!r}: git archive {entry.commit} failed in {root}: {detail}"
        )
    destination.mkdir(parents=True, exist_ok=True)
    _safe_extract(completed.stdout, destination)


def _run_reinstall(
    bundle: Bundle,
    workspace: Path,
    step: ReinstallStep,
    *,
    project: str,
    label: str,
    timeout: float,
) -> None:
    """Run one bundle's own install/re-pin step in its fresh export.

    This is what keeps ``ci/manifest/installation.json``'s adjudicator pin from
    being reported as a behavior difference between two releases. Each bundle
    installs into its own export; the workspace under check was produced by
    the same bundle that runs the check.
    """
    argv = bundle.command() + step.argv(workspace)
    try:
        completed = subprocess.run(
            argv,
            cwd=workspace,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ReleaseDiffError(
            f"project {project!r}: {label} reinstall failed: {exc}"
        ) from exc
    if completed.returncode != 0:
        detail = ((completed.stdout or "") + (completed.stderr or "")).strip()
        raise ReleaseDiffError(
            f"project {project!r}: {label} reinstall exited {completed.returncode}: {detail[:500]}"
        )


def _supports_no_revalidate(bundle: Bundle, cwd: Path, timeout: float) -> bool:
    try:
        completed = subprocess.run(
            bundle.command() + ["check", "--help"],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    output = (completed.stdout or "") + (completed.stderr or "")
    return completed.returncode == 0 and NO_REVALIDATE_FLAG in output


def _probe_migrate_upgrade(bundle: Bundle, cwd: Path, timeout: float) -> MigrateUpgradeProbe:
    try:
        completed = subprocess.run(
            bundle.command() + ["migrate", "--help"],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        return MigrateUpgradeProbe(
            False,
            "probe-failed",
            f"`migrate --help` timed out after {exc.timeout}s",
        )
    except OSError as exc:
        return MigrateUpgradeProbe(
            False,
            "probe-failed",
            f"`migrate --help` could not run: {exc}",
        )
    output = ((completed.stdout or "") + (completed.stderr or "")).strip()
    if completed.returncode != 0:
        detail = f"`migrate --help` exited {completed.returncode}"
        if output:
            detail += f": {output[:200]}"
        return MigrateUpgradeProbe(False, "probe-failed", detail)
    if "--upgrade" not in (completed.stdout or "") + (completed.stderr or ""):
        return MigrateUpgradeProbe(
            False,
            "not-advertised",
            "bundle does not advertise `migrate --upgrade` in `migrate --help`",
        )
    return MigrateUpgradeProbe(True, "supported")


def _run_json(
    bundle: Bundle,
    workspace: Path,
    descriptor: str,
    *,
    revalidate: bool,
    support_no_revalidate: bool,
    project: str,
    timeout: float,
    environ: Mapping[str, str],
) -> dict:
    argv = bundle.command() + [
        "--workspace",
        str(workspace),
        "--descriptor",
        descriptor,
        "check",
        "--json",
    ]
    if not revalidate and support_no_revalidate:
        argv.append(NO_REVALIDATE_FLAG)
    child_env = dict(environ)
    child_env["LIGATURE_RELEASE_DIFF_PROJECT"] = project
    completed = subprocess.run(
        argv,
        cwd=workspace,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=child_env,
        check=False,
    )
    try:
        document = json.loads(completed.stdout)
    except (json.JSONDecodeError, ValueError) as exc:
        stderr = (completed.stderr or "").strip()
        raise ReleaseDiffError(
            f"project {project!r}: check --json did not emit JSON "
            f"(exit {completed.returncode}): {stderr[:500]}"
        ) from exc
    if not isinstance(document, dict):
        raise ReleaseDiffError(f"project {project!r}: check --json emitted a non-object document")
    return {
        "exit_code": completed.returncode,
        "reported_exit_code": (document.get("result") or {}).get("exit_code"),
        "conditions": sorted(str(c) for c in (document.get("result") or {}).get("conditions") or []),
        "findings": _finding_keys(document),
    }


def _finding_keys(document: dict) -> list[dict]:
    findings = document.get("findings")
    if findings is None:
        return []
    if not isinstance(findings, list):
        raise ReleaseDiffError("check --json 'findings' is not a list")
    keys: list[dict] = []
    for finding in findings:
        if not isinstance(finding, dict):
            raise ReleaseDiffError("check --json contains a non-object finding")
        keys.append(
            {
                "severity": finding.get("severity"),
                "gate_id": finding.get("gate_id"),
                "subject": finding.get("subject"),
                "dedup_key": finding.get("dedup_key"),
            }
        )
    keys.sort(key=_finding_sort_key)
    return keys


def _finding_sort_key(finding: Mapping) -> tuple:
    return (
        "" if finding.get("severity") is None else str(finding.get("severity")),
        "" if finding.get("gate_id") is None else str(finding.get("gate_id")),
        "" if finding.get("subject") is None else str(finding.get("subject")),
        "" if finding.get("dedup_key") is None else str(finding.get("dedup_key")),
    )


def _identity(finding: Mapping) -> tuple:
    return (
        finding.get("gate_id"),
        finding.get("subject"),
        finding.get("dedup_key"),
    )


def _severity_rank(severity: object) -> int:
    return SEVERITY_RANK.get(str(severity), -1)


def diff_fingerprints(baseline: dict, candidate: dict) -> list[dict]:
    differences: list[dict] = []
    if baseline["exit_code"] != candidate["exit_code"]:
        differences.append(
            {
                "kind": "exit-code",
                "from": baseline["exit_code"],
                "to": candidate["exit_code"],
            }
        )
    old_conditions = set(baseline["conditions"])
    new_conditions = set(candidate["conditions"])
    for condition in sorted(new_conditions - old_conditions):
        differences.append({"kind": "condition-added", "condition": condition})
    for condition in sorted(old_conditions - new_conditions):
        differences.append({"kind": "condition-removed", "condition": condition})

    old_by_identity: dict[tuple, list[dict]] = {}
    new_by_identity: dict[tuple, list[dict]] = {}
    for finding in baseline["findings"]:
        old_by_identity.setdefault(_identity(finding), []).append(finding)
    for finding in candidate["findings"]:
        new_by_identity.setdefault(_identity(finding), []).append(finding)

    for identity in sorted(set(old_by_identity) | set(new_by_identity), key=lambda item: tuple("" if p is None else str(p) for p in item)):
        old = old_by_identity.get(identity, [])
        new = new_by_identity.get(identity, [])
        if not old:
            for finding in new:
                differences.append(
                    {
                        "kind": "finding-added",
                        "finding": dict(finding),
                        "gate_id": finding.get("gate_id"),
                        "subject": finding.get("subject"),
                        "dedup_key": finding.get("dedup_key"),
                        "severity": finding.get("severity"),
                    }
                )
            continue
        if not new:
            for finding in old:
                differences.append(
                    {
                        "kind": "finding-removed",
                        "finding": dict(finding),
                        "gate_id": finding.get("gate_id"),
                        "subject": finding.get("subject"),
                        "dedup_key": finding.get("dedup_key"),
                        "severity": finding.get("severity"),
                    }
                )
            continue
        old_all = sorted(str(f.get("severity")) for f in old)
        new_all = sorted(str(f.get("severity")) for f in new)
        old_severities = sorted(set(old_all))
        new_severities = sorted(set(new_all))
        if old_all != new_all:
            old_rank = max(_severity_rank(value) for value in old_severities)
            new_rank = max(_severity_rank(value) for value in new_severities)
            difference = {
                "kind": "severity-change",
                "gate_id": identity[0],
                "subject": identity[1],
                "dedup_key": identity[2],
                "from": old_severities[0] if len(old_severities) == 1 else old_severities,
                "to": new_severities[0] if len(new_severities) == 1 else new_severities,
                "direction": "escalation" if new_rank > old_rank else "de-escalation",
            }
            differences.append(difference)
    return differences


def _value_matches(expected: object, actual: object) -> bool:
    if isinstance(expected, list):
        if isinstance(actual, list):
            return actual == expected
        return actual in expected
    if isinstance(actual, list):
        return expected in actual
    return expected == actual


def _entry_matches(entry: Mapping, project: str, difference: Mapping) -> bool:
    if "project" in entry and entry["project"] != project:
        return False
    if "kind" in entry and entry["kind"] != difference["kind"]:
        return False
    for field in ("gate_id", "subject", "dedup_key", "condition"):
        if field in entry and entry[field] != difference.get(field):
            return False
    if "severity" in entry:
        finding = difference.get("finding") or {}
        severity = difference.get("severity", finding.get("severity"))
        if not _value_matches(entry["severity"], severity):
            return False
    if "from" in entry and not _value_matches(entry["from"], difference.get("from")):
        return False
    if "to" in entry and not _value_matches(entry["to"], difference.get("to")):
        return False
    if "exit_code_from" in entry and entry["exit_code_from"] != difference.get("from"):
        return False
    return not ("exit_code_to" in entry and entry["exit_code_to"] != difference.get("to"))


def allowlist_entry_label(entry: Mapping, index: int) -> str:
    """The stable id a report uses for one allowlist entry."""
    return str(entry.get("id") or f"allowlist[{index}]")


def map_differences(
    project: str, differences: list[dict], allowlist: Sequence[Mapping]
) -> tuple[list[dict], set[int]]:
    """Attach allowlist entries to differences; return (mapped, used indexes)."""
    used: set[int] = set()
    mapped: list[dict] = []
    for difference in differences:
        matches = [
            (index, entry)
            for index, entry in enumerate(allowlist)
            if _entry_matches(entry, project, difference)
        ]
        for index, _entry in matches:
            used.add(index)
        enriched = dict(difference)
        enriched["mapped_by"] = [
            allowlist_entry_label(entry, index) for index, entry in matches
        ]
        if matches:
            first = matches[0][1]
            enriched["changelog"] = first.get("changelog")
            enriched["decision_record"] = first.get("decision_record")
        mapped.append(enriched)
    return mapped, used


def project_status(differences: Sequence[Mapping]) -> str:
    """Derive a project's outcome from its enriched differences."""
    if not differences:
        return "unchanged"
    if any(not difference.get("mapped_by") for difference in differences):
        return "unmapped"
    return "mapped"


def summarize_projects(
    projects: Sequence[Mapping],
    *,
    unused_allowlist_entries: Sequence[str],
    unevaluated_allowlist_entries: Sequence[str],
) -> tuple[dict[str, int], bool]:
    """Recompute the report summary counters and verdict from project evidence.

    Shared by the report producer and the release gate's consistency check so
    a report cannot claim a passing verdict while its project differences say
    otherwise.
    """
    counts = {
        "projects": len(projects),
        "unchanged": sum(1 for project in projects if project["status"] == "unchanged"),
        "mapped": sum(1 for project in projects if project["status"] == "mapped"),
        "unmapped": sum(1 for project in projects if project["status"] == "unmapped"),
        "errors": sum(1 for project in projects if project["status"] == "error"),
        "differences": sum(len(project["differences"]) for project in projects),
        "unmapped_differences": sum(
            1
            for project in projects
            for difference in project["differences"]
            if not difference.get("mapped_by")
        ),
        "unused_allowlist_entries": len(unused_allowlist_entries),
        "unevaluated_allowlist_entries": len(unevaluated_allowlist_entries),
    }
    ok = counts["unmapped"] == 0 and counts["errors"] == 0 and not unused_allowlist_entries
    return counts, ok


def _version(bundle: Bundle) -> str | None:
    return bundle.version


def build_report(
    *,
    baseline: Bundle,
    candidate: Bundle,
    entries: Sequence[CorpusEntry],
    corpus_dir: Path,
    allowlist: Sequence[Mapping],
    revalidate: bool,
    timeout: float,
    environ: Mapping[str, str],
) -> dict:
    projects: list[dict] = []
    used_allowlist: set[int] = set()
    with tempfile.TemporaryDirectory(prefix="ligature-release-diff-") as temporary:
        temporary_path = Path(temporary)
        baseline_support = _supports_no_revalidate(baseline, temporary_path, timeout)
        candidate_support = _supports_no_revalidate(candidate, temporary_path, timeout)
        migrate_upgrade_probes: dict[str, MigrateUpgradeProbe] = {}
        if not revalidate and not (baseline_support and candidate_support):
            # One side would revalidate (rerun Kani/Verus) while the other
            # does not, so the diff would measure verifier availability, not
            # policy. Refuse rather than report a spurious clean/dirty diff.
            lacking = [
                label
                for label, supported in (
                    ("baseline", baseline_support),
                    ("candidate", candidate_support),
                )
                if not supported
            ]
            raise ReleaseDiffError(
                f"the {' and '.join(lacking)} bundle does not support "
                f"{NO_REVALIDATE_FLAG}, so the comparison cannot isolate policy from "
                "verifier availability; pass --revalidate to run both bundles with "
                "revalidation on a machine that has the verifiers"
            )
        for entry in entries:
            try:
                root = entry.resolved_root(corpus_dir, environ)
            except ReleaseDiffError as exc:
                projects.append(
                    {
                        "name": entry.name,
                        "commit": entry.commit,
                        "descriptor": entry.descriptor,
                        "status": "error",
                        "error": str(exc),
                        "differences": [{"kind": "run-error", "stage": "corpus", "message": str(exc)}],
                    }
                )
                continue
            runs: dict[str, dict] = {}
            errors: list[dict] = []
            reinstall_skipped: list[dict] = []
            for label, bundle, supports in (
                ("baseline", baseline, baseline_support),
                ("candidate", candidate, candidate_support),
            ):
                export_dir = temporary_path / entry.name / label
                try:
                    export_pilot(entry, root, export_dir)
                    step = entry.reinstall
                    if (
                        step is None
                        and not entry.reinstall_opt_out
                        and (export_dir / "ci" / "manifest" / "installation.json").is_file()
                    ):
                        # An already-initialized export pins the release that
                        # installed it; re-pin it with the running bundle so
                        # gate_integrity measures the bundle under test, but
                        # only when the bundle advertises `migrate --upgrade`.
                        # A corpus entry can opt out explicitly with
                        # `"reinstall": null` or `{"mode": "none"}`.
                        if label not in migrate_upgrade_probes:
                            migrate_upgrade_probes[label] = _probe_migrate_upgrade(
                                bundle, temporary_path, timeout
                            )
                        probe = migrate_upgrade_probes[label]
                        if probe.supported:
                            step = ReinstallStep(upgrade=True)
                        else:
                            reinstall_skipped.append(
                                {
                                    "label": label,
                                    "reason": probe.reason,
                                    "detail": probe.detail,
                                }
                            )
                    if step is not None:
                        try:
                            _run_reinstall(
                                bundle,
                                export_dir,
                                step,
                                project=entry.name,
                                label=label,
                                timeout=timeout,
                            )
                        except (ReleaseDiffError, subprocess.TimeoutExpired, OSError) as exc:
                            message = str(exc) if str(exc) else exc.__class__.__name__
                            errors.append(
                                {
                                    "kind": "run-error",
                                    "stage": f"{label}-reinstall",
                                    "message": message,
                                }
                            )
                            continue
                    runs[label] = _run_json(
                        bundle,
                        export_dir,
                        entry.descriptor,
                        revalidate=revalidate,
                        support_no_revalidate=supports,
                        project=entry.name,
                        timeout=timeout,
                        environ=environ,
                    )
                except (ReleaseDiffError, subprocess.TimeoutExpired, OSError) as exc:
                    message = str(exc) if str(exc) else exc.__class__.__name__
                    errors.append({"kind": "run-error", "stage": label, "message": message})
            if errors:
                project = {
                    "name": entry.name,
                    "commit": entry.commit,
                    "descriptor": entry.descriptor,
                    "status": "error",
                    "error": "; ".join(item["message"] for item in errors),
                    "differences": errors,
                }
                if reinstall_skipped:
                    project["reinstall_skipped"] = reinstall_skipped
                projects.append(project)
                continue
            differences = diff_fingerprints(runs["baseline"], runs["candidate"])
            mapped, used = map_differences(entry.name, differences, allowlist)
            used_allowlist |= used
            unmapped = [difference for difference in mapped if not difference["mapped_by"]]
            status = project_status(mapped)
            project = {
                "name": entry.name,
                "commit": entry.commit,
                "descriptor": entry.descriptor,
                "status": status,
                "baseline": runs["baseline"],
                "candidate": runs["candidate"],
                "differences": mapped,
                "unmapped_differences": len(unmapped),
            }
            if reinstall_skipped:
                project["reinstall_skipped"] = reinstall_skipped
            projects.append(project)

    unmatched = [
        allowlist_entry_label(entry, index)
        for index, entry in enumerate(allowlist)
        if index not in used_allowlist
    ]
    has_errors = any(project["status"] == "error" for project in projects)
    if has_errors:
        # An errored project never reached map_differences, so entries that
        # matched nothing could not be evaluated. The error itself blocks the
        # release; never also report this ambiguity as stale entries.
        unevaluated = unmatched
        unused: list[str] = []
    else:
        unevaluated = []
        unused = unmatched
    counts, ok = summarize_projects(
        projects,
        unused_allowlist_entries=unused,
        unevaluated_allowlist_entries=unevaluated,
    )
    return {
        "schema_version": SCHEMA_VERSION,
        "baseline": {
            "bundle": str(baseline.path),
            "version": _version(baseline),
            "sha256": baseline.sha256,
            "content_hash": baseline.content_hash,
            "no_revalidate_supported": baseline_support,
        },
        "candidate": {
            "bundle": str(candidate.path),
            "version": _version(candidate),
            "sha256": candidate.sha256,
            "content_hash": candidate.content_hash,
            "no_revalidate_supported": candidate_support,
        },
        "revalidation": revalidate,
        "projects": projects,
        "unused_allowlist_entries": unused,
        "unevaluated_allowlist_entries": unevaluated,
        "summary": counts,
        "ok": ok,
    }


def _summary_text(report: dict) -> str:
    counts = report["summary"]
    lines = [
        (
            "release diff: "
            f"{counts['projects']} project(s), {counts['unchanged']} unchanged, "
            f"{counts['mapped']} mapped, {counts['unmapped']} unmapped, "
            f"{counts['errors']} error(s); "
            f"{counts['unmapped_differences']} unmapped difference(s) of {counts['differences']}"
        )
    ]
    for project in report["projects"]:
        for skipped in project.get("reinstall_skipped") or []:
            lines.append(
                f"  {project['name']}: {skipped['label']} re-pin skipped "
                f"({skipped['reason']}): {skipped.get('detail', '')}"
            )
        if project["status"] == "unchanged":
            continue
        lines.append(f"  {project['name']}: {project['status']}")
        for difference in project["differences"]:
            mapping = ", ".join(difference.get("mapped_by") or []) or "UNMAPPED"
            detail = difference.get("kind")
            if difference.get("kind") == "severity-change":
                detail += f" {difference.get('gate_id')}:{difference.get('subject')} {difference.get('from')}->{difference.get('to')}"
            elif difference.get("kind") in ("finding-added", "finding-removed"):
                finding = difference.get("finding") or {}
                detail += (
                    f" {finding.get('severity')} {finding.get('gate_id')}:{finding.get('subject')}"
                )
            elif difference.get("kind") in ("condition-added", "condition-removed"):
                detail += f" {difference.get('condition')}"
            elif difference.get("kind") == "exit-code":
                detail += f" {difference.get('from')}->{difference.get('to')}"
            elif difference.get("kind") == "run-error":
                detail += f" [{difference.get('stage')}] {difference.get('message')}"
            lines.append(f"    - {detail} ({mapping})")
    if report.get("unevaluated_allowlist_entries"):
        lines.append(
            "  unevaluated allowlist entries (not counted as unused because a project "
            "errored; the run error still blocks): "
            + ", ".join(report["unevaluated_allowlist_entries"])
        )
    if report["unused_allowlist_entries"]:
        lines.append(
            "  unused allowlist entries (block release): "
            + ", ".join(report["unused_allowlist_entries"])
        )
    return "\n".join(lines) + "\n"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Diff check --json behavior across two released bundles over the pinned pilot corpus "
            "(chainlink #227). Exits nonzero on an unmapped exit-code, condition, or finding change."
        )
    )
    parser.add_argument("--baseline", required=True, type=Path, help="previous release ligature.pyz")
    parser.add_argument("--candidate", required=True, type=Path, help="new release ligature.pyz")
    parser.add_argument("--corpus", required=True, type=Path, help="corpus JSON file (see module docstring)")
    parser.add_argument(
        "--allowlist",
        type=Path,
        default=None,
        help="allowlist JSON mapping reviewed differences to changelog entries/decision records",
    )
    parser.add_argument(
        "--scope",
        choices=ALLOWLIST_SCOPES,
        default="pilot",
        help="expected allowlist file scope (default: pilot; corpus gate passes repo-corpus)",
    )
    parser.add_argument(
        "--revalidate",
        action="store_true",
        help="opt into expensive Kani/Verus revalidation; off by default",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=1800.0,
        metavar="SECONDS",
        help="per check invocation timeout (default: 1800)",
    )
    parser.add_argument("--out", type=Path, default=None, help="write the JSON report here instead of stdout")
    parser.add_argument("--quiet", action="store_true", help="suppress the human-readable summary on stderr")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        corpus_path = args.corpus.resolve()
        entries = load_corpus(corpus_path)
        allowlist = load_allowlist(args.allowlist, scope=args.scope)
        baseline = bundle_from_path(args.baseline)
        candidate = bundle_from_path(args.candidate)
        report = build_report(
            baseline=baseline,
            candidate=candidate,
            entries=entries,
            corpus_dir=corpus_path.parent,
            allowlist=allowlist,
            revalidate=args.revalidate,
            timeout=args.timeout,
            environ=os.environ,
        )
    except ReleaseDiffError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    text = json.dumps(report, sort_keys=True, indent=2) + "\n"
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    if not args.quiet:
        sys.stderr.write(_summary_text(report))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
