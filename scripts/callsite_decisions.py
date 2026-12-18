#!/usr/bin/env python3
"""Stage 8A call-site risk decisions: the sanctioned writer (chainlink #211).

G16's policy is three-valued (plan.md §9.1): critical/high block, medium is a
*human decision*, low is a visible accepted limitation. There was no sanctioned
verb for that human decision -- the only route was hand-editing the generated
``ci/results/c_static/<crate>.json`` report and setting ``risk_tier_source:
human`` plus a ``risk_review`` block. That left the decision with no audit
trail at all, distinguishable from a hand-edit no other human checkpoint
accepts (``approve``/``review_log.jsonl``, ``record-ruling``/
``human_rulings.jsonl``, ``authorize-write --issuer-kind human``).

This module owns the missing writer and the provenance check that makes it
load-bearing:

* ``ligature decide-callsites --decisions <file> --reviewer <name>
  [--issuer-kind human] [--decided-at YYYY-MM-DD]`` reads a decisions file,
  validates every ``callsite_id`` against a *currently valid* C_static report
  (fail-closed on unknown or stale ids -- a stale source binding makes the
  report invalid before this command will write into it), writes ``risk_tier``
  / ``risk_tier_source: human`` / ``risk_review`` (including the rationale
  the artifact previously had nowhere to keep), and appends one entry to
  ``ci/results/callsite_decisions.jsonl`` hashing the exact reviewed set.
* ``validate-callsites`` G1b calls :func:`decision_gaps` and rejects a report
  whose human tiers have no matching ledger entry. A hand-edited
  ``risk_tier_source: human`` therefore stops being a valid report, which is
  what keeps the decision a recorded human event rather than a writable field.

The trust model is the same audit-trail model every other checkpoint uses: it
is not a cryptographic signature, and an agent able to run the command could
still name a human. What it forecloses is the *silent* path -- a tier moving
without a named reviewer, a date, a rationale, and a ledger entry bound to the
exact decision.

Chainlink #292 adds one bounded agent lane: with `--issuer-kind verifier-agent`
(and `--verification-id`/`--policy`), a verifier-agent may record **low-tier**
decisions only, under a signed policy that allows `callsite-risk-decision` at
`low`, with a passing separated verification record under that same policy.
The ledger entry and the report's review block then carry the verification
record id and policy hash; medium/high/critical decisions stay human-required.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path

from atomic_write import write_atomically

DECISION_LOG_RELATIVE = Path("ci") / "results" / "callsite_decisions.jsonl"

DECISION_ENTRY_KIND = "callsite-risk-decisions"
DECISION_SCHEMA_VERSION = "1.0"
DECISION_TIERS = ("critical", "high", "medium", "low")
ISSUER_KIND_HUMAN = "human"
#: Chainlink #292: a low-tier call-site decision may be made by a
#: verifier-agent under a signed policy rule. Medium/high/critical decisions
#: stay human.
ISSUER_KIND_VERIFIER_AGENT = "verifier-agent"
ISSUER_KINDS = (ISSUER_KIND_HUMAN, ISSUER_KIND_VERIFIER_AGENT)

#: The winning tier a verifier-agent may record. Evaluated per decision, not
#: per report: a batch that includes a medium/high/critical decision is
#: refused for the verifier lane.
VERIFIER_AGENT_MAX_TIER = "low"

#: The accepted-policy artifact kind a call-site decision is governed by.
CALLSITE_POLICY_KIND = "callsite-risk-decision"

#: Chainlink #296: a call-site verifier-agent verification is bound to exactly
#: one proposed decision batch. The batch manifest lives under
#: ``record.inputs.callsite_decisions`` and is covered by the record id/hash.
CALLSITE_BATCH_MANIFEST_FIELD = "callsite_decisions"
CALLSITE_BATCH_MANIFEST_VERSION = 1
CALLSITE_DECISION_STAGE = "stage-8a"

_DECISION_FIELDS = frozenset({"callsite_id", "risk_tier", "tier", "rationale", "report_id"})
_DOCUMENT_FIELDS = frozenset({"schema_version", "decisions"})
_LEDGER_DECISION_FIELDS = frozenset({"report_id", "callsite_id", "risk_tier", "rationale"})
_MANIFEST_FIELDS = frozenset({"version", "decisions", "reports"})
_SHA256_PREFIX = "sha256:"


class CallsiteDecisionError(Exception):
    """A refusal from ``decide-callsites`` or an unreadable decision ledger.

    Carries the one line the command prints; nothing is written when this is
    raised before the apply phase.
    """


class SpotCheckRequired(CallsiteDecisionError):
    """A sampled verifier-agent decision has no human spot-check yet.

    Chainlink #297. Raised by the shared preflight (so a direct caller is
    refused too, not just the CLI) carrying the exact artifact/policy binding
    the caller needs to write the pending-human remedy.
    """

    def __init__(
        self,
        message: str,
        *,
        verification_id: str,
        policy,
        artifact: dict,
        batch_id: str | None = None,
    ):
        super().__init__(message)
        self.verification_id = verification_id
        self.policy = policy
        self.artifact = artifact
        self.batch_id = batch_id


class SpotCheckRejected(CallsiteDecisionError):
    """A human rejected this exact spot-check binding; the refusal is terminal.

    Chainlink #297. No confirmation remedy is emitted: only a fresh
    verification (a new ``verify-stage stage-8a`` record) or explicit human
    adjudication can move the decision forward.
    """

    def __init__(self, message: str, *, verification_id: str):
        super().__init__(message)
        self.verification_id = verification_id


def decision_log_path(workspace_root: Path) -> Path:
    """Where recorded call-site risk decisions live.

    Workspace-scoped, beside ``review_log.jsonl`` and ``human_rulings.jsonl``
    (plan.md §16), and public so the writer and the validator cannot drift
    apart on the path -- the cwd-relative lesson #45/#82 applies here too.
    """
    return workspace_root / DECISION_LOG_RELATIVE


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def _require_nonempty_text(value: object, field: str, context: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CallsiteDecisionError(f"{context}: {field} must be a non-empty string")
    return value


def _require_date(value: object, field: str) -> str:
    text = _require_nonempty_text(value, field, "call-site decision")
    try:
        if datetime.strptime(text, "%Y-%m-%d").strftime("%Y-%m-%d") != text:
            raise ValueError(text)
    except (TypeError, ValueError):
        raise CallsiteDecisionError(f"{field} {text!r} must be a YYYY-MM-DD date")
    return text


def _normalize_decision(item: object, index: int) -> dict:
    context = f"decisions[{index}]"
    if not isinstance(item, dict):
        raise CallsiteDecisionError(f"{context} must be a JSON object")
    unknown = set(item) - _DECISION_FIELDS
    if unknown:
        raise CallsiteDecisionError(
            f"{context}: unknown field(s) {sorted(unknown)!r}; expected "
            f"{sorted(_DECISION_FIELDS)!r}"
        )
    callsite_id = _require_nonempty_text(item.get("callsite_id"), "callsite_id", context)

    tier = item.get("risk_tier")
    alias = item.get("tier")
    if tier is not None and alias is not None and tier != alias:
        raise CallsiteDecisionError(
            f"{context}: risk_tier {tier!r} and tier {alias!r} disagree -- give one tier"
        )
    tier = tier if tier is not None else alias
    if tier not in DECISION_TIERS:
        raise CallsiteDecisionError(
            f"{context}: tier {tier!r} must be one of {', '.join(DECISION_TIERS)}"
        )

    rationale = _require_nonempty_text(item.get("rationale"), "rationale", context)
    decision = {
        "callsite_id": callsite_id,
        "risk_tier": tier,
        "rationale": rationale,
    }
    if item.get("report_id") is not None:
        decision["report_id"] = _require_nonempty_text(item.get("report_id"), "report_id", context)
    return decision


def parse_decisions(document: object) -> list[dict]:
    """Validate the decisions file's shape and return normalized decisions.

    Strict about unknown fields so a typo (``tierr``) cannot silently change
    the meaning of an entry: the command's whole value is that the reviewed
    set is exactly what the file says.
    """
    if not isinstance(document, dict):
        raise CallsiteDecisionError("decisions file must contain a JSON object")
    unknown = set(document) - _DOCUMENT_FIELDS
    if unknown:
        raise CallsiteDecisionError(
            f"decisions file: unknown field(s) {sorted(unknown)!r}; expected "
            f"{sorted(_DOCUMENT_FIELDS)!r}"
        )
    version = document.get("schema_version", DECISION_SCHEMA_VERSION)
    if version != DECISION_SCHEMA_VERSION:
        raise CallsiteDecisionError(
            f"decisions file schema_version {version!r} is not {DECISION_SCHEMA_VERSION!r}"
        )
    raw = document.get("decisions")
    if not isinstance(raw, list) or not raw:
        raise CallsiteDecisionError("decisions file must carry a non-empty `decisions` array")

    decisions = [_normalize_decision(item, index) for index, item in enumerate(raw)]

    seen: dict[str, int] = {}
    for index, decision in enumerate(decisions):
        # An entry with an explicit report_id disambiguates the same callsite_id
        # in two crates; without one, two entries naming one id are ambiguous
        # at the file level and are refused here rather than resolved by
        # iteration order later.
        key = decision["callsite_id"]
        if "report_id" not in decision and key in seen:
            raise CallsiteDecisionError(
                f"decisions file names {key!r} more than once without a report_id; "
                "give each entry its report_id to decide the same id in two reports"
            )
        seen[key] = index
    return decisions


def load_decisions_file(path: Path) -> list[dict]:
    try:
        text = path.read_text()
    except OSError as e:
        raise CallsiteDecisionError(f"decisions file {path} cannot be read: {e}")
    try:
        document = json.loads(text)
    except json.JSONDecodeError as e:
        raise CallsiteDecisionError(f"decisions file {path} is not valid JSON: {e}")
    return parse_decisions(document)


def _ordered_decisions(decisions: list[dict]) -> list[dict]:
    """One canonical order for the hash and the ledger entry: (report_id,
    callsite_id). Sorting is what makes the hash independent of the order a
    human happened to list the decisions in."""
    normalized = [
        {
            "report_id": decision["report_id"],
            "callsite_id": decision["callsite_id"],
            "risk_tier": decision["risk_tier"],
            "rationale": decision["rationale"],
        }
        for decision in decisions
    ]
    return sorted(normalized, key=lambda item: (item["report_id"], item["callsite_id"]))


def decisions_hash(
    reviewer: str,
    issuer_kind: str,
    decided_at: str,
    decisions: list[dict],
    *,
    verification_id: str | None = None,
    policy_sha256: str | None = None,
) -> str:
    """SHA-256 over the exact reviewed binding.

    The ledger is an audit trail, not a signature (the same model
    ``human_rulings.jsonl`` and ``review_log.jsonl`` use), but binding the
    hash to reviewer/date/tiers/rationales means a damaged or partially
    edited line is detectable on read instead of silently authoritative.
    Chainlink #292: a verifier-agent entry also binds the verification
    record id and signed-policy hash it relied on.
    """
    payload = {
        "reviewer": reviewer,
        "issuer_kind": issuer_kind,
        "decided_at": decided_at,
        "decisions": _ordered_decisions(decisions),
    }
    if verification_id is not None:
        payload["verification_id"] = verification_id
    if policy_sha256 is not None:
        payload["policy_sha256"] = policy_sha256
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _sha256_bytes(data: bytes) -> str:
    return _SHA256_PREFIX + hashlib.sha256(data).hexdigest()


def _valid_sha256(value: object) -> bool:
    if not isinstance(value, str) or not value.startswith(_SHA256_PREFIX):
        return False
    digest = value[len(_SHA256_PREFIX):]
    return len(digest) == 64 and all(character in "0123456789abcdef" for character in digest)


def workspace_relative(path: Path, workspace_root: Path) -> str:
    """One canonical workspace-relative spelling for a report path.

    The manifest must not embed an absolute checkout root (the record is
    replayable in a clean archive), and a report outside the workspace has no
    legitimate place in it.
    """
    try:
        return path.resolve().relative_to(workspace_root.resolve()).as_posix()
    except ValueError:
        raise CallsiteDecisionError(
            f"C_static report {path} is outside the workspace {workspace_root}; a decision "
            "batch cannot bind a report it does not own"
        )


def _manifest_decisions(resolved: list[tuple[Path, dict, dict, dict]]) -> list[dict]:
    return _ordered_decisions([
        {
            "report_id": report["report_id"],
            "callsite_id": record["callsite_id"],
            "risk_tier": decision["risk_tier"],
            "rationale": decision["rationale"],
        }
        for _path, report, record, decision in resolved
    ])


def batch_manifest(
    workspace_root: Path,
    resolved: list[tuple[Path, dict, dict, dict]],
) -> dict:
    """The exact decision batch a verification record authorizes (chainlink #296).

    Versioned so a future record shape can be refused rather than guessed at.
    ``decisions`` is the resolved, canonically sorted ``(report_id,
    callsite_id, risk_tier, rationale)`` set; ``reports`` pins every affected
    C_static report's workspace-relative path and pre-write SHA-256. Both are
    part of the verification record's deterministic body, so substituting a
    rationale, adding/removing a target or changing a report's bytes makes the
    record inapplicable.
    """
    reports: dict[str, str] = {}
    for path, _report, _record, _decision in resolved:
        relative = workspace_relative(path, workspace_root)
        try:
            data = path.read_bytes()
        except OSError as e:
            raise CallsiteDecisionError(
                f"cannot read C_static report {path} for the decision batch manifest: {e}"
            )
        reports[relative] = _sha256_bytes(data)
    return {
        "version": CALLSITE_BATCH_MANIFEST_VERSION,
        "decisions": _manifest_decisions(resolved),
        "reports": dict(sorted(reports.items())),
    }


def manifest_problem(manifest: object) -> str | None:
    """Why *manifest* is not a usable version-1 decision batch, or None.

    A record that predates #296 (or one hand-built to avoid the binding) has
    no manifest and is refused rather than treated as authorizing anything.
    """
    if not isinstance(manifest, dict):
        return "the verification record carries no call-site decision batch manifest"
    if set(manifest) != _MANIFEST_FIELDS:
        return (
            f"the call-site decision batch manifest fields are {sorted(manifest)!r}, expected "
            f"{sorted(_MANIFEST_FIELDS)!r}"
        )
    if manifest.get("version") != CALLSITE_BATCH_MANIFEST_VERSION:
        return (
            f"the call-site decision batch manifest version {manifest.get('version')!r} is not "
            f"{CALLSITE_BATCH_MANIFEST_VERSION!r}"
        )
    decisions = manifest.get("decisions")
    if not isinstance(decisions, list) or not decisions:
        return "the call-site decision batch manifest carries no decisions"
    for index, decision in enumerate(decisions):
        if not isinstance(decision, dict) or set(decision) != _LEDGER_DECISION_FIELDS:
            return f"call-site decision batch manifest decisions[{index}] is malformed"
        if not all(
            isinstance(decision.get(field), str) and decision.get(field).strip()
            for field in _LEDGER_DECISION_FIELDS
        ):
            return f"call-site decision batch manifest decisions[{index}] has an empty field"
        if decision.get("risk_tier") not in DECISION_TIERS:
            return (
                f"call-site decision batch manifest decisions[{index}] tier "
                f"{decision.get('risk_tier')!r} is not a decision tier"
            )
    reports = manifest.get("reports")
    if not isinstance(reports, dict) or not reports:
        return "the call-site decision batch manifest carries no C_static report bindings"
    for relative, digest in reports.items():
        if not isinstance(relative, str) or not relative.strip() or Path(relative).is_absolute():
            return (
                f"call-site decision batch manifest report path {relative!r} is not "
                "workspace-relative"
            )
        parts = Path(relative).parts
        if any(part in ("..", "") for part in parts):
            return (
                f"call-site decision batch manifest report path {relative!r} escapes the "
                "workspace"
            )
        if not _valid_sha256(digest):
            return (
                f"call-site decision batch manifest report {relative!r} has an invalid "
                f"SHA-256 {digest!r}"
            )
    return None


def _normalized_manifest(manifest: dict) -> dict:
    return {
        "version": manifest["version"],
        "decisions": sorted(
            manifest["decisions"],
            key=lambda item: (item["report_id"], item["callsite_id"]),
        ),
        "reports": dict(sorted(manifest["reports"].items())),
    }


def manifest_mismatch(expected: dict, recorded: dict) -> str | None:
    """The one line naming why *recorded* does not authorize *expected*.

    Compares the whole binding, not just one field: a changed rationale, an
    added or removed target, a different report path and changed report bytes
    all refuse, rather than applying the part that happens to still match.
    """
    expected = _normalized_manifest(expected)
    recorded = _normalized_manifest(recorded)
    if recorded["version"] != expected["version"]:
        return (
            f"the verification record's decision batch version {recorded['version']!r} is not "
            f"{expected['version']!r}"
        )
    if recorded["decisions"] != expected["decisions"]:
        recorded_keys = {
            (item["report_id"], item["callsite_id"]): item for item in recorded["decisions"]
        }
        expected_keys = {
            (item["report_id"], item["callsite_id"]): item for item in expected["decisions"]
        }
        added = sorted(set(recorded_keys) - set(expected_keys))
        removed = sorted(set(expected_keys) - set(recorded_keys))
        changed = sorted(
            key
            for key in set(recorded_keys) & set(expected_keys)
            if recorded_keys[key] != expected_keys[key]
        )
        details: list[str] = []
        if added:
            details.append(f"verification batch adds {added!r}")
        if removed:
            details.append(f"verification batch omits {removed!r}")
        if changed:
            details.append(f"decision changed for {changed!r}")
        return (
            "the verification record does not authorize this decision batch: "
            + "; ".join(details or ["the resolved decision set differs"])
        )
    if recorded["reports"] != expected["reports"]:
        added = sorted(set(recorded["reports"]) - set(expected["reports"]))
        removed = sorted(set(expected["reports"]) - set(recorded["reports"]))
        changed = sorted(
            relative
            for relative in set(recorded["reports"]) & set(expected["reports"])
            if recorded["reports"][relative] != expected["reports"][relative]
        )
        details = []
        if added:
            details.append(f"verification batch pins extra report(s) {added!r}")
        if removed:
            details.append(f"verification batch omits report(s) {removed!r}")
        if changed:
            details.append(f"C_static report bytes changed for {changed!r}")
        return (
            "the verification record's C_static report binding does not match the current "
            "reports: " + "; ".join(details or ["the report set differs"])
        )
    return None


def resolve_decision_batch(
    workspace_root: Path,
    reports: list[tuple[Path, dict]],
    decisions: list[dict],
) -> tuple[list[tuple[Path, dict, dict, dict]], dict]:
    """Resolve decisions against reports and return them with their manifest.

    Public so ``verify-stage`` builds the manifest the writer will recompute;
    both sides call this one function, so the record and the consumption check
    cannot drift apart.
    """
    resolved = _resolve_targets(decisions, reports)
    return resolved, batch_manifest(workspace_root, resolved)


def _report_index(reports: list[tuple[Path, dict]]) -> tuple[dict, dict]:
    by_identity: dict[tuple[str, str], tuple[Path, dict, dict]] = {}
    by_callsite: dict[str, list[tuple[str, Path, dict, dict]]] = {}
    for path, report in reports:
        report_id = report["report_id"]
        for record in report["callsites"]:
            identity = (report_id, record["callsite_id"])
            by_identity[identity] = (path, report, record)
            by_callsite.setdefault(record["callsite_id"], []).append(
                (report_id, path, report, record)
            )
    return by_identity, by_callsite


def _resolve_targets(
    decisions: list[dict], reports: list[tuple[Path, dict]]
) -> list[tuple[Path, dict, dict, dict]]:
    by_identity, by_callsite = _report_index(reports)
    resolved: list[tuple[Path, dict, dict, dict]] = []
    seen: set[tuple[str, str]] = set()
    for decision in decisions:
        callsite_id = decision["callsite_id"]
        report_id = decision.get("report_id")
        if report_id is not None:
            target = by_identity.get((report_id, callsite_id))
            if target is None:
                raise CallsiteDecisionError(
                    f"{callsite_id}: no such call site in report {report_id!r} -- "
                    "decide only ids present in a currently valid C_static report "
                    "(run `ligature validate-callsites` if the report is stale)"
                )
            path, report, record = target
        else:
            candidates = by_callsite.get(callsite_id, [])
            if not candidates:
                raise CallsiteDecisionError(
                    f"{callsite_id}: no such call site in any currently valid C_static report -- "
                    "a decision cannot name an unknown or stale id; run "
                    "`ligature validate-callsites` and `ligature extract-c-static` if the "
                    "observation is stale"
                )
            if len(candidates) > 1:
                report_ids = sorted(candidate[0] for candidate in candidates)
                raise CallsiteDecisionError(
                    f"{callsite_id}: appears in more than one report {report_ids!r} -- "
                    "give this decision an explicit `report_id`"
                )
            report_id, path, report, record = candidates[0]

        identity = (report["report_id"], callsite_id)
        if identity in seen:
            raise CallsiteDecisionError(
                f"{callsite_id}: decided more than once for report {report['report_id']!r}"
            )
        seen.add(identity)

        if record["call_class"] == "definite-direct-call":
            raise CallsiteDecisionError(
                f"{callsite_id}: is a definite-direct-call, which has no unresolved risk to "
                "tier (risk_tier_source is `not-applicable`)"
            )
        if record.get("risk_tier_source") not in ("extractor-default", "human", "verifier-agent"):
            raise CallsiteDecisionError(
                f"{callsite_id}: risk_tier_source {record.get('risk_tier_source')!r} is not a "
                "tier the report assigns to an unresolved call site"
            )
        resolved.append((path, report, record, decision))
    return resolved


def _ledger_entry(
    reviewer: str,
    issuer_kind: str,
    decided_at: str,
    resolved: list[tuple[Path, dict, dict, dict]],
    *,
    verification_id: str | None = None,
    policy_sha256: str | None = None,
) -> dict:
    decisions = [
        {
            "report_id": report["report_id"],
            "callsite_id": record["callsite_id"],
            "risk_tier": decision["risk_tier"],
            "rationale": decision["rationale"],
        }
        for _path, report, record, decision in resolved
    ]
    decisions = _ordered_decisions(decisions)
    entry = {
        "kind": DECISION_ENTRY_KIND,
        "reviewer": reviewer,
        "issuer_kind": issuer_kind,
        "decided_at": decided_at,
        "logged_at": datetime.now(timezone.utc).isoformat(),
        "decisions": decisions,
        "decisions_hash": decisions_hash(
            reviewer,
            issuer_kind,
            decided_at,
            decisions,
            verification_id=verification_id,
            policy_sha256=policy_sha256,
        ),
    }
    if verification_id is not None:
        entry["verification_id"] = verification_id
    if policy_sha256 is not None:
        entry["policy_sha256"] = policy_sha256
    return entry


def _validate_verifier_lane(
    decisions: list[dict],
    reviewer: str,
    verification_record: dict | None,
    policy,
    *,
    workspace_root: Path | None = None,
    descriptor: dict | None = None,
) -> tuple[str, str, dict]:
    """Validate the chainlink #292/#296 low-tier call-site verifier lane.

    Returns the ``(verification_id, policy_sha256, batch_manifest)`` the
    decision must carry. Refuses anything that would widen it: a non-low
    decision, a policy that does not allow low-tier call-site decisions, a
    missing/non-passing record, a different policy, a record that is not
    itself a stage-8a low-tier ``callsite-risk-decision`` verification, a
    record with no #296 batch manifest, or an author/verifier split that is
    not separated.
    """
    # Lazy import keeps this module usable by callers that do not load the
    # whole acceptance-policy engine (and avoids a module-level cycle through
    # write_authorization).
    import acceptance_policy

    if policy is None or not policy.signed or policy.revoked:
        raise CallsiteDecisionError(
            "--issuer-kind verifier-agent requires a current signed acceptance policy: sign one "
            "with `ligature sign-acceptance-policy --reviewer <human> ...` and pass --policy"
        )
    decision = acceptance_policy.policy_decision(
        policy,
        CALLSITE_POLICY_KIND,
        VERIFIER_AGENT_MAX_TIER,
        lane=acceptance_policy.Lane.CALLSITE_DECISION,
    )
    if decision != acceptance_policy.AUTHORITY_VERIFIER:
        raise CallsiteDecisionError(
            f"the signed policy says {CALLSITE_POLICY_KIND!r} at "
            f"{VERIFIER_AGENT_MAX_TIER!r} is {decision}, not verifier-agent-allowed; a "
            "verifier-agent cannot make this call-site decision"
        )
    not_low = sorted(
        {item["risk_tier"] for item in decisions if item["risk_tier"] != VERIFIER_AGENT_MAX_TIER}
    )
    if not_low:
        raise CallsiteDecisionError(
            "a verifier-agent may only make low-tier call-site decisions; "
            f"{', '.join(not_low)} decisions stay human-required"
        )
    if verification_record is None:
        raise CallsiteDecisionError(
            "--issuer-kind verifier-agent requires --verification-id naming a passing verification "
            "record (chainlink #292)"
        )
    result = verification_record.get("result")
    if result != "pass":
        raise CallsiteDecisionError(
            f"verification record {verification_record.get('verification_id')!r} is {result!r}, "
            "not 'pass'; it cannot authorize a call-site decision"
        )
    if verification_record.get("stage") != CALLSITE_DECISION_STAGE:
        raise CallsiteDecisionError(
            f"verification record {verification_record.get('verification_id')!r} is stage "
            f"{verification_record.get('stage')!r}, not {CALLSITE_DECISION_STAGE!r}; a "
            "call-site verifier decision must come from `verify-stage "
            f"{CALLSITE_DECISION_STAGE} --decisions <file>`"
        )
    artifact = verification_record.get("artifact") or {}
    if not isinstance(artifact, dict) or not artifact.get("path"):
        raise CallsiteDecisionError(
            f"verification record {verification_record.get('verification_id')!r} carries no "
            "artifact binding; it cannot authorize a call-site decision"
        )
    if artifact.get("kind") != CALLSITE_POLICY_KIND:
        raise CallsiteDecisionError(
            f"verification record {verification_record.get('verification_id')!r} is for artifact "
            f"kind {artifact.get('kind')!r}, not {CALLSITE_POLICY_KIND!r}; an unrelated "
            "verification cannot authorize a call-site decision (chainlink #296)"
        )
    if artifact.get("risk_tier") != VERIFIER_AGENT_MAX_TIER:
        raise CallsiteDecisionError(
            f"verification record {verification_record.get('verification_id')!r} is for "
            f"{artifact.get('risk_tier')!r} risk, not a low-tier artifact; a low-tier call-site "
            "decision needs a low-tier verification"
        )
    inputs = verification_record.get("inputs")
    manifest = (
        inputs.get(CALLSITE_BATCH_MANIFEST_FIELD) if isinstance(inputs, dict) else None
    )
    problem = manifest_problem(manifest)
    if problem is not None:
        raise CallsiteDecisionError(
            f"verification record {verification_record.get('verification_id')!r} does not bind a "
            f"call-site decision batch: {problem} (chainlink #296)"
        )
    recorded_policy = verification_record.get("policy") or {}
    if policy.sha256 is None or recorded_policy.get("sha256") != policy.sha256:
        raise CallsiteDecisionError(
            "the verification record was made under a different signed policy "
            f"(recorded {recorded_policy.get('sha256')!r}, current {policy.sha256!r}); re-run "
            "verify-stage under the current policy"
        )
    verifier = verification_record.get("verifier") or {}
    author = verification_record.get("author") or {}
    if verifier.get("identity") != reviewer:
        raise CallsiteDecisionError(
            f"--reviewer {reviewer!r} is not the verification record's verifier "
            f"{verifier.get('identity')!r}; the verifier that ran the checks makes the decision"
        )
    if (
        author.get("identity") == verifier.get("identity")
        or author.get("run_id") == verifier.get("run_id")
    ):
        raise CallsiteDecisionError(
            "the verification record does not separate the author from the verifier by identity "
            "and run id"
        )
    if getattr(policy, "separation", "os-user") == "registered-agent":
        if workspace_root is None:
            raise CallsiteDecisionError(
                "registered-agent separation requires the workspace to read "
                f"{acceptance_policy.AGENT_REGISTRATIONS_REL}"
            )
        if descriptor is None:
            from project_descriptor import load_project_descriptor
            try:
                descriptor = load_project_descriptor(
                    workspace_root / "project-descriptor.json"
                )
            except Exception as exc:
                raise CallsiteDecisionError(
                    f"the project descriptor is unreadable, so registered-agent separation "
                    f"cannot be validated: {exc}"
                ) from exc
        registrations, registration_problems = acceptance_policy.read_agent_registrations(
            workspace_root
        )
        if registration_problems:
            raise CallsiteDecisionError(
                "the agent registration ledger has unusable rows, so registered-agent "
                "separation cannot be proven; fix the ledger before deciding: "
                + "; ".join(registration_problems)
            )
        separation_error = acceptance_policy.registered_agent_separation_error(
            author,
            verifier,
            policy=policy,
            descriptor=descriptor,
            record_logged_at=verification_record.get("logged_at"),
            registrations=registrations,
            registration_problems=[],
        )
        if separation_error is not None:
            raise CallsiteDecisionError(
                f"the verification record does not prove registered-agent separation: "
                f"{separation_error}"
            )
    else:
        separation_error = acceptance_policy.os_separation_error(
            author, verifier, acceptance_policy.current_os_identity()
        )
        if separation_error is not None:
            raise CallsiteDecisionError(
                f"the verification record does not prove OS separation: {separation_error}"
            )
    return verification_record["verification_id"], policy.sha256, manifest


def _spot_check_gate(
    workspace_root: Path,
    verification_record: dict,
    policy,
    verification_id: str,
    policy_sha256: str,
) -> None:
    """Refuse a sampled decision until its exact binding is human-confirmed.

    Chainlink #297/#293. The candidate is matched against the human-sealed
    commit-reveal sampling batches. A missing batch (or one that is not closed)
    is a pending-human refusal; the CLI writes the batch remedy. A rejected
    signed decision is terminal and produces no remedy. The ledger reads fail
    closed on malformed history.
    """
    import acceptance_policy
    from project_descriptor import load_project_descriptor

    if policy.spot_check_rate <= 0:
        return
    artifact = verification_record.get("artifact") or {}
    if not acceptance_policy.sampling_ledger_path(workspace_root).exists():
        # No sampling history at all: nothing can have selected this
        # candidate, so this is a pending batch, not a corrupt ledger.
        status, batch = "not-covered", None
    else:
        try:
            descriptor = load_project_descriptor(workspace_root / "project-descriptor.json")
        except Exception as exc:
            raise CallsiteDecisionError(
                f"the project descriptor is unreadable, so a sampled call-site decision cannot be "
                f"validated: {exc}"
            ) from exc
        try:
            status, batch = acceptance_policy.sampling_decision_for(
                workspace_root,
                descriptor,
                verification_id=verification_id,
                verification_sha256=verification_record.get("record_sha256") or "",
                artifact_path=artifact.get("path") or "",
                artifact_sha256=artifact.get("sha256") or "",
                policy_path=policy.rel_path or "",
                policy_sha256=policy_sha256,
                policy_event_sha256=policy.event_hash or "",
            )
        except acceptance_policy.AcceptanceError as exc:
            raise CallsiteDecisionError(str(exc)) from exc
    batch_id = batch["batch_id"] if batch is not None else None
    if status in ("not-covered", "pending"):
        detail = (
            f"sampling batch {batch_id} is not closed yet" if status == "pending"
            else "no closed commit-reveal sampling batch covers it"
        )
        raise SpotCheckRequired(
            f"call-site decision under {policy.rel_path} cannot proceed: {detail} "
            f"(spot_check_rate {policy.spot_check_rate:g}); a human must open, seal and close a "
            "`ligature spot-check-batch` before verification "
            f"{verification_id} is recorded",
            verification_id=verification_id,
            policy=policy,
            artifact=artifact,
            batch_id=batch_id,
        )
    if status != "selected":
        # The batch evaluated the candidate and did not select it: no human
        # decision is needed and the decision may be recorded.
        return
    try:
        spot = acceptance_policy.spot_check_decision_for(
            workspace_root,
            descriptor,
            verification_id=verification_id,
            verification_sha256=verification_record.get("record_sha256") or "",
            policy_sha256=policy_sha256,
            policy_event_sha256=policy.event_hash or "",
            artifact_sha256=artifact.get("sha256") or "",
            sampling_batch_id=batch_id or "",
            sampling_commitment=batch["commitment"],
        )
    except acceptance_policy.AcceptanceError as exc:
        raise CallsiteDecisionError(str(exc)) from exc
    if spot is not None and spot.get("decision") == "reject":
        raise SpotCheckRejected(
            f"a signed human spot check rejected verification record {verification_id!r} under "
            f"{policy.rel_path} for this exact artifact/policy/batch; the rejection is terminal, "
            "no call-site decision was written, and a later confirm cannot override it -- obtain "
            "a fresh verification (a new `ligature verify-stage stage-8a --decisions <file>` "
            "record) and a fresh sampling batch, or human adjudication",
            verification_id=verification_id,
        )
    if spot is None:
        raise SpotCheckRequired(
            f"call-site decision under {policy.rel_path} was selected by sampling batch "
            f"{batch_id} (spot_check_rate {policy.spot_check_rate:g}); a signed human confirm or "
            f"reject is required before verification {verification_id} is recorded",
            verification_id=verification_id,
            policy=policy,
            artifact=artifact,
            batch_id=batch_id,
        )


def _preflight_verifier_lane(
    workspace_root: Path,
    reports: list[tuple[Path, dict]],
    decisions: list[dict],
    reviewer: str,
    verification_record: dict | None,
    policy,
    log_path: Path,
    *,
    descriptor: dict | None = None,
) -> tuple[str, str, dict, list[tuple[Path, dict, dict, dict]]]:
    """Everything the verifier lane must prove before a sample can be taken.

    Chainlink #297: the whole lane (low tier, policy rule, record shape,
    verifier/OS separation), the one-shot consumption check and target
    resolution all happen here, *before* the deterministic spot-check sample.
    A record the lane refuses therefore cannot leave a confirm remedy behind,
    and direct callers of :func:`apply_decisions` get the same enforcement as
    the CLI instead of only the CLI's pre-sample copy of it.
    """
    verification_id, policy_sha256, batch = _validate_verifier_lane(
        decisions,
        reviewer,
        verification_record,
        policy,
        workspace_root=workspace_root,
        descriptor=descriptor,
    )

    # Early, read-only consumption check: a replay gets the honest "already
    # consumed" refusal even when the first write also changed the reports the
    # record pins. The authoritative check is repeated under the lock.
    existing_entries, problems = _read_entries(log_path)
    if problems:
        raise CallsiteDecisionError(
            "the call-site decision ledger is corrupt, so a verification record's "
            "consumption cannot be proven; fix the ledger before deciding:\n"
            + "\n".join(f"  - {problem}" for problem in problems)
        )
    if any(existing.get("verification_id") == verification_id for existing in existing_entries):
        raise CallsiteDecisionError(
            f"verification record {verification_id!r} has already been consumed by a "
            "recorded call-site decision; one verification authorizes exactly one "
            "decision batch (chainlink #296)"
        )

    resolved, expected_batch = resolve_decision_batch(workspace_root, reports, decisions)
    mismatch = manifest_mismatch(expected_batch, batch)
    if mismatch is not None:
        raise CallsiteDecisionError(f"{mismatch} (chainlink #296)")

    _spot_check_gate(
        workspace_root, verification_record, policy, verification_id, policy_sha256
    )
    return verification_id, policy_sha256, batch, resolved


@contextlib.contextmanager
def _decision_lock(workspace_root: Path, log_path: Path | None = None):
    """Exclusive lock across the whole consume-a-batch critical section.

    The replay check, the fresh report revalidation, the writes and the
    ledger append must not interleave with another writer, or two callers can
    both read "not consumed yet" and append two entries for one verification
    record (chainlink #296).
    """
    log_path = log_path or decision_log_path(workspace_root)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = log_path.with_name(log_path.name + ".lock")
    with lock_path.open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _revalidated_reports(
    workspace_root: Path, manifest: dict
) -> list[tuple[Path, dict]]:
    """Read the reports the manifest pinned, refusing any byte change.

    Called under the decision lock, immediately before mutation. The manifest
    hash is the pre-write state the verifier saw; a report that changed after
    verification (or a path that now points somewhere else) is stale and the
    batch is refused.
    """
    reports: list[tuple[Path, dict]] = []
    for relative, expected in sorted(manifest["reports"].items()):
        path = workspace_root / relative
        try:
            data = path.read_bytes()
        except OSError as e:
            raise CallsiteDecisionError(
                f"C_static report {relative} pinned by the verification record cannot be read: {e}"
            )
        actual = _sha256_bytes(data)
        if actual != expected:
            raise CallsiteDecisionError(
                f"C_static report {relative} changed after verification (pinned {expected}, "
                f"now {actual}); re-run verify-stage over the current report before deciding"
            )
        try:
            report = json.loads(data)
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            raise CallsiteDecisionError(
                f"C_static report {relative} pinned by the verification record is no longer valid "
                f"JSON: {e}"
            )
        reports.append((path, report))
    return reports


def apply_decisions(
    workspace_root: Path,
    reports: list[tuple[Path, dict]],
    decisions: list[dict],
    reviewer: str,
    issuer_kind: str = ISSUER_KIND_HUMAN,
    decided_at: str | None = None,
    log_path: Path | None = None,
    verification_record: dict | None = None,
    policy=None,
    descriptor: dict | None = None,
) -> tuple[dict, int]:
    """Apply validated decisions to *currently valid* reports and record them.

    All validation happens before any write: every id must resolve to exactly
    one unresolved call site in exactly one report, so a stale report cannot
    half-apply a reviewed set. Reports are then written atomically, and the
    ledger entry is appended last. If the append fails, the already-written
    reports are restored: a human tier with no ledger entry would be invalid
    (by design), so the failure direction is "nothing changed", not "reports
    carry a decision the ledger never recorded".

    Chainlink #292: ``issuer_kind="verifier-agent"`` is accepted only for
    low-tier decisions under a signed policy that allows them, with a passing
    separated verification record under that same policy. The entry and the
    written review block then carry the verification record id and policy
    hash.
    """
    reviewer = _require_nonempty_text(reviewer, "--reviewer", "decide-callsites")
    if issuer_kind not in ISSUER_KINDS:
        raise CallsiteDecisionError(
            f"--issuer-kind {issuer_kind!r} must be one of {', '.join(ISSUER_KINDS)}"
        )
    if not decisions:
        raise CallsiteDecisionError("no decisions to record")
    decided_at = _require_date(decided_at or _today(), "--decided-at")
    if log_path is None:
        log_path = decision_log_path(workspace_root)

    verification_id: str | None = None
    policy_sha256: str | None = None
    batch: dict | None = None
    if issuer_kind == ISSUER_KIND_VERIFIER_AGENT:
        # Chainlink #297: one shared preflight runs the whole lane, the
        # one-shot consumption check and target resolution before the
        # deterministic spot-check sample. The CLI no longer samples on its
        # own, so a direct caller gets exactly the same enforcement.
        verification_id, policy_sha256, batch, resolved = _preflight_verifier_lane(
            workspace_root,
            reports,
            decisions,
            reviewer,
            verification_record,
            policy,
            log_path,
            descriptor=descriptor,
        )
    elif verification_record is not None or policy is not None:
        raise CallsiteDecisionError(
            "--verification-id/--policy are only meaningful with --issuer-kind verifier-agent; "
            "a human call-site decision does not claim an agent verification"
        )
    else:
        resolved, _expected_batch = resolve_decision_batch(workspace_root, reports, decisions)

    def _stage_decisions(
        current: list[tuple[Path, dict, dict, dict]],
    ) -> tuple[dict[Path, dict], dict[Path, str]]:
        affected_reports: dict[Path, dict] = {}
        original_texts: dict[Path, str] = {}
        for path, report, record, decision in current:
            if path not in affected_reports:
                affected_reports[path] = report
                try:
                    original_texts[path] = path.read_text()
                except OSError as e:
                    raise CallsiteDecisionError(
                        f"C_static report {path} cannot be read before writing: {e}"
                    )
            record["risk_tier"] = decision["risk_tier"]
            record["risk_tier_source"] = (
                "verifier-agent" if issuer_kind == ISSUER_KIND_VERIFIER_AGENT else "human"
            )
            review = {
                "reviewer": reviewer,
                "reviewed_at": decided_at,
                "rationale": decision["rationale"],
            }
            if verification_id is not None:
                review["verification_id"] = verification_id
                review["policy_sha256"] = policy_sha256
            record["risk_review"] = review
        return affected_reports, original_texts

    entry = _ledger_entry(
        reviewer,
        issuer_kind,
        decided_at,
        resolved,
        verification_id=verification_id,
        policy_sha256=policy_sha256,
    )

    # The whole consume-a-batch critical section is one workspace lock: the
    # replay check, the fresh report revalidation, the writes and the ledger
    # append. Two callers with the same verification record therefore cannot
    # both observe "unconsumed" and double-consume it (chainlink #296).
    with _decision_lock(workspace_root, log_path):
        if batch is not None:
            entries, problems = _read_entries(log_path)
            if problems:
                raise CallsiteDecisionError(
                    "the call-site decision ledger is corrupt, so a verification record's "
                    "consumption cannot be proven; fix the ledger before deciding:\n"
                    + "\n".join(f"  - {problem}" for problem in problems)
                )
            if any(
                existing.get("verification_id") == verification_id for existing in entries
            ):
                raise CallsiteDecisionError(
                    f"verification record {verification_id!r} has already been consumed by a "
                    "recorded call-site decision; one verification authorizes exactly one "
                    "decision batch (chainlink #296)"
                )
            fresh_reports = _revalidated_reports(workspace_root, batch)
            fresh_resolved, fresh_batch = resolve_decision_batch(
                workspace_root, fresh_reports, decisions
            )
            mismatch = manifest_mismatch(fresh_batch, batch)
            if mismatch is not None:
                raise CallsiteDecisionError(f"{mismatch} (chainlink #296)")
            resolved = fresh_resolved
            # Chainlink #297: re-apply the human spot-check gate immediately
            # before mutation, so a reject recorded while this decision was
            # preparing cannot be overtaken by the write.
            _spot_check_gate(
                workspace_root,
                verification_record,
                policy,
                verification_id,
                policy_sha256,
            )
        else:
            # Chainlink #293: the human path loaded its reports before this
            # lock. If a verifier-agent decision rewrote them meanwhile, the
            # stale snapshot would overwrite the agent's tiers (and the
            # agent's record would already be consumed). Re-read and
            # re-resolve under the lock, and refuse if the bytes changed.
            fresh_reports: list[tuple[Path, dict]] = []
            for path, report in reports:
                try:
                    current_bytes = path.read_bytes()
                except OSError as e:
                    raise CallsiteDecisionError(
                        f"C_static report {path} cannot be re-read under the decision lock: {e}"
                    ) from e
                try:
                    current = json.loads(current_bytes)
                except (json.JSONDecodeError, UnicodeDecodeError) as e:
                    raise CallsiteDecisionError(
                        f"C_static report {path} is no longer valid JSON: {e}"
                    ) from e
                if (
                    json.dumps(current, sort_keys=True, separators=(",", ":"))
                    != json.dumps(report, sort_keys=True, separators=(",", ":"))
                ):
                    raise CallsiteDecisionError(
                        f"C_static report {path} changed between load and the decision lock; "
                        "reload the reports and retry so a verifier-agent decision is not "
                        "overwritten by a stale snapshot"
                    )
                fresh_reports.append((path, current))
            resolved, _fresh_batch = resolve_decision_batch(
                workspace_root, fresh_reports, decisions
            )

        affected, originals = _stage_decisions(resolved)
        log_existed = log_path.exists()
        original_size = log_path.stat().st_size if log_existed else 0
        written: list[Path] = []
        try:
            for path, report in sorted(affected.items(), key=lambda item: str(item[0])):
                write_atomically(path, json.dumps(report, indent=2) + "\n")
                written.append(path)
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with log_path.open("a") as stream:
                stream.write(json.dumps(entry) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
        except BaseException:
            for path in written:
                try:
                    write_atomically(path, originals[path])
                except OSError:
                    pass
            try:
                if log_existed:
                    with log_path.open("r+") as stream:
                        stream.truncate(original_size)
                else:
                    log_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
    return entry, len(affected)


def _read_entries(log_path: Path) -> tuple[list[dict], list[str]]:
    """Read and verify the decision ledger. Returns (entries, problems).

    A damaged line is a problem for the whole log, not a skip: a human tier is
    only as trustworthy as the trail it claims, and silently ignoring a line
    that could be the matching decision would turn corruption into a pass.
    Lines that are not decision entries at all are ignored -- other ledger
    kinds are not this check's business to reject.
    """
    try:
        text = log_path.read_text()
    except FileNotFoundError:
        return [], []
    except OSError as e:
        return [], [f"call-site decision ledger {log_path} cannot be read: {e}"]

    entries: list[dict] = []
    problems: list[str] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError as e:
            problems.append(
                f"call-site decision ledger {log_path} line {lineno} is not valid JSON ({e}); "
                "fix or remove the damaged line before a human tier can be trusted"
            )
            continue
        if not isinstance(entry, dict) or entry.get("kind") != DECISION_ENTRY_KIND:
            continue

        reviewer = entry.get("reviewer")
        issuer_kind = entry.get("issuer_kind")
        decided_at = entry.get("decided_at")
        decisions = entry.get("decisions")
        recorded_hash = entry.get("decisions_hash")
        if (
            not isinstance(reviewer, str) or not reviewer.strip()
            or issuer_kind not in ISSUER_KINDS
            or not isinstance(decided_at, str)
            or not isinstance(decisions, list) or not decisions
            or not isinstance(recorded_hash, str)
        ):
            problems.append(
                f"call-site decision ledger {log_path} line {lineno} is not a well-formed "
                f"{DECISION_ENTRY_KIND!r} entry"
            )
            continue
        verification_id = entry.get("verification_id")
        policy_sha256 = entry.get("policy_sha256")
        if issuer_kind == ISSUER_KIND_VERIFIER_AGENT:
            if (
                not isinstance(verification_id, str) or not verification_id.strip()
                or not isinstance(policy_sha256, str) or not policy_sha256.strip()
            ):
                problems.append(
                    f"call-site decision ledger {log_path} line {lineno} is a verifier-agent "
                    "decision without a verification record id and policy hash"
                )
                continue
        elif verification_id is not None or policy_sha256 is not None:
            problems.append(
                f"call-site decision ledger {log_path} line {lineno} is a human decision that "
                "claims an agent verification record; refusing the entry"
            )
            continue
        try:
            _require_date(decided_at, "decided_at")
        except CallsiteDecisionError as e:
            problems.append(f"call-site decision ledger {log_path} line {lineno}: {e}")
            continue

        shaped: list[dict] = []
        malformed = False
        for decision in decisions:
            if (
                not isinstance(decision, dict)
                or set(decision) != _LEDGER_DECISION_FIELDS
                or not all(
                    isinstance(decision.get(field), str) and decision.get(field).strip()
                    for field in _LEDGER_DECISION_FIELDS
                )
                or decision.get("risk_tier") not in DECISION_TIERS
            ):
                malformed = True
                break
            shaped.append(decision)
        if malformed:
            problems.append(
                f"call-site decision ledger {log_path} line {lineno} carries a malformed "
                "decision; the reviewed set cannot be read"
            )
            continue

        expected = decisions_hash(
            reviewer,
            issuer_kind,
            decided_at,
            shaped,
            verification_id=verification_id,
            policy_sha256=policy_sha256,
        )
        if recorded_hash != expected:
            problems.append(
                f"call-site decision ledger {log_path} line {lineno} does not hash to its own "
                f"decisions (recorded {recorded_hash!r}, recomputed {expected!r}) -- the entry "
                "was edited after it was recorded"
            )
            continue
        entries.append(entry)
    return entries, problems


def decision_gaps(workspace_root: Path, report: dict, log_path: Path | None = None) -> list[str]:
    """Every reason this report's human tiers are not provenanced.

    Empty means each ``risk_tier_source: human|verifier-agent`` record carries
    a rationale and matches the latest ledger decision for (report_id,
    callsite_id): same source (``verifier-agent`` exactly when the ledger
    entry's ``issuer_kind`` is ``verifier-agent``, ``human`` otherwise), same
    tier, same rationale, same reviewer, same date. A latest-entry-wins rule
    lets a human supersede an earlier decision in either direction without
    editing the append-only ledger, exactly as ``ruling_gaps`` does.
    """
    human = [
        record for record in report.get("callsites", [])
        if record.get("risk_tier_source") in ("human", "verifier-agent")
    ]
    if not human:
        return []
    if log_path is None:
        log_path = decision_log_path(workspace_root)

    entries, problems = _read_entries(log_path)
    if problems:
        return problems

    latest: dict[tuple[str, str], tuple[dict, dict]] = {}
    for entry in entries:
        for decision in entry["decisions"]:
            latest[(decision["report_id"], decision["callsite_id"])] = (decision, entry)

    gaps: list[str] = []
    for record in human:
        callsite_id = record["callsite_id"]
        review = record.get("risk_review")
        if not isinstance(review, dict):
            review = {}
        rationale = review.get("rationale")
        if not isinstance(rationale, str) or not rationale.strip():
            gaps.append(
                f"{callsite_id}: risk_tier_source is `human` but risk_review.rationale is "
                "missing -- the reason a site was judged low (or raised) is part of the "
                "decision; record it with `ligature decide-callsites --decisions <file> "
                "--reviewer <name>`"
            )
            continue

        hit = latest.get((report["report_id"], callsite_id))
        if hit is None:
            gaps.append(
                f"{callsite_id}: risk_tier_source is `human` but no matching decision is "
                f"recorded in {log_path} -- a hand-edited human tier is not a human decision; "
                "record it with `ligature decide-callsites --decisions <file> --reviewer <name>`"
            )
            continue

        decision, entry = hit
        mismatches: list[str] = []
        expected_source = (
            "verifier-agent"
            if entry.get("issuer_kind") == ISSUER_KIND_VERIFIER_AGENT
            else "human"
        )
        if record.get("risk_tier_source") != expected_source:
            mismatches.append(
                f"risk_tier_source {record.get('risk_tier_source')!r} "
                f"(ledger issuer_kind {entry.get('issuer_kind')!r})"
            )
        if decision["risk_tier"] != record.get("risk_tier"):
            mismatches.append(
                f"tier {record.get('risk_tier')!r} (ledger {decision['risk_tier']!r})"
            )
        if decision["rationale"] != rationale:
            mismatches.append("rationale")
        if entry["reviewer"] != review.get("reviewer"):
            mismatches.append(
                f"reviewer {review.get('reviewer')!r} (ledger {entry['reviewer']!r})"
            )
        if entry["decided_at"] != review.get("reviewed_at"):
            mismatches.append(
                f"reviewed_at {review.get('reviewed_at')!r} (ledger {entry['decided_at']!r})"
            )
        if entry.get("issuer_kind") == ISSUER_KIND_VERIFIER_AGENT:
            # Chainlink #292: a verifier-agent decision must carry the exact
            # verification record and signed-policy hash the ledger entry
            # bound; a hand-edited review block or a lost field is a gap.
            if review.get("verification_id") != entry.get("verification_id"):
                mismatches.append("verification_id")
            if review.get("policy_sha256") != entry.get("policy_sha256"):
                mismatches.append("policy_sha256")
        elif review.get("verification_id") is not None or review.get("policy_sha256") is not None:
            mismatches.append("unexpected verifier-agent reference on a human decision")
        if mismatches:
            gaps.append(
                f"{callsite_id}: the recorded tier does not match the latest decision recorded in "
                f"{log_path} ({'; '.join(mismatches)}) -- re-record it with "
                "`ligature decide-callsites` rather than editing the report"
            )
    return gaps
