#!/usr/bin/env python3
"""Deterministic repo-hosted release-diff corpus and release gate (chainlink #302).

The golden inputs live under ``tests/fixtures/release_diff/repo_corpus/`` and
are materialized into fresh temporary Git repositories with frozen author /
committer identities, timestamps, branch, message and relative paths, so the
same inputs produce the same commit hash everywhere.  Each case is then run
through ``scripts/release_diff.py`` with the previous and candidate bundles,
revalidation off, and an explicit per-binary reinstall step: the bundle under
test installs its own fresh export before ``check --json`` runs.  That keeps
``ci/manifest/installation.json``'s adjudicator pin from being reported as a
behavior difference between the two releases.

The committed ``expected.json`` pins the baseline bundle's release identity
(``version``, artifact ``sha256`` and attested ``content_hash``), each case's
input tree hash, file hashes, Git commit, and the baseline bundle's observable
``check --json`` fingerprint.  Regeneration must reproduce all of them exactly;
changing a fixture or rolling the baseline forward is a reviewed act
(``--update-expected`` rewrites ``expected.json`` for review and never runs
during verification).  A supplied baseline whose identity differs from the pin
blocks the gate with exit 1 even when the observations coincide.

Publication is blocked (exit 1) on any execution error, unmapped difference,
unused allowlist entry, registration/regeneration mismatch, or baseline
observation mismatch.  ``--archive DIR`` writes the report JSON and
``bundle-hashes.json`` (both bundles' artifact SHA-256 and attested content
hash plus the corpus/allowlist hashes) for release records, including a
minimal blocked report (written to ``--out`` too when given) plus the hashes
on early gate/input failure paths, including fixture/git materialization and
release-diff input errors. An unwritable ``--out`` report path only warns and
never replaces the original error or exit code. A failed write to an explicitly
requested ``--archive`` also keeps the gate's verdict and warning, but returns
the distinct archive-write exit code 3 instead of 0/1/2 so a run whose audit
archive is missing is never mistaken for a complete one.

Exit codes: 0 gate passed; 1 gate blocked; 2 usage, fixture or input error;
3 an explicitly requested --archive could not be written.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))
import adjudicator
import release_diff

DEFAULT_GOLDEN_ROOT = ROOT / "tests" / "fixtures" / "release_diff" / "repo_corpus"
DEFAULT_ALLOWLIST = ROOT / "release-diff-corpus-allowlist.json"
ALLOWLIST_SCOPE = "repo-corpus"
SCHEMA_VERSION = "1.0"
CASE_NAME_RE = re.compile(r"^[a-z][a-z0-9-]*$")
PROJECT_NAME_RE = re.compile(r"^[a-z][a-z0-9-]*$")


class CorpusError(Exception):
    """A fixture/manifest/usage error (exit 2)."""


class GateBlocked(Exception):
    """A release-gate failure that must block publication (exit 1)."""


ARCHIVE_WRITE_FAILED = 3


class _ArchiveNotWrittenError(CorpusError):
    """Original gate error preserved, but its archive was not written (exit 3)."""


@dataclass(frozen=True)
class GitMetadata:
    branch: str
    author_name: str
    author_email: str
    committer_name: str
    committer_email: str
    commit_date: str
    commit_message: str

    def as_expected(self) -> dict:
        return {
            "branch": self.branch,
            "author_name": self.author_name,
            "author_email": self.author_email,
            "committer_name": self.committer_name,
            "committer_email": self.committer_email,
            "commit_date": self.commit_date,
            "commit_message": self.commit_message,
        }


@dataclass(frozen=True)
class GoldenCase:
    name: str
    mode: str
    project: str
    descriptor: str
    inputs: Path


@dataclass(frozen=True)
class MaterializedCase:
    case: GoldenCase
    path: Path
    git_commit: str
    inputs_sha256: str
    files: dict[str, str]


def _sha256_bytes(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    return _sha256_bytes(path.read_bytes())


def _maybe_sha256_file(path: Path) -> str | None:
    try:
        return _sha256_file(path)
    except OSError:
        return None


def _load_json(path: Path) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise CorpusError(f"cannot read {path}: {exc}") from exc
    except UnicodeDecodeError as exc:
        raise CorpusError(f"{path} is not valid UTF-8: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise CorpusError(f"{path} is not valid JSON: {exc}") from exc
    except ValueError as exc:
        raise CorpusError(f"{path} is not valid JSON: {exc}") from exc


def load_manifest(golden_root: Path) -> tuple[GitMetadata, list[GoldenCase]]:
    document = _load_json(golden_root / "manifest.json")
    if not isinstance(document, dict) or document.get("schema_version") != SCHEMA_VERSION:
        raise CorpusError(f"{golden_root / 'manifest.json'}: expected schema_version {SCHEMA_VERSION!r}")
    git_raw = document.get("git")
    if not isinstance(git_raw, dict):
        raise CorpusError("manifest.json: 'git' must be an object with the frozen metadata")
    git_fields = (
        "branch",
        "author_name",
        "author_email",
        "committer_name",
        "committer_email",
        "commit_date",
        "commit_message",
    )
    for field in git_fields:
        if not isinstance(git_raw.get(field), str) or not git_raw[field]:
            raise CorpusError(f"manifest.json: git.{field} must be a non-empty string")
    git = GitMetadata(**{field: git_raw[field] for field in git_fields})
    cases_raw = document.get("cases")
    if not isinstance(cases_raw, list) or not cases_raw:
        raise CorpusError("manifest.json: 'cases' must be a non-empty list")
    cases: list[GoldenCase] = []
    seen: set[str] = set()
    for index, raw in enumerate(cases_raw):
        if not isinstance(raw, dict):
            raise CorpusError(f"manifest.json: case #{index} is not an object")
        name = raw.get("name")
        if not isinstance(name, str) or not CASE_NAME_RE.fullmatch(name) or name in seen:
            raise CorpusError(f"manifest.json: case #{index} has invalid/duplicate name {name!r}")
        seen.add(name)
        mode = raw.get("mode")
        if mode not in ("greenfield", "port"):
            raise CorpusError(f"manifest.json: case {name!r} mode must be 'greenfield' or 'port'")
        project = raw.get("project")
        if not isinstance(project, str) or not PROJECT_NAME_RE.fullmatch(project):
            raise CorpusError(f"manifest.json: case {name!r} has invalid project name {project!r}")
        descriptor = raw.get("descriptor", "project-descriptor.json")
        if (
            not isinstance(descriptor, str)
            or not descriptor
            or Path(descriptor).is_absolute()
            or ".." in Path(descriptor).parts
        ):
            raise CorpusError(f"manifest.json: case {name!r} descriptor must be workspace-relative")
        inputs = golden_root / "cases" / name
        if not inputs.is_dir():
            raise CorpusError(f"manifest.json: case {name!r} input directory is missing: {inputs}")
        cases.append(GoldenCase(name=name, mode=mode, project=project, descriptor=descriptor, inputs=inputs))
    return git, cases


def case_files(case: GoldenCase) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    for path in sorted(case.inputs.rglob("*")):
        if path.is_symlink():
            raise CorpusError(f"golden case {case.name!r}: symlinks are not allowed: {path}")
        if path.is_dir():
            continue
        if not path.is_file():
            raise CorpusError(f"golden case {case.name!r}: unsupported input entry: {path}")
        rel = path.relative_to(case.inputs).as_posix()
        files[rel] = path.read_bytes()
    if not files:
        raise CorpusError(f"golden case {case.name!r} has no input files")
    return files


def input_tree_digest(files: Mapping[str, bytes]) -> str:
    digest = hashlib.sha256()
    for rel in sorted(files):
        content = files[rel]
        digest.update(b"file\0")
        digest.update(rel.encode("utf-8"))
        digest.update(b"\0")
        digest.update(str(len(content)).encode("ascii"))
        digest.update(b"\0")
        digest.update(hashlib.sha256(content).digest())
    return "sha256:" + digest.hexdigest()


def _git_env(metadata: GitMetadata) -> dict[str, str]:
    # A deliberately minimal environment: the invoking user's git config
    # (identity, signing, autocrlf, hooks, LFS filters) cannot change the
    # pinned tree or commit.
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": tempfile.gettempdir(),
        "LC_ALL": "C",
        "LANG": "C",
        "TZ": "UTC",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_AUTHOR_NAME": metadata.author_name,
        "GIT_AUTHOR_EMAIL": metadata.author_email,
        "GIT_COMMITTER_NAME": metadata.committer_name,
        "GIT_COMMITTER_EMAIL": metadata.committer_email,
        "GIT_AUTHOR_DATE": metadata.commit_date,
        "GIT_COMMITTER_DATE": metadata.commit_date,
    }


def _git(directory: Path, args: Sequence[str], env: Mapping[str, str]) -> subprocess.CompletedProcess:
    completed = subprocess.run(
        ["git", "-C", str(directory), *args],
        capture_output=True,
        text=True,
        env=dict(env),
        check=False,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()
        raise CorpusError(f"git {' '.join(args)} failed in {directory}: {detail}")
    return completed


def materialize_case(case: GoldenCase, destination: Path, metadata: GitMetadata) -> MaterializedCase:
    files = case_files(case)
    destination.mkdir(parents=True, exist_ok=True)
    for rel in sorted(files):
        target = destination / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(files[rel])
        target.chmod(0o644)
    env = _git_env(metadata)
    _git(destination, ["init", "--template=", "-q", "-b", metadata.branch], env)
    _git(destination, ["add", "--all", "--force"], env)
    _git(
        destination,
        [
            "-c", f"user.name={metadata.author_name}",
            "-c", f"user.email={metadata.author_email}",
            "-c", "commit.gpgsign=false",
            "-c", "core.autocrlf=false",
            "commit",
            "--no-gpg-sign",
            "-q",
            "-m",
            metadata.commit_message,
        ],
        env,
    )
    commit = _git(destination, ["rev-parse", "HEAD"], env).stdout.strip()
    return MaterializedCase(
        case=case,
        path=destination,
        git_commit=commit,
        inputs_sha256=input_tree_digest(files),
        files={rel: _sha256_bytes(files[rel]) for rel in sorted(files)},
    )


def materialize_all(
    golden_root: Path, destination_root: Path
) -> tuple[GitMetadata, list[MaterializedCase]]:
    metadata, cases = load_manifest(golden_root)
    materialized = [
        materialize_case(case, destination_root / case.name, metadata) for case in cases
    ]
    return metadata, materialized


def expected_document(materialized: Sequence[MaterializedCase], report: Mapping) -> dict:
    observations = {
        project["name"]: project.get("baseline")
        for project in report.get("projects", [])
        if isinstance(project, dict) and isinstance(project.get("name"), str)
    }
    cases: dict[str, dict] = {}
    for item in materialized:
        name = item.case.name
        if observations.get(name) is None:
            raise GateBlocked(
                f"baseline observation missing for case {name!r}; the bundle failed before check --json"
            )
        cases[name] = {
            "inputs_sha256": item.inputs_sha256,
            "git_commit": item.git_commit,
            "files": dict(item.files),
            "baseline": observations[name],
        }
    baseline_record = report.get("baseline") or {}
    return {
        "schema_version": SCHEMA_VERSION,
        "baseline": {
            "version": baseline_record.get("version"),
            "sha256": baseline_record.get("sha256"),
            "content_hash": baseline_record.get("content_hash"),
        },
        "cases": cases,
    }


def load_expected(golden_root: Path) -> tuple[Path, dict]:
    path = golden_root / "expected.json"
    document = _load_json(path)
    if not isinstance(document, dict) or document.get("schema_version") != SCHEMA_VERSION:
        raise CorpusError(f"{path}: expected schema_version {SCHEMA_VERSION!r}")
    cases = document.get("cases")
    if not isinstance(cases, dict):
        raise CorpusError(f"{path}: 'cases' must be an object")
    return path, document


def verify_regeneration(materialized: Sequence[MaterializedCase], expected: Mapping) -> None:
    expected_cases = expected.get("cases")
    if not isinstance(expected_cases, Mapping):
        raise CorpusError("expected.json: 'cases' must be an object")
    problems: list[str] = []
    materialized_names = {item.case.name for item in materialized}
    for extra in sorted(set(expected_cases) - materialized_names):
        problems.append(f"expected case {extra!r} has no golden input directory")
    for item in materialized:
        name = item.case.name
        record = expected_cases.get(name)
        if not isinstance(record, Mapping):
            problems.append(f"{name}: missing from expected.json")
            continue
        if record.get("inputs_sha256") != item.inputs_sha256:
            problems.append(
                f"{name}: input tree hash drift (pinned {record.get('inputs_sha256')}, "
                f"regenerated {item.inputs_sha256})"
            )
        if record.get("files") != item.files:
            problems.append(f"{name}: input file hashes differ from expected.json")
        if record.get("git_commit") != item.git_commit:
            problems.append(
                f"{name}: git commit drift (pinned {record.get('git_commit')}, "
                f"regenerated {item.git_commit})"
            )
    if problems:
        raise GateBlocked(
            "golden corpus regeneration does not equal the committed expectation; review the "
            "fixture change and regenerate deliberately with --update-expected:\n  - "
            + "\n  - ".join(problems)
        )


def _baseline_identity_label(record: Mapping) -> str:
    version = record.get("version")
    version_text = str(version) if version is not None else "unknown version"
    sha256 = record.get("sha256")
    content_hash = record.get("content_hash")
    parts = [version_text, f"artifact {sha256}"]
    if content_hash is not None:
        parts.append(f"content_hash {content_hash}")
    return " (".join([parts[0], ", ".join(parts[1:]) + ")"])


def verify_baseline_identity(expected: Mapping, report: Mapping) -> None:
    """Require the supplied baseline to be the bundle that made the pins."""
    pinned = expected.get("baseline")
    if not isinstance(pinned, Mapping):
        raise GateBlocked(
            "expected.json does not pin a baseline identity; run --update-expected "
            "with the published bundle in its own reviewed commit"
        )
    actual = report.get("baseline")
    if not isinstance(actual, Mapping):
        raise GateBlocked("release-diff report does not record the baseline identity")
    fields = ("version", "sha256", "content_hash")
    if any(pinned.get(field) != actual.get(field) for field in fields):
        raise GateBlocked(
            f"baseline identity drift: pins were made for "
            f"{_baseline_identity_label(pinned)}; supplied baseline is "
            f"{_baseline_identity_label(actual)}; after publishing run "
            "--update-expected with the published bundle in its own reviewed commit"
        )


def _json_type_name(value: object) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, list):
        return "array"
    if isinstance(value, str):
        return "string"
    if isinstance(value, (int, float)):
        return "number"
    return type(value).__name__


_HASH_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_PROJECT_STATUSES = ("unchanged", "mapped", "unmapped", "error")
_DIFFERENCE_KINDS = (
    "exit-code",
    "condition-added",
    "condition-removed",
    "finding-added",
    "finding-removed",
    "severity-change",
    "run-error",
)
_SUMMARY_COUNTERS = (
    "projects",
    "unchanged",
    "mapped",
    "unmapped",
    "errors",
    "differences",
    "unmapped_differences",
    "unused_allowlist_entries",
    "unevaluated_allowlist_entries",
)


def _require_report_key(container: Mapping, key: str, path: str) -> object:
    if key not in container:
        raise CorpusError(f"release_diff report field '{path}' is missing")
    return container[key]


def _require_report_string(
    container: Mapping,
    key: str,
    path: str,
    *,
    allow_none: bool = False,
    non_empty: bool = False,
) -> str | None:
    value = _require_report_key(container, key, path)
    if allow_none and value is None:
        return None
    if not isinstance(value, str):
        expected = "a string or null" if allow_none else "a string"
        raise CorpusError(
            f"release_diff report field '{path}' must be {expected}, got "
            f"{_json_type_name(value)}"
        )
    if non_empty and not value:
        raise CorpusError(f"release_diff report field '{path}' must be a non-empty string")
    return value


def _validate_bundle_identity_record(record: Mapping, label: str) -> None:
    _require_report_string(record, "version", f"{label}.version", non_empty=True)
    sha256 = _require_report_string(record, "sha256", f"{label}.sha256", non_empty=True)
    assert isinstance(sha256, str)
    if not _HASH_RE.fullmatch(sha256):
        raise CorpusError(
            f"release_diff report field '{label}.sha256' must be a sha256 digest, "
            f"got {sha256!r}"
        )
    if "content_hash" not in record:
        raise CorpusError(f"release_diff report field '{label}.content_hash' is missing")
    content_hash = record["content_hash"]
    if content_hash is not None and (
        not isinstance(content_hash, str) or not _HASH_RE.fullmatch(content_hash)
    ):
        raise CorpusError(
            f"release_diff report field '{label}.content_hash' must be null or a "
            f"sha256 digest, got {content_hash!r}"
        )


def _validate_difference(index: int, difference_index: int, difference: Mapping) -> None:
    path = f"projects[{index}].differences[{difference_index}]"
    if "mapped_by" in difference:
        mapped_by = difference["mapped_by"]
        if not isinstance(mapped_by, list):
            raise CorpusError(
                f"release_diff report field '{path}.mapped_by' must be a JSON array, "
                f"got {_json_type_name(mapped_by)}"
            )
        for mapping_index, item in enumerate(mapped_by):
            if not isinstance(item, str) or not item:
                raise CorpusError(
                    f"release_diff report field '{path}.mapped_by[{mapping_index}]' "
                    f"must be a non-empty string, got {_json_type_name(item)}"
                )
    kind = _require_report_string(difference, "kind", f"{path}.kind", non_empty=True)
    assert isinstance(kind, str)
    if kind not in _DIFFERENCE_KINDS:
        raise CorpusError(
            f"release_diff report field '{path}.kind' has unknown kind {kind!r}"
        )
    if kind != "run-error" and "mapped_by" not in difference:
        raise CorpusError(f"release_diff report field '{path}.mapped_by' is missing")
    if kind == "severity-change":
        _require_report_string(difference, "gate_id", f"{path}.gate_id", allow_none=True)
        _require_report_string(difference, "subject", f"{path}.subject", allow_none=True)
        if "dedup_key" in difference:
            _require_report_string(
                difference, "dedup_key", f"{path}.dedup_key", allow_none=True
            )
        for field in ("from", "to"):
            value = _require_report_key(difference, field, f"{path}.{field}")
            if isinstance(value, str):
                continue
            if (
                isinstance(value, list)
                and value
                and all(isinstance(item, str) for item in value)
            ):
                continue
            raise CorpusError(
                f"release_diff report field '{path}.{field}' must be a string or a "
                f"non-empty array of strings, got {_json_type_name(value)}"
            )
    elif kind in ("finding-added", "finding-removed"):
        for field in ("gate_id", "subject", "dedup_key", "severity"):
            _require_report_string(
                difference, field, f"{path}.{field}", allow_none=True
            )
        finding = _require_report_key(difference, "finding", f"{path}.finding")
        if not isinstance(finding, dict):
            raise CorpusError(
                f"release_diff report field '{path}.finding' must be a JSON object, "
                f"got {_json_type_name(finding)}"
            )
        for field in ("severity", "gate_id", "subject", "dedup_key"):
            _require_report_string(
                finding, field, f"{path}.finding.{field}", allow_none=True
            )
    elif kind in ("condition-added", "condition-removed"):
        _require_report_string(
            difference, "condition", f"{path}.condition", non_empty=True
        )
    elif kind == "exit-code":
        for field in ("from", "to"):
            value = _require_report_key(difference, field, f"{path}.{field}")
            if not isinstance(value, int) or isinstance(value, bool):
                raise CorpusError(
                    f"release_diff report field '{path}.{field}' must be an integer, "
                    f"got {_json_type_name(value)}"
                )
    elif kind == "run-error":
        _require_report_string(difference, "stage", f"{path}.stage", non_empty=True)
        _require_report_string(difference, "message", f"{path}.message", non_empty=True)


def _validate_observation(index: int, label: str, project: Mapping) -> None:
    path = f"projects[{index}].{label}"
    if label not in project:
        raise CorpusError(f"release_diff report field '{path}' is missing")
    observation = project[label]
    if not isinstance(observation, dict):
        raise CorpusError(
            f"release_diff report field '{path}' must be a JSON object, got "
            f"{_json_type_name(observation)}"
        )
    for field in ("exit_code", "reported_exit_code"):
        value = _require_report_key(observation, field, f"{path}.{field}")
        if not isinstance(value, int) or isinstance(value, bool):
            raise CorpusError(
                f"release_diff report field '{path}.{field}' must be an integer, got "
                f"{_json_type_name(value)}"
            )
    if observation["reported_exit_code"] != observation["exit_code"]:
        raise CorpusError(
            f"release_diff report field '{path}.reported_exit_code' "
            f"({observation['reported_exit_code']}) disagrees with "
            f"'{path}.exit_code' ({observation['exit_code']})"
        )
    conditions = _require_report_key(observation, "conditions", f"{path}.conditions")
    if not isinstance(conditions, list):
        raise CorpusError(
            f"release_diff report field '{path}.conditions' must be a JSON array, got "
            f"{_json_type_name(conditions)}"
        )
    for condition_index, condition in enumerate(conditions):
        if not isinstance(condition, str):
            raise CorpusError(
                f"release_diff report field '{path}.conditions[{condition_index}]' "
                f"must be a string, got {_json_type_name(condition)}"
            )
    findings = _require_report_key(observation, "findings", f"{path}.findings")
    if not isinstance(findings, list):
        raise CorpusError(
            f"release_diff report field '{path}.findings' must be a JSON array, got "
            f"{_json_type_name(findings)}"
        )
    for finding_index, finding in enumerate(findings):
        finding_path = f"{path}.findings[{finding_index}]"
        if not isinstance(finding, dict):
            raise CorpusError(
                f"release_diff report field '{finding_path}' must be a JSON object, got "
                f"{_json_type_name(finding)}"
            )
        for field in ("severity", "gate_id", "subject", "dedup_key"):
            value = _require_report_key(finding, field, f"{finding_path}.{field}")
            if value is not None and not isinstance(value, str):
                raise CorpusError(
                    f"release_diff report field '{finding_path}.{field}' must be a "
                    f"string or null, got {_json_type_name(value)}"
                )


def validate_report_fields(report: Mapping) -> None:
    """Reject malformed report fields before any gate processing consumes them."""
    projects = report.get("projects")
    if not isinstance(projects, list):
        raise CorpusError(
            "release_diff report field 'projects' must be a JSON array, got "
            f"{_json_type_name(projects)}"
        )
    for field in ("baseline", "candidate"):
        value = report.get(field)
        if not isinstance(value, dict):
            raise CorpusError(
                f"release_diff report field {field!r} must be a JSON object, got "
                f"{_json_type_name(value)}"
            )
    _validate_bundle_identity_record(report["baseline"], "baseline")
    _validate_bundle_identity_record(report["candidate"], "candidate")
    for index, project in enumerate(projects):
        if not isinstance(project, dict):
            raise CorpusError(
                f"release_diff report field 'projects[{index}]' must be a JSON object, got "
                f"{_json_type_name(project)}"
            )
        _require_report_string(
            project, "name", f"projects[{index}].name", non_empty=True
        )
        status = _require_report_string(
            project, "status", f"projects[{index}].status", non_empty=True
        )
        assert isinstance(status, str)
        if status not in _PROJECT_STATUSES:
            raise CorpusError(
                f"release_diff report field 'projects[{index}].status' must be one "
                f"of {', '.join(_PROJECT_STATUSES)}, got {status!r}"
            )
        differences = _require_report_key(
            project, "differences", f"projects[{index}].differences"
        )
        if not isinstance(differences, list):
            raise CorpusError(
                f"release_diff report field 'projects[{index}].differences' must be a "
                f"JSON array, got {_json_type_name(differences)}"
            )
        for difference_index, difference in enumerate(differences):
            if not isinstance(difference, dict):
                raise CorpusError(
                    f"release_diff report field "
                    f"'projects[{index}].differences[{difference_index}]' must be a "
                    f"JSON object, got {_json_type_name(difference)}"
                )
            _validate_difference(index, difference_index, difference)
        if status != "error":
            for label in ("baseline", "candidate"):
                _validate_observation(index, label, project)
        if "reinstall_skipped" in project:
            skipped = project["reinstall_skipped"]
            if not isinstance(skipped, list):
                raise CorpusError(
                    f"release_diff report field 'projects[{index}].reinstall_skipped' "
                    f"must be a JSON array, got {_json_type_name(skipped)}"
                )
            for skipped_index, item in enumerate(skipped):
                if not isinstance(item, dict):
                    raise CorpusError(
                        f"release_diff report field "
                        f"'projects[{index}].reinstall_skipped[{skipped_index}]' must "
                        f"be a JSON object, got {_json_type_name(item)}"
                    )
                _require_report_string(
                    item,
                    "label",
                    f"projects[{index}].reinstall_skipped[{skipped_index}].label",
                    non_empty=True,
                )
                _require_report_string(
                    item,
                    "reason",
                    f"projects[{index}].reinstall_skipped[{skipped_index}].reason",
                    non_empty=True,
                )
                if "detail" in item:
                    _require_report_string(
                        item,
                        "detail",
                        f"projects[{index}].reinstall_skipped[{skipped_index}].detail",
                    )
    summary = report.get("summary")
    if not isinstance(summary, dict):
        raise CorpusError(
            "release_diff report field 'summary' must be a JSON object, got "
            f"{_json_type_name(summary)}"
        )
    for field in _SUMMARY_COUNTERS:
        value = _require_report_key(summary, field, f"summary.{field}")
        if (
            not isinstance(value, int)
            or isinstance(value, bool)
            or value < 0
        ):
            raise CorpusError(
                f"release_diff report field 'summary.{field}' must be a "
                f"non-negative integer, got {_json_type_name(value)}"
            )
    for field in ("unused_allowlist_entries", "unevaluated_allowlist_entries"):
        value = report.get(field)
        if not isinstance(value, list):
            raise CorpusError(
                f"release_diff report field {field!r} must be a JSON array, got "
                f"{_json_type_name(value)}"
            )
        for entry_index, entry in enumerate(value):
            if not isinstance(entry, str):
                raise CorpusError(
                    f"release_diff report field {field!r}[{entry_index}] must be a "
                    f"string, got {_json_type_name(entry)}"
                )
    if not isinstance(report.get("ok"), bool):
        raise CorpusError(
            "release_diff report field 'ok' must be a boolean, got "
            f"{_json_type_name(report.get('ok'))}"
        )


def _is_sha256(value: object) -> bool:
    return isinstance(value, str) and _HASH_RE.fullmatch(value) is not None


def _candidate_identity_evidence(
    candidate: Path,
) -> tuple[dict[str, str | None], list[str]]:
    """Read the candidate's identity from its bytes, embedded attestation and
    release sidecar independently of the report producer.

    Returns ``(truth, problems)``. ``truth`` holds the best independent values
    for ``version``, ``sha256`` and ``content_hash``; ``problems`` lists any
    absent, invalid or contradictory evidence. Never raises for bad evidence:
    the caller fails closed on either list.
    """
    problems: list[str] = []
    truth: dict[str, str | None] = {
        "version": None,
        "sha256": None,
        "content_hash": None,
    }
    try:
        artifact_bytes = candidate.read_bytes()
    except OSError as exc:
        problems.append(f"cannot read candidate artifact {candidate}: {exc}")
        return truth, problems
    artifact_sha256 = "sha256:" + hashlib.sha256(artifact_bytes).hexdigest()
    truth["sha256"] = artifact_sha256

    provenance_path = candidate.parent / "PROVENANCE.json"
    provenance: dict | None = None
    try:
        raw_provenance = json.loads(provenance_path.read_text(encoding="utf-8"))
    except OSError as exc:
        problems.append(f"missing or unreadable release provenance {provenance_path}: {exc}")
    except UnicodeDecodeError as exc:
        problems.append(
            f"invalid release provenance {provenance_path}: not valid UTF-8: {exc}"
        )
    except json.JSONDecodeError as exc:
        problems.append(f"invalid release provenance {provenance_path}: {exc}")
    except ValueError as exc:
        problems.append(f"invalid release provenance {provenance_path}: {exc}")
    else:
        if not isinstance(raw_provenance, dict):
            problems.append(
                f"invalid release provenance {provenance_path}: expected a JSON object"
            )
        else:
            provenance = raw_provenance
            required_strings = (
                "provenance_version",
                "product_name",
                "product_version",
                "artifact",
                "artifact_sha256",
                "content_hash",
            )
            for field in required_strings:
                value = provenance.get(field)
                if not isinstance(value, str) or not value:
                    problems.append(
                        f"release provenance {provenance_path} field {field!r} must be "
                        f"a non-empty string, got {value!r}"
                    )
            if isinstance(provenance.get("product_version"), str) and provenance["product_version"]:
                truth["version"] = provenance["product_version"]
            artifact_name = provenance.get("artifact")
            if isinstance(artifact_name, str) and artifact_name and artifact_name != candidate.name:
                problems.append(
                    f"release provenance {provenance_path} names artifact "
                    f"{artifact_name!r}, but supplied bundle is {candidate.name!r}"
                )
            recorded_sha = provenance.get("artifact_sha256")
            if not _is_sha256(recorded_sha):
                problems.append(
                    f"release provenance {provenance_path} field 'artifact_sha256' "
                    f"must be a sha256 digest, got {recorded_sha!r}"
                )
            elif recorded_sha != artifact_sha256:
                problems.append(
                    f"provenance artifact_sha256 mismatch: provenance records "
                    f"{recorded_sha!r}, bytes hash to {artifact_sha256!r}"
                )
            recorded_content = provenance.get("content_hash")
            if not _is_sha256(recorded_content):
                problems.append(
                    f"release provenance {provenance_path} field 'content_hash' "
                    f"must be a sha256 digest, got {recorded_content!r}"
                )

    embedded: dict | None = None
    computed_content_hash: str | None = None
    computed_manifest: dict[str, str] | None = None
    try:
        computed_content_hash, computed_manifest = adjudicator.compute_content_hash(candidate)
    except (OSError, zipfile.BadZipFile) as exc:
        problems.append(f"cannot read candidate archive {candidate}: {exc}")
    try:
        with zipfile.ZipFile(candidate) as archive:
            raw_attestation = archive.read(adjudicator.ATTESTATION_ARCNAME)
    except (OSError, KeyError, zipfile.BadZipFile) as exc:
        problems.append(
            f"candidate embeds no readable {adjudicator.ATTESTATION_ARCNAME}: {exc}"
        )
    else:
        try:
            parsed = json.loads(raw_attestation.decode("utf-8"))
        except UnicodeDecodeError as exc:
            problems.append(
                f"embedded build attestation is not valid UTF-8: {exc}"
            )
        except json.JSONDecodeError as exc:
            problems.append(f"embedded build attestation is not valid JSON: {exc}")
        except ValueError as exc:
            problems.append(f"embedded build attestation is not valid JSON: {exc}")
        else:
            if not isinstance(parsed, dict):
                problems.append("embedded build attestation must be a JSON object")
            else:
                embedded = parsed
                embedded_version = embedded.get("product_version")
                if not isinstance(embedded_version, str) or not embedded_version:
                    problems.append(
                        "embedded build attestation field 'product_version' must be "
                        f"a non-empty string, got {embedded_version!r}"
                    )
                else:
                    truth["version"] = embedded_version
                embedded_content = embedded.get("content_hash")
                if not _is_sha256(embedded_content):
                    problems.append(
                        "embedded build attestation field 'content_hash' must be a "
                        f"sha256 digest, got {embedded_content!r}"
                    )
                embedded_manifest = embedded.get("bundle_manifest")
                if not isinstance(embedded_manifest, dict):
                    problems.append(
                        "embedded build attestation field 'bundle_manifest' must be a JSON object"
                    )
                elif computed_manifest is not None and embedded_manifest != computed_manifest:
                    problems.append(
                        "embedded build attestation bundle_manifest does not match "
                        "the candidate archive contents"
                    )
                if computed_content_hash is not None:
                    truth["content_hash"] = computed_content_hash
                    if embedded_content != computed_content_hash:
                        problems.append(
                            "attested content_hash mismatch: embedded build attestation "
                            f"records {embedded_content!r}, archive hashes to "
                            f"{computed_content_hash!r}"
                        )
                embedded_name = embedded.get("product_name")
                if not isinstance(embedded_name, str) or not embedded_name:
                    problems.append(
                        "embedded build attestation field 'product_name' must be a "
                        f"non-empty string, got {embedded_name!r}"
                    )
                if provenance is not None:
                    if (
                        isinstance(embedded_version, str)
                        and embedded_version
                        and isinstance(provenance.get("product_version"), str)
                        and embedded_version != provenance["product_version"]
                    ):
                        problems.append(
                            "embedded product_version contradicts release provenance: "
                            f"embedded {embedded_version!r}, provenance "
                            f"{provenance.get('product_version')!r}"
                        )
                    if (
                        isinstance(embedded_content, str)
                        and isinstance(provenance.get("content_hash"), str)
                        and embedded_content != provenance.get("content_hash")
                    ):
                        problems.append(
                            "embedded content_hash contradicts release provenance: "
                            f"embedded {embedded_content!r}, provenance "
                            f"{provenance.get('content_hash')!r}"
                        )
                    if (
                        isinstance(embedded_name, str)
                        and embedded_name
                        and isinstance(provenance.get("product_name"), str)
                        and embedded_name != provenance.get("product_name")
                    ):
                        problems.append(
                            "embedded product_name contradicts release provenance: "
                            f"embedded {embedded_name!r}, provenance "
                            f"{provenance.get('product_name')!r}"
                        )
    return truth, problems


def reconcile_report(report: Mapping, allowlist: Sequence[Mapping]) -> None:
    """Recompute differences, mappings, summary counters and the verdict from
    project observations and outcomes, rejecting any report that contradicts
    its own evidence."""
    problems: list[str] = []
    projects = report["projects"]
    used_allowlist: set[int] = set()
    has_errors = False
    for index, project in enumerate(projects):
        status = project["status"]
        differences = project["differences"]
        if status == "error":
            has_errors = True
            if not differences:
                problems.append(
                    f"projects[{index}].status is 'error' but it records no run-error differences"
                )
            for difference_index, difference in enumerate(differences):
                path = f"projects[{index}].differences[{difference_index}]"
                if difference.get("kind") != "run-error":
                    problems.append(
                        f"{path}.kind is {difference.get('kind')!r} on an errored project "
                        "(expected 'run-error')"
                    )
                if difference.get("mapped_by"):
                    problems.append(
                        f"{path}.mapped_by must be empty on an errored project"
                    )
            continue
        for difference_index, difference in enumerate(differences):
            if difference.get("kind") == "run-error":
                problems.append(
                    f"projects[{index}].differences[{difference_index}] is a run-error on "
                    f"a project whose status is {status!r}"
                )
        _validate_observation(index, "baseline", project)
        _validate_observation(index, "candidate", project)
        recomputed_differences = release_diff.diff_fingerprints(
            project["baseline"], project["candidate"]
        )
        expected_mapped, used = release_diff.map_differences(
            project["name"], recomputed_differences, allowlist
        )
        used_allowlist |= used
        if differences != expected_mapped:
            reported_count = len(differences)
            expected_count = len(expected_mapped)
            if reported_count != expected_count:
                problems.append(
                    f"projects[{index}].differences reports {reported_count} "
                    f"difference(s) but baseline/candidate observations recompute "
                    f"{expected_count}"
                )
            for difference_index in range(min(reported_count, expected_count)):
                actual = differences[difference_index]
                expected = expected_mapped[difference_index]
                if actual != expected:
                    problems.append(
                        f"projects[{index}].differences[{difference_index}] reports "
                        f"{actual!r} but baseline/candidate observations recompute "
                        f"{expected!r}"
                    )
        expected_status = release_diff.project_status(expected_mapped)
        if status != expected_status:
            problems.append(
                f"projects[{index}].status is {status!r} but its baseline/candidate "
                f"observations and differences imply {expected_status!r}"
            )
        expected_unmapped = sum(
            1 for difference in expected_mapped if not difference.get("mapped_by")
        )
        if "unmapped_differences" not in project:
            problems.append(f"projects[{index}].unmapped_differences is missing")
        else:
            value = project["unmapped_differences"]
            if (
                not isinstance(value, int)
                or isinstance(value, bool)
                or value < 0
                or value != expected_unmapped
            ):
                problems.append(
                    f"projects[{index}].unmapped_differences is {value!r} but its "
                    f"baseline/candidate observations recompute {expected_unmapped}"
                )
        for difference_index, (actual, expected) in enumerate(
            zip(differences, expected_mapped)
        ):
            if actual.get("mapped_by") != expected.get("mapped_by"):
                problems.append(
                    f"projects[{index}].differences[{difference_index}].mapped_by "
                    f"reports {actual.get('mapped_by')!r} but allowlist evidence "
                    f"gives {expected.get('mapped_by')!r}"
                )
    unmatched = [
        release_diff.allowlist_entry_label(entry, index)
        for index, entry in enumerate(allowlist)
        if index not in used_allowlist
    ]
    if has_errors:
        expected_unused: list[str] = []
        expected_unevaluated = unmatched
    else:
        expected_unused = unmatched
        expected_unevaluated = []
    if list(report["unused_allowlist_entries"]) != expected_unused:
        problems.append(
            "unused_allowlist_entries reports "
            f"{list(report['unused_allowlist_entries'])!r} but allowlist evidence "
            f"gives {expected_unused!r}"
        )
    if list(report["unevaluated_allowlist_entries"]) != expected_unevaluated:
        problems.append(
            "unevaluated_allowlist_entries reports "
            f"{list(report['unevaluated_allowlist_entries'])!r} but allowlist "
            f"evidence gives {expected_unevaluated!r}"
        )
    counts, ok = release_diff.summarize_projects(
        projects,
        unused_allowlist_entries=expected_unused,
        unevaluated_allowlist_entries=expected_unevaluated,
    )
    for field in _SUMMARY_COUNTERS:
        reported_count = report["summary"][field]
        if reported_count != counts[field]:
            problems.append(
                f"summary.{field} reports {reported_count!r} but project evidence "
                f"recomputes {counts[field]!r}"
            )
    if report["ok"] != ok:
        problems.append(
            f"ok reports {report['ok']!r} but project evidence recomputes {ok!r}"
        )
    if problems:
        raise CorpusError(
            "release_diff report contradicts its project evidence: " + "; ".join(problems)
        )


def verify_candidate_identity(candidate: Path, report: Mapping) -> None:
    """Require the report's candidate identity to match independent evidence."""
    truth, evidence_problems = _candidate_identity_evidence(candidate)
    reported = report["candidate"]
    assert isinstance(reported, Mapping)
    mismatches: list[str] = []
    for field in ("version", "sha256", "content_hash"):
        reported_value = reported.get(field)
        supplied_value = truth.get(field)
        if supplied_value is None:
            continue
        if reported_value != supplied_value:
            mismatches.append(
                f"{field} (report {reported_value!r}, supplied {supplied_value!r})"
            )
    parts: list[str] = []
    if mismatches:
        parts.append("candidate identity mismatch: " + "; ".join(mismatches))
    if evidence_problems:
        parts.append("candidate identity evidence invalid: " + "; ".join(evidence_problems))
    if parts:
        raise GateBlocked("; ".join(parts))

def verify_baseline_observations(
    materialized: Sequence[MaterializedCase], expected: Mapping, report: Mapping
) -> list[str]:
    expected_cases = expected.get("cases") or {}
    raw_projects = report.get("projects")
    if not isinstance(raw_projects, list):
        raise CorpusError(
            "release_diff report field 'projects' must be a JSON array, got "
            f"{_json_type_name(raw_projects)}"
        )
    projects = {
        project.get("name"): project
        for project in raw_projects
        if isinstance(project, dict)
    }
    problems: list[str] = []
    for item in materialized:
        name = item.case.name
        project = projects.get(name)
        if not isinstance(project, Mapping):
            problems.append(f"{name}: project missing from release-diff report")
            continue
        if project.get("status") == "error":
            problems.append(f"{name}: execution error: {project.get('error')}")
            continue
        expected_record = expected_cases.get(name) if isinstance(expected_cases, Mapping) else None
        pinned = expected_record.get("baseline") if isinstance(expected_record, Mapping) else None
        if project.get("baseline") != pinned:
            problems.append(
                f"{name}: baseline check --json observation differs from expected.json "
                f"(pinned {json.dumps(pinned, sort_keys=True)}, "
                f"observed {json.dumps(project.get('baseline'), sort_keys=True)})"
            )
    return problems


def _write_corpus(path: Path, materialized: Sequence[MaterializedCase]) -> None:
    projects = [
        {
            "name": item.case.name,
            "root": str(item.path.resolve()),
            "commit": item.git_commit,
            "descriptor": item.case.descriptor,
            "reinstall": {"mode": item.case.mode, "name": item.case.project},
        }
        for item in materialized
    ]
    path.write_text(
        json.dumps({"schema_version": SCHEMA_VERSION, "projects": projects}, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _run_release_diff(
    *,
    baseline: Path,
    candidate: Path,
    corpus: Path,
    allowlist: Path | None,
    report_path: Path,
    timeout: float,
) -> int:
    argv = [
        "--baseline", str(baseline),
        "--candidate", str(candidate),
        "--corpus", str(corpus),
        "--out", str(report_path),
        "--timeout", str(timeout),
        "--quiet",
    ]
    if allowlist is not None:
        argv.extend(["--allowlist", str(allowlist), "--scope", ALLOWLIST_SCOPE])
    return release_diff.main(argv)


def _bundle_hashes(
    golden_root: Path,
    expected_path: Path,
    allowlist: Path | None,
    materialized: Sequence[MaterializedCase],
    report: Mapping,
) -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "baseline": dict(report.get("baseline") or {}),
        "candidate": dict(report.get("candidate") or {}),
        "corpus": {
            "manifest_sha256": _maybe_sha256_file(golden_root / "manifest.json"),
            "expected_sha256": _maybe_sha256_file(expected_path),
            "cases": [
                {
                    "name": item.case.name,
                    "inputs_sha256": item.inputs_sha256,
                    "git_commit": item.git_commit,
                }
                for item in materialized
            ],
        },
        "allowlist": (
            {"path": str(allowlist.resolve()), "sha256": _maybe_sha256_file(allowlist)}
            if allowlist is not None
            else None
        ),
    }


def _report_json(report: Mapping) -> str:
    return json.dumps(report, sort_keys=True, indent=2) + "\n"


def _print_summary(report: Mapping, problems: Sequence[str], quiet: bool) -> None:
    if quiet:
        return
    sys.stderr.write(release_diff._summary_text(report))
    for problem in problems:
        sys.stderr.write(f"  blocked: {problem}\n")


def regenerate(
    *,
    golden_root: Path,
    baseline: Path,
    timeout: float,
) -> tuple[Path, dict]:
    with tempfile.TemporaryDirectory(prefix="ligature-release-corpus-regen-") as temporary:
        temporary_path = Path(temporary)
        _metadata, materialized = materialize_all(golden_root, temporary_path / "repos")
        corpus_path = temporary_path / "corpus.json"
        _write_corpus(corpus_path, materialized)
        report_path = temporary_path / "report.json"
        code = _run_release_diff(
            baseline=baseline,
            candidate=baseline,
            corpus=corpus_path,
            allowlist=None,
            report_path=report_path,
            timeout=timeout,
        )
        if code == 2 or not report_path.is_file():
            raise CorpusError("release_diff refused to run while regenerating expected observations")
        report = json.loads(report_path.read_text(encoding="utf-8"))
        if code != 0 or report.get("ok") is not True:
            errors = [
                f"{project.get('name')}: {project.get('error')}"
                for project in report.get("projects", [])
                if isinstance(project, dict) and project.get("status") == "error"
            ]
            detail = "; ".join(errors) or f"release_diff exited {code}"
            raise GateBlocked(
                "regeneration requires successful execution; existing pins were "
                f"preserved ({detail})"
            )
        document = expected_document(materialized, report)
    path = golden_root / "expected.json"
    path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path, document


def _bundle_report_record(path: Path) -> dict:
    try:
        bundle = release_diff.bundle_from_path(path)
    except Exception:
        return {
            "bundle": str(path),
            "version": None,
            "sha256": None,
            "content_hash": None,
            "no_revalidate_supported": False,
        }
    return {
        "bundle": str(bundle.path),
        "version": bundle.version,
        "sha256": bundle.sha256,
        "content_hash": bundle.content_hash,
        "no_revalidate_supported": False,
    }


def _write_archive_files(archive: Path, report_text: str, hashes: Mapping) -> None:
    archive.mkdir(parents=True, exist_ok=True)
    (archive / "release-diff.json").write_text(report_text, encoding="utf-8")
    (archive / "bundle-hashes.json").write_text(
        json.dumps(hashes, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _write_blocked_archive(
    *,
    archive: Path | None,
    out: Path | None = None,
    preserve_out: bool = False,
    baseline: Path,
    candidate: Path,
    golden_root: Path,
    expected_path: Path,
    allowlist: Path | None,
    materialized: Sequence[MaterializedCase],
    reason: str,
) -> bool:
    if archive is None and out is None:
        return False
    archive_failed = False
    report = {
        "schema_version": SCHEMA_VERSION,
        "ok": False,
        "blocked": True,
        "blocked_reason": reason,
        "problems": [reason],
        "baseline": _bundle_report_record(baseline),
        "candidate": _bundle_report_record(candidate),
        "revalidation": False,
        "projects": [],
        "unused_allowlist_entries": [],
        "unevaluated_allowlist_entries": [],
        "summary": {
            "projects": len(materialized),
            "unchanged": 0,
            "mapped": 0,
            "unmapped": 0,
            "errors": 0,
            "differences": 0,
            "unmapped_differences": 0,
            "unused_allowlist_entries": 0,
            "unevaluated_allowlist_entries": 0,
        },
    }
    report_text = _report_json(report)
    if out is not None:
        if preserve_out:
            sys.stderr.write(
                f"warning: not overwriting the full report this run wrote to {out} "
                "with a blocked report\n"
            )
        else:
            try:
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_text(report_text, encoding="utf-8")
            except Exception as exc:
                sys.stderr.write(
                    f"warning: could not write blocked report to {out}: {exc}\n"
                )
    if archive is not None:
        try:
            hashes = _bundle_hashes(
                golden_root, expected_path, allowlist, materialized, report
            )
            _write_archive_files(archive, report_text, hashes)
        except Exception as exc:
            sys.stderr.write(
                f"warning: could not write blocked archive to {archive}: {exc}\n"
            )
            archive_failed = True
    return archive_failed


def _record_blocked(**kwargs) -> bool:
    """Best-effort blocked-report write that never masks the original error.

    Returns whether an explicitly requested archive remains unwritten.
    """
    try:
        return _write_blocked_archive(**kwargs)
    except Exception as exc:
        sys.stderr.write(
            f"warning: could not write blocked report/archive: {exc}\n"
        )
        return kwargs.get("archive") is not None


def run_gate(
    *,
    baseline: Path,
    candidate: Path,
    golden_root: Path,
    allowlist: Path | None,
    out: Path | None,
    archive: Path | None,
    timeout: float,
    quiet: bool,
) -> int:
    expected_path = golden_root / "expected.json"
    materialized: list[MaterializedCase] = []
    blocked_recorded = False
    archive_failed = False
    # Only the full report written by this run is protected from the blocked
    # writer; a stale report left at --out by an earlier run must be replaced
    # so consumers never read a passing report for a blocked run.
    full_report_written = False

    def record_blocked(reason: str) -> None:
        nonlocal blocked_recorded, archive_failed
        if blocked_recorded:
            return
        blocked_recorded = True
        archive_failed = _record_blocked(
            archive=archive,
            out=out,
            preserve_out=full_report_written,
            baseline=baseline,
            candidate=candidate,
            golden_root=golden_root,
            expected_path=expected_path,
            allowlist=allowlist,
            materialized=materialized,
            reason=reason,
        )

    try:
        expected_path, expected = load_expected(golden_root)
        metadata, cases = load_manifest(golden_root)
        with tempfile.TemporaryDirectory(prefix="ligature-release-corpus-") as temporary:
            temporary_path = Path(temporary)
            corpus_path = temporary_path / "corpus.json"
            try:
                materialized = [
                    materialize_case(case, temporary_path / "repos" / case.name, metadata)
                    for case in cases
                ]
                _write_corpus(corpus_path, materialized)
            except OSError as exc:
                reason = str(exc) or exc.__class__.__name__
                record_blocked(reason)
                raise CorpusError(reason) from exc
            try:
                verify_regeneration(materialized, expected)
            except GateBlocked as exc:
                reason = str(exc)
                sys.stderr.write(f"error: {reason}\n")
                record_blocked(reason)
                return ARCHIVE_WRITE_FAILED if archive_failed else 1
            report_path = temporary_path / "report.json"
            release_diff_stderr = io.StringIO()
            try:
                with contextlib.redirect_stderr(release_diff_stderr):
                    code = _run_release_diff(
                        baseline=baseline,
                        candidate=candidate,
                        corpus=corpus_path,
                        allowlist=allowlist,
                        report_path=report_path,
                        timeout=timeout,
                    )
            except (CorpusError, release_diff.ReleaseDiffError) as exc:
                record_blocked(str(exc))
                raise
            except OSError as exc:
                reason = str(exc) or exc.__class__.__name__
                record_blocked(reason)
                raise CorpusError(reason) from exc
            release_diff_error = release_diff_stderr.getvalue().strip()
            if release_diff_error:
                sys.stderr.write(release_diff_error + "\n")
            if code == 2:
                reason = (
                    release_diff_error
                    or f"release_diff could not produce a report (exit code {code})"
                )
                record_blocked(reason)
                return ARCHIVE_WRITE_FAILED if archive_failed else 2
            try:
                if not report_path.is_file():
                    reason = f"release_diff could not produce a report (exit code {code})"
                    record_blocked(reason)
                    return ARCHIVE_WRITE_FAILED if archive_failed else 2
                report = json.loads(report_path.read_text(encoding="utf-8"))
            except OSError as exc:
                reason = str(exc) or exc.__class__.__name__
                record_blocked(reason)
                raise CorpusError(reason) from exc
            except UnicodeDecodeError as exc:
                reason = f"release_diff report is not valid UTF-8: {exc}"
                record_blocked(reason)
                raise CorpusError(reason) from exc
            except json.JSONDecodeError as exc:
                reason = f"release_diff report is not valid JSON: {exc}"
                record_blocked(reason)
                raise CorpusError(reason) from exc
            except ValueError as exc:
                reason = f"release_diff report is not valid JSON: {exc}"
                record_blocked(reason)
                raise CorpusError(reason) from exc
            if not isinstance(report, dict):
                reason = (
                    "release_diff report must be a JSON object, got "
                    f"{type(report).__name__}"
                )
                record_blocked(reason)
                raise CorpusError(reason)
            try:
                validate_report_fields(report)
                allowlist_entries = (
                    release_diff.load_allowlist(allowlist, scope=ALLOWLIST_SCOPE)
                    if allowlist is not None
                    else []
                )
                reconcile_report(report, allowlist_entries)
            except (CorpusError, release_diff.ReleaseDiffError) as exc:
                record_blocked(str(exc))
                raise
            problems: list[str] = []
            try:
                verify_baseline_identity(expected, report)
            except GateBlocked as exc:
                problems.append(str(exc))
            try:
                verify_candidate_identity(candidate, report)
            except GateBlocked as exc:
                problems.append(str(exc))
            problems.extend(verify_baseline_observations(materialized, expected, report))
            report_ok = (
                code == 0
                and report.get("ok") is True
                and not report["unused_allowlist_entries"]
                and not report["summary"].get("unmapped")
                and not report["summary"].get("errors")
            )
            if not report_ok and not problems:
                # release_diff already printed its summary to stderr; report
                # one explicit blocking line here so the gate is self-contained
                # when the report is not ok but no observation drift was found.
                problems = [
                    "release_diff reported a blocking result "
                    f"(exit code {code}, ok={report.get('ok')!r})"
                ]
            if problems:
                report["ok"] = False
                report["problems"] = list(problems)
            _print_summary(report, problems, quiet)
            report_text = _report_json(report)
            # A normal-path output failure must only warn: it must never turn
            # the gate's own verdict into exit 2 or let the blocked-report
            # writer replace the full report with a skeleton.
            if out is not None:
                try:
                    out.parent.mkdir(parents=True, exist_ok=True)
                    out.write_text(report_text, encoding="utf-8")
                    full_report_written = True
                except OSError as exc:
                    sys.stderr.write(
                        f"warning: could not write report to {out}: {exc}\n"
                    )
            if archive is not None:
                try:
                    hashes = _bundle_hashes(
                        golden_root, expected_path, allowlist, materialized, report
                    )
                    _write_archive_files(archive, report_text, hashes)
                except OSError as exc:
                    sys.stderr.write(
                        f"warning: could not write archive to {archive}: {exc}\n"
                    )
                    archive_failed = True
            verdict = 0 if report_ok and not problems else 1
            if archive_failed:
                return ARCHIVE_WRITE_FAILED
            return verdict
    except (CorpusError, release_diff.ReleaseDiffError) as exc:
        record_blocked(str(exc))
        if archive_failed:
            raise _ArchiveNotWrittenError(str(exc)) from exc
        raise


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Run the deterministic repo-hosted release-diff corpus through scripts/release_diff.py "
            "(chainlink #302). Blocks publication on execution errors, unmapped differences, unused "
            "allowlist entries, or golden-corpus/observation drift."
        )
    )
    parser.add_argument("--baseline", required=True, type=Path, help="previous release ligature.pyz")
    parser.add_argument("--candidate", type=Path, default=None, help="candidate release ligature.pyz")
    parser.add_argument(
        "--golden-root",
        type=Path,
        default=DEFAULT_GOLDEN_ROOT,
        help=f"committed golden corpus root (default: {DEFAULT_GOLDEN_ROOT})",
    )
    parser.add_argument(
        "--allowlist",
        type=Path,
        default=DEFAULT_ALLOWLIST,
        help="allowlist JSON mapping reviewed differences to changelog entries/decision records",
    )
    parser.add_argument("--out", type=Path, default=None, help="write the JSON report to this path")
    parser.add_argument(
        "--archive",
        type=Path,
        default=None,
        help="archive the report (release-diff.json) and bundle-hashes.json in this directory",
    )
    parser.add_argument(
        "--timeout", type=float, default=1800.0, metavar="SECONDS",
        help="per command timeout (default: 1800)",
    )
    parser.add_argument("--quiet", action="store_true", help="suppress the summary on stderr")
    parser.add_argument(
        "--update-expected",
        action="store_true",
        help="regenerate expected.json from the current golden inputs and baseline bundle (review the diff)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    candidate = args.candidate
    if args.update_expected:
        conflicting = [
            flag
            for value, flag in (
                (args.candidate, "--candidate"),
                (args.out, "--out"),
                (args.archive, "--archive"),
            )
            if value is not None
        ]
        if conflicting:
            sys.stderr.write(
                "--update-expected is a re-pin, not a verification; do not combine "
                f"it with {', '.join(conflicting)} (run the gate separately)\n"
            )
            return 2
        try:
            path, _document = regenerate(
                golden_root=args.golden_root.resolve(),
                baseline=args.baseline.resolve(),
                timeout=args.timeout,
            )
        except CorpusError as exc:
            sys.stderr.write(f"error: {exc}\n")
            return 2
        except GateBlocked as exc:
            sys.stderr.write(f"error: {exc}\n")
            return 1
        if not args.quiet:
            sys.stderr.write(f"wrote {path}\n")
        return 0
    if candidate is None:
        sys.stderr.write("error: --candidate is required unless --update-expected is used\n")
        return 2
    try:
        return run_gate(
            baseline=args.baseline.resolve(),
            candidate=candidate.resolve(),
            golden_root=args.golden_root.resolve(),
            allowlist=args.allowlist.resolve() if args.allowlist is not None else None,
            out=args.out.resolve() if args.out is not None else None,
            archive=args.archive.resolve() if args.archive is not None else None,
            timeout=args.timeout,
            quiet=args.quiet,
        )
    except (CorpusError, release_diff.ReleaseDiffError) as exc:
        sys.stderr.write(f"error: {exc}\n")
        if isinstance(exc, _ArchiveNotWrittenError):
            return ARCHIVE_WRITE_FAILED
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
