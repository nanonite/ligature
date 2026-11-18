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
exact decision. ``--issuer-kind`` accepts only ``human``: G16's medium tier is
explicitly a human decision, so there is no supervisor lane to claim.
"""
from __future__ import annotations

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
ISSUER_KINDS = (ISSUER_KIND_HUMAN,)

_DECISION_FIELDS = frozenset({"callsite_id", "risk_tier", "tier", "rationale", "report_id"})
_DOCUMENT_FIELDS = frozenset({"schema_version", "decisions"})
_LEDGER_DECISION_FIELDS = frozenset({"report_id", "callsite_id", "risk_tier", "rationale"})


class CallsiteDecisionError(Exception):
    """A refusal from ``decide-callsites`` or an unreadable decision ledger.

    Carries the one line the command prints; nothing is written when this is
    raised before the apply phase.
    """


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


def decisions_hash(reviewer: str, issuer_kind: str, decided_at: str, decisions: list[dict]) -> str:
    """SHA-256 over the exact reviewed binding.

    The ledger is an audit trail, not a signature (the same model
    ``human_rulings.jsonl`` and ``review_log.jsonl`` use), but binding the
    hash to reviewer/date/tiers/rationales means a damaged or partially
    edited line is detectable on read instead of silently authoritative.
    """
    payload = {
        "reviewer": reviewer,
        "issuer_kind": issuer_kind,
        "decided_at": decided_at,
        "decisions": _ordered_decisions(decisions),
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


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
        if record.get("risk_tier_source") not in ("extractor-default", "human"):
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
    return {
        "kind": DECISION_ENTRY_KIND,
        "reviewer": reviewer,
        "issuer_kind": issuer_kind,
        "decided_at": decided_at,
        "logged_at": datetime.now(timezone.utc).isoformat(),
        "decisions": decisions,
        "decisions_hash": decisions_hash(reviewer, issuer_kind, decided_at, decisions),
    }


def apply_decisions(
    workspace_root: Path,
    reports: list[tuple[Path, dict]],
    decisions: list[dict],
    reviewer: str,
    issuer_kind: str = ISSUER_KIND_HUMAN,
    decided_at: str | None = None,
    log_path: Path | None = None,
) -> tuple[dict, int]:
    """Apply validated decisions to *currently valid* reports and record them.

    All validation happens before any write: every id must resolve to exactly
    one unresolved call site in exactly one report, so a stale report cannot
    half-apply a reviewed set. Reports are then written atomically, and the
    ledger entry is appended last. If the append fails, the already-written
    reports are restored: a human tier with no ledger entry would be invalid
    (by design), so the failure direction is "nothing changed", not "reports
    carry a decision the ledger never recorded".
    """
    reviewer = _require_nonempty_text(reviewer, "--reviewer", "decide-callsites")
    if issuer_kind not in ISSUER_KINDS:
        raise CallsiteDecisionError(
            f"--issuer-kind {issuer_kind!r} must be one of {', '.join(ISSUER_KINDS)}; "
            "G16's medium tier is a human decision, not a supervisor one"
        )
    if not decisions:
        raise CallsiteDecisionError("no decisions to record")
    decided_at = _require_date(decided_at or _today(), "--decided-at")
    if log_path is None:
        log_path = decision_log_path(workspace_root)

    resolved = _resolve_targets(decisions, reports)

    affected: dict[Path, dict] = {}
    originals: dict[Path, str] = {}
    for path, report, record, decision in resolved:
        if path not in affected:
            affected[path] = report
            try:
                originals[path] = path.read_text()
            except OSError as e:
                raise CallsiteDecisionError(
                    f"C_static report {path} cannot be read before writing: {e}"
                )
        record["risk_tier"] = decision["risk_tier"]
        record["risk_tier_source"] = "human"
        record["risk_review"] = {
            "reviewer": reviewer,
            "reviewed_at": decided_at,
            "rationale": decision["rationale"],
        }

    entry = _ledger_entry(reviewer, issuer_kind, decided_at, resolved)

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

        expected = decisions_hash(reviewer, issuer_kind, decided_at, shaped)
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

    Empty means each ``risk_tier_source: human`` record carries a rationale and
    matches the latest ledger decision for (report_id, callsite_id): same tier,
    same rationale, same reviewer, same date. A latest-entry-wins rule lets a
    human supersede an earlier decision in either direction without editing the
    append-only ledger, exactly as ``ruling_gaps`` does.
    """
    human = [
        record for record in report.get("callsites", [])
        if record.get("risk_tier_source") == "human"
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
        if mismatches:
            gaps.append(
                f"{callsite_id}: the human tier does not match the latest decision recorded in "
                f"{log_path} ({'; '.join(mismatches)}) -- re-record it with "
                "`ligature decide-callsites` rather than editing the report"
            )
    return gaps
