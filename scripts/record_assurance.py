#!/usr/bin/env python3
"""Assurance recording (chainlink #87): assemble a work package's
assurance report from verifier proof evidence.

The gap this closes
-------------------
`gate-g14` evaluates every obligation against an ACHIEVED record it finds
at the owning manifest's own `report.emit` path (plan.md §8.5, chainlink
#25's docs/assurance-report-schema.json), and nothing in the product could
ever write one. The date-creusot pilot's Creusot proofs were complete
(`cargo creusot` over rust/date-creusot-core/verif/) and gate-g14 still
reported all five obligations as "recorded no achieved assurance", with no
`assure`/`record-proof` verb able to change it -- the report path held an
empty feature-ledger projection instead, and `gate_g9.bridge_records_for()`
(the honest-direction helper plan.md §8.3 asks for) existed only for the
BRIDGE half of the same report. This is the obligation half.

Both schemas are explicit about why nobody may simply type the answer:
docs/achieved-assurance-schema.json records what was achieved "never
hand-authored or human-reviewed ... a human freely authoring what was
'achieved' would be indistinguishable from fabricating a verification
result", and docs/assurance-report-schema.json is "machine-emitted, never
hand-authored". So every field of the record this module writes is
DERIVED, and the caller only declares the one thing no artifact in this
pipeline can know: WHICH certificate discharges WHICH obligation.

What is derived, from where
---------------------------
  * `claim`, `evidence`, `support` -- read from verifier output. Creusot
    uses why3find proof certificates -- either the legacy `proof.json`
    layout or Creusot 0.16's native `why3find.proofs/*.json` files. Verus
    uses its official `--output-json`
    result, with each guarantee bound to a named function by a
    `#![verifier::proof_note("ligature:<obligation>")]` inside its
    `ensures` clause. Verus must report
    whole-crate success, and the named function's JSON must contain that
    exact note in `obligation_proof_notes` but not `failed_proof_notes`.
    The JSON exposes no `ensures` item list or index, so the note is the
    only binding it can check; the pinned Verus does not assume an
    annotated item at call sites, and this reader warns when the annotated
    postcondition is not textually identical to an unannotated original
    (chainlink #242). The record also carries an optional
    `verus_binary_sha256` when the selected executable resolves, because
    the JSON identifies the build by version/commit but not by binary hash.
    Aggregate verified/error counts alone never establish a guarantee.
    Kani 0.68 adds `--export-json`, but Ligature's supported intake still runs
    the manifest's exact Rust harness itself and requires a complete successful
    `--output-into-files` regular-output per-harness result and run summary. Every
    explicit assertion in the harness must be reachable and successful;
    unrelated unreachable safety checks are retained in the record summary. A
    manifest's bare function name is resolved against Kani's pinned,
    feature-selected compiler metadata and must identify one unique fully
    qualified harness.
    G14 repeats that resolution and run against current inputs.
  * `evidence.kind` / `evidence.verifier` / `evidence.harness` -- the
    manifest's own `definition_of_done.provided_guarantees[].harness`,
    through `bridge_harness.EVIDENCE_KIND_BY_VERIFIER`'s single mapping.
    `creusot` and `verus` have readers for their own formats; `kani_...`
    names one exact Kani harness and is accepted only after Ligature reruns
    it. An evidence kind is derived from evidence actually checked, never
    asserted from a harness name this command cannot follow.
  * `config` -- the manifest's provenance block (toolchain, target,
    features), which is where a work package already declares how it was
    built.
  * `trust.assumptions` -- always empty. No reader exists here for an
    assumption a proof relied on, and an empty list is the only answer
    that cannot claim one; satisfies() fails any assumption outside the
    required profile's allow-list.
  * `evidence.scope` -- the proof targets and verifier-specific hashes
    (what was actually checked). Deliberately NOT a copy of the
    requirement's `minimum_scope`: copying the required domain into the
    achievement would assert coverage the certificate never states. A
    complete `creusot` why3find certificate is a full proof of its source
    contract, so its verified input domain is recorded as
    `satisfies.UNIVERSAL_SCOPE_VALUE` -- a domain strictly stronger than any
    narrower `minimum_scope.input_domain` (chainlink #163), derived from the
    certificate, never read from the requirement. Kani records the bounded
    model as belonging to its exact named, hashed harness; if that scope is
    narrower than the manifest requires, the truthful record is kept and G14
    reports the unsatisfied scope.

The declaration a human does make is checked, not trusted. In a provided
guarantee, `harness` identifies the verifier: `creusot` or `verus`; Kani's
field names the exact `kani_...` function. Verus's exact function key is a
separate intake mapping. Creusot uses `--proof Obligation=path`; Verus uses
`--verus-function Obligation=function` with one shared `--verus-json` result
file; Kani uses
`--kani-harness Obligation=harness` and `--kani-crate package-dir`:

  * the obligation must be one this manifest actually provides (a record
    for anything else satisfies nothing and belongs to no report);
  * the certificate must be anchored to the obligation's own concept
    (`Weekday.C1` -> a `weekday/` path segment, or a component of a native
    `why3find.proofs/<dotted-path>.json` certificate name, the same
    snake_case the `<Concept>.C<n>` id grammar encodes), so the mapping
    cannot point at an unrelated concept's proofs;
  * the certificate must not be older than the Coma program it
    certifies (`<dir>.coma` for the legacy layout, or the dotted
    certificate path mapped back to `verif/**/<item>.coma` for a native
    certificate), because a certificate written before the program it
    claims to discharge says nothing about the file on disk.
  * Verus function names must exactly match a key in `func-details`, and
    the corresponding proof-note marker must be present as proved; G14
    hashes and re-reads the same JSON result. Rust sources in the manifest's
    allowed write set must be no newer than that result; their source
    snapshot is recorded and rechecked by G14.
  * The Kani harness must exactly equal the manifest's bare `kani_...`
    function name and have one explicit function definition in the
    manifest's allowed Rust write set. Ligature accepts only cargo-kani
    0.68.0, resolves the name to one unique fully qualified identity from
    Kani's compile-only metadata generated with the manifest features, and
    reruns that identity with `--exact`. It reads the fresh text result at
    `result_output_dir/<qualified-harness>` and checks Kani's stdout summary. Kani's
    documented host target must match
    manifest provenance; Cargo metadata must pass `--locked`. The record
    pins the source and harness hashes, and G14 repeats the exact run.
    Kani bounded scope is not promoted to an unbounded claim. Ligature does
    not infer Rust harness semantics: the `input_domain` names the exact
    bounded model defined by the hashed harness, so any broader manifest
    `minimum_scope` remains unsatisfied.

A package with no provided guarantees and at least one required bridge may
use `--bridges-only`. That mode requires a regular project descriptor and a
clean G9 validation, then copies only the package's required passing bridge
records. It writes no obligation records and leaves G14's checks in force.

External evidence (chainlink #171)
----------------------------------
A project may declare tools outside the first-class verifier enum in its
descriptor's `external_evidence` list (for example dudect constant-time
testing). For an obligation whose manifest `harness` is such an
`external-<name>` kind, `--external-result Obligation=path` reads the
versioned result document described by
`docs/external-evidence-result-schema.json` and derives an achieved record
from it: the declared kind, the tool identity, the non-functional claim, the
statistical/observational closure ceiling, and hashes for the result, tool
and exact Rust source snapshot. The same reader re-opens and re-binds the
result in G14, so a changed result byte, a changed source file, or a changed
declared tool version/hash blocks the record. External evidence is never
promoted to a deductive or bounded claim: its claim vocabulary is disjoint
from `postcondition-holds`, and a closure containing it may only declare
`closure_kind: partial`.

Report placement and the feature-ledger collision
-------------------------------------------------
The report is written to the manifest's own `report.emit` path -- the
only path gate-g14 reads. An existing assurance report for the same work
package is updated in place for verifier-input invocations (its `bridge_records`,
and obligation entries this run does not record, survive). `--bridges-only`
rebuilds the eligible no-guarantee package report from its required G9
records. An existing feature ledger -- what
some workspaces point `report.emit` at, including the pilot, which is why
gate-g14 reported a non-schema-valid report at
`ci/results/feature_ledger.json` -- is replaced with a warning naming the
collision; anything else at that path is refused rather than destroyed.

Exit codes follow docs/exit-code-contract.md: 0 recorded, 1 the evidence
does not establish the obligation (stuck goals, unsuccessful Verus run,
missing proof note, a stale certificate, a record satisfies() would not
accept -- the check ran and found a real problem), 2 invalid input (a
malformed mapping, a missing or misplaced manifest, or input that is not
recognized verifier output). A Verus guarantee that requires
`minimum_scope.input_domain` needs the caller's explicit, reviewed
`--verus-input-domain OBLIGATION=DOMAIN` declaration: the pinned Verus
JSON exposes no `requires` clause, so the domain is stated, recorded
verbatim, and then compared exactly with the requirement. A missing or
mismatching declaration is refused with a structured `next_action` naming
the human and the exact flag (chainlink #246). Since chainlink #248 that
declaration also carries its provenance: `--verus-input-domain-declared-by`
names the human who stated it, and `evidence.scope` records
`input_domain_declared_by`, `input_domain_sha256` (the SHA-256 of the
recorded text) and `input_domain_provenance: "declared"`. The domain is a
human claim, never a machine-derived fact, and G14 labels it that way. A
declaration for an obligation whose manifest has no
`minimum_scope.input_domain` requirement is refused rather than recorded,
because there is nothing for the claim to answer.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import next_action  # noqa: E402
from atomic_write import write_atomically  # noqa: E402
from bridge_harness import (
    EVIDENCE_KIND_BY_VERIFIER,  # noqa: E402
    verifier_for_manifest_harness,  # noqa: E402
)
from external_evidence import (
    EXTERNAL_RESULT_FORMAT,  # noqa: E402
    is_external_evidence_kind,  # noqa: E402
    load_result_validator,  # noqa: E402
)
from gate_g14 import (
    load_assurance_report_validator,  # noqa: E402
    looks_like_work_package_manifest,  # noqa: E402
    work_package_manifest_dir_for,  # noqa: E402
)
from generate_feature_ledger import (
    load_validator as load_feature_ledger_validator,  # noqa: E402
)
from project_descriptor import (
    ProjectDescriptorError,  # noqa: E402
    load_project_descriptor,  # noqa: E402
)
from satisfies import (
    UNIVERSAL_SCOPE_VALUE,  # noqa: E402
    load_achieved_validator,  # noqa: E402
    satisfies,  # noqa: E402
)
from validate_work_package import (
    _pattern_covers_path,  # noqa: E402
    format_manifest_schema_error,  # noqa: E402
)
from validate_work_package import (
    load_validator as load_work_package_validator,  # noqa: E402
)
import verifier_matrix  # noqa: E402
import verifier_pins  # noqa: E402
from verus_binary import verus_binary_sha256  # noqa: E402

PROOF_FILE_NAME = "proof.json"
WHY3FIND_PROOFS_DIR_NAME = "why3find.proofs"
COMA_SUFFIX = ".coma"

# A verifier is supported only when this module has a reader for its actual
# result. Creusot uses why3find proof certificates (legacy proof.json paths or
# native Creusot 0.16 why3find.proofs/*.json); Verus uses official --output-json;
# Kani 0.68 adds --export-json, but Ligature still reruns the exact harness and
# consumes the complete regular-output verdict.
SUPPORTED_HARNESSES = ("creusot", "verus", "kani")
VERUS_TARGET_PREFIX = "verus-json:"
KANI_TARGET_PREFIX = "kani-run:"
EXTERNAL_RESULT_PREFIX = "external-result:"
VERUS_NOTE_PREFIX = "ligature:"
KANI_VERSION = "cargo-kani 0.68.0"
KANI_TIMEOUT_SECONDS = 900

# Kani regular output puts explicit assertions and compiler-inserted safety
# checks in the same `<qualified-harness>.assertion.<n>` namespace. The form
# was captured for 0.67 under
# docs/verifier-compatibility-evidence/kani-0.67-assertion-forms and rechecked
# against the 0.68 regular output retained in kani-0.68-probe. An
# explicit `kani::assert(cond, "msg")` description is the message verbatim;
# `assert!`/`assert_eq!`/`debug_assert!` report either "assertion failed:
# <expr>" or the quoted custom message. Compiler safety checks report the
# Rust/CBMC diagnostics below instead, so they are not harness assertions.
KANI_SAFETY_CHECK_DESCRIPTION_PREFIXES = (
    "attempt to add with overflow",
    "attempt to subtract with overflow",
    "attempt to multiply with overflow",
    "attempt to negate with overflow",
    "attempt to divide with overflow",
    "attempt to divide by zero",
    "attempt to calculate the remainder with overflow",
    "attempt to calculate the remainder with a divisor of zero",
    "attempt to shift left with overflow",
    "attempt to shift right with overflow",
    "index out of bounds: ",
    "range start index ",
    "range end index ",
    "slice index starts at ",
    "called `Option::unwrap()`",
    "called `Result::unwrap()`",
    "called `Result::unwrap_err()`",
    "explicit panic",
    "internal error: entered unreachable code",
    "not implemented",
)

CLAIM_KIND = "postcondition-holds"

OBLIGATION_RE = re.compile(r"^[A-Z][A-Za-z0-9]*\.C[0-9]+$")

EXIT_OK = 0
EXIT_NOT_ESTABLISHED = 1
EXIT_INVALID_INPUT = 2

LEDGER_COLLISION_NOTE = (
    "`report feature-ledger` writes the same path and would replace this report in turn -- "
    "point the manifest's report.emit at a free ci/results/*.json path (e.g. "
    "ci/results/<work-package>.json) to separate the two artifacts"
)


class RecordAssuranceError(Exception):
    """Base for every refusal; `exit_code` is what the CLI returns."""

    exit_code = EXIT_INVALID_INPUT

    def __init__(self, message: str, *, next_action: dict | None = None):
        super().__init__(message)
        self.next_action = next_action


class InvalidRecordInput(RecordAssuranceError):
    """The requested operation could not be attempted (exit 2)."""

    exit_code = EXIT_INVALID_INPUT


class EvidenceNotEstablished(RecordAssuranceError):
    """The evidence was readable and does not establish the obligation (exit 1)."""

    exit_code = EXIT_NOT_ESTABLISHED


@dataclass(frozen=True)
class Certificate:
    """One verifier proof certificate, reduced to what it establishes."""

    path: Path
    relative: str
    proved: int
    goal_count: int
    evidence_format: str = "why3find"
    content_hash: str | None = None
    verifier_version: str | None = None
    source_hash: str | None = None
    harness_hash: str | None = None
    kani_result_summary: str | None = None
    verus_binary_sha256: str | None = None


@dataclass(frozen=True)
class ExternalResult:
    """One project-declared external evidence result, reduced to its binding.

    ``proved``/``goal_count`` are 1/1 so the existing RecordedObligation
    summary can print an external observation the same way it prints a
    certificate; they do not pretend a statistical observation is a proof.
    """

    path: Path
    relative: str
    content_hash: str
    evidence_kind: str
    claim_kind: str
    tool: str
    tool_version: str
    tool_sha256: str
    source_hash: str
    closure_ceiling: str
    scope: dict[str, str] = field(default_factory=dict)
    proved: int = 1
    goal_count: int = 1

    @property
    def evidence_format(self) -> str:
        return "external-result"


@dataclass(frozen=True)
class KaniCheckResult:
    number: int
    name: str
    status: str
    description: str
    location: str | None = None


@dataclass(frozen=True)
class KaniResultSummary:
    checks: tuple[KaniCheckResult, ...]
    successful_claim_assertions: tuple[str, ...]

    @property
    def successful_checks(self) -> int:
        return sum(check.status == "SUCCESS" for check in self.checks)

    @property
    def unreachable_checks(self) -> tuple[KaniCheckResult, ...]:
        return tuple(check for check in self.checks if check.status == "UNREACHABLE")

    def as_scope_value(self) -> str:
        """Stable, reviewable summary stored in the schema's string scope fields."""
        return json.dumps(
            {
                "total_checks": len(self.checks),
                "successful_checks": self.successful_checks,
                "successful_claim_assertions": sorted(self.successful_claim_assertions),
                "unreachable_checks": [
                    {
                        "check": check.name,
                        "description": check.description,
                    }
                    for check in sorted(
                        self.unreachable_checks,
                        key=lambda value: (value.name, value.description),
                    )
                ],
            },
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )


@dataclass(frozen=True)
class RecordedObligation:
    obligation_id: str
    certificates: list[Certificate | ExternalResult]
    evidence_kind: str

    @property
    def goals(self) -> int:
        return sum(certificate.proved for certificate in self.certificates)

    @property
    def targets(self) -> list[str]:
        return [certificate.relative for certificate in self.certificates]


@dataclass(frozen=True)
class RecordOutcome:
    work_package: str
    report_path: Path
    report_relative: str
    recorded: list[RecordedObligation] = field(default_factory=list)
    preserved_obligation_records: int = 0
    bridge_records: int = 0
    replaced: str = "absent"  # "absent" | "assurance-report" | "feature-ledger"
    scope_warnings: dict[str, list[str]] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


def _relative(path: Path, workspace: Path) -> str:
    resolved = path.resolve()
    try:
        return resolved.relative_to(workspace.resolve()).as_posix()
    except ValueError:
        return str(resolved)


def _contains(root: Path, path: Path) -> bool:
    """root itself, or something under it -- after resolution, so a `../`
    traversal or an absolute escape cannot pass (the containment discipline
    validate_work_package.check_gate_integrity applies to runner paths)."""
    root = root.resolve()
    path = path.resolve()
    return path == root or root in path.parents


def concept_of(obligation_id: str) -> str:
    """`Weekday.C1` -> `Weekday`: the concept half of the id grammar
    docs/achieved-assurance-schema.json's `obligation_id` pattern encodes."""
    return obligation_id.split(".", 1)[0]


def concept_segment(obligation_id: str) -> str:
    """`YearMonthDayLast.C1` -> `year_month_day_last`: the snake_case a
    Rust module directory of that concept is named after -- creusot lays
    `verif/<pkg>/<module>/...` out from the module the proofs belong to,
    which is the only machine link between an obligation id and a place
    on disk this workspace can offer."""
    concept = concept_of(obligation_id)
    with_underscores = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", concept)
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", with_underscores).lower()


def resolve_manifest(workspace: Path, target: str) -> tuple[str, dict, Path]:
    """(work_package, manifest, path) for an id or a path.

    A path must BE the file gate-g14 reads -- `ci/manifest/<id>.json` --
    because recording assurance into a report no gate will load is worse
    than refusing: the caller would believe the obligation was discharged.
    A relative path is WORKSPACE-relative, the same rule `--proof` paths
    follow, so `--workspace elsewhere` behaves the same from any working
    directory. The id form resolves to exactly the same file, validated
    with the same validator and the same filename/id agreement rule
    `load_manifests` applies, so what this command records is what that
    gate reads."""
    if not workspace.is_dir():
        raise InvalidRecordInput(
            f"workspace does not exist or is not a directory: {workspace}"
        )
    workspace = workspace.resolve()
    manifest_dir = work_package_manifest_dir_for(workspace)

    as_path = Path(target)
    if as_path.suffix == ".json" or "/" in target:
        # A path is WORKSPACE-relative, the same rule --proof paths follow,
        # so `--workspace elsewhere record-assurance ci/manifest/WP-X.json`
        # means the same thing from any working directory.
        candidate = (workspace / as_path) if not as_path.is_absolute() else as_path
        candidate = candidate.resolve()
    else:
        candidate = manifest_dir / f"{target}.json"

    if not _contains(manifest_dir, candidate):
        raise InvalidRecordInput(
            f"manifest not at the path gate-g14 reads: expected "
            f"{_relative(manifest_dir / candidate.name, workspace)}, got "
            f"{_relative(candidate, workspace)} -- a report recorded against a manifest "
            "outside ci/manifest/ is a report no gate will ever load"
        )
    if not candidate.is_file():
        hint = f" (no work package named {target!r} under ci/manifest/)" if "/" not in target else ""
        relative = _relative(candidate, workspace)
        raise InvalidRecordInput(
            f"work-package manifest not found: {relative}{hint}",
            next_action=next_action.work_package_manifest_next_action(
                work_package=candidate.stem or None,
                manifest_path=relative,
            ),
        )
    try:
        data = json.loads(candidate.read_text())
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise InvalidRecordInput(
            f"manifest {_relative(candidate, workspace)} is not readable JSON: {e}"
        ) from e
    if not looks_like_work_package_manifest(data):
        raise InvalidRecordInput(
            f"{_relative(candidate, workspace)} is not a work-package manifest "
            "(no `work_package` / `definition_of_done` key)"
        )
    errors = list(load_work_package_validator().iter_errors(data))
    if errors:
        raise InvalidRecordInput(
            f"manifest {_relative(candidate, workspace)} is not schema-valid: "
            f"{format_manifest_schema_error(data, errors[0])} -- run "
            "`validate work-package` on it first"
        )
    work_package = data["work_package"]
    if work_package != candidate.stem:
        raise InvalidRecordInput(
            f"manifest declares work_package {work_package!r} but its filename says "
            f"{candidate.stem!r} -- the id a closure profile names must identify one file"
        )
    return work_package, data, candidate


def parse_proof_specs(specs: list[str]) -> dict[str, list[str]]:
    """`--proof <obligation>=<path>` (repeatable) -> obligation -> paths,
    in the order given, duplicates collapsed. Every failure here is a
    malformed argument, never an evidence problem."""
    if not specs:
        raise InvalidRecordInput(
            "no --proof given -- nothing to record. Pass "
            "`--proof <obligation>=<path-to-proof-certificate>` once per obligation "
            "(a path may be a directory holding proof.json, the certificate itself, or a "
            "native why3find.proofs/*.json certificate)"
        )
    mapping: dict[str, list[str]] = {}
    for spec in specs:
        obligation, sep, path = spec.partition("=")
        obligation, path = obligation.strip(), path.strip()
        if not sep or not obligation or not path:
            raise InvalidRecordInput(
                f"--proof {spec!r} is not of the form <obligation>=<path> (e.g. "
                "--proof Weekday.C1=rust/date-creusot-core/verif/.../weekday_from_days)"
            )
        if not OBLIGATION_RE.match(obligation):
            raise InvalidRecordInput(
                f"--proof obligation {obligation!r} does not match the `<Concept>.C<n>` "
                "obligation id grammar"
            )
        paths = mapping.setdefault(obligation, [])
        if path not in paths:
            paths.append(path)
    return mapping


def parse_verus_function_specs(specs: list[str]) -> dict[str, list[str]]:
    """Parse repeatable ``--verus-function OBLIGATION=FUNCTION`` values.

    The function is the exact key in Verus's official ``func-details`` JSON
    object. Multiple functions may be attached to one obligation; every one
    must report that obligation's dedicated proof note as established.
    """
    mapping: dict[str, list[str]] = {}
    for spec in specs:
        obligation, sep, function = spec.partition("=")
        obligation, function = obligation.strip(), function.strip()
        if not sep or not obligation or not function:
            raise InvalidRecordInput(
                f"--verus-function {spec!r} is not of the form "
                "<obligation>=<function-name> (e.g. "
                "--verus-function Scheduler.C001=scheduler::check_invariant)"
            )
        if not OBLIGATION_RE.match(obligation):
            raise InvalidRecordInput(
                f"--verus-function obligation {obligation!r} does not match the "
                "`<Concept>.C<n>` obligation id grammar"
            )
        if "," in function or "#" in function:
            raise InvalidRecordInput(
                f"--verus-function name {function!r} contains a reserved delimiter"
            )
        functions = mapping.setdefault(obligation, [])
        if function not in functions:
            functions.append(function)
    return mapping


def parse_verus_input_domain_specs(specs: list[str]) -> dict[str, str]:
    """Parse repeatable ``--verus-input-domain OBLIGATION=DOMAIN`` values.

    The pinned Verus ``--output-json`` result carries no ``requires`` clause
    (chainlink #242), so the input domain is the one thing a human states
    explicitly rather than something this reader can derive. Like
    ``--kani-harness``, one obligation maps to exactly one declaration; a
    second, different domain for the same obligation is refused rather than
    silently overwriting the first. The declared text is recorded verbatim
    and compared with the manifest requirement by exact string equality.
    """
    mapping: dict[str, str] = {}
    for spec in specs:
        obligation, sep, domain = spec.partition("=")
        # Only the obligation id is trimmed; the domain is recorded exactly as
        # stated (whitespace is emptiness-checked, never silently altered).
        obligation = obligation.strip()
        if not sep or not obligation or not domain.strip():
            raise InvalidRecordInput(
                f"--verus-input-domain {spec!r} is not of the form "
                "<obligation>=<input-domain> (e.g. "
                "--verus-input-domain Scheduler.C001='offset > 0 && offset <= output_pos')"
            )
        if not OBLIGATION_RE.match(obligation):
            raise InvalidRecordInput(
                f"--verus-input-domain obligation {obligation!r} does not match the "
                "`<Concept>.C<n>` obligation id grammar"
            )
        if domain.strip() == UNIVERSAL_SCOPE_VALUE:
            # Reserved for verifier-derived complete deductive proofs. A
            # human-typed value must never claim a domain stronger than any
            # requirement without stating one.
            raise InvalidRecordInput(
                f"--verus-input-domain for {obligation} may not be the reserved "
                f"universal value {UNIVERSAL_SCOPE_VALUE!r}; state the domain the "
                "verified function actually assumes"
            )
        if obligation in mapping and mapping[obligation] != domain:
            raise InvalidRecordInput(
                f"--verus-input-domain maps {obligation} to more than one domain"
            )
        mapping[obligation] = domain
    return mapping


def parse_kani_harness_specs(specs: list[str]) -> dict[str, str]:
    """Parse repeatable ``--kani-harness OBLIGATION=HARNESS`` mappings.

    Kani's harness name is checked against the manifest's exact ``harness``
    value before Ligature invokes Kani. The narrow ``kani_`` identifier
    grammar matches the supported Rust proof-harness convention and keeps
    the command line from becoming an unchecked Cargo argument channel.
    """
    mapping: dict[str, str] = {}
    for spec in specs:
        obligation, sep, harness = spec.partition("=")
        obligation, harness = obligation.strip(), harness.strip()
        if not sep or not obligation or not harness:
            raise InvalidRecordInput(
                f"--kani-harness {spec!r} is not of the form "
                "<obligation>=<harness-name> (e.g. "
                "--kani-harness ChaCha20.C002=kani_chacha20_output_length)"
            )
        if not OBLIGATION_RE.match(obligation):
            raise InvalidRecordInput(
                f"--kani-harness obligation {obligation!r} does not match the "
                "`<Concept>.C<n>` obligation id grammar"
            )
        if not re.fullmatch(r"kani_[A-Za-z0-9_]+", harness):
            raise InvalidRecordInput(
                f"Kani harness name {harness!r} is unsupported; Kani 0.68 intake "
                "accepts exact bare Rust function names beginning `kani_`"
            )
        if obligation in mapping and mapping[obligation] != harness:
            raise InvalidRecordInput(
                f"--kani-harness maps {obligation} to more than one harness"
            )
        mapping[obligation] = harness
    return mapping


def parse_external_result_specs(specs: list[str]) -> dict[str, str]:
    """Parse repeatable ``--external-result OBLIGATION=PATH`` mappings.

    The result itself names its declared evidence kind.  One result speaks
    for exactly one obligation, so two mappings for the same obligation with
    different paths are refused rather than silently choosing the last.
    """
    mapping: dict[str, str] = {}
    for spec in specs:
        obligation, sep, path = spec.partition("=")
        obligation, path = obligation.strip(), path.strip()
        if not sep or not obligation or not path:
            raise InvalidRecordInput(
                f"--external-result {spec!r} is not of the form "
                "<obligation>=<path> (e.g. "
                "--external-result ChaCha20.C003=ci/results/dudect/chacha20.json)"
            )
        if not OBLIGATION_RE.match(obligation):
            raise InvalidRecordInput(
                f"--external-result obligation {obligation!r} does not match the "
                "`<Concept>.C<n>` obligation id grammar"
            )
        if obligation in mapping and mapping[obligation] != path:
            raise InvalidRecordInput(
                f"--external-result maps {obligation} to more than one result path"
            )
        mapping[obligation] = path
    return mapping


def external_result_path_for(workspace: Path, spec: str) -> Path:
    """Resolve one external result under the workspace, refusing an escape."""
    candidate = Path(spec)
    if not candidate.is_absolute():
        candidate = workspace / candidate
    candidate = candidate.resolve()
    if not _contains(workspace, candidate):
        raise InvalidRecordInput(
            f"external evidence result {spec!r} resolves outside the workspace -- a result "
            "G14 cannot re-read from this workspace is not evidence for it"
        )
    if not candidate.is_file():
        raise InvalidRecordInput(f"external evidence result not found: {spec}")
    return candidate


def parse_external_target(target: str) -> str:
    return target[len(EXTERNAL_RESULT_PREFIX):]


KANI_HARNESS_ID_RE = re.compile(
    r"(?:r#)?[A-Za-z_][A-Za-z0-9_]*(?:::(?:r#)?[A-Za-z_][A-Za-z0-9_]*)*"
)


def cargo_target_crate_names(metadata_text: str, crate_root: Path) -> set[str]:
    """Get this manifest's Rust target crate names from locked Cargo metadata."""
    try:
        metadata = json.loads(metadata_text)
    except json.JSONDecodeError as exc:
        raise InvalidRecordInput(f"Cargo metadata is malformed JSON: {exc}") from exc
    if not isinstance(metadata, dict) or not isinstance(metadata.get("packages"), list):
        raise InvalidRecordInput("Cargo metadata has no package list for Kani harness resolution")
    expected_manifest = (crate_root / "Cargo.toml").resolve()
    packages = [
        package for package in metadata["packages"]
        if isinstance(package, dict)
        and isinstance(package.get("manifest_path"), str)
        and Path(package["manifest_path"]).resolve() == expected_manifest
    ]
    if len(packages) != 1 or not isinstance(packages[0].get("targets"), list):
        raise InvalidRecordInput(
            f"locked Cargo metadata does not identify exactly one package at {expected_manifest}"
        )
    names: set[str] = set()
    for target in packages[0]["targets"]:
        if not isinstance(target, dict) or not isinstance(target.get("name"), str):
            raise InvalidRecordInput("Cargo metadata contains a malformed package target")
        # Cargo turns package names containing hyphens into Rust crate names
        # with underscores before writing Kani's compiler metadata.
        names.add(target["name"].replace("-", "_"))
    if not names:
        raise InvalidRecordInput("Cargo metadata package has no Rust targets for Kani")
    return names


def parse_kani_codegen_metadata(
    metadata_files: list[tuple[str, str]],
    target_crate_names: set[str],
    manifest_harness: str,
) -> str:
    """Resolve one bare name from Kani 0.68 compiler-generated metadata."""
    matches: list[tuple[str, str]] = []
    for metadata_path, metadata_text in metadata_files:
        try:
            metadata = json.loads(metadata_text)
        except json.JSONDecodeError as exc:
            raise InvalidRecordInput(
                f"Kani 0.68 compiler metadata {metadata_path!r} is malformed JSON: {exc}"
            ) from exc
        if not isinstance(metadata, dict) or not isinstance(metadata.get("crate_name"), str):
            raise InvalidRecordInput(
                f"Kani 0.68 compiler metadata {metadata_path!r} has no crate_name"
            )
        if metadata["crate_name"] not in target_crate_names:
            continue
        proof_harnesses = metadata.get("proof_harnesses")
        if not isinstance(proof_harnesses, list):
            raise InvalidRecordInput(
                f"Kani 0.68 compiler metadata {metadata_path!r} has no proof_harnesses list"
            )
        for proof in proof_harnesses:
            if not isinstance(proof, dict):
                raise InvalidRecordInput(
                    f"Kani 0.68 compiler metadata {metadata_path!r} has a malformed proof harness"
                )
            identity = proof.get("pretty_name")
            if not isinstance(identity, str) or not KANI_HARNESS_ID_RE.fullmatch(identity):
                raise InvalidRecordInput(
                    f"Kani 0.68 listed an unsupported harness identity {identity!r}"
                )
            if identity.rsplit("::", 1)[-1] == manifest_harness:
                matches.append((identity, metadata_path))

    if not matches:
        raise InvalidRecordInput(
            f"Kani 0.68 compiler metadata has no harness named {manifest_harness!r} "
            "for the selected package and manifest features"
        )
    if len(matches) > 1:
        details = ", ".join(
            f"{identity} ({metadata_path})" for identity, metadata_path in matches
        )
        raise InvalidRecordInput(
            f"Kani harness name {manifest_harness!r} is ambiguous; matching identities: "
            f"{details}"
        )
    return matches[0][0]


def kani_crate_root(workspace: Path, spec: str) -> Path:
    """Resolve one Cargo package directory inside the workspace."""
    raw = Path(spec)
    path = (raw if raw.is_absolute() else workspace / raw).resolve()
    if not _contains(workspace, path):
        raise InvalidRecordInput(
            f"Kani crate {spec!r} resolves outside the workspace"
        )
    if not path.is_dir() or not (path / "Cargo.toml").is_file():
        raise InvalidRecordInput(
            f"Kani crate {spec!r} must be a directory containing Cargo.toml"
        )
    relative = _relative(path, workspace)
    if "," in relative or "#" in relative:
        raise InvalidRecordInput(
            f"Kani crate path {relative!r} contains a reserved proof-target delimiter"
        )
    return path


def _is_why3find_proofs_certificate(path: Path) -> bool:
    """True for a Creusot 0.16 native why3find certificate path."""
    return (
        path.parent.name == WHY3FIND_PROOFS_DIR_NAME
        and path.name.endswith(".json")
        and path.name != ".json"
    )


def _certificate_anchor_parts(path: Path) -> set[str]:
    """The path components that can anchor a certificate to its concept.

    Legacy certificates are anchored by their parent directory names (for
    example `verif/weekday/.../proof.json`). Native certificates are named
    after the dotted source path (`why3find.proofs/verif.crate.weekday.json`),
    so their filename segments carry the same anchor.
    """
    parts = set(path.parent.parts)
    if path.parent.name == WHY3FIND_PROOFS_DIR_NAME:
        parts.update(path.name[: -len(".json")].split("."))
    return parts


def _coma_path_for_certificate(path: Path) -> Path | None:
    """The Coma program a certificate certifies, for either supported layout.

    Legacy: `<root>/verif/<dir>/proof.json` -> `<root>/verif/<dir>.coma`.
    Native: `<root>/why3find.proofs/verif.<crate>.<dir>.<item>.json` ->
    `<root>/verif/<crate>/<dir>/<item>.coma`.
    """
    if path.parent.name == WHY3FIND_PROOFS_DIR_NAME:
        if not path.name.endswith(".json"):
            return None
        stem = path.name[: -len(".json")]
        if not stem:
            return None
        return path.parent.parent / (stem.replace(".", "/") + COMA_SUFFIX)
    if path.name == PROOF_FILE_NAME:
        return path.parent.parent / (path.parent.name + COMA_SUFFIX)
    return None


def certificate_path_for(workspace: Path, spec: str, obligation_id: str) -> Path:
    """Resolve one `--proof` path to the why3find certificate that is the
    evidence, refusing anything that is not one. Accepts both the legacy
    `<concept>/proof.json` layout and Creusot 0.16's native
    `why3find.proofs/<dotted-path>.json` certificates. The concept anchor is
    checked here: `Weekday.C1`'s certificate must live under a directory named
    `weekday` (or encode `weekday` in its dotted certificate path), so a
    mapping cannot point at an unrelated concept's proofs."""
    raw = Path(spec)
    path = (raw if raw.is_absolute() else workspace / raw).resolve()
    if not _contains(workspace, path):
        raise InvalidRecordInput(
            f"evidence path {spec!r} resolves outside the workspace -- proof evidence must be "
            "part of the workspace that records it"
        )
    if not path.exists():
        raise InvalidRecordInput(f"evidence path does not exist: {_relative(path, workspace)}")
    if path.is_dir():
        if path.name == WHY3FIND_PROOFS_DIR_NAME:
            raise InvalidRecordInput(
                f"{_relative(path, workspace)} is a {WHY3FIND_PROOFS_DIR_NAME}/ directory; pass "
                "the exact .json why3find certificate for this obligation"
            )
        certificate = path / PROOF_FILE_NAME
        if not certificate.is_file():
            raise InvalidRecordInput(
                f"no {PROOF_FILE_NAME} in {_relative(path, workspace)}/ -- this command reads "
                "why3find proof certificates (the proof witness `cargo creusot` writes)"
            )
        path = certificate
    if not (_is_why3find_proofs_certificate(path) or path.name == PROOF_FILE_NAME):
        raise InvalidRecordInput(
            f"{_relative(path, workspace)} is not a why3find proof certificate (expected a "
            f"directory holding {PROOF_FILE_NAME}, the {PROOF_FILE_NAME} file itself, or a "
            f".json certificate under a {WHY3FIND_PROOFS_DIR_NAME}/ directory)"
        )
    concept = concept_segment(obligation_id)
    if concept not in _certificate_anchor_parts(path):
        raise InvalidRecordInput(
            f"proof evidence for {obligation_id} must sit under a directory named for its "
            f"concept ({concept!r}) (or encode that concept in its {WHY3FIND_PROOFS_DIR_NAME}/ "
            f"certificate name) -- {_relative(path, workspace)} does not, so it cannot be shown "
            "to be about this obligation"
        )
    return path


def verus_json_path_for(workspace: Path, spec: str) -> Path:
    """Resolve an official Verus ``--output-json`` file inside workspace."""
    raw = Path(spec)
    path = (raw if raw.is_absolute() else workspace / raw).resolve()
    if not _contains(workspace, path):
        raise InvalidRecordInput(
            f"Verus JSON path {spec!r} resolves outside the workspace -- verifier evidence "
            "must be part of the workspace that records it"
        )
    if not path.is_file():
        raise InvalidRecordInput(
            f"Verus JSON result is not a file: {_relative(path, workspace)}"
        )
    if path.suffix.lower() != ".json":
        raise InvalidRecordInput(
            f"{_relative(path, workspace)} is not a JSON result file from Verus `--output-json`"
        )
    relative = _relative(path, workspace)
    if "," in relative or "#" in relative:
        raise InvalidRecordInput(
            f"Verus JSON path {relative!r} contains a reserved target delimiter"
        )
    return path


_VERUS_SOURCE_SKIP_DIRS = frozenset(
    {".git", "target", "node_modules", "__pycache__"}
)


def _verus_source_paths(workspace: Path, manifest: dict) -> list[tuple[str, Path]]:
    """Rust files covered by this work package's allowed write set."""
    write_policy = manifest.get("write_policy")
    patterns = write_policy.get("allowed_write_set") if isinstance(write_policy, dict) else None
    if not isinstance(patterns, list) or not all(isinstance(pattern, str) for pattern in patterns):
        raise InvalidRecordInput(
            "manifest has no usable write_policy.allowed_write_set for Verus source freshness"
        )
    normalized_patterns = []
    for pattern in patterns:
        normalized = pattern.rstrip("/")
        if pattern.endswith("/"):
            normalized += "/**"
        elif normalized and not any(char in normalized for char in "*?"):
            candidate = (workspace / normalized).resolve()
            if candidate.is_dir():
                normalized += "/**"
        normalized_patterns.append(normalized)
    analysis_is_declared = any(
        pattern == "analysis" or pattern.startswith("analysis/")
        for pattern in normalized_patterns
    )

    sources: list[tuple[str, Path]] = []

    def fail_on_walk_error(error: OSError) -> None:
        raise InvalidRecordInput(
            f"cannot scan Rust sources under the workspace: {error}"
        ) from error

    for directory, dirnames, filenames in os.walk(workspace, onerror=fail_on_walk_error):
        dirnames[:] = sorted(
            name
            for name in dirnames
            if name not in _VERUS_SOURCE_SKIP_DIRS
            and not (
                not analysis_is_declared
                and Path(directory).relative_to(workspace) == Path(".")
                and name == "analysis"
            )
        )
        for filename in filenames:
            if not filename.endswith(".rs"):
                continue
            candidate = Path(directory) / filename
            relative = candidate.relative_to(workspace).as_posix()
            if not any(_pattern_covers_path(pattern, relative) for pattern in normalized_patterns):
                continue
            resolved = candidate.resolve()
            if not _contains(workspace, resolved):
                raise InvalidRecordInput(
                    f"Verus source {relative} resolves outside the workspace -- source freshness "
                    "cannot be established"
                )
            sources.append((relative, resolved))
    return sorted(sources)


def rust_source_snapshot(workspace: Path, manifest: dict) -> tuple[str, int, str | None]:
    """Hash Rust files covered by this work package's allowed write set.

    Verus's JSON does not carry a source hash, and Kani's regular-output
    verdict (or its optional --export-json document) is not the source
    snapshot. Bound tracked source files by the work package's
    declared write roots so both readers can identify exactly which Rust
    inputs were current when the evidence was checked.
    """
    sources = _verus_source_paths(workspace, manifest)

    digest = hashlib.sha256()
    newest_mtime_ns = 0
    newest_path: str | None = None
    for relative, path in sources:
        try:
            content = path.read_bytes()
            stat = path.stat()
        except OSError as exc:
            raise InvalidRecordInput(f"cannot read Verus source {relative}: {exc}") from exc
        relative_bytes = relative.encode("utf-8")
        digest.update(len(relative_bytes).to_bytes(8, "big"))
        digest.update(relative_bytes)
        digest.update(len(content).to_bytes(8, "big"))
        digest.update(content)
        if stat.st_mtime_ns > newest_mtime_ns:
            newest_mtime_ns = stat.st_mtime_ns
            newest_path = relative
    return "sha256:" + digest.hexdigest(), newest_mtime_ns, newest_path


_VERUS_PROOF_NOTE_RE = re.compile(
    r'#!\s*\[\s*verifier::proof_note\s*\(\s*"(?P<note>[^"]*)"\s*\)\s*\]'
)
_VERUS_FN_RE = re.compile(
    r'(?m)^[ \t]*(?P<modifiers>'
    r'(?:(?:pub(?:\([^)]*\))?|proof|spec|open|closed|exec|unsafe|async|const|'
    r'extern\s+"[^"]*")\s+)*'
    r')fn\s+(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*\('
)
_VERUS_CLAUSE_BOUNDARY_RE = re.compile(
    r'(?m)^[ \t]*(?:requires|decreases|invariant|when|via|returns|recommends|'
    r'opens_invariants)\b'
)


def _skip_rust_noncode(text: str, index: int) -> int:
    """Return the index after a comment or string starting at ``index``.

    ``index`` is returned unchanged when the character does not start one.
    This is deliberately a scanner, not a Rust parser: it only has to keep
    braces, brackets, parentheses, quotes and comments from confusing the
    narrow ensures-clause reader below.
    """
    if text.startswith("//", index):
        newline = text.find("\n", index)
        return len(text) if newline < 0 else newline + 1
    if text.startswith("/*", index):
        end = text.find("*/", index + 2)
        return len(text) if end < 0 else end + 2
    if text.startswith('"', index):
        index += 1
        while index < len(text):
            if text[index] == "\\":
                index += 2
                continue
            if text[index] == '"':
                return index + 1
            index += 1
        return len(text)
    return index


def _find_body_open(text: str, start: int) -> int:
    """Find the ``{`` that opens a function body after ``start``.

    A body opener is a top-level brace that begins a line (modulo whitespace),
    which is how every Rust formatter writes a function with Verus clauses.
    Braces inside ``match`` expressions, closures and attributes are inline
    and therefore do not qualify.
    """
    depth = 0
    index = start
    line_start = text.rfind("\n", 0, start) + 1
    while index < len(text):
        skipped = _skip_rust_noncode(text, index)
        if skipped != index:
            index = skipped
            continue
        character = text[index]
        if character == "\n":
            line_start = index + 1
        elif character in "([":
            depth += 1
        elif character in ")]":
            depth = max(0, depth - 1)
        elif character == "}":
            depth = max(0, depth - 1)
        elif character == "{" and depth == 0:
            if not text[line_start:index].strip():
                return index
            depth += 1
        elif character == "{":
            depth += 1
        index += 1
    return -1


def _split_top_level(text: str, separator: str) -> list[str]:
    parts: list[str] = []
    depth = 0
    start = 0
    index = 0
    while index < len(text):
        skipped = _skip_rust_noncode(text, index)
        if skipped != index:
            index = skipped
            continue
        character = text[index]
        if character in "([{":
            depth += 1
        elif character in ")]}":
            depth = max(0, depth - 1)
        elif depth == 0 and text.startswith(separator, index):
            parts.append(text[start:index])
            index += len(separator)
            start = index
            continue
        index += 1
    parts.append(text[start:])
    return parts


def _split_top_level_commas(text: str) -> list[str]:
    return _split_top_level(text, ",")


def _top_level_conjuncts(expression: str) -> list[str]:
    """Split an expression at top-level ``&&``/``&&&``, returning [] if none."""
    parts: list[str] = []
    depth = 0
    start = 0
    index = 0
    while index < len(expression):
        skipped = _skip_rust_noncode(expression, index)
        if skipped != index:
            index = skipped
            continue
        character = expression[index]
        if character in "([{":
            depth += 1
        elif character in ")]}":
            depth = max(0, depth - 1)
        elif depth == 0:
            operator = "&&&" if expression.startswith("&&&", index) else None
            if operator is None and expression.startswith("&&", index):
                operator = "&&"
            if operator is not None:
                parts.append(expression[start:index])
                index += len(operator)
                start = index
                continue
        index += 1
    if not parts:
        return []
    parts.append(expression[start:])
    return parts


def _normalize_expression(expression: str) -> str:
    return " ".join(expression.split())


def _read_verus_ensures_items(
    workspace: Path, manifest: dict, function: str
) -> tuple[list[tuple[str, tuple[str, ...]]], str, bool] | None:
    """Locate one ``func-details`` key's source ensures items.

    Returns ``(items, relative_path, proof_function)`` or ``None`` when the
    source cannot be located unambiguously. Each item is
    ``(expression, proof_notes)`` with the inner attributes removed from the
    expression. The source set is exactly the manifest's writable Rust files,
    the same files whose hashes bind the Verus result.
    """
    name = function.rsplit("::", 1)[-1]
    if not name:
        return None
    module_suffix = "/".join(part for part in function.split("::")[:-1] if part)
    expected_suffix = f"{module_suffix}.rs" if module_suffix else None
    matches: list[tuple[str, Path, re.Match[str]]] = []
    for relative, path in _verus_source_paths(workspace, manifest):
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for match in _VERUS_FN_RE.finditer(text):
            if match.group("name") == name:
                matches.append((relative, path, match))
    if not matches:
        return None
    if len(matches) > 1:
        if expected_suffix is not None:
            preferred = [
                candidate
                for candidate in matches
                if candidate[0] == expected_suffix
                or candidate[0].endswith("/" + expected_suffix)
            ]
            if len(preferred) == 1:
                matches = preferred
        if len(matches) != 1:
            return None
    relative, path, match = matches[0]
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    body = _find_body_open(text, match.end())
    if body < 0:
        return None
    signature = text[match.start():body]
    ensures = re.search(r'(?m)^[ \t]*ensures\b', signature)
    if ensures is None:
        return []
    clause = signature[ensures.end():]
    boundary = _VERUS_CLAUSE_BOUNDARY_RE.search(clause)
    if boundary is not None:
        clause = clause[:boundary.start()]
    items: list[tuple[str, tuple[str, ...]]] = []
    for raw in _split_top_level_commas(clause):
        notes = tuple(
            note_match.group("note")
            for note_match in _VERUS_PROOF_NOTE_RE.finditer(raw)
        )
        expression = _VERUS_PROOF_NOTE_RE.sub("", raw).strip()
        if expression:
            items.append((expression, notes))
    return items, relative, "proof" in match.group("modifiers").split()


def verus_ensures_duplication_warnings(
    workspace: Path, manifest: dict, obligation_id: str, function: str
) -> list[str]:
    """Warn when an annotated postcondition has no identical original copy.

    In the pinned Verus build an ``ensures`` item carrying a
    ``verifier::proof_note`` is enforced in the callee but is not assumed at
    call sites (chainlink #242). The supported shape therefore keeps the real
    postcondition as an unannotated item and adds an annotated duplicate.
    This check compares the two textually: a warning means the Ligature marker
    is not on an expression an unannotated postcondition also states, so the
    pair can drift and callers may not see the marked contract. Proof functions
    are exempt because their annotated postconditions remain visible.
    """
    found = _read_verus_ensures_items(workspace, manifest, function)
    if found is None:
        return [
            f"{obligation_id}: could not locate {function!r} and its ensures clause in the "
            "manifest's writable Rust sources; duplicate-postcondition drift was not checked"
        ]
    items, relative, proof_function = found
    required_note = f"{VERUS_NOTE_PREFIX}{obligation_id}"
    annotated = [expression for expression, notes in items if required_note in notes]
    if not annotated:
        return [
            f"{obligation_id}: {relative} has no ensures item carrying {required_note!r}; "
            "the Verus JSON proves the note, but source drift could not be checked"
        ]
    if proof_function:
        return []
    originals = {
        _normalize_expression(expression)
        for expression, notes in items
        if not notes
    }
    warnings: list[str] = []
    for expression in annotated:
        normalized = _normalize_expression(expression)
        if normalized in originals:
            continue
        conjuncts = _top_level_conjuncts(expression)
        if len(conjuncts) > 1 and all(
            _normalize_expression(conjunct) in originals for conjunct in conjuncts
        ):
            continue
        warnings.append(
            f"{obligation_id}: the ensures item carrying {required_note!r} in "
            f"{function} ({relative}) is not textually identical to any unannotated ensures "
            "item; Verus does not assume proof_note-bearing items at call sites, so keep the "
            "original postcondition next to the annotated duplicate or callers will not see it"
        )
    return warnings


def _local_verus_binary_hash(workspace: Path) -> str | None:
    """Hash the Verus executable this workspace currently selects."""
    descriptor = None
    descriptor_path = workspace / "project-descriptor.json"
    if descriptor_path.is_file():
        try:
            descriptor = load_project_descriptor(descriptor_path)
        except ProjectDescriptorError:
            descriptor = None
    return verus_binary_sha256(workspace, descriptor)


def _normalized_write_patterns(manifest: dict, workspace: Path) -> list[str]:
    write_policy = manifest.get("write_policy")
    patterns = write_policy.get("allowed_write_set") if isinstance(write_policy, dict) else None
    if not isinstance(patterns, list) or not all(isinstance(pattern, str) for pattern in patterns):
        raise InvalidRecordInput(
            "manifest has no usable write_policy.allowed_write_set for verifier source freshness"
        )
    normalized_patterns = []
    for pattern in patterns:
        normalized = pattern.rstrip("/")
        if pattern.endswith("/"):
            normalized += "/**"
        elif normalized and not any(char in normalized for char in "*?"):
            candidate = (workspace / normalized).resolve()
            if candidate.is_dir():
                normalized += "/**"
        normalized_patterns.append(normalized)
    return normalized_patterns


def _source_is_in_write_set(path: Path, workspace: Path, manifest: dict) -> bool:
    relative = path.resolve().relative_to(workspace.resolve()).as_posix()
    return any(
        _pattern_covers_path(pattern, relative)
        for pattern in _normalized_write_patterns(manifest, workspace)
    )


def kani_harness_source(
    workspace: Path, crate_root: Path, manifest: dict, harness: str
) -> tuple[Path, str]:
    """Find one explicit ``fn kani_*`` source in the manifest's writable Rust set.

    This intentionally supports ordinary named proof functions only. Macro-
    generated or multiply-defined harnesses are refused instead of guessed.
    """
    matcher = re.compile(rf"(?m)^\s*(?:pub(?:\([^)]*\))?\s+)?fn\s+{re.escape(harness)}\s*\(")
    matches: list[tuple[Path, bytes]] = []
    for directory, dirnames, filenames in os.walk(crate_root):
        dirnames[:] = sorted(name for name in dirnames if name not in _VERUS_SOURCE_SKIP_DIRS)
        for filename in sorted(filenames):
            if not filename.endswith(".rs"):
                continue
            path = (Path(directory) / filename).resolve()
            if not _contains(workspace, path):
                raise InvalidRecordInput(
                    f"Kani source {path} resolves outside the workspace"
                )
            if not _source_is_in_write_set(path, workspace, manifest):
                continue
            try:
                raw = path.read_bytes()
                content = raw.decode("utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                raise InvalidRecordInput(f"cannot read Kani Rust source {path}: {exc}") from exc
            if matcher.search(content):
                matches.append((path, raw))
    if len(matches) != 1:
        raise InvalidRecordInput(
            f"Kani harness {harness!r} must have exactly one explicit Rust function "
            "definition under the manifest's allowed_write_set in the selected crate; "
            f"found {len(matches)}"
        )
    path, raw = matches[0]
    return path, "sha256:" + hashlib.sha256(raw).hexdigest()


def require_fresh_verus_json(
    path: Path, workspace: Path, source_snapshot: tuple[str, int, str | None]
) -> None:
    """Refuse a result written before any scoped Rust source it could prove."""
    _source_hash, newest_source_mtime_ns, newest_source = source_snapshot
    if newest_source is None:
        return
    try:
        result_mtime_ns = path.stat().st_mtime_ns
    except OSError as exc:
        raise InvalidRecordInput(
            f"cannot stat Verus JSON result {_relative(path, workspace)}: {exc}"
        ) from exc
    if newest_source_mtime_ns > result_mtime_ns:
        raise EvidenceNotEstablished(
            f"{newest_source} is newer than the Verus JSON result "
            f"{_relative(path, workspace)} -- the result does not describe the current Rust "
            "sources; re-run Verus and record assurance again"
        )


def read_external_result(
    path: Path,
    workspace: Path,
    obligation_id: str,
    declaration: dict,
    source_snapshot: tuple[str, int, str | None],
    expected_result_hash: str | None = None,
    expected_claim_kind: str | None = None,
    expected_closure_ceiling: str | None = None,
) -> ExternalResult:
    """Read and bind one project-declared external evidence result.

    Every field that matters is CHECKED against the current workspace, never
    taken from the result's own prose: the format version, the declared
    kind, the pinned tool name/version/hash, the claim vocabulary, the
    closure ceiling, the obligation, and the exact source snapshot. A result
    whose source hash differs from the current Rust sources, or whose other
    bindings changed, is refused. Filesystem timestamps are not used because
    checkouts may assign different mtimes to results and sources. G14 calls
    this same reader against its own fresh source snapshot.
    """
    relative = _relative(path, workspace)
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise InvalidRecordInput(f"cannot read external evidence result {relative}: {exc}") from exc
    content_hash = "sha256:" + hashlib.sha256(raw).hexdigest()
    if expected_result_hash is not None and content_hash != expected_result_hash:
        raise EvidenceNotEstablished(
            f"{relative} changed after external evidence was recorded for {obligation_id} -- "
            f"expected {expected_result_hash}, found {content_hash}; re-run the external tool "
            "and record assurance again"
        )
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise InvalidRecordInput(f"{relative} is not readable JSON: {exc}") from exc
    errors = list(load_result_validator().iter_errors(data))
    if errors:
        raise InvalidRecordInput(
            f"{relative} is not a valid external evidence result: {errors[0].message}"
        )
    if data["format"] != EXTERNAL_RESULT_FORMAT:
        raise InvalidRecordInput(
            f"{relative} declares result format {data['format']!r}; this build reads only "
            f"{EXTERNAL_RESULT_FORMAT!r}"
        )
    if data["obligation_id"] != obligation_id:
        raise InvalidRecordInput(
            f"{relative} speaks for obligation {data['obligation_id']!r}, not {obligation_id!r} -- "
            "one external result cannot be re-used for another obligation"
        )
    kind = declaration.get("kind")
    if data["evidence_kind"] != kind:
        raise InvalidRecordInput(
            f"{relative} declares evidence kind {data['evidence_kind']!r}, but the manifest "
            f"binds {obligation_id} to {kind!r}"
        )
    tool = data["tool"]
    if (
        tool["name"] != declaration.get("tool")
        or tool["version"] != declaration.get("tool_version")
        or tool["sha256"] != declaration.get("tool_sha256")
    ):
        raise EvidenceNotEstablished(
            f"{relative} was produced by tool {tool['name']} {tool['version']} ({tool['sha256']}), "
            f"but the project descriptor pins {declaration.get('tool')} "
            f"{declaration.get('tool_version')} ({declaration.get('tool_sha256')}) -- the declared "
            "tool identity changed, so this result no longer establishes the obligation"
        )
    claim_kind = data["claim"]["kind"]
    if claim_kind not in (declaration.get("claims") or ()):
        raise InvalidRecordInput(
            f"{relative} makes claim {claim_kind!r}, which the descriptor's {kind!r} declaration "
            f"does not permit ({declaration.get('claims')!r})"
        )
    if expected_claim_kind is not None and claim_kind != expected_claim_kind:
        raise EvidenceNotEstablished(
            f"{relative} makes claim {claim_kind!r}, not the recorded {expected_claim_kind!r}"
        )
    closure_ceiling = data["closure_ceiling"]
    if closure_ceiling != declaration.get("closure_ceiling"):
        raise InvalidRecordInput(
            f"{relative} declares closure ceiling {closure_ceiling!r}, but the descriptor's "
            f"{kind!r} declaration pins {declaration.get('closure_ceiling')!r}"
        )
    if expected_closure_ceiling is not None and closure_ceiling != expected_closure_ceiling:
        raise EvidenceNotEstablished(
            f"{relative} declares closure ceiling {closure_ceiling!r}, not the recorded "
            f"{expected_closure_ceiling!r}"
        )
    source_hash = source_snapshot[0]
    if data["source"]["sha256"] != source_hash:
        raise EvidenceNotEstablished(
            f"Rust source files covered by the manifest changed after external evidence was "
            f"recorded for {obligation_id} -- expected {source_hash}, found "
            f"{data['source']['sha256']}; re-run {tool['name']} and record assurance again"
        )
    # Source binding is enforced by `data["source"]["sha256"] == source_hash` above;
    # filesystem mtime is not compared because deterministic `git checkout` in CI
    # creates `ci/results/` before `crates/` in alphabetical order.
    if data["claim"]["result"] != "pass":
        raise EvidenceNotEstablished(
            f"{relative} reports claim result {data['claim']['result']!r}, not 'pass' -- a failed "
            "external observation establishes nothing"
        )
    scope = {
        key: value
        for key, value in (data.get("scope") or {}).items()
        if isinstance(key, str) and isinstance(value, str)
    }
    return ExternalResult(
        path=path,
        relative=relative,
        content_hash=content_hash,
        evidence_kind=kind,
        claim_kind=claim_kind,
        tool=tool["name"],
        tool_version=tool["version"],
        tool_sha256=tool["sha256"],
        source_hash=source_hash,
        closure_ceiling=closure_ceiling,
        scope=scope,
    )


def _external_record_for(
    guarantee: dict, result: ExternalResult, provenance: dict
) -> tuple[dict, str]:
    """Derive the achieved record for one external-evidence guarantee.

    The record says exactly what the result establishes and nothing more:
    the external kind, the tool identity, the observational claim, the
    statistical/observational closure ceiling, and hashes for the result,
    tool and source.  It is still an achieved record -- schema-valid and
    checked by satisfies() -- but its claim vocabulary keeps it disjoint from
    deductive obligations.  Behavioural-parity replay evidence is the
    observational claim a verifier-free partial/tested cluster uses.
    """
    obligation_id = guarantee["obligation_id"]
    harness = guarantee["harness"]
    required = guarantee["required_assurance"]
    evidence_kind = result.evidence_kind
    accepted = required.get("accepted_evidence_kinds") or []
    if evidence_kind not in accepted:
        raise InvalidRecordInput(
            f"{obligation_id}: required_assurance.accepted_evidence_kinds {accepted!r} does not "
            f"accept {evidence_kind!r}, which is what this external result is -- recording it "
            "would produce a record satisfies() rejects"
        )
    required_claims = required.get("required_claims") or []
    if result.claim_kind not in required_claims:
        raise InvalidRecordInput(
            f"{obligation_id}: required_assurance.required_claims {required_claims!r} does not "
            f"include the external result's claim {result.claim_kind!r} -- a timing, "
            "side-channel or replay-parity observation can never satisfy a deductive claim"
        )
    scope = dict(result.scope)
    scope.update(
        {
            "proof_targets": EXTERNAL_RESULT_PREFIX + result.relative,
            "external_result_sha256": result.content_hash,
            "external_tool": result.tool,
            "external_tool_version": result.tool_version,
            "external_tool_sha256": result.tool_sha256,
            "external_source_sha256": result.source_hash,
            "external_claim": result.claim_kind,
            "closure_ceiling": result.closure_ceiling,
        }
    )
    record = {
        "schema_version": "1.0",
        "claim": {"kind": result.claim_kind, "result": "pass"},
        "evidence": {
            "kind": evidence_kind,
            "verifier": result.tool,
            "harness": harness,
            "scope": scope,
        },
        "trust": {"assumptions": []},
        "support": {"status": "supported"},
        "config": {
            "toolchain": provenance["toolchain"],
            "target": provenance["target"],
            "features": list(provenance["features"]),
        },
    }
    return record, evidence_kind


def verus_target(workspace: Path, path: Path, function: str) -> str:
    """Stable workspace-relative target stored for G14's independent reread."""
    relative = _relative(path, workspace)
    if "," in relative or "#" in relative or not function or "," in function or "#" in function:
        raise InvalidRecordInput("Verus JSON proof target contains a reserved delimiter")
    return f"{VERUS_TARGET_PREFIX}{relative}#{function}"


def parse_verus_target(target: str) -> tuple[str, str]:
    if not target.startswith(VERUS_TARGET_PREFIX):
        raise InvalidRecordInput(f"{target!r} is not a Verus JSON proof target")
    path, separator, function = target[len(VERUS_TARGET_PREFIX):].rpartition("#")
    if not separator or not path or not function or "," in target:
        raise InvalidRecordInput(
            f"{target!r} is not a valid Verus target; expected "
            "verus-json:<workspace-relative-json-path>#<function-name>"
        )
    return path, function


def kani_target(workspace: Path, crate_root: Path, harness: str) -> str:
    relative = _relative(crate_root, workspace)
    if "," in relative or "#" in relative or not re.fullmatch(r"kani_[A-Za-z0-9_]+", harness):
        raise InvalidRecordInput("Kani proof target contains an unsupported delimiter or harness")
    return f"{KANI_TARGET_PREFIX}{relative}#{harness}"


def parse_kani_target(target: str) -> tuple[str, str]:
    if not target.startswith(KANI_TARGET_PREFIX):
        raise InvalidRecordInput(f"{target!r} is not a Ligature Kani-run proof target")
    crate_path, separator, harness = target[len(KANI_TARGET_PREFIX):].rpartition("#")
    if not separator or not crate_path or not harness or "," in target:
        raise InvalidRecordInput(
            f"{target!r} is not a valid Kani target; expected "
            "kani-run:<workspace-relative-crate-dir>#<harness-name>"
        )
    return crate_path, harness


def kani_check_is_harness_assertion(check_name: str, harness_identity: str) -> bool:
    """True for a check named exactly `<harness>.assertion.<n>`.

    Checks from helper functions, std and library code carry their own
    function's qualified name and must not be mistaken for harness
    assertions.
    """
    return re.fullmatch(
        rf"{re.escape(harness_identity)}\.assertion\.[0-9]+", check_name
    ) is not None


def kani_check_is_compiler_safety(description: str) -> bool:
    """True for a compiler-inserted panic/safety diagnostic, not assertion text."""
    return description.startswith(KANI_SAFETY_CHECK_DESCRIPTION_PREFIXES)


def parse_kani_result(
    result_text: str, driver_output: str, returncode: int, harness_identity: str
) -> KaniResultSummary:
    """Recognize only the complete Kani 0.68 regular-output verdict.

    Kani 0.68 also offers --export-json, but this intake deliberately consumes
    the regular-output verdict from Ligature's own exact-harness rerun. We do
    not ingest the detached CBMC build files or scrape a success-looking line:
    this parser is paired with the rerun and requires the complete per-check,
    aggregate, and manual-harness success summaries. Explicit
    assertions from the selected harness must succeed and cannot be
    unreachable. Kani reports `kani::assert(cond, "msg")` as
    `<harness>.assertion.<n>` with the message verbatim, and `assert!` as
    `assertion failed: <expr>` or a quoted custom message; both are accepted.
    Compiler-inserted safety checks share that namespace but describe overflow,
    bounds or panic diagnostics and do not count as assertions. Ancillary
    unreachable safety checks are retained in the record summary; cover
    properties are unsupported by this intake.
    """
    if not isinstance(result_text, str) or not isinstance(driver_output, str):
        raise InvalidRecordInput("Kani 0.68 returned non-text output")
    harness_headers = re.findall(r"(?m)^Checking harness (.+)\.\.\.\s*$", driver_output)
    if harness_headers != [harness_identity]:
        raise InvalidRecordInput(
            "Kani 0.68 output did not identify exactly the requested harness "
            f"{harness_identity!r}"
        )
    results_markers = list(re.finditer(r"(?m)^RESULTS:\s*$", result_text))
    if len(results_markers) != 1:
        raise InvalidRecordInput("Kani 0.68 per-harness result has no unique RESULTS section")
    summary_markers = list(re.finditer(r"(?m)^SUMMARY:\s*$", result_text))
    if len(summary_markers) != 1:
        raise InvalidRecordInput("Kani 0.68 per-harness result has no unique SUMMARY section")
    results_start = results_markers[0].end()
    summary_start = summary_markers[0].start()
    if summary_start <= results_start:
        raise InvalidRecordInput("Kani 0.68 SUMMARY section precedes its RESULTS section")
    checks_text = result_text[results_start:summary_start]
    check_headers = list(re.finditer(r"(?m)^Check ([0-9]+): (.+)$", checks_text))
    if not check_headers and checks_text.strip():
        raise InvalidRecordInput(
            "Kani 0.68 output has no complete per-check status list; incomplete results are refused"
        )
    # A real `kani::assume`-only harness arrives as an empty RESULTS section
    # followed by `** 0 of 0 failed`; that is a complete run with zero checks,
    # not a truncated transcript. The no-successful-assertion refusal below
    # reports it as vacuous for this intake.
    checks: list[KaniCheckResult] = []
    for index, header in enumerate(check_headers):
        number = int(header.group(1))
        name = header.group(2).strip()
        block_end = (
            check_headers[index + 1].start()
            if index + 1 < len(check_headers)
            else len(checks_text)
        )
        block = checks_text[header.end():block_end]
        status_values = re.findall(r"(?m)^\s+- Status: ([A-Z_]+)\s*$", block)
        description_values = re.findall(r'(?m)^\s+- Description: (".*")\s*$', block)
        location_values = re.findall(r"(?m)^\s+- Location: (.+?)\s*$", block)
        if len(status_values) != 1 or len(description_values) != 1 or len(location_values) > 1:
            raise InvalidRecordInput(
                f"Kani 0.68 check {number} has a malformed or incomplete result block"
            )
        quoted_description = description_values[0]
        if len(quoted_description) < 2 or not quoted_description.endswith('"'):
            raise InvalidRecordInput(
                f"Kani 0.68 check {number} has a malformed Description string"
            )
        # Kani 0.68 wraps descriptions in quotes but does not escape quotes
        # inside every description (for example, foreign-function diagnostics
        # contain the literal word \"Rust\"). Preserve the text between the
        # outer quotes instead of treating this human-readable field as JSON.
        description = quoted_description[1:-1]
        check = KaniCheckResult(
            number=number,
            name=name,
            status=status_values[0],
            description=description,
            location=location_values[0] if location_values else None,
        )
        if ".cover." in name or name.endswith(".cover") or description.startswith("cover condition:"):
            raise EvidenceNotEstablished(
                f"Kani cover property {name!r} is not assertion proof evidence; cover results "
                "are unsupported by this assurance intake"
            )
        if check.status not in {"SUCCESS", "UNREACHABLE", "FAILURE", "UNDETERMINED"}:
            raise InvalidRecordInput(
                f"Kani 0.68 check {number} has an unsupported status {check.status!r}"
            )
        if check.status in {"FAILURE", "UNDETERMINED"}:
            raise EvidenceNotEstablished(
                f"Kani check {number} ({name}) has status {check.status}; "
                "the harness does not establish the obligation"
            )
        if check.status == "UNREACHABLE" and (
            check.description.startswith("assertion failed:")
            or (
                kani_check_is_harness_assertion(name, harness_identity)
                and not kani_check_is_compiler_safety(description)
            )
        ):
            raise EvidenceNotEstablished(
                f"Kani obligation assertion {name!r} is UNREACHABLE and therefore vacuous"
            )
        checks.append(check)

    check_numbers = [check.number for check in checks]
    if check_numbers != list(range(1, len(checks) + 1)):
        raise InvalidRecordInput("Kani 0.68 per-check results are not a complete numbered sequence")
    harness_assertion_checks = [
        check
        for check in checks
        if kani_check_is_harness_assertion(check.name, harness_identity)
    ]
    explicit_assertion_checks = [
        check
        for check in harness_assertion_checks
        if not kani_check_is_compiler_safety(check.description)
    ]
    compiler_safety_checks = [
        check
        for check in harness_assertion_checks
        if kani_check_is_compiler_safety(check.description)
    ]
    other_checks = [
        check
        for check in checks
        if not check.name.startswith(harness_identity + ".")
    ]
    successful_claim_assertions = tuple(
        check.name
        for check in explicit_assertion_checks
        if check.status == "SUCCESS"
    )
    if not successful_claim_assertions:
        status_counts = {
            status: sum(check.status == status for check in explicit_assertion_checks)
            for status in ("SUCCESS", "FAILURE", "UNREACHABLE", "UNDETERMINED")
        }
        raise EvidenceNotEstablished(
            f"Kani did not establish an explicit assertion in harness {harness_identity!r}; "
            "a successful run without a successful harness assertion is vacuous for this intake. "
            f"Found {len(checks)} check(s): {len(explicit_assertion_checks)} harness "
            f"assertion check(s) ({status_counts['SUCCESS']} SUCCESS, "
            f"{status_counts['FAILURE']} FAILURE, {status_counts['UNREACHABLE']} UNREACHABLE, "
            f"{status_counts['UNDETERMINED']} UNDETERMINED), "
            f"{len(compiler_safety_checks)} compiler-safety check(s) under the harness "
            f"namespace, and {len(other_checks)} check(s) attributed to other functions or "
            "library code. Accepted: a SUCCESS check named "
            f"{harness_identity!r} + '.assertion.<n>' whose description is a Rust/Kani "
            "assertion -- assert!/assert_eq!/debug_assert! report 'assertion failed: <expr>' "
            "or a quoted custom message, and kani::assert(cond, \"msg\") reports the message "
            "verbatim. Not accepted: kani::assume (emits no assertion check), kani::cover "
            "(a '.cover.<n>' property), compiler safety checks (overflow, bounds, unwrap, "
            "explicit panic) which Kani also names '.assertion.<n>', and checks attributed "
            "to other functions or library code. Change: add "
            "kani::assert(<condition>, \"<why this proves the obligation>\") or "
            "assert!(<condition>)/assert_eq!(...) to the harness (inside a bounded loop is "
            "fine) so Kani reports a successful assertion check, then re-run."
        )

    check_count = len(checks)
    summary_matches = list(re.finditer(
        r"(?m)^\s*\*\* ([0-9]+) of ([0-9]+) failed"
        r"(?: \(([0-9]+) unreachable\))?\s*$",
        result_text,
    ))
    manual_matches = list(re.finditer(
        r"(?m)^Manual Harness Summary:\s*Complete - ([0-9]+) successfully verified "
        r"harnesses, ([0-9]+) failures, ([0-9]+) total\.\s*$",
        driver_output,
    ))
    if len(summary_matches) != 1 or len(manual_matches) != 1:
        if returncode != 0 or "VERIFICATION:- FAILED" in result_text:
            raise EvidenceNotEstablished(
                f"Kani 0.68 did not complete harness {harness_identity!r} successfully"
            )
        raise InvalidRecordInput("Kani 0.68 output is missing a complete success summary")
    summary_match = summary_matches[0]
    manual_match = manual_matches[0]
    summary_failed, summary_total = map(int, summary_match.groups()[:2])
    summary_unreachable = int(summary_match.group(3) or 0)
    succeeded_harnesses, failed_harnesses, total_harnesses = map(int, manual_match.groups())
    if summary_total != check_count:
        raise InvalidRecordInput(
            "Kani 0.68 aggregate check count does not match its per-check results"
        )
    actual_unreachable = sum(check.status == "UNREACHABLE" for check in checks)
    if summary_unreachable != actual_unreachable:
        raise InvalidRecordInput(
            "Kani 0.68 aggregate unreachable count does not match its per-check results"
        )
    if returncode != 0 or summary_failed != 0 or failed_harnesses != 0 or succeeded_harnesses != 1:
        raise EvidenceNotEstablished(
            f"Kani did not prove harness {harness_identity!r} (exit={returncode}, "
            f"failed_checks={summary_failed}, failed_harnesses={failed_harnesses})"
        )
    if total_harnesses != 1:
        raise InvalidRecordInput(
            f"Kani exact-harness run unexpectedly covered {total_harnesses} harnesses"
        )
    if result_text.count("VERIFICATION:- SUCCESSFUL") != 1:
        if "VERIFICATION:- FAILED" in result_text:
            raise EvidenceNotEstablished(
                f"Kani reported harness {harness_identity!r} as failed"
            )
        raise InvalidRecordInput("Kani 0.68 output has no unique successful verification verdict")
    return KaniResultSummary(
        checks=tuple(checks),
        successful_claim_assertions=successful_claim_assertions,
    )


def run_kani_codegen_metadata(
    crate_root: Path,
    toolchain: str,
    features: list[str],
    target_crate_names: set[str],
    manifest_harness: str,
) -> str:
    """Resolve the harness from Kani's compile-only metadata in an isolated target dir."""
    cargo = shutil.which("cargo")
    if cargo is None:
        raise InvalidRecordInput("cargo is unavailable; Ligature cannot resolve Kani harnesses")
    command = [
        cargo, f"+{toolchain}", "kani", "-Z", "unstable-options",
        "--manifest-path", str(crate_root / "Cargo.toml"), "--only-codegen",
    ]
    if "default" not in features:
        command.append("--no-default-features")
    explicit_features = [feature for feature in features if feature != "default"]
    if explicit_features:
        command.extend(["--features", ",".join(explicit_features)])

    with tempfile.TemporaryDirectory(prefix="ligature-kani-discovery-067-") as target_dir:
        target_root = Path(target_dir)
        command.extend(["--target-dir", str(target_root)])
        try:
            result = subprocess.run(
                command,
                cwd=crate_root,
                capture_output=True,
                text=True,
                timeout=KANI_TIMEOUT_SECONDS,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise EvidenceNotEstablished(
                f"Kani {KANI_VERSION} compile-only harness discovery timed out"
            ) from exc
        except OSError as exc:
            raise InvalidRecordInput(f"cannot discover Kani harnesses: {exc}") from exc
        output = (result.stdout or "") + (result.stderr or "")
        if result.returncode != 0:
            raise EvidenceNotEstablished(
                "Kani compile-only harness discovery failed before proof execution "
                f"(exit={result.returncode}): {output.strip()}"
            )

        metadata_files: list[tuple[str, str]] = []
        for metadata_path in sorted(target_root.rglob("*.kani-metadata.json")):
            if (
                metadata_path.is_symlink()
                or not metadata_path.is_file()
                or not _contains(target_root, metadata_path)
            ):
                raise InvalidRecordInput(
                    f"Kani compiler metadata path {metadata_path} is not a regular file"
                )
            try:
                metadata_text = metadata_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                raise InvalidRecordInput(
                    f"Kani compiler metadata {metadata_path.name!r} is not readable UTF-8: {exc}"
                ) from exc
            metadata_files.append((metadata_path.relative_to(target_root).as_posix(), metadata_text))
        if not metadata_files:
            raise InvalidRecordInput(
                "Kani 0.68 compile-only run produced no *.kani-metadata.json harness metadata"
            )
        return parse_kani_codegen_metadata(
            metadata_files, target_crate_names, manifest_harness
        )


def run_kani(crate_root: Path, manifest: dict, harness: str) -> KaniResultSummary:
    """Rerun one named harness with the manifest's Cargo config and Kani 0.68."""
    cargo = shutil.which("cargo")
    if cargo is None:
        raise InvalidRecordInput("cargo is unavailable; Ligature cannot rerun Kani safely")
    provenance = manifest.get("provenance")
    if not isinstance(provenance, dict):
        raise InvalidRecordInput("manifest has no provenance for the Kani invocation")
    toolchain = provenance.get("toolchain")
    target = provenance.get("target")
    features = provenance.get("features")
    if (
        not isinstance(toolchain, str)
        or not re.fullmatch(r"[A-Za-z0-9_.+-]+", toolchain)
        or not isinstance(target, str)
        or not re.fullmatch(r"[A-Za-z0-9_.+-]+", target)
        or not isinstance(features, list)
        or not all(isinstance(feature, str) and re.fullmatch(r"[A-Za-z0-9_+-]+", feature) for feature in features)
    ):
        raise InvalidRecordInput("manifest Kani toolchain, target, or features are malformed")

    base = [cargo, f"+{toolchain}", "kani"]
    try:
        version_result = subprocess.run(
            [*base, "--version"], cwd=crate_root, capture_output=True, text=True,
            timeout=30, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise InvalidRecordInput(f"cannot query the configured Kani version: {exc}") from exc
    version_output = (version_result.stdout or "") + (version_result.stderr or "")
    expected_version = verifier_pins.normalize_version("kani", KANI_VERSION)
    observed_version = verifier_pins.normalize_version("kani", version_output)
    if version_result.returncode != 0 or observed_version != expected_version:
        raise InvalidRecordInput(
            f"Kani intake supports only {KANI_VERSION}; configured toolchain reported "
            f"{version_output.strip()!r}"
        )

    rustc = shutil.which("rustc")
    if rustc is None:
        raise InvalidRecordInput("rustc is unavailable; Ligature cannot check Kani's target host")
    try:
        rustc_result = subprocess.run(
            [rustc, f"+{toolchain}", "-vV"], cwd=crate_root,
            capture_output=True, text=True, timeout=30, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise InvalidRecordInput(f"cannot inspect the manifest Rust toolchain: {exc}") from exc
    if rustc_result.returncode != 0:
        raise InvalidRecordInput(
            f"cannot inspect Rust toolchain {toolchain!r}: "
            f"{(rustc_result.stderr or rustc_result.stdout).strip()}"
        )
    host_match = re.search(r"(?m)^host: (\S+)$", rustc_result.stdout or "")
    if host_match is None or host_match.group(1) != target:
        observed_host = host_match.group(1) if host_match else "unknown"
        raise InvalidRecordInput(
            f"Kani 0.68 checks the Rust toolchain host, not a separate --target; "
            f"manifest target {target!r} does not match toolchain host {observed_host!r}"
        )

    metadata_command = [
        cargo, f"+{toolchain}", "metadata", "--format-version", "1", "--locked",
        "--manifest-path", str(crate_root / "Cargo.toml"),
    ]
    if "default" not in features:
        metadata_command.append("--no-default-features")
    explicit_features = [feature for feature in features if feature != "default"]
    if explicit_features:
        metadata_command.extend(["--features", ",".join(explicit_features)])
    try:
        metadata_result = subprocess.run(
            metadata_command, cwd=crate_root, capture_output=True, text=True,
            timeout=60, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise InvalidRecordInput(f"cannot validate locked Cargo inputs for Kani: {exc}") from exc
    if metadata_result.returncode != 0:
        detail = (metadata_result.stderr or metadata_result.stdout or "").strip()
        raise InvalidRecordInput(
            "Cargo metadata with --locked failed before Kani could run; resolve the manifest "
            f"and lockfile first ({detail})"
        )

    target_crate_names = cargo_target_crate_names(metadata_result.stdout or "", crate_root)
    harness_identity = run_kani_codegen_metadata(
        crate_root, toolchain, features, target_crate_names, harness
    )

    command = [
        *base,
        "-Z", "unstable-options",
        "--manifest-path", str(crate_root / "Cargo.toml"),
        "--harness", harness_identity,
        "--exact",
        "--output-format", "regular",
        "--output-into-files",
    ]
    if "default" not in features:
        command.append("--no-default-features")
    explicit_features = [feature for feature in features if feature != "default"]
    if explicit_features:
        command.extend(["--features", ",".join(explicit_features)])
    with tempfile.TemporaryDirectory(prefix="ligature-kani-067-") as target_dir:
        command.extend(["--target-dir", target_dir])
        try:
            result = subprocess.run(
                command,
                cwd=crate_root,
                capture_output=True,
                text=True,
                timeout=KANI_TIMEOUT_SECONDS,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise EvidenceNotEstablished(
                f"Kani {KANI_VERSION} timed out after {KANI_TIMEOUT_SECONDS}s for "
                f"{harness!r}; no complete proof result was produced"
            ) from exc
        except OSError as exc:
            raise InvalidRecordInput(f"cannot invoke Kani for {harness!r}: {exc}") from exc
        output = (result.stdout or "") + (result.stderr or "")
        result_path = Path(target_dir) / "result_output_dir" / harness_identity
        if result_path.is_symlink() or not result_path.is_file() or not _contains(Path(target_dir), result_path):
            if result.returncode != 0:
                raise EvidenceNotEstablished(
                    "Kani did not produce a per-harness result file for resolved identity "
                    f"{harness_identity!r} (manifest name {harness!r})"
                )
            raise InvalidRecordInput(
                f"Kani 0.68 did not write the expected per-harness result file "
                f"result_output_dir/{harness_identity}"
            )
        try:
            result_text = result_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise InvalidRecordInput(
                f"Kani per-harness result {result_path.name!r} is not readable UTF-8: {exc}"
            ) from exc
    return parse_kani_result(result_text, output, result.returncode, harness_identity)


def read_kani_result(
    workspace: Path,
    crate_root: Path,
    manifest: dict,
    obligation_id: str,
    harness: str,
    expected_source_hash: str | None = None,
    expected_harness_hash: str | None = None,
    expected_result_summary: str | None = None,
    revalidate: bool = True,
) -> Certificate:
    """Read a recorded Kani result, optionally rerunning Kani 0.68.

    The status surface can request revalidate=False: in that mode the
    current source and harness hashes are checked, and the previously
    validated result summary is reported as recorded evidence without
    spawning Cargo/Kani. Assurance commands retain the default fresh run.
    """
    source_hash, _mtime, _newest = rust_source_snapshot(workspace, manifest)
    harness_path, harness_hash = kani_harness_source(workspace, crate_root, manifest, harness)
    if expected_harness_hash is not None and harness_hash != expected_harness_hash:
        raise EvidenceNotEstablished(
            f"Kani harness {harness!r} changed after assurance was recorded for "
            f"{obligation_id}; re-run Kani and record assurance again"
        )
    if expected_source_hash is not None and source_hash != expected_source_hash:
        raise EvidenceNotEstablished(
            f"Rust source snapshot changed after Kani assurance was recorded for "
            f"{obligation_id}; re-run Kani and record assurance again"
        )
    if not revalidate:
        if not isinstance(expected_result_summary, str) or not expected_result_summary:
            raise EvidenceNotEstablished(
                f"Kani assurance for {obligation_id} has no recorded result summary; "
                "use status --revalidate or re-record the assurance"
            )
        try:
            summary = json.loads(expected_result_summary)
        except json.JSONDecodeError as exc:
            raise InvalidRecordInput(
                f"recorded Kani result summary for {obligation_id} is malformed JSON"
            ) from exc
        assertions = summary.get("successful_claim_assertions") if isinstance(summary, dict) else None
        unreachable = summary.get("unreachable_checks") if isinstance(summary, dict) else None
        total = summary.get("total_checks") if isinstance(summary, dict) else None
        successful = summary.get("successful_checks") if isinstance(summary, dict) else None
        if (
            not isinstance(total, int) or isinstance(total, bool) or total < 1
            or not isinstance(successful, int) or isinstance(successful, bool)
            or successful < 1 or successful > total
            or not isinstance(assertions, list) or not assertions
            or not all(
                isinstance(name, str)
                and re.fullmatch(
                    rf"(?:[A-Za-z0-9_]+::)*{re.escape(harness)}\.assertion\.[0-9]+",
                    name,
                ) is not None
                for name in assertions
            )
            or len(assertions) != len(set(assertions))
            or not isinstance(unreachable, list)
            or not all(
                isinstance(item, dict)
                and isinstance(item.get("check"), str)
                and isinstance(item.get("description"), str)
                for item in unreachable
            )
            or total != successful + len(unreachable)
        ):
            raise InvalidRecordInput(
                f"recorded Kani result summary for {obligation_id} has an invalid shape"
            )
        return Certificate(
            path=harness_path,
            relative=kani_target(workspace, crate_root, harness),
            proved=successful,
            goal_count=total,
            evidence_format="kani-0.68-recorded-run",
            verifier_version=KANI_VERSION,
            source_hash=source_hash,
            harness_hash=harness_hash,
            kani_result_summary=expected_result_summary,
        )
    print(
        f"[ligature] Kani {KANI_VERSION}: revalidating {obligation_id} "
        f"with harness {harness!r}",
        file=sys.stderr,
        flush=True,
    )
    result_summary = run_kani(crate_root, manifest, harness)
    final_source_hash, _mtime, _newest = rust_source_snapshot(workspace, manifest)
    _final_harness_path, final_harness_hash = kani_harness_source(
        workspace, crate_root, manifest, harness
    )
    if final_source_hash != source_hash or final_harness_hash != harness_hash:
        raise EvidenceNotEstablished(
            f"Rust source or Kani harness changed while verifying {obligation_id}; "
            "rerun Kani and record assurance again"
        )
    recorded_summary = result_summary.as_scope_value()
    if (
        expected_result_summary is None
        and (expected_source_hash is not None or expected_harness_hash is not None)
        and result_summary.unreachable_checks
    ):
        raise EvidenceNotEstablished(
            f"Kani rerun for {obligation_id} contains unreachable checks but the recorded "
            "assurance has no `kani_result_summary` to preserve them; re-record the result"
        )
    if expected_result_summary is not None and recorded_summary != expected_result_summary:
        raise EvidenceNotEstablished(
            f"Kani check summary changed after assurance was recorded for {obligation_id}; "
            "re-run Kani and record assurance again"
        )
    return Certificate(
        path=harness_path,
        relative=kani_target(workspace, crate_root, harness),
        proved=result_summary.successful_checks,
        goal_count=len(result_summary.checks),
        evidence_format="kani-0.68-run",
        verifier_version=KANI_VERSION,
        source_hash=source_hash,
        harness_hash=harness_hash,
        kani_result_summary=recorded_summary,
    )


def read_certificate(path: Path, workspace: Path, obligation_id: str) -> Certificate:
    """Read one certificate and decide what it establishes.

    Three refusals, in order: the certificate is stale (the Coma program
    it certifies was regenerated after it), it is not readable as a
    why3find certificate at all, or it is readable and does NOT establish
    the obligation (a stuck subgoal, or no proved goal). Nothing here ever
    returns a partially-proved certificate as if it were a complete one."""
    relative = _relative(path, workspace)
    coma = _coma_path_for_certificate(path)
    if coma is not None and coma.is_file() and coma.stat().st_mtime > path.stat().st_mtime:
        raise EvidenceNotEstablished(
            f"{relative} is older than the Coma program it certifies "
            f"({_relative(coma, workspace)}) -- the certificate does not describe what is on "
            "disk; re-run the verifier so the certificate is regenerated"
        )
    try:
        data = json.loads(path.read_text())
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise InvalidRecordInput(f"{relative} is not readable JSON: {e}") from e
    proofs = data.get("proofs") if isinstance(data, dict) else None
    if not isinstance(proofs, dict) or not proofs:
        raise InvalidRecordInput(
            f"{relative} carries no `proofs` -- this is not a why3find proof certificate"
        )

    counter = {"proved": 0, "goals": 0}
    stuck: list[str] = []

    def walk(node: object, goal: str) -> None:
        if node is None:
            # why3find stores an incomplete/stuck subgoal as null: "the
            # goal is marked stuck and all its parent goals are marked
            # incomplete" (why3find README, proof-search failure).
            stuck.append(goal)
            counter["goals"] += 1
            return
        if not isinstance(node, dict):
            raise InvalidRecordInput(
                f"{relative}: goal {goal} has an unrecognized certificate node "
                f"({type(node).__name__}) -- this reader refuses a shape it cannot vouch for"
            )
        if isinstance(node.get("prover"), str):
            counter["proved"] += 1
            counter["goals"] += 1
            return
        children = node.get("children")
        if not isinstance(children, list):
            raise InvalidRecordInput(
                f"{relative}: goal {goal} has neither a prover result nor tactic children -- "
                "this reader refuses a certificate shape it cannot vouch for"
            )
        # A tactic node is not a terminal outcome: its children are, so it
        # is not counted -- `goals` is the number of terminals, proved or
        # stuck, never a sum double-counting the tree's shape.
        for index, child in enumerate(children):
            walk(child, f"{goal}#{index}")

    for module, goals in proofs.items():
        if not isinstance(goals, dict):
            raise InvalidRecordInput(
                f"{relative}: section {module!r} is not a goal map -- this reader refuses a "
                "certificate shape it cannot vouch for"
            )
        for goal, node in goals.items():
            walk(node, f"{module}.{goal}")

    goal_count = counter["goals"]
    if stuck:
        shown = ", ".join(stuck[:5])
        more = f" (+{len(stuck) - 5} more)" if len(stuck) > 5 else ""
        raise EvidenceNotEstablished(
            f"{relative} does not establish {obligation_id}: {len(stuck)} of {goal_count} "
            f"subgoal(s) are stuck/incomplete -- {shown}{more}. Re-run the verifier; a "
            "certificate with an incomplete subgoal is not an achieved record"
        )
    if counter["proved"] == 0:
        raise EvidenceNotEstablished(
            f"{relative} proves no goal at all, so it establishes nothing for {obligation_id}"
        )
    return Certificate(
        path=path, relative=relative, proved=counter["proved"], goal_count=goal_count
    )


def _decode_verus_json_documents(raw: bytes, relative: str) -> list[dict]:
    """Decode the JSON document stream Verus can write to ``--output-json``.

    ``cargo verus verify -- --output-json`` can emit several concatenated
    JSON documents in one file: the toolchain/vstd pass first, the crate
    result last. Each document is parsed on its own instead of calling
    ``json.loads`` on the whole file, which rejects the second document with
    ``Extra data``.
    """
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise InvalidRecordInput(
            f"{relative} is not a readable Verus `--output-json` result: {exc}"
        ) from exc
    decoder = json.JSONDecoder()
    documents: list[dict] = []
    index = 0
    while True:
        while index < len(text) and text[index] in " \t\r\n":
            index += 1
        if index >= len(text):
            break
        try:
            document, index = decoder.raw_decode(text, index)
        except json.JSONDecodeError as exc:
            raise InvalidRecordInput(
                f"{relative} is not a readable Verus `--output-json` result: {exc}"
            ) from exc
        if not isinstance(document, dict):
            raise InvalidRecordInput(
                f"{relative} contains a JSON value that is not a Verus JSON object"
            )
        documents.append(document)
    if not documents:
        raise InvalidRecordInput(
            f"{relative} is not a readable Verus `--output-json` result: the file is empty"
        )
    return documents


def _verus_version_from_document(document: dict) -> str | None:
    """Return the release a Verus JSON document names, if any.

    Official ``verus --output-json`` / ``cargo verus verify -- --output-json``
    output carries the release in a top-level ``verus`` object
    (``{profile, version, platform, toolchain, commit}``); older shapes used
    ``verus-build`` or flat keys.
    """
    for key in ("verus", "verus-build"):
        build = document.get(key)
        candidate = build.get("version") if isinstance(build, dict) else None
        if isinstance(candidate, str) and candidate:
            return candidate
    candidate = document.get("verus-version") or document.get("version")
    if isinstance(candidate, str) and candidate:
        return candidate
    times = document.get("times-ms")
    timing_build = times.get("verus-build") if isinstance(times, dict) else None
    candidate = timing_build.get("version") if isinstance(timing_build, dict) else None
    if isinstance(candidate, str) and candidate:
        return candidate
    return None


def read_verus_function_result(
    path: Path,
    workspace: Path,
    obligation_id: str,
    function: str,
    source_hash: str | None = None,
    binary_sha256: str | None = None,
) -> Certificate:
    """Read Verus's official JSON and bind one obligation to one function.

    The result may be a stream of concatenated JSON documents (the official
    ``cargo verus verify -- --output-json`` shape); the last document that
    carries both ``verification-results`` and ``func-details`` is the crate
    result. That document must describe a successful whole-crate run. The
    per-function entry must contain the obligation's exact Ligature
    ``proof_note`` in ``obligation_proof_notes`` and must not list it among
    ``failed_proof_notes``. Verus's documented ``func-details`` format
    exposes proof notes per function; the note is the stable bridge between
    a Ligature guarantee and the specific Verus proof obligation.
    """
    relative = _relative(path, workspace)
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise InvalidRecordInput(
            f"{relative} is not a readable Verus `--output-json` result: {exc}"
        ) from exc
    documents = _decode_verus_json_documents(raw, relative)
    crate_index = None
    for index in range(len(documents) - 1, -1, -1):
        document = documents[index]
        if isinstance(document.get("verification-results"), dict) and isinstance(
            document.get("func-details"), dict
        ):
            crate_index = index
            break
    if crate_index is None:
        raise InvalidRecordInput(
            f"{relative} has no Verus crate result: no JSON document in it carries both "
            "`verification-results` and `func-details`; expected official Verus "
            "`--output-json` output (re-run the supported Verus release with "
            "`--output-json`)"
        )
    data = documents[crate_index]

    verification = data["verification-results"]
    if verification.get("is-verifying-entire-crate") is not True:
        raise EvidenceNotEstablished(
            f"{relative} is not a whole-crate Verus run -- a function-filtered or partial "
            "result cannot establish a work-package guarantee"
        )
    if verification.get("success") is not True:
        raise EvidenceNotEstablished(
            f"{relative} does not report whole-crate Verus success "
            f"(success={verification.get('success')!r}, errors={verification.get('errors')!r})"
        )
    errors = verification.get("errors")
    verified = verification.get("verified")
    if (
        type(errors) is not int
        or type(verified) is not int
        or verified < 0
    ):
        raise InvalidRecordInput(
            f"{relative} has malformed whole-crate verification counts"
        )
    if errors != 0:
        raise EvidenceNotEstablished(
            f"{relative} reports Verus errors={errors}; a successful whole-crate result "
            "must have zero errors"
        )
    # Take the release from the crate document. When it omits the `verus`
    # object, an earlier document in the same stream (the toolchain/vstd
    # pass) names the same release.
    version = _verus_version_from_document(data)
    if version is None:
        for earlier in reversed(documents[:crate_index]):
            version = _verus_version_from_document(earlier)
            if version is not None:
                break

    function_details = data["func-details"]
    details = function_details.get(function)
    if not isinstance(details, dict):
        raise EvidenceNotEstablished(
            f"{relative} has no per-function result for {function!r}; use the exact function "
            "key printed in Verus's `func-details` JSON"
        )
    proved_notes = details.get("obligation_proof_notes")
    failed_notes = details.get("failed_proof_notes")
    if not isinstance(proved_notes, list) or not all(isinstance(note, str) for note in proved_notes):
        raise InvalidRecordInput(
            f"{relative} has malformed `obligation_proof_notes` for {function!r}"
        )
    if not isinstance(failed_notes, list) or not all(isinstance(note, str) for note in failed_notes):
        raise InvalidRecordInput(
            f"{relative} has malformed `failed_proof_notes` for {function!r}"
        )

    required_note = f"{VERUS_NOTE_PREFIX}{obligation_id}"
    if required_note in failed_notes:
        raise EvidenceNotEstablished(
            f"{relative} reports {required_note!r} as a failed proof note in {function!r}"
        )
    if required_note not in proved_notes:
        raise EvidenceNotEstablished(
            f"{relative} does not bind {function!r} to {obligation_id}: expected the exact "
            f"Verus proof note {required_note!r} in `obligation_proof_notes`"
        )
    target = verus_target(workspace, path, function)
    return Certificate(
        path=path,
        relative=target,
        proved=1,
        goal_count=1,
        evidence_format="verus-json",
        content_hash="sha256:" + hashlib.sha256(raw).hexdigest(),
        verifier_version=version,
        source_hash=source_hash,
        verus_binary_sha256=binary_sha256,
    )


def read_proof_target(
    workspace: Path,
    target: str,
    obligation_id: str,
    expected_verus_hash: str | None = None,
    expected_harness: str | None = None,
    expected_verus_version: str | None = None,
    expected_verifier_version: str | None = None,
    expected_verus_source_hash: str | None = None,
    expected_verus_binary_hash: str | None = None,
    expected_kani_source_hash: str | None = None,
    expected_kani_harness_hash: str | None = None,
    expected_kani_version: str | None = None,
    expected_kani_result_summary: str | None = None,
    source_manifest: dict | None = None,
    revalidate_kani: bool = True,
) -> Certificate:
    """Re-open one stored target, dispatching by its explicit evidence kind."""
    if target.startswith(VERUS_TARGET_PREFIX):
        if expected_harness not in (None, "verus"):
            raise InvalidRecordInput(
                f"{target!r} is Verus JSON evidence but the achieved record names "
                f"harness {expected_harness!r}"
            )
        path_spec, function = parse_verus_target(target)
        path = verus_json_path_for(workspace, path_spec)
        if source_manifest is None:
            raise InvalidRecordInput(
                f"{target!r} has no manifest source scope; G14 cannot confirm the Verus result "
                "still matches the Rust sources"
            )
        source_snapshot = rust_source_snapshot(workspace, source_manifest)
        require_fresh_verus_json(path, workspace, source_snapshot)
        certificate = read_verus_function_result(
            path, workspace, obligation_id, function, source_hash=source_snapshot[0]
        )
        if expected_verus_hash is None:
            raise InvalidRecordInput(
                f"{target!r} has no recorded Verus output hash; the evidence cannot be matched "
                "to the result G14 re-opened"
            )
        if expected_verus_hash is not None and certificate.content_hash != expected_verus_hash:
            raise EvidenceNotEstablished(
                f"{_relative(path, workspace)} changed after the Verus evidence was recorded "
                f"for {obligation_id} -- expected {expected_verus_hash}, found "
                f"{certificate.content_hash}; re-run Verus and record assurance again"
            )
        if expected_verus_version is not None and certificate.verifier_version != expected_verus_version:
            raise EvidenceNotEstablished(
                f"{_relative(path, workspace)} reports Verus version "
                f"{certificate.verifier_version!r}, not the recorded "
                f"{expected_verus_version!r}"
            )
        if expected_verifier_version is not None:
            actual = verifier_pins.normalize_version("verus", certificate.verifier_version)
            if actual != expected_verifier_version:
                raise EvidenceNotEstablished(
                    f"{_relative(path, workspace)} reports Verus version {actual!r}, not the "
                    f"recorded supported version {expected_verifier_version!r}"
                )
        if expected_verus_binary_hash is not None:
            current_binary_hash = _local_verus_binary_hash(workspace)
            if current_binary_hash is None:
                raise EvidenceNotEstablished(
                    f"{obligation_id} recorded Verus binary hash "
                    f"{expected_verus_binary_hash!r}, but no Verus executable is resolvable in "
                    "this workspace; re-run Verus and record assurance again"
                )
            if current_binary_hash != expected_verus_binary_hash:
                raise EvidenceNotEstablished(
                    f"the resolved Verus executable changed after the Verus evidence was "
                    f"recorded for {obligation_id} -- expected {expected_verus_binary_hash}, "
                    f"found {current_binary_hash}; re-run Verus and record assurance again"
                )
        if expected_verus_source_hash is None:
            raise InvalidRecordInput(
                f"{target!r} has no recorded Verus source hash; G14 cannot confirm the result "
                "still matches the Rust sources"
            )
        if certificate.source_hash != expected_verus_source_hash:
            raise EvidenceNotEstablished(
                f"Rust source files covered by the manifest changed after Verus evidence was "
                f"recorded for {obligation_id} -- expected {expected_verus_source_hash}, found "
                f"{certificate.source_hash}; re-run Verus and record assurance again"
            )
        return certificate
    if target.startswith(KANI_TARGET_PREFIX):
        if not isinstance(expected_harness, str) or not expected_harness.startswith("kani_"):
            raise InvalidRecordInput(
                f"{target!r} is Kani-run evidence but the achieved record does not name a "
                "manifest Kani harness"
            )
        crate_spec, harness = parse_kani_target(target)
        if harness != expected_harness:
            raise EvidenceNotEstablished(
                f"Kani target harness {harness!r} does not match the manifest harness "
                f"{expected_harness!r} for {obligation_id}"
            )
        if source_manifest is None:
            raise InvalidRecordInput(
                f"{target!r} has no manifest source scope; G14 cannot rerun Kani against the "
                "current work-package inputs"
            )
        if expected_kani_source_hash is None or expected_kani_harness_hash is None:
            raise InvalidRecordInput(
                f"{target!r} has no recorded Rust-source and harness hashes; G14 cannot bind "
                "the Kani rerun to the evidence that was recorded"
            )
        if expected_kani_version != KANI_VERSION:
            raise InvalidRecordInput(
                f"{target!r} does not record the supported Kani version {KANI_VERSION!r}"
            )
        if expected_verifier_version is not None and (
            verifier_pins.normalize_version("kani", expected_kani_version)
            != expected_verifier_version
        ):
            # Cross-checks the two stamps one record carries: scope.kani_version
            # and scope.verifier_version (a stale or tampered value is refused).
            raise InvalidRecordInput(
                f"{target!r} records Kani version {expected_verifier_version!r}, which does "
                f"not match the supported pin {KANI_VERSION!r}"
            )
        crate_root = kani_crate_root(workspace, crate_spec)
        return read_kani_result(
            workspace,
            crate_root,
            source_manifest,
            obligation_id,
            harness,
            expected_source_hash=expected_kani_source_hash,
            expected_harness_hash=expected_kani_harness_hash,
            expected_result_summary=expected_kani_result_summary,
            revalidate=revalidate_kani,
        )
    if expected_harness is not None and verifier_for_manifest_harness(expected_harness) == "kani":
        raise InvalidRecordInput(
            f"{target!r} is not a Kani rerun target but the achieved record names Kani harness "
            f"{expected_harness!r}"
        )
    if expected_harness == "verus":
        raise InvalidRecordInput(
            f"{target!r} is a why3find certificate but the achieved record names harness 'verus'"
        )
    if expected_verus_hash is not None:
        raise InvalidRecordInput(
            "a Verus output hash was recorded for a non-Verus proof target"
        )
    if expected_verus_source_hash is not None:
        raise InvalidRecordInput("a Verus source hash was recorded for a non-Verus proof target")
    if expected_verus_binary_hash is not None:
        raise InvalidRecordInput("a Verus binary hash was recorded for a non-Verus proof target")
    if any(value is not None for value in (
        expected_kani_source_hash,
        expected_kani_harness_hash,
        expected_kani_version,
        expected_kani_result_summary,
    )):
        raise InvalidRecordInput("Kani source or harness scope was recorded for non-Kani evidence")
    path = certificate_path_for(workspace, target, obligation_id)
    return read_certificate(path, workspace, obligation_id)


def require_supported_verifier_version(
    workspace: Path,
    descriptor: dict | None,
    verifier: str,
    certificates: list[Certificate],
) -> str | None:
    """Refuse evidence whose recorded verifier version is not a supported pin.

    ``why3find`` certificates do not carry cargo-creusot's version, so a
    Creusot certificate legitimately has nothing to compare; Verus and Kani
    evidence does carry one, and a missing Verus version is a refusal (an
    exact supported pin cannot be established), not a silent pass.
    """
    observed = {
        certificate.verifier_version
        for certificate in certificates
        if certificate.verifier_version
    }
    if not observed:
        if verifier == "verus":
            raise EvidenceNotEstablished(
                "the Verus evidence records no verifier version (looked for "
                "`verus.version` in the JSON document that carries "
                "`verification-results` and `func-details`, and in every earlier document, "
                "plus legacy `verus-build.version`, `verus-version`, `version` and "
                "`times-ms.verus-build.version`); an exact supported Verus pin cannot be "
                "established -- re-run the supported Verus release with `--output-json` "
                "and record assurance again"
            )
        return None
    normalized: set[str] = set()
    for raw in sorted(observed):
        try:
            version, problem = verifier_pins.check_evidence_version(
                verifier, raw, workspace, descriptor
            )
        except verifier_matrix.MatrixError as exc:
            raise InvalidRecordInput(
                f"cannot read the verifier compatibility matrix: {exc}"
            ) from exc
        if problem is not None:
            raise EvidenceNotEstablished(problem.message)
        if version is not None:
            normalized.add(version)
    if len(normalized) != 1:
        raise InvalidRecordInput(
            f"the {verifier} evidence records more than one verifier version "
            f"({sorted(normalized)}); one assurance record cannot name several pins"
        )
    return next(iter(normalized))


def _record_for(
    guarantee: dict,
    certificates: list[Certificate],
    provenance: dict,
    *,
    verus_input_domain: str | None = None,
    verus_input_domain_declared_by: str | None = None,
) -> tuple[dict, str]:
    """The achieved record for one provided guarantee, every field derived
    (see this module's docstring), with `config` taken from the manifest's
    own provenance block: a work package declares how it was built there,
    and a record's config must describe the run that produced the proof.

    Raises InvalidRecordInput when the manifest's own declaration says
    such a record could never satisfy it (a harness with no reader, an
    evidence kind the guarantee does not accept, a claim it does not
    require)."""
    obligation_id = guarantee["obligation_id"]
    harness = guarantee["harness"]
    verifier = verifier_for_manifest_harness(harness)
    required = guarantee["required_assurance"]
    if verifier not in SUPPORTED_HARNESSES:
        raise InvalidRecordInput(
            f"{obligation_id}: harness {harness!r} has no proof-certificate reader or Kani runner here "
            "(supported verifiers: creusot, verus, and exact `kani_...` harnesses) -- "
            "an evidence kind must be derived from evidence actually checked, never asserted "
            "from a name"
        )
    if verifier == "kani" and not harness.startswith("kani_"):
        raise InvalidRecordInput(
            f"{obligation_id}: harness {harness!r} has no proof-certificate reader or exact "
            "named Kani runner; Kani intake requires the manifest's `kani_...` function name"
        )
    expected_format = {
        "creusot": "why3find",
        "verus": "verus-json",
        "kani": "kani-0.68-run",
    }[verifier]
    if not certificates or any(certificate.evidence_format != expected_format for certificate in certificates):
        raise InvalidRecordInput(
            f"{obligation_id}: manifest harness {harness!r} requires {expected_format} evidence; "
            "the supplied proof input uses another verifier format"
        )
    evidence_kind = EVIDENCE_KIND_BY_VERIFIER[verifier]
    accepted = required.get("accepted_evidence_kinds") or []
    if evidence_kind not in accepted:
        raise InvalidRecordInput(
            f"{obligation_id}: required_assurance.accepted_evidence_kinds {accepted!r} does not "
            f"accept {evidence_kind!r}, which is what this certificate is -- recording it would "
            "produce a record satisfies() rejects"
        )
    required_claims = required.get("required_claims") or []
    claim_kind = CLAIM_KIND
    if verifier == "kani":
        if len(required_claims) != 1 or required_claims[0] not in (
            "callee-precondition-established", "postcondition-holds"
        ):
            raise InvalidRecordInput(
                f"{obligation_id}: Kani intake needs exactly one supported manifest claim; "
                f"found {required_claims!r}"
            )
        claim_kind = required_claims[0]
    elif CLAIM_KIND not in required_claims:
        raise InvalidRecordInput(
            f"{obligation_id}: required_assurance.required_claims {required_claims!r} does not "
            f"require {CLAIM_KIND!r}, so a proven postcondition is not what this guarantee asks "
            "for"
        )
    scope = {"proof_targets": ",".join(sorted({c.relative for c in certificates}))}
    # chainlink #245: stamp the exact supported version the evidence reports.
    # Optional/additive: why3find certificates carry no cargo-creusot
    # version, so a Creusot record legitimately has no generic field.
    evidence_versions = {
        verifier_pins.normalize_version(verifier, certificate.verifier_version)
        for certificate in certificates
        if certificate.verifier_version
    }
    evidence_versions.discard(None)
    if len(evidence_versions) == 1:
        scope["verifier_version"] = next(iter(evidence_versions))
    if verifier == "creusot":
        # A why3find certificate is a full proof of the source contract, so
        # the verified input domain is the contract's whole domain -- recorded
        # as the verifier-derived universal scope, never as a copy of the
        # requirement's own minimum_scope.input_domain (chainlink #163).
        # satisfies() is the one relation that reads it.
        scope["input_domain"] = UNIVERSAL_SCOPE_VALUE
    elif verifier == "verus":
        hashes = {certificate.content_hash for certificate in certificates}
        source_hashes = {certificate.source_hash for certificate in certificates}
        versions = {
            certificate.verifier_version
            for certificate in certificates
            if certificate.verifier_version
        }
        if len(hashes) != 1 or None in hashes:
            raise InvalidRecordInput(
                f"{obligation_id}: Verus functions must resolve from one unchanged JSON result file"
            )
        if len(source_hashes) != 1 or None in source_hashes:
            raise InvalidRecordInput(
                f"{obligation_id}: Verus source inputs could not be bound to the result"
            )
        scope["verus_output_sha256"] = next(iter(hashes))
        scope["verus_source_sha256"] = next(iter(source_hashes))
        if len(versions) == 1:
            scope["verus_version"] = next(iter(versions))
        binary_hashes = {
            certificate.verus_binary_sha256
            for certificate in certificates
            if certificate.verus_binary_sha256
        }
        if len(binary_hashes) == 1:
            scope["verus_binary_sha256"] = next(iter(binary_hashes))
        if verus_input_domain is not None:
            # chainlink #246: the pinned Verus JSON exposes no `requires`
            # clause, so the proof's input domain is an explicit, reviewed
            # declaration. It is recorded verbatim, never copied from the
            # requirement; satisfies() still refuses a mismatch.
            # chainlink #248: record who declared it and a hash of the
            # declared text, so the claim is auditable and can be labelled
            # "declared" rather than mistaken for machine-derived evidence.
            if not verus_input_domain_declared_by:
                raise InvalidRecordInput(
                    f"{obligation_id}: a declared Verus input domain needs the human "
                    "identity that declared it (--verus-input-domain-declared-by)"
                )
            scope["input_domain"] = verus_input_domain
            scope["input_domain_provenance"] = "declared"
            scope["input_domain_declared_by"] = verus_input_domain_declared_by
            scope["input_domain_sha256"] = (
                "sha256:" + hashlib.sha256(verus_input_domain.encode("utf-8")).hexdigest()
            )
    elif verifier == "kani":
        if len(certificates) != 1:
            raise InvalidRecordInput(
                f"{obligation_id}: Kani records bind one manifest obligation to exactly one "
                "named harness per invocation"
            )
        certificate = certificates[0]
        if not certificate.source_hash or not certificate.harness_hash:
            raise InvalidRecordInput(
                f"{obligation_id}: Kani source and harness hashes are required"
            )
        scope["input_domain"] = f"the bounded model encoded by Kani harness {harness}"
        scope["kani_source_sha256"] = certificate.source_hash
        scope["kani_harness_sha256"] = certificate.harness_hash
        scope["kani_version"] = certificate.verifier_version or KANI_VERSION
        if not certificate.kani_result_summary:
            raise InvalidRecordInput(
                f"{obligation_id}: Kani result summary is required for a reviewable record"
            )
        scope["kani_result_summary"] = certificate.kani_result_summary
    record = {
        "schema_version": "1.0",
        "claim": {"kind": claim_kind, "result": "pass"},
        "evidence": {
            "kind": evidence_kind,
            "verifier": verifier,
            "harness": harness,
            "scope": scope,
        },
        "trust": {"assumptions": []},
        "support": {"status": "supported"},
        "config": {
            "toolchain": provenance["toolchain"],
            "target": provenance["target"],
            "features": list(provenance["features"]),
        },
    }
    return record, evidence_kind


def _empty_report(work_package: str) -> dict:
    return {
        "schema_version": "1.0",
        "work_package": work_package,
        "obligation_records": [],
        "bridge_records": [],
    }


def _existing_report(
    workspace: Path, report_path: Path, work_package: str
) -> tuple[dict, str]:
    """What the manifest's report.emit path currently holds, classified:
    absent, this work package's own assurance report (updated in place),
    a generated feature ledger (replaced, with the caller warned), or
    content this command must not destroy (refused)."""
    relative = _relative(report_path, workspace)
    if not report_path.exists():
        return _empty_report(work_package), "absent"
    if not report_path.is_file():
        raise InvalidRecordInput(f"report.emit path is not a file: {relative}")
    try:
        data = json.loads(report_path.read_text())
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise InvalidRecordInput(
            f"report.emit path ({relative}) holds unreadable JSON: {e} -- refusing to replace a "
            "file this command cannot describe"
        ) from e
    if not list(load_assurance_report_validator().iter_errors(data)):
        if data["work_package"] != work_package:
            raise InvalidRecordInput(
                f"report.emit path ({relative}) holds an assurance report for work package "
                f"{data['work_package']!r}, not {work_package!r} -- one path cannot answer for "
                "two work packages"
            )
        return data, "assurance-report"
    if not list(load_feature_ledger_validator().iter_errors(data)):
        return _empty_report(work_package), "feature-ledger"
    raise InvalidRecordInput(
        f"report.emit path ({relative}) holds content that is neither an assurance report nor a "
        "feature ledger -- refusing to replace it; move the manifest's report.emit to a free "
        "ci/results/*.json path"
    )


def _bridge_records_for(workspace: Path, manifest: dict, base: dict) -> list[dict]:
    """`bridge_records` for the assembled report: whatever the existing
    report already carried (preserved, never re-derived from nothing),
    plus this manifest's own required preconditions for which
    `gate_g9.bridge_records_for()` has a check on record -- plan.md §8.3's
    honest direction, so the bridge half of the report keeps coming from
    the checks that ran rather than from this command's author."""
    entries = list(base.get("bridge_records") or [])
    seen = {entry.get("bridge_id") for entry in entries if isinstance(entry, dict)}
    required = manifest["definition_of_done"]["required_preconditions_to_establish"]
    if not required:
        return entries
    from gate_g9 import (
        bridge_records_for,  # local import: the report's bridge half only
    )

    available = {entry["bridge_id"]: entry for entry in bridge_records_for(workspace)}
    for entry in required:
        bridge_id = entry["bridge_id"]
        if bridge_id in seen or bridge_id not in available:
            continue
        entries.append({"bridge_id": bridge_id, "record": available[bridge_id]["record"]})
        seen.add(bridge_id)
    return entries


def _bridge_only_records(
    workspace: Path, manifest: dict, descriptor_path: Path | None = None
) -> list[dict]:
    """Build the entire report payload for a bridge-only work package.

    The report may only copy current verifier records after G9 has
    independently accepted the generated bridge harnesses and their
    results. The package manifest remains the authority for membership:
    unrelated workspace bridge records are never added to this report.
    """
    required = manifest["definition_of_done"]["required_preconditions_to_establish"]
    descriptor_path = descriptor_path or (workspace / "project-descriptor.json")
    if descriptor_path.is_symlink() or not descriptor_path.is_file():
        raise InvalidRecordInput(
            "bridge-only assurance requires a regular project-descriptor.json so G9 can "
            "validate the recorded bridge checks"
        )
    from gate_g9 import bridge_records_for
    from gate_g9 import gate_workspace as gate_g9_workspace
    from project_descriptor import ProjectDescriptorError, load_project_descriptor

    try:
        descriptor = load_project_descriptor(descriptor_path)
    except ProjectDescriptorError as exc:
        raise InvalidRecordInput(f"cannot load project descriptor for G9: {exc}") from exc
    findings, discovered = gate_g9_workspace(workspace, descriptor)

    if findings:
        detail = "; ".join(str(finding) for finding in findings[:5])
        if len(findings) > 5:
            detail += f"; and {len(findings) - 5} more finding(s)"
        raise EvidenceNotEstablished(
            f"G9 has not validated the workspace bridge records; refusing bridge-only report: {detail}"
        )
    if discovered == 0:
        raise EvidenceNotEstablished("G9 discovered no promoted bridges to validate")

    available = {entry["bridge_id"]: entry for entry in bridge_records_for(workspace)}
    result: list[dict] = []
    seen: set[str] = set()
    for requirement in required:
        bridge_id = requirement["bridge_id"]
        if bridge_id in seen:
            raise InvalidRecordInput(
                f"bridge-only manifest repeats required bridge {bridge_id!r}"
            )
        seen.add(bridge_id)
        entry = available.get(bridge_id)
        if entry is None:
            raise EvidenceNotEstablished(
                f"G9 has no current passing bridge record for required bridge {bridge_id!r}"
            )
        record = entry.get("record")
        errors = list(load_achieved_validator().iter_errors(record))
        if errors:
            raise EvidenceNotEstablished(
                f"G9 bridge record for {bridge_id!r} is not a valid achieved record: "
                f"{errors[0].message}"
            )
        if (
            record.get("claim", {}).get("kind") != "callee-precondition-established"
            or record.get("claim", {}).get("result") != "pass"
        ):
            raise EvidenceNotEstablished(
                f"G9 bridge record for {bridge_id!r} does not establish a passing callee precondition"
            )
        assurance_result = satisfies(
            requirement["required_assurance"], record, {"bridge_id": bridge_id}
        )
        if not assurance_result:
            raise EvidenceNotEstablished(
                f"G9 bridge record for {bridge_id!r} does not satisfy the manifest: "
                + "; ".join(assurance_result.reasons)
            )
        result.append({"bridge_id": bridge_id, "record": record})
    return result


def record_assurance(
    workspace: Path,
    target: str,
    proof_specs: list[str],
    verus_json: str | None = None,
    verus_function_specs: list[str] | None = None,
    kani_harness_specs: list[str] | None = None,
    kani_crate: str | None = None,
    bridges_only: bool = False,
    descriptor_path: Path | None = None,
    external_result_specs: list[str] | None = None,
    verus_input_domain_specs: list[str] | None = None,
    verus_input_domain_declared_by: str | None = None,
) -> RecordOutcome:
    """Assemble and write one work package's assurance report.

    Every refusal happens BEFORE the write: a failure means no mutation,
    the same guarantee atomic_write gives the write itself."""
    if not workspace.is_dir():
        raise InvalidRecordInput(
            f"workspace does not exist or is not a directory: {workspace}"
        )
    workspace = workspace.resolve()
    descriptor_file = descriptor_path or (workspace / "project-descriptor.json")
    descriptor: dict | None = None
    descriptor_error: str | None = None
    if descriptor_file.is_file():
        try:
            descriptor = load_project_descriptor(descriptor_file)
        except (ProjectDescriptorError, OSError) as exc:
            # The version check can still use the matrix's supported set;
            # external evidence has its own, stricter descriptor refusal
            # below. Falling back to None must never become a crash -- but the
            # cause is kept so that refusal can name why the descriptor was
            # unreadable instead of only that it was.
            descriptor_error = str(exc)
            descriptor = None
    work_package, manifest, _manifest_path = resolve_manifest(workspace, target)
    declared = parse_proof_specs(proof_specs) if proof_specs else {}
    verus_functions = parse_verus_function_specs(verus_function_specs or [])
    verus_input_domains = parse_verus_input_domain_specs(verus_input_domain_specs or [])
    declared_by = (verus_input_domain_declared_by or "").strip()
    kani_harnesses = parse_kani_harness_specs(kani_harness_specs or [])
    external_results = parse_external_result_specs(external_result_specs or [])
    if (
        not declared
        and not verus_functions
        and not verus_input_domains
        and not kani_harnesses
        and not external_results
        and not bridges_only
    ):
        raise InvalidRecordInput(
            "no proof evidence given -- pass --proof for Creusot, --verus-json with "
            "--verus-function for Verus, --kani-crate with --kani-harness for Kani, "
            "--external-result for a project-declared external evidence tool, or "
            "--bridges-only for a package with no provided guarantees and required bridges"
        )
    if bridges_only and (
        declared
        or verus_json
        or verus_functions
        or verus_input_domains
        or kani_harnesses
        or kani_crate
        or external_results
    ):
        raise InvalidRecordInput("--bridges-only cannot be combined with obligation proof inputs")
    if verus_functions and not verus_json:
        raise InvalidRecordInput("--verus-function requires --verus-json <output.json>")
    if verus_input_domains:
        if not verus_json:
            raise InvalidRecordInput("--verus-input-domain requires --verus-json <output.json>")
        if not verus_functions:
            raise InvalidRecordInput(
                "--verus-input-domain requires at least one --verus-function mapping -- "
                "the domain belongs to a named Verus obligation"
            )
        if not declared_by:
            raise InvalidRecordInput(
                "--verus-input-domain requires --verus-input-domain-declared-by <identity>: "
                "a declared domain is a human claim, so the report must record who declared "
                "it rather than presenting it as machine-derived evidence"
            )
        stray_domains = sorted(set(verus_input_domains) - set(verus_functions))
        if stray_domains:
            raise InvalidRecordInput(
                f"--verus-input-domain names {', '.join(stray_domains)}, which no "
                "--verus-function mapping binds to a Verus guarantee"
            )
    elif declared_by:
        raise InvalidRecordInput(
            "--verus-input-domain-declared-by requires at least one --verus-input-domain "
            "mapping -- there is no declared domain to attribute"
        )
    if verus_json and not verus_functions:
        raise InvalidRecordInput("--verus-json requires at least one --verus-function mapping")
    if kani_harnesses and not kani_crate:
        raise InvalidRecordInput("--kani-harness requires --kani-crate <package-directory>")
    if kani_crate and not kani_harnesses:
        raise InvalidRecordInput("--kani-crate requires at least one --kani-harness mapping")
    evidence_maps = [
        set(declared),
        set(verus_functions),
        set(kani_harnesses),
        set(external_results),
    ]
    overlaps = sorted(
        obligation_id
        for index, mapping in enumerate(evidence_maps)
        for other in evidence_maps[index + 1:]
        for obligation_id in mapping & other
    )
    if overlaps:
        raise InvalidRecordInput(
            f"obligations {overlaps!r} have evidence declared for multiple verifier paths"
        )
    verus_path = verus_json_path_for(workspace, verus_json) if verus_json else None
    verus_sources = None
    verus_binary_hash: str | None = None
    if verus_path is not None:
        verus_sources = rust_source_snapshot(workspace, manifest)
        require_fresh_verus_json(verus_path, workspace, verus_sources)
        # Same resolution as the later G14/--check re-hash, so an explicit
        # --descriptor cannot record a binary the checks never re-resolve.
        verus_binary_hash = _local_verus_binary_hash(workspace)

    guarantees = manifest["definition_of_done"]["provided_guarantees"]
    provided = {entry["obligation_id"]: entry for entry in guarantees}
    if len(provided) != len(guarantees):
        raise InvalidRecordInput(
            f"{work_package} declares the same obligation twice -- which body meets the contract "
            "would depend on file order"
        )
    required_bridges = manifest["definition_of_done"]["required_preconditions_to_establish"]
    if bridges_only and provided:
        raise InvalidRecordInput(
            f"--bridges-only is only valid when {work_package} has no provided guarantees"
        )
    if bridges_only and not required_bridges:
        raise InvalidRecordInput(
            f"--bridges-only is only valid when {work_package} requires at least one bridge"
        )
    unknown = sorted(
        (
            set(declared)
            | set(verus_functions)
            | set(verus_input_domains)
            | set(kani_harnesses)
            | set(external_results)
        )
        - set(provided)
    )
    if unknown:
        raise InvalidRecordInput(
            f"{', '.join(unknown)} is not a provided guarantee of {work_package} (it provides "
            f"{sorted(provided)}) -- only the work package that provides an obligation records it"
        )
    # chainlink #248: a declaration answers a requirement. Recording one for
    # an obligation whose manifest asks for no input domain would attach a
    # human claim to nothing and invite it to be read as evidence later, so
    # the declaration is refused rather than warned about.
    for obligation_id in verus_input_domains:
        guarantee = provided[obligation_id]
        if verifier_for_manifest_harness(guarantee["harness"]) != "verus":
            continue  # the Verus-path check below refuses the wrong verifier
        minimum_scope = (guarantee["required_assurance"].get("minimum_scope") or {})
        if "input_domain" not in minimum_scope:
            raise InvalidRecordInput(
                f"{obligation_id}: --verus-input-domain declares "
                f"{verus_input_domains[obligation_id]!r}, but the manifest's "
                "required_assurance declares no minimum_scope.input_domain to answer. "
                "A declared input domain is a human claim about a requirement, and there is "
                "no requirement here; remove the declaration or add the manifest requirement "
                "first"
            )

    external_declarations: dict[str, dict] = {}
    if external_results:
        if descriptor is None:
            cause = f": {descriptor_error}" if descriptor_error else ""
            raise InvalidRecordInput(
                f"cannot read the project descriptor required for external evidence declarations "
                f"({descriptor_file}){cause}"
            )
        external_declarations = {
            entry["kind"]: entry
            for entry in (descriptor.get("external_evidence") or ())
            if isinstance(entry, dict) and isinstance(entry.get("kind"), str)
        }
        for obligation_id in external_results:
            harness = provided[obligation_id]["harness"]
            if not is_external_evidence_kind(harness):
                raise InvalidRecordInput(
                    f"{obligation_id}: manifest harness {harness!r} is not an external evidence "
                    "kind; --external-result only maps a guarantee whose manifest harness names a "
                    "descriptor-declared external-<name> kind"
                )
            if harness not in external_declarations:
                raise InvalidRecordInput(
                    f"{obligation_id}: manifest harness {harness!r} is not declared in the project "
                    f"descriptor's external_evidence list ({sorted(external_declarations)})"
                )

    kani_root = kani_crate_root(workspace, kani_crate) if kani_crate else None
    for obligation_id, mapped_harness in kani_harnesses.items():
        declared_harness = provided[obligation_id]["harness"]
        if (
            verifier_for_manifest_harness(declared_harness) != "kani"
            or not declared_harness.startswith("kani_")
        ):
            raise InvalidRecordInput(
                f"{obligation_id}: manifest harness {declared_harness!r} is not a supported "
                "Kani harness; --kani-harness only maps manifest `kani_...` names"
            )
        if mapped_harness != declared_harness:
            raise InvalidRecordInput(
                f"{obligation_id}: --kani-harness names {mapped_harness!r}, but the manifest "
                f"binds this obligation to {declared_harness!r}"
            )

    provenance = manifest["provenance"]
    # Record in the manifest's own obligation order, so a report's entries
    # read back the way the manifest declares them.
    order = {obligation_id: index for index, obligation_id in enumerate(provided)}
    certificates_by_obligation: dict[str, list[Certificate | ExternalResult]] = {}
    records: dict[str, dict] = {}
    kinds: dict[str, str] = {}
    scope_warnings: dict[str, list[str]] = {}
    warnings: list[str] = []
    external_bindings: dict[str, tuple[ExternalResult, dict, tuple[str, int, str | None]]] = {}
    requested = (
        set(declared) | set(verus_functions) | set(kani_harnesses) | set(external_results)
    )
    for obligation_id in sorted(requested, key=lambda obligation_id: order[obligation_id]):
        guarantee = provided[obligation_id]
        harness = guarantee["harness"]
        verifier = verifier_for_manifest_harness(harness)
        if obligation_id in external_results:
            if not is_external_evidence_kind(harness):
                raise InvalidRecordInput(
                    f"{obligation_id}: --external-result requires an external-<name> manifest "
                    f"harness, found {harness!r}"
                )
            declaration = external_declarations[harness]
            source_snapshot = rust_source_snapshot(workspace, manifest)
            result = read_external_result(
                external_result_path_for(workspace, external_results[obligation_id]),
                workspace,
                obligation_id,
                declaration,
                source_snapshot,
            )
            record, evidence_kind = _external_record_for(guarantee, result, provenance)
            result_check = satisfies(guarantee["required_assurance"], record)
            if not result_check:
                raise EvidenceNotEstablished(
                    f"{obligation_id}: the external evidence record this result yields would not "
                    "satisfy the manifest's own required_assurance -- "
                    + "; ".join(result_check.reasons)
                )
            certificates_by_obligation[obligation_id] = [result]
            records[obligation_id] = record
            kinds[obligation_id] = evidence_kind
            external_bindings[obligation_id] = (result, declaration, source_snapshot)
            continue
        if verifier == "verus":
            if obligation_id in kani_harnesses:
                raise InvalidRecordInput(
                    f"{obligation_id}: manifest harness is Verus; use --verus-json with "
                    "--verus-function instead of --kani-harness"
                )
            if obligation_id in declared:
                raise InvalidRecordInput(
                    f"{obligation_id}: harness is verus; use --verus-json with "
                    "--verus-function instead of --proof"
                )
            if verus_path is None:
                raise InvalidRecordInput(
                    f"{obligation_id}: Verus evidence requires --verus-json <output.json>"
                )
            certificates = [
                read_verus_function_result(
                    verus_path,
                    workspace,
                    obligation_id,
                    function,
                    source_hash=verus_sources[0] if verus_sources is not None else None,
                    binary_sha256=verus_binary_hash,
                )
                for function in verus_functions[obligation_id]
            ]
            for function in verus_functions[obligation_id]:
                warnings.extend(
                    verus_ensures_duplication_warnings(
                        workspace, manifest, obligation_id, function
                    )
                )
        elif verifier == "kani" and harness.startswith("kani_"):
            if obligation_id in declared:
                raise InvalidRecordInput(
                    f"{obligation_id}: manifest names Kani harness {harness!r}; use "
                    "--kani-crate with --kani-harness instead of --proof"
                )
            if obligation_id in verus_functions:
                raise InvalidRecordInput(
                    f"{obligation_id}: --verus-function can only map Verus guarantees"
                )
            if kani_root is None:
                raise InvalidRecordInput(
                    f"{obligation_id}: Kani evidence requires --kani-crate <package-directory>"
                )
            certificates = [
                read_kani_result(
                    workspace,
                    kani_root,
                    manifest,
                    obligation_id,
                    kani_harnesses[obligation_id],
                )
            ]
        else:
            if obligation_id in kani_harnesses:
                raise InvalidRecordInput(
                    f"{obligation_id}: manifest harness is {harness!r}; "
                    "--kani-harness can only map Kani guarantees"
                )
            if obligation_id in verus_functions:
                raise InvalidRecordInput(
                    f"{obligation_id}: manifest harness is {harness!r}; a Verus guarantee "
                    "must declare harness 'verus' (the verifier identity); the function key "
                    "belongs in --verus-function"
                )
            certificates = [
                read_certificate(
                    certificate_path_for(workspace, spec, obligation_id), workspace, obligation_id
                )
                for spec in declared[obligation_id]
            ]
        # chainlink #245: never record evidence for a version Ligature does
        # not support, or one that contradicts the descriptor's exact pin.
        require_supported_verifier_version(workspace, descriptor, verifier, certificates)
        record, evidence_kind = _record_for(
            guarantee,
            certificates,
            provenance,
            verus_input_domain=verus_input_domains.get(obligation_id),
            verus_input_domain_declared_by=declared_by or None,
        )
        result = satisfies(guarantee["required_assurance"], record)
        if not result:
            domain_requirement = (
                guarantee["required_assurance"].get("minimum_scope") or {}
            ).get("input_domain")
            if verifier == "verus" and domain_requirement is not None and result.reasons and all(
                reason.startswith("minimum_scope['input_domain']")
                for reason in result.reasons
            ):
                declared_domain = verus_input_domains.get(obligation_id)
                raise EvidenceNotEstablished(
                    f"{obligation_id}: the record this Verus evidence yields would not satisfy "
                    "the manifest's own required_assurance -- "
                    + "; ".join(result.reasons)
                    + (
                        ". Verus's official --output-json exposes no `requires` clause, so "
                        "record-assurance cannot derive the proof's input domain; a human must "
                        f"state it with `--verus-input-domain {obligation_id}=<the domain the "
                        "verified function assumes>`, and the declared text is compared exactly "
                        "with the manifest requirement"
                        if declared_domain is None
                        else f". The declared --verus-input-domain {declared_domain!r} does not "
                        f"match the manifest requirement {domain_requirement!r}; state the "
                        "domain the verified function actually assumes with "
                        f"`--verus-input-domain {obligation_id}=<domain>`, which is then "
                        "compared exactly with the manifest requirement"
                    )
                    + ". A requirement this reader cannot honestly state is refused, not guessed",
                    next_action=next_action.verus_input_domain_next_action(
                        work_package=work_package,
                        obligation=obligation_id,
                        verus_json=verus_json or "<output.json>",
                        functions=verus_functions[obligation_id],
                        required_domain=domain_requirement,
                        declared_domain=declared_domain,
                    ),
                )
            elif verifier == "kani" and all(
                reason.startswith("minimum_scope[") for reason in result.reasons
            ):
                # Preserve the real, narrower bounded result. G14 will read
                # this record and report the unchanged manifest's scope
                # mismatch; recording never upgrades that result to closure.
                scope_warnings[obligation_id] = list(result.reasons)
            else:
                raise EvidenceNotEstablished(
                    f"{obligation_id}: the record this verifier evidence yields would not satisfy the "
                    "manifest's own required_assurance -- "
                    + "; ".join(result.reasons)
                    + ". A requirement this reader cannot honestly state (for instance a "
                    "minimum_scope it would have to copy out of the requirement) is refused, not "
                    "guessed"
                )
        certificates_by_obligation[obligation_id] = certificates
        records[obligation_id] = record
        kinds[obligation_id] = evidence_kind

    report_path = (workspace / manifest["report"]["emit"]).resolve()
    if not _contains(workspace, report_path):
        raise InvalidRecordInput(
            f"manifest's report.emit ({manifest['report']['emit']}) resolves outside the "
            "workspace"
        )
    base, replaced = _existing_report(workspace, report_path, work_package)

    preserved = [] if bridges_only else [
        entry for entry in base["obligation_records"] if entry["obligation_id"] not in records
    ]
    obligation_records = [] if bridges_only else preserved + [
        {"obligation_id": obligation_id, "record": records[obligation_id]}
        for obligation_id in provided
        if obligation_id in records
    ]
    bridge_records = (
        _bridge_only_records(workspace, manifest, descriptor_path)
        if bridges_only
        else _bridge_records_for(workspace, manifest, base)
    )

    report = {
        "schema_version": "1.0",
        "work_package": work_package,
        "obligation_records": obligation_records,
        "bridge_records": bridge_records,
    }
    # Validate what is about to be written, both halves, and refuse rather
    # than emit a report gate-g14 would fail closed on.
    errors = list(load_assurance_report_validator().iter_errors(report))
    if errors:
        raise EvidenceNotEstablished(
            f"assembled assurance report is not schema-valid: {errors[0].message}"
        )
    record_errors = [
        error
        for entry in report["obligation_records"]
        for error in load_achieved_validator().iter_errors(entry["record"])
    ]
    record_errors.extend(
        error
        for entry in report["bridge_records"]
        for error in load_achieved_validator().iter_errors(entry["record"])
    )
    if record_errors:
        raise EvidenceNotEstablished(
            f"assembled achieved record is not schema-valid: {record_errors[0].message}"
        )

    if verus_path is not None and verus_sources is not None:
        final_sources = rust_source_snapshot(workspace, manifest)
        require_fresh_verus_json(verus_path, workspace, final_sources)
        if final_sources[0] != verus_sources[0]:
            raise EvidenceNotEstablished(
                "Rust source files changed while assurance was being assembled -- re-run Verus "
                "and record assurance again"
            )
        try:
            final_output_hash = "sha256:" + hashlib.sha256(verus_path.read_bytes()).hexdigest()
        except OSError as exc:
            raise InvalidRecordInput(
                f"cannot re-read Verus JSON result {_relative(verus_path, workspace)}: {exc}"
            ) from exc
        recorded_output_hashes = {
            certificate.content_hash
            for certificates in certificates_by_obligation.values()
            for certificate in certificates
        }
        if recorded_output_hashes != {final_output_hash}:
            raise EvidenceNotEstablished(
                "Verus JSON changed while assurance was being assembled -- re-run Verus and "
                "record assurance again"
            )

    kani_certificates = [
        certificate
        for certificates in certificates_by_obligation.values()
        for certificate in certificates
        if certificate.evidence_format == "kani-0.68-run"
    ]
    if kani_certificates:
        final_source_hash, _mtime, _newest = rust_source_snapshot(workspace, manifest)
        for obligation_id, certificates in certificates_by_obligation.items():
            for certificate in certificates:
                if certificate.evidence_format != "kani-0.68-run":
                    continue
                _crate_spec, harness = parse_kani_target(certificate.relative)
                _path, final_harness_hash = kani_harness_source(
                    workspace, kani_root, manifest, harness
                )
                if certificate.source_hash != final_source_hash or certificate.harness_hash != final_harness_hash:
                    raise EvidenceNotEstablished(
                        f"Rust source or Kani harness changed while assurance was being assembled "
                        f"for {obligation_id}; rerun Kani and record assurance again"
                    )

    for obligation_id, (recorded_result, declaration, recorded_snapshot) in external_bindings.items():
        final_snapshot = rust_source_snapshot(workspace, manifest)
        if final_snapshot[0] != recorded_snapshot[0]:
            raise EvidenceNotEstablished(
                f"Rust source files changed while assurance was being assembled for {obligation_id} "
                "-- re-run the external tool and record assurance again"
            )
        read_external_result(
            recorded_result.path,
            workspace,
            obligation_id,
            declaration,
            final_snapshot,
            expected_result_hash=recorded_result.content_hash,
            expected_claim_kind=recorded_result.claim_kind,
            expected_closure_ceiling=recorded_result.closure_ceiling,
        )

    write_atomically(report_path, json.dumps(report, indent=2, sort_keys=True) + "\n")

    return RecordOutcome(
        work_package=work_package,
        report_path=report_path,
        report_relative=_relative(report_path, workspace),
        recorded=[
            RecordedObligation(
                obligation_id=obligation_id,
                certificates=certificates_by_obligation[obligation_id],
                evidence_kind=kinds[obligation_id],
            )
            for obligation_id in provided
            if obligation_id in records
        ],
        preserved_obligation_records=len(preserved),
        bridge_records=len(bridge_records),
        replaced=replaced,
        scope_warnings=scope_warnings,
        warnings=warnings,
    )
