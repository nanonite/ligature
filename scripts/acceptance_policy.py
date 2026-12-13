"""Stage acceptance under a human-signed policy (chainlink #283).

The problem this module addresses is narrow and deliberate: agents may
*verify* a stage artifact, but the authoring agent must never approve its
own work, and no agent may mint human authority. The trust model and the
schemas are written down in `docs/acceptance-policy.md`; this module is the
implementation of the slices that document names as implemented.

Three pieces live here:

* the **acceptance policy** (`docs/acceptance-policy-schema.json`) -- a
  protected, human-signed document that maps (artifact kind, risk tier) to
  one of `human-required`, `verifier-agent-allowed` or
  `auto-on-mechanical-pass`. It is pinned by a hash row in
  `ci/results/acceptance_policy.jsonl`; editing it without re-signing makes
  it unusable. With no policy file the effective policy is
  `human-required` for everything, which is today's behaviour.
* the **verification record** (`docs/verification-record-schema.json`) --
  a deterministic, replayable record of the checks a reviewer would run.
  It contains no wall-clock time and no absolute path, so the same inputs in
  a clean archive produce the same id and bytes. Implemented checks reuse
  `validate_*` through the caller's dispatcher, `write_set.check_write_set`
  and the existing gates; deferred checks are named, never silently passed.
* the **approval audit row** (`docs/acceptance-approval-schema.json`) --
  one append-only event per verifier-agent approval, carrying the artifact
  hash, verifier identity, verification record id, policy hash and the
  one-shot write-grant id.

The rules that are structural rather than flag-driven:

* `author` and `verifier` in a verification record must differ by identity
  and by run id. `approve_stage_artifact()` re-checks that split.
* A verifier-agent must be declared in
  `project-descriptor.json` → `write_set.authorized_verifiers`.
  `write_authorization.authorize_write()` refuses an undeclared identity,
  refuses a non-one-shot grant, refuses anything outside `specs/` or
  `evidence/`, and refuses a declared automation identity when it asks for
  `issuer_kind: human`.
* Reserved kinds (`promotion`, `closure`, `risk-tier-lowering`, `policy`)
  and every high/critical risk tier are always human-required. The loader
  refuses a policy that tries to say otherwise.
* The policy path must be inside `protected_roots` and outside
  `allowed_roots`; the policy engine never issues a verifier-agent grant for
  it.

Everything here fails closed. A missing policy, an unsigned policy, a
tampered record, a stale hash or an unreadable ledger is an error or a
pending-human step -- never an implicit pass and never a silent fall back
to an older approval.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import resources
import write_authorization
from atomic_write import write_atomically
from schema_utils import make_validator

# ---------------------------------------------------------------------------
# Locations and vocabulary
# ---------------------------------------------------------------------------
DEFAULT_POLICY_REL = "docs/acceptance-policy.json"
POLICY_LEDGER_REL = "ci/results/acceptance_policy.jsonl"
APPROVAL_LEDGER_REL = "ci/results/acceptance_approvals.jsonl"
VERIFICATION_DIR_REL = "ci/results/verifications"
PENDING_DIR_REL = "ci/results/pending_human_steps"

POLICY_KIND = "ligature.acceptance-policy"
APPROVAL_KIND = "ligature.acceptance-approval"
RECORD_KIND = "ligature.verification-record"
SCHEMA_VERSION = "1.0"

AUTHORITY_HUMAN = "human-required"
AUTHORITY_VERIFIER = "verifier-agent-allowed"
AUTHORITY_AUTO = "auto-on-mechanical-pass"
AUTHORITIES = (AUTHORITY_HUMAN, AUTHORITY_VERIFIER, AUTHORITY_AUTO)

RISK_TIERS = ("low", "medium", "high", "critical")
RISK_ORDER = {tier: index for index, tier in enumerate(RISK_TIERS)}

ARTIFACT_KINDS = (
    "concept",
    "boundary",
    "interaction",
    "bridge",
    "witness",
    "evidence",
    "conflict-resolution",
    "closure-profile",
    "degradation-record",
    "callsite-risk-decision",
    "promotion",
    "closure",
    "policy",
    "risk-tier-lowering",
)

#: The only kinds this slice lets a verifier-agent approve. Everything else
#: stays human-required even if a policy names it, because approving those
#: carries a class of judgment this slice has not encoded (and the issue's
#: hard rules reserve several of them outright).
AGENT_ELIGIBLE_KINDS = frozenset(
    {"concept", "boundary", "interaction", "bridge", "witness"}
)

#: Never agent-approvable, whatever the policy says. The issue names these
#: explicitly; the loader refuses a policy that tries to override them.
ALWAYS_HUMAN_KINDS = frozenset(
    {"promotion", "closure", "risk-tier-lowering", "policy"}
)

#: High and critical are human decisions for every kind. The issue names
#: high-tier call-site decisions in particular; applying the ceiling to every
#: kind is stricter and removes a whole class of "medium sounding" bypass.
ALWAYS_HUMAN_TIERS = frozenset({"high", "critical"})

DEFERRED_CHECKS = (
    "adversary-table-vs-source",
    "constraint-coverage-beyond-g1a-g2",
    "cryptographic-signature",
)

_POLICY_VERSION_RE = re.compile(r"^[a-z][a-z0-9-]*@[0-9]+(?:\.[0-9]+)*$")
_HASH_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


class AcceptanceError(Exception):
    """A refused policy/verification/approval operation.

    Carries the one line the command prints. Nothing is written when this is
    raised before the apply phase.
    """


# ---------------------------------------------------------------------------
# Hashing and JSON helpers
# ---------------------------------------------------------------------------
def canonical_json(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def sha256_text(value: str) -> str:
    return "sha256:" + hashlib.sha256(value.encode("utf-8")).hexdigest()


def sha256_bytes(value: bytes) -> str:
    return "sha256:" + hashlib.sha256(value).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def _rel(path: Path, workspace: Path) -> str:
    try:
        return path.resolve().relative_to(workspace.resolve()).as_posix()
    except (OSError, ValueError) as exc:
        raise AcceptanceError(
            f"{path} is outside the workspace {workspace}: an acceptance record must name a "
            "workspace-relative path so it can be replayed in a clean archive"
        ) from exc


def workspace_rel(path: Path, workspace: Path) -> str:
    """Public spelling of the workspace-relative path rule used by every
    acceptance record. Exposed so the CLI layer does not reach into `_rel`."""
    return _rel(path, workspace)


def _workspace_path(raw: str, workspace: Path) -> Path:
    path = Path(raw)
    return path if path.is_absolute() else workspace / path


def _load_schema(name: str) -> dict:
    return json.loads(resources.resource_text("docs", name))


@dataclass(frozen=True)
class Policy:
    """One loaded acceptance policy, or the human-required default."""

    path: Path | None
    rel_path: str | None
    sha256: str | None
    policy_id: str | None
    version: str | None
    rules: dict[tuple[str, str], str] = field(default_factory=dict)
    raw: dict | None = None
    signed: bool = False
    #: Chainlink #284: the caller does not choose the tier. A signed policy
    #: may map artifact paths to a tier (`artifact_risk_tiers`, highest match
    #: wins) and declares the fallback (`default_risk_tier`, default `high`).
    default_risk_tier: str = "high"
    artifact_risk_tiers: tuple[tuple[str, str], ...] = ()

    @property
    def is_default(self) -> bool:
        return self.path is None

    def rule(self, artifact_kind: str, risk_tier: str) -> str:
        return self.rules.get((artifact_kind, risk_tier), AUTHORITY_HUMAN)


def effective_policy() -> Policy:
    """The no-policy default: every artifact is human-required."""
    return Policy(
        path=None,
        rel_path=None,
        sha256=None,
        policy_id=None,
        version=None,
        rules={},
        raw=None,
        signed=False,
    )


# ---------------------------------------------------------------------------
# Policy rule validation
# ---------------------------------------------------------------------------
def validate_policy_rules(document: dict) -> None:
    """Refuse a policy that weakens a structural rule.

    Called before signing and again on every load, so a hand-edited file
    cannot bypass it by skipping the signing command.
    """
    rules = document.get("rules")
    if not isinstance(rules, list):
        raise AcceptanceError("acceptance policy rules must be an array")
    default_tier = document.get("default_risk_tier", "high")
    if default_tier not in RISK_TIERS:
        raise AcceptanceError(
            f"acceptance policy default_risk_tier {default_tier!r} is not one of {', '.join(RISK_TIERS)}"
        )
    mappings = document.get("artifact_risk_tiers", [])
    if not isinstance(mappings, list):
        raise AcceptanceError("acceptance policy artifact_risk_tiers must be an array")
    for index, mapping in enumerate(mappings):
        context = f"acceptance policy artifact_risk_tiers[{index}]"
        if not isinstance(mapping, dict):
            raise AcceptanceError(f"{context} must be an object")
        glob = mapping.get("path_glob")
        tier = mapping.get("risk_tier")
        if not isinstance(glob, str) or not glob.strip():
            raise AcceptanceError(f"{context}: path_glob must be a non-empty string")
        if glob.startswith(("/", "~")) or ".." in glob.split("/"):
            raise AcceptanceError(
                f"{context}: path_glob {glob!r} must be workspace-relative and must not escape it"
            )
        if tier not in RISK_TIERS:
            raise AcceptanceError(
                f"{context}: risk_tier {tier!r} is not one of {', '.join(RISK_TIERS)}"
            )
    seen: set[tuple[str, str]] = set()
    for index, rule in enumerate(rules):
        context = f"acceptance policy rules[{index}]"
        if not isinstance(rule, dict):
            raise AcceptanceError(f"{context} must be an object")
        kind = rule.get("artifact_kind")
        tier = rule.get("risk_tier")
        authority = rule.get("authority")
        if kind not in ARTIFACT_KINDS:
            raise AcceptanceError(f"{context}: artifact_kind {kind!r} is not a known kind")
        if tier not in RISK_TIERS:
            raise AcceptanceError(f"{context}: risk_tier {tier!r} is not one of {', '.join(RISK_TIERS)}")
        if authority not in AUTHORITIES:
            raise AcceptanceError(
                f"{context}: authority {authority!r} is not one of {', '.join(AUTHORITIES)}"
            )
        key = (kind, tier)
        if key in seen:
            raise AcceptanceError(
                f"{context}: duplicate rule for ({kind!r}, {tier!r}); one rule per pair"
            )
        seen.add(key)

        if authority == AUTHORITY_AUTO:
            raise AcceptanceError(
                f"{context}: authority {AUTHORITY_AUTO!r} is not implemented in this release "
                "(deferred, chainlink #283). Silently treating it as verifier-agent approval "
                "would change the policy's meaning, so it is refused"
            )
        if authority == AUTHORITY_VERIFIER:
            if kind in ALWAYS_HUMAN_KINDS:
                raise AcceptanceError(
                    f"{context}: {kind!r} is always human-required and cannot be made "
                    "verifier-agent-allowed"
                )
            if tier in ALWAYS_HUMAN_TIERS:
                raise AcceptanceError(
                    f"{context}: {tier!r} risk is always human-required and cannot be made "
                    "verifier-agent-allowed"
                )
            if kind not in AGENT_ELIGIBLE_KINDS:
                raise AcceptanceError(
                    f"{context}: {kind!r} is not verifier-agent-eligible in this release; only "
                    f"{', '.join(sorted(AGENT_ELIGIBLE_KINDS))} may be agent-approved"
                )


# ---------------------------------------------------------------------------
# Policy ledger
# ---------------------------------------------------------------------------
_POLICY_BINDING_FIELDS = (
    "policy_path",
    "policy_sha256",
    "policy_id",
    "policy_version",
    "reviewer",
    "reviewed_at",
)


def _policy_binding(entry: dict) -> dict:
    return {name: entry.get(name) for name in _POLICY_BINDING_FIELDS}


def _policy_hash(entry: dict) -> str:
    return sha256_text(canonical_json(_policy_binding(entry)))


def policy_ledger_path(workspace: Path) -> Path:
    return workspace / POLICY_LEDGER_REL


def read_policy_ledger(workspace: Path) -> tuple[list[dict], list[str]]:
    path = policy_ledger_path(workspace)
    try:
        text = path.read_text()
    except FileNotFoundError:
        return [], []
    except (OSError, UnicodeDecodeError) as exc:
        return [], [f"acceptance-policy ledger {path} cannot be read: {exc}"]

    entries: list[dict] = []
    problems: list[str] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError as exc:
            problems.append(f"acceptance-policy ledger {path} line {lineno} is not valid JSON: {exc}")
            continue
        if not isinstance(entry, dict) or entry.get("kind") != POLICY_KIND:
            continue
        required = ("kind", "schema_version", *_POLICY_BINDING_FIELDS, "acceptance_hash", "logged_at")
        if any(name not in entry for name in required):
            problems.append(
                f"acceptance-policy ledger {path} line {lineno} is not a well-formed policy acceptance"
            )
            continue
        if entry.get("schema_version") != SCHEMA_VERSION:
            problems.append(
                f"acceptance-policy ledger {path} line {lineno}: schema_version "
                f"{entry.get('schema_version')!r} is not {SCHEMA_VERSION!r}"
            )
            continue
        if not isinstance(entry.get("policy_path"), str) or not entry["policy_path"]:
            problems.append(f"acceptance-policy ledger {path} line {lineno}: policy_path is missing")
            continue
        if not isinstance(entry.get("policy_sha256"), str) or not _HASH_RE.match(entry["policy_sha256"]):
            problems.append(f"acceptance-policy ledger {path} line {lineno}: policy_sha256 is invalid")
            continue
        if not isinstance(entry.get("policy_id"), str) or not entry["policy_id"].startswith("AP-"):
            problems.append(f"acceptance-policy ledger {path} line {lineno}: policy_id is invalid")
            continue
        if not isinstance(entry.get("policy_version"), str) or not _POLICY_VERSION_RE.match(entry["policy_version"]):
            problems.append(f"acceptance-policy ledger {path} line {lineno}: policy_version is invalid")
            continue
        if not isinstance(entry.get("reviewer"), str) or not entry["reviewer"].strip():
            problems.append(f"acceptance-policy ledger {path} line {lineno}: reviewer is missing")
            continue
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", entry.get("reviewed_at") or ""):
            problems.append(f"acceptance-policy ledger {path} line {lineno}: reviewed_at is invalid")
            continue
        expected = _policy_hash(entry)
        if entry.get("acceptance_hash") != expected:
            problems.append(
                f"acceptance-policy ledger {path} line {lineno} does not hash to its own binding "
                f"(recorded {entry.get('acceptance_hash')!r}, recomputed {expected!r}) -- the row was "
                "edited after it was recorded"
            )
            continue
        entries.append(entry)
    return entries, problems


def _append_policy_acceptance(workspace: Path, entry: dict) -> None:
    path = policy_ledger_path(workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as stream:
        stream.write(json.dumps(entry, sort_keys=True) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def _declared_exception_identities(descriptor: dict) -> frozenset[str]:
    return write_authorization.verifier_agents(descriptor) | write_authorization.supervisor_authorities(
        descriptor
    )


def _policy_protection_error(descriptor: dict, rel: str) -> str | None:
    write_set = descriptor.get("write_set") if isinstance(descriptor, dict) else None
    write_set = write_set if isinstance(write_set, dict) else {}
    protected = [p for p in (write_set.get("protected_roots") or []) if isinstance(p, str)]
    allowed = [p for p in (write_set.get("allowed_roots") or []) if isinstance(p, str)]
    allowed_overlap = write_authorization.protecting_pattern(allowed, rel)
    if allowed_overlap is not None:
        return (
            f"acceptance policy {rel!r} is under allowed_roots pattern {allowed_overlap!r}, so an "
            "agent may write it without a grant: a policy that is not protected cannot be the "
            "policy owner's signature"
        )
    if write_authorization.protecting_pattern(protected, rel) is None:
        return (
            f"acceptance policy {rel!r} is not covered by any declared protected_roots pattern: a "
            "policy that an agent may edit is not a policy. Add the exact path to "
            "write_set.protected_roots in project-descriptor.json first"
        )
    return None


def sign_policy(
    workspace: Path,
    descriptor: dict,
    *,
    reviewer: str,
    policy_path: Path | None = None,
    reviewed_at: str | None = None,
) -> tuple[Policy, dict]:
    """Human-sign one acceptance policy: stamp `review` and pin its bytes.

    This is the one human act the feature needs per project/stage. It
    refuses a policy path that is not protected, a reviewer that is a
    declared automation identity, an invalid rule set, and a policy that is
    already signed at exactly these bytes.
    """
    if not isinstance(reviewer, str) or not reviewer.strip():
        raise AcceptanceError("sign-acceptance-policy requires a non-empty --reviewer")
    reviewer = reviewer.strip()
    if reviewer in _declared_exception_identities(descriptor):
        raise AcceptanceError(
            f"--reviewer {reviewer!r} is declared as an automation identity "
            "(write_set.authorized_verifiers/authorized_supervisors); a policy signature is a "
            "human act and cannot be performed by an agent identity"
        )
    path = policy_path or (workspace / DEFAULT_POLICY_REL)
    if not path.exists():
        raise AcceptanceError(f"acceptance policy {path} does not exist")
    rel = _rel(path, workspace)
    protection_error = _policy_protection_error(descriptor, rel)
    if protection_error:
        raise AcceptanceError(protection_error)
    write_set = descriptor.get("write_set") if isinstance(descriptor, dict) else {}
    write_set = write_set if isinstance(write_set, dict) else {}
    protected = [p for p in (write_set.get("protected_roots") or []) if isinstance(p, str)]
    ledger_pattern = write_authorization.ledger_protected_by(protected, POLICY_LEDGER_REL)
    if ledger_pattern is not None:
        raise AcceptanceError(
            f"the acceptance-policy ledger {POLICY_LEDGER_REL} is inside declared protected "
            f"root {ledger_pattern!r}: recording the pin would itself be a protected write, so "
            "this workspace cannot sign an acceptance policy until ci/results/ is outside its "
            "protected roots"
        )

    try:
        original_bytes = path.read_bytes()
        document = json.loads(original_bytes)
    except (OSError, json.JSONDecodeError) as exc:
        raise AcceptanceError(f"acceptance policy {path} cannot be read as JSON: {exc}") from exc
    if not isinstance(document, dict):
        raise AcceptanceError("acceptance policy must be a JSON object")
    validate_policy_rules(document)
    if document.get("schema_version") != SCHEMA_VERSION:
        raise AcceptanceError(
            f"acceptance policy schema_version {document.get('schema_version')!r} is not {SCHEMA_VERSION!r}"
        )
    version = document.get("version")
    if not isinstance(version, str) or not _POLICY_VERSION_RE.match(version):
        raise AcceptanceError(
            f"acceptance policy version {version!r} is not a `name@major.minor` policy version"
        )

    stamp = (reviewed_at or datetime.now(timezone.utc).date().isoformat()).strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", stamp):
        raise AcceptanceError(f"--reviewed-at {stamp!r} must be a YYYY-MM-DD date")
    document["review"] = {"reviewer": reviewer, "reviewed_at": stamp}

    schema = _load_schema("acceptance-policy-schema.json")
    errors = list(make_validator(schema).iter_errors(document))
    if errors:
        raise AcceptanceError(
            "acceptance policy is invalid after stamping:\n"
            + "\n".join(f"  - {error.message}" for error in errors)
        )

    content = json.dumps(document, indent=2) + "\n"
    digest = sha256_bytes(content.encode("utf-8"))

    # Chainlink #284: every ledger read/check happens BEFORE the protected
    # file is rewritten. A damaged ledger used to be discovered only after
    # the policy bytes had already changed, leaving an unsigned policy on
    # disk; now a refusal here writes nothing.
    entries, problems = read_policy_ledger(workspace)
    if problems:
        raise AcceptanceError("; ".join(problems))
    binding = {
        "policy_path": rel,
        "policy_sha256": digest,
        "policy_id": document["policy_id"],
        "policy_version": version,
        "reviewer": reviewer,
        "reviewed_at": stamp,
    }
    latest = next((entry for entry in reversed(entries) if entry["policy_path"] == rel), None)
    if latest is not None and _policy_binding(latest) == binding:
        raise AcceptanceError(
            f"acceptance policy {rel} is already signed by {reviewer!r} at {stamp} with this exact "
            "content; nothing to re-sign"
        )
    entry = {
        "kind": POLICY_KIND,
        "schema_version": SCHEMA_VERSION,
        **binding,
        "logged_at": datetime.now(timezone.utc).isoformat(),
    }
    entry["acceptance_hash"] = _policy_hash(entry)

    # Validation and every ledger check passed; only now touch the protected
    # file. If the pin append fails after this point, restore the original
    # bytes so a policy edit never exists without its signature row.
    write_atomically(path, content)
    try:
        _append_policy_acceptance(workspace, entry)
    except Exception:
        # Restore the exact original bytes, not a re-serialization.
        path.write_bytes(original_bytes)
        raise

    policy = Policy(
        path=path,
        rel_path=rel,
        sha256=digest,
        policy_id=document["policy_id"],
        version=version,
        rules={
            (rule["artifact_kind"], rule["risk_tier"]): rule["authority"]
            for rule in document["rules"]
        },
        raw=document,
        signed=True,
        default_risk_tier=document.get("default_risk_tier", "high"),
        artifact_risk_tiers=tuple(
            (mapping["path_glob"], mapping["risk_tier"])
            for mapping in document.get("artifact_risk_tiers", [])
        ),
    )
    return policy, entry


def load_policy(
    workspace: Path,
    descriptor: dict,
    *,
    policy_path: Path | None = None,
    require_signed: bool = True,
) -> Policy:
    """Load and verify one signed policy, or the human-required default.

    * No `--policy` and no default file on disk → the default policy (every
      artifact human-required). That is today's behaviour.
    * An explicit `--policy` that does not exist → an error, never a silent
      default.
    * A file exists but no signed acceptance row matches its bytes → error.
    * A signed policy whose bytes changed → error.
    """
    explicit = policy_path is not None
    path = policy_path or (workspace / DEFAULT_POLICY_REL)
    if not path.exists():
        if explicit:
            raise AcceptanceError(f"acceptance policy {path} does not exist")
        return effective_policy()

    rel = _rel(path, workspace)
    protection_error = _policy_protection_error(descriptor, rel)
    if protection_error:
        raise AcceptanceError(protection_error)

    try:
        document = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise AcceptanceError(f"acceptance policy {path} cannot be read as JSON: {exc}") from exc
    if not isinstance(document, dict):
        raise AcceptanceError("acceptance policy must be a JSON object")
    if document.get("schema_version") != SCHEMA_VERSION:
        raise AcceptanceError(
            f"acceptance policy schema_version {document.get('schema_version')!r} is not {SCHEMA_VERSION!r}"
        )
    validate_policy_rules(document)

    schema = _load_schema("acceptance-policy-schema.json")
    errors = list(make_validator(schema).iter_errors(document))
    if errors:
        missing_review = any(error.validator == "required" for error in errors)
        hint = (
            " -- the policy has no review block, so it was never signed by a human; run "
            "`ligature sign-acceptance-policy --reviewer <human>`"
            if missing_review
            else ""
        )
        raise AcceptanceError(
            f"acceptance policy {path} is invalid:\n"
            + "\n".join(f"  - {error.message}" for error in errors)
            + hint
        )

    digest = sha256_file(path)
    entries, problems = read_policy_ledger(workspace)
    if problems:
        raise AcceptanceError("; ".join(problems))
    latest = next((entry for entry in reversed(entries) if entry["policy_path"] == rel), None)
    if latest is None:
        raise AcceptanceError(
            f"acceptance policy {path} exists but has no signed acceptance row in "
            f"{policy_ledger_path(workspace)}: an unsigned policy is not authority. Run "
            "`ligature sign-acceptance-policy --reviewer <human>`"
        )
    if latest["policy_sha256"] != digest:
        raise AcceptanceError(
            f"acceptance policy {path} has changed since it was signed "
            f"(signed {latest['policy_sha256']}, current {digest}): the hash pin no longer matches, "
            "so a policy edit without a fresh human signature is refused. Re-run "
            "`ligature sign-acceptance-policy --reviewer <human>` after reviewing the change"
        )
    review = document.get("review") or {}
    for field_name, recorded in (
        ("policy_id", latest["policy_id"]),
        ("version", latest["policy_version"]),
    ):
        actual = document.get(field_name)
        if actual != recorded:
            raise AcceptanceError(
                f"acceptance policy {path} {field_name} {actual!r} does not match its signed row "
                f"({recorded!r})"
            )
    if review.get("reviewer") != latest["reviewer"] or review.get("reviewed_at") != latest["reviewed_at"]:
        raise AcceptanceError(
            f"acceptance policy {path} review block {review!r} does not match its signed row "
            f"({latest['reviewer']!r}, {latest['reviewed_at']!r})"
        )

    return Policy(
        path=path,
        rel_path=rel,
        sha256=digest,
        policy_id=document["policy_id"],
        version=document["version"],
        rules={
            (rule["artifact_kind"], rule["risk_tier"]): rule["authority"]
            for rule in document["rules"]
        },
        raw=document,
        signed=True,
        default_risk_tier=document.get("default_risk_tier", "high"),
        artifact_risk_tiers=tuple(
            (mapping["path_glob"], mapping["risk_tier"])
            for mapping in document.get("artifact_risk_tiers", [])
        ),
    )


def policy_decision(policy: Policy, artifact_kind: str, risk_tier: str) -> str:
    """Who may approve this artifact: `human-required` or
    `verifier-agent-allowed`.

    A pair with no rule is human-required. The reserved categories and the
    high/critical ceiling are re-applied here as well as in the loader, so a
    policy object constructed by a caller cannot bypass them.
    """
    if artifact_kind not in ARTIFACT_KINDS:
        raise AcceptanceError(f"unknown artifact kind {artifact_kind!r}")
    if risk_tier not in RISK_TIERS:
        raise AcceptanceError(f"unknown risk tier {risk_tier!r}")
    if artifact_kind in ALWAYS_HUMAN_KINDS or risk_tier in ALWAYS_HUMAN_TIERS:
        return AUTHORITY_HUMAN
    if artifact_kind not in AGENT_ELIGIBLE_KINDS:
        return AUTHORITY_HUMAN
    authority = policy.rule(artifact_kind, risk_tier)
    if authority == AUTHORITY_AUTO:
        # The loader refuses this, but a hand-constructed Policy must not
        # pass through as an approval either.
        raise AcceptanceError(
            f"authority {AUTHORITY_AUTO!r} is not implemented; treat it as human-required"
        )
    return AUTHORITY_VERIFIER if authority == AUTHORITY_VERIFIER else AUTHORITY_HUMAN


def derived_risk_tier(policy: Policy, artifact_rel: str) -> str:
    """The risk tier the signed policy maps `artifact_rel` to.

    Chainlink #284: the caller must not choose the tier. The highest matching
    `artifact_risk_tiers` entry wins; with no matching entry the policy's
    `default_risk_tier` applies (and that default is `high`, so an unmapped
    artifact stays human-required rather than silently medium).
    """
    matches = [
        tier
        for path_glob, tier in policy.artifact_risk_tiers
        if write_authorization.protecting_pattern([path_glob], artifact_rel) is not None
    ]
    if not matches:
        return policy.default_risk_tier
    return max(matches, key=lambda tier: RISK_ORDER[tier])


def resolve_risk_tier(policy: Policy, artifact_rel: str, requested: str | None) -> str:
    """The effective tier for one artifact, refusing a less-conservative claim.

    A `--risk-tier` may restate the derived tier or raise it, never lower it.
    With no flag, the derived tier is used. A caller that could claim `low`
    for a `high`-mapped bridge would bypass the always-human high-tier rule,
    so a lower request is refused rather than silently promoted.
    """
    derived = derived_risk_tier(policy, artifact_rel)
    if requested is None:
        return derived
    if requested not in RISK_TIERS:
        raise AcceptanceError(
            f"unknown risk tier {requested!r}; choose from {', '.join(RISK_TIERS)}"
        )
    if RISK_ORDER[requested] < RISK_ORDER[derived]:
        raise AcceptanceError(
            f"--risk-tier {requested!r} is less conservative than the tier the signed policy "
            f"derives for {artifact_rel!r} ({derived!r}); a policy edit and a fresh human "
            "signature are the only way to lower it"
        )
    return requested


# ---------------------------------------------------------------------------
# Artifact kind and identity helpers
# ---------------------------------------------------------------------------
def artifact_kind_for(target: Path, data: object, workspace: Path, descriptor: dict) -> str:
    """Classify one artifact path (and its parsed content) into the policy
    vocabulary. The path is the primary discriminator; identity fields are
    the fallback for a workspace-level artifact whose directory is shared.
    """
    rel = _rel(target, workspace)
    parts = rel.split("/")
    if "evidence" in parts and parts[0] == "evidence":
        return "evidence"
    if "_promotions" in parts:
        return "promotion"
    if "_closure" in parts:
        if isinstance(data, dict) and isinstance(data.get("degradation_id"), str):
            return "degradation-record"
        return "closure-profile"
    if "_conflicts" in parts:
        return "conflict-resolution"
    if "_boundaries" in parts:
        return "boundary"
    if "_interactions" in parts:
        return "interaction"
    if "_bridges" in parts:
        return "bridge"
    if "_witnesses" in parts:
        return "witness"
    if "_exemptions" in parts:
        return "interaction"
    if "_protocol_debt" in parts:
        return "interaction"
    if "c_static" in parts:
        return "callsite-risk-decision"
    if parts[-1] == "acceptance-policy.json":
        return "policy"
    if isinstance(data, dict):
        if isinstance(data.get("degradation_id"), str):
            return "degradation-record"
        if isinstance(data.get("boundary_id"), str):
            return "boundary"
        if isinstance(data.get("interaction_id"), str):
            return "interaction"
        if isinstance(data.get("bridge_id"), str):
            return "bridge"
        if isinstance(data.get("witness_id"), str):
            return "witness"
        if isinstance(data.get("evidence_id"), str):
            return "evidence"
        if isinstance(data.get("concept"), str) and "constraints" in data:
            return "concept"
        if "boundary_id" in data or "caller" in data and "callee" in data:
            return "boundary"
    # A specs/<concept>.json path is a concept spec; an unrecognized path is
    # refused rather than guessed.
    if len(parts) >= 2 and parts[-2] == "specs":
        return "concept"
    raise AcceptanceError(
        f"cannot classify {rel!r} as a stage artifact kind; verify-stage/approve-stage only "
        f"handle {', '.join(ARTIFACT_KINDS)}"
    )


def source_commit(workspace: Path, explicit: str | None = None) -> str:
    if explicit:
        return explicit
    import subprocess

    try:
        result = subprocess.run(
            ["git", "-C", str(workspace), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return "unknown"
    value = result.stdout.strip()
    return value if result.returncode == 0 and value else "unknown"


def default_gates_for_stage(stage: str) -> tuple[str, ...]:
    """The workspace gates that belong to a stage's acceptance.

    Stage 8A's acceptance is G9/R1/G16; the Stage 0/3 artifact set is
    G18/G20. A caller may add gates explicitly; the default is intentionally
    stage-shaped so a Stage 3 bridge is not failed for lacking the harness
    only Stage 8 generates.
    """
    normalized = stage.lower().replace("_", "-")
    if normalized.startswith(("stage-8", "8")):
        return ("g9", "r1-g16")
    return ("g18", "g20")


@dataclass(frozen=True)
class GateResult:
    """One gate's contribution to a verification record.

    `not_applicable_reason` is for a gate whose prerequisite does not exist
    yet (no C_static reports for R1/G16, no closure profile for G14). That
    is recorded as `not-applicable`, never as a pass and never as a failure:
    a reviewer needs to see that the gate did not run.
    """

    findings: tuple = ()
    discovered: int = 0
    not_applicable_reason: str | None = None


# ---------------------------------------------------------------------------
# Verification records
# ---------------------------------------------------------------------------
def _record_without(record: dict, *names: str) -> dict:
    return {key: value for key, value in record.items() if key not in names}


def verification_record_hash(record: dict) -> str:
    # `logged_at` is a real write timestamp (chainlink #284), deliberately
    # outside the deterministic body: the same inputs still reproduce the same
    # verification id and the same record hash, while `_find_verification` can
    # order records by when they were actually written.
    return sha256_text(canonical_json(_record_without(record, "record_sha256", "logged_at")))


def _verification_id_inputs(record: dict) -> dict:
    return _record_without(record, "verification_id", "record_sha256", "logged_at")


def verification_id_for(record: dict) -> str:
    digest = hashlib.sha256(canonical_json(_verification_id_inputs(record)).encode("utf-8")).hexdigest()
    return "VR-" + digest[:16]


def _body_sha256(data: dict) -> str:
    body = {key: value for key, value in data.items() if key != "review"}
    return sha256_text(canonical_json(body))


def _error_findings(findings: Iterable) -> list:
    return [finding for finding in findings if getattr(finding, "severity", "error") == "error"]


def _finding_lines(findings: Iterable) -> list[str]:
    return [str(finding) for finding in findings]


def _portable(text: str | None, workspace: Path) -> str | None:
    """Strip the absolute workspace prefix from audit text.

    The record is meant to replay in a clean archive; a validator finding
    that embeds `/home/alice/port/...` would change with the checkout root.
    Relative paths and hashes stay, the machine-specific prefix does not.
    """
    if text is None:
        return None
    prefix = str(workspace.resolve()).rstrip("/") + "/"
    return text.replace(prefix, "").replace(str(workspace.resolve()), ".")


def _gather_obligations(data: object) -> set[str]:
    """The declarations a new version may add to but may not weaken.

    `ensures`, `callee_guarantees` and constraint ids are all
    machine-readable promises. Dropping one is a weakened artifact even when
    the schema still validates; this is the "no weakened ensures vs prior
    version" check from the issue, generalized to the fields this pipeline
    actually uses.
    """
    if not isinstance(data, dict):
        return set()
    obligations: set[str] = set()
    for field_name in ("ensures", "callee_guarantees"):
        value = data.get(field_name)
        if isinstance(value, list):
            obligations.update(item for item in value if isinstance(item, str) and item)
    constraints = data.get("constraints")
    if isinstance(constraints, list):
        for constraint in constraints:
            if isinstance(constraint, dict) and isinstance(constraint.get("id"), str):
                obligations.add("constraint:" + constraint["id"])
    return obligations


def build_verification_record(
    *,
    stage: str,
    artifact_rel: str,
    artifact_sha256: str,
    artifact_kind: str,
    risk_tier: str,
    body_sha256: str,
    canonical_sha256: str | None,
    author_identity: str,
    author_run_id: str,
    author_model: str | None,
    verifier_identity: str,
    verifier_run_id: str,
    verifier_model: str | None,
    source_commit_value: str,
    ligature_version: str,
    ligature_content_hash: str | None,
    checks: list[dict],
    inputs: dict,
    policy: Policy | None,
) -> dict:
    result = "pass" if all(check["status"] != "fail" for check in checks) else "fail"
    record = {
        "schema_version": SCHEMA_VERSION,
        "kind": RECORD_KIND,
        "stage": stage,
        "artifact": {
            "path": artifact_rel,
            "sha256": artifact_sha256,
            "kind": artifact_kind,
            "risk_tier": risk_tier,
            "body_sha256_modulo_review": body_sha256,
            "canonical_sha256": canonical_sha256,
        },
        "author": {
            "identity": author_identity,
            "run_id": author_run_id,
            "model": author_model,
        },
        "verifier": {
            "identity": verifier_identity,
            "run_id": verifier_run_id,
            "model": verifier_model,
        },
        "source": {
            "commit": source_commit_value,
            "ligature_version": ligature_version,
            "ligature_content_hash": ligature_content_hash,
        },
        "checks": checks,
        "deferred_checks": list(DEFERRED_CHECKS),
        "inputs": inputs,
        "policy": (
            {
                "path": policy.rel_path,
                "sha256": policy.sha256,
                "policy_id": policy.policy_id,
                "version": policy.version,
            }
            if policy is not None and policy.signed
            else None
        ),
        "result": result,
    }
    record["verification_id"] = verification_id_for(record)
    record["record_sha256"] = verification_record_hash(record)
    return record


def validate_verification_record(record: object) -> tuple[dict | None, str | None]:
    if not isinstance(record, dict):
        return None, "verification record is not a JSON object"
    if record.get("kind") != RECORD_KIND:
        return None, f"not a verification record (kind={record.get('kind')!r})"
    expected_hash = verification_record_hash(record)
    if record.get("record_sha256") != expected_hash:
        return None, (
            f"record_sha256 {record.get('record_sha256')!r} does not match the record's own bytes "
            f"(recomputed {expected_hash!r}) -- the record was edited after it was written"
        )
    expected_id = verification_id_for(record)
    if record.get("verification_id") != expected_id:
        return None, (
            f"verification_id {record.get('verification_id')!r} does not match its inputs "
            f"(recomputed {expected_id!r})"
        )
    schema = _load_schema("verification-record-schema.json")
    errors = list(make_validator(schema).iter_errors(record))
    if errors:
        return None, "verification record is schema-invalid: " + "; ".join(
            error.message for error in errors
        )
    return record, None


def verification_path(workspace: Path, record: dict) -> Path:
    return workspace / VERIFICATION_DIR_REL / f"{record['verification_id']}.json"


def write_verification_record(workspace: Path, record: dict) -> Path:
    validated, reason = validate_verification_record(record)
    if validated is None:
        raise AcceptanceError(f"refusing to write an invalid verification record: {reason}")
    path = verification_path(workspace, record)
    if path.exists():
        # The deterministic body (everything except `logged_at`) defines the
        # id. An existing record for the same id is the same attestation; do
        # not overwrite it, and do not reject a re-run just because its write
        # timestamp differs (chainlink #284).
        try:
            existing = read_verification_record(path)
        except AcceptanceError as exc:
            raise AcceptanceError(
                f"verification record {path} exists but is unusable: {exc}; refusing to overwrite "
                "an attested record"
            ) from exc
        if existing.get("verification_id") != record.get("verification_id"):
            raise AcceptanceError(
                f"verification record {path} already exists for {existing.get('verification_id')!r}, "
                f"not {record.get('verification_id')!r}: refusing to overwrite an attested record"
            )
        return path
    stamped = dict(record)
    stamped["logged_at"] = datetime.now(timezone.utc).isoformat()
    validated, reason = validate_verification_record(stamped)
    if validated is None:  # pragma: no cover -- the record was just built here
        raise AcceptanceError(f"refusing to write an invalid verification record: {reason}")
    write_atomically(path, json.dumps(stamped, indent=2, sort_keys=True) + "\n")
    return path


def read_verification_record(path: Path) -> dict:
    try:
        record = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise AcceptanceError(f"verification record {path} cannot be read: {exc}") from exc
    validated, reason = validate_verification_record(record)
    if validated is None:
        raise AcceptanceError(f"verification record {path} is not usable: {reason}")
    return validated


def read_verification_records(workspace: Path) -> tuple[list[dict], list[str]]:
    directory = workspace / VERIFICATION_DIR_REL
    if not directory.is_dir():
        return [], []
    records: list[dict] = []
    problems: list[str] = []
    for path in sorted(directory.glob("*.json")):
        try:
            record = read_verification_record(path)
        except AcceptanceError as exc:
            problems.append(str(exc))
            continue
        if "logged_at" not in record:
            # Older records carry no write timestamp. The file's own mtime is
            # the real recorded instant, so ordering by it is not a guess.
            try:
                mtime = path.stat().st_mtime
            except OSError:
                mtime = 0
            record = dict(record)
            record["logged_at"] = datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat()
        records.append(record)
    return records, problems


def verify_artifact(
    workspace: Path,
    *,
    stage: str,
    target: Path,
    draft: Path,
    artifact_kind: str,
    risk_tier: str,
    validator: Callable[[Path, dict], list],
    descriptor: dict,
    descriptor_path: Path,
    author_identity: str,
    author_run_id: str,
    author_model: str | None,
    verifier_identity: str,
    verifier_run_id: str,
    verifier_model: str | None,
    source_commit_value: str,
    ligature_version: str,
    ligature_content_hash: str | None,
    policy: Policy | None,
    gates: Sequence[str] = (),
    gate_runner: Callable[[str], GateResult] | None = None,
    report_paths: Sequence[Path] = (),
) -> dict:
    """Run the implemented acceptance checks and return the record.

    The author/verifier split is enforced here, before any check runs: a
    record naming the same identity or run id as the author is refused, so
    an authoring agent has no path to a passing verification of its own work.
    """
    if not author_identity or not author_run_id:
        raise AcceptanceError("--author and --author-run are required: a verification needs the author identity/run it is checking")
    if not verifier_identity or not verifier_run_id:
        raise AcceptanceError("--verifier and --verifier-run are required")
    # Chainlink #284: a declared verifier-agent/supervisor identity cannot be
    # the author either, and neither can its run id. Without this, an agent
    # could name a verifier's identity as `--author` and then verify its own
    # artifact under the "different identity" rule. Real author attestation
    # (a signed author/stage record) is chainlink #285; this is the structural
    # half available in this slice.
    declared_automation = write_authorization.verifier_agents(
        descriptor
    ) | write_authorization.supervisor_authorities(descriptor)
    for label, value in (("--author", author_identity), ("--author-run", author_run_id)):
        if value in declared_automation:
            raise AcceptanceError(
                f"{label} {value!r} equals a declared verifier-agent/supervisor identity: the "
                "author of an artifact cannot be an automation identity that is allowed to verify "
                "or approve it (chainlink #284; signed author attestation is #285)"
            )
    if author_identity == verifier_identity:
        raise AcceptanceError(
            f"author identity {author_identity!r} equals verifier identity: the authoring agent "
            "cannot verify (or later approve) its own artifact"
        )
    if author_run_id == verifier_run_id:
        raise AcceptanceError(
            f"author run id {author_run_id!r} equals verifier run id: a verification must come "
            "from a different run than the authoring one"
        )
    if not draft.exists():
        raise AcceptanceError(f"staged draft {draft} does not exist")
    try:
        draft_bytes = draft.read_bytes()
        draft_data = json.loads(draft_bytes)
    except (OSError, json.JSONDecodeError) as exc:
        raise AcceptanceError(f"staged draft {draft} cannot be read as JSON: {exc}") from exc
    if not isinstance(draft_data, dict):
        raise AcceptanceError(f"staged draft {draft} must contain a JSON object")
    target_rel = _rel(target, workspace)
    draft_rel = _rel(draft, workspace)

    # The target path is what the validator and the reviewer see. A draft has
    # no review block yet; approve() injects one. Use a deterministic
    # placeholder so verification does not depend on the approval date.
    candidate = json.loads(json.dumps(draft_data))
    candidate.setdefault("review", {"reviewer": f"verifier-agent:{verifier_identity}", "reviewed_at": "1970-01-01"})

    checks: list[dict] = []

    # 1. Reuse the exact validator `approve` dispatches to.
    validation_inputs = {"artifact": sha256_bytes(draft_bytes)}
    try:
        findings = validator(target, candidate)
        errors = _error_findings(findings)
        checks.append(
            {
                "name": "validate",
                "status": "fail" if errors else "pass",
                "detail": None if not errors else _portable("\n".join(_finding_lines(errors)), workspace),
                "inputs": validation_inputs,
            }
        )
    except Exception as exc:  # noqa: BLE001 -- a validator refusal is a failed check, not a crash
        checks.append(
            {
                "name": "validate",
                "status": "fail",
                "detail": _portable(f"validator refused: {exc}", workspace),
                "inputs": validation_inputs,
            }
        )

    # 2. Reuse the read-only write-set check. Only violations naming the
    #    draft/target matter here; unrelated workspace findings are not this
    #    artifact's acceptance question.
    write_set_state = "unknown"
    write_set_detail = None
    try:
        import write_set

        report = write_set.check_write_set(workspace, descriptor, descriptor_path)
        write_set_state = report.state
        relevant = [
            violation
            for violation in report.violations
            if getattr(violation, "path", None) in (target_rel, draft_rel)
        ]
        if report.state == "unknown":
            write_set_detail = report.details
            status = "fail"
        elif relevant:
            write_set_detail = "; ".join(violation.reason for violation in relevant)
            status = "fail"
        else:
            status = "pass"
        checks.append(
            {
                "name": "write-set",
                "status": status,
                "detail": _portable(write_set_detail, workspace),
                "inputs": {"state": write_set_state},
            }
        )
    except Exception as exc:  # noqa: BLE001 -- a check refusal is a failed check, not a crash
        checks.append(
            {
                "name": "write-set",
                "status": "fail",
                "detail": _portable(f"write-set check refused: {exc}", workspace),
                "inputs": {"state": write_set_state},
            }
        )

    # 3. The target must be a protected-root artifact for the verifier lane:
    #    an agent grant is only meaningful for a protected write, and the
    #    policy is a permission to replace the human checkpoint, not to
    #    bypass the write set.
    try:
        write_set_decl = descriptor.get("write_set") if isinstance(descriptor, dict) else {}
        write_set_decl = write_set_decl if isinstance(write_set_decl, dict) else {}
        protected = [p for p in (write_set_decl.get("protected_roots") or []) if isinstance(p, str)]
        allowed = [p for p in (write_set_decl.get("allowed_roots") or []) if isinstance(p, str)]
        protected_by = write_authorization.protecting_pattern(protected, target_rel)
        allowed_by = write_authorization.protecting_pattern(allowed, target_rel)
        if allowed_by is not None:
            status = "fail"
            detail = (
                f"target {target_rel!r} is under allowed_roots pattern {allowed_by!r}; a write there "
                "needs no acceptance grant and is not a stage-acceptance decision"
            )
        elif protected_by is None:
            status = "fail"
            detail = (
                f"target {target_rel!r} is not covered by any protected_roots pattern; agent "
                "acceptance is only defined for a protected stage artifact"
            )
        else:
            status = "pass"
            detail = f"protected by {protected_by!r}"
        checks.append(
            {
                "name": "protected-target",
                "status": status,
                "detail": _portable(detail, workspace),
                "inputs": {"target": sha256_text(target_rel)},
            }
        )
    except Exception as exc:  # noqa: BLE001 -- a protection refusal is a failed check, not a crash
        checks.append(
            {
                "name": "protected-target",
                "status": "fail",
                "detail": _portable(f"protection check refused: {exc}", workspace),
                "inputs": {"target": sha256_text(target_rel)},
            }
        )

    # 4. Byte-compare the staged body against the canonical target, modulo
    #    review, so an approval that only adds a review block does not look
    #    like a content change and a real content change cannot hide.
    canonical_hash: str | None = None
    body_hash = _body_sha256(draft_data)
    if target.exists():
        try:
            target_bytes = target.read_bytes()
            target_data = json.loads(target_bytes)
            canonical_hash = sha256_bytes(target_bytes)
            if _body_sha256(target_data) == body_hash:
                status = "pass"
                detail = "staged body matches the canonical target modulo review"
            else:
                status = "fail"
                detail = "staged body differs from the canonical target modulo review"
        except (OSError, json.JSONDecodeError) as exc:
            status = "fail"
            detail = f"canonical target {target_rel} cannot be read for byte-compare: {exc}"
    else:
        status = "pass"
        detail = "new artifact (no canonical target yet)"
    checks.append(
        {
            "name": "canonical-body",
            "status": status,
            "detail": _portable(detail, workspace),
            "inputs": {"body_sha256_modulo_review": body_hash, "canonical_sha256": canonical_hash or ""},
        }
    )

    # 5. No weakened promises against the prior version.
    if target.exists():
        try:
            prior = json.loads(target.read_text())
            missing = sorted(_gather_obligations(prior) - _gather_obligations(draft_data))
            status = "fail" if missing else "pass"
            detail = (
                "weakened/missing declarations: " + ", ".join(missing)
                if missing
                else "no ensures/guarantee/constraint was dropped"
            )
        except (OSError, json.JSONDecodeError) as exc:
            status = "fail"
            detail = f"prior version cannot be read for comparison: {exc}"
    else:
        status = "pass"
        detail = "new artifact (nothing to weaken)"
    checks.append(
        {
            "name": "ensures-not-weakened",
            "status": status,
            "detail": _portable(detail, workspace),
            "inputs": {"body_sha256_modulo_review": body_hash},
        }
    )

    # 6. Existing workspace gates, stage-shaped by default.
    gate_reports: dict[str, str] = {}
    for gate in gates:
        if gate_runner is None:
            checks.append(
                {
                    "name": f"gate:{gate}",
                    "status": "not-applicable",
                    "detail": "no gate runner was supplied by this caller",
                    "inputs": {},
                }
            )
            gate_reports[gate] = sha256_text("no-gate-runner")
            continue
        try:
            outcome = gate_runner(gate)
        except Exception as exc:  # noqa: BLE001 -- a gate refusal is a failed check, not a crash
            checks.append(
                {
                    "name": f"gate:{gate}",
                    "status": "fail",
                    "detail": _portable(f"gate refused: {exc}", workspace),
                    "inputs": {"gate": sha256_text(gate)},
                }
            )
            gate_reports[gate] = sha256_text(f"refused:{exc}")
            continue
        findings = list(getattr(outcome, "findings", ()) or ())
        not_applicable = getattr(outcome, "not_applicable_reason", None)
        errors = _error_findings(findings)
        if not_applicable:
            status = "not-applicable"
            detail = not_applicable
        elif errors:
            status = "fail"
            detail = "\n".join(_finding_lines(errors))
        else:
            status = "pass"
            detail = f"{getattr(outcome, 'discovered', 0)} item(s) checked"
        gate_reports[gate] = sha256_text(canonical_json(_finding_lines(findings)))
        checks.append(
            {
                "name": f"gate:{gate}",
                "status": status,
                "detail": _portable(detail, workspace),
                "inputs": {"gate_report": gate_reports[gate]},
            }
        )

    # 7. Explicit report hashes.
    reports: dict[str, str] = {}
    for report_path in report_paths:
        rel = _rel(report_path, workspace)
        if not report_path.exists():
            raise AcceptanceError(f"--report {report_path} does not exist")
        reports[rel] = sha256_file(report_path)

    inputs = {
        "artifact_sha256": sha256_bytes(draft_bytes),
        "source_commit": source_commit_value,
        "reports": reports,
        "gate_reports": gate_reports,
        "ligature_content_hash": ligature_content_hash,
    }

    return build_verification_record(
        stage=stage,
        artifact_rel=target_rel,
        artifact_sha256=inputs["artifact_sha256"],
        artifact_kind=artifact_kind,
        risk_tier=risk_tier,
        body_sha256=body_hash,
        canonical_sha256=canonical_hash,
        author_identity=author_identity,
        author_run_id=author_run_id,
        author_model=author_model,
        verifier_identity=verifier_identity,
        verifier_run_id=verifier_run_id,
        verifier_model=verifier_model,
        source_commit_value=source_commit_value,
        ligature_version=ligature_version,
        ligature_content_hash=ligature_content_hash,
        checks=checks,
        inputs=inputs,
        policy=policy,
    )


# ---------------------------------------------------------------------------
# Approval audit
# ---------------------------------------------------------------------------
_APPROVAL_BINDING_FIELDS = (
    "stage",
    "artifact",
    "author",
    "verifier",
    "verification_record",
    "policy",
    "grant_id",
    "review",
    "result",
)


def _approval_binding(record: dict) -> dict:
    return {name: record.get(name) for name in _APPROVAL_BINDING_FIELDS}


def approval_hash(record: dict) -> str:
    return sha256_text(canonical_json(_approval_binding(record)))


def approval_id_for(record: dict) -> str:
    digest = hashlib.sha256(
        canonical_json({"kind": APPROVAL_KIND, **_approval_binding(record)}).encode("utf-8")
    ).hexdigest()
    return "AA-" + digest[:16]


def approval_ledger_path(workspace: Path) -> Path:
    return workspace / APPROVAL_LEDGER_REL


def build_approval_record(
    *,
    stage: str,
    artifact_path: str,
    artifact_sha256: str,
    artifact_kind: str,
    risk_tier: str,
    author_identity: str,
    author_run_id: str,
    verifier_identity: str,
    verifier_run_id: str,
    verification_id: str,
    verification_path_rel: str,
    verification_sha256: str,
    policy: Policy,
    authority: str,
    grant_id: str,
    reviewer: str,
    reviewed_at: str,
) -> dict:
    if policy.path is None or policy.sha256 is None or policy.policy_id is None or policy.version is None:
        raise AcceptanceError("an approval row requires a signed acceptance policy")
    record = {
        "kind": APPROVAL_KIND,
        "schema_version": SCHEMA_VERSION,
        "stage": stage,
        "artifact": {
            "path": artifact_path,
            "sha256": artifact_sha256,
            "kind": artifact_kind,
            "risk_tier": risk_tier,
        },
        "author": {"identity": author_identity, "run_id": author_run_id},
        "verifier": {"identity": verifier_identity, "run_id": verifier_run_id},
        "verification_record": {
            "id": verification_id,
            "path": verification_path_rel,
            "sha256": verification_sha256,
        },
        "policy": {
            "path": policy.rel_path,
            "sha256": policy.sha256,
            "policy_id": policy.policy_id,
            "version": policy.version,
            "authority": authority,
        },
        "grant_id": grant_id,
        "review": {"reviewer": reviewer, "reviewed_at": reviewed_at},
        "result": "approved",
        "logged_at": datetime.now(timezone.utc).isoformat(),
    }
    record["approval_id"] = approval_id_for(record)
    record["approval_hash"] = approval_hash(record)
    return record


def validate_approval_record(record: object) -> dict:
    """Validate one approval row without appending it.

    Chainlink #284 builds and validates the row BEFORE promotion, so a row
    that cannot be audited cannot promote an artifact in the first place.
    """
    if not isinstance(record, dict):
        raise AcceptanceError("approval row is not a JSON object")
    schema = _load_schema("acceptance-approval-schema.json")
    errors = list(make_validator(schema).iter_errors(record))
    if errors:
        raise AcceptanceError(
            "refusing to append an invalid acceptance approval: "
            + "; ".join(error.message for error in errors)
        )
    if record.get("approval_hash") != approval_hash(record):
        raise AcceptanceError("approval row does not hash to its own binding")
    if record.get("approval_id") != approval_id_for(record):
        raise AcceptanceError("approval id does not match its binding")
    return record


def append_approval(workspace: Path, record: dict) -> Path:
    validate_approval_record(record)
    path = approval_ledger_path(workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as stream:
        stream.write(json.dumps(record, sort_keys=True) + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    return path


def read_approvals(workspace: Path) -> tuple[list[dict], list[str]]:
    path = approval_ledger_path(workspace)
    try:
        text = path.read_text()
    except FileNotFoundError:
        return [], []
    except (OSError, UnicodeDecodeError) as exc:
        return [], [f"acceptance approval ledger {path} cannot be read: {exc}"]

    entries: list[dict] = []
    problems: list[str] = []
    schema = _load_schema("acceptance-approval-schema.json")
    validator = make_validator(schema)
    for lineno, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError as exc:
            problems.append(f"acceptance approval ledger {path} line {lineno} is not valid JSON: {exc}")
            continue
        if not isinstance(entry, dict) or entry.get("kind") != APPROVAL_KIND:
            continue
        errors = list(validator.iter_errors(entry))
        if errors:
            problems.append(
                f"acceptance approval ledger {path} line {lineno} is schema-invalid: "
                + "; ".join(error.message for error in errors)
            )
            continue
        if entry.get("approval_hash") != approval_hash(entry):
            problems.append(
                f"acceptance approval ledger {path} line {lineno} does not hash to its own binding "
                "-- the row was edited after it was recorded"
            )
            continue
        if entry.get("approval_id") != approval_id_for(entry):
            problems.append(
                f"acceptance approval ledger {path} line {lineno} approval_id does not match its binding"
            )
            continue
        entries.append(entry)
    return entries, problems


# ---------------------------------------------------------------------------
# Pending-human escalation
# ---------------------------------------------------------------------------
def pending_dir(workspace: Path) -> Path:
    return workspace / PENDING_DIR_REL


def _slug(rel: str) -> str:
    value = re.sub(r"[^A-Za-z0-9._-]+", "_", rel).strip("._")
    return value[-120:] or "artifact"


def _preview_script(command: str, reason: str) -> str:
    """The DRY=1 pending-human script.

    Chainlink #284: `cmd` is assigned with `shlex.quote`, so the string is a
    single-quoted literal. In particular `$REVIEWER` stays literal under
    `set -eu` on the DRY=1 preview path (it used to be expanded at assignment
    time and abort when unset). On the DRY=0 path the variable is required and
    expanded by the inner `sh -c`, where a reviewer value containing a quote or
    a path containing `$`/backticks cannot change the parse.
    """
    return (
        "#!/bin/sh\n"
        "# Generated by Ligature for a human-required acceptance step (chainlink #283).\n"
        f"# Reason: {reason.replace(chr(10), ' ')}\n"
        "set -eu\n"
        ': "${DRY:=1}"\n'
        f"cmd={shlex.quote(command)}\n"
        'if [ "$DRY" = 1 ]; then\n'
        "  printf '%s\\n' \"$cmd\"\n"
        "  exit 0\n"
        "fi\n"
        + (
            ': "${REVIEWER:?set REVIEWER to your human identity}"\n'
            if "$REVIEWER" in command
            else ""
        )
        + 'exec sh -c "$cmd"\n'
    )


def write_pending_step(
    workspace: Path,
    *,
    stage: str,
    artifact_path: str,
    artifact_sha256: str,
    reason: str,
    command: str,
    policy: Policy | None,
    verification_id: str | None = None,
    directory: Path | None = None,
) -> tuple[Path, Path]:
    """Write one pending-human record and its DRY=1 preview script.

    The script defaults to a no-write preview. A human runs
    `DRY=0 REVIEWER=<name> ./script.sh` to execute the command named in the
    record. The record never claims the step is approved.
    """
    base = directory or pending_dir(workspace)
    slug = f"{_slug(stage)}.{_slug(artifact_path)}"
    record_path = base / f"{slug}.json"
    script_path = base / f"{slug}.sh"
    record = {
        "kind": "ligature.pending-human-step",
        "schema_version": SCHEMA_VERSION,
        "stage": stage,
        "artifact": {"path": artifact_path, "sha256": artifact_sha256},
        "reason": reason,
        "command": command,
        "script": _rel(script_path, workspace),
        "dry_run_default": True,
        "verification_record": verification_id,
        "policy": (
            {
                "path": policy.rel_path,
                "sha256": policy.sha256,
                "policy_id": policy.policy_id,
                "version": policy.version,
            }
            if policy is not None and policy.signed
            else None
        ),
    }
    write_atomically(record_path, json.dumps(record, indent=2, sort_keys=True) + "\n")
    write_atomically(script_path, _preview_script(command, reason))
    os.chmod(script_path, 0o755)
    return record_path, script_path
