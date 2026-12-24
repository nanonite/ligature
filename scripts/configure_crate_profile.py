#!/usr/bin/env python3
"""Configure the declared build profile of an existing crate.

Three closed profiles exist, one per selectable verifier in the compatibility
matrix:

* ``cargo-verus`` owns the exact crates.io ``vstd`` version,
  ``package.metadata.verus.verify`` and the ``cfg(verus_only)`` check-cfg entry.
* ``cargo-creusot`` owns the exact ``creusot-std`` version, the
  ``cfg(creusot)`` entry, the selected Rust channel in ``rust-toolchain.toml``
  and an optional ``[patch.crates-io]`` ``creusot-std`` path.
* ``cargo-kani`` owns the ``cfg(kani)`` entry and the selected Rust channel.

``cargo-creusot``/``cargo-kani`` derive their exact versions and channel from
the descriptor's tested ``toolchains[]`` selection for the crate's project
root; they never guess from an ambient toolchain. Everything outside the
selected profile fields is preserved byte-for-byte. Version and channel
updates are explicit transitions from the last successful audit event, never a
guess from an arbitrary Cargo requirement. Every changed protected build file
consumes its own exact-path write grant. Cargo.lock is written only under
``allowed_roots`` or an active exact grant -- an unauthorized lock is never
written, even transiently -- and failed validation restores the files this run
actually wrote.
"""
from __future__ import annotations

import copy
import difflib
import hashlib
import fcntl
import json
import os
import re
import shutil
import shlex
import stat
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:  # Python 3.10 uses the backport declared in requirements.txt.
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - exercised by Python 3.10 CI.
    import tomli as tomllib  # type: ignore[no-redef]

sys.path.insert(0, str(Path(__file__).resolve().parent))

import atomic_write  # noqa: E402
import configure_cargo_profile as toml_text  # noqa: E402
import ligature_install  # noqa: E402
import resources  # noqa: E402
import scaffold_crate  # noqa: E402
import toolchain as toolchain_selection  # noqa: E402
import verifier_matrix  # noqa: E402
import verifier_pins  # noqa: E402
import write_authorization  # noqa: E402
from project_descriptor import ProjectDescriptorError, load_project_descriptor  # noqa: E402
from schema_utils import make_validator  # noqa: E402

#: The crate-profile audit event.  ``cargo-verus`` events written before this
#: module grew the other selectable profiles use the legacy name below; both
#: are read so a previously configured Verus crate keeps its profile history.
AUDIT_EVENT = "crate-profile-configuration"
LEGACY_VERUS_AUDIT_EVENT = "cargo-verus-profile-configuration"
AUDIT_SCHEMA_VERSION = "1.0"
PROFILE = "cargo-verus"
PROFILE_VERSION = "1.0"
VERUS_ONLY_CFG = "cfg(verus_only)"

PROFILE_VERUS = "cargo-verus"
PROFILE_CREUSOT = "cargo-creusot"
PROFILE_KANI = "cargo-kani"

#: Every profile a caller may select, with the verifier it is derived from and
#: the Cargo cfg it declares.  The mapping is deliberately closed: a new
#: selectable verifier in the compatibility matrix must get an explicit entry
#: here rather than silently inheriting the Verus fields.
PROFILES: dict[str, dict[str, Any]] = {
    PROFILE_VERUS: {
        "verifier": "verus",
        "cfg": VERUS_ONLY_CFG,
        "dependency": "vstd",
    },
    PROFILE_CREUSOT: {
        "verifier": "creusot",
        "cfg": "cfg(creusot)",
        "dependency": "creusot-std",
    },
    PROFILE_KANI: {
        "verifier": "kani",
        "cfg": "cfg(kani)",
        "dependency": None,
    },
}

#: Profile-specific validator labels.  The labels are stable audit keys, not
#: prose, so a later doctor can compare a record without parsing messages.
VALIDATION_CARGO_METADATA = "cargo metadata --no-deps --format-version 1 passed"
VALIDATION_CARGO_CHECK = "cargo check passed"
VALIDATION_CARGO_TEST = "cargo test passed"
#: The lockfile that configure-crate leaves behind is proved with the same
#: locked/offline query a later consumer runs.  ``cargo check`` alone may have
#: validated a transient lockfile that was then restored.
VALIDATION_CARGO_LOCK = "cargo check --locked --offline passed"
VALIDATION_VERUS_VERIFY = "cargo verus verify passed"
VALIDATION_VERUS_BUILD = "cargo verus build passed"
VALIDATION_CREUSOT_VERSION = "cargo creusot version passed"
VALIDATION_KANI_VERSION = "cargo kani --version passed"

_VERSION_RE = re.compile(r"^[0-9]+(?:\.[0-9]+){2,3}(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$")
_TABLE_HEADER_RE = re.compile(r"^\s*\[\s*([^\]]+?)\s*\]\s*(?:#.*)?$")
_ASSIGNMENT_RE = re.compile(r"^\s*(?:([A-Za-z0-9_-]+)|\"([^\"]+)\"|'([^']+)')\s*=")
#: Version output shapes of the two supported verifier plugins.  The Creusot
#: plugin answers the ``version`` subcommand (the argv cargo passes for
#: ``cargo creusot version``); it does not implement ``--version`` at all, so
#: probing that flag proves nothing about the installed identity.
_CREUSOT_VERSION_LINE_RE = re.compile(r"(?m)^cargo-creusot[ \t]+(\S+)[ \t\r]*$")
_KANI_VERSION_LINE_RE = verifier_pins.KANI_VERSION_RE
_CREUSOT_TOOLCHAIN_LINE_RE = re.compile(r"(?m)^Rust toolchain[ \t]+(\S+)[ \t\r]*$")


class CrateProfileError(Exception):
    """A fail-closed refusal with a stable JSON error code."""

    def __init__(self, code: str, message: str, required_inputs: list[str] | None = None):
        super().__init__(message)
        self.code = code
        self.required_inputs = required_inputs or []


def _toml_load(text: str, what: str) -> dict[str, Any]:
    try:
        value = tomllib.loads(text)
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise CrateProfileError("invalid-cargo-toml", f"{what} is not valid TOML: {exc}") from exc
    if not isinstance(value, dict):
        raise CrateProfileError("invalid-cargo-toml", f"{what} must be a TOML table")
    return value


def _table_path(header: str) -> tuple[str, ...] | None:
    # The profile writes only simple, literal Cargo table names. Refuse quoted
    # or otherwise unusual table syntax rather than guessing its meaning.
    pieces = tuple(piece.strip() for piece in header.split("."))
    if not pieces or any(not re.fullmatch(r"[A-Za-z0-9_-]+", piece) for piece in pieces):
        return None
    return pieces


def _headers(lines: list[str]) -> tuple[list[int], list[tuple[str, ...] | None], list[bool]]:
    indexes, paths = [], []
    header_lines, neutral = toml_text._line_context(lines)
    for index in header_lines:
        match = _TABLE_HEADER_RE.fullmatch(lines[index].rstrip("\r\n"))
        if match:
            indexes.append(index)
            paths.append(_table_path(match.group(1)))
    return indexes, paths, neutral


def _table_span(text: str, path: tuple[str, ...]) -> tuple[list[str], int, int] | None:
    lines = text.splitlines(keepends=True)
    indexes, paths, _neutral = _headers(lines)
    matches = [idx for idx, found in zip(indexes, paths) if found == path]
    if len(matches) > 1:
        raise CrateProfileError("duplicate-cargo-table", f"Cargo.toml declares '[{'.'.join(path)}]' more than once")
    if not matches:
        return None
    start = matches[0]
    end = next((idx for idx in indexes if idx > start), len(lines))
    return lines, start, end


def _eol(text: str) -> str:
    return "\r\n" if "\r\n" in text else "\n"


def _append_table(text: str, path: tuple[str, ...], assignments: list[str]) -> str:
    newline = _eol(text)
    prefix = text
    if prefix and not prefix.endswith(("\n", "\r")):
        prefix += newline
    if prefix and not prefix.endswith(newline + newline):
        prefix += newline
    return prefix + "[" + ".".join(path) + "]" + newline + "".join(
        line + newline for line in assignments
    )


def _assignment_indexes(lines: list[str], start: int, end: int, key: str) -> list[int]:
    pattern = toml_text._key_assignment_pattern(key)
    _headers_found, neutral = toml_text._line_context(lines)
    return [index for index in range(start + 1, end) if neutral[index] and pattern.match(lines[index])]


def _add_to_table(text: str, path: tuple[str, ...], assignments: list[str]) -> str:
    if not assignments:
        return text
    span = _table_span(text, path)
    if span is None:
        return _append_table(text, path, assignments)
    lines, start, end = span
    insertion = end
    while insertion > start + 1 and not lines[insertion - 1].strip():
        insertion -= 1
    newline = _eol(text)
    if not lines[start].endswith(("\n", "\r")):
        lines[start] += newline
    lines[insertion:insertion] = [line + newline for line in assignments]
    return "".join(lines)


def _set_scalar(text: str, path: tuple[str, ...], key: str, value: Any) -> str:
    span = _table_span(text, path)
    if span is None:
        return _add_to_table(text, path, [f"{key} = {toml_text._toml_value(value)}"])
    lines, start, end = span
    matches = _assignment_indexes(lines, start, end, key)
    if len(matches) > 1:
        raise CrateProfileError("duplicate-cargo-setting", f"Cargo.toml declares `{key}` more than once in '[{'.'.join(path)}]'")
    if not matches:
        return _add_to_table(text, path, [f"{key} = {toml_text._toml_value(value)}"])
    lines[matches[0]] = toml_text._replace_scalar_assignment(lines[matches[0]], key, value)
    return "".join(lines)


def _top_level_assignments(text: str, key: str) -> list[int]:
    lines = text.splitlines(keepends=True)
    indexes, _paths, neutral = _headers(lines)
    next_header = indexes[0] if indexes else len(lines)
    return [i for i in range(next_header) if neutral[i] and toml_text._key_assignment_pattern(key).match(lines[i])]


def _split_inline_members(value: str) -> list[tuple[int, int]]:
    """Ranges of top-level inline-table members, excluding braces and commas."""
    if not value.lstrip().startswith("{") or not value.rstrip().endswith("}"):
        raise CrateProfileError("unsupported-vstd-dependency", "vstd dependency must use a TOML string, a one-line inline table, or a [dependencies.vstd] table")
    start = value.index("{") + 1
    end = value.rfind("}")
    ranges: list[tuple[int, int]] = []
    member_start = start
    quote: str | None = None
    escaped = False
    square = curly = 0
    for i in range(start, end):
        ch = value[i]
        if quote is not None:
            if quote == '"' and ch == "\\" and not escaped:
                escaped = True
                continue
            if ch == quote and not escaped:
                quote = None
            escaped = False
            continue
        if ch in ('"', "'"):
            quote = ch
        elif ch == "[":
            square += 1
        elif ch == "]":
            square -= 1
        elif ch == "{":
            curly += 1
        elif ch == "}":
            curly -= 1
        elif ch == "," and square == 0 and curly == 0:
            if value[member_start:i].strip():
                ranges.append((member_start, i))
            member_start = i + 1
    if value[member_start:end].strip():
        ranges.append((member_start, end))
    return ranges


def _inline_member(value: str, name: str) -> tuple[int, int] | None:
    for start, end in _split_inline_members(value):
        member = value[start:end]
        match = _ASSIGNMENT_RE.match(member)
        found = (match.group(1) or match.group(2) or match.group(3)) if match else None
        if found == name:
            equals = member.find("=")
            left = start + equals + 1
            while left < end and value[left].isspace():
                left += 1
            right = end
            while right > left and value[right - 1].isspace():
                right -= 1
            return left, right
    return None


def _replace_inline_member(value: str, name: str, replacement: str) -> str:
    found = _inline_member(value, name)
    if found is not None:
        start, end = found
        return value[:start] + replacement + value[end:]
    end = value.rfind("}")
    members = _split_inline_members(value)
    if members:
        member_end = members[-1][1]
        trailing_comma = value.find(",", member_end, end)
        if trailing_comma >= 0:
            return value[:trailing_comma + 1] + " " + name + " = " + replacement + value[trailing_comma + 1:]
        return value[:member_end] + ", " + name + " = " + replacement + value[member_end:]
    return value[:end] + " " + name + " = " + replacement + " " + value[end:]


def _replace_assignment_rhs(line: str, key: str, replacement: str) -> str:
    match = _ASSIGNMENT_RE.match(line)
    found = (match.group(1) or match.group(2) or match.group(3)) if match else None
    if found != key:
        raise CrateProfileError("unsupported-cargo-setting", f"cannot safely locate `{key}` assignment")
    equals = line.find("=")
    newline = "\r\n" if line.endswith("\r\n") else "\n" if line.endswith("\n") else ""
    body = line[:-len(newline)] if newline else line
    rhs = body[equals + 1:]
    comment = toml_text._find_unquoted_comment(rhs)
    suffix = rhs[comment:] if comment is not None else ""
    rhs_value = rhs[:comment] if comment is not None else rhs
    lead = rhs_value[:len(rhs_value) - len(rhs_value.lstrip())]
    trail = rhs_value[len(rhs_value.rstrip()):]
    return body[:equals + 1] + lead + replacement + trail + suffix + newline


def _dependency_data(document: dict[str, Any]) -> dict[str, Any]:
    dependencies = document.get("dependencies", {})
    if not isinstance(dependencies, dict):
        raise CrateProfileError("unsupported-dependencies-table", "Cargo.toml `[dependencies]` is not a table")
    return dependencies


def _target_specific_dependency(document: dict[str, Any], dependency: str) -> bool:
    targets = document.get("target", {})
    if not isinstance(targets, dict):
        return False
    for target in targets.values():
        if not isinstance(target, dict):
            continue
        for kind in ("dependencies", "dev-dependencies", "build-dependencies"):
            section = target.get(kind, {})
            if isinstance(section, dict) and dependency in section:
                return True
    return False


def _dependency_setting(document: dict[str, Any], dependency: str) -> tuple[str | None, dict[str, Any] | None]:
    dependencies = _dependency_data(document)
    value = dependencies.get(dependency)
    if value is None:
        return None, None
    if isinstance(value, str):
        return value, None
    if not isinstance(value, dict):
        raise CrateProfileError(
            f"unsupported-{dependency}-dependency",
            f"the existing `{dependency}` dependency is not a supported version or inline dependency table",
        )
    if value.get("workspace") is True:
        raise CrateProfileError(
            f"workspace-{dependency}-dependency",
            f"`{dependency}` is inherited from `[workspace.dependencies]`; configure the workspace dependency through its own explicitly authorized path",
        )
    unsupported = sorted(key for key in ("git", "path", "registry", "branch", "tag", "rev") if key in value)
    if unsupported:
        raise CrateProfileError(
            f"conflicting-{dependency}-source",
            f"the existing `{dependency}` dependency uses unsupported source field(s): " + ", ".join(unsupported),
        )
    if value.get("package", dependency) != dependency:
        raise CrateProfileError(
            f"conflicting-{dependency}-package",
            f"the `{dependency}` dependency key is renamed to a different package",
        )
    version = value.get("version")
    if version is not None and not isinstance(version, str):
        raise CrateProfileError(f"unsupported-{dependency}-version", f"the existing `{dependency}.version` is not a string")
    return version, value


def _replace_dependency_version(text: str, dependency: str, desired: str) -> str:
    """Set only ``dependencies.<dependency>.version``, preserving other data."""
    document = _toml_load(text, "Cargo.toml")
    dependencies = _dependency_data(document)
    value = dependencies.get(dependency)
    if value is None:
        return _add_to_table(text, ("dependencies",), [f'{dependency} = {{ version = "{desired}" }}'])

    if isinstance(value, str):
        span = _table_span(text, ("dependencies",))
        if span is None:
            raise CrateProfileError(
                f"unsupported-{dependency}-dependency",
                f"dotted or inline `dependencies.{dependency}` syntax cannot be updated safely",
            )
        lines, start, end = span
        matches = _assignment_indexes(lines, start, end, dependency)
        if len(matches) != 1:
            raise CrateProfileError(
                f"unsupported-{dependency}-dependency",
                f"cannot locate the existing `{dependency}` dependency assignment",
            )
        lines[matches[0]] = toml_text._replace_scalar_assignment(lines[matches[0]], dependency, desired)
        return "".join(lines)

    table_span = _table_span(text, ("dependencies", dependency))
    if table_span is not None:
        lines, start, end = table_span
        matches = _assignment_indexes(lines, start, end, "version")
        if len(matches) > 1:
            raise CrateProfileError(
                f"duplicate-{dependency}-version",
                f"Cargo.toml declares `{dependency}.version` more than once",
            )
        if matches:
            lines[matches[0]] = toml_text._replace_scalar_assignment(lines[matches[0]], "version", desired)
            return "".join(lines)
        return _add_to_table(text, ("dependencies", dependency), [f'version = "{desired}"'])

    span = _table_span(text, ("dependencies",))
    if span is None:
        raise CrateProfileError(
            f"unsupported-{dependency}-dependency",
            f"dotted or inline `dependencies.{dependency}` syntax cannot be updated safely",
        )
    lines, start, end = span
    matches = _assignment_indexes(lines, start, end, dependency)
    if len(matches) != 1:
        raise CrateProfileError(
            f"unsupported-{dependency}-dependency",
            f"cannot locate the existing `{dependency}` dependency assignment",
        )
    line = lines[matches[0]]
    equal = line.find("=")
    rhs = line[equal + 1:].strip()
    comment = toml_text._find_unquoted_comment(rhs)
    rhs = rhs[:comment].rstrip() if comment is not None else rhs
    if "\n" in rhs or "\r" in rhs or '"""' in rhs or "'''" in rhs:
        raise CrateProfileError(
            f"unsupported-{dependency}-dependency",
            f"a multiline `{dependency}` dependency table cannot be updated safely",
        )
    replacement = _replace_inline_member(rhs, "version", json.dumps(desired))
    lines[matches[0]] = _replace_assignment_rhs(line, dependency, replacement)
    return "".join(lines)


def _target_specific_vstd(document: dict[str, Any]) -> bool:
    return _target_specific_dependency(document, "vstd")


def _vstd_setting(document: dict[str, Any]) -> tuple[str | None, dict[str, Any] | None]:
    return _dependency_setting(document, "vstd")


def _replace_vstd_version(text: str, current: str | None, desired: str) -> str:
    return _replace_dependency_version(text, "vstd", desired)


def _get_path(document: dict[str, Any], path: tuple[str, ...]) -> Any:
    value: Any = document
    for part in path:
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value


def _set_nested(document: dict[str, Any], path: tuple[str, ...], value: Any) -> None:
    node = document
    for part in path[:-1]:
        child = node.setdefault(part, {})
        if not isinstance(child, dict):
            raise CrateProfileError("unsupported-cargo-table", f"Cargo.toml `{'.'.join(path[:-1])}` is not a table")
        node = child
    node[path[-1]] = value


def _add_cfg_entry(text: str, cfg: str = VERUS_ONLY_CFG) -> str:
    document = _toml_load(text, "Cargo.toml")
    unexpected = _get_path(document, ("lints", "rust", "unexpected_cfgs"))
    if unexpected is None:
        return _add_to_table(
            text,
            ("lints", "rust"),
            [f"unexpected_cfgs = {{ level = \"warn\", check-cfg = ['{cfg}'] }}"],
        )
    if isinstance(unexpected, str):
        return _replace_cfg_lint_scalar(text, unexpected, cfg)
    if not isinstance(unexpected, dict):
        raise CrateProfileError("unsupported-cfg-lint", "`lints.rust.unexpected_cfgs` must be a Cargo lint level or table")
    checks = unexpected.get("check-cfg")
    if checks is not None and not isinstance(checks, list):
        raise CrateProfileError("unsupported-cfg-lint", "`unexpected_cfgs.check-cfg` must be an array")
    if checks is not None and any(not isinstance(item, str) for item in checks):
        raise CrateProfileError("unsupported-cfg-lint", "`unexpected_cfgs.check-cfg` contains a non-string value")
    if cfg in (checks or []):
        return text

    lint_table = _table_span(text, ("lints", "rust"))
    if lint_table is None:
        # A dotted key can create this TOML value without a literal header. Do
        # not risk adding a second declaration over a source form we cannot diff.
        raise CrateProfileError("unsupported-cfg-lint", "`lints.rust` is declared with non-table TOML syntax")
    lines, start, end = lint_table
    unexpected_lines = _assignment_indexes(lines, start, end, "unexpected_cfgs")
    if len(unexpected_lines) > 1:
        raise CrateProfileError("duplicate-cfg-lint", "Cargo.toml declares `unexpected_cfgs` more than once")
    if unexpected_lines:
        line_index = unexpected_lines[0]
        line = lines[line_index]
        if line_index + 1 < end and not toml_text._line_context(lines)[1][line_index + 1]:
            raise CrateProfileError("unsupported-cfg-lint", "multiline `unexpected_cfgs` settings cannot be extended safely")
        equal = line.find("=")
        rhs = line[equal + 1:].strip()
        comment = toml_text._find_unquoted_comment(rhs)
        rhs_value = rhs[:comment].rstrip() if comment is not None else rhs
        if not rhs_value.startswith("{"):
            raise CrateProfileError("unsupported-cfg-lint", "the existing `unexpected_cfgs` source is not an inline Cargo lint table")
        replacement = _replace_inline_member(rhs_value, "check-cfg", f"['{cfg}']")
        if checks:
            array = _inline_member(rhs_value, "check-cfg")
            if array is None:
                raise CrateProfileError("unsupported-cfg-lint", "cannot locate existing `check-cfg` array")
            start_value, end_value = array
            old_array = rhs_value[start_value:end_value]
            if not old_array.lstrip().startswith("[") or not old_array.rstrip().endswith("]") or "\n" in old_array or "\r" in old_array:
                raise CrateProfileError("unsupported-cfg-lint", "multiline `check-cfg` arrays cannot be extended safely")
            body = old_array.rstrip()[:-1]
            trimmed = body.rstrip()
            if trimmed and not trimmed.endswith("["):
                if not trimmed.endswith(","):
                    trimmed += ","
                trimmed += " "
            body = trimmed
            new_array = body + f"'{cfg}']"
            replacement = rhs_value[:start_value] + new_array + rhs_value[end_value:]
        lines[line_index] = _replace_assignment_rhs(line, "unexpected_cfgs", replacement)
        return "".join(lines)

    nested_table = _table_span(text, ("lints", "rust", "unexpected_cfgs"))
    if nested_table is not None:
        return _add_to_table(text, ("lints", "rust", "unexpected_cfgs"), [f"check-cfg = ['{cfg}']"])
    raise CrateProfileError("unsupported-cfg-lint", "cannot locate the declared `unexpected_cfgs` setting")


def _replace_cfg_lint_scalar(text: str, level: str, cfg: str = VERUS_ONLY_CFG) -> str:
    if level not in {"allow", "warn", "deny", "forbid"}:
        raise CrateProfileError("unsupported-cfg-lint", f"unsupported `unexpected_cfgs` level {level!r}")
    lint_table = _table_span(text, ("lints", "rust"))
    if lint_table is None:
        raise CrateProfileError("unsupported-cfg-lint", "cannot locate the existing `unexpected_cfgs` lint source")
    lines, start, end = lint_table
    matches = _assignment_indexes(lines, start, end, "unexpected_cfgs")
    if len(matches) != 1:
        raise CrateProfileError("duplicate-cfg-lint", "Cargo.toml declares `unexpected_cfgs` more than once")
    lines[matches[0]] = _replace_assignment_rhs(
        lines[matches[0]], "unexpected_cfgs",
        "{ level = " + json.dumps(level) + f", check-cfg = ['{cfg}'] }}",
    )
    return "".join(lines)


def _ensure_cfg_lint(
    text: str,
    document: dict[str, Any],
    workspace_data: dict[str, Any],
    cfg: str = VERUS_ONLY_CFG,
) -> str:
    package_lints = document.get("lints", {})
    if not isinstance(package_lints, dict):
        raise CrateProfileError("unsupported-cargo-table", "Cargo.toml `[lints]` is not a table")
    if package_lints.get("workspace") is True:
        workspace_cfgs = _get_path(workspace_data, ("workspace", "lints", "rust", "unexpected_cfgs", "check-cfg"))
        if isinstance(workspace_cfgs, list) and cfg in workspace_cfgs:
            return text
        raise CrateProfileError(
            "workspace-cfg-lint-missing",
            f"this crate inherits workspace lints, but the workspace root does not declare {cfg}; configure that root through its separately authorized manifest operation",
        )
    return _add_cfg_entry(text, cfg)


def _candidate_manifest(
    original: str,
    original_data: dict[str, Any],
    workspace_data: dict[str, Any],
    desired_version: str,
    prior_event: dict[str, Any] | None,
) -> tuple[str, dict[str, Any], list[dict[str, Any]], str]:
    if _target_specific_vstd(original_data):
        raise CrateProfileError("unsupported-target-vstd", "target-specific `vstd` dependencies are outside the cargo-verus profile write set")
    current_version, dep = _vstd_setting(original_data)
    exact_current = "=" + desired_version
    previous_version = prior_event.get("vstd_version") if prior_event else None
    previous_pin = "=" + previous_version if isinstance(previous_version, str) else None

    if current_version is not None:
        if not current_version.startswith("="):
            raise CrateProfileError("unpinned-vstd-version", "`vstd.version` must be an exact Cargo pin beginning with `=`")
        if current_version == exact_current:
            transition = "unchanged"
        elif prior_event and current_version == previous_pin:
            transition = "verus-toolchain-repin"
        elif prior_event:
            raise CrateProfileError(
                "conflicting-vstd-version",
                f"existing `vstd.version` is {current_version!r}; the active Verus toolchain requires {exact_current!r}, and no prior cargo-verus profile event authorizes that transition",
                ["restore the last profile-pinned version or request a separately reviewed toolchain profile transition"],
            )
        else:
            # A pre-profile exact pin is migrated to the active Verus pin on
            # the initial audit event.  The manifest's exact-path write grant
            # is verified before this plan is written, so that reviewed
            # authorization is what sanctions the May-to-December transition.
            transition = "initial"
    else:
        if prior_event:
            raise CrateProfileError("profile-drift", "the prior cargo-verus profile event exists but the `vstd` dependency or version was removed")
        transition = "initial"

    if dep is not None:
        for source in ("git", "path", "registry", "branch", "tag", "rev", "workspace"):
            if source in dep:
                raise CrateProfileError("conflicting-vstd-source", f"the `vstd` dependency's `{source}` field is user-owned and unsupported by this profile")

    metadata_value = _get_path(original_data, ("package", "metadata", "verus", "verify"))
    if metadata_value is False:
        raise CrateProfileError("conflicting-verus-opt-in", "`package.metadata.verus.verify` is explicitly false")
    if metadata_value not in (None, True):
        raise CrateProfileError("unsupported-verus-metadata", "`package.metadata.verus.verify` must be a boolean")
    if prior_event and metadata_value is not True:
        raise CrateProfileError("profile-drift", "the prior cargo-verus profile event exists but package.metadata.verus.verify is no longer true")
    package_cfgs = _get_path(original_data, ("lints", "rust", "unexpected_cfgs", "check-cfg"))
    inherits_lints = _get_path(original_data, ("lints", "workspace")) is True
    workspace_cfgs = _get_path(workspace_data, ("workspace", "lints", "rust", "unexpected_cfgs", "check-cfg"))
    cfg_is_present = (
        isinstance(package_cfgs, list) and VERUS_ONLY_CFG in package_cfgs
    ) or (
        inherits_lints and isinstance(workspace_cfgs, list) and VERUS_ONLY_CFG in workspace_cfgs
    )
    if prior_event and not cfg_is_present:
        raise CrateProfileError("profile-drift", "the prior cargo-verus profile event exists but cfg(verus_only) is no longer declared")

    candidate = original
    fields: list[dict[str, Any]] = []
    if current_version != exact_current:
        candidate = _replace_vstd_version(candidate, current_version, exact_current)
        fields.append({"path": "dependencies.vstd.version", "before": current_version, "after": exact_current})

    if metadata_value is None:
        package = original_data.get("package")
        if not isinstance(package, dict):
            raise CrateProfileError("missing-package", "the existing crate manifest has no `[package]` table")
        metadata = package.get("metadata")
        if metadata is not None and not isinstance(metadata, dict):
            raise CrateProfileError("unsupported-package-metadata", "`package.metadata` must be a TOML table to add Verus opt-in")
        verus = metadata.get("verus") if isinstance(metadata, dict) else None
        if verus is not None and not isinstance(verus, dict):
            raise CrateProfileError("unsupported-verus-metadata", "`package.metadata.verus` must be a TOML table")
        if isinstance(verus, dict):
            candidate = _add_to_table(candidate, ("package", "metadata", "verus"), ["verify = true"])
        else:
            candidate = _append_table(candidate, ("package", "metadata", "verus"), ["verify = true"])
        fields.append({"path": "package.metadata.verus.verify", "before": None, "after": True})

    before_data = _toml_load(candidate, "profile candidate")
    candidate = _ensure_cfg_lint(candidate, before_data, workspace_data)
    after_data = _toml_load(candidate, "profile candidate")
    if _get_path(before_data, ("lints", "rust", "unexpected_cfgs", "check-cfg")) != _get_path(after_data, ("lints", "rust", "unexpected_cfgs", "check-cfg")):
        old = _get_path(before_data, ("lints", "rust", "unexpected_cfgs", "check-cfg"))
        new = _get_path(after_data, ("lints", "rust", "unexpected_cfgs", "check-cfg"))
        fields.append({"path": "lints.rust.unexpected_cfgs.check-cfg", "before": old, "after": new})

    expected_data = copy.deepcopy(original_data)
    deps = expected_data.setdefault("dependencies", {})
    if not isinstance(deps, dict):
        raise CrateProfileError("unsupported-dependencies-table", "Cargo.toml `[dependencies]` is not a table")
    existing = deps.get("vstd")
    if existing is None:
        deps["vstd"] = {"version": exact_current}
    elif isinstance(existing, str):
        deps["vstd"] = exact_current
    else:
        updated = dict(existing)
        updated["version"] = exact_current
        deps["vstd"] = updated
    if metadata_value is None:
        _set_nested(expected_data, ("package", "metadata", "verus", "verify"), True)
    if not (_get_path(original_data, ("lints", "workspace")) is True and _get_path(workspace_data, ("workspace", "lints", "rust", "unexpected_cfgs", "check-cfg")) and VERUS_ONLY_CFG in _get_path(workspace_data, ("workspace", "lints", "rust", "unexpected_cfgs", "check-cfg"))):
        cfgs = _get_path(expected_data, ("lints", "rust", "unexpected_cfgs", "check-cfg"))
        if cfgs is None:
            current_lint = _get_path(expected_data, ("lints", "rust", "unexpected_cfgs"))
            if isinstance(current_lint, str):
                current_level = current_lint
                _set_nested(expected_data, ("lints", "rust", "unexpected_cfgs"), {"level": current_level, "check-cfg": [VERUS_ONLY_CFG]})
            elif current_lint is None:
                _set_nested(expected_data, ("lints", "rust", "unexpected_cfgs"), {"level": "warn", "check-cfg": [VERUS_ONLY_CFG]})
            elif isinstance(current_lint, dict):
                current_lint["check-cfg"] = [VERUS_ONLY_CFG]
        elif isinstance(cfgs, list) and VERUS_ONLY_CFG not in cfgs:
            cfgs.append(VERUS_ONLY_CFG)
    candidate_data = _toml_load(candidate, "profile candidate")
    if candidate_data != expected_data:
        raise CrateProfileError("unrelated-settings-changed", "the Cargo-Verus profile edit would change TOML values outside its declared fields; no bytes were written")
    if prior_event and not fields:
        transition = "unchanged"
    elif not prior_event:
        transition = "initial"
    return candidate, expected_data, fields, transition


def _cfg_declared(document: dict[str, Any], workspace_data: dict[str, Any], cfg: str) -> bool:
    package_cfgs = _get_path(document, ("lints", "rust", "unexpected_cfgs", "check-cfg"))
    inherits_lints = _get_path(document, ("lints", "workspace")) is True
    workspace_cfgs = _get_path(workspace_data, ("workspace", "lints", "rust", "unexpected_cfgs", "check-cfg"))
    return (isinstance(package_cfgs, list) and cfg in package_cfgs) or (
        inherits_lints and isinstance(workspace_cfgs, list) and cfg in workspace_cfgs
    )


def _apply_expected_cfg(
    expected_data: dict[str, Any],
    original_data: dict[str, Any],
    workspace_data: dict[str, Any],
    cfg: str,
) -> None:
    workspace_cfgs = _get_path(workspace_data, ("workspace", "lints", "rust", "unexpected_cfgs", "check-cfg"))
    if (
        _get_path(original_data, ("lints", "workspace")) is True
        and isinstance(workspace_cfgs, list)
        and cfg in workspace_cfgs
    ):
        return
    cfgs = _get_path(expected_data, ("lints", "rust", "unexpected_cfgs", "check-cfg"))
    if cfgs is None:
        current_lint = _get_path(expected_data, ("lints", "rust", "unexpected_cfgs"))
        if isinstance(current_lint, str):
            _set_nested(expected_data, ("lints", "rust", "unexpected_cfgs"), {"level": current_lint, "check-cfg": [cfg]})
        elif current_lint is None:
            _set_nested(expected_data, ("lints", "rust", "unexpected_cfgs"), {"level": "warn", "check-cfg": [cfg]})
        elif isinstance(current_lint, dict):
            current_lint["check-cfg"] = [cfg]
    elif isinstance(cfgs, list) and cfg not in cfgs:
        cfgs.append(cfg)


def _cfg_transition_fields(
    before_data: dict[str, Any],
    after_data: dict[str, Any],
) -> list[dict[str, Any]]:
    old = _get_path(before_data, ("lints", "rust", "unexpected_cfgs", "check-cfg"))
    new = _get_path(after_data, ("lints", "rust", "unexpected_cfgs", "check-cfg"))
    if old == new:
        return []
    return [{"path": "lints.rust.unexpected_cfgs.check-cfg", "before": old, "after": new}]


def _candidate_dependency_manifest(
    original: str,
    original_data: dict[str, Any],
    workspace_data: dict[str, Any],
    *,
    dependency: str,
    desired_version: str,
    cfg: str,
    prior_version: str | None,
    profile_label: str,
) -> tuple[str, dict[str, Any], list[dict[str, Any]], str]:
    """Apply one exact verifier dependency pin plus its cfg lint.

    This is the Creusot half of the profile family: the dependency and the
    ``cfg(creusot)`` entry are the whole Cargo.toml write set.  An existing
    pinned version is only changed when the previous audit event pinned it; a
    legacy pre-profile unpinned dependency may be migrated to the selected pin
    by the initial event under the manifest's exact-path grant.
    """
    if _target_specific_dependency(original_data, dependency):
        raise CrateProfileError(
            f"unsupported-target-{dependency}",
            f"target-specific `{dependency}` dependencies are outside the {profile_label} write set",
        )
    current_version, dep = _dependency_setting(original_data, dependency)
    exact_current = "=" + desired_version
    previous_pin = "=" + prior_version if isinstance(prior_version, str) else None

    if current_version is not None:
        if current_version == exact_current:
            transition = "unchanged"
        elif not current_version.startswith("="):
            if prior_version is not None:
                raise CrateProfileError(
                    f"unpinned-{dependency}-version",
                    f"`{dependency}.version` must be an exact Cargo pin beginning with `=`",
                )
            # Legacy pilots predating configure-crate may carry an unpinned
            # dependency.  With no prior profile event, the exact-path grant
            # for this manifest authorizes migrating it to the selected pin.
            transition = "initial"
        elif prior_version is not None and current_version == previous_pin:
            transition = "toolchain-repin"
        else:
            raise CrateProfileError(
                f"conflicting-{dependency}-version",
                f"existing `{dependency}.version` is {current_version!r}; the selected toolchain requires "
                f"{exact_current!r}, and no prior {profile_label} event authorizes that transition",
                ["restore the last profile-pinned version or request a separately reviewed toolchain profile transition"],
            )
    else:
        if prior_version is not None:
            raise CrateProfileError(
                "profile-drift",
                f"the prior {profile_label} event exists but the `{dependency}` dependency or version was removed",
            )
        transition = "initial"

    if dep is not None:
        for source in ("git", "path", "registry", "branch", "tag", "rev", "workspace"):
            if source in dep:
                raise CrateProfileError(
                    f"conflicting-{dependency}-source",
                    f"the `{dependency}` dependency's `{source}` field is user-owned and unsupported by this profile",
                )

    if prior_version is not None and not _cfg_declared(original_data, workspace_data, cfg):
        raise CrateProfileError(
            "profile-drift",
            f"the prior {profile_label} event exists but {cfg} is no longer declared",
        )

    candidate = original
    fields: list[dict[str, Any]] = []
    if current_version != exact_current:
        candidate = _replace_dependency_version(candidate, dependency, exact_current)
        fields.append({"path": f"dependencies.{dependency}.version", "before": current_version, "after": exact_current})

    before_data = _toml_load(candidate, "profile candidate")
    candidate = _ensure_cfg_lint(candidate, before_data, workspace_data, cfg)
    after_data = _toml_load(candidate, "profile candidate")
    fields.extend(_cfg_transition_fields(before_data, after_data))

    expected_data = copy.deepcopy(original_data)
    deps = expected_data.setdefault("dependencies", {})
    if not isinstance(deps, dict):
        raise CrateProfileError("unsupported-dependencies-table", "Cargo.toml `[dependencies]` is not a table")
    existing = deps.get(dependency)
    if existing is None:
        deps[dependency] = {"version": exact_current}
    elif isinstance(existing, str):
        deps[dependency] = exact_current
    else:
        updated = dict(existing)
        updated["version"] = exact_current
        deps[dependency] = updated
    _apply_expected_cfg(expected_data, original_data, workspace_data, cfg)

    candidate_data = _toml_load(candidate, "profile candidate")
    if candidate_data != expected_data:
        raise CrateProfileError(
            "unrelated-settings-changed",
            f"the {profile_label} edit would change TOML values outside its declared fields; no bytes were written",
        )
    if prior_version is not None and not fields:
        transition = "unchanged"
    elif prior_version is None:
        transition = "initial"
    return candidate, expected_data, fields, transition


def _candidate_kani_manifest(
    original: str,
    original_data: dict[str, Any],
    workspace_data: dict[str, Any],
    *,
    cfg: str,
    prior_event: dict[str, Any] | None,
) -> tuple[str, dict[str, Any], list[dict[str, Any]], str]:
    """Apply only the Kani cfg lint; Kani adds no verifier dependency."""
    if prior_event is not None and not _cfg_declared(original_data, workspace_data, cfg):
        raise CrateProfileError(
            "profile-drift",
            f"the prior cargo-kani event exists but {cfg} is no longer declared",
        )
    before_data = original_data
    candidate = _ensure_cfg_lint(original, before_data, workspace_data, cfg)
    after_data = _toml_load(candidate, "profile candidate")
    fields = _cfg_transition_fields(before_data, after_data)

    expected_data = copy.deepcopy(original_data)
    _apply_expected_cfg(expected_data, original_data, workspace_data, cfg)
    candidate_data = _toml_load(candidate, "profile candidate")
    if candidate_data != expected_data:
        raise CrateProfileError(
            "unrelated-settings-changed",
            "the cargo-kani edit would change TOML values outside its declared fields; no bytes were written",
        )
    if prior_event is not None and not fields:
        transition = "unchanged"
    elif prior_event is None:
        transition = "initial"
    else:
        transition = "toolchain-repin" if fields else "unchanged"
    return candidate, expected_data, fields, transition


def _wrapped_verus_executable(verus_binary: Path) -> Path | None:
    """Recover a literal Verus target from a simple shell wrapper.

    Nix exposes Verus through a small shell wrapper whose final command is
    ``exec /nix/store/.../verus \"$@\"``. The wrapped executable is in the
    distribution directory that also contains vstd. Parse only this literal,
    non-expanding form; never evaluate wrapper shell text.
    """
    try:
        if verus_binary.stat().st_size > 1024 * 1024:
            return None
        raw = verus_binary.read_bytes()
    except OSError:
        return None
    if not raw.startswith(b"#!"):
        return None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None

    for line in text.splitlines():
        try:
            words = shlex.split(line.strip(), comments=False, posix=True)
        except ValueError:
            continue
        if len(words) != 3 or words[0] != "exec" or words[2] != "$@":
            continue
        candidate = Path(words[1])
        if candidate.name != "verus" or not candidate.is_absolute():
            continue
        try:
            candidate = candidate.resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if candidate != verus_binary and candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


def _read_toolchain(verus_binary: Path, workspace: Path) -> tuple[str, str, str]:
    try:
        result = subprocess.run(
            [str(verus_binary), "--version", "--output-json"],
            cwd=workspace,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CrateProfileError("verus-version-unavailable", f"could not query the selected Verus binary: {exc}") from exc
    if result.returncode != 0:
        raise CrateProfileError("verus-version-unavailable", f"Verus version query failed: {(result.stderr or result.stdout).strip()[-600:]}")
    version = toolchain = ""
    try:
        document = json.loads(result.stdout)
    except json.JSONDecodeError:
        document = None
    if isinstance(document, dict):
        lowered = {str(key).lower().replace("_", ""): value for key, value in document.items()}
        version = lowered.get("version", "")
        toolchain = lowered.get("toolchain", "")
        nested_verus = lowered.get("verus")
        if isinstance(nested_verus, dict):
            nested = {str(key).lower().replace("_", ""): value for key, value in nested_verus.items()}
            if not version:
                version = nested.get("version", "")
            if not toolchain:
                toolchain = nested.get("toolchain", "")
    if not version:
        for line in result.stdout.splitlines():
            key, sep, value = line.partition(":")
            if sep and key.strip().lower() == "version":
                version = value.strip()
            if sep and key.strip().lower() in {"toolchain", "rust toolchain"}:
                toolchain = value.strip()
    if not isinstance(version, str) or not version or not isinstance(toolchain, str) or not toolchain:
        raise CrateProfileError("verus-version-unavailable", "`verus --version --output-json` did not report both Verus version and Rust toolchain")
    # Some wrappers append rustup's environment-override diagnostic to the
    # reported toolchain. It is not part of the channel/version to compare.
    toolchain = toolchain.partition(" (")[0]

    try:
        rustc = subprocess.run(
            ["rustc", "--version", "--verbose"], cwd=workspace,
            capture_output=True, text=True, timeout=30, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CrateProfileError("rustc-version-unavailable", f"could not query the workspace Rust toolchain: {exc}") from exc
    if rustc.returncode != 0:
        raise CrateProfileError("rustc-version-unavailable", f"rustc version query failed: {(rustc.stderr or rustc.stdout).strip()[-600:]}")
    fields = dict(line.split(":", 1) for line in rustc.stdout.splitlines() if ":" in line)
    rust_release = fields.get("release", "").strip()
    rust_host = fields.get("host", "").strip()
    expected_match = re.fullmatch(r"(\d+\.\d+\.\d+)(?:-([A-Za-z0-9_.-]+))?", toolchain)
    if not expected_match or not rust_release:
        raise CrateProfileError("toolchain-version-unavailable", f"cannot compare workspace rustc against Verus toolchain {toolchain!r}")
    expected_release, expected_host = expected_match.groups()
    if rust_release != expected_release or (expected_host and rust_host and rust_host != expected_host):
        actual = rust_release + ("-" + rust_host if rust_host else "")
        raise CrateProfileError("verifier-version-mismatch", f"workspace rustc is {actual!r}, but Verus {version!r} requires {toolchain!r}")

    binaries = [verus_binary]
    wrapped = _wrapped_verus_executable(verus_binary)
    if wrapped is not None:
        binaries.append(wrapped)
    roots = tuple(
        candidate
        for binary in binaries
        for candidate in (
            binary.parent / "vstd" / "Cargo.toml",
            binary.parent / "source" / "vstd" / "Cargo.toml",
            binary.parent.parent / "vstd" / "Cargo.toml",
            binary.parent.parent / "source" / "vstd" / "Cargo.toml",
        )
    )
    vstd_manifest = next((path for path in roots if path.is_file()), None)
    if vstd_manifest is None:
        raise CrateProfileError(
            "vstd-version-unavailable",
            "cannot derive the exact vstd version from the Verus distribution beside the selected executable or its literal shell-wrapper target",
        )
    try:
        vstd_doc = _toml_load(vstd_manifest.read_text(encoding="utf-8"), str(vstd_manifest))
    except OSError as exc:
        raise CrateProfileError("vstd-version-unavailable", f"cannot read the Verus distribution's vstd manifest: {exc}") from exc
    vstd_version = _get_path(vstd_doc, ("package", "version"))
    if not isinstance(vstd_version, str) or not _VERSION_RE.fullmatch(vstd_version):
        raise CrateProfileError("vstd-version-unavailable", "the Verus distribution's vstd Cargo.toml has no exact package version")
    return version, toolchain, vstd_version


def _verus_binary(descriptor: dict[str, Any], workspace: Path) -> Path:
    backend = descriptor.get("verifier_backends", {})
    verus = backend.get("verus", {}) if isinstance(backend, dict) else {}
    command = verus.get("command") if isinstance(verus, dict) else None
    named_verus = False
    if isinstance(command, str):
        try:
            words = shlex.split(command)
        except ValueError:
            words = []
        for word in words:
            candidate = Path(word)
            if candidate.name != "verus":
                continue
            named_verus = True
            if not candidate.is_absolute():
                candidate = workspace / candidate
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return candidate.resolve()
        if named_verus:
            raise CrateProfileError("verus-unavailable", "the descriptor names a Verus executable that is not executable from the workspace")
    found = shutil.which("verus")
    if not found:
        raise CrateProfileError("verus-unavailable", "the Verus binary is not available on PATH and no declared verifier command names a Verus executable")
    return Path(found).resolve()


def _selection_for_crate(
    descriptor: dict[str, Any],
    workspace: Path,
    crate_dir: str,
    verifier: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Resolve the descriptor selection that owns ``crate_dir`` for ``verifier``.

    A selection's ``project_root`` is a directory; a crate is covered when its
    declared path is that directory or below it.  The most specific matching
    root wins, which is what lets a workspace declare a default root and a
    nested independent project without the default silently shadowing it.
    """
    try:
        declared = toolchain_selection.selections(descriptor)
    except toolchain_selection.ToolchainError as exc:
        raise CrateProfileError("invalid-toolchain-selection", str(exc)) from exc
    candidates: list[tuple[int, str, dict[str, Any]]] = []
    for selection in declared:
        if not isinstance(selection, dict) or selection.get("verifier") != verifier:
            continue
        root = selection.get("project_root")
        if not isinstance(root, str) or not root:
            continue
        normalized = root.strip("/")
        if normalized in ("", "."):
            normalized = ""
        if normalized == "" or crate_dir == normalized or crate_dir.startswith(normalized + "/"):
            candidates.append((len(normalized), normalized, selection))
    if not candidates:
        raise CrateProfileError(
            "missing-toolchain-selection",
            f"the descriptor declares no {verifier} toolchain selection covering {crate_dir}; "
            f"add one to project-descriptor.json toolchains[] before configuring its {verifier} profile",
            [f"declare a tested {verifier} matrix entry for the project root containing {crate_dir}"],
        )
    candidates.sort(key=lambda item: (item[0], item[1]))
    _length, _root, selection = candidates[-1]
    try:
        entry, _matrix = toolchain_selection.resolve_entry(
            descriptor,
            workspace,
            project_root=str(selection.get("project_root")),
            verifier=verifier,
        )
    except toolchain_selection.ToolchainError as exc:
        raise CrateProfileError("invalid-toolchain-selection", str(exc)) from exc
    return entry, selection


def _supporting_tool_version(entry: dict[str, Any], name: str, role: str) -> str:
    tools = [
        tool
        for tool in entry.get("toolchain", {}).get("supporting_tools", [])
        if isinstance(tool, dict) and (tool.get("name") == name or tool.get("role") == role)
    ]
    if len(tools) != 1 or not isinstance(tools[0].get("version"), str):
        raise CrateProfileError(
            "invalid-toolchain-selection",
            f"matrix entry {entry.get('id')!r} does not declare exactly one {name} supporting tool with a version",
        )
    return tools[0]["version"]


def _verifier_command_name(profile: str) -> str:
    return "cargo-creusot" if profile == PROFILE_CREUSOT else "cargo-kani"


def _verifier_error_prefix(profile: str) -> str:
    return "creusot" if profile == PROFILE_CREUSOT else "kani"


def _verifier_executable(profile: str, entry: dict[str, Any]) -> tuple[Path, str]:
    """Locate the installed plugin executable and say how it was found.

    ``cargo creusot --version`` is not a supported cargo-creusot command (the
    cargo-creusot wrapper treats it as a build request and rejects it), so the
    identity probe runs the executable itself with the argv cargo would pass.
    A PATH executable wins because that is what ``cargo creusot``/``cargo kani``
    would dispatch to; the selected matrix wrapper is the fallback so a
    project that has not activated it on PATH can still be checked against the
    exact store identity the matrix pins.
    """
    name = _verifier_command_name(profile)
    found = shutil.which(name)
    if found is not None:
        candidate = Path(found)
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate.resolve(), "path"
    if profile == PROFILE_CREUSOT:
        wrapper = _get_path(entry, ("nix", "store", "wrapper", "path"))
        if isinstance(wrapper, str):
            candidate = Path(wrapper) / "bin" / name
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return candidate.resolve(), "matrix-wrapper"
    raise CrateProfileError(
        f"{_verifier_error_prefix(profile)}-version-unavailable",
        f"cannot discover an installed {name} executable on PATH or at the selected matrix wrapper",
        [
            f"activate the selected {profile} toolchain so {name} is on PATH",
            "or make the matrix entry's Nix wrapper available before configuring the crate profile",
        ],
    )


def _verifier_identity(profile: str, entry: dict[str, Any], workspace: Path) -> dict[str, str]:
    """Observe the installed verifier's own reported version.

    The matrix entry is the claim; this function records what the installed
    executable actually reports and refuses a mismatch instead of copying the
    matrix version into the audit event.  Creusot is asked through its
    ``version`` subcommand because ``--version`` is unsupported.
    """
    name = _verifier_command_name(profile)
    executable, source = _verifier_executable(profile, entry)
    if profile == PROFILE_CREUSOT:
        argv = [str(executable), "creusot", "version"]
        label = "cargo creusot version"
        pattern = _CREUSOT_VERSION_LINE_RE
    else:
        argv = [str(executable), "--version"]
        label = "cargo kani --version"
        pattern = _KANI_VERSION_LINE_RE
    try:
        result = subprocess.run(
            argv,
            cwd=workspace,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except FileNotFoundError as exc:
        raise CrateProfileError(
            f"{_verifier_error_prefix(profile)}-version-unavailable",
            f"cannot run the installed {name} executable {executable}: {exc}",
        ) from exc
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CrateProfileError(
            f"{_verifier_error_prefix(profile)}-version-unavailable",
            f"could not query the installed {name} executable {executable}: {exc}",
        ) from exc
    output = (result.stdout or "") + (result.stderr or "")
    match = pattern.search(output)
    if result.returncode != 0 or match is None:
        detail = output.strip()
        raise CrateProfileError(
            f"{_verifier_error_prefix(profile)}-version-unavailable",
            f"`{label}` ({executable}) did not report a {name} version"
            + (f": {detail[-600:]!r}" if detail else " (no output)"),
            [f"verify the selected {profile} toolchain reports its version with `{label}`"],
        )
    observed = match.group(1) or match.group(2)
    expected = str(entry.get("toolchain", {}).get("primary", {}).get("version", ""))
    if observed != expected:
        raise CrateProfileError(
            "verifier-version-mismatch",
            f"installed {name} at {executable} reports {observed!r}, but selected matrix "
            f"entry {entry.get('id')!r} pins {expected!r}; refusing to record an unobserved version",
            [f"activate the {profile} toolchain the descriptor selects, or select the matrix entry for the installed version"],
        )
    identity: dict[str, str] = {
        "source": source,
        "executable": str(executable),
        "command": label,
        "reported_version": observed,
        "matrix_version": expected,
        "result": "match",
    }
    if profile == PROFILE_CREUSOT:
        toolchain_match = _CREUSOT_TOOLCHAIN_LINE_RE.search(output)
        if toolchain_match is not None:
            observed_toolchain = toolchain_match.group(1)
            expected_toolchain = str(entry.get("toolchain", {}).get("rust", {}).get("toolchain", ""))
            if expected_toolchain and observed_toolchain != expected_toolchain:
                raise CrateProfileError(
                    "verifier-version-mismatch",
                    f"installed cargo-creusot at {executable} reports Rust toolchain "
                    f"{observed_toolchain!r}, but selected matrix entry {entry.get('id')!r} pins "
                    f"{expected_toolchain!r}",
                    ["activate the Rust toolchain the descriptor selects before configuring the crate profile"],
                )
            identity["reported_rust_toolchain"] = observed_toolchain
            identity["matrix_rust_toolchain"] = expected_toolchain
    return identity


def _toolchain_file_rel(cargo_root: Path, workspace: Path) -> str:
    try:
        relative = cargo_root.resolve().relative_to(workspace.resolve())
    except (OSError, ValueError) as exc:
        raise CrateProfileError("unsafe-build-file-path", f"Cargo root {cargo_root} is outside the workspace") from exc
    prefix = relative.as_posix()
    return "rust-toolchain.toml" if prefix in ("", ".") else f"{prefix}/rust-toolchain.toml"


def _cargo_config_rel(cargo_root: Path, workspace: Path) -> str:
    try:
        relative = cargo_root.resolve().relative_to(workspace.resolve())
    except (OSError, ValueError) as exc:
        raise CrateProfileError("unsafe-build-file-path", f"Cargo root {cargo_root} is outside the workspace") from exc
    prefix = relative.as_posix()
    return ".cargo/config.toml" if prefix in ("", ".") else f"{prefix}/.cargo/config.toml"


def _render_toolchain_file(channel: str) -> str:
    return f'[toolchain]\nchannel = "{channel}"\n'


def _candidate_toolchain_file(
    current: str | None,
    *,
    channel: str,
    prior_event: dict[str, Any] | None,
    path: str,
) -> tuple[str, list[dict[str, Any]], str]:
    desired = _render_toolchain_file(channel)
    if current is None:
        return desired, [{"path": f"{path}:toolchain.channel", "before": None, "after": channel}], "initial"
    document = _toml_load(current, path)
    table = document.get("toolchain")
    if not isinstance(table, dict):
        raise CrateProfileError("unsupported-toolchain-file", f"{path} has no `[toolchain]` table")
    current_channel = table.get("channel")
    if current_channel is not None and not isinstance(current_channel, str):
        raise CrateProfileError("unsupported-toolchain-file", f"{path} `toolchain.channel` is not a string")
    if current_channel == channel:
        return current, [], "unchanged"
    if _table_span(current, ("toolchain",)) is None:
        raise CrateProfileError(
            "unsupported-toolchain-file",
            f"{path} declares `toolchain.channel` with dotted syntax; rewrite it as a literal [toolchain] table",
        )
    if current_channel is None:
        transition = "initial"
    elif prior_event is None or prior_event.get("rust_toolchain") != current_channel:
        raise CrateProfileError(
            "conflicting-rust-toolchain",
            f"{path} pins channel {current_channel!r}; the selected toolchain requires {channel!r}, "
            "and no prior profile event authorizes that transition",
            ["restore the last profile-pinned channel or request a separately reviewed toolchain profile transition"],
        )
    else:
        transition = "toolchain-repin"
    candidate = _set_scalar(current, ("toolchain",), "channel", channel)
    expected = copy.deepcopy(document)
    expected["toolchain"]["channel"] = channel
    if _toml_load(candidate, "toolchain candidate") != expected:
        raise CrateProfileError("unrelated-settings-changed", f"the {path} edit would change values outside toolchain.channel")
    return candidate, [{"path": f"{path}:toolchain.channel", "before": current_channel, "after": channel}], transition


def _render_cargo_config(patch_path: str) -> str:
    return f'[patch.crates-io]\ncreusot-std = {{ path = {json.dumps(patch_path)} }}\n'


def _candidate_cargo_config(
    current: str | None,
    *,
    patch_path: str,
    prior_event: dict[str, Any] | None,
    path: str,
) -> tuple[str, list[dict[str, Any]], str]:
    desired = _render_cargo_config(patch_path)
    if current is None:
        return desired, [{"path": f"{path}:patch.crates-io.creusot-std.path", "before": None, "after": patch_path}], "initial"
    document = _toml_load(current, path)
    entry = _get_path(document, ("patch", "crates-io", "creusot-std"))
    if entry is None:
        candidate = _add_to_table(current, ("patch", "crates-io"), [f"creusot-std = {{ path = {json.dumps(patch_path)} }}"])
        expected = copy.deepcopy(document)
        _set_nested(expected, ("patch", "crates-io", "creusot-std"), {"path": patch_path})
        if _toml_load(candidate, "cargo config candidate") != expected:
            raise CrateProfileError("unrelated-settings-changed", f"the {path} edit would change values outside the creusot-std patch")
        return candidate, [{"path": f"{path}:patch.crates-io.creusot-std.path", "before": None, "after": patch_path}], "initial"
    if isinstance(entry, str) or not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
        raise CrateProfileError("unsupported-creusot-std-patch", f"{path} declares a creusot-std patch without a path string")
    current_path = entry["path"]
    if current_path == patch_path:
        return current, [], "unchanged"
    if prior_event is None or prior_event.get("creusot_std_patch_path") != current_path:
        raise CrateProfileError(
            "conflicting-creusot-std-patch",
            f"{path} patches creusot-std to {current_path!r}; the selected wrapper requires {patch_path!r}, "
            "and no prior profile event authorizes that transition",
        )
    table = _table_span(current, ("patch", "crates-io", "creusot-std"))
    if table is not None:
        candidate = _set_scalar(current, ("patch", "crates-io", "creusot-std"), "path", patch_path)
    else:
        lines, start, end = _table_span(current, ("patch", "crates-io")) or (None, 0, 0)
        if lines is None:
            raise CrateProfileError("unsupported-creusot-std-patch", f"cannot locate the creusot-std patch in {path}")
        matches = _assignment_indexes(lines, start, end, "creusot-std")
        if len(matches) != 1:
            raise CrateProfileError("unsupported-creusot-std-patch", f"cannot locate the inline creusot-std patch in {path}")
        line = lines[matches[0]]
        equal = line.find("=")
        rhs = line[equal + 1:].strip()
        comment = toml_text._find_unquoted_comment(rhs)
        rhs_value = rhs[:comment].rstrip() if comment is not None else rhs
        if not rhs_value.startswith("{"):
            raise CrateProfileError("unsupported-creusot-std-patch", f"the creusot-std patch in {path} is not an inline table")
        replacement = _replace_inline_member(rhs_value, "path", json.dumps(patch_path))
        lines[matches[0]] = _replace_assignment_rhs(line, "creusot-std", replacement)
        candidate = "".join(lines)
    expected = copy.deepcopy(document)
    expected["patch"]["crates-io"]["creusot-std"]["path"] = patch_path
    if _toml_load(candidate, "cargo config candidate") != expected:
        raise CrateProfileError("unrelated-settings-changed", f"the {path} edit would change values outside the creusot-std patch path")
    return candidate, [{"path": f"{path}:patch.crates-io.creusot-std.path", "before": current_path, "after": patch_path}], "toolchain-repin"


def _creusot_std_patch_path(
    entry: dict[str, Any],
    explicit: str | None,
) -> str | None:
    if explicit is not None:
        candidate = Path(explicit).expanduser().resolve()
        if not candidate.is_dir():
            raise CrateProfileError("creusot-std-path-unavailable", f"--creusot-std-path {explicit!r} is not a directory")
        return str(candidate)
    wrapper = _get_path(entry, ("nix", "store", "wrapper", "path"))
    if not isinstance(wrapper, str):
        return None
    candidate = Path(wrapper) / "share" / "creusot-std"
    if not candidate.is_dir():
        return None
    return str(candidate.resolve())


def _load_audit_schema(profile: str | None = None) -> dict[str, Any]:
    if profile == PROFILE_VERUS:
        return json.loads(resources.resource_path("docs", "cargo-verus-profile-audit-schema.json").read_text(encoding="utf-8"))
    return json.loads(resources.resource_path("docs", "crate-profile-audit-schema.json").read_text(encoding="utf-8"))


def _validate_audit_row(row: dict[str, Any], line: int = 0) -> None:
    profile = row.get("profile") if isinstance(row.get("profile"), str) else PROFILE_VERUS
    errors = sorted(make_validator(_load_audit_schema(profile)).iter_errors(row), key=lambda error: list(error.path))
    if errors:
        details = "; ".join(error.message for error in errors[:4])
        raise CrateProfileError("ledger-invalid", f"protected-write ledger line {line} has an invalid crate profile event: {details}")


def _ledger_path(workspace: Path) -> Path:
    path = write_authorization.grant_ledger_path(workspace)
    try:
        canonical = path.resolve()
        canonical.relative_to(workspace)
    except (OSError, RuntimeError, ValueError) as exc:
        raise CrateProfileError("unsafe-ledger-path", f"protected-write ledger escapes the workspace: {path}") from exc
    if path.is_symlink() or canonical != workspace / write_authorization.GRANT_LEDGER_REL:
        raise CrateProfileError("unsafe-ledger-path", f"protected-write ledger has symlinked components: {path}")
    return path


def _read_ledger(fd: int, path: Path) -> tuple[write_authorization.GrantLedger, list[dict[str, Any]]]:
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        chunks = []
        while chunk := os.read(fd, 1024 * 1024):
            chunks.append(chunk)
        raw_bytes = b"".join(chunks)
        raw = raw_bytes.decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise CrateProfileError("ledger-unreadable", f"cannot read protected-write ledger {path}: {exc}") from exc
    if raw_bytes and not raw_bytes.endswith(b"\n"):
        raise CrateProfileError("ledger-invalid", f"protected-write ledger {path} has an incomplete final line")
    ledger = write_authorization.GrantLedger(path=path)
    profile_events: list[dict[str, Any]] = []
    for number, line in enumerate(raw.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError as exc:
            raise CrateProfileError("ledger-invalid", f"protected-write ledger line {number} is not valid JSON") from exc
        if not isinstance(row, dict):
            raise CrateProfileError("ledger-invalid", f"protected-write ledger line {number} is not a JSON object")
        if row.get("event") == "grant":
            grant, reason = write_authorization.parse_grant(row, number)
            if grant is None:
                raise CrateProfileError("ledger-invalid", f"protected-write ledger line {number} is not a usable grant: {reason}")
            ledger.entries.append(grant)
        elif row.get("event") in {AUDIT_EVENT, LEGACY_VERUS_AUDIT_EVENT}:
            _validate_audit_row(row, number)
            profile_events.append(row)
        elif row.get("event") == toml_text.AUDIT_EVENT:
            toml_text._validate_audit_row(row, number)
    return ledger, profile_events


def profile_audit_events(workspace: Path) -> list[dict[str, Any]]:
    """Read every crate-profile audit event from the protected-write ledger.

    Read-only and tolerant of a missing ledger: a workspace that has never run
    configure-crate has no profile events, not an error.  A malformed profile
    event is still reported as a refusal because doctor must not silently skip
    the provenance it is about to trust.
    """
    workspace = workspace.resolve()
    path = _ledger_path(workspace)
    if not path.exists():
        return []
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise CrateProfileError("ledger-unreadable", f"cannot read protected-write ledger {path}: {exc}") from exc
    events: list[dict[str, Any]] = []
    for number, line in enumerate(raw.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError as exc:
            raise CrateProfileError("ledger-invalid", f"protected-write ledger line {number} is not valid JSON") from exc
        if not isinstance(row, dict):
            raise CrateProfileError("ledger-invalid", f"protected-write ledger line {number} is not a JSON object")
        if row.get("event") in {AUDIT_EVENT, LEGACY_VERUS_AUDIT_EVENT}:
            _validate_audit_row(row, number)
            events.append(row)
    return events


def _event_moment(row: dict[str, Any]) -> datetime | None:
    raw = row.get("recorded_at")
    if not isinstance(raw, str):
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


def _event_order(row: dict[str, Any], index: int) -> tuple[datetime, int]:
    """Chronology of an audit event: its recorded time, then ledger position.

    The ledger is append-only, so position is the tie-break when two events
    carry the same second-resolution ``recorded_at``.  The recorded time is
    still the primary key because it is the event's own statement of when the
    profiled state was observed; an event appended later with an earlier
    timestamp cannot silently supersede a newer observation.
    """
    return (_event_moment(row) or datetime.min.replace(tzinfo=timezone.utc), index)


def _event_build_files(row: dict[str, Any]):
    """Yield the build-file records an audit event establishes.

    Newer Creusot/Kani events carry ``build_files``.  Legacy cargo-verus
    events record only their manifest as ``path``/``after_hash``; both shapes
    participate in path reconciliation.
    """
    build_files = row.get("build_files")
    if isinstance(build_files, list):
        yield from build_files
    elif isinstance(row.get("path"), str) and isinstance(row.get("after_hash"), str):
        yield {
            "path": row["path"],
            "after_hash": row["after_hash"],
            "result": row.get("result"),
            "grant_id": row.get("grant_id"),
        }
        lock_rel = row.get("lock_path")
        lock_hashes = row.get("cargo_lock_hashes")
        if isinstance(lock_rel, str) and isinstance(lock_hashes, dict):
            lock_item = {
                "path": lock_rel,
                "role": "cargo-lock",
                "before_hash": lock_hashes.get("before_hash"),
                "after_hash": lock_hashes.get("after_hash"),
                "result": lock_hashes.get("result"),
            }
            if isinstance(lock_hashes.get("grant_id"), str):
                lock_item["grant_id"] = lock_hashes["grant_id"]
            yield lock_item


def _build_file_changed(item: dict[str, Any]) -> bool:
    """Whether an audit entry records a real change to its build file.

    ``result`` is the profile's own label, but the hashes are the observed
    bytes.  A forged or stale ``unchanged``/``preserved`` label cannot turn a
    real before/after difference into a no-op.
    """
    if item.get("result") == "updated":
        return True
    return "before_hash" in item and item.get("before_hash") != item.get("after_hash")


def _build_file_authorization_error(
    row: dict[str, Any],
    item: dict[str, Any],
    descriptor: dict[str, Any],
    ledger: write_authorization.GrantLedger,
) -> str | None:
    """Why an event's recorded build-file update is not authorized, or None.

    A later event may only supersede an earlier audit of the same path if its
    own update was authorized.  Otherwise appending a forged event (or
    recording a real write made without a grant) would let unaudited drift
    become the new expected hash merely by being newer.
    """
    rel = item["path"]
    if not _build_file_changed(item):
        return None
    allowed_roots, protected_roots = _write_set_roots(descriptor)
    if write_authorization.protecting_pattern(allowed_roots, rel):
        return None
    if not write_authorization.protecting_pattern(protected_roots, rel):
        return f"{rel} is covered by neither allowed_roots nor protected_roots"
    grant_id = item.get("grant_id")
    if not isinstance(grant_id, str) or not grant_id:
        return f"the update to {rel} records no grant id"
    matching = [grant for grant in ledger.entries if grant.grant_id == grant_id]
    if not matching:
        return f"grant {grant_id!r} is not a usable record in the protected-write ledger"
    issue = row.get("issue")
    applicable = [
        grant
        for grant in matching
        if grant.issue == issue
        and grant.op == write_authorization.OP_WRITE
        and grant.path_kind == write_authorization.PATH_KIND_EXACT
        and grant.path == rel
    ]
    if not applicable:
        return f"grant {grant_id!r} does not bind an exact write for {rel} on issue {issue!r}"
    moment = _event_moment(row)
    if moment is None:
        return "the event has no usable recorded_at timestamp"
    supervisors = write_authorization.supervisor_authorities(descriptor)
    for grant in applicable:
        issued = _event_moment({"recorded_at": grant.issued_at})
        expires = _event_moment({"recorded_at": grant.expires_at})
        supervisor_ok = (
            grant.issuer_kind != write_authorization.ISSUER_KIND_SUPERVISOR
            or grant.issuer in supervisors
        )
        if issued is not None and expires is not None and issued <= moment < expires and supervisor_ok:
            return None
    return (
        f"grant {grant_id!r} was not an authorized window at the event's "
        f"recorded_at {row.get('recorded_at')!r}"
    )


def profile_build_file_errors(
    workspace: Path,
    descriptor: dict[str, Any],
) -> list[str]:
    """Compare the audited baseline of each build file with the files on disk,
    and the latest event for each crate with the descriptor.

    Build files are reconciled by path, not per crate: two crates in one Cargo
    workspace share a root ``Cargo.lock``/``rust-toolchain.toml``, so a later
    authorized update to that path is the current audited state for both.
    The first observation of a path establishes its baseline; after that only
    a newer authorized *change* may move it.  An unchanged observation is not
    a new baseline: accepting one would let an out-of-band write be blessed
    merely because a later configure happened to see it.  An event whose
    change has no valid grant is reported and cannot hide unaudited drift.
    Per-crate toolchain selections are still checked independently against
    the current descriptor, and an event in another workspace cannot
    supersede anything.
    """
    workspace = workspace.resolve()
    events = profile_audit_events(workspace)
    ledger = write_authorization.read_grant_ledger(workspace, _ledger_path(workspace))

    latest_crate: dict[tuple[str, str], tuple[tuple[datetime, int], dict[str, Any]]] = {}
    latest_path: dict[str, tuple[tuple[datetime, int], dict[str, Any], dict[str, Any]]] = {}
    errors: list[str] = []
    for index, row in enumerate(events):
        crate = row.get("crate")
        profile = row.get("profile")
        order = _event_order(row, index)
        if (
            isinstance(crate, str)
            and isinstance(profile, str)
            and ((crate, profile) not in latest_crate or order > latest_crate[(crate, profile)][0])
        ):
            latest_crate[(crate, profile)] = (order, row)
        label = f"{row.get('crate_dir')} ({profile})"
        for item in _event_build_files(row):
            if not isinstance(item, dict) or not isinstance(item.get("path"), str):
                errors.append(f"{label}: profile audit record has an invalid build_files entry")
                continue
            rel = item["path"]
            authorization_error = _build_file_authorization_error(row, item, descriptor, ledger)
            if authorization_error is not None:
                errors.append(
                    f"{label}: build file {rel} update is not authorized: {authorization_error}"
                )
                continue
            previous = latest_path.get(rel)
            if previous is None:
                # Even an unchanged observation audits a path that had no
                # earlier baseline.  Later observations must not move it.
                latest_path[rel] = (order, row, item)
            elif _build_file_changed(item) and order > previous[0]:
                # Only a real, authorized change becomes the new baseline.
                latest_path[rel] = (order, row, item)

    for rel, (_order, row, item) in sorted(latest_path.items()):
        profile = row.get("profile")
        label = f"{row.get('crate_dir')} ({profile})"
        try:
            path = ligature_install.safe_target(workspace, rel)
        except (OSError, ligature_install.InstallError) as exc:
            errors.append(f"{label}: build file {rel!r} is unsafe: {exc}")
            continue
        expected = item.get("after_hash")
        if "build_files" not in row:
            # Preserve the original cargo-verus diagnostic for its
            # ``path``/``after_hash`` event shape.
            if not path.is_file() or path.is_symlink() or _sha256(path.read_bytes()) != expected:
                errors.append(f"{label}: {rel} no longer matches its cargo-verus audit event")
            continue
        if path.is_symlink():
            errors.append(f"{label}: build file {rel} is now a symlink")
            continue
        exists = path.is_file()
        if expected is None:
            if exists:
                errors.append(f"{label}: build file {rel} exists but the audited profile recorded it absent")
            continue
        if not exists:
            errors.append(f"{label}: audited build file {rel} is missing")
            continue
        actual = _sha256(path.read_bytes())
        if actual != expected:
            errors.append(
                f"{label}: build file {rel} no longer matches the audited profile "
                f"({actual}, expected {expected})"
            )

    for (_crate, profile), (_order, row) in sorted(latest_crate.items()):
        label = f"{row.get('crate_dir')} ({profile})"
        if profile == PROFILE_VERUS:
            continue
        info = PROFILES.get(profile)
        crate_dir = row.get("crate_dir")
        if info is None or not isinstance(crate_dir, str):
            continue
        try:
            entry, _selection = _selection_for_crate(descriptor, workspace, crate_dir, str(info["verifier"]))
        except CrateProfileError as exc:
            errors.append(f"{label}: current descriptor selection no longer resolves: {exc}")
            continue
        if entry.get("id") != row.get("matrix_entry"):
            errors.append(
                f"{label}: configured matrix entry {row.get('matrix_entry')!r} does not match the "
                f"current descriptor selection {entry.get('id')!r}"
            )
    return errors


def _write_set_roots(descriptor: dict[str, Any]) -> tuple[list[str], list[str]]:
    write_set_decl = descriptor.get("write_set", {})
    write_set_decl = write_set_decl if isinstance(write_set_decl, dict) else {}
    allowed_roots = [item for item in write_set_decl.get("allowed_roots", []) if isinstance(item, str)]
    protected_roots = [item for item in write_set_decl.get("protected_roots", []) if isinstance(item, str)]
    return allowed_roots, protected_roots


def _usable_grant(
    ledger: write_authorization.GrantLedger,
    descriptor: dict[str, Any],
    path_rel: str,
    issue: int,
    grant_id: str | None,
    workspace: Path,
) -> write_authorization.Grant | None:
    statuses = ledger.statuses(
        issue=issue,
        supervisors=write_authorization.supervisor_authorities(descriptor),
        verifiers=write_authorization.verifier_agents(descriptor),
        verification_ids=write_authorization.passing_verification_ids(workspace, descriptor),
    )
    usable = [
        grant for grant, status in statuses
        if status == write_authorization.STATUS_ACTIVE
        and grant.issue == issue
        and grant.path == path_rel
        and grant.path_kind == write_authorization.PATH_KIND_EXACT
        and grant.op == write_authorization.OP_WRITE
        and (grant_id is None or grant.grant_id == grant_id)
    ]
    return usable[-1] if usable else None


def _authorize(
    ledger: write_authorization.GrantLedger,
    descriptor: dict[str, Any],
    manifest_rel: str,
    issue: int,
    grant_id: str | None,
    workspace: Path,
) -> write_authorization.Grant:
    allowed_roots, protected_roots = _write_set_roots(descriptor)
    allowed = write_authorization.protecting_pattern(allowed_roots, manifest_rel)
    protected = write_authorization.protecting_pattern(protected_roots, manifest_rel)
    if allowed:
        raise CrateProfileError("manifest-not-protected", f"{manifest_rel} is already allowed by `{allowed}` and does not need a protected-write grant")
    if not protected:
        raise CrateProfileError("manifest-not-protected", f"no protected_roots pattern covers {manifest_rel}", [f"authorize-write --issue {issue} --path {manifest_rel} --op write --issuer <name>"])
    ledger_protected = write_authorization.ledger_protected_by(protected_roots, write_authorization.GRANT_LEDGER_REL)
    if ledger_protected:
        raise CrateProfileError("ledger-protected", f"protected-write ledger is under protected_roots pattern {ledger_protected!r}, so it cannot authorize writes")
    grant = _usable_grant(ledger, descriptor, manifest_rel, issue, grant_id, workspace)
    if grant is not None:
        return grant
    statuses = ledger.statuses(
        issue=issue,
        supervisors=write_authorization.supervisor_authorities(descriptor),
        verifiers=write_authorization.verifier_agents(descriptor),
        verification_ids=write_authorization.passing_verification_ids(workspace, descriptor),
    )
    matching = [grant for grant, _status in statuses if grant.covers(manifest_rel)]
    if grant_id is not None:
        matching = [grant for grant in matching if grant.grant_id == grant_id]
    nearby = ", ".join(f"{grant.grant_id}:{status} ({grant.op} {grant.path})" for grant, status in statuses if grant.covers(manifest_rel))
    detail = f"no active exact write grant authorizes {manifest_rel} for issue {issue}"
    if grant_id and not matching:
        detail = f"grant {grant_id!r} does not exactly authorize {manifest_rel} for issue {issue}"
    if nearby:
        detail += f"; matching records: {nearby}"
    raise CrateProfileError("missing-or-invalid-grant", detail, [f"authorize-write --issue {issue} --path {manifest_rel} --op write --issuer <name>"])


def _authorize_build_file(
    ledger: write_authorization.GrantLedger,
    descriptor: dict[str, Any],
    path_rel: str,
    issue: int,
    grant_id: str | None,
    workspace: Path,
) -> write_authorization.Grant | None:
    """Authorize a non-manifest profile build file.

    A path under ``allowed_roots`` needs no capability record.  A protected
    path needs an active exact write grant, exactly as the manifest does.  A
    path in neither set is refused rather than written outside the declared
    write set.
    """
    allowed_roots, protected_roots = _write_set_roots(descriptor)
    if write_authorization.protecting_pattern(allowed_roots, path_rel):
        return None
    if not write_authorization.protecting_pattern(protected_roots, path_rel):
        raise CrateProfileError(
            "build-file-not-in-write-set",
            f"{path_rel} is neither allowed nor protected by project-descriptor.json write_set",
            [f"declare {path_rel} under allowed_roots or protected_roots"],
        )
    ledger_protected = write_authorization.ledger_protected_by(protected_roots, write_authorization.GRANT_LEDGER_REL)
    if ledger_protected:
        raise CrateProfileError("ledger-protected", f"protected-write ledger is under protected_roots pattern {ledger_protected!r}, so it cannot authorize writes")
    grant = _usable_grant(ledger, descriptor, path_rel, issue, grant_id, workspace)
    if grant is None:
        raise CrateProfileError(
            "missing-or-invalid-grant",
            f"no active exact write grant authorizes {path_rel} for issue {issue}",
            [f"authorize-write --issue {issue} --path {path_rel} --op write --issuer <name>"],
        )
    return grant


def _run(argv: list[str], cwd: Path, *, timeout: int = 600) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=timeout, check=False)
    except FileNotFoundError as exc:
        raise CrateProfileError("validator-unavailable", f"required command is not available: {argv[0]}") from exc
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CrateProfileError("validation-failed", f"command could not complete: {' '.join(argv)}: {exc}") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise CrateProfileError("validation-failed", f"`{' '.join(argv)}` failed with exit {result.returncode}" + (f": {detail[-900:]}" if detail else ""))
    return result


def _cargo_argv(argv: list[str], *, lock_writes_allowed: bool) -> list[str]:
    """Return a Cargo argv that cannot write Cargo.lock when it is unauthorized.

    ``--locked`` makes Cargo fail closed instead of creating or refreshing the
    lockfile.  Applying the authorization decision to every command -- rather
    than restoring bytes afterwards -- is what keeps a protected lock from
    being written even transiently or on a failure path.
    """
    if lock_writes_allowed or "--locked" in argv:
        return list(argv)
    return [*argv, "--locked"]


def _run_cargo(
    argv: list[str],
    cwd: Path,
    *,
    lock_writes_allowed: bool,
    timeout: int = 600,
) -> subprocess.CompletedProcess[str]:
    return _run(_cargo_argv(argv, lock_writes_allowed=lock_writes_allowed), cwd, timeout=timeout)


def _is_locked_refusal(error: CrateProfileError) -> bool:
    """Whether a failed command was Cargo refusing to update a locked file."""
    detail = str(error).lower()
    return "--locked" in detail and ("lock file" in detail or "cargo.lock" in detail)


def _lock_refusal_error(
    profile: str,
    issue: int,
    lock_rel: str,
    cause: CrateProfileError,
    *,
    protected: bool,
    allowed: bool,
) -> CrateProfileError:
    """Map Cargo's locked refusal to the profile's honest, actionable error."""
    if profile == PROFILE_VERUS:
        required_inputs = (
            [
                f"authorize-write --issue {issue} --path {lock_rel} --op write --issuer <name>",
                f"or move {lock_rel} under allowed_roots if the workspace does not treat it as protected",
            ]
            if protected or allowed
            else [
                f"declare {lock_rel} under allowed_roots or protected_roots in project-descriptor.json",
                f"authorize-write --issue {issue} --path {lock_rel} --op write --issuer <name>",
            ]
        )
        return CrateProfileError(
            "cargo-lock-unvalidated",
            f"the retained {lock_rel} does not satisfy `cargo check --locked --offline` for "
            f"{PROFILE_VERUS}; Cargo was run with --locked because no active exact write grant "
            f"or allowed root authorizes updating it ({cause})",
            required_inputs,
        )
    if not protected and not allowed:
        return CrateProfileError(
            "cargo-lock-not-in-write-set",
            f"the configured profile needs to change {lock_rel}, but that path is neither under "
            f"`allowed_roots` nor any `protected_roots` pattern, so no write grant can authorize "
            f"it; Cargo was run with --locked, so the lockfile was not written. The retained "
            f"{lock_rel} does not satisfy `cargo check --locked --offline` ({cause})",
            [f"declare {lock_rel} under allowed_roots or protected_roots in project-descriptor.json"],
        )
    return CrateProfileError(
        "cargo-lock-unauthorized-change",
        f"the configured profile needs to change {lock_rel}, but no active exact write grant "
        f"authorizes that change for issue {issue}; Cargo was run with --locked, so the protected "
        f"lockfile was not written. The retained {lock_rel} does not satisfy "
        f"`cargo check --locked --offline` ({cause})",
        [
            f"authorize-write --issue {issue} --path {lock_rel} --op write --issuer <name>",
            f"or move {lock_rel} under allowed_roots if the workspace does not treat it as protected",
        ],
    )


def _metadata(workspace: Path, manifest: Path) -> dict[str, Any]:
    # ``--no-deps`` does not resolve the dependency graph, and ``--locked``
    # additionally forbids Cargo from creating or refreshing Cargo.lock while
    # it reads the manifest.  Metadata must therefore be able to run before the
    # lockfile write authorization is known without ever writing that file.
    result = _run(
        ["cargo", "metadata", "--no-deps", "--format-version", "1", "--locked", "--manifest-path", str(manifest)],
        workspace,
        timeout=60,
    )
    try:
        document = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise CrateProfileError("cargo-metadata-invalid", "cargo metadata returned invalid JSON") from exc
    if not isinstance(document, dict) or not isinstance(document.get("packages"), list) or not isinstance(document.get("workspace_root"), str):
        raise CrateProfileError("cargo-metadata-invalid", "cargo metadata omitted package or workspace-root data")
    target_path = manifest.resolve()
    packages = [item for item in document["packages"] if isinstance(item, dict) and Path(str(item.get("manifest_path", ""))).resolve() == target_path]
    if len(packages) != 1:
        raise CrateProfileError("crate-not-in-workspace", f"Cargo metadata did not identify exactly one package for {manifest}")
    cargo_root = Path(document["workspace_root"]).resolve()
    project_root = workspace.resolve()
    try:
        cargo_root.relative_to(project_root)
    except ValueError as exc:
        raise CrateProfileError(
            "cargo-root-outside-project",
            f"Cargo metadata resolved workspace root {cargo_root} outside the Ligature project {project_root}",
        ) from exc
    try:
        target_path.relative_to(cargo_root)
    except ValueError as exc:
        raise CrateProfileError(
            "cargo-root-not-ancestor",
            f"Cargo metadata root {cargo_root} is not an ancestor of the declared crate manifest {target_path}",
        ) from exc
    return {"document": document, "package": packages[0], "workspace_root": cargo_root}


def _prior_event(
    events: list[dict[str, Any]],
    path: str,
    crate: str,
    profile: str = PROFILE,
) -> dict[str, Any] | None:
    matches = [row for row in events if row.get("path") == path and row.get("crate") == crate and row.get("profile") == profile]
    return matches[-1] if matches else None


def _latest_event(
    events: list[dict[str, Any]],
    *,
    path: str,
    profile: str,
) -> dict[str, Any] | None:
    matches = [row for row in events if row.get("path") == path and row.get("profile") == profile]
    return matches[-1] if matches else None


def _grant_already_used(events: list[dict[str, Any]], grant_id: str, path: str) -> bool:
    for row in events:
        if row.get("grant_id") == grant_id and row.get("path") == path and row.get("result") == "updated":
            return True
        for item in row.get("build_files", []) if isinstance(row.get("build_files"), list) else []:
            if (
                isinstance(item, dict)
                and item.get("grant_id") == grant_id
                and item.get("path") == path
                and item.get("result") == "updated"
            ):
                return True
        lock_hashes = row.get("cargo_lock_hashes")
        if (
            row.get("lock_path") == path
            and isinstance(lock_hashes, dict)
            and lock_hashes.get("grant_id") == grant_id
            and lock_hashes.get("result") == "updated"
        ):
            return True
    return False


def _sha256(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _crate_manifest_snapshot(workspace: Path, descriptor: dict[str, Any]) -> dict[str, bytes]:
    """Snapshot the workspace and declared crate manifests so Cargo validation
    cannot silently rewrite build configuration outside the selected profile.
    """
    snapshots: dict[str, bytes] = {}
    try:
        declared = scaffold_crate.declared_crates(descriptor)
    except scaffold_crate.ScaffoldError as exc:
        raise CrateProfileError("invalid-crate-declarations", str(exc)) from exc
    manifest_rels = {"Cargo.toml", *(f"{crate_dir}/Cargo.toml" for crate_dir, _entry in declared)}
    for rel in sorted(manifest_rels):
        path = ligature_install.safe_target(workspace, rel)
        if path.is_symlink():
            raise CrateProfileError("unsafe-manifest-path", f"declared crate manifest is a symlink: {rel}")
        if path.exists() and not path.is_file():
            raise CrateProfileError("unsafe-manifest-path", f"declared crate manifest is not a regular file: {rel}")
        if path.is_file():
            snapshots[rel] = path.read_bytes()
    return snapshots


def _assert_crate_manifests_preserved(
    workspace: Path,
    descriptor: dict[str, Any],
    snapshots: dict[str, bytes],
    target_rel: str,
    expected_target: bytes,
) -> None:
    current = _crate_manifest_snapshot(workspace, descriptor)
    expected = dict(snapshots)
    expected[target_rel] = expected_target
    if current.keys() != expected.keys():
        changed = sorted(set(current) ^ set(expected))
        raise CrateProfileError("crate-manifest-set-changed", "Cargo validation changed the set of declared crate manifests: " + ", ".join(changed))
    changed = [rel for rel, raw in expected.items() if current.get(rel) != raw]
    if changed:
        raise CrateProfileError("crate-manifest-changed", "Cargo validation changed crate manifest(s) outside the requested profile: " + ", ".join(sorted(changed)))


def _read_lock_bytes(lock_path: Path) -> bytes | None:
    """Read the current lockfile state without following or writing anything."""
    if lock_path.is_symlink():
        raise CrateProfileError("unsafe-cargo-lock", f"Cargo.lock became a symlink during validation: {lock_path}")
    if not lock_path.exists():
        return None
    if not lock_path.is_file():
        raise CrateProfileError("unsafe-cargo-lock", f"Cargo.lock is not a regular file: {lock_path}")
    return lock_path.read_bytes()


def _restore_lock(
    lock_path: Path,
    original: bytes | None,
    *,
    authorized: bool,
    lock_rel: str,
    issue: int,
) -> None:
    """Return Cargo.lock to its original bytes without unauthorized writes.

    The comparison comes first: a rollback on a failure path must not rewrite a
    lockfile that never changed, because that write would itself be a protected
    write.  If the lock did change when Cargo was not authorized to write it,
    refuse instead of writing the original bytes back -- repairing the file
    would still be an unauthorized write and would hide the breach.
    """
    if lock_path.is_symlink():
        raise CrateProfileError("unsafe-cargo-lock", f"Cargo.lock became a symlink during validation: {lock_path}")
    current = _read_lock_bytes(lock_path)
    if current == original:
        return
    if not authorized:
        raise CrateProfileError(
            "cargo-lock-unauthorized-change",
            f"{lock_rel} changed although no exact write grant authorized it; refusing to write the "
            "protected lockfile without authorization",
            [f"authorize-write --issue {issue} --path {lock_rel} --op write --issuer <name>"],
        )
    if original is None:
        if lock_path.exists():
            if not lock_path.is_file():
                raise CrateProfileError("unsafe-cargo-lock", f"Cargo.lock is not a regular file: {lock_path}")
            lock_path.unlink()
    else:
        try:
            text = original.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise CrateProfileError("unsafe-cargo-lock", "Cargo.lock is not UTF-8 and cannot be safely restored") from exc
        atomic_write.write_atomically(lock_path, text)


def _read_optional_build_file(workspace: Path, path_rel: str) -> tuple[bytes | None, str | None]:
    path = ligature_install.safe_target(workspace, path_rel)
    if path.is_symlink():
        raise CrateProfileError("unsafe-build-file-path", f"profile build file is a symlink: {path_rel}")
    if path.exists() and not path.is_file():
        raise CrateProfileError("unsafe-build-file-path", f"profile build file is not a regular file: {path_rel}")
    if not path.exists():
        return None, None
    try:
        raw = path.read_bytes()
        return raw, raw.decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise CrateProfileError("build-file-unreadable", f"cannot read {path_rel}: {exc}") from exc


def _restore_written_build_files(written: list[tuple[Path, str | None, str]]) -> None:
    for path, original, rendered in reversed(written):
        try:
            if path.read_bytes() != rendered.encode("utf-8"):
                continue
            if original is None:
                path.unlink()
            else:
                atomic_write.write_atomically(path, original)
        except OSError:
            continue


def _overall_transition(candidates: list[str], profile: str) -> str:
    if "toolchain-repin" in candidates or "verus-toolchain-repin" in candidates:
        return "verus-toolchain-repin" if profile == PROFILE_VERUS else "toolchain-repin"
    if all(item == "unchanged" for item in candidates):
        return "unchanged"
    return "initial"


def configure_crate_profile(
    workspace_root: Path,
    *,
    issue: int,
    crate: str,
    profile: str,
    descriptor_path: Path | None = None,
    grant_id: str | None = None,
    creusot_std_path: str | None = None,
) -> tuple[dict[str, Any], str]:
    if isinstance(issue, bool) or not isinstance(issue, int) or issue < 1:
        raise CrateProfileError("invalid-issue", "--issue must be a positive integer")
    if profile not in PROFILES:
        raise CrateProfileError(
            "unsupported-profile",
            f"unsupported crate profile {profile!r}; supported profiles: {', '.join(sorted(PROFILES))}",
        )
    profile_info = PROFILES[profile]
    verifier = str(profile_info["verifier"])
    cfg = str(profile_info["cfg"])
    dependency = profile_info.get("dependency")
    workspace = workspace_root.resolve()
    if not workspace.is_dir():
        raise CrateProfileError("invalid-workspace", f"workspace is not a directory: {workspace}")
    if descriptor_path is None:
        descriptor_path = workspace / "project-descriptor.json"
    try:
        descriptor = load_project_descriptor(descriptor_path)
    except (OSError, ProjectDescriptorError) as exc:
        raise CrateProfileError("invalid-descriptor", f"cannot load project descriptor: {exc}") from exc

    try:
        crate_dir, _entry = scaffold_crate.resolve_crate(descriptor, crate)
        target = scaffold_crate.classify_target(workspace, descriptor, crate_dir)
    except scaffold_crate.ScaffoldError as exc:
        raise CrateProfileError("invalid-crate", str(exc)) from exc
    manifest_path = ligature_install.safe_target(workspace, target.manifest_rel)
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise CrateProfileError("existing-manifest-required", f"configure-crate requires the existing declared crate manifest {target.manifest_rel}; it never creates a crate")
    if manifest_path.resolve() != workspace / target.manifest_rel:
        raise CrateProfileError("unsafe-manifest-path", f"{target.manifest_rel} resolves outside the workspace")
    try:
        source_bytes = manifest_path.read_bytes()
        original = source_bytes.decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise CrateProfileError("cargo-manifest-unreadable", f"cannot read {manifest_path}: {exc}") from exc
    original_data = _toml_load(original, target.manifest_rel)
    package = original_data.get("package")
    crate_name = package.get("name") if isinstance(package, dict) else None
    if crate_name != target.package:
        raise CrateProfileError("declared-package-mismatch", f"{target.manifest_rel} declares package {crate_name!r}, but descriptor crate_dir requires {target.package!r}")

    ledger_path = _ledger_path(workspace)
    try:
        ledger_fd = os.open(ledger_path, os.O_RDWR | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError as exc:
        raise CrateProfileError("missing-or-invalid-grant", f"no protected-write ledger exists, so no grant can authorize {target.manifest_rel}", [f"authorize-write --issue {issue} --path {target.manifest_rel} --op write --issuer <name>"]) from exc
    except OSError as exc:
        raise CrateProfileError("ledger-unreadable", f"cannot open protected-write ledger {ledger_path}: {exc}") from exc

    rendered_text: str | None = None
    original_ledger_size = 0
    lock_path: Path | None = None
    lock_before: bytes | None = None
    lock_rel = ""
    lock_grant: write_authorization.Grant | None = None
    lock_grant_replayed = False
    lock_writes_allowed = False
    written: list[tuple[Path, str | None, str]] = []
    plans: list[dict[str, Any]] = []
    try:
        fcntl.flock(ledger_fd, fcntl.LOCK_EX)
        ledger_stat = os.stat(ledger_path, follow_symlinks=False)
        fd_stat = os.fstat(ledger_fd)
        if not stat.S_ISREG(fd_stat.st_mode) or (ledger_stat.st_dev, ledger_stat.st_ino) != (fd_stat.st_dev, fd_stat.st_ino) or fd_stat.st_nlink != 1:
            raise CrateProfileError("unsafe-ledger-path", "protected-write ledger is not a stable regular file")
        original_ledger_size = fd_stat.st_size
        ledger, events = _read_ledger(ledger_fd, ledger_path)
        manifest_grant = _authorize(ledger, descriptor, target.manifest_rel, issue, grant_id, workspace)
        crate_manifests_before = _crate_manifest_snapshot(workspace, descriptor)
        # Metadata is read-only for the lockfile (``--no-deps --locked``), so
        # the Cargo root is known before the first command that could resolve
        # dependencies.  Authorization is then decided before any such command
        # can run, not after a transient write has already happened.
        metadata = _metadata(workspace, manifest_path)
        cargo_root = metadata["workspace_root"]
        # Cargo keeps Cargo.lock at its own workspace root. For a standalone
        # declared crate this is the crate directory, not Ligature's project
        # root, which does not need a Cargo.toml.
        lock_path = cargo_root / "Cargo.lock"
        lock_before = _read_lock_bytes(lock_path)
        try:
            lock_rel = lock_path.resolve().relative_to(workspace).as_posix()
        except ValueError as exc:
            raise CrateProfileError(
                "unsafe-cargo-lock",
                f"Cargo workspace root {cargo_root} does not resolve inside the Ligature project {workspace}",
            ) from exc
        allowed_roots, protected_roots = _write_set_roots(descriptor)
        allowed_lock = write_authorization.protecting_pattern(allowed_roots, lock_rel)
        protected_lock = write_authorization.protecting_pattern(protected_roots, lock_rel)
        if allowed_lock is None and protected_lock is not None:
            lock_grant = _usable_grant(ledger, descriptor, lock_rel, issue, None, workspace)
            if lock_grant is not None and lock_grant.one_shot and _grant_already_used(events, lock_grant.grant_id, lock_rel):
                # A spent one-shot grant must not authorize another write, but
                # it must not block an idempotent rerun that needs no change
                # either: run locked, and only refuse (as grant-replayed) if
                # Cargo then proves the lock needs updating.
                lock_grant_replayed = True
        lock_writes_allowed = allowed_lock is not None or (
            lock_grant is not None and not lock_grant_replayed
        )

        workspace_cargo = cargo_root / "Cargo.toml"
        try:
            workspace_data = _toml_load(workspace_cargo.read_text(encoding="utf-8"), str(workspace_cargo))
        except OSError as exc:
            raise CrateProfileError("workspace-manifest-unreadable", f"cannot read Cargo workspace root {workspace_cargo}: {exc}") from exc

        prior = _prior_event(events, target.manifest_rel, target.package, profile)
        selection: dict[str, Any] | None = None
        entry: dict[str, Any] | None = None
        verifier_version = ""
        dependency_version: str | None = None
        toolchain = ""
        transition = "initial"
        fields: list[dict[str, Any]] = []

        if profile == PROFILE_VERUS:
            verus = _verus_binary(descriptor, workspace)
            verus_version, toolchain, vstd_version = _read_toolchain(verus, workspace)
            verifier_version = verus_version
            dependency_version = vstd_version
            rendered_text, expected_data, fields, transition = _candidate_manifest(
                original, original_data, workspace_data, vstd_version, prior
            )
            if _toml_load(rendered_text, "configured Cargo.toml") != expected_data:
                raise CrateProfileError("unrelated-settings-changed", "the profile editor changed TOML data outside the declared fields")
        else:
            entry, selection = _selection_for_crate(descriptor, workspace, crate_dir, verifier)
            rust = entry.get("toolchain", {}).get("rust", {})
            if not isinstance(rust, dict) or not isinstance(rust.get("toolchain"), str):
                raise CrateProfileError("invalid-toolchain-selection", f"matrix entry {entry.get('id')!r} has no Rust toolchain channel")
            toolchain = rust["toolchain"]
            primary = entry.get("toolchain", {}).get("primary", {})
            if not isinstance(primary, dict) or not isinstance(primary.get("version"), str):
                raise CrateProfileError("invalid-toolchain-selection", f"matrix entry {entry.get('id')!r} has no primary verifier version")
            verifier_version = primary["version"]
            if profile == PROFILE_CREUSOT:
                dependency_version = _supporting_tool_version(entry, "creusot-std", "verifier-std")
                rendered_text, expected_data, fields, transition = _candidate_dependency_manifest(
                    original,
                    original_data,
                    workspace_data,
                    dependency="creusot-std",
                    desired_version=dependency_version,
                    cfg=cfg,
                    prior_version=prior.get("creusot_std_version") if prior else None,
                    profile_label=profile,
                )
            else:
                rendered_text, expected_data, fields, transition = _candidate_kani_manifest(
                    original,
                    original_data,
                    workspace_data,
                    cfg=cfg,
                    prior_event=prior,
                )

        if manifest_path.read_bytes() != source_bytes:
            raise CrateProfileError("cargo-manifest-changed", "Cargo.toml changed while profile settings were being prepared; no write was made")

        plans.append({
            "path": target.manifest_rel,
            "role": "manifest",
            "path_obj": manifest_path,
            "original_bytes": source_bytes,
            "original_text": original,
            "desired_text": rendered_text,
            "fields": fields,
            "transition": transition,
        })

        if profile in (PROFILE_CREUSOT, PROFILE_KANI):
            toolchain_rel = _toolchain_file_rel(cargo_root, workspace)
            toolchain_before, toolchain_text = _read_optional_build_file(workspace, toolchain_rel)
            desired_toolchain, toolchain_fields, toolchain_transition = _candidate_toolchain_file(
                toolchain_text,
                channel=toolchain,
                prior_event=_latest_event(events, path=toolchain_rel, profile=profile),
                path=toolchain_rel,
            )
            plans.append({
                "path": toolchain_rel,
                "role": "rust-toolchain",
                "path_obj": ligature_install.safe_target(workspace, toolchain_rel),
                "original_bytes": toolchain_before,
                "original_text": toolchain_text,
                "desired_text": desired_toolchain,
                "fields": toolchain_fields,
                "transition": toolchain_transition,
            })

        patch_path: str | None = None
        if profile == PROFILE_CREUSOT and entry is not None:
            explicit = creusot_std_path if creusot_std_path is not None else os.environ.get("LIGATURE_CREUSOT_STD_PATH")
            patch_path = _creusot_std_patch_path(entry, explicit)
            if patch_path is not None:
                config_rel = _cargo_config_rel(cargo_root, workspace)
                config_before, config_text = _read_optional_build_file(workspace, config_rel)
                desired_config, config_fields, config_transition = _candidate_cargo_config(
                    config_text,
                    patch_path=patch_path,
                    prior_event=_latest_event(events, path=config_rel, profile=profile),
                    path=config_rel,
                )
                plans.append({
                    "path": config_rel,
                    "role": "cargo-config",
                    "path_obj": ligature_install.safe_target(workspace, config_rel),
                    "original_bytes": config_before,
                    "original_text": config_text,
                    "desired_text": desired_config,
                    "fields": config_fields,
                    "transition": config_transition,
                })

        for plan in plans:
            plan["changed"] = plan["original_text"] != plan["desired_text"]
            if plan["role"] == "manifest":
                plan["grant"] = manifest_grant
            elif plan["changed"]:
                plan["grant"] = _authorize_build_file(ledger, descriptor, plan["path"], issue, None, workspace)
            else:
                plan["grant"] = None
            plan_grant = plan.get("grant")
            if plan["changed"] and plan_grant is not None and plan_grant.one_shot and _grant_already_used(events, plan_grant.grant_id, plan["path"]):
                raise CrateProfileError(
                    "grant-replayed",
                    f"one-shot grant {plan_grant.grant_id} already authorized a changed profile update of {plan['path']}; issue a new grant",
                )

        diff_parts = []
        for plan in plans:
            if not plan["changed"]:
                continue
            diff_parts.append("".join(difflib.unified_diff(
                (plan["original_text"] or "").splitlines(keepends=True),
                plan["desired_text"].splitlines(keepends=True),
                fromfile=plan["path"], tofile=plan["path"],
            )))
        diff = "".join(diff_parts)
        outcome = "updated" if any(plan["changed"] for plan in plans) else "unchanged"
        before_hash = _sha256(source_bytes)

        for plan in plans:
            if plan["changed"]:
                atomic_write.write_atomically(plan["path_obj"], plan["desired_text"])
                written.append((plan["path_obj"], plan["original_text"], plan["desired_text"]))

        validation: dict[str, Any] = {}
        try:
            post_metadata = _metadata(workspace, manifest_path)
            if post_metadata["workspace_root"] != cargo_root:
                raise CrateProfileError("cargo-root-changed", "Cargo workspace root changed during validation")
            if profile == PROFILE_VERUS:
                verus_metadata = post_metadata["package"].get("metadata", {})
                if not isinstance(verus_metadata, dict) or verus_metadata.get("verus", {}).get("verify") is not True:
                    raise CrateProfileError("cargo-metadata-profile-missing", "cargo metadata did not expose package.metadata.verus.verify=true")
            validation["cargo_metadata"] = VALIDATION_CARGO_METADATA
            common = ["--manifest-path", str(manifest_path), "--package", target.package]
            _run_cargo(["cargo", "check", *common], cargo_root, lock_writes_allowed=lock_writes_allowed)
            validation["cargo_check"] = VALIDATION_CARGO_CHECK
            if profile == PROFILE_VERUS:
                print(
                    f"[ligature] Verus: verifying crate {target.crate_dir} ({target.package})",
                    file=sys.stderr,
                    flush=True,
                )
                _run_cargo(
                    ["cargo", "verus", "verify", *common],
                    cargo_root,
                    lock_writes_allowed=lock_writes_allowed,
                )
                validation["verus_verify"] = VALIDATION_VERUS_VERIFY
                print(
                    f"[ligature] Verus: building crate {target.crate_dir} ({target.package})",
                    file=sys.stderr,
                    flush=True,
                )
                _run_cargo(
                    ["cargo", "verus", "build", *common],
                    cargo_root,
                    lock_writes_allowed=lock_writes_allowed,
                )
                validation["verus_build"] = VALIDATION_VERUS_BUILD
            elif profile == PROFILE_CREUSOT:
                print(
                    f"[ligature] Creusot: checking crate {target.crate_dir} ({target.package})",
                    file=sys.stderr,
                    flush=True,
                )
                validation["verifier_identity"] = _verifier_identity(profile, entry, cargo_root)
                validation["creusot_version"] = VALIDATION_CREUSOT_VERSION
                verifier_version = validation["verifier_identity"]["reported_version"]
            else:
                print(
                    f"[ligature] Kani: checking crate {target.crate_dir} ({target.package})",
                    file=sys.stderr,
                    flush=True,
                )
                validation["verifier_identity"] = _verifier_identity(profile, entry, cargo_root)
                validation["kani_version"] = VALIDATION_KANI_VERSION
                verifier_version = validation["verifier_identity"]["reported_version"]
            _run_cargo(["cargo", "test", *common], cargo_root, lock_writes_allowed=lock_writes_allowed)
            validation["cargo_test"] = VALIDATION_CARGO_TEST
        except CrateProfileError as validation_error:
            _restore_written_build_files(written)
            _restore_lock(
                lock_path,
                lock_before,
                authorized=lock_writes_allowed,
                lock_rel=lock_rel,
                issue=issue,
            )
            try:
                _assert_crate_manifests_preserved(
                    workspace,
                    descriptor,
                    crate_manifests_before,
                    target.manifest_rel,
                    source_bytes,
                )
            except CrateProfileError as preservation_error:
                raise preservation_error from validation_error
            if _is_locked_refusal(validation_error):
                if lock_grant_replayed and lock_grant is not None:
                    raise CrateProfileError(
                        "grant-replayed",
                        f"one-shot grant {lock_grant.grant_id} already authorized a changed "
                        f"Cargo.lock, and the retained lock cannot satisfy the configured crate; "
                        "issue a new grant",
                    ) from validation_error
                raise _lock_refusal_error(
                    profile,
                    issue,
                    lock_rel,
                    validation_error,
                    protected=protected_lock is not None,
                    allowed=allowed_lock is not None,
                ) from validation_error
            raise

        lock_after_validation = _read_lock_bytes(lock_path)
        if lock_after_validation != lock_before and not lock_writes_allowed:
            # Unreachable while every resolving command runs with --locked, but
            # fail closed rather than repairing a protected file by writing it.
            raise CrateProfileError(
                "cargo-lock-unauthorized-change",
                f"{lock_rel} changed although Cargo was not authorized to write it; the changed "
                "lockfile is left in place rather than rewritten without authorization",
                [f"authorize-write --issue {issue} --path {lock_rel} --op write --issuer <name>"],
            )

        lock_after = _read_lock_bytes(lock_path)
        # Prove the lock that is actually retained with the locked/offline
        # query a later consumer runs.  When Cargo was not authorized to write
        # the lock, every earlier resolving command already ran with --locked,
        # so this command also cannot change the retained bytes.
        try:
            _run(["cargo", "check", "--locked", "--offline", *common], cargo_root)
            if _read_lock_bytes(lock_path) != lock_after:
                raise CrateProfileError(
                    "cargo-lock-changed",
                    "the retained Cargo.lock changed during the final --locked validation",
                )
        except CrateProfileError as retained_error:
            _restore_written_build_files(written)
            _restore_lock(
                lock_path,
                lock_before,
                authorized=lock_writes_allowed,
                lock_rel=lock_rel,
                issue=issue,
            )
            raise CrateProfileError(
                "cargo-lock-unvalidated",
                f"the retained {lock_rel} does not satisfy `cargo check --locked --offline`: {retained_error}",
                [f"make {lock_rel} consistent with the configured crate before rerunning configure-crate"],
            ) from retained_error
        validation["cargo_lock_validated"] = VALIDATION_CARGO_LOCK
        _assert_crate_manifests_preserved(
            workspace,
            descriptor,
            crate_manifests_before,
            target.manifest_rel,
            rendered_text.encode("utf-8"),
        )
        if manifest_path.read_bytes() != rendered_text.encode("utf-8"):
            raise CrateProfileError("cargo-manifest-changed", "Cargo.toml changed during validation; no audit event was written")
        for plan in plans:
            if plan["role"] == "manifest":
                continue
            current = plan["path_obj"].read_bytes() if plan["path_obj"].is_file() and not plan["path_obj"].is_symlink() else None
            if current != plan["desired_text"].encode("utf-8"):
                raise CrateProfileError("build-file-changed", f"{plan['path']} changed during validation; no audit event was written")
        validation["crate_manifests_preserved"] = "passed"
        validation["cargo_lock_preserved"] = "passed"
        lock_result = "updated" if lock_after != lock_before else "preserved"
        cargo_lock_hashes = {
            "before_hash": _sha256(lock_before) if lock_before is not None else None,
            "after_hash": _sha256(lock_after) if lock_after is not None else None,
            "result": lock_result,
        }
        if profile == PROFILE_VERUS and lock_result == "updated" and lock_grant is not None:
            cargo_lock_hashes["grant_id"] = lock_grant.grant_id
        crate_manifest_hashes = [
            {
                "path": rel,
                "before_hash": _sha256(raw),
                "after_hash": _sha256(rendered_text.encode("utf-8") if rel == target.manifest_rel else raw),
                "result": "updated" if rel == target.manifest_rel and rendered_text.encode("utf-8") != raw else "unchanged",
            }
            for rel, raw in sorted(crate_manifests_before.items())
        ]

        build_files: list[dict[str, Any]] = []
        for plan in plans:
            after_bytes = plan["desired_text"].encode("utf-8") if plan["changed"] else plan["original_bytes"]
            item = {
                "path": plan["path"],
                "role": plan["role"],
                "before_hash": _sha256(plan["original_bytes"]) if plan["original_bytes"] is not None else None,
                "after_hash": _sha256(after_bytes) if after_bytes is not None else None,
                "result": "updated" if plan["changed"] else "unchanged",
            }
            plan_grant = plan.get("grant")
            if plan["changed"] and plan_grant is not None:
                item["grant_id"] = plan_grant.grant_id
            build_files.append(item)
        lock_item: dict[str, Any] = {
            "path": lock_rel,
            "role": "cargo-lock",
            "before_hash": _sha256(lock_before) if lock_before is not None else None,
            "after_hash": _sha256(lock_after) if lock_after is not None else None,
            "result": lock_result,
        }
        if lock_result == "updated" and lock_grant is not None:
            lock_item["grant_id"] = lock_grant.grant_id
        build_files.append(lock_item)

        all_transitions = [plan["transition"] for plan in plans]
        transition = _overall_transition(all_transitions, profile)
        combined_fields: list[dict[str, Any]] = []
        for plan in plans:
            combined_fields.extend(plan["fields"])

        record: dict[str, Any] = {
            "event": LEGACY_VERUS_AUDIT_EVENT if profile == PROFILE_VERUS else AUDIT_EVENT,
            "schema_version": AUDIT_SCHEMA_VERSION,
            "profile": profile,
            "profile_version": PROFILE_VERSION,
            "transition": transition,
            "issue": issue,
            "grant_id": manifest_grant.grant_id,
            "issuer": manifest_grant.issuer,
            "issuer_kind": manifest_grant.issuer_kind,
            "crate": target.package,
            "crate_dir": crate_dir,
            "path": target.manifest_rel,
            "rust_toolchain": toolchain,
            "before_hash": before_hash,
            "after_hash": _sha256(rendered_text.encode("utf-8")),
            "crate_manifest_hashes": crate_manifest_hashes,
            "cargo_lock_hashes": cargo_lock_hashes,
            "changed_fields": combined_fields,
            "result": outcome,
            "validation": validation,
            "recorded_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        }
        if profile == PROFILE_VERUS:
            record["verus_version"] = verifier_version
            record["vstd_version"] = dependency_version
            record["lock_path"] = lock_rel
        else:
            record["verifier_version"] = verifier_version
            record["matrix_entry"] = entry["id"]
            record["selection"] = {
                "project_root": selection.get("project_root"),
                "matrix_entry": selection.get("matrix_entry"),
                "lock_id": selection.get("lock_id"),
            }
            if dependency_version is not None:
                record["creusot_std_version"] = dependency_version
            if patch_path is not None:
                record["creusot_std_patch_path"] = patch_path
            record["build_files"] = build_files
        _validate_audit_row(record)
        encoded = (json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
        try:
            written_bytes = os.write(ledger_fd, encoded)
            if written_bytes != len(encoded):
                os.ftruncate(ledger_fd, original_ledger_size)
                raise OSError(f"short audit write ({written_bytes} of {len(encoded)} bytes)")
            os.fsync(ledger_fd)
        except OSError as exc:
            try:
                os.ftruncate(ledger_fd, original_ledger_size)
                os.fsync(ledger_fd)
            except OSError:
                pass
            _restore_written_build_files(written)
            _restore_lock(
                lock_path,
                lock_before,
                authorized=lock_writes_allowed,
                lock_rel=lock_rel,
                issue=issue,
            )
            raise CrateProfileError("audit-write-failed", f"could not record {profile} authorization and validation in {ledger_path}: {exc}") from exc
        return record, diff
    except CrateProfileError:
        _restore_written_build_files(written)
        if lock_path is not None:
            _restore_lock(
                lock_path,
                lock_before,
                authorized=lock_writes_allowed,
                lock_rel=lock_rel,
                issue=issue,
            )
        raise
    except OSError as exc:
        _restore_written_build_files(written)
        if lock_path is not None:
            _restore_lock(
                lock_path,
                lock_before,
                authorized=lock_writes_allowed,
                lock_rel=lock_rel,
                issue=issue,
            )
        raise CrateProfileError("filesystem-error", f"{profile} configuration could not safely access a required path: {exc}") from exc
    finally:
        try:
            fcntl.flock(ledger_fd, fcntl.LOCK_UN)
        finally:
            os.close(ledger_fd)


def error_document(error: CrateProfileError) -> dict[str, Any]:
    return {
        "event": AUDIT_EVENT,
        "schema_version": AUDIT_SCHEMA_VERSION,
        "state": "refused",
        "command_result": 2,
        "error": {"code": error.code, "message": str(error), "required_inputs": error.required_inputs},
    }


def render_text(record: dict[str, Any], diff: str) -> str:
    lines = [
        f"crate: {record['crate']} ({record['crate_dir']})",
        f"profile: {record['profile']} v{record['profile_version']} ({record['transition']})",
        f"result: {record['result']}",
        "changed fields: " + (", ".join(field["path"] for field in record["changed_fields"]) or "none"),
    ]
    if record["profile"] == PROFILE_VERUS:
        lines.append(f"vstd: ={record['vstd_version']} (Verus {record['verus_version']}, Rust {record['rust_toolchain']})")
    else:
        version = (
            f"= {record['creusot_std_version']}"
            if "creusot_std_version" in record
            else record.get("verifier_version", record["profile"])
        )
        lines.append(f"verifier: {record['profile']} {version} (matrix {record['matrix_entry']}, Rust {record['rust_toolchain']})")
        if record.get("creusot_std_patch_path"):
            lines.append(f"creusot-std patch: {record['creusot_std_patch_path']}")
        lines.append("build files: " + ", ".join(
            f"{item['path']} ({item['result']})" for item in record.get("build_files", [])
        ))
    lines.extend([
        f"grant: {record['grant_id']} (issue {record['issue']}, issuer {record['issuer']})",
        "validation: " + "; ".join(record["validation"].values()),
    ])
    diff_label = "Cargo.toml diff" if record["profile"] == PROFILE_VERUS else "build file diff"
    if diff:
        lines.extend((f"{diff_label}:", diff.rstrip("\n")))
    else:
        lines.append(f"{diff_label}: no changes")
    lines.append("Git retains the durable diff, history, review, and rollback.")
    return "\n".join(lines)
