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
  `auto-on-mechanical-pass`. It is pinned by an `ssh-keygen -Y` signed row
  in `ci/results/acceptance_policy.jsonl` (namespace `ligature-policy`, with
  the `allowed_signers` content pinned in the row); editing it without
  re-signing makes it unusable, and a missing ssh-keygen fails closed. With
  no policy file the effective policy is `human-required` for everything,
  which is today's behaviour.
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
* the **revocation and spot-check events** (chainlink #291) -- a human-signed
  revocation row appended to the same policy ledger makes the path fail
  closed, and a human confirm/reject row in
  `ci/results/acceptance_spot_checks.jsonl` resolves an approval the signed
  `spot_check_rate` sampled. `acceptance_audit()` is the read-only report that
  joins approvals, grants, revocations and spot checks.

The rules that are structural rather than flag-driven:

* `author` and `verifier` in a verification record must differ by identity,
  by run id and by OS uid (the author is the staged draft's owner; the
  verifier is the verifying process's effective uid). `approve_stage_artifact()`
  re-checks that split, including the uid and the approving process.
* A verifier-agent must be declared in
  `project-descriptor.json` → `write_set.authorized_verifiers`.
  `write_authorization.authorize_write()` refuses an undeclared identity,
  refuses a non-one-shot grant, refuses anything outside `specs/` or
  `evidence/`, and refuses a declared automation identity when it asks for
  `issuer_kind: human`.
* Reserved kinds (`promotion`, `closure`, `risk-tier-lowering`, `policy`)
  and every high/critical risk tier are always human-required. The loader
  refuses a policy that tries to say otherwise.
* Chainlink #292: `auto-on-mechanical-pass` is honored only for the five
  low-tier stage-artifact kinds, and `approve-stage` additionally requires a
  verification record whose implemented checks all passed. Low-tier call-site
  decisions may be `verifier-agent-allowed`; medium/high/critical call-site
  decisions stay human-required.
* Chainlink #295: `policy_decision()` is asked in one lane.
  `ARTIFACT_APPROVAL` (draft approval and both write-grant checks) sees only
  the five stage-artifact kinds; `CALLSITE_DECISION` (the low-tier call-site
  verifier lane) sees only `callsite-risk-decision/low` and never auto.
  Cross-lane requests are human-required; an omitted or unknown lane raises.
* The policy path must be inside `protected_roots` and outside
  `allowed_roots`; the policy engine never issues a verifier-agent grant for
  it.

Everything here fails closed. A missing policy, an unsigned policy, a
tampered record, a stale hash or an unreadable ledger is an error or a
pending-human step -- never an implicit pass and never a silent fall back
to an older approval.
"""
from __future__ import annotations

import contextlib
import threading
import enum
import errno
import fcntl
import hashlib
import hmac
import json
import os
import re
import shlex
import shutil
import stat
import struct
import subprocess
import tempfile
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

try:  # Unix-only, but the pipeline is a POSIX tool.
    import pwd
except ImportError:  # pragma: no cover -- Windows is outside the supported matrix
    pwd = None  # type: ignore[assignment]

import project_descriptor
import resources
import write_authorization
from atomic_write import write_atomically
from schema_utils import make_validator

# ---------------------------------------------------------------------------
# Locations and vocabulary
# ---------------------------------------------------------------------------
DEFAULT_POLICY_REL = "docs/acceptance-policy.json"
DEFAULT_STAGE_MANIFEST_REL = "specs/stage-manifest.json"
POLICY_LEDGER_REL = "ci/results/acceptance_policy.jsonl"
APPROVAL_LEDGER_REL = "ci/results/acceptance_approvals.jsonl"
SPOT_CHECK_LEDGER_REL = "ci/results/acceptance_spot_checks.jsonl"
SAMPLING_LEDGER_REL = "ci/results/acceptance_sampling.jsonl"
AGENT_REGISTRATIONS_REL = "ci/results/agent_registrations.jsonl"
VERIFICATION_DIR_REL = "ci/results/verifications"
PENDING_DIR_REL = "ci/results/pending_human_steps"

POLICY_KIND = "ligature.acceptance-policy"
POLICY_REVOCATION_KIND = "ligature.acceptance-policy-revocation"
APPROVAL_KIND = "ligature.acceptance-approval"
SPOT_CHECK_KIND = "ligature.acceptance-spot-check"
SAMPLING_KIND = "ligature.acceptance-sampling"
AGENT_REGISTRATION_KIND = "ligature.agent-registration"
AGENT_REGISTRATION_SCHEMA_VERSION = "1.0"
AGENT_ROLES = ("author", "verifier")

#: Chainlink #306: how the author/verifier split is demonstrated. `os-user`
#: keeps the hardened different-OS-user rule (the default and unchanged
#: behaviour). `registered-agent` is the explicit single-account mode where
#: each actor declares its role with `ligature register-agent` before acting;
#: it is process discipline and an audit trail, not tamper-resistant proof.
SEPARATION_OS_USER = "os-user"
SEPARATION_REGISTERED_AGENT = "registered-agent"
SEPARATION_MODES = (SEPARATION_OS_USER, SEPARATION_REGISTERED_AGENT)
RECORD_KIND = "ligature.verification-record"
STAGE_MANIFEST_KIND = "ligature.stage-manifest"
STAGE_MANIFEST_SCHEMA_VERSION = "1.0"
STAGE_CHECK_KIND = "ligature.stage-check"
SCHEMA_VERSION = "1.0"

#: The policy ledger row schema. `1.0` is the chainlink #283/#284 hash-pin
#: row: it was only an acceptance hash computed by the same process that
#: wrote it, so anyone who could write the ledger could mint one. Chainlink
#: #285 replaced it with a real `ssh-keygen -Y` signature row (`1.1`).
#: Chainlink #293 replaces both with a `2.0` hash-chained envelope: every
#: acceptance and revocation event commits to its predecessor and to the
#: sequence number, so a row copied after a revocation is a chain break, not
#: a fresh authority. Legacy `1.0`/`1.1` rows are archived as audit evidence
#: and never grant authority; the first `2.0` acceptance for a path is a
#: signed genesis that commits to the digest of the legacy rows it replaces.
POLICY_LEDGER_SCHEMA_VERSION = "2.0"
LEGACY_POLICY_LEDGER_SCHEMA_VERSION = "1.0"
PREVIOUS_SIGNED_POLICY_LEDGER_SCHEMA_VERSION = "1.1"

#: Chainlink #291/#293: the ledger also holds revocation events. They are
#: human-signed withdrawals of one policy pin and share the same chained
#: envelope as an acceptance. A spot-check row is one human's signed
#: confirm/reject decision over a sampled agent approval.
POLICY_REVOCATION_SCHEMA_VERSION = "2.0"
SPOT_CHECK_SCHEMA_VERSION = "2.0"
#: Chainlink #291 rows (unsigned self-hash only) are retained for display
#: and are never authority (chainlink #293).
LEGACY_SPOT_CHECK_SCHEMA_VERSION = "1.0"
SAMPLING_SCHEMA_VERSION = "2.0"

#: Chainlink #287: the descriptor field that anchors the trusted signer list.
#: The signed row still pins the exact bytes it was verified against, but a
#: row is written by the same side that can write the policy and the ledger.
#: The hash of the human-owned allowed_signers file lives in the
#: descriptor (which the doctor reports as writable/not-writable) so a forged
#: row naming an attacker's keys cannot become policy authority merely by
#: rewriting ci/results/acceptance_policy.jsonl.
POLICY_SIGNERS_ANCHOR_FIELD = "acceptance_allowed_signers_sha256"

#: The fixed SSH signature namespace. A namespace is part of the signed
#: message in the SSH signature format, so a signature made for another
#: purpose cannot be replayed as a policy signature.
POLICY_SIGNATURE_NAMESPACE = "ligature-policy"
#: Chainlink #293: a spot-check decision and a sampling-batch event are
#: separate human acts with their own namespaces, so a policy signature can
#: never be replayed as a confirmation (or the reverse).
SPOT_CHECK_SIGNATURE_NAMESPACE = "ligature-spot-check"
SAMPLING_SIGNATURE_NAMESPACE = "ligature-sampling"

AUTHORITY_HUMAN = "human-required"
AUTHORITY_VERIFIER = "verifier-agent-allowed"
AUTHORITY_AUTO = "auto-on-mechanical-pass"
AUTHORITIES = (AUTHORITY_HUMAN, AUTHORITY_VERIFIER, AUTHORITY_AUTO)


class Lane(enum.Enum):
    """The policy lane a decision is asked in (chainlink #295).

    The signed policy stores one authority per (artifact kind, risk tier),
    but the two ways that authority is consumed are not interchangeable:

    * `ARTIFACT_APPROVAL` -- approving a staged artifact for promotion. Only
      the five stage-artifact kinds are eligible, and `auto-on-mechanical-pass`
      is available at low risk.
    * `CALLSITE_DECISION` -- a verifier-agent deciding a low-tier C_static
      call-site risk tier. Only `callsite-risk-decision/low` is eligible, and
      the result is never `auto-on-mechanical-pass`.

    Asking in the wrong lane returns `human-required`: a `callsite-risk-decision`
    rule must not authorize a draft approval, and a stage-artifact rule must
    not mint call-site authority. Unknown lanes raise rather than guessing.
    """

    ARTIFACT_APPROVAL = "artifact-approval"
    CALLSITE_DECISION = "callsite-decision"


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

#: The kinds this slice lets a verifier-agent approve at any non-high tier.
#: Everything else stays human-required even if a policy names it, because
#: approving those carries a class of judgment this slice has not encoded
#: (and the issue's hard rules reserve several of them outright).
AGENT_ELIGIBLE_KINDS = frozenset(
    {"concept", "boundary", "interaction", "bridge", "witness"}
)

#: Chainlink #292: `auto-on-mechanical-pass` is implemented for exactly these
#: five stage-artifact kinds at `low` risk, and nowhere else. It is stricter
#: than verifier-agent approval (see `mechanical_pass_problem`). Spelled out
#: rather than aliased to `AGENT_ELIGIBLE_KINDS`, so a later widening of the
#: verifier lane cannot silently widen the auto lane.
AUTO_ELIGIBLE_KINDS = frozenset(
    {"concept", "boundary", "interaction", "bridge", "witness"}
)

#: Chainlink #292: low-tier call-site risk decisions may be made by a
#: verifier-agent under a signed policy rule. G16's medium tier, and every
#: high/critical decision, remain human choices.
LOW_TIER_AGENT_KINDS = frozenset({"callsite-risk-decision"})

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
    "record-signing",
)

_POLICY_VERSION_RE = re.compile(r"^[a-z][a-z0-9-]*@[0-9]+(?:\.[0-9]+)*$")
_HASH_RE = re.compile(r"^sha256:[0-9a-f]{64}$")

#: Chainlink #294: the stage manifest is a signed-policy-pinned document that
#: coordinates agent stages. It can only narrow policy authority, never widen
#: it, and cannot delegate reserved human decisions.
STAGE_MANIFEST_ROLES = ("producer", "verifier", "approver")
STAGE_MANIFEST_CHECK_NAMES = frozenset(
    {
        "validate",
        "write-set",
        "protected-target",
        "canonical-body",
        "ensures-not-weakened",
        "callsite-decisions",
        "callsite-policy",
    }
)
STAGE_MANIFEST_GATE_IDS = frozenset({"g18", "g20", "g9", "r1-g16"})
STAGE_MANIFEST_EVIDENCE_KINDS = frozenset(
    {"report", "evidence", "artifact", "verification-record", "approval-record", "other"}
)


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


# ---------------------------------------------------------------------------
# OS identity
# ---------------------------------------------------------------------------
def username_for_uid(uid: int) -> str:
    """The account name for `uid`, or a stable `uid:<n>` fallback.

    The fallback matters: a container or CI image can run under a uid with
    no passwd entry, and a missing name must not hide the uid evidence.
    """
    if pwd is not None:
        try:
            return pwd.getpwuid(uid).pw_name
        except KeyError:
            pass
    return f"uid:{uid}"


def current_os_identity() -> dict:
    """The effective OS identity of this process.

    Chainlink #285: the verifier's *effective* uid is the OS-level half of
    the author/verifier separation. It is recorded in the verification
    record and again in the approval row, so a same-user run is visible in
    the audit trail and can be refused at approval time.
    """
    uid = os.geteuid() if hasattr(os, "geteuid") else os.getuid()
    return {"uid": int(uid), "username": username_for_uid(int(uid))}


def _regular_file_stat(path: Path, *, label: str) -> os.stat_result:
    """`lstat` a path that must be a regular file and not a symlink.

    Chainlink #287: `stat()` follows a symlink, so a draft that is a link
    would record the *target's* owner as the author. The author uid is OS
    evidence, so it has to describe the draft itself. A symlink (or any
    special file) is refused rather than silently following it.
    """
    try:
        info = path.lstat()
    except OSError as exc:
        raise AcceptanceError(f"cannot read the owner of {path}: {exc}") from exc
    if stat.S_ISLNK(info.st_mode):
        raise AcceptanceError(
            f"{label} {path} is a symbolic link; the author uid must be the draft's own owner, "
            "not the owner of a link target. Refusing a symlinked draft"
        )
    if not stat.S_ISREG(info.st_mode):
        raise AcceptanceError(
            f"{label} {path} is not a regular file; the author uid evidence is only defined "
            "for a regular staged draft"
        )
    return info


def file_owner_identity(info: os.stat_result) -> dict:
    """The OS identity recorded by one `fstat`/`lstat` result.

    Chainlink #288: `verify_artifact()` opens the draft once with
    `O_NOFOLLOW` and uses this on the same fd's stat, so the owner and the
    bytes the checks read describe one file. Keeping the pure form separate
    from the path lookup leaves `path_owner_identity()`'s existing contract
    (and its symlink refusal) intact for other callers.
    """
    uid = int(info.st_uid)
    return {"uid": uid, "username": username_for_uid(uid)}


def path_owner_identity(path: Path) -> dict:
    """The OS identity that owns `path` (the staged draft, for an author).

    A draft's owner is the account that created it, so it is the OS
    principal behind the authoring agent. This is deliberately an observed
    filesystem fact rather than a caller-supplied --author-uid flag: a flag
    would be exactly as forgeable as the --author string it is supposed to
    strengthen. Chainlink #287 uses `lstat` and refuses a symlink/special
    file, so a link cannot lend its target's owner to the author evidence.
    """
    owner = _regular_file_stat(path, label="staged draft").st_uid
    return {"uid": int(owner), "username": username_for_uid(int(owner))}


#: Chainlink #288: stable codes for the three OS-separation refusals. Callers
#: must branch on the code instead of substring-matching the prose, so a
#: wording change can never silently select the wrong remedy.
SEPARATION_LEGACY = "legacy"
SEPARATION_SAME_USER = "same-user"
SEPARATION_WRONG_APPROVER = "wrong-approver"
#: Chainlink #306 registered-agent separation refusal codes. Each message also
#: names the exact `ligature register-agent` remedy (or the human/descriptor
#: condition) so callers never choose a remedy by matching prose.
REG_AUTHOR_UNREGISTERED = "registered-agent-author-unregistered"
REG_VERIFIER_UNREGISTERED = "registered-agent-verifier-unregistered"
REG_AUTHOR_ROLE_MISMATCH = "registered-agent-author-role-mismatch"
REG_VERIFIER_ROLE_MISMATCH = "registered-agent-verifier-role-mismatch"
REG_IDENTITY_CONFLICT = "registered-agent-identity-role-conflict"
REG_IDENTITIES_EQUAL = "registered-agent-author-verifier-identity-equal"
REG_RUNS_EQUAL = "registered-agent-author-verifier-run-equal"
REG_AFTER_RECORD = "registered-agent-registration-after-record"
REG_AUTHOR_HUMAN = "registered-agent-author-is-human-reviewer"
REG_VERIFIER_HUMAN = "registered-agent-verifier-is-human-reviewer"
REG_VERIFIER_UNDECLARED = "registered-agent-verifier-undeclared"
REG_LEDGER_PROBLEM = "registered-agent-registration-ledger-problem"
REG_INVALID_TIMESTAMP = "registered-agent-invalid-registration-timestamp"
REG_RECORD_MALFORMED = "registered-agent-record-malformed"


class SeparationFailure(str):
    """A refusal message that also carries its structured `code`.

    It is a `str` so existing callers that embedded the reason in a report or
    passed it to `write_pending_step(reason=...)` keep working unchanged,
    while `_find_verification()`/`approve-stage` can branch on `.code`.
    """

    def __new__(cls, code: str, message: str, *, actor: str | None = None):
        failure = super().__new__(cls, message)
        failure.code = code
        failure.actor = actor
        return failure


def _uid_value(value) -> int | None:
    """A recorded uid, or None. JSON `true` is an int in Python, so exclude it."""
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def same_os_user(left: dict | None, right: dict | None) -> bool:
    """Whether two recorded identities name the same effective uid.

    Missing evidence is treated as the same user (fail closed): an old or
    hand-built record with no uid cannot demonstrate separation.
    """
    if not isinstance(left, dict) or not isinstance(right, dict):
        return True
    left_uid = _uid_value(left.get("uid"))
    right_uid = _uid_value(right.get("uid"))
    if left_uid is None or right_uid is None:
        return True
    return left_uid == right_uid


def os_separation_error(
    author: dict,
    verifier: dict,
    approver: dict,
) -> SeparationFailure | None:
    """Why this verification record cannot authorize an approval.

    The rule from chainlink #285 is one line: the author and verifier must
    be different OS users, and the approving process must be the verifying
    user. Everything else (identity strings, run ids) is already checked;
    this is the half a single-user deployment cannot fake.

    Chainlink #288 returns a `SeparationFailure` (a `str` carrying `.code`)
    so `approve-stage` can choose the remedy from `legacy`/`same-user`/
    `wrong-approver` instead of matching pieces of this prose.
    """
    author_uid = _uid_value(author.get("uid")) if isinstance(author, dict) else None
    verifier_uid = _uid_value(verifier.get("uid")) if isinstance(verifier, dict) else None
    if author_uid is None:
        return SeparationFailure(
            SEPARATION_LEGACY,
            "the verification record has no recorded author uid; it predates the "
            "OS-separation check and must be re-made by `ligature verify-stage` under "
            "separate author/verifier users",
        )
    if verifier_uid is None:
        return SeparationFailure(
            SEPARATION_LEGACY,
            "the verification record has no recorded verifier uid; it predates the "
            "OS-separation check and must be re-made by `ligature verify-stage` under "
            "separate author/verifier users",
        )
    if author_uid == verifier_uid:
        return SeparationFailure(
            SEPARATION_SAME_USER,
            f"the author and verifier ran as the same OS user "
            f"(uid {author_uid}, {author.get('username')!r}); OS separation is not in "
            "force, so a verifier-agent may not approve this artifact. Run the verifier "
            "under a different OS user (see docs/acceptance-policy.md) or use the "
            "human-required path",
        )
    approver_uid = _uid_value(approver.get("uid")) if isinstance(approver, dict) else None
    if approver_uid is None:
        return SeparationFailure(
            SEPARATION_WRONG_APPROVER,
            "the approving process has no effective uid; refusing to approve",
        )
    if approver_uid == author_uid:
        return SeparationFailure(
            SEPARATION_SAME_USER,
            f"the approving process runs as the author's OS user (uid {approver_uid}); "
            "an authoring user cannot approve its own artifact",
        )
    if approver_uid != verifier_uid:
        return SeparationFailure(
            SEPARATION_WRONG_APPROVER,
            f"the approving process runs as uid {approver_uid}, but the verification "
            f"record names verifier uid {verifier_uid}; approve-stage must run as the "
            "OS user that made the verification",
        )
    return None


# ---------------------------------------------------------------------------
# Registered-agent separation mode (chainlink #306)
# ---------------------------------------------------------------------------
_AGENT_REGISTRATION_BINDING_FIELDS = (
    "role",
    "identity",
    "run_id",
    "model",
    "registered_at",
    "uid",
    "username",
    "pid",
    "ppid",
    "process_start_time",
)


def agent_registration_ledger_path(workspace: Path) -> Path:
    return workspace / AGENT_REGISTRATIONS_REL


def agent_registration_binding(record: dict) -> dict:
    return {name: record.get(name) for name in _AGENT_REGISTRATION_BINDING_FIELDS}


def agent_registration_id_for(record: dict) -> str:
    digest = hashlib.sha256(
        canonical_json(
            {"kind": AGENT_REGISTRATION_KIND, **agent_registration_binding(record)}
        ).encode("utf-8")
    ).hexdigest()
    return "AR-" + digest[:16]


def agent_registration_hash(record: dict) -> str:
    body = {
        key: value
        for key, value in record.items()
        if key not in ("registration_hash",)
    }
    return sha256_text(canonical_json(body))


def _process_start_time_utc(pid: int | None = None) -> str | None:
    """Best-effort process start instant from Linux /proc, ISO-8601 UTC."""
    target = os.getpid() if pid is None else pid
    try:
        stat_text = Path(f"/proc/{target}/stat").read_text()
        # The comm field is parenthesized and may contain spaces/parens; the
        # numeric fields begin after the final ')'.
        after_comm = stat_text.rsplit(")", 1)[1].split()
        start_ticks = int(after_comm[19])  # field 22 overall
        btime = None
        for line in Path("/proc/stat").read_text().splitlines():
            if line.startswith("btime "):
                btime = int(line.split()[1])
                break
        if btime is None:
            return None
        ticks_per_second = os.sysconf("SC_CLK_TCK")
        if not ticks_per_second:
            return None
        stamp = datetime.fromtimestamp(
            btime + start_ticks / float(ticks_per_second), tz=timezone.utc
        )
        return stamp.isoformat()
    except (OSError, ValueError, IndexError, KeyError):
        return None


def build_agent_registration(
    *,
    role: str,
    identity: str,
    run_id: str,
    model: str | None = None,
    os_identity: dict | None = None,
    registered_at: str | None = None,
    pid: int | None = None,
    ppid: int | None = None,
    process_start_time: str | None = None,
) -> dict:
    if role not in AGENT_ROLES:
        raise AcceptanceError(
            f"agent registration role {role!r} must be one of {', '.join(AGENT_ROLES)}"
        )
    if not isinstance(identity, str) or not identity.strip():
        raise AcceptanceError("register-agent requires a non-empty --identity")
    if not isinstance(run_id, str) or not run_id.strip():
        raise AcceptanceError("register-agent requires a non-empty --run")
    if model is not None and (not isinstance(model, str) or not model.strip()):
        raise AcceptanceError("--model, when supplied, must be a non-empty string")
    identity = identity.strip()
    run_id = run_id.strip()
    model = model.strip() if isinstance(model, str) else None
    identity_info = os_identity or current_os_identity()
    current_pid = os.getpid() if pid is None else int(pid)
    current_ppid = os.getppid() if ppid is None else int(ppid)
    stamp = registered_at or datetime.now(timezone.utc).isoformat()
    started = process_start_time
    if started is None and pid is None:
        started = _process_start_time_utc(current_pid)
    record = {
        "kind": AGENT_REGISTRATION_KIND,
        "schema_version": AGENT_REGISTRATION_SCHEMA_VERSION,
        "role": role,
        "identity": identity,
        "run_id": run_id,
        "model": model,
        "registered_at": stamp,
        "uid": int(identity_info.get("uid", -1)),
        "username": str(identity_info.get("username") or ""),
        "pid": current_pid,
        "ppid": current_ppid,
        "process_start_time": started,
    }
    record["registration_id"] = agent_registration_id_for(record)
    record["registration_hash"] = agent_registration_hash(record)
    return record


def validate_agent_registration(record: object) -> tuple[dict | None, str | None]:
    if not isinstance(record, dict):
        return None, "agent registration is not a JSON object"
    if record.get("kind") != AGENT_REGISTRATION_KIND:
        return None, f"not an agent registration (kind={record.get('kind')!r})"
    if record.get("schema_version") != AGENT_REGISTRATION_SCHEMA_VERSION:
        return None, (
            f"agent registration schema_version {record.get('schema_version')!r} is not "
            f"{AGENT_REGISTRATION_SCHEMA_VERSION!r}"
        )
    expected_hash = agent_registration_hash(record)
    if record.get("registration_hash") != expected_hash:
        return None, (
            "agent registration does not hash to its own binding "
            f"(recorded {record.get('registration_hash')!r}, recomputed {expected_hash!r})"
        )
    expected_id = agent_registration_id_for(record)
    if record.get("registration_id") != expected_id:
        return None, (
            "agent registration_id does not match its binding "
            f"(recorded {record.get('registration_id')!r}, recomputed {expected_id!r})"
        )
    schema = _load_schema("agent-registration-schema.json")
    errors = list(make_validator(schema).iter_errors(record))
    if errors:
        return None, "agent registration is schema-invalid: " + "; ".join(
            error.message for error in errors
        )
    return record, None


def register_agent(
    workspace: Path,
    *,
    role: str,
    identity: str,
    run_id: str,
    model: str | None = None,
    descriptor_path: Path | None = None,
    policy_path: Path | None = None,
    warnings: list[str] | None = None,
) -> dict:
    """Append one self-hashed agent role declaration before the agent acts."""
    record = build_agent_registration(
        role=role, identity=identity, run_id=run_id, model=model
    )
    validated, reason = validate_agent_registration(record)
    if validated is None:  # pragma: no cover -- built above
        raise AcceptanceError(f"refusing to write an invalid agent registration: {reason}")
    human_reviewers = _workspace_human_reviewer_identities(
        workspace,
        descriptor_path=descriptor_path,
        policy_path=policy_path,
        warnings=warnings,
    )
    if record["identity"] in human_reviewers:
        raise AcceptanceError(
            f"register-agent refuses identity {record['identity']!r} for role {record['role']}: "
            "it is the human reviewer and cannot register as an agent; use a separate agent "
            "identity or keep this step in the human lane"
        )
    path = agent_registration_ledger_path(workspace)
    with _jsonl_ledger_lock(path):
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as stream:
            stream.write(json.dumps(record, sort_keys=True) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
    return record


def read_agent_registrations(workspace: Path) -> tuple[list[dict], list[str]]:
    path = agent_registration_ledger_path(workspace)
    try:
        text = path.read_text()
    except FileNotFoundError:
        return [], []
    except (OSError, UnicodeDecodeError) as exc:
        return [], [f"agent registration ledger {path} cannot be read: {exc}"]
    entries: list[dict] = []
    problems: list[str] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError as exc:
            problems.append(
                f"agent registration ledger {path} line {lineno} is not valid JSON: {exc}"
            )
            continue
        if not isinstance(entry, dict) or entry.get("kind") != AGENT_REGISTRATION_KIND:
            continue
        validated, reason = validate_agent_registration(entry)
        if validated is None:
            problems.append(
                f"agent registration ledger {path} line {lineno} is unusable: {reason}"
            )
            continue
        validated = dict(validated)
        validated["_ledger_line"] = lineno
        entries.append(validated)
    return entries, problems


def _parse_iso_datetime(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _human_reviewer_identities(policy: Policy | None, descriptor: dict | None) -> set[str]:
    identities: set[str] = set()
    if policy is not None and isinstance(policy.raw, dict):
        review = policy.raw.get("review")
        if isinstance(review, dict) and isinstance(review.get("reviewer"), str):
            identities.add(review["reviewer"].strip())
    if isinstance(descriptor, dict):
        review = descriptor.get("review")
        if isinstance(review, dict) and isinstance(review.get("reviewer"), str):
            identities.add(review["reviewer"].strip())
    identities.discard("")
    return identities


def _workspace_human_reviewer_identities(
    workspace: Path,
    *,
    descriptor_path: Path | None = None,
    policy_path: Path | None = None,
    warnings: list[str] | None = None,
) -> set[str]:
    """Human reviewer identities known in *workspace*, best effort.

    Used by `register_agent` to refuse an identity that verify-time would
    reject as the human reviewer. Uses the same descriptor loader and
    policy path resolution as the acceptance commands; when either cannot be
    loaded, appends a warning instead of silently skipping the check.
    """
    descriptor: dict | None = None
    resolved_descriptor = descriptor_path or (workspace / "project-descriptor.json")
    try:
        descriptor = project_descriptor.load_project_descriptor(resolved_descriptor)
    except (project_descriptor.ProjectDescriptorError, OSError) as exc:
        if warnings is not None:
            warnings.append(
                "human-reviewer check could not load project descriptor "
                f"{resolved_descriptor}: {exc}"
            )
        descriptor = None
    policy: Policy | None = None
    explicit_policy = policy_path is not None
    resolved_policy = policy_path or (workspace / DEFAULT_POLICY_REL)
    if policy_path is not None and not resolved_policy.is_absolute():
        resolved_policy = workspace / resolved_policy
    if descriptor is not None and (resolved_policy.exists() or explicit_policy):
        try:
            policy = load_policy(
                workspace,
                descriptor,
                policy_path=resolved_policy if explicit_policy else None,
            )
        except (AcceptanceError, OSError) as exc:
            if warnings is not None:
                warnings.append(
                    "human-reviewer check could not load acceptance policy "
                    f"{resolved_policy}: {exc}"
                )
            policy = None
    return _human_reviewer_identities(policy, descriptor)


def _registration_remedy(role: str, identity: str, run_id: str) -> str:
    return (
        f"ligature register-agent --role {role} --identity "
        f"{shlex.quote(identity or '<id>')} --run {shlex.quote(run_id or '<run>')}"
    )


def _registration_actor_error(
    *,
    role: str,
    identity: str,
    run_id: str,
    registrations: list[dict],
    descriptor: dict | None,
    human_reviewers: set[str],
    cutoff: datetime,
) -> SeparationFailure | None:
    label = role
    if identity in human_reviewers:
        code = REG_AUTHOR_HUMAN if role == "author" else REG_VERIFIER_HUMAN
        return SeparationFailure(
            code,
            f"{code}: identity {identity!r} is the human reviewer and cannot register or act "
            f"as the agent {label}; use a separate agent identity declared with "
            "`ligature register-agent` or keep the step in the human lane",
            actor=role,
        )
    if role == "verifier" and identity not in write_authorization.verifier_agents(descriptor):
        code = REG_VERIFIER_UNDECLARED
        return SeparationFailure(
            code,
            f"{code}: verifier identity {identity!r} is not declared in "
            "write_set.authorized_verifiers; add it to the descriptor before registering or "
            "verifying, or keep the step in the human lane",
            actor=role,
        )
    roles_for_identity = {row.get("role") for row in registrations if row.get("identity") == identity}
    if len(roles_for_identity) > 1:
        code = REG_IDENTITY_CONFLICT
        remedy = (
            f"ligature register-agent --role {role} --identity <distinct-identity> "
            f"--run {shlex.quote(run_id or '<run>')}"
        )
        return SeparationFailure(
            code,
            f"{code}: identity {identity!r} is registered under more than one role "
            f"({', '.join(sorted(str(r) for r in roles_for_identity if r))}); one identity "
            "cannot be both author and verifier. Use a distinct identity, register it with "
            f"`{remedy}`, and re-run `ligature verify-stage`",
            actor=role,
        )
    matching = [
        row
        for row in registrations
        if row.get("identity") == identity and row.get("run_id") == run_id
    ]
    correct = [row for row in matching if row.get("role") == role]
    if not correct:
        if matching:
            code = REG_AUTHOR_ROLE_MISMATCH if role == "author" else REG_VERIFIER_ROLE_MISMATCH
            found = ", ".join(sorted({str(row.get("role")) for row in matching}))
            remedy = _registration_remedy(role, identity, run_id)
            return SeparationFailure(
                code,
                f"{code}: identity {identity!r} run {run_id!r} is registered as {found}, not "
                f"{role}; register the required role with `{remedy}` and re-run "
                "`ligature verify-stage`",
                actor=role,
            )
        code = REG_AUTHOR_UNREGISTERED if role == "author" else REG_VERIFIER_UNREGISTERED
        remedy = _registration_remedy(role, identity, run_id)
        return SeparationFailure(
            code,
            f"{code}: identity {identity!r} run {run_id!r} has no {role} registration; an agent "
            f"must declare its role with `{remedy}` before making ligature-related changes, then "
            "re-run `ligature verify-stage`",
            actor=role,
        )
    timestamps: list[datetime] = []
    for row in correct:
        stamp = _parse_iso_datetime(row.get("registered_at"))
        if stamp is None:
            return SeparationFailure(
                REG_INVALID_TIMESTAMP,
                f"{REG_INVALID_TIMESTAMP}: {role} registration {row.get('registration_id')!r} "
                f"for identity {identity!r} run {run_id!r} has an unreadable registered_at "
                f"{row.get('registered_at')!r}; re-register with "
                f"`{_registration_remedy(role, identity, run_id)}` and re-run `ligature verify-stage`",
                actor=role,
            )
        timestamps.append(stamp)
    if not any(stamp < cutoff for stamp in timestamps):
        latest = max(timestamps)
        remedy = _registration_remedy(role, identity, run_id)
        return SeparationFailure(
            REG_AFTER_RECORD,
            f"{REG_AFTER_RECORD}: {role} registration for identity {identity!r} run {run_id!r} "
            f"was logged at {latest.isoformat()}, not before the verification record "
            f"({cutoff.isoformat()}); register with `{remedy}` before the verification runs and "
            "re-run `ligature verify-stage`",
            actor=role,
        )
    return None


def registered_agent_separation_error(
    author: dict,
    verifier: dict,
    *,
    policy: Policy | None,
    descriptor: dict | None,
    record_logged_at: str | None = None,
    workspace: Path | None = None,
    registrations: list[dict] | None = None,
    registration_problems: list[str] | None = None,
    now: datetime | None = None,
) -> SeparationFailure | None:
    """Why registered-agent separation is not satisfied (chainlink #306).

    Only applies when the signed policy selects `separation: registered-agent`;
    in `os-user` mode (the default) this returns None and the existing OS-uid
    rule stays in force. In registered-agent mode both actors must have a
    self-declared registration of the right role for the exact identity/run,
    identities and run ids must differ, the verifier must be descriptor
    declared, neither may be the human reviewer, one identity may not be
    registered under both roles, and the registration must predate the
    verification record.
    """
    mode = getattr(policy, "separation", SEPARATION_OS_USER)
    if mode != SEPARATION_REGISTERED_AGENT:
        return None
    author = author if isinstance(author, dict) else {}
    verifier = verifier if isinstance(verifier, dict) else {}
    author_identity = author.get("identity")
    verifier_identity = verifier.get("identity")
    author_run = author.get("run_id")
    verifier_run = verifier.get("run_id")
    if not all(isinstance(value, str) and value for value in (author_identity, verifier_identity, author_run, verifier_run)):
        return SeparationFailure(
            REG_RECORD_MALFORMED,
            f"{REG_RECORD_MALFORMED}: the verification record is missing a non-empty string "
            "author/verifier identity or run_id; re-run `ligature verify-stage` with both "
            "identities and run ids to write a complete record",
        )
    if author_identity == verifier_identity:
        code = REG_IDENTITIES_EQUAL
        return SeparationFailure(
            code,
            f"{code}: author and verifier identity are both {author_identity!r}; an authoring "
            "agent cannot verify its own artifact, even if the identity registered under both "
            "roles. Use distinct identities and register each with `ligature register-agent`",
        )
    if author_run == verifier_run:
        code = REG_RUNS_EQUAL
        return SeparationFailure(
            code,
            f"{code}: author and verifier run_id are both {author_run!r}; a verification must "
            "come from a different run. Use a distinct run and `ligature register-agent`",
        )
    if registrations is None:
        if workspace is None:
            return SeparationFailure(
                REG_LEDGER_PROBLEM,
                f"{REG_LEDGER_PROBLEM}: cannot read {AGENT_REGISTRATIONS_REL} without a "
                "workspace; no registered-agent authority can be proven",
            )
        registrations, read_problems = read_agent_registrations(workspace)
        if registration_problems is None:
            registration_problems = read_problems
    if registration_problems:
        return SeparationFailure(
            REG_LEDGER_PROBLEM,
            f"{REG_LEDGER_PROBLEM}: the agent registration ledger has unusable rows: "
            + "; ".join(registration_problems),
        )
    cutoff = _parse_iso_datetime(record_logged_at) if record_logged_at else None
    if cutoff is None:
        cutoff = now or datetime.now(timezone.utc)
    human_reviewers = _human_reviewer_identities(policy, descriptor)
    for role, identity, run_id in (
        ("author", author_identity, author_run),
        ("verifier", verifier_identity, verifier_run),
    ):
        failure = _registration_actor_error(
            role=role,
            identity=identity,
            run_id=run_id,
            registrations=registrations,
            descriptor=descriptor,
            human_reviewers=human_reviewers,
            cutoff=cutoff,
        )
        if failure is not None:
            return failure
    return None


def registered_agent_verify_error(
    author_identity: str,
    author_run_id: str,
    verifier_identity: str,
    verifier_run_id: str,
    *,
    workspace: Path,
    policy: Policy | None,
    descriptor: dict | None,
    now: datetime | None = None,
) -> SeparationFailure | None:
    return registered_agent_separation_error(
        {"identity": author_identity, "run_id": author_run_id},
        {"identity": verifier_identity, "run_id": verifier_run_id},
        policy=policy,
        descriptor=descriptor,
        workspace=workspace,
        now=now,
    )


def registered_agent_registration_ids(
    record: dict,
    *,
    workspace: Path,
    policy: Policy | None,
    descriptor: dict | None,
    registrations: list[dict] | None = None,
) -> dict[str, str]:
    """The author/verifier registration ids backing one approval row."""
    if registrations is None:
        registrations, problems = read_agent_registrations(workspace)
        if problems:
            raise AcceptanceError("; ".join(problems))
    author = record.get("author") or {}
    verifier = record.get("verifier") or {}
    cutoff = _parse_iso_datetime(record.get("logged_at")) or datetime.now(timezone.utc)
    ids: dict[str, str] = {}
    for role, actor in (("author", author), ("verifier", verifier)):
        identity = actor.get("identity")
        run_id = actor.get("run_id")
        candidates = []
        for row in registrations:
            if (
                row.get("role") == role
                and row.get("identity") == identity
                and row.get("run_id") == run_id
            ):
                stamp = _parse_iso_datetime(row.get("registered_at"))
                if stamp is not None and stamp < cutoff:
                    candidates.append((stamp, row))
        if not candidates:
            raise AcceptanceError(
                f"no predating {role} registration with id for {identity!r} run {run_id!r}"
            )
        candidates.sort(key=lambda item: (item[0], item[1].get("registration_id") or ""))
        ids[role] = candidates[-1][1].get("registration_id")
    return ids


# ---------------------------------------------------------------------------
# SSH policy signatures
# ---------------------------------------------------------------------------
#: The fields the human's SSH key signs. Everything that decides who signed
#: the event, exactly which bytes they signed and where the event sits in the
#: chain is here; `logged_at` and the envelope hash are deliberately outside
#: the payload. Chainlink #293 adds the event kind, sequence number and
#: predecessor hash, so a copied or reordered row cannot verify as a fresh
#: acceptance.
_POLICY_SIGNED_FIELDS = (
    "kind",
    "schema_version",
    "event",
    "policy_path",
    "policy_sha256",
    "policy_id",
    "policy_version",
    "reviewer",
    "reviewed_at",
    "sequence",
    "previous_event_sha256",
    "legacy_ledger_sha256",
    "legacy_state",
    "signer",
    "signature_namespace",
    "allowed_signers_sha256",
)

#: The full row the envelope hash covers. It adds the signature and the
#: pinned allowed_signers content, so editing either in place is visible
#: even before ssh-keygen runs, and hashing the complete signed envelope is
#: what links the next event to this one.
_POLICY_ROW_FIELDS = (
    *_POLICY_SIGNED_FIELDS,
    "allowed_signers",
    "signature",
)

#: Chainlink #291/#293: a revocation row is a signed ledger event in the same
#: chained envelope. It reuses the same `ligature-policy` namespace and the
#: same pinned allowed_signers content/anchor rules as a policy acceptance,
#: but it has its own binding (the policy bytes it withdraws, the human, the
#: date and a required reason). It deliberately does not reuse
#: `_POLICY_SIGNED_FIELDS`: adding fields there would change the payload every
#: existing policy signature covers.
_POLICY_REVOCATION_SIGNED_FIELDS = (
    "kind",
    "schema_version",
    "event",
    "policy_path",
    "policy_sha256",
    "policy_id",
    "policy_version",
    "reviewer",
    "revoked_at",
    "reason",
    "sequence",
    "previous_event_sha256",
    "signer",
    "signature_namespace",
    "allowed_signers_sha256",
)

_POLICY_REVOCATION_ROW_FIELDS = (
    *_POLICY_REVOCATION_SIGNED_FIELDS,
    "allowed_signers",
    "signature",
)


def ssh_keygen_path() -> str | None:
    """The `ssh-keygen` executable, or None when it is not installed."""
    return shutil.which("ssh-keygen")


def require_ssh_keygen() -> str:
    """Fail closed when ssh-keygen is unavailable.

    The policy signature is the only real key-based authority in this
    feature. Treating a missing ssh-keygen as "unsigned but acceptable"
    would silently return every workspace to the old hash-pin model, which
    is exactly the weakness chainlink #285 exists to remove.
    """
    path = ssh_keygen_path()
    if path is None:
        raise AcceptanceError(
            "ssh-keygen is required to sign or verify an acceptance policy, but it is not "
            "on PATH; refusing to fall back to the old self-computed hash row (fail closed)"
        )
    return path


def policy_signature_payload(entry: dict) -> bytes:
    """The canonical bytes the human's SSH key signs.

    It is the canonical JSON (sorted keys, no whitespace) of the signed
    fields, with a trailing newline so the signed message is a text file.
    Both signing and verification build it from the row's own fields, so a
    reordered or re-indented row still verifies while any value change does
    not.
    """
    return (canonical_json({name: entry.get(name) for name in _POLICY_SIGNED_FIELDS}) + "\n").encode(
        "utf-8"
    )


def policy_revocation_signature_payload(entry: dict) -> bytes:
    """The canonical bytes a human signs to revoke one policy pin.

    Chainlink #291. The binding names the exact policy bytes (`policy_sha256`),
    the reviewer/date and a required reason, so the signature cannot be
    replayed as a fresh policy acceptance or as a different withdrawal.
    """
    return (
        canonical_json({name: entry.get(name) for name in _POLICY_REVOCATION_SIGNED_FIELDS}) + "\n"
    ).encode("utf-8")


def _policy_revocation_hash(entry: dict) -> str:
    """Envelope hash over the complete signed revocation row.

    `logged_at` and the hash itself are excluded; the signature is included,
    so the next event's `previous_event_sha256` commits to the whole signed
    envelope (chainlink #293).
    """
    return sha256_text(
        canonical_json({name: entry.get(name) for name in _POLICY_REVOCATION_ROW_FIELDS})
    )


def _run_ssh_keygen(arguments: list[str], *, message: bytes | None = None) -> subprocess.CompletedProcess:
    command = [require_ssh_keygen(), *arguments]
    try:
        return subprocess.run(
            command,
            input=message,
            capture_output=True,
            check=False,
        )
    except OSError as exc:
        raise AcceptanceError(f"could not run ssh-keygen ({' '.join(command)}): {exc}") from exc


def sign_policy_payload(
    payload: bytes,
    *,
    signing_key: Path | None = None,
    signature_path: Path | None = None,
    namespace: str = POLICY_SIGNATURE_NAMESPACE,
) -> str:
    """Produce the armored SSH signature over `payload`.

    Exactly one of `signing_key` (sign now) and `signature_path` (use a
    signature made elsewhere) is accepted. The signer supplies the human's
    own key; Ligature never stores or invents one.

    Chainlink #293: `namespace` is a parameter so a spot-check decision or a
    sampling-batch event is signed under its own purpose, never replayable as
    a policy signature (the SSH signature format binds the namespace into the
    signed message).
    """
    if (signing_key is None) == (signature_path is None):
        raise AcceptanceError(
            "signing a human acceptance act requires exactly one of --signing-key "
            "(sign now with ssh-keygen) or --signature (a pre-made ssh-keygen -Y "
            "signature), because the hash row alone is not authority"
        )
    if signature_path is not None:
        try:
            signature = signature_path.read_text()
        except OSError as exc:
            raise AcceptanceError(f"cannot read the signature {signature_path}: {exc}") from exc
        if "BEGIN SSH SIGNATURE" not in signature:
            raise AcceptanceError(
                f"{signature_path} does not contain an armored SSH signature "
                "(expected a `-----BEGIN SSH SIGNATURE-----` block)"
            )
        return signature
    with tempfile.TemporaryDirectory(prefix="ligature-sign-") as raw:
        payload_path = Path(raw) / "row"
        payload_path.write_bytes(payload)
        result = _run_ssh_keygen(
            [
                "-Y",
                "sign",
                "-f",
                str(signing_key),
                "-n",
                namespace,
                str(payload_path),
            ]
        )
        signature_file = Path(str(payload_path) + ".sig")
        if result.returncode != 0 or not signature_file.exists():
            detail = result.stderr.decode("utf-8", "replace").strip() or "no stderr"
            raise AcceptanceError(
                f"ssh-keygen could not sign the {namespace!r} row with {signing_key} "
                f"(exit {result.returncode}): {detail}"
            )
        return signature_file.read_text()


def _policy_anchor_config(descriptor: dict | None) -> str | None:
    """The anchored allowed_signers hash declared by the descriptor."""
    write_set = descriptor.get("write_set") if isinstance(descriptor, dict) else None
    write_set = write_set if isinstance(write_set, dict) else {}
    anchor = write_set.get(POLICY_SIGNERS_ANCHOR_FIELD)
    if anchor is None:
        return None
    if not isinstance(anchor, str) or not _HASH_RE.match(anchor):
        raise AcceptanceError(
            f"project-descriptor.json write_set.{POLICY_SIGNERS_ANCHOR_FIELD} is not a "
            "`sha256:<64 hex>` hash"
        )
    return anchor


def policy_allowed_signers_anchor(descriptor: dict | None) -> str:
    """The trusted allowed_signers hash, or a fail-closed refusal.

    Chainlink #287: the signed policy row embeds the signer list it was
    verified against. That is enough to detect an edit *after* it was signed,
    but not enough to stop a writer who can rewrite both the policy and the
    row: they can embed their own key and sign with it. The descriptor is the
    user-owned document the doctor checks, so its declared hash is the anchor
    the row is compared against on every load.
    """
    anchor = _policy_anchor_config(descriptor)
    if anchor is None:
        raise AcceptanceError(
            "project-descriptor.json does not anchor the trusted acceptance-policy signers: add "
            f"write_set.{POLICY_SIGNERS_ANCHOR_FIELD} = sha256 of the human-owned allowed_signers "
            "file. A signature row that carries its own signer list cannot anchor itself"
        )
    return anchor


def _verify_policy_row_signature(
    entry: dict,
    descriptor: dict | None,
    payload_fn,
    *,
    namespace: str = POLICY_SIGNATURE_NAMESPACE,
    label: str = "acceptance-policy",
) -> None:
    """Shared `ssh-keygen -Y verify` check for an anchored signed row.

    Checks, in order: the row names the fixed namespace for its purpose, its
    pinned allowed_signers content matches its own hash *and* the hash the
    project descriptor anchors, and ssh-keygen accepts `payload_fn(entry)`
    with the named signer. Any failure is an AcceptanceError; there is no
    "hash row only" path. Chainlink #293 reuses this for spot-check and
    sampling rows so they inherit exactly the same signer-list anchor rules
    as acceptances while staying in their own namespace.
    """
    for name in ("signer", "signature", "allowed_signers", "allowed_signers_sha256"):
        value = entry.get(name)
        if not isinstance(value, str) or not value.strip():
            raise AcceptanceError(
                f"{label} row is missing {name}: a hash-pin row without an "
                "ssh-keygen signature is not authority"
            )
    declared_namespace = entry.get("signature_namespace")
    if declared_namespace != namespace:
        raise AcceptanceError(
            f"{label} signature namespace {declared_namespace!r} is not "
            f"{namespace!r}; a signature made for another purpose is refused"
        )
    allowed_signers = entry["allowed_signers"]
    expected_allowed = sha256_text(allowed_signers)
    if entry["allowed_signers_sha256"] != expected_allowed:
        raise AcceptanceError(
            "the pinned allowed_signers content does not hash to allowed_signers_sha256; "
            "the row was edited after it was pinned"
        )
    anchor = policy_allowed_signers_anchor(descriptor)
    if entry["allowed_signers_sha256"] != anchor:
        raise AcceptanceError(
            f"the {label} row's allowed_signers hash does not match the trusted anchor in "
            f"project-descriptor.json write_set.{POLICY_SIGNERS_ANCHOR_FIELD} (row "
            f"{entry['allowed_signers_sha256']}, anchor {anchor}); a row that carries its own "
            "signer list is not authority"
        )
    with tempfile.TemporaryDirectory(prefix="ligature-verify-") as raw:
        allowed_path = Path(raw) / "allowed_signers"
        signature_file = Path(raw) / "row.sig"
        allowed_path.write_text(allowed_signers)
        signature_file.write_text(entry["signature"])
        result = _run_ssh_keygen(
            [
                "-Y",
                "verify",
                "-f",
                str(allowed_path),
                "-I",
                entry["signer"],
                "-n",
                namespace,
                "-s",
                str(signature_file),
            ],
            message=payload_fn(entry),
        )
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", "replace").strip() or result.stdout.decode(
            "utf-8", "replace"
        ).strip()
        raise AcceptanceError(
            f"the {label} signature from signer {entry['signer']!r} does not "
            f"verify with ssh-keygen against the pinned allowed_signers file"
            + (f": {detail}" if detail else "")
        )


def verify_policy_signature(entry: dict, descriptor: dict | None) -> None:
    """Verify one policy acceptance row with `ssh-keygen -Y verify`."""
    _verify_policy_row_signature(entry, descriptor, policy_signature_payload)


def verify_policy_revocation(entry: dict, descriptor: dict | None) -> None:
    """Verify one signed policy-revocation row (chainlink #291)."""
    _verify_policy_row_signature(entry, descriptor, policy_revocation_signature_payload)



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
    #: Chainlink #293: the envelope hash of the acceptance event that backs
    #: this policy. Verifications, approval rows and grants bind to it, so
    #: re-accepting identical policy bytes (a new event) cannot revive an old
    #: grant made under the previous acceptance event.
    event_hash: str | None = None
    chain_sequence: int | None = None
    #: Chainlink #291: fraction (0..1) of verifier-agent approvals a human has
    #: asked to spot-check. 0 means none; the value only comes from the signed
    #: policy, so an agent cannot lower it without a fresh human signature.
    spot_check_rate: float = 0.0
    #: Chainlink #306: `os-user` (default, hardened OS-uid separation) or
    #: `registered-agent` (single-account mode based on declared
    #: registrations). Part of the signed policy bytes.
    separation: str = SEPARATION_OS_USER
    #: Set when the latest human event for this policy path is a signed
    #: revocation. A revoked policy keeps its path/id for reporting but has no
    #: rules, so every artifact is human-required (`policy_decision`).
    revoked: bool = False
    revoked_at: str | None = None
    revocation_reason: str | None = None
    #: Chainlink #294: optional stage manifest pinned by digest in the signed
    #: policy document (``stage_manifest: {path, sha256}``). ``None`` keeps
    #: the pre-#294 opt-in behaviour (policy decides authority without a
    #: manifest). When present, the manifest may only narrow authority.
    stage_manifest: dict | None = None
    stage_manifest_path: str | None = None
    stage_manifest_sha256: str | None = None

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
def spot_check_rate_for(document: dict) -> float:
    """The signed policy's spot-check rate, or 0 when it declares none.

    Chainlink #291. `spot_check_rate` is the supported field (0..1). The
    pre-#291 `spot_check.percentage` (0..100) is still read for compatibility,
    but a policy may not declare both: two spellings of one quota would let a
    reader and a signer disagree about what the human signed.
    """
    rate = document.get("spot_check_rate")
    legacy = document.get("spot_check")
    if rate is not None and legacy is not None:
        raise AcceptanceError(
            "acceptance policy declares both spot_check_rate and the legacy spot_check.percentage; "
            "declare one sampling quota"
        )
    if rate is not None:
        if isinstance(rate, bool) or not isinstance(rate, (int, float)):
            raise AcceptanceError("acceptance policy spot_check_rate must be a number between 0 and 1")
        if not 0 <= float(rate) <= 1:
            raise AcceptanceError(
                f"acceptance policy spot_check_rate {rate!r} is outside 0..1; 0 means no sampling"
            )
        return float(rate)
    if legacy is None:
        return 0.0
    if not isinstance(legacy, dict):
        raise AcceptanceError("acceptance policy spot_check must be an object")
    percentage = legacy.get("percentage")
    if isinstance(percentage, bool) or not isinstance(percentage, int):
        raise AcceptanceError("acceptance policy spot_check.percentage must be an integer 0..100")
    if not 0 <= percentage <= 100:
        raise AcceptanceError(
            f"acceptance policy spot_check.percentage {percentage!r} is outside 0..100"
        )
    return percentage / 100.0


def validate_policy_rules(document: dict) -> None:
    """Refuse a policy that weakens a structural rule.

    Called before signing and again on every load, so a hand-edited file
    cannot bypass it by skipping the signing command.
    """
    # Chainlink #291: the sampling quota has exactly one signed spelling. This
    # validates the number, but the *authority* is the human's signature: any
    # edit is refused by the hash-pin check in load_policy.
    spot_check_rate = spot_check_rate_for(document)
    # Chainlink #306: the separation mode is part of the signed document.
    # `registered-agent` is the single-account mode; it only reaches
    # verifier-agent approval when a human spot-check rate is strictly above
    # zero, so the policy loader refuses a zero floor rather than silently
    # clamping it.
    separation = document.get("separation", SEPARATION_OS_USER)
    if separation not in SEPARATION_MODES:
        raise AcceptanceError(
            f"acceptance policy separation {separation!r} must be one of "
            f"{', '.join(SEPARATION_MODES)}"
        )
    if separation == SEPARATION_REGISTERED_AGENT and spot_check_rate <= 0:
        raise AcceptanceError(
            "acceptance policy separation 'registered-agent' requires spot_check_rate > 0: "
            "single-account agent approvals must keep a human spot-check floor"
        )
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
            # Chainlink #292: auto is implemented, but only for the five
            # low-tier stage artifact kinds. It never applies to evidence,
            # call-site decisions, promotion/closure/policy/risk-tier
            # lowering, or any medium/high/critical tier. Refusing the
            # policy is stricter than silently downgrading it to a verifier
            # approval.
            if kind not in AUTO_ELIGIBLE_KINDS:
                raise AcceptanceError(
                    f"{context}: authority {AUTHORITY_AUTO!r} is only implemented for "
                    f"{', '.join(sorted(AUTO_ELIGIBLE_KINDS))} at low risk; {kind!r} stays "
                    "human-required"
                )
            if tier != "low":
                raise AcceptanceError(
                    f"{context}: authority {AUTHORITY_AUTO!r} is only implemented at low risk; "
                    f"{tier!r} risk stays human-required"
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
            if kind in LOW_TIER_AGENT_KINDS:
                # Chainlink #292: only a low-tier call-site decision may be
                # made by a verifier-agent. Medium is G16's explicit human
                # decision and high/critical are already refused above.
                if tier != "low":
                    raise AcceptanceError(
                        f"{context}: {kind!r} may only be verifier-agent-allowed at low risk; "
                        f"{tier!r} risk stays human-required"
                    )
            elif kind not in AGENT_ELIGIBLE_KINDS:
                raise AcceptanceError(
                    f"{context}: {kind!r} is not verifier-agent-eligible in this release; only "
                    f"{', '.join(sorted(AGENT_ELIGIBLE_KINDS))} and low-tier "
                    f"{', '.join(sorted(LOW_TIER_AGENT_KINDS))} may be agent-approved"
                )


# ---------------------------------------------------------------------------
# Stage manifest (chainlink #294)
# ---------------------------------------------------------------------------
def _manifest_path_problem(raw: object, *, label: str) -> str | None:
    """Validate one workspace-relative bounded path/glob in a manifest."""
    if not isinstance(raw, str) or not raw.strip():
        return f"{label} must be a non-empty workspace-relative path or glob"
    text = raw.strip()
    if text.startswith(("/", "~")) or "\\" in text or ".." in text.split("/"):
        return f"{label} {raw!r} must be workspace-relative and must not escape the workspace"
    if write_authorization._pattern_is_unbounded(text):
        return f"{label} {raw!r} is unbounded; name a bounded artifact path or glob"
    return None


def _normalize_manifest_role(
    raw: object,
    field_name: str,
    descriptor: dict,
    context: str,
) -> dict:
    """Normalize one producer/verifier/approver role declaration.

    A role is either a string identity (defaulting to an automation identity
    for producer/verifier and inferred from the descriptor for approver) or an
    object with ``identity`` and optional ``kind``/``run_id``.
    """
    if isinstance(raw, str):
        identity = raw.strip()
        explicit_kind = None
        run_id = None
    elif isinstance(raw, dict):
        identity = raw.get("identity")
        explicit_kind = raw.get("kind")
        run_id = raw.get("run_id")
        if isinstance(identity, str):
            identity = identity.strip()
    else:
        raise AcceptanceError(f"{context}.{field_name} must be an identity string or role object")
    if not isinstance(identity, str) or not identity:
        raise AcceptanceError(f"{context}.{field_name} requires a non-empty identity")
    if run_id is not None and (not isinstance(run_id, str) or not run_id.strip()):
        raise AcceptanceError(f"{context}.{field_name}.run_id must be a non-empty string when declared")
    declared_agents = write_authorization.verifier_agents(descriptor)
    declared_automation = _declared_exception_identities(descriptor)
    if explicit_kind is None:
        if field_name in ("producer", "verifier"):
            kind = "agent"
        else:
            kind = "agent" if identity in declared_agents else "human"
    else:
        kind = explicit_kind
    if kind not in ("agent", "human"):
        raise AcceptanceError(f"{context}.{field_name}.kind {kind!r} must be 'agent' or 'human'")
    if field_name == "producer" and identity in declared_automation:
        raise AcceptanceError(
            f"{context}.producer {identity!r} is a declared verifier-agent/supervisor identity: "
            "the author of an artifact cannot be an automation identity that verifies or approves it"
        )
    if field_name == "verifier":
        if kind != "agent":
            raise AcceptanceError(
                f"{context}.verifier {identity!r} must be a declared verifier-agent identity"
            )
        if identity not in declared_agents:
            raise AcceptanceError(
                f"{context}.verifier {identity!r} is not declared in "
                "write_set.authorized_verifiers in project-descriptor.json"
            )
    if field_name == "approver":
        if kind == "agent" and identity not in declared_agents:
            raise AcceptanceError(
                f"{context}.approver {identity!r} is not declared in "
                "write_set.authorized_verifiers in project-descriptor.json"
            )
        if kind == "human" and identity in declared_automation:
            raise AcceptanceError(
                f"{context}.approver {identity!r} is a declared automation identity and cannot "
                "occupy the human approver role"
            )
    return {"identity": identity, "kind": kind, "run_id": run_id.strip() if isinstance(run_id, str) else None}


def _manifest_declarations(stage_entry: dict) -> list[dict]:
    return list(stage_entry.get("artifacts") or [])


def _stage_key(value: str) -> str:
    return value.strip().lower().replace("_", "-")


def _manifest_dependency_cycle(
    declarations: list[dict], edges: dict[int, set[int]]
) -> list[int] | None:
    """Return one cycle of declaration indices in the predecessor graph."""
    colour: dict[int, int] = {}
    stack: list[int] = []

    def visit(node: int) -> list[int] | None:
        colour[node] = 1
        stack.append(node)
        for neighbour in sorted(edges.get(node, ())):
            if colour.get(neighbour, 0) == 1:
                cycle_start = stack.index(neighbour)
                return stack[cycle_start:] + [neighbour]
            if colour.get(neighbour, 0) == 0:
                found = visit(neighbour)
                if found is not None:
                    return found
        stack.pop()
        colour[node] = 2
        return None

    for node in range(len(declarations)):
        if colour.get(node, 0) == 0:
            found = visit(node)
            if found is not None:
                return found
    return None


def validate_stage_manifest(document: object, descriptor: dict) -> None:
    """Validate a stage manifest against its schema, descriptor and trust rules.

    Chainlink #294. In addition to the JSON Schema, this refuses:

    * identities not authorized by the descriptor (verifier/agent approver);
    * role impersonation (producer equal to verifier/approver, or a human
      role filled by a declared automation identity);
    * attempts to delegate reserved human decisions (promotion, closure,
      policy, risk-tier-lowering, high/critical and medium call-sites) to an
      automation approver;
    * path patterns that escape or are unbounded;
    * duplicate stage / artifact-kind declarations and cyclic predecessors.
    """
    if not isinstance(document, dict):
        raise AcceptanceError("stage manifest must be a JSON object")
    schema = _load_schema("stage-manifest-schema.json")
    errors = list(make_validator(schema).iter_errors(document))
    if errors:
        raise AcceptanceError(
            "stage manifest is schema-invalid:\n"
            + "\n".join(f"  - {error.message}" for error in errors)
        )
    if document.get("schema_version") != STAGE_MANIFEST_SCHEMA_VERSION:
        raise AcceptanceError(
            f"stage manifest schema_version {document.get('schema_version')!r} is not "
            f"{STAGE_MANIFEST_SCHEMA_VERSION!r}"
        )
    if document.get("kind") != STAGE_MANIFEST_KIND:
        raise AcceptanceError(
            f"stage manifest kind {document.get('kind')!r} is not {STAGE_MANIFEST_KIND!r}"
        )
    seen_stages: set[str] = set()
    for stage_index, stage_entry in enumerate(document.get("stages") or []):
        stage = stage_entry.get("stage")
        if not isinstance(stage, str) or not stage.strip():
            raise AcceptanceError(f"stage manifest stages[{stage_index}].stage must be non-empty")
        stage_key = _stage_key(stage)
        if stage_key in seen_stages:
            raise AcceptanceError(f"stage manifest declares stage {stage!r} more than once")
        seen_stages.add(stage_key)
        seen_kinds: dict[str, int] = {}
        declarations = _manifest_declarations(stage_entry)
        for decl_index, declaration in enumerate(declarations):
            context = f"stage manifest stage {stage!r} artifacts[{decl_index}]"
            kind = declaration.get("artifact_kind")
            if kind in seen_kinds:
                raise AcceptanceError(
                    f"{context}: duplicate artifact_kind {kind!r}; declare one entry per "
                    "stage/artifact kind"
                )
            seen_kinds[kind] = decl_index
            permitted = declaration.get("permitted_paths") or []
            if not permitted:
                raise AcceptanceError(f"{context}: permitted_paths must not be empty")
            for pattern in permitted:
                problem = _manifest_path_problem(pattern, label=f"{context}.permitted_paths")
                if problem:
                    raise AcceptanceError(problem)
            roles = {}
            for role_name in STAGE_MANIFEST_ROLES:
                roles[role_name] = _normalize_manifest_role(
                    declaration.get(role_name), role_name, descriptor, context
                )
            producer, verifier, approver = (
                roles["producer"], roles["verifier"], roles["approver"]
            )
            if producer["identity"] == verifier["identity"]:
                raise AcceptanceError(
                    f"{context}: producer identity {producer['identity']!r} equals the verifier "
                    "identity; the authoring agent cannot verify its own artifact"
                )
            if producer["identity"] == approver["identity"]:
                raise AcceptanceError(
                    f"{context}: producer identity {producer['identity']!r} equals the approver "
                    "identity; an author cannot approve its own artifact"
                )
            if (
                producer["run_id"] is not None
                and verifier["run_id"] is not None
                and producer["run_id"] == verifier["run_id"]
            ):
                raise AcceptanceError(
                    f"{context}: producer run_id {producer['run_id']!r} equals the verifier "
                    "run_id; verification must come from a different run"
                )
            # Chainlink #298: an agent approver acts through the verifier's
            # verification record (manifest_record_problems and approve-stage
            # compare the record's verifier to the approver role), so an agent
            # approver that names a different identity/run can never be
            # satisfied. Refuse it when the manifest is validated instead of
            # letting check-stage advertise an impossible approval.
            if approver["kind"] == "agent":
                if approver["identity"] != verifier["identity"]:
                    raise AcceptanceError(
                        f"{context}: agent approver identity {approver['identity']!r} does not "
                        f"match the verifier identity {verifier['identity']!r}; an agent "
                        "approver acts on the verifier's verification record and must be the "
                        "same identity"
                    )
                if (
                    approver["run_id"] is not None
                    and approver["run_id"] != verifier["run_id"]
                ):
                    raise AcceptanceError(
                        f"{context}: agent approver run_id {approver['run_id']!r} does not "
                        f"match the verifier run_id {verifier['run_id']!r}; an agent approver "
                        "must use the same run as the verifier"
                    )
            # Reserved human decisions can never be delegated to an agent
            # approver by a manifest. This is deliberately checked before the
            # policy is consulted: a manifest is a narrowing layer, not a
            # second source of policy authority.
            tiers = list(declaration.get("risk_tiers") or [])
            approver_is_agent = approver["kind"] == "agent"
            if approver_is_agent and any(tier in ALWAYS_HUMAN_TIERS for tier in tiers):
                raise AcceptanceError(
                    f"{context}: approver {approver['identity']!r} is an automation identity and "
                    "cannot be delegated a high/critical reserved human decision"
                )
            if kind in ALWAYS_HUMAN_KINDS and approver_is_agent:
                raise AcceptanceError(
                    f"{context}: {kind!r} is a reserved human decision and cannot be delegated to "
                    f"automation approver {approver['identity']!r}"
                )
            if kind in ALWAYS_HUMAN_KINDS and approver["kind"] != "human":
                raise AcceptanceError(
                    f"{context}: {kind!r} is a reserved human decision; the manifest approver "
                    "must be a human role"
                )
            if (
                kind == "callsite-risk-decision"
                and approver_is_agent
                and (not tiers or any(tier != "low" for tier in tiers))
            ):
                raise AcceptanceError(
                    f"{context}: callsite-risk-decision may only have an automation approver "
                    "for low tier; medium/high/critical call-site decisions are reserved human "
                    "decisions and cannot be delegated by a manifest"
                )
            for check_name in declaration.get("required_checks") or []:
                if check_name in STAGE_MANIFEST_CHECK_NAMES:
                    continue
                if check_name.startswith("gate:") and check_name[5:] in STAGE_MANIFEST_GATE_IDS:
                    continue
                raise AcceptanceError(
                    f"{context}: required check {check_name!r} is not a supported verification "
                    f"check ({', '.join(sorted(STAGE_MANIFEST_CHECK_NAMES))} or "
                    f"gate:<{'|'.join(sorted(STAGE_MANIFEST_GATE_IDS))}>)"
                )
            for pred_index, predecessor in enumerate(declaration.get("predecessors") or []):
                pred_context = f"{context}.predecessors[{pred_index}]"
                if "path" in predecessor:
                    problem = _manifest_path_problem(predecessor["path"], label=f"{pred_context}.path")
                    if problem:
                        raise AcceptanceError(problem)
                if "artifact_kind" not in predecessor and "path" not in predecessor:
                    raise AcceptanceError(
                        f"{pred_context}: must name a predecessor path and/or artifact_kind"
                    )
            for evidence_index, evidence in enumerate(declaration.get("handoff_evidence") or []):
                ev_context = f"{context}.handoff_evidence[{evidence_index}]"
                if isinstance(evidence, str):
                    raw_evidence_path = evidence
                    evidence_kind = "other"
                else:
                    raw_evidence_path = evidence.get("path")
                    evidence_kind = evidence.get("kind", "other")
                problem = _manifest_path_problem(raw_evidence_path, label=f"{ev_context}.path")
                if problem:
                    raise AcceptanceError(problem)
                if evidence_kind not in STAGE_MANIFEST_EVIDENCE_KINDS:
                    raise AcceptanceError(
                        f"{ev_context}.kind {evidence_kind!r} is not one of "
                        f"{', '.join(sorted(STAGE_MANIFEST_EVIDENCE_KINDS))}"
                    )
        # Predecessor graph cycles among declarations of this stage. A
        # predecessor path may match another declaration through its permitted
        # paths; an explicit artifact_kind matches that declaration directly.
        edges: dict[int, set[int]] = {index: set() for index in range(len(declarations))}
        for decl_index, declaration in enumerate(declarations):
            for predecessor in declaration.get("predecessors") or []:
                targets: set[int] = set()
                pred_kind = predecessor.get("artifact_kind")
                if pred_kind is not None:
                    for other_index, other in enumerate(declarations):
                        if other.get("artifact_kind") == pred_kind:
                            targets.add(other_index)
                pred_path = predecessor.get("path")
                if pred_path is not None:
                    for other_index, other in enumerate(declarations):
                        if write_authorization.protecting_pattern(
                            list(other.get("permitted_paths") or []), pred_path
                        ) is not None:
                            targets.add(other_index)
                edges[decl_index].update(targets)
        cycle = _manifest_dependency_cycle(declarations, edges)
        if cycle is not None:
            kinds = [declarations[index].get("artifact_kind") for index in cycle]
            raise AcceptanceError(
                f"stage manifest stage {stage!r} has a cyclic predecessor dependency: "
                + " -> ".join(str(item) for item in kinds)
            )


def read_stage_manifest_for_policy(
    workspace: Path,
    descriptor: dict,
    document: dict,
) -> tuple[dict | None, str | None, str | None]:
    """Read and verify the optional manifest pinned by a policy document.

    Returns ``(manifest, relative_path, sha256)`` or ``(None, None, None)``
    when the document does not declare a manifest. A declared manifest that is
    missing, escapes the workspace, does not match the pinned digest, or fails
    :func:`validate_stage_manifest` is a refusal -- never a silent fallback.
    """
    pin = document.get("stage_manifest")
    if pin is None:
        return None, None, None
    if not isinstance(pin, dict):
        raise AcceptanceError("acceptance policy stage_manifest must be an object with path and sha256")
    raw_path = pin.get("path")
    expected = pin.get("sha256")
    problem = _manifest_path_problem(raw_path, label="acceptance policy stage_manifest.path")
    if problem:
        raise AcceptanceError(problem)
    if not isinstance(expected, str) or not _HASH_RE.match(expected):
        raise AcceptanceError(
            "acceptance policy stage_manifest.sha256 must be a sha256:<64 hex> digest"
        )
    assert isinstance(raw_path, str)
    rel = raw_path.strip()
    path = workspace / rel
    try:
        resolved = path.resolve()
        resolved.relative_to(workspace.resolve())
    except (OSError, ValueError):
        raise AcceptanceError(
            f"stage manifest {rel!r} resolves outside the workspace {workspace} -- refusing"
        )
    if not path.exists():
        raise AcceptanceError(
            f"acceptance policy pins stage manifest {rel} at {expected}, but the file does not "
            "exist; add the manifest or remove the pin and re-sign the policy"
        )
    if path.is_symlink() or not path.is_file():
        raise AcceptanceError(f"stage manifest {rel} must be a regular file, not a symlink or special file")
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise AcceptanceError(f"stage manifest {rel} cannot be read: {exc}") from exc
    actual = sha256_bytes(raw)
    if actual != expected:
        raise AcceptanceError(
            f"stage manifest {rel} has changed since the signed acceptance policy pinned it "
            f"(pinned {expected}, current {actual}): a manifest edit requires a fresh human "
            "policy signature"
        )
    try:
        manifest = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AcceptanceError(f"stage manifest {rel} cannot be read as JSON: {exc}") from exc
    validate_stage_manifest(manifest, descriptor)
    return manifest, rel, actual


def stage_declaration_for(
    manifest: dict | None,
    stage: str,
    artifact_kind: str,
    artifact_rel: str,
) -> dict | None:
    """The manifest declaration for one stage/kind/path, or None."""
    if not isinstance(manifest, dict):
        return None
    want = _stage_key(stage)
    for stage_entry in manifest.get("stages") or []:
        if _stage_key(str(stage_entry.get("stage", ""))) != want:
            continue
        for declaration in stage_entry.get("artifacts") or []:
            if declaration.get("artifact_kind") != artifact_kind:
                continue
            if write_authorization.protecting_pattern(
                list(declaration.get("permitted_paths") or []), artifact_rel
            ) is not None:
                return declaration
        return None
    return None


def manifest_stage_declared(manifest: dict | None, stage: str) -> bool:
    if not isinstance(manifest, dict):
        return False
    want = _stage_key(stage)
    return any(_stage_key(str(entry.get("stage", ""))) == want for entry in manifest.get("stages") or [])


def declaration_roles(declaration: dict, descriptor: dict) -> dict[str, dict]:
    roles = {}
    for role_name in STAGE_MANIFEST_ROLES:
        roles[role_name] = _normalize_manifest_role(
            declaration.get(role_name), role_name, descriptor, "stage manifest declaration"
        )
    return roles


def effective_policy_authority(
    policy: Policy,
    stage: str,
    artifact_kind: str,
    risk_tier: str,
    artifact_rel: str,
    *,
    lane: Lane,
    descriptor: dict | None = None,
) -> tuple[str, list[dict]]:
    """Policy authority narrowed by the signed stage manifest (chainlink #294).

    The signed policy is the only source of authority. A configured manifest
    can only turn authority into ``human-required`` -- by omitting the stage,
    kind or path, or by declaring a human approver -- never into a verifier or
    automatic authority the policy does not grant. A workspace with no pinned
    manifest keeps the pre-#294 policy behaviour (opt-in).
    """
    base = policy_decision(policy, artifact_kind, risk_tier, lane=lane)
    if policy.stage_manifest is None:
        return base, []
    reasons: list[dict] = []
    if base == AUTHORITY_HUMAN:
        return AUTHORITY_HUMAN, [
            {
                "code": "policy-human-required",
                "message": (
                    f"{artifact_kind} at {risk_tier} risk is human-required under "
                    f"{policy.rel_path or 'the default policy'}"
                ),
            }
        ]
    if not manifest_stage_declared(policy.stage_manifest, stage):
        return AUTHORITY_HUMAN, [
            {
                "code": "manifest-stage-undeclared",
                "message": f"stage {stage!r} is not declared in the pinned stage manifest",
            }
        ]
    declaration = stage_declaration_for(
        policy.stage_manifest, stage, artifact_kind, artifact_rel
    )
    if declaration is None:
        return AUTHORITY_HUMAN, [
            {
                "code": "manifest-undeclared",
                "message": (
                    f"{artifact_kind} at {artifact_rel!r} is not declared in stage {stage!r} of "
                    "the pinned stage manifest; an undeclared artifact is human-required"
                ),
            }
        ]
    # The manifest has no authority field of its own. A human approver role
    # narrows an otherwise agent-approvable artifact to human-required.
    raw_approver = declaration.get("approver")
    if isinstance(raw_approver, dict):
        approver_kind = raw_approver.get("kind")
        approver_identity = raw_approver.get("identity")
    elif isinstance(raw_approver, str):
        approver_kind = None
        approver_identity = raw_approver.strip()
    else:
        approver_kind = None
        approver_identity = None
    if approver_kind is None and descriptor is not None and approver_identity:
        approver_kind = (
            "agent"
            if approver_identity in write_authorization.verifier_agents(descriptor)
            else "human"
        )
    if approver_kind == "human":
        return AUTHORITY_HUMAN, [
            {
                "code": "manifest-human-approver",
                "message": (
                    f"stage manifest declares a human approver for {artifact_kind} at "
                    f"{artifact_rel!r}"
                ),
            }
        ]
    return base, reasons


def manifest_role_problems(
    declaration: dict,
    descriptor: dict,
    *,
    author_identity: str | None = None,
    author_run_id: str | None = None,
    verifier_identity: str | None = None,
    verifier_run_id: str | None = None,
    approver_identity: str | None = None,
    approver_run_id: str | None = None,
) -> list[dict]:
    """Machine-readable mismatches between evidence identities and roles."""
    roles = declaration_roles(declaration, descriptor)
    problems: list[dict] = []
    checks = (
        ("producer", roles["producer"], author_identity, author_run_id),
        ("verifier", roles["verifier"], verifier_identity, verifier_run_id),
        ("approver", roles["approver"], approver_identity, approver_run_id),
    )
    for role_name, role, identity, run_id in checks:
        if identity is not None and identity != role["identity"]:
            problems.append(
                {
                    "code": "role-impersonation",
                    "role": role_name,
                    "message": (
                        f"{role_name} identity {identity!r} does not match the manifest role "
                        f"{role['identity']!r}"
                    ),
                }
            )
        if (
            identity is not None
            and run_id is not None
            and role["run_id"] is not None
            and run_id != role["run_id"]
        ):
            problems.append(
                {
                    "code": "role-impersonation",
                    "role": role_name,
                    "message": (
                        f"{role_name} run id {run_id!r} does not match the manifest role run "
                        f"{role['run_id']!r}"
                    ),
                }
            )
    return problems


def manifest_required_check_problems(declaration: dict, record: dict) -> list[dict]:
    """Why a verification record does not satisfy the manifest's checks."""
    required = list(declaration.get("required_checks") or [])
    if not required:
        return []
    statuses = {
        check.get("name"): check.get("status")
        for check in (record.get("checks") or [])
        if isinstance(check, dict)
    }
    problems: list[dict] = []
    for name in required:
        if name not in statuses:
            problems.append(
                {
                    "code": "required-check-missing",
                    "check": name,
                    "message": f"verification record is missing required check {name!r}",
                }
            )
        elif statuses[name] != "pass":
            problems.append(
                {
                    "code": "required-check-failed",
                    "check": name,
                    "message": (
                        f"verification check {name!r} is {statuses[name]!r}, not 'pass' "
                        "(a manifest required check must pass)"
                    ),
                }
            )
    return problems


def manifest_record_problems(
    declaration: dict,
    descriptor: dict,
    record: dict,
) -> list[dict]:
    author = record.get("author") or {}
    verifier = record.get("verifier") or {}
    problems = manifest_role_problems(
        declaration,
        descriptor,
        author_identity=author.get("identity"),
        author_run_id=author.get("run_id"),
        verifier_identity=verifier.get("identity"),
        verifier_run_id=verifier.get("run_id"),
        approver_identity=verifier.get("identity"),
        approver_run_id=verifier.get("run_id"),
    )
    problems.extend(manifest_required_check_problems(declaration, record))
    return problems


def manifest_prerequisite_problems(
    workspace: Path,
    declaration: dict,
) -> list[dict]:
    """Replay predecessor hashes and hand-off evidence for one declaration."""
    problems: list[dict] = []
    for predecessor in declaration.get("predecessors") or []:
        raw_path = predecessor.get("path")
        if raw_path is None:
            # A kind-only predecessor is resolved by the check-stage driver
            # against the stage's completed artifacts; no file hash to replay.
            continue
        rel = str(raw_path)
        target = workspace / rel
        expected = predecessor.get("sha256")
        draft = target.with_name(target.name + ".draft")
        if not target.exists():
            if draft.exists():
                problems.append(
                    {
                        "code": "predecessor-not-complete",
                        "path": rel,
                        "message": (
                            f"predecessor {rel} is only staged as a draft; approve it before "
                            "this artifact can proceed"
                        ),
                    }
                )
            else:
                problems.append(
                    {
                        "code": "missing-predecessor",
                        "path": rel,
                        "message": f"predecessor artifact {rel} does not exist",
                    }
                )
            continue
        if expected is not None:
            try:
                actual = sha256_file(target)
            except OSError as exc:
                problems.append(
                    {
                        "code": "missing-predecessor",
                        "path": rel,
                        "message": f"predecessor artifact {rel} cannot be read: {exc}",
                    }
                )
                continue
            if actual != expected:
                problems.append(
                    {
                        "code": "stale-predecessor-hash",
                        "path": rel,
                        "expected_sha256": expected,
                        "actual_sha256": actual,
                        "message": (
                            f"predecessor artifact {rel} hashes to {actual}, but the stage manifest "
                            f"pins {expected}; refresh the manifest (and re-sign the policy)"
                        ),
                    }
                )
    for evidence in declaration.get("handoff_evidence") or []:
        if isinstance(evidence, str):
            rel = evidence
            expected = None
        else:
            rel = str(evidence.get("path"))
            expected = evidence.get("sha256")
        path = workspace / rel
        if not path.exists():
            problems.append(
                {
                    "code": "missing-handoff-evidence",
                    "path": rel,
                    "message": f"hand-off evidence {rel} does not exist",
                }
            )
            continue
        if expected is not None:
            try:
                actual = sha256_file(path)
            except OSError as exc:
                problems.append(
                    {
                        "code": "missing-handoff-evidence",
                        "path": rel,
                        "message": f"hand-off evidence {rel} cannot be read: {exc}",
                    }
                )
                continue
            if actual != expected:
                problems.append(
                    {
                        "code": "stale-handoff-evidence",
                        "path": rel,
                        "expected_sha256": expected,
                        "actual_sha256": actual,
                        "message": (
                            f"hand-off evidence {rel} hashes to {actual}, but the stage manifest "
                            f"pins {expected}"
                        ),
                    }
                )
    return problems


# ---------------------------------------------------------------------------
# Policy ledger
# ---------------------------------------------------------------------------
#: The fields that identify *what* was signed, apart from the signature
#: material. Comparing this with the latest row is how `sign_policy` knows
#: the exact same policy/reviewer/date is already signed and refuses a
#: redundant re-sign.
_POLICY_REVIEW_FIELDS = (
    "policy_path",
    "policy_sha256",
    "policy_id",
    "policy_version",
    "reviewer",
    "reviewed_at",
)


def _policy_review_binding(entry: dict) -> dict:
    return {name: entry.get(name) for name in _POLICY_REVIEW_FIELDS}


def _policy_hash(entry: dict) -> str:
    """Envelope hash over the complete signed acceptance row.

    `logged_at` and the hash itself are excluded; the signature is included,
    so the next event's `previous_event_sha256` commits to the whole signed
    envelope (chainlink #293). A writer who can rewrite the row can recompute
    this, which is why `verify_policy_signature()` -- covering the sequence
    and predecessor too -- is what makes it authority.
    """
    return sha256_text(canonical_json({name: entry.get(name) for name in _POLICY_ROW_FIELDS}))


def policy_ledger_path(workspace: Path) -> Path:
    return workspace / POLICY_LEDGER_REL


_HELD_LEDGER_LOCKS = threading.local()


def ledger_lock_path(path: Path) -> Path:
    return path.with_name(path.name + ".lock")


@contextlib.contextmanager
def _jsonl_ledger_lock(path: Path):
    """Serialize read-validate-append cycles on one append-only JSONL ledger.

    The lock is a sibling file, so the ledger itself stays a plain JSONL
    document. The sequence/predecessor of a new event can only be chosen
    while holding the chain still; two concurrent writers that both read the
    same head would otherwise append two events at the same sequence
    (concurrent siblings or a duplicated spot-check read), which is exactly
    the broken state the readers refuse.

    Re-entrant within one thread (chainlink #299): the low-level appenders
    take the lock themselves, and the callers that validate-then-append
    already hold it, so a nested acquisition must not deadlock on its own
    `flock`.
    """
    held = getattr(_HELD_LEDGER_LOCKS, "paths", None)
    if held is None:
        held = _HELD_LEDGER_LOCKS.paths = set()
    key = os.path.realpath(str(path))  # same key before and after the mkdir
    if key in held:
        yield
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = ledger_lock_path(path)
    with lock_path.open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        held.add(key)
        try:
            yield
        finally:
            held.discard(key)
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


@contextlib.contextmanager
def _policy_ledger_lock(workspace: Path):
    """Serialize every read-validate-append on the policy ledger."""
    with _jsonl_ledger_lock(policy_ledger_path(workspace)):
        yield


@contextlib.contextmanager
def _sampling_ledger_lock(workspace: Path):
    """Serialize read-validate-append on the commit-reveal sampling ledger."""
    with _jsonl_ledger_lock(sampling_ledger_path(workspace)):
        yield


@contextlib.contextmanager
def _spot_check_ledger_lock(workspace: Path):
    """Serialize read-validate-append on the spot-check decision ledger."""
    with _jsonl_ledger_lock(spot_check_ledger_path(workspace)):
        yield


def _ledger_raw_digest(workspace: Path) -> str:
    """SHA-256 of the raw policy ledger bytes (the empty file when absent).

    A genesis event commits to this digest, so every legacy row a workspace
    carried before the chained history is archived under a digest the human
    signed. It is evidence, never authority ordering.
    """
    try:
        return sha256_bytes(policy_ledger_path(workspace).read_bytes())
    except FileNotFoundError:
        return sha256_bytes(b"")


def _chain_head(workspace: Path, rel: str) -> dict | None:
    """The latest chained event for `rel`, or None when the path has none.

    Raises when the ledger has any problem: appending to a damaged chain
    would legitimise it.
    """
    acceptances, revocations, problems, _legacy, last_events = read_policy_ledger_events(workspace)
    if problems:
        raise AcceptanceError("; ".join(problems))
    line, _kind = last_events.get(rel, (0, ""))
    if not line:
        return None
    for entry in (*acceptances, *revocations):
        if entry.get("_ledger_line") == line:
            return entry
    return None  # pragma: no cover -- parser invariant


def _chain_fields(
    workspace: Path,
    rel: str,
    *,
    head: dict | None = None,
) -> dict:
    """The sequence/predecessor fields for the next event on `rel`.

    The first event is a signed genesis (`sequence: 1`, no predecessor) that
    commits to the legacy ledger digest and the state the human chose. All
    later events name the previous envelope hash.
    """
    if head is None:
        head = _chain_head(workspace, rel)
    if head is None:
        return {
            "sequence": 1,
            "previous_event_sha256": None,
            "legacy_ledger_sha256": _ledger_raw_digest(workspace),
            "legacy_state": "active",
        }
    return {
        "sequence": int(head["sequence"]) + 1,
        "previous_event_sha256": head["_event_hash"],
        "legacy_ledger_sha256": None,
        "legacy_state": None,
    }


def _policy_acceptance_problem(entry: dict, lineno: int, path: Path, version) -> str | None:
    if version != POLICY_LEDGER_SCHEMA_VERSION:
        return (
            f"acceptance-policy ledger {path} line {lineno}: schema_version "
            f"{version!r} is not {POLICY_LEDGER_SCHEMA_VERSION!r}"
        )
    if entry.get("event") != "accept":
        return f"acceptance-policy ledger {path} line {lineno}: event is not 'accept'"
    if not isinstance(entry.get("policy_path"), str) or not entry["policy_path"]:
        return f"acceptance-policy ledger {path} line {lineno}: policy_path is missing"
    if not isinstance(entry.get("policy_sha256"), str) or not _HASH_RE.match(entry["policy_sha256"]):
        return f"acceptance-policy ledger {path} line {lineno}: policy_sha256 is invalid"
    if not isinstance(entry.get("policy_id"), str) or not entry["policy_id"].startswith("AP-"):
        return f"acceptance-policy ledger {path} line {lineno}: policy_id is invalid"
    if not isinstance(entry.get("policy_version"), str) or not _POLICY_VERSION_RE.match(
        entry["policy_version"]
    ):
        return f"acceptance-policy ledger {path} line {lineno}: policy_version is invalid"
    if not isinstance(entry.get("reviewer"), str) or not entry["reviewer"].strip():
        return f"acceptance-policy ledger {path} line {lineno}: reviewer is missing"
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", entry.get("reviewed_at") or ""):
        return f"acceptance-policy ledger {path} line {lineno}: reviewed_at is invalid"
    problem = _policy_chain_fields_problem(entry, lineno, path, "acceptance")
    if problem:
        return problem
    if not isinstance(entry.get("signer"), str) or not entry["signer"].strip():
        return f"acceptance-policy ledger {path} line {lineno}: signer is missing"
    if entry.get("signature_namespace") != POLICY_SIGNATURE_NAMESPACE:
        return (
            f"acceptance-policy ledger {path} line {lineno}: signature namespace "
            f"{entry.get('signature_namespace')!r} is not {POLICY_SIGNATURE_NAMESPACE!r}"
        )
    if not isinstance(entry.get("allowed_signers"), str) or not entry["allowed_signers"].strip():
        return f"acceptance-policy ledger {path} line {lineno}: allowed_signers content is missing"
    if not isinstance(entry.get("signature"), str) or "BEGIN SSH SIGNATURE" not in entry["signature"]:
        return (
            f"acceptance-policy ledger {path} line {lineno}: signature is missing or not an "
            "armored SSH signature"
        )
    expected = _policy_hash(entry)
    if entry.get("acceptance_hash") != expected:
        return (
            f"acceptance-policy ledger {path} line {lineno} does not hash to its own binding "
            f"(recorded {entry.get('acceptance_hash')!r}, recomputed {expected!r}) -- the row was "
            "edited after it was recorded"
        )
    return None


def _policy_chain_fields_problem(
    entry: dict, lineno: int, path: Path, label: str
) -> str | None:
    """Validate the chain fields shared by acceptance and revocation rows.

    Sequence 1 is a signed genesis: it has no predecessor and must commit to
    the digest of the legacy rows it replaces plus the state the human chose.
    Every later event names its predecessor's envelope hash and the next
    sequence. Consecutive-sequence and predecessor equality are enforced
    across the whole chain by `read_policy_ledger_events`, not only here.
    """
    sequence = entry.get("sequence")
    if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 1:
        return f"acceptance-policy ledger {path} line {lineno}: {label} sequence is invalid"
    previous = entry.get("previous_event_sha256")
    legacy_digest = entry.get("legacy_ledger_sha256")
    legacy_state = entry.get("legacy_state")
    if sequence == 1:
        if previous is not None:
            return (
                f"acceptance-policy ledger {path} line {lineno}: {label} genesis must not name a "
                "predecessor"
            )
        if not isinstance(legacy_digest, str) or not _HASH_RE.match(legacy_digest):
            return (
                f"acceptance-policy ledger {path} line {lineno}: {label} genesis does not commit "
                "to a legacy ledger digest"
            )
        if legacy_state not in ("active", "revoked"):
            return (
                f"acceptance-policy ledger {path} line {lineno}: {label} genesis does not record "
                "the chosen legacy state (active or revoked)"
            )
    else:
        if not isinstance(previous, str) or not _HASH_RE.match(previous):
            return (
                f"acceptance-policy ledger {path} line {lineno}: {label} does not name a valid "
                "previous_event_sha256"
            )
        if legacy_digest is not None or legacy_state is not None:
            return (
                f"acceptance-policy ledger {path} line {lineno}: {label} after the genesis must "
                "not carry legacy-archive fields"
            )
    return None


def _policy_revocation_problem(entry: dict, lineno: int, path: Path) -> str | None:
    version = entry.get("schema_version")
    if version != POLICY_REVOCATION_SCHEMA_VERSION:
        return (
            f"acceptance-policy ledger {path} line {lineno}: revocation schema_version "
            f"{version!r} is not {POLICY_REVOCATION_SCHEMA_VERSION!r}"
        )
    if entry.get("event") != "revoke":
        return f"acceptance-policy ledger {path} line {lineno}: revocation event is not 'revoke'"
    if not isinstance(entry.get("policy_path"), str) or not entry["policy_path"]:
        return f"acceptance-policy ledger {path} line {lineno}: revocation policy_path is missing"
    if not isinstance(entry.get("policy_sha256"), str) or not _HASH_RE.match(entry["policy_sha256"]):
        return f"acceptance-policy ledger {path} line {lineno}: revocation policy_sha256 is invalid"
    if not isinstance(entry.get("policy_id"), str) or not entry["policy_id"].startswith("AP-"):
        return f"acceptance-policy ledger {path} line {lineno}: revocation policy_id is invalid"
    if not isinstance(entry.get("policy_version"), str) or not _POLICY_VERSION_RE.match(
        entry["policy_version"]
    ):
        return f"acceptance-policy ledger {path} line {lineno}: revocation policy_version is invalid"
    if not isinstance(entry.get("reviewer"), str) or not entry["reviewer"].strip():
        return f"acceptance-policy ledger {path} line {lineno}: revocation reviewer is missing"
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", entry.get("revoked_at") or ""):
        return f"acceptance-policy ledger {path} line {lineno}: revocation revoked_at is invalid"
    if not isinstance(entry.get("reason"), str) or not entry["reason"].strip():
        return f"acceptance-policy ledger {path} line {lineno}: revocation reason is missing"
    problem = _policy_chain_fields_problem(entry, lineno, path, "revocation")
    if problem:
        return problem
    if not isinstance(entry.get("signer"), str) or not entry["signer"].strip():
        return f"acceptance-policy ledger {path} line {lineno}: revocation signer is missing"
    if entry.get("signature_namespace") != POLICY_SIGNATURE_NAMESPACE:
        return (
            f"acceptance-policy ledger {path} line {lineno}: revocation signature namespace "
            f"{entry.get('signature_namespace')!r} is not {POLICY_SIGNATURE_NAMESPACE!r}"
        )
    if not isinstance(entry.get("allowed_signers"), str) or not entry["allowed_signers"].strip():
        return (
            f"acceptance-policy ledger {path} line {lineno}: revocation allowed_signers content "
            "is missing"
        )
    if not isinstance(entry.get("signature"), str) or "BEGIN SSH SIGNATURE" not in entry["signature"]:
        return (
            f"acceptance-policy ledger {path} line {lineno}: revocation signature is missing or "
            "not an armored SSH signature"
        )
    expected = _policy_revocation_hash(entry)
    if entry.get("revocation_hash") != expected:
        return (
            f"acceptance-policy ledger {path} line {lineno} revocation does not hash to its own "
            f"binding (recorded {entry.get('revocation_hash')!r}, recomputed {expected!r}) -- the "
            "row was edited after it was recorded"
        )
    return None


def read_policy_ledger_events(
    workspace: Path,
) -> tuple[list[dict], list[dict], list[str], list[int], dict[str, tuple[int, str]]]:
    """Read every policy-ledger event, in order, validating each hash chain.

    Returns `(acceptances, revocations, problems, legacy_lines, last_events)`.
    `last_events` maps a policy path to `(line, "acceptance"|"revocation")`,
    the latest human event for that path -- a re-signed policy becomes active
    again, and a signed revocation wins over an older acceptance.

    Chainlink #293: acceptance and revocation rows share a `2.0` envelope
    carrying `sequence` and `previous_event_sha256`. One chain is maintained
    per normalized policy path. A path's first event must be sequence 1 (a
    signed genesis committing to the legacy archive digest and the chosen
    state); each later event must name its predecessor's envelope hash and be
    exactly one sequence higher. A break (a copied row, a reordered pair, a
    skipped sequence, two concurrent siblings) is a problem for the whole
    ledger, so no agent authority is inferred from a damaged chain.

    Legacy `1.0`/`1.1` rows are archived as audit evidence, never parsed as
    authority, and never ordered against the chain: the genesis digest is
    what proves the human saw them.
    """
    path = policy_ledger_path(workspace)
    try:
        text = path.read_text()
    except FileNotFoundError:
        return [], [], [], [], {}
    except (OSError, UnicodeDecodeError) as exc:
        return [], [], [f"acceptance-policy ledger {path} cannot be read: {exc}"], [], {}

    acceptances: list[dict] = []
    revocations: list[dict] = []
    problems: list[str] = []
    legacy: list[int] = []
    parsed: list[dict] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError as exc:
            problems.append(f"acceptance-policy ledger {path} line {lineno} is not valid JSON: {exc}")
            continue
        if not isinstance(entry, dict):
            continue
        kind = entry.get("kind")
        if kind == POLICY_KIND:
            version = entry.get("schema_version")
            if version in (
                LEGACY_POLICY_LEDGER_SCHEMA_VERSION,
                PREVIOUS_SIGNED_POLICY_LEDGER_SCHEMA_VERSION,
            ):
                legacy.append(lineno)
                continue
            required = (
                "kind",
                "schema_version",
                *_POLICY_ROW_FIELDS,
                "acceptance_hash",
                "logged_at",
            )
            if any(name not in entry for name in required):
                problems.append(
                    f"acceptance-policy ledger {path} line {lineno} is not a well-formed policy "
                    "acceptance"
                )
                continue
            problem = _policy_acceptance_problem(entry, lineno, path, version)
            if problem:
                problems.append(problem)
                continue
            entry["_ledger_line"] = lineno
            entry["_event_kind"] = "acceptance"
            entry["_event_hash"] = _policy_hash(entry)
            parsed.append(entry)
            continue
        if kind == POLICY_REVOCATION_KIND:
            required = (
                "kind",
                "schema_version",
                *_POLICY_REVOCATION_ROW_FIELDS,
                "revocation_hash",
                "logged_at",
            )
            if any(name not in entry for name in required):
                problems.append(
                    f"acceptance-policy ledger {path} line {lineno} is not a well-formed policy "
                    "revocation"
                )
                continue
            problem = _policy_revocation_problem(entry, lineno, path)
            if problem:
                problems.append(problem)
                continue
            entry["_ledger_line"] = lineno
            entry["_event_kind"] = "revocation"
            entry["_event_hash"] = _policy_revocation_hash(entry)
            parsed.append(entry)
            continue

    # Chainlink #293: one chain per policy path, in ledger order. The ledger
    # may interleave paths, so each path is walked independently. A broken
    # chain reports one problem and stops trusting that path.
    chains: dict[str, list[dict]] = {}
    for entry in parsed:
        chains.setdefault(entry["policy_path"], []).append(entry)
    last_events: dict[str, tuple[int, str]] = {}
    for policy_path, events in chains.items():
        expected_sequence = 1
        previous_hash: str | None = None
        broken = False
        for entry in events:
            sequence = entry["sequence"]
            if sequence != expected_sequence:
                problems.append(
                    f"acceptance-policy ledger {path} line {entry['_ledger_line']}: "
                    f"{policy_path!r} chain expects sequence {expected_sequence} after "
                    f"{previous_hash}, found {sequence} -- a replayed, skipped or concurrent "
                    "policy event is not authority"
                )
                broken = True
                break
            if entry["previous_event_sha256"] != previous_hash:
                problems.append(
                    f"acceptance-policy ledger {path} line {entry['_ledger_line']}: "
                    f"{policy_path!r} event sequence {sequence} names predecessor "
                    f"{entry['previous_event_sha256']!r}, expected {previous_hash!r}; the row was "
                    "reordered or transplanted"
                )
                broken = True
                break
            previous_hash = entry["_event_hash"]
            expected_sequence += 1
        if broken:
            continue
        last_events[policy_path] = (
            events[-1]["_ledger_line"],
            events[-1]["_event_kind"],
        )

    for entry in parsed:
        if entry["_event_kind"] == "acceptance":
            acceptances.append(entry)
        else:
            revocations.append(entry)
    return acceptances, revocations, problems, legacy, last_events


def read_policy_ledger(
    workspace: Path,
) -> tuple[list[dict], list[str], list[int]]:
    """Read the signed policy acceptances.

    Returns `(signed_entries, problems, legacy_lines)`. A `1.0` row is the
    old self-hash-only shape; it is not an error (a workspace can migrate by
    re-signing) but it never appears in `signed_entries`, so it never grants
    authority. Revocation rows are parsed by `read_policy_ledger_events`;
    they never appear here.
    """
    entries, _revocations, problems, legacy, _last_events = read_policy_ledger_events(workspace)
    # `_ledger_line` is an internal ordering key used by `load_policy` and the
    # audit report; keep the public acceptance view exactly the row bytes.
    clean = [
        {
            name: value
            for name, value in entry.items()
            if not name.startswith("_")
        }
        for entry in entries
    ]
    return clean, problems, legacy


def _append_policy_acceptance(workspace: Path, entry: dict) -> None:
    path = policy_ledger_path(workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as stream:
        stream.write(json.dumps(entry, sort_keys=True) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def _append_policy_revocation(workspace: Path, entry: dict) -> None:
    """Append one signed revocation event to the policy ledger."""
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


def _resolve_input(path: Path | None) -> Path | None:
    """Resolve a caller-supplied input path against the process cwd.

    Chainlink #287: these are file arguments (`--signing-key`, `--signature`,
    `--allowed-signers`), so they follow the normal shell rule and are
    relative to where the human ran the command -- not silently relative to
    `--workspace`.
    """
    if path is None:
        return None
    return path if path.is_absolute() else (Path.cwd() / path)


def sign_policy(
    workspace: Path,
    descriptor: dict,
    *,
    reviewer: str,
    policy_path: Path | None = None,
    reviewed_at: str | None = None,
    signing_key: Path | None = None,
    signature_path: Path | None = None,
    allowed_signers_path: Path | None = None,
    signer: str | None = None,
    print_payload: bool = False,
) -> tuple[Policy | None, dict]:
    """Human-sign one acceptance policy with `ssh-keygen -Y sign`.

    This is the one human act the feature needs per project/stage. The
    command refuses a policy path that is not protected, a reviewer or
    signer that is a declared automation identity, an invalid rule set, a
    policy that is already signed at exactly these bytes, a missing
    ssh-keygen, a signer list whose hash is not the descriptor's anchor, and
    any signature that does not verify in the `ligature-policy` namespace
    against the trusted allowed_signers file.

    `signing_key` signs now; `signature_path` reuses a signature the human
    made elsewhere. Exactly one is required unless `print_payload` is set,
    in which case nothing is written and the exact bytes to sign are
    returned in `entry` for `--print-signing-payload`.
    """
    if not isinstance(reviewer, str) or not reviewer.strip():
        raise AcceptanceError("sign-acceptance-policy requires a non-empty --reviewer")
    reviewer = reviewer.strip()
    declared_automation = _declared_exception_identities(descriptor)
    if reviewer in declared_automation:
        raise AcceptanceError(
            f"--reviewer {reviewer!r} is declared as an automation identity "
            "(write_set.authorized_verifiers/authorized_supervisors); a policy signature is a "
            "human act and cannot be performed by an agent identity"
        )
    # Fail closed before any check that could otherwise leave the policy in
    # a half-signed state. `--print-signing-payload` signs nothing here, so
    # it works even on a host that has no ssh-keygen (the human signs
    # elsewhere and passes the result back with --signature).
    if not print_payload:
        require_ssh_keygen()
    signing_key = _resolve_input(signing_key)
    signature_path = _resolve_input(signature_path)
    allowed_signers_path = _resolve_input(allowed_signers_path)
    if print_payload and (signing_key is not None or signature_path is not None):
        supplied = "--signing-key" if signing_key is not None else "--signature"
        raise AcceptanceError(
            f"--print-signing-payload cannot be combined with {supplied}: it only prints the exact "
            "bytes to sign and writes nothing. Sign those bytes externally, then submit the "
            "result with --signature (and the same --reviewed-at)"
        )
    if not print_payload and (signing_key is None) == (signature_path is None):
        raise AcceptanceError(
            "signing an acceptance policy requires exactly one of --signing-key "
            "(sign now with ssh-keygen) or --signature (a pre-made ssh-keygen -Y "
            "signature), because the hash row alone is not authority"
        )
    if allowed_signers_path is None:
        raise AcceptanceError(
            "sign-acceptance-policy requires --allowed-signers: the SSH public keys that may "
            "sign a policy must be pinned in the signed row, not inferred from the signer"
        )
    try:
        allowed_signers = allowed_signers_path.read_text()
    except OSError as exc:
        raise AcceptanceError(f"cannot read --allowed-signers {allowed_signers_path}: {exc}") from exc
    if not allowed_signers.strip():
        raise AcceptanceError(f"--allowed-signers {allowed_signers_path} is empty")
    anchor = policy_allowed_signers_anchor(descriptor)
    allowed_signers_hash = sha256_text(allowed_signers)
    if allowed_signers_hash != anchor:
        raise AcceptanceError(
            f"--allowed-signers {allowed_signers_path} hashes to {allowed_signers_hash}, but "
            f"project-descriptor.json write_set.{POLICY_SIGNERS_ANCHOR_FIELD} anchors {anchor}: "
            "the signer list must be the human-owned file the descriptor names, not a different "
            "key set supplied to the command"
        )
    signer = (signer or reviewer).strip()
    if not signer:
        raise AcceptanceError("sign-acceptance-policy requires a non-empty --signer")
    if signer in declared_automation:
        raise AcceptanceError(
            f"--signer {signer!r} is declared as an automation identity "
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
    # Chainlink #294: a pinned stage manifest is validated here so a human
    # cannot sign a policy that pins a malformed manifest, a stale digest, or
    # a manifest that tries to delegate a reserved human decision.
    manifest, manifest_rel, manifest_sha = read_stage_manifest_for_policy(
        workspace, descriptor, document
    )

    content = json.dumps(document, indent=2) + "\n"
    digest = sha256_bytes(content.encode("utf-8"))

    review_binding = {
        "policy_path": rel,
        "policy_sha256": digest,
        "policy_id": document["policy_id"],
        "policy_version": version,
        "reviewer": reviewer,
        "reviewed_at": stamp,
    }

    def _build_entry() -> dict:
        return {
            "kind": POLICY_KIND,
            "schema_version": POLICY_LEDGER_SCHEMA_VERSION,
            "event": "accept",
            **review_binding,
            **_chain_fields(workspace, rel),
            "signer": signer,
            "signature_namespace": POLICY_SIGNATURE_NAMESPACE,
            "allowed_signers": allowed_signers,
            "allowed_signers_sha256": allowed_signers_hash,
            "logged_at": datetime.now(timezone.utc).isoformat(),
        }

    if print_payload:
        # Nothing is written: the caller prints exactly these bytes (without
        # a signature) for an external `ssh-keygen -Y sign`. Chainlink #287.
        # Chainlink #293: the preview names the sequence/predecessor the row
        # would carry, so the human signs the same chain position they will
        # submit.
        entries, _revocations, problems, _legacy, _last_events = read_policy_ledger_events(
            workspace
        )
        if problems:
            raise AcceptanceError("; ".join(problems))
        return None, _build_entry()

    # Chainlink #293: the head is chosen and the append performed under one
    # workspace lock, and the ledger is re-read inside it. Two concurrent
    # signers can no longer both append the same sequence.
    with _policy_ledger_lock(workspace):
        entries, _revocations, problems, _legacy, last_events = read_policy_ledger_events(
            workspace
        )
        if problems:
            raise AcceptanceError("; ".join(problems))
        latest = next((entry for entry in reversed(entries) if entry["policy_path"] == rel), None)
        revoked = last_events.get(rel, (0, ""))[1] == "revocation"
        # Chainlink #291: a re-sign after a signed revocation is the human's
        # way back to an active policy, so the "nothing to re-sign" refusal
        # does not apply when a revocation is the latest event.
        if (
            not revoked
            and latest is not None
            and _policy_review_binding(latest) == review_binding
        ):
            # Refuse only when the existing row is genuinely usable. A row
            # whose signature no longer verifies is exactly the case a
            # re-sign must be able to repair.
            try:
                verify_policy_signature(latest, descriptor)
            except AcceptanceError:
                pass
            else:
                raise AcceptanceError(
                    f"acceptance policy {rel} is already signed by {reviewer!r} at {stamp} "
                    "with this exact content; nothing to re-sign"
                )
        entry = _build_entry()
        entry["signature"] = sign_policy_payload(
            policy_signature_payload(entry),
            signing_key=signing_key,
            signature_path=signature_path,
        )
        entry["acceptance_hash"] = _policy_hash(entry)
        # The human's actual signature is verified before anything is written.
        # A row that cannot be checked never becomes a policy acceptance.
        verify_policy_signature(entry, descriptor)

        # Validation, the SSH signature and every ledger check passed; only
        # now touch the protected file. If the pin append fails after this
        # point, restore the original bytes so a policy edit never exists
        # without its signature row.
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
        spot_check_rate=spot_check_rate_for(document),
        separation=document.get("separation", SEPARATION_OS_USER),
        event_hash=entry["acceptance_hash"],
        chain_sequence=int(entry["sequence"]),
        stage_manifest=manifest,
        stage_manifest_path=manifest_rel,
        stage_manifest_sha256=manifest_sha,
    )
    return policy, entry


def revoke_policy(
    workspace: Path,
    descriptor: dict,
    *,
    reviewer: str,
    reason: str,
    policy_path: Path | None = None,
    revoked_at: str | None = None,
    signing_key: Path | None = None,
    signature_path: Path | None = None,
    allowed_signers_path: Path | None = None,
    signer: str | None = None,
    print_payload: bool = False,
) -> tuple[Policy | None, dict]:
    """Human-revoke one signed acceptance policy (chainlink #291).

    A revocation is the same class of act as signing: a named human, a real
    `ssh-keygen -Y` signature in the fixed `ligature-policy` namespace, and a
    signer list that hashes to the descriptor's anchor. An automation identity
    cannot perform it. The signed row is appended to the same policy ledger,
    so `load_policy()` sees the revocation as the latest event for that path
    and returns a policy with no rules -- everything human-required -- until a
    fresh human signature makes the policy active again.
    """
    if not isinstance(reviewer, str) or not reviewer.strip():
        raise AcceptanceError("revoke-acceptance-policy requires a non-empty --reviewer")
    reviewer = reviewer.strip()
    if not isinstance(reason, str) or not reason.strip():
        raise AcceptanceError(
            "revoke-acceptance-policy requires a non-empty --reason: withdrawing a human-signed "
            "policy without a stated cause is not an auditable act"
        )
    reason = reason.strip()
    declared_automation = _declared_exception_identities(descriptor)
    if reviewer in declared_automation:
        raise AcceptanceError(
            f"--reviewer {reviewer!r} is declared as an automation identity "
            "(write_set.authorized_verifiers/authorized_supervisors); revoking a policy is a "
            "human act and cannot be performed by an agent identity"
        )
    if not print_payload:
        require_ssh_keygen()
    signing_key = _resolve_input(signing_key)
    signature_path = _resolve_input(signature_path)
    allowed_signers_path = _resolve_input(allowed_signers_path)
    if print_payload and (signing_key is not None or signature_path is not None):
        supplied = "--signing-key" if signing_key is not None else "--signature"
        raise AcceptanceError(
            f"--print-signing-payload cannot be combined with {supplied}: it only prints the exact "
            "bytes to sign and writes nothing. Sign those bytes externally, then submit the "
            "result with --signature (and the same --revoked-at)"
        )
    if not print_payload and (signing_key is None) == (signature_path is None):
        raise AcceptanceError(
            "revoking an acceptance policy requires exactly one of --signing-key (sign now with "
            "ssh-keygen) or --signature (a pre-made ssh-keygen -Y signature), because the hash "
            "row alone is not authority"
        )
    if allowed_signers_path is None:
        raise AcceptanceError(
            "revoke-acceptance-policy requires --allowed-signers: the SSH public keys that may "
            "sign a policy must be pinned in the signed row, not inferred from the signer"
        )
    try:
        allowed_signers = allowed_signers_path.read_text()
    except OSError as exc:
        raise AcceptanceError(f"cannot read --allowed-signers {allowed_signers_path}: {exc}") from exc
    if not allowed_signers.strip():
        raise AcceptanceError(f"--allowed-signers {allowed_signers_path} is empty")
    anchor = policy_allowed_signers_anchor(descriptor)
    allowed_signers_hash = sha256_text(allowed_signers)
    if allowed_signers_hash != anchor:
        raise AcceptanceError(
            f"--allowed-signers {allowed_signers_path} hashes to {allowed_signers_hash}, but "
            f"project-descriptor.json write_set.{POLICY_SIGNERS_ANCHOR_FIELD} anchors {anchor}: "
            "the signer list must be the human-owned file the descriptor names, not a different "
            "key set supplied to the command"
        )
    signer = (signer or reviewer).strip()
    if not signer:
        raise AcceptanceError("revoke-acceptance-policy requires a non-empty --signer")
    if signer in declared_automation:
        raise AcceptanceError(
            f"--signer {signer!r} is declared as an automation identity "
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
            f"root {ledger_pattern!r}: recording the revocation would itself be a protected "
            "write, so this workspace cannot revoke an acceptance policy until ci/results/ is "
            "outside its protected roots"
        )

    # Chainlink #293: the revocation targets the latest *signed acceptance*
    # row, not the policy file's current bytes. That is what makes revoking a
    # policy whose file was edited (or is otherwise unreadable) possible: the
    # human withdraws the pin they signed. The chain head is re-read under the
    # lock before the event is built.
    stamp = (revoked_at or datetime.now(timezone.utc).date().isoformat()).strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", stamp):
        raise AcceptanceError(f"--revoked-at {stamp!r} must be a YYYY-MM-DD date")

    def _build_entry(head: dict, latest_acceptance: dict) -> dict:
        return {
            "kind": POLICY_REVOCATION_KIND,
            "schema_version": POLICY_REVOCATION_SCHEMA_VERSION,
            "event": "revoke",
            "policy_path": rel,
            "policy_sha256": latest_acceptance["policy_sha256"],
            "policy_id": latest_acceptance["policy_id"],
            "policy_version": latest_acceptance["policy_version"],
            "reviewer": reviewer,
            "revoked_at": stamp,
            "reason": reason,
            **_chain_fields(workspace, rel, head=head),
            "signer": signer,
            "signature_namespace": POLICY_SIGNATURE_NAMESPACE,
            "allowed_signers": allowed_signers,
            "allowed_signers_sha256": allowed_signers_hash,
            "logged_at": datetime.now(timezone.utc).isoformat(),
        }

    if print_payload:
        entries, _revocations, problems, _legacy, last_events = read_policy_ledger_events(
            workspace
        )
        if problems:
            raise AcceptanceError("; ".join(problems))
        latest_acceptance = next(
            (row for row in reversed(entries) if row["policy_path"] == rel), None
        )
        if latest_acceptance is None:
            raise AcceptanceError(
                f"acceptance policy {rel} has no chained signed acceptance row to revoke; "
                "re-sign it with `ligature sign-acceptance-policy` first (legacy rows are "
                "archived, not authority)"
            )
        if last_events.get(rel, (0, ""))[1] == "revocation":
            raise AcceptanceError(
                f"acceptance policy {rel} is already revoked; a fresh signed acceptance is "
                "required before another revocation"
            )
        head = _chain_head(workspace, rel)
        return None, _build_entry(head, latest_acceptance)

    with _policy_ledger_lock(workspace):
        entries, revocations, problems, _legacy, last_events = read_policy_ledger_events(
            workspace
        )
        if problems:
            raise AcceptanceError("; ".join(problems))
        latest_acceptance = next(
            (row for row in reversed(entries) if row["policy_path"] == rel), None
        )
        if latest_acceptance is None:
            raise AcceptanceError(
                f"acceptance policy {rel} has no chained signed acceptance row to revoke; "
                "re-sign it with `ligature sign-acceptance-policy` first (legacy rows are "
                "archived, not authority)"
            )
        line, kind = last_events.get(rel, (0, ""))
        if kind == "revocation":
            revocation = next(
                (
                    row
                    for row in revocations
                    if row["policy_path"] == rel and row.get("_ledger_line") == line
                ),
                None,
            )
            revoked_at_value = revocation["revoked_at"] if revocation else "an unknown date"
            reason_value = revocation["reason"] if revocation else "an earlier signed revocation"
            # Chainlink #293 nit: the reason is not the actor. Name the
            # revocation explicitly instead of printing "revoked by <reason>".
            raise AcceptanceError(
                f"acceptance policy {rel} is already revoked at {revoked_at_value} "
                f"(reason: {reason_value!r}); a fresh signed acceptance is required before "
                "another revocation"
            )
        # Chainlink #293: a valid acceptance row proves the chain (and the
        # signer) before a withdrawal is appended.
        verify_policy_signature(latest_acceptance, descriptor)
        head = next(
            (row for row in (*entries, *revocations) if row.get("_ledger_line") == line), None
        )
        entry = _build_entry(head, latest_acceptance)
        entry["signature"] = sign_policy_payload(
            policy_revocation_signature_payload(entry),
            signing_key=signing_key,
            signature_path=signature_path,
        )
        entry["revocation_hash"] = _policy_revocation_hash(entry)
        verify_policy_revocation(entry, descriptor)
        _append_policy_revocation(workspace, entry)

    digest = latest_acceptance["policy_sha256"]
    revoked_policy = Policy(
        path=path,
        rel_path=rel,
        sha256=digest,
        policy_id=latest_acceptance["policy_id"],
        version=latest_acceptance["policy_version"],
        rules={},
        raw=None,
        signed=True,
        default_risk_tier="high",
        artifact_risk_tiers=(),
        spot_check_rate=0.0,
        event_hash=latest_acceptance["_event_hash"],
        chain_sequence=int(latest_acceptance["sequence"]),
        revoked=True,
        revoked_at=stamp,
        revocation_reason=reason,
    )
    return revoked_policy, entry


#: Chainlink #287: a process-local cache of verified policies. The signature
#: verification runs ssh-keygen, and `passing_verification_ids()` can consult
#: the same policy for many verification records (and `approve-stage` loads it
#: again). The key includes the policy bytes hash and the descriptor's anchor,
#: so a re-signed policy or a changed anchor misses the cache; a successful
#: load is immutable, so returning it changes nothing. Failures are never
#: cached.
_POLICY_CACHE: dict[tuple, Policy] = {}


def clear_policy_cache() -> None:
    """Drop every cached verified policy (tests and long-lived processes)."""
    _POLICY_CACHE.clear()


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

    # Chainlink #293: the ledger decides whether this path is active or
    # revoked before the file bytes are parsed. A revoked path is reported
    # from its signed chain even when the policy file was edited (the human
    # withdrew the *signed* pin, not whatever is on disk now).
    entries, revocations, problems, legacy, last_events = read_policy_ledger_events(workspace)
    if problems:
        raise AcceptanceError("; ".join(problems))
    latest = next((entry for entry in reversed(entries) if entry["policy_path"] == rel), None)
    if latest is None:
        migration = (
            f" The ledger has {len(legacy)} legacy or pre-chain row(s) that the loader archives "
            "as audit evidence and never treats as authority; re-sign to start a chained "
            "history."
            if legacy
            else ""
        )
        raise AcceptanceError(
            f"acceptance policy {path} exists but has no signed acceptance row with a valid "
            f"hash chain in {policy_ledger_path(workspace)}: a legacy or unsigned policy is not "
            f"authority.{migration} Run "
            "`ligature sign-acceptance-policy --reviewer <human> --signing-key <key> "
            "--allowed-signers <file>`"
        )
    anchor = policy_allowed_signers_anchor(descriptor)
    last_line, last_kind = last_events.get(rel, (0, ""))
    if last_kind == "revocation":
        revocation = next(
            (
                row
                for row in reversed(revocations)
                if row["policy_path"] == rel and row.get("_ledger_line") == last_line
            ),
            None,
        )
        if revocation is None:  # pragma: no cover -- parser invariant
            raise AcceptanceError(
                f"acceptance policy {rel} has a revocation event at line {last_line} that cannot "
                "be read; refusing to guess the policy's state"
            )
        verify_policy_revocation(revocation, descriptor)
        cache_key = (
            str(path.resolve()),
            latest["policy_sha256"],
            anchor,
            latest["_event_hash"],
            str(last_line),
            last_kind,
        )
        cached = _POLICY_CACHE.get(cache_key)
        if cached is not None:
            return cached
        revoked_policy = Policy(
            path=path,
            rel_path=rel,
            sha256=latest["policy_sha256"],
            policy_id=latest["policy_id"],
            version=latest["policy_version"],
            rules={},
            raw=None,
            signed=True,
            default_risk_tier="high",
            artifact_risk_tiers=(),
            spot_check_rate=0.0,
            separation=SEPARATION_OS_USER,
            event_hash=latest["_event_hash"],
            chain_sequence=int(latest["sequence"]),
            revoked=True,
            revoked_at=revocation["revoked_at"],
            revocation_reason=revocation["reason"],
        )
        _POLICY_CACHE[cache_key] = revoked_policy
        return revoked_policy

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
    # Chainlink #306: check the signed byte hash before semantic validation so
    # any unsigned edit (including a separation-mode flip combined with a zero
    # spot-check rate) is refused as a policy change since signing, not as a
    # mere rule error.
    digest = sha256_file(path)
    if latest["policy_sha256"] != digest:
        raise AcceptanceError(
            f"acceptance policy {path} has changed since it was signed "
            f"(signed {latest['policy_sha256']}, current {digest}): the hash pin no longer matches, "
            "so a policy edit without a fresh human signature is refused. Re-run "
            "`ligature sign-acceptance-policy --reviewer <human> --signing-key <key> "
            "--allowed-signers <file>` after reviewing the change"
        )
    validate_policy_rules(document)

    schema = _load_schema("acceptance-policy-schema.json")
    errors = list(make_validator(schema).iter_errors(document))
    if errors:
        missing_review = any(error.validator == "required" for error in errors)
        hint = (
            " -- the policy has no review block, so it was never signed by a human; run "
            "`ligature sign-acceptance-policy --reviewer <human> --signing-key <key> "
            "--allowed-signers <file>`"
            if missing_review
            else ""
        )
        raise AcceptanceError(
            f"acceptance policy {path} is invalid:\n"
            + "\n".join(f"  - {error.message}" for error in errors)
            + hint
        )

    manifest, manifest_rel, manifest_sha = read_stage_manifest_for_policy(
        workspace, descriptor, document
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
    # Chainlink #285: the row's own hash is not authority; the human's SSH
    # signature over the canonical row is. Chainlink #287 anchors the pinned
    # signer list in the descriptor, so a row cannot carry its own authority.
    # The verified policy is cached per process keyed by the exact policy
    # bytes, the anchored signer hash and the ledger row that attested it: a
    # re-signed policy, a changed anchor or a changed ledger all miss.
    cache_key = (
        str(path.resolve()),
        digest,
        anchor,
        latest["_event_hash"],
        str(last_line),
        last_kind,
    )
    cached = _POLICY_CACHE.get(cache_key)
    if cached is not None:
        return cached
    verify_policy_signature(latest, descriptor)

    policy = Policy(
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
        spot_check_rate=spot_check_rate_for(document),
        separation=document.get("separation", SEPARATION_OS_USER),
        event_hash=latest["_event_hash"],
        chain_sequence=int(latest["sequence"]),
        stage_manifest=manifest,
        stage_manifest_path=manifest_rel,
        stage_manifest_sha256=manifest_sha,
    )
    _POLICY_CACHE[cache_key] = policy
    return policy


def policy_decision(
    policy: Policy,
    artifact_kind: str,
    risk_tier: str,
    *,
    lane: Lane,
) -> str:
    """Who may approve this artifact: `human-required`,
    `verifier-agent-allowed` or `auto-on-mechanical-pass`.

    The decision is always asked in one policy lane (chainlink #295):

    * `Lane.ARTIFACT_APPROVAL` covers draft/stage approval. Only the five
      stage-artifact kinds are eligible; `callsite-risk-decision` is
      human-required here so call-site authority cannot approve a draft.
    * `Lane.CALLSITE_DECISION` covers low-tier verifier-agent call-site
      decisions only. It is never `auto-on-mechanical-pass`, and a
      stage-artifact kind is human-required here so an artifact rule cannot
      mint call-site authority.

    A pair with no rule is human-required. The reserved categories, the
    high/critical ceiling, the lane-only eligibility rules and the
    low-tier-only auto rule are re-applied here as well as in the loader, so
    a policy object constructed by a caller cannot bypass them. An unknown
    or missing lane raises rather than defaulting to an eligible one.
    """
    if not isinstance(lane, Lane):
        raise AcceptanceError(
            f"unknown policy lane {lane!r}; pass Lane.ARTIFACT_APPROVAL or "
            "Lane.CALLSITE_DECISION"
        )
    if artifact_kind not in ARTIFACT_KINDS:
        raise AcceptanceError(f"unknown artifact kind {artifact_kind!r}")
    if risk_tier not in RISK_TIERS:
        raise AcceptanceError(f"unknown risk tier {risk_tier!r}")
    if policy.revoked:
        return AUTHORITY_HUMAN
    if artifact_kind in ALWAYS_HUMAN_KINDS or risk_tier in ALWAYS_HUMAN_TIERS:
        return AUTHORITY_HUMAN
    separation = getattr(policy, "separation", SEPARATION_OS_USER)
    if separation == SEPARATION_REGISTERED_AGENT:
        # Chainlink #306: the single-account registration mode is allowed only
        # at LOW tier for artifact approval (never medium+), and only with a
        # positive human spot-check rate. Call-site decisions already have
        # their existing low-tier-only rule; auto is low-only as before.
        if lane is Lane.ARTIFACT_APPROVAL and risk_tier != "low":
            return AUTHORITY_HUMAN
        if getattr(policy, "spot_check_rate", 0.0) <= 0:
            return AUTHORITY_HUMAN
    authority = policy.rule(artifact_kind, risk_tier)
    if lane is Lane.CALLSITE_DECISION:
        # Chainlink #292/#295: only a low-tier call-site decision, and only
        # the verifier authority. Call-site decisions are never auto, even
        # from a hand-constructed Policy that names auto.
        if artifact_kind not in LOW_TIER_AGENT_KINDS:
            return AUTHORITY_HUMAN
        if risk_tier != "low":
            return AUTHORITY_HUMAN
        return AUTHORITY_VERIFIER if authority == AUTHORITY_VERIFIER else AUTHORITY_HUMAN
    # Lane.ARTIFACT_APPROVAL: only the five stage-artifact kinds, so a
    # call-site decision (or any other kind) cannot be approved as a draft.
    if artifact_kind not in AGENT_ELIGIBLE_KINDS:
        return AUTHORITY_HUMAN
    if authority == AUTHORITY_AUTO:
        # Chainlink #292: auto is a real authority now, but only at low risk
        # for the five eligible kinds. Anything else is human-required; the
        # loader refuses the policy outright, and a hand-constructed Policy
        # gets the fail-closed answer instead of an approval.
        return AUTHORITY_AUTO if risk_tier == "low" else AUTHORITY_HUMAN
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


_OS_EVIDENCE_FIELDS = ("uid", "username")

#: Chainlink #288: marks a record written with the #287 derived id. The
#: legacy raw-uid id is accepted only when this marker is absent (a record
#: that predates #287), so a new record cannot choose the old id shape.
VERIFICATION_ID_SCHEME_FIELD = "verification_id_scheme"
VERIFICATION_ID_SCHEME = "derived-v2"


def verification_attestation_hash(record: dict) -> str:
    """The deterministic evidence body, ignoring the read-compatibility tag.

    Chainlink #289: a record written before #288 has no
    `verification_id_scheme` marker, so its full `record_sha256` differs from
    the same evidence re-run after #288 even though nothing was re-attested.
    Comparing this hash treats the marker-less body as the same attestation,
    so a re-run does not fork a uid-suffixed duplicate (and a later run does
    not deadlock on the duplicate's stale-record refusal).
    """
    return sha256_text(
        canonical_json(
            _record_without(
                record,
                "record_sha256",
                "logged_at",
                VERIFICATION_ID_SCHEME_FIELD,
            )
        )
    )


def has_os_evidence(record: dict) -> bool:
    """Whether both sides of a verification record carry uid/username.

    Chainlink #287: #283/#284 records predate the OS-separation evidence.
    They stay readable (so one legacy file cannot fail the whole batch) but
    are never authority; callers use this to report them as needing a
    re-verify instead of bricking the directory.
    """
    author = record.get("author") if isinstance(record, dict) else None
    verifier = record.get("verifier") if isinstance(record, dict) else None
    return (
        isinstance(author, dict)
        and isinstance(verifier, dict)
        and all(name in author for name in _OS_EVIDENCE_FIELDS)
        and all(name in verifier for name in _OS_EVIDENCE_FIELDS)
    )


def mechanical_pass_problem(record: dict) -> str | None:
    """Why a verification record is not a clean mechanical pass (chainlink #292).

    `auto-on-mechanical-pass` is stronger than a verifier-agent approval: the
    deterministic checks must ALL have status `pass` (a `not-applicable` check
    did not run, so it is not a pass), and a deferred check may never be
    recorded as passed. Deferred checks are named in `deferred_checks`; the
    overlap test catches a record that moved one of them into `checks` to
    claim a verdict the pipeline did not make.

    Returns None when every implemented check passed, otherwise the one line
    a pending-human reason can quote.
    """
    if not isinstance(record, dict):
        return "verification record is not an object"
    if record.get("result") != "pass":
        return f"verification result is {record.get('result')!r}, not 'pass'"
    checks = record.get("checks")
    if not isinstance(checks, list) or not checks:
        return "verification record carries no checks"
    not_passed = [
        f"{check.get('name')}={check.get('status')}"
        for check in checks
        if not isinstance(check, dict) or check.get("status") != "pass"
    ]
    if not_passed:
        return "not every deterministic check passed: " + ", ".join(not_passed)
    deferred = record.get("deferred_checks") or []
    passed_names = {
        check.get("name")
        for check in checks
        if isinstance(check, dict) and check.get("status") == "pass"
    }
    deferred_passed = sorted(name for name in deferred if name in passed_names)
    if deferred_passed:
        return (
            "deferred check(s) were recorded as passed: "
            + ", ".join(deferred_passed)
            + "; a deferred check is named, never passed"
        )
    return None


def _verification_id_inputs(record: dict) -> dict:
    """The inputs that define a verification id.

    Chainlink #287: the OS uid/username are evidence, not identity. Keeping
    the raw numbers in the id made the same inputs produce different ids on
    two machines with different accounts, defeating the archive-portable
    property. For a record with OS evidence the id uses a derived
    `same-user`/`separated` marker instead, so a separated run is stable
    across machines while a same-user and a separated run still get
    different ids. A pre-#285 record (no uid fields) keeps its old id so it
    remains readable and can be reported as legacy.
    """
    body = json.loads(json.dumps(_record_without(record, "verification_id", "record_sha256", "logged_at")))
    # The scheme marker is a read-compatibility tag, not identity evidence:
    # it must not change the id a #287 record already has.
    body.pop(VERIFICATION_ID_SCHEME_FIELD, None)
    author = body.get("author") if isinstance(body.get("author"), dict) else {}
    verifier = body.get("verifier") if isinstance(body.get("verifier"), dict) else {}
    author_has = any(name in author for name in _OS_EVIDENCE_FIELDS)
    verifier_has = any(name in verifier for name in _OS_EVIDENCE_FIELDS)
    if not author_has and not verifier_has:
        return body
    for side in (author, verifier):
        for name in _OS_EVIDENCE_FIELDS:
            side.pop(name, None)
    same = same_os_user(record.get("author"), record.get("verifier"))
    body["os_separation"] = "separated" if not same else "same-user"
    return body


def verification_id_for(record: dict) -> str:
    digest = hashlib.sha256(canonical_json(_verification_id_inputs(record)).encode("utf-8")).hexdigest()
    return "VR-" + digest[:16]


def legacy_verification_id_for(record: dict) -> str:
    """The pre-#287 id: canonical body including the raw uid/username fields.

    Accepted on read so a record written by #285 keeps its id; new records
    use the machine-portable `verification_id_for`. Chainlink #288 only
    accepts this shape for a record that predates #287 (no scheme marker).
    """
    body = _record_without(record, "verification_id", "record_sha256", "logged_at")
    body.pop(VERIFICATION_ID_SCHEME_FIELD, None)
    digest = hashlib.sha256(canonical_json(body).encode("utf-8")).hexdigest()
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
    author_uid: int,
    author_username: str,
    verifier_identity: str,
    verifier_run_id: str,
    verifier_model: str | None,
    verifier_uid: int,
    verifier_username: str,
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
        VERIFICATION_ID_SCHEME_FIELD: VERIFICATION_ID_SCHEME,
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
            "uid": int(author_uid),
            "username": author_username,
        },
        "verifier": {
            "identity": verifier_identity,
            "run_id": verifier_run_id,
            "model": verifier_model,
            "uid": int(verifier_uid),
            "username": verifier_username,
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
                "event_sha256": policy.event_hash,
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


def reseal_verification_record(record: dict) -> dict:
    """Recompute `verification_id` and `record_sha256` after a field changed.

    Chainlink #299: verify-stage downgrades a record's `result` when a
    signed manifest's required check is not satisfied, so every consumer that
    trusts `result == "pass"` alone refuses it.
    """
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
    legacy_id = legacy_verification_id_for(record)
    scheme = record.get(VERIFICATION_ID_SCHEME_FIELD)
    if scheme is not None and scheme != VERIFICATION_ID_SCHEME:
        return None, (
            f"{VERIFICATION_ID_SCHEME_FIELD} {scheme!r} is not {VERIFICATION_ID_SCHEME!r}: "
            "a record written after chainlink #288 must use the derived id scheme"
        )
    # Chainlink #288: the raw-uid legacy id is accepted only for a record that
    # predates #287 (no scheme marker). A new record that carries the marker
    # must use the derived id, so an edited record cannot opt back into the
    # old shape.
    accepted_ids = (expected_id,) if scheme is not None else (expected_id, legacy_id)
    if record.get("verification_id") not in accepted_ids:
        expected_message = (
            f"verification_id {record.get('verification_id')!r} does not match its inputs "
            f"(recomputed {expected_id!r}"
        )
        if scheme is None and legacy_id != expected_id:
            expected_message += f" or legacy {legacy_id!r} (pre-#287 records only)"
        elif (
            legacy_id != expected_id
            and record.get("verification_id") == legacy_id
        ):
            expected_message += (
                f"; the legacy {legacy_id!r} shape is accepted only for pre-#287 records "
                f"that predate #287 (no {VERIFICATION_ID_SCHEME_FIELD})"
            )
        expected_message += ")"
        return None, expected_message
    schema = _load_schema("verification-record-schema.json")
    errors = list(make_validator(schema).iter_errors(record))
    if errors:
        return None, "verification record is schema-invalid: " + "; ".join(
            error.message for error in errors
        )
    return record, None


def verification_path(workspace: Path, record: dict, *, uid_suffix: bool = False) -> Path:
    name = record["verification_id"]
    if uid_suffix:
        uid = _uid_value((record.get("verifier") or {}).get("uid"))
        if uid is not None:
            name = f"{name}-u{uid}"
    return workspace / VERIFICATION_DIR_REL / f"{name}.json"


def stored_verification_path(workspace: Path, record: dict) -> Path:
    """The existing file that holds this exact record (id and self-hash).

    Chainlink #289: #288 may have written the chosen record to a uid-suffixed
    file after a same-id collision. Reconstructing the path from the id alone
    cites the stale same-user file (and fails if it was removed), so the
    approval row must name the file the reader actually selected. The self-hash
    distinguishes records that share the derived id but carry different uid
    evidence.
    """
    directory = workspace / VERIFICATION_DIR_REL
    wanted_id = record.get("verification_id")
    wanted_hash = record.get("record_sha256")
    if not wanted_id or not wanted_hash:
        raise AcceptanceError(
            "a verification record without a verification_id and record_sha256 has no stored file"
        )
    for path in sorted(directory.glob("*.json")):
        try:
            candidate = read_verification_record(path)
        except AcceptanceError:
            continue
        if (
            candidate.get("verification_id") == wanted_id
            and candidate.get("record_sha256") == wanted_hash
        ):
            return path
    raise AcceptanceError(
        f"verification record {wanted_id!r} ({wanted_hash}) is not stored under "
        f"{VERIFICATION_DIR_REL}; the audit row may only cite the record file that was read"
    )


def write_verification_record(workspace: Path, record: dict) -> Path:
    validated, reason = validate_verification_record(record)
    if validated is None:
        raise AcceptanceError(f"refusing to write an invalid verification record: {reason}")
    path = verification_path(workspace, record)
    if path.exists():
        # The deterministic body (everything except `logged_at`) defines the
        # id. An existing record with the same full body is the same
        # attestation; do not overwrite it, and do not reject a re-run just
        # because its write timestamp differs (chainlink #284).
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
        if verification_attestation_hash(existing) == verification_attestation_hash(record):
            return path
        # Chainlink #288: #287 removed uid/username from the id, so a verifier
        # re-running the same inputs as a different (separated) OS user has
        # the same id but different evidence and a different self-hash. The
        # old code returned the existing file, silently dropping the new
        # attestation and leaving approve-stage to keep refusing. Write the
        # new record under a uid-derived filename component instead; a second
        # collision is refused with an explicit remove-stale-record message.
        alternative = verification_path(workspace, record, uid_suffix=True)
        if alternative == path:
            raise AcceptanceError(
                f"verification record {path} already exists with different evidence and no "
                "verifier uid to distinguish it; remove the stale record and re-run "
                "`ligature verify-stage`"
            )
        if alternative.exists():
            try:
                existing_alt = read_verification_record(alternative)
            except AcceptanceError as exc:
                raise AcceptanceError(
                    f"verification record {alternative} exists but is unusable: {exc}; refusing "
                    "to overwrite an attested record"
                ) from exc
            if verification_attestation_hash(existing_alt) == verification_attestation_hash(record):
                return alternative
            raise AcceptanceError(
                f"verification records {path} and {alternative} already exist with different "
                "evidence for this id; remove the stale record and re-run `ligature verify-stage`"
            )
        path = alternative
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
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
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
    callsite_batch: dict | None = None,
) -> dict:
    """Run the implemented acceptance checks and return the record.

    The author/verifier split is enforced here, before any check runs: a
    record naming the same identity or run id as the author is refused, so
    an authoring agent has no path to a passing verification of its own work.

    Chainlink #296: when ``callsite_batch`` is given the artifact is a
    proposed Stage 8A decision batch, not a stage draft. The ordinary
    stage-artifact checks (write-set/protected-root/canonical-body/gates) do
    not apply; the record carries the batch manifest under
    ``inputs.callsite_decisions`` and a signed-policy gate, and the
    author/verifier split checks above still run.
    """
    if not author_identity or not author_run_id:
        raise AcceptanceError("--author and --author-run are required: a verification needs the author identity/run it is checking")
    if not verifier_identity or not verifier_run_id:
        raise AcceptanceError("--verifier and --verifier-run are required")
    # Chainlink #285: record the OS principals as well as the declared
    # identities. The author is the staged draft's owner; the verifier is
    # this process's effective uid. Approval refuses the record when they
    # are the same uid, so a single-user deployment cannot fake separation
    # with identity strings alone. Chainlink #288: one open with
    # O_NOFOLLOW, then fstat and read the same fd, so the owner evidence and
    # the bytes the checks see always describe one file (no lstat/read race
    # and no followable link). O_NONBLOCK keeps a FIFO from hanging the open
    # before the regular-file check; it has no effect on a regular file.
    try:
        fd = os.open(
            draft,
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
        )
    except FileNotFoundError as exc:
        raise AcceptanceError(f"staged draft {draft} does not exist") from exc
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise AcceptanceError(
                f"staged draft {draft} is a symbolic link; the author uid must be the draft's "
                "own owner, not the owner of a link target. Refusing a symlinked draft"
            ) from exc
        raise AcceptanceError(f"cannot read the owner of {draft}: {exc}") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise AcceptanceError(
                f"staged draft {draft} is not a regular file; the author uid evidence is only "
                "defined for a regular staged draft"
            )
        author_os = file_owner_identity(info)
        stream = os.fdopen(fd, "rb")
        fd = -1
        with stream:
            draft_bytes = stream.read()
    finally:
        if fd >= 0:
            os.close(fd)
    try:
        draft_data = json.loads(draft_bytes)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise AcceptanceError(f"staged draft {draft} cannot be read as JSON: {exc}") from exc
    verifier_os = current_os_identity()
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
    # Chainlink #306: under registered-agent separation the author and verifier
    # must have declared their roles before verification; unregistered,
    # role-mismatched, human-reviewer or later-registered actors are refused
    # with a structured code and a register-agent remedy.
    registered_failure = registered_agent_verify_error(
        author_identity,
        author_run_id,
        verifier_identity,
        verifier_run_id,
        workspace=workspace,
        policy=policy,
        descriptor=descriptor,
    )
    if registered_failure is not None:
        raise AcceptanceError(str(registered_failure))
    if not isinstance(draft_data, dict):
        raise AcceptanceError(f"staged draft {draft} must contain a JSON object")
    target_rel = _rel(target, workspace)
    draft_rel = _rel(draft, workspace)

    if callsite_batch is not None:
        # Chainlink #296: the proposed decisions file is the thing being
        # verified. Its batch manifest is already the resolved, sorted
        # decision set plus the pre-write C_static report hashes; validate the
        # batch and the signed policy lane here so a passing record can only
        # mean "this exact batch, under this policy".
        import callsite_decisions

        if stage != callsite_decisions.CALLSITE_DECISION_STAGE:
            raise AcceptanceError(
                f"a call-site decision batch must be verified at stage "
                f"{callsite_decisions.CALLSITE_DECISION_STAGE!r}, not {stage!r}"
            )
        if risk_tier != callsite_decisions.VERIFIER_AGENT_MAX_TIER:
            raise AcceptanceError(
                "a call-site decision batch is low-tier only; "
                f"risk tier {risk_tier!r} would widen the verifier lane"
            )

        checks: list[dict] = []
        validation_inputs = {"artifact": sha256_bytes(draft_bytes)}
        try:
            findings = validator(target, draft_data)
            errors = _error_findings(findings)
            checks.append(
                {
                    "name": "callsite-decisions",
                    "status": "fail" if errors else "pass",
                    "detail": None if not errors else _portable("\n".join(_finding_lines(errors)), workspace),
                    "inputs": validation_inputs,
                }
            )
        except Exception as exc:  # noqa: BLE001 -- a validator refusal is a failed check, not a crash
            checks.append(
                {
                    "name": "callsite-decisions",
                    "status": "fail",
                    "detail": _portable(f"decision batch refused: {exc}", workspace),
                    "inputs": validation_inputs,
                }
            )

        lane_authority = AUTHORITY_HUMAN
        if policy is not None and policy.signed and not policy.revoked:
            lane_authority = policy_decision(
                policy,
                callsite_decisions.CALLSITE_POLICY_KIND,
                callsite_decisions.VERIFIER_AGENT_MAX_TIER,
                lane=Lane.CALLSITE_DECISION,
            )
        lane_ok = lane_authority == AUTHORITY_VERIFIER
        checks.append(
            {
                "name": "callsite-policy",
                "status": "pass" if lane_ok else "fail",
                "detail": (
                    f"{callsite_decisions.CALLSITE_POLICY_KIND!r} at "
                    f"{callsite_decisions.VERIFIER_AGENT_MAX_TIER!r} is {lane_authority}"
                    + (" under the signed policy" if lane_ok else "; a verifier-agent needs a "
                       "current signed policy rule that allows this call-site decision")
                ),
                "inputs": {"policy_sha256": policy.sha256} if policy is not None and policy.sha256 else {},
            }
        )

        canonical_hash: str | None = None
        if target.exists():
            try:
                canonical_hash = sha256_bytes(target.read_bytes())
            except OSError:
                canonical_hash = None
        inputs = {
            "artifact_sha256": sha256_bytes(draft_bytes),
            "source_commit": source_commit_value,
            "reports": dict(callsite_batch.get("reports") or {}),
            "gate_reports": {},
            "ligature_content_hash": ligature_content_hash,
            callsite_decisions.CALLSITE_BATCH_MANIFEST_FIELD: callsite_batch,
        }
        return build_verification_record(
            stage=stage,
            artifact_rel=target_rel,
            artifact_sha256=inputs["artifact_sha256"],
            artifact_kind=callsite_decisions.CALLSITE_POLICY_KIND,
            risk_tier=callsite_decisions.VERIFIER_AGENT_MAX_TIER,
            body_sha256=_body_sha256(draft_data),
            canonical_sha256=canonical_hash,
            author_identity=author_identity,
            author_run_id=author_run_id,
            author_model=author_model,
            author_uid=author_os["uid"],
            author_username=author_os["username"],
            verifier_identity=verifier_identity,
            verifier_run_id=verifier_run_id,
            verifier_model=verifier_model,
            verifier_uid=verifier_os["uid"],
            verifier_username=verifier_os["username"],
            source_commit_value=source_commit_value,
            ligature_version=ligature_version,
            ligature_content_hash=ligature_content_hash,
            checks=checks,
            inputs=inputs,
            policy=policy,
        )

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
        author_uid=author_os["uid"],
        author_username=author_os["username"],
        verifier_identity=verifier_identity,
        verifier_run_id=verifier_run_id,
        verifier_model=verifier_model,
        verifier_uid=verifier_os["uid"],
        verifier_username=verifier_os["username"],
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
    binding = {name: record.get(name) for name in _APPROVAL_BINDING_FIELDS}
    # Chainlink #306: preserve the exact pre-#306 approval id/hash for
    # os-user rows (no key), while binding the registration ids when present.
    if "agent_registrations" in record:
        binding["agent_registrations"] = record.get("agent_registrations")
    return binding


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
    author_uid: int,
    author_username: str,
    verifier_identity: str,
    verifier_run_id: str,
    verifier_uid: int,
    verifier_username: str,
    verification_id: str,
    verification_path_rel: str,
    verification_sha256: str,
    policy: Policy,
    authority: str,
    grant_id: str,
    reviewer: str,
    reviewed_at: str,
    agent_registrations: dict | None = None,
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
        "author": {
            "identity": author_identity,
            "run_id": author_run_id,
            "uid": int(author_uid),
            "username": author_username,
        },
        "verifier": {
            "identity": verifier_identity,
            "run_id": verifier_run_id,
            "uid": int(verifier_uid),
            "username": verifier_username,
        },
        "verification_record": {
            "id": verification_id,
            "path": verification_path_rel,
            "sha256": verification_sha256,
        },
        "policy": {
            "path": policy.rel_path,
            "sha256": policy.sha256,
            "event_sha256": policy.event_hash,
            "policy_id": policy.policy_id,
            "version": policy.version,
            "authority": authority,
        },
        "grant_id": grant_id,
        "review": {"reviewer": reviewer, "reviewed_at": reviewed_at},
        "result": "approved",
        "logged_at": datetime.now(timezone.utc).isoformat(),
    }
    if agent_registrations is not None:
        record["agent_registrations"] = agent_registrations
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
# Spot checks (chainlink #291, signed by #293)
# ---------------------------------------------------------------------------
_SPOT_CHECK_SIGNED_FIELDS = (
    "kind",
    "schema_version",
    "verification_id",
    "verification_sha256",
    "artifact",
    "policy",
    "sampling",
    "decision",
    "review",
    "signer",
    "signature_namespace",
    "allowed_signers_sha256",
)

_SPOT_CHECK_ROW_FIELDS = (
    *_SPOT_CHECK_SIGNED_FIELDS,
    "allowed_signers",
    "signature",
)


def _spot_check_binding(record: dict) -> dict:
    return {
        "verification_id": record.get("verification_id"),
        "verification_sha256": record.get("verification_sha256"),
        "artifact": record.get("artifact"),
        "policy": record.get("policy"),
        "sampling": record.get("sampling"),
        "decision": record.get("decision"),
        "review": record.get("review"),
    }


def spot_check_signature_payload(entry: dict) -> bytes:
    """The exact bytes a human signs for one spot-check decision.

    Chainlink #293: the decision binds the schema, the decision, the reviewer
    and date, the acceptance event hash, the verification id and complete
    verification digest, the artifact path/hash and the sampling commitment
    id. A fabricated confirm, a decision transplanted onto another artifact,
    or a confirmation replayed across a policy re-acceptance therefore fails
    the signature even before the terminal-reject reducer runs.
    """
    return (canonical_json({name: entry.get(name) for name in _SPOT_CHECK_SIGNED_FIELDS}) + "\n").encode(
        "utf-8"
    )


def spot_check_hash(record: dict) -> str:
    return sha256_text(canonical_json({name: record.get(name) for name in _SPOT_CHECK_ROW_FIELDS}))


def spot_check_id_for(record: dict) -> str:
    digest = hashlib.sha256(
        canonical_json({"kind": SPOT_CHECK_KIND, **_spot_check_binding(record)}).encode("utf-8")
    ).hexdigest()
    return "SC-" + digest[:16]


def spot_check_ledger_path(workspace: Path) -> Path:
    return workspace / SPOT_CHECK_LEDGER_REL


def verify_spot_check_signature(entry: dict, descriptor: dict | None) -> None:
    """Verify one signed spot-check row in `ligature-spot-check`."""
    _verify_policy_row_signature(
        entry,
        descriptor,
        spot_check_signature_payload,
        namespace=SPOT_CHECK_SIGNATURE_NAMESPACE,
        label="spot-check",
    )


def _prepare_human_signature(
    descriptor: dict,
    *,
    reviewer: str,
    signer: str | None,
    allowed_signers_path: Path | None,
    signing_key: Path | None,
    signature_path: Path | None,
    print_payload: bool,
    command: str,
) -> tuple[str, str, str]:
    """Shared checks for a human-signed spot-check or sampling event.

    Refuses a declared automation identity, resolves the caller-supplied
    file arguments, requires the anchored human-owned signer list, and
    demands exactly one signing route unless the caller only wants the
    payload printed. Returns `(allowed_signers, allowed_signers_sha256,
    signer)`.
    """
    if not isinstance(reviewer, str) or not reviewer.strip():
        raise AcceptanceError(f"{command} requires a non-empty --reviewer")
    reviewer = reviewer.strip()
    declared_automation = _declared_exception_identities(descriptor)
    if reviewer in declared_automation:
        raise AcceptanceError(
            f"--reviewer {reviewer!r} is declared as an automation identity "
            "(write_set.authorized_verifiers/authorized_supervisors); this is a human act and "
            "cannot be performed by an agent identity"
        )
    if not print_payload:
        require_ssh_keygen()
    signing_key = _resolve_input(signing_key)
    signature_path = _resolve_input(signature_path)
    allowed_signers_path = _resolve_input(allowed_signers_path)
    if print_payload and (signing_key is not None or signature_path is not None):
        supplied = "--signing-key" if signing_key is not None else "--signature"
        raise AcceptanceError(
            f"--print-signing-payload cannot be combined with {supplied}: it only prints the exact "
            "bytes to sign and writes nothing"
        )
    if not print_payload and (signing_key is None) == (signature_path is None):
        raise AcceptanceError(
            f"{command} requires exactly one of --signing-key (sign now with ssh-keygen) or "
            "--signature (a pre-made ssh-keygen -Y signature)"
        )
    if allowed_signers_path is None:
        raise AcceptanceError(
            f"{command} requires --allowed-signers: the SSH public keys that may sign must be "
            "pinned in the signed row, not inferred from the signer"
        )
    try:
        allowed_signers = allowed_signers_path.read_text()
    except OSError as exc:
        raise AcceptanceError(f"cannot read --allowed-signers {allowed_signers_path}: {exc}") from exc
    if not allowed_signers.strip():
        raise AcceptanceError(f"--allowed-signers {allowed_signers_path} is empty")
    anchor = policy_allowed_signers_anchor(descriptor)
    allowed_signers_hash = sha256_text(allowed_signers)
    if allowed_signers_hash != anchor:
        raise AcceptanceError(
            f"--allowed-signers {allowed_signers_path} hashes to {allowed_signers_hash}, but "
            f"project-descriptor.json write_set.{POLICY_SIGNERS_ANCHOR_FIELD} anchors {anchor}: "
            "the signer list must be the human-owned file the descriptor names"
        )
    signer_value = (signer or reviewer).strip()
    if not signer_value:
        raise AcceptanceError(f"{command} requires a non-empty --signer")
    if signer_value in declared_automation:
        raise AcceptanceError(
            f"--signer {signer_value!r} is declared as an automation identity "
            "(write_set.authorized_verifiers/authorized_supervisors); this is a human act and "
            "cannot be performed by an agent identity"
        )
    return allowed_signers, allowed_signers_hash, signer_value


def build_spot_check_record(
    *,
    verification_id: str,
    verification_sha256: str,
    artifact: dict,
    policy: dict,
    sampling: dict,
    decision: str,
    reviewer: str,
    reviewed_at: str,
    signer: str,
    allowed_signers: str,
) -> dict:
    if decision not in ("confirm", "reject"):
        raise AcceptanceError(f"spot-check decision {decision!r} is not `confirm` or `reject`")
    if not isinstance(reviewer, str) or not reviewer.strip():
        raise AcceptanceError("a spot-check record requires a non-empty human reviewer")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", reviewed_at or ""):
        raise AcceptanceError(f"spot-check date {reviewed_at!r} must be YYYY-MM-DD")
    record = {
        "kind": SPOT_CHECK_KIND,
        "schema_version": SPOT_CHECK_SCHEMA_VERSION,
        "verification_id": verification_id,
        "verification_sha256": verification_sha256,
        "artifact": artifact,
        "policy": policy,
        "sampling": sampling,
        "decision": decision,
        "review": {"reviewer": reviewer.strip(), "reviewed_at": reviewed_at},
        "signer": signer,
        "signature_namespace": SPOT_CHECK_SIGNATURE_NAMESPACE,
        "allowed_signers": allowed_signers,
        "allowed_signers_sha256": sha256_text(allowed_signers),
        "logged_at": datetime.now(timezone.utc).isoformat(),
    }
    record["spot_check_id"] = spot_check_id_for(record)
    record["spot_check_hash"] = spot_check_hash(record)
    return record


def validate_spot_check_record(record: object) -> dict:
    if not isinstance(record, dict):
        raise AcceptanceError("spot-check row is not a JSON object")
    if record.get("kind") != SPOT_CHECK_KIND:
        raise AcceptanceError(f"spot-check row kind {record.get('kind')!r} is not {SPOT_CHECK_KIND!r}")
    if record.get("schema_version") != SPOT_CHECK_SCHEMA_VERSION:
        raise AcceptanceError(
            f"spot-check row schema_version {record.get('schema_version')!r} is not "
            f"{SPOT_CHECK_SCHEMA_VERSION!r}"
        )
    expected = spot_check_hash(record)
    if record.get("spot_check_hash") != expected:
        raise AcceptanceError("spot-check row does not hash to its own binding")
    if record.get("spot_check_id") != spot_check_id_for(record):
        raise AcceptanceError("spot-check id does not match its binding")
    return record


def append_spot_check(workspace: Path, record: dict) -> Path:
    validate_spot_check_record(record)
    path = spot_check_ledger_path(workspace)
    with _spot_check_ledger_lock(workspace):
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as stream:
            stream.write(json.dumps(record, sort_keys=True) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
    return path


def read_spot_checks(
    workspace: Path, descriptor: dict | None = None
) -> tuple[list[dict], list[str]]:
    """Read the spot-check ledger, marking each row's authority.

    Legacy `1.0` rows are retained for display (`_authority: False`) and can
    never release a sampled approval. A `2.0` row is authority only when its
    self-hash, id and `ssh-keygen` signature (against the descriptor-anchored
    signer list) all verify. A malformed or forged v2 row is a problem, not a
    silent "no decision".
    """
    path = spot_check_ledger_path(workspace)
    try:
        text = path.read_text()
    except FileNotFoundError:
        return [], []
    except (OSError, UnicodeDecodeError) as exc:
        return [], [f"acceptance spot-check ledger {path} cannot be read: {exc}"]

    entries: list[dict] = []
    problems: list[str] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError as exc:
            problems.append(f"acceptance spot-check ledger {path} line {lineno} is not valid JSON: {exc}")
            continue
        if not isinstance(entry, dict) or entry.get("kind") != SPOT_CHECK_KIND:
            continue
        if entry.get("schema_version") == LEGACY_SPOT_CHECK_SCHEMA_VERSION:
            # Chainlink #293: the #291 row was self-hashed only, so an agent
            # could fabricate a confirm. Keep it visible, never authority.
            entry["_authority"] = False
            entry["_legacy"] = True
            entries.append(entry)
            continue
        try:
            validate_spot_check_record(entry)
            if descriptor is None:
                raise AcceptanceError(
                    "cannot verify the spot-check signature without the project descriptor's "
                    "signers anchor"
                )
            verify_spot_check_signature(entry, descriptor)
        except AcceptanceError as exc:
            problems.append(f"acceptance spot-check ledger {path} line {lineno}: {exc}")
            continue
        entry["_authority"] = True
        entries.append(entry)
    return entries, problems


def _spot_check_identity_binding(record: dict) -> dict:
    """The binding fields that identify *what* was decided.

    `decision` and `review` are deliberately excluded: a reject and a confirm
    over the same approval share this binding, which is what lets the reducer
    compare them and lets the terminal-reject check find an earlier reject.
    """
    return {
        "verification_id": record.get("verification_id"),
        "verification_sha256": record.get("verification_sha256"),
        "artifact": record.get("artifact"),
        "policy": record.get("policy"),
        "sampling": record.get("sampling"),
    }


def _spot_check_matches(entry: dict, binding: dict) -> bool:
    for name, expected in binding.items():
        if name in ("policy", "artifact", "sampling"):
            actual = entry.get(name) or {}
            if not isinstance(actual, dict):
                return False
            if actual.get("sha256" if name != "sampling" else "commitment") != expected.get(
                "sha256" if name != "sampling" else "commitment"
            ):
                return False
            if name == "policy" and actual.get("event_sha256") != expected.get("event_sha256"):
                return False
            if name == "sampling" and actual.get("batch_id") != expected.get("batch_id"):
                return False
        elif entry.get(name) != expected:
            return False
    return True


def spot_check_decision_for(
    workspace: Path,
    descriptor: dict,
    *,
    verification_id: str,
    verification_sha256: str,
    policy_sha256: str,
    policy_event_sha256: str,
    artifact_sha256: str,
    sampling_batch_id: str,
    sampling_commitment: str,
    _loaded: tuple[list[dict], list[str]] | None = None,
) -> dict | None:
    """The authoritative human spot-check decision for one exact binding.

    Chainlink #297/#293: a `reject` is terminal for its exact binding and
    wins regardless of ledger order; a later confirm cannot resurrect a
    rejected approval. Only signed v2 rows are considered -- a legacy
    self-hashed row is display-only. A malformed ledger fails closed.
    """
    entries, problems = _loaded if _loaded is not None else read_spot_checks(workspace, descriptor)
    if problems:
        raise AcceptanceError(
            "the acceptance spot-check ledger is corrupt, so no spot-check decision can be "
            "trusted; fix the ledger before relying on it:\n"
            + "\n".join(f"  - {problem}" for problem in problems)
        )
    binding = {
        "verification_id": verification_id,
        "verification_sha256": verification_sha256,
        "artifact": {"sha256": artifact_sha256},
        "policy": {"sha256": policy_sha256, "event_sha256": policy_event_sha256},
        "sampling": {"batch_id": sampling_batch_id, "commitment": sampling_commitment},
    }
    match = None
    for entry in entries:
        if not entry.get("_authority"):
            continue
        if not _spot_check_matches(entry, binding):
            continue
        if entry.get("decision") == "reject":
            return entry
        match = entry
    return match


def record_spot_check(
    workspace: Path,
    descriptor: dict,
    *,
    verification_id: str,
    decision: str,
    reviewer: str,
    reviewed_at: str | None = None,
    sampling_batch_id: str | None = None,
    signing_key: Path | None = None,
    signature_path: Path | None = None,
    allowed_signers_path: Path | None = None,
    signer: str | None = None,
    print_payload: bool = False,
) -> dict:
    """Record a signed human confirm/reject over one sampled approval.

    Chainlink #291/#293. The row is a human act signed in
    `ligature-spot-check` against the descriptor-anchored signer list, bound
    to the sampling batch commitment, the acceptance event, the verification
    id and complete record digest, and the artifact path/hash. A reject is
    terminal for its exact binding; a confirm after a reject is refused.
    """
    if decision not in ("confirm", "reject"):
        raise AcceptanceError(f"--decision {decision!r} is not `confirm` or `reject`")
    allowed_signers, _allowed_hash, signer_value = _prepare_human_signature(
        descriptor,
        reviewer=reviewer,
        signer=signer,
        allowed_signers_path=allowed_signers_path,
        signing_key=signing_key,
        signature_path=signature_path,
        print_payload=print_payload,
        command="spot-check-approval",
    )
    with _spot_check_ledger_lock(workspace):
        reviewer = reviewer.strip()
        records, problems = read_verification_records(workspace)
        if problems:
            raise AcceptanceError(
                "the verification directory contains unusable records, so no spot-check can bind to "
                "one:\n" + "\n".join(f"  - {problem}" for problem in problems)
            )
        record = next((item for item in records if item.get("verification_id") == verification_id), None)
        if record is None:
            raise AcceptanceError(
                f"no verification record with id {verification_id!r} exists in "
                f"{workspace / VERIFICATION_DIR_REL}"
            )
        policy = record.get("policy") or {}
        if not policy.get("sha256") or not policy.get("path") or not policy.get("event_sha256"):
            raise AcceptanceError(
                f"verification record {verification_id} pinned no chained signed acceptance policy; "
                "there is no policy approval to spot-check"
            )
        batch_id = sampling_batch_id
        if not batch_id:
            raise AcceptanceError(
                "spot-check-approval requires --batch-id: the decision is bound to the sampling "
                "batch commitment that selected the approval"
            )
        batches, sampling_problems = read_sampling_events(workspace, descriptor)
        if sampling_problems:
            raise AcceptanceError(
                "the sampling ledger is corrupt, so no spot-check can bind to a commitment:\n"
                + "\n".join(f"  - {problem}" for problem in sampling_problems)
            )
        batch = batches.get(batch_id)
        if batch is None:
            raise AcceptanceError(f"no sampling batch {batch_id!r} exists in {SAMPLING_LEDGER_REL}")
        if not batch["closed"]:
            raise AcceptanceError(
                f"sampling batch {batch_id!r} has not been closed; the secret reveal selects "
                "candidates, and a spot-check cannot be recorded before closure"
            )
        if (batch["policy"]["sha256"], batch["policy"].get("event_sha256")) != (
            policy.get("sha256"),
            policy.get("event_sha256"),
        ):
            raise AcceptanceError(
                f"sampling batch {batch_id!r} was opened under a different policy acceptance "
                f"({batch['policy'].get('sha256')}, {batch['policy'].get('event_sha256')}) than the "
                f"verification ({policy.get('sha256')}, {policy.get('event_sha256')})"
            )
        candidate = next(
            (
                item
                for item in batch["candidates"]
                if item["verification_id"] == verification_id
                and item["verification_sha256"] == record.get("record_sha256")
                and item["artifact_sha256"] == (record.get("artifact") or {}).get("sha256")
                and item["artifact_path"] == (record.get("artifact") or {}).get("path")
            ),
            None,
        )
        if candidate is None:
            raise AcceptanceError(
                f"verification {verification_id} is not a candidate in sampling batch {batch_id!r}"
            )
        if candidate["verification_id"] not in batch["selected"]:
            raise AcceptanceError(
                f"verification {verification_id} was not selected by sampling batch {batch_id!r} "
                "(HMAC-SHA256 above the signed rate); there is no sampled approval to confirm"
            )
        stamp = (reviewed_at or datetime.now(timezone.utc).date().isoformat()).strip()
        spot = build_spot_check_record(
            verification_id=verification_id,
            verification_sha256=record["record_sha256"],
            artifact={
                "path": (record.get("artifact") or {}).get("path"),
                "sha256": (record.get("artifact") or {}).get("sha256"),
            },
            policy={
                "path": policy.get("path"),
                "sha256": policy.get("sha256"),
                "event_sha256": policy.get("event_sha256"),
                "policy_id": policy.get("policy_id"),
                "version": policy.get("version"),
            },
            sampling={"batch_id": batch_id, "commitment": batch["commitment"]},
            decision=decision,
            reviewer=reviewer,
            reviewed_at=stamp,
            signer=signer_value,
            allowed_signers=allowed_signers,
        )
        if print_payload:
            return spot
        spot["signature"] = sign_policy_payload(
            spot_check_signature_payload(spot),
            signing_key=signing_key,
            signature_path=signature_path,
            namespace=SPOT_CHECK_SIGNATURE_NAMESPACE,
        )
        spot["spot_check_hash"] = spot_check_hash(spot)
        verify_spot_check_signature(spot, descriptor)
        # A rejection is terminal for its exact binding: a later confirm is
        # refused here, and the read path independently gives a reject priority.
        existing, problems = read_spot_checks(workspace, descriptor)
        if problems:
            raise AcceptanceError(
                "the acceptance spot-check ledger is corrupt, so a new spot-check decision cannot "
                "be recorded against it; fix the ledger first:\n"
                + "\n".join(f"  - {problem}" for problem in problems)
            )
        if decision == "confirm":
            for row in existing:
                if not row.get("_authority") or row.get("decision") != "reject":
                    continue
                if _spot_check_matches(row, _spot_check_identity_binding(spot)):
                    raise AcceptanceError(
                        f"verification record {verification_id} was rejected by a signed human spot "
                        "check for this exact artifact/policy/batch; a rejection is terminal and a "
                        "later confirm cannot override it -- obtain a fresh verification and sampling "
                        "batch, or human adjudication"
                    )
        append_spot_check(workspace, spot)
        return spot


# ---------------------------------------------------------------------------
# Commit-reveal spot-check sampling (chainlink #293)
# ---------------------------------------------------------------------------
#: The batch lifecycle is three signed events: `open` publishes a commitment
#: to a fresh 256-bit secret, `seal` freezes the ordered candidate manifest,
#: and `close` reveals the secret. Selection is a pure function of the
#: revealed secret and each candidate, so an agent cannot see the selection
#: before the manifest is frozen nor substitute a candidate after the reveal.
SAMPLING_EVENTS = ("open", "seal", "close")

SAMPLING_CANDIDATE_FIELDS = (
    "verification_id",
    "verification_sha256",
    "artifact_path",
    "artifact_sha256",
    "slot",
)

_SAMPLING_SIGNED_FIELDS = (
    "kind",
    "schema_version",
    "event",
    "batch_id",
    "sequence",
    "previous_event_sha256",
    "policy_path",
    "policy_sha256",
    "policy_event_sha256",
    "rate",
    "commitment",
    "candidates",
    "secret",
    "reviewer",
    "reviewed_at",
    "signer",
    "signature_namespace",
    "allowed_signers_sha256",
)

_SAMPLING_ROW_FIELDS = (
    *_SAMPLING_SIGNED_FIELDS,
    "allowed_signers",
    "signature",
)


def sampling_ledger_path(workspace: Path) -> Path:
    return workspace / SAMPLING_LEDGER_REL


def sampling_event_signature_payload(entry: dict) -> bytes:
    return (canonical_json({name: entry.get(name) for name in _SAMPLING_SIGNED_FIELDS}) + "\n").encode(
        "utf-8"
    )


def sampling_event_hash(entry: dict) -> str:
    return sha256_text(canonical_json({name: entry.get(name) for name in _SAMPLING_ROW_FIELDS}))


def verify_sampling_event(entry: dict, descriptor: dict | None) -> None:
    _verify_policy_row_signature(
        entry,
        descriptor,
        sampling_event_signature_payload,
        namespace=SAMPLING_SIGNATURE_NAMESPACE,
        label="sampling",
    )


def _read_secret(secret_path: Path) -> tuple[bytes, str]:
    """Read a 256-bit sampling secret from a human-owned file.

    The file is a single hex string (whitespace and a trailing newline are
    ignored). Ligature never writes or stores it; the same file is supplied
    once at `open` (as `SHA256(secret)`) and once at `close` (the reveal).
    """
    try:
        text = secret_path.read_text().strip()
    except OSError as exc:
        raise AcceptanceError(f"cannot read --secret-file {secret_path}: {exc}") from exc
    if not re.fullmatch(r"[0-9a-fA-F]{64}", text):
        raise AcceptanceError(
            f"--secret-file {secret_path} must contain exactly one 64-hex-character (256-bit) "
            "sampling secret"
        )
    raw = bytes.fromhex(text)
    return raw, text.lower()


def sampling_candidate_digest(secret: bytes, candidate: dict) -> bytes:
    message = canonical_json(
        {name: candidate[name] for name in SAMPLING_CANDIDATE_FIELDS}
    ).encode("utf-8")
    return hmac.new(secret, message, hashlib.sha256).digest()


def sampling_candidate_selected(secret: bytes, candidate: dict, rate: float) -> bool:
    """Whether HMAC-SHA256(secret, canonical_candidate) is below rate·2²⁵⁶."""
    if rate <= 0:
        return False
    if rate >= 1:
        return True
    digest = int.from_bytes(sampling_candidate_digest(secret, candidate), "big")
    return digest < int(rate * (1 << 256))


def _validate_sampling_row(entry: dict, lineno: int, path: Path) -> str | None:
    if entry.get("kind") != SAMPLING_KIND:
        return None
    if entry.get("schema_version") != SAMPLING_SCHEMA_VERSION:
        return (
            f"sampling ledger {path} line {lineno}: schema_version "
            f"{entry.get('schema_version')!r} is not {SAMPLING_SCHEMA_VERSION!r}"
        )
    if entry.get("event") not in SAMPLING_EVENTS:
        return f"sampling ledger {path} line {lineno}: unknown event {entry.get('event')!r}"
    if not isinstance(entry.get("batch_id"), str) or not entry["batch_id"]:
        return f"sampling ledger {path} line {lineno}: batch_id is missing"
    if isinstance(entry.get("sequence"), bool) or not isinstance(entry.get("sequence"), int):
        return f"sampling ledger {path} line {lineno}: sequence is missing"
    if entry.get("signature_namespace") != SAMPLING_SIGNATURE_NAMESPACE:
        return (
            f"sampling ledger {path} line {lineno}: signature namespace "
            f"{entry.get('signature_namespace')!r} is not {SAMPLING_SIGNATURE_NAMESPACE!r}"
        )
    return None


def _sampling_chain_problem(events: list[dict], path: Path) -> str | None:
    expected = 1
    previous: str | None = None
    last_event: str | None = None
    for entry in events:
        if entry["sequence"] != expected:
            return (
                f"sampling ledger {path}: batch {entry['batch_id']!r} expects sequence {expected}, "
                f"found {entry['sequence']} -- a replayed, skipped or concurrent sampling event "
                "is not authority"
            )
        if entry["previous_event_sha256"] != previous:
            return (
                f"sampling ledger {path}: batch {entry['batch_id']!r} event "
                f"{entry['sequence']} names predecessor {entry['previous_event_sha256']!r}, "
                f"expected {previous!r}"
            )
        if expected == 1 and entry["event"] != "open":
            return f"sampling ledger {path}: batch {entry['batch_id']!r} does not start with open"
        if expected == 2 and entry["event"] != "seal":
            return f"sampling ledger {path}: batch {entry['batch_id']!r} sequence 2 is not seal"
        if expected == 3 and entry["event"] != "close":
            return f"sampling ledger {path}: batch {entry['batch_id']!r} sequence 3 is not close"
        if expected > 3:
            return f"sampling ledger {path}: batch {entry['batch_id']!r} has an event after close"
        previous = entry["_event_hash"]
        last_event = entry["event"]
        expected += 1
    _ = last_event
    return None


def read_sampling_events(
    workspace: Path, descriptor: dict | None = None
) -> tuple[dict[str, dict], list[str]]:
    """Read and verify every sampling batch.

    Returns `{batch_id: summary}, problems`. A summary is
    `{batch_id, closed, commitment, policy, rate, candidates, selected,
    reviewer, events}`; `selected` is a set of verification ids. Every event
    must verify its signature and its per-batch chain. A `close` whose secret
    does not reproduce the commitment is a problem, never "nothing selected".
    """
    path = sampling_ledger_path(workspace)
    try:
        text = path.read_text()
    except FileNotFoundError:
        return {}, []
    except (OSError, UnicodeDecodeError) as exc:
        return {}, [f"sampling ledger {path} cannot be read: {exc}"]

    events: dict[str, list[dict]] = {}
    problems: list[str] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError as exc:
            problems.append(f"sampling ledger {path} line {lineno} is not valid JSON: {exc}")
            continue
        if not isinstance(entry, dict) or entry.get("kind") != SAMPLING_KIND:
            continue
        problem = _validate_sampling_row(entry, lineno, path)
        if problem:
            problems.append(problem)
            continue
        if sampling_event_hash(entry) != entry.get("sampling_hash"):
            problems.append(
                f"sampling ledger {path} line {lineno} does not hash to its own binding"
            )
            continue
        try:
            if descriptor is None:
                raise AcceptanceError(
                    "cannot verify a sampling signature without the project descriptor's "
                    "signers anchor"
                )
            verify_sampling_event(entry, descriptor)
        except AcceptanceError as exc:
            problems.append(f"sampling ledger {path} line {lineno}: {exc}")
            continue
        entry["_ledger_line"] = lineno
        entry["_event_hash"] = sampling_event_hash(entry)
        events.setdefault(entry["batch_id"], []).append(entry)

    batches: dict[str, dict] = {}
    for batch_id, batch_events in events.items():
        problem = _sampling_chain_problem(batch_events, path)
        if problem:
            problems.append(problem)
            continue
        opening = batch_events[0]
        commitment = opening.get("commitment")
        rate = opening.get("rate")
        if not isinstance(commitment, str) or not _HASH_RE.match(commitment):
            problems.append(f"sampling ledger {path}: batch {batch_id!r} has no committed digest")
            continue
        if isinstance(rate, bool) or not isinstance(rate, (int, float)) or not 0 <= float(rate) <= 1:
            problems.append(f"sampling ledger {path}: batch {batch_id!r} has an invalid rate")
            continue
        sealed = batch_events[1] if len(batch_events) >= 2 else None
        close = batch_events[2] if len(batch_events) >= 3 else None
        candidates: list[dict] = []
        if sealed is not None:
            raw_candidates = sealed.get("candidates")
            if not isinstance(raw_candidates, list) or not raw_candidates:
                problems.append(
                    f"sampling ledger {path}: batch {batch_id!r} sealed no candidate manifest"
                )
                continue
            seen_slots: set[str] = set()
            seen_ids: set[str] = set()
            invalid = False
            for candidate in raw_candidates:
                if not isinstance(candidate, dict) or any(
                    not isinstance(candidate.get(name), str) or not candidate.get(name)
                    for name in (
                        "verification_id",
                        "verification_sha256",
                        "artifact_path",
                        "artifact_sha256",
                        "slot",
                    )
                ):
                    problems.append(
                        f"sampling ledger {path}: batch {batch_id!r} has a malformed candidate"
                    )
                    invalid = True
                    break
                if candidate["slot"] in seen_slots or candidate["verification_id"] in seen_ids:
                    problems.append(
                        f"sampling ledger {path}: batch {batch_id!r} repeats a slot or "
                        "verification id; replacement and duplicate slots are refused"
                    )
                    invalid = True
                    break
                seen_slots.add(candidate["slot"])
                seen_ids.add(candidate["verification_id"])
                candidates.append({name: candidate[name] for name in SAMPLING_CANDIDATE_FIELDS})
            if invalid:
                continue
        selected: set[str] = set()
        closed = close is not None
        if close is not None:
            secret_hex = close.get("secret")
            if not isinstance(secret_hex, str) or not re.fullmatch(r"[0-9a-f]{64}", secret_hex):
                problems.append(
                    f"sampling ledger {path}: batch {batch_id!r} close carries no revealed secret"
                )
                continue
            secret = bytes.fromhex(secret_hex)
            if sha256_bytes(secret) != commitment:
                problems.append(
                    f"sampling ledger {path}: batch {batch_id!r} revealed secret does not match "
                    "the committed digest"
                )
                continue
            selected = {
                candidate["verification_id"]
                for candidate in candidates
                if sampling_candidate_selected(secret, candidate, float(rate))
            }
        batches[batch_id] = {
            "batch_id": batch_id,
            "closed": closed,
            "commitment": commitment,
            "rate": float(rate),
            "policy": {
                "path": opening.get("policy_path"),
                "sha256": opening.get("policy_sha256"),
                "event_sha256": opening.get("policy_event_sha256"),
            },
            "candidates": candidates,
            "selected": selected,
            "reviewer": opening.get("reviewer"),
            "events": batch_events,
        }
    return batches, problems


def sampling_decision_for(
    workspace: Path,
    descriptor: dict,
    *,
    verification_id: str,
    verification_sha256: str,
    artifact_path: str,
    artifact_sha256: str,
    policy_path: str,
    policy_sha256: str,
    policy_event_sha256: str,
    _loaded: tuple[dict[str, dict], list[str]] | None = None,
) -> tuple[str, dict | None]:
    """How the sampling batches treat one candidate.

    Returns `("selected"|"not-selected"|"pending"|"not-covered", batch)`.
    `pending` means the candidate is in a batch that has not closed yet; no
    authority exists before closure. More than one closed batch covering the
    same candidate is an abandoned retry and raises rather than picking one.
    """
    batches, problems = _loaded if _loaded is not None else read_sampling_events(workspace, descriptor)
    if problems:
        raise AcceptanceError(
            "the sampling ledger is corrupt, so no sampling decision can be trusted:\n"
            + "\n".join(f"  - {problem}" for problem in problems)
        )
    covered_closed: list[dict] = []
    pending: dict | None = None
    for batch in batches.values():
        if (
            batch["policy"].get("path") != policy_path
            or batch["policy"].get("sha256") != policy_sha256
            or batch["policy"].get("event_sha256") != policy_event_sha256
        ):
            continue
        candidate = next(
            (
                item
                for item in batch["candidates"]
                if item["verification_id"] == verification_id
                and item["verification_sha256"] == verification_sha256
                and item["artifact_path"] == artifact_path
                and item["artifact_sha256"] == artifact_sha256
            ),
            None,
        )
        if candidate is None:
            continue
        if not batch["closed"]:
            pending = batch
            continue
        covered_closed.append(batch)
    if len(covered_closed) > 1:
        raise AcceptanceError(
            f"verification {verification_id} appears in more than one closed sampling batch "
            f"({', '.join(batch['batch_id'] for batch in covered_closed)}); a retry after "
            "selection is an abandoned sample and needs explicit human authorization"
        )
    if covered_closed:
        batch = covered_closed[0]
        if verification_id in batch["selected"]:
            return "selected", batch
        return "not-selected", batch
    if pending is not None:
        return "pending", pending
    return "not-covered", None


def _append_sampling_event(workspace: Path, entry: dict) -> None:
    path = sampling_ledger_path(workspace)
    with _sampling_ledger_lock(workspace):
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as stream:
            stream.write(json.dumps(entry, sort_keys=True) + "\n")
            stream.flush()
            os.fsync(stream.fileno())


def _sampling_event(
    workspace: Path,
    *,
    event: str,
    batch_id: str,
    reviewer: str,
    reviewed_at: str,
    signer: str,
    allowed_signers: str,
    sequence: int,
    previous_event_sha256: str | None,
    extra: dict,
) -> dict:
    entry = {
        "kind": SAMPLING_KIND,
        "schema_version": SAMPLING_SCHEMA_VERSION,
        "event": event,
        "batch_id": batch_id,
        "sequence": sequence,
        "previous_event_sha256": previous_event_sha256,
        "reviewer": reviewer,
        "reviewed_at": reviewed_at,
        "signer": signer,
        "signature_namespace": SAMPLING_SIGNATURE_NAMESPACE,
        "allowed_signers": allowed_signers,
        "allowed_signers_sha256": sha256_text(allowed_signers),
        "logged_at": datetime.now(timezone.utc).isoformat(),
        **extra,
    }
    return entry


def open_sampling_batch(
    workspace: Path,
    descriptor: dict,
    *,
    batch_id: str,
    secret_path: Path,
    reviewer: str,
    policy_path: Path | None = None,
    reviewed_at: str | None = None,
    signing_key: Path | None = None,
    signature_path: Path | None = None,
    allowed_signers_path: Path | None = None,
    signer: str | None = None,
) -> dict:
    """Publish the signed commitment for a fresh sampling batch."""
    if not isinstance(batch_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", batch_id or ""):
        raise AcceptanceError(
            "--batch-id must be a short token of letters, digits, dot, underscore or dash"
        )
    allowed_signers, _allowed_hash, signer_value = _prepare_human_signature(
        descriptor,
        reviewer=reviewer,
        signer=signer,
        allowed_signers_path=allowed_signers_path,
        signing_key=signing_key,
        signature_path=signature_path,
        print_payload=False,
        command="spot-check-batch --stage open",
    )
    secret, _secret_hex = _read_secret(_resolve_input(secret_path))
    commitment = sha256_bytes(secret)
    with _sampling_ledger_lock(workspace):
        batches, problems = read_sampling_events(workspace, descriptor)
        if problems:
            raise AcceptanceError("; ".join(problems))
        if batch_id in batches:
            raise AcceptanceError(f"sampling batch {batch_id!r} already exists")
        for existing_id, existing in batches.items():
            if existing.get("commitment") == commitment:
                raise AcceptanceError(
                    f"sampling batch {batch_id!r} reuses the secret committed by existing "
                    f"batch {existing_id!r}; a reused secret makes selection predictable, so "
                    "every batch needs a fresh 256-bit secret"
                )
        policy = load_policy(workspace, descriptor, policy_path=policy_path)
        if policy.is_default or not policy.signed or policy.revoked:
            raise AcceptanceError(
                "a sampling batch needs a current signed acceptance policy; sign one first"
            )
        if policy.spot_check_rate <= 0:
            raise AcceptanceError(
                "the signed policy declares spot_check_rate 0, so there is nothing to sample"
            )
        stamp = (reviewed_at or datetime.now(timezone.utc).date().isoformat()).strip()
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", stamp):
            raise AcceptanceError(f"--reviewed-at {stamp!r} must be a YYYY-MM-DD date")
        entry = _sampling_event(
            workspace,
            event="open",
            batch_id=batch_id,
            reviewer=reviewer,
            reviewed_at=stamp,
            signer=signer_value,
            allowed_signers=allowed_signers,
            sequence=1,
            previous_event_sha256=None,
            extra={
                "policy_path": policy.rel_path,
                "policy_sha256": policy.sha256,
                "policy_event_sha256": policy.event_hash,
                "rate": policy.spot_check_rate,
                "commitment": commitment,
                "candidates": None,
                "secret": None,
            },
        )
        entry["signature"] = sign_policy_payload(
            sampling_event_signature_payload(entry),
            signing_key=signing_key,
            signature_path=signature_path,
            namespace=SAMPLING_SIGNATURE_NAMESPACE,
        )
        entry["sampling_hash"] = sampling_event_hash(entry)
        verify_sampling_event(entry, descriptor)
        _append_sampling_event(workspace, entry)
    return entry


def seal_sampling_batch(
    workspace: Path,
    descriptor: dict,
    *,
    batch_id: str,
    candidates_path: Path,
    reviewer: str,
    reviewed_at: str | None = None,
    signing_key: Path | None = None,
    signature_path: Path | None = None,
    allowed_signers_path: Path | None = None,
    signer: str | None = None,
) -> dict:
    """Freeze the signed, ordered manifest of passing approval candidates."""
    allowed_signers, _allowed_hash, signer_value = _prepare_human_signature(
        descriptor,
        reviewer=reviewer,
        signer=signer,
        allowed_signers_path=allowed_signers_path,
        signing_key=signing_key,
        signature_path=signature_path,
        print_payload=False,
        command="spot-check-batch --stage seal",
    )
    with _sampling_ledger_lock(workspace):
        batches, problems = read_sampling_events(workspace, descriptor)
        if problems:
            raise AcceptanceError("; ".join(problems))
        batch = batches.get(batch_id)
        if batch is None:
            raise AcceptanceError(f"no sampling batch {batch_id!r} exists")
        if len(batch["events"]) != 1:
            raise AcceptanceError(f"sampling batch {batch_id!r} is already sealed or closed")
        try:
            document = json.loads(_resolve_input(candidates_path).read_text())
        except (OSError, json.JSONDecodeError) as exc:
            raise AcceptanceError(f"cannot read --candidates {candidates_path}: {exc}") from exc
        ids = document.get("verification_ids") if isinstance(document, dict) else document
        if not isinstance(ids, list) or not ids or any(not isinstance(item, str) for item in ids):
            raise AcceptanceError(
                "--candidates must be a non-empty JSON array of verification ids (or an object with "
                "a verification_ids array)"
            )
        if len(set(ids)) != len(ids):
            raise AcceptanceError("--candidates repeats a verification id")
        records, record_problems = read_verification_records(workspace)
        if record_problems:
            raise AcceptanceError(
                "the verification directory contains unusable records, so a candidate manifest "
                "cannot be sealed:\n" + "\n".join(f"  - {problem}" for problem in record_problems)
            )
        by_id = {record.get("verification_id"): record for record in records}
        candidates: list[dict] = []
        slots: set[str] = set()
        for verification_id in sorted(ids):
            record = by_id.get(verification_id)
            if record is None:
                raise AcceptanceError(f"no verification record with id {verification_id!r} exists")
            if record.get("result") != "pass":
                raise AcceptanceError(
                    f"verification {verification_id!r} is {record.get('result')!r}, not 'pass'"
                )
            recorded_policy = record.get("policy") or {}
            if (
                recorded_policy.get("sha256") != batch["policy"].get("sha256")
                or recorded_policy.get("event_sha256") != batch["policy"].get("event_sha256")
            ):
                raise AcceptanceError(
                    f"verification {verification_id!r} was made under a different policy acceptance "
                    "than the sampling batch"
                )
            artifact = record.get("artifact") or {}
            slot = artifact.get("path")
            if not isinstance(slot, str) or not slot:
                raise AcceptanceError(f"verification {verification_id!r} carries no artifact path")
            if slot in slots:
                raise AcceptanceError(
                    f"artifact slot {slot!r} appears twice in the candidate manifest; duplicate "
                    "slots are refused"
                )
            slots.add(slot)
            candidates.append(
                {
                    "verification_id": verification_id,
                    "verification_sha256": record["record_sha256"],
                    "artifact_path": slot,
                    "artifact_sha256": artifact.get("sha256"),
                    "slot": slot,
                }
            )
        stamp = (reviewed_at or datetime.now(timezone.utc).date().isoformat()).strip()
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", stamp):
            raise AcceptanceError(f"--reviewed-at {stamp!r} must be a YYYY-MM-DD date")
        opening = batch["events"][0]
        entry = _sampling_event(
            workspace,
            event="seal",
            batch_id=batch_id,
            reviewer=reviewer,
            reviewed_at=stamp,
            signer=signer_value,
            allowed_signers=allowed_signers,
            sequence=2,
            previous_event_sha256=opening["_event_hash"],
            extra={
                "policy_path": batch["policy"].get("path"),
                "policy_sha256": batch["policy"].get("sha256"),
                "policy_event_sha256": batch["policy"].get("event_sha256"),
                "rate": batch["rate"],
                "commitment": None,
                "candidates": candidates,
                "secret": None,
            },
        )
        entry["signature"] = sign_policy_payload(
            sampling_event_signature_payload(entry),
            signing_key=signing_key,
            signature_path=signature_path,
            namespace=SAMPLING_SIGNATURE_NAMESPACE,
        )
        entry["sampling_hash"] = sampling_event_hash(entry)
        verify_sampling_event(entry, descriptor)
        _append_sampling_event(workspace, entry)
    return entry


def close_sampling_batch(
    workspace: Path,
    descriptor: dict,
    *,
    batch_id: str,
    secret_path: Path,
    reviewer: str,
    reviewed_at: str | None = None,
    signing_key: Path | None = None,
    signature_path: Path | None = None,
    allowed_signers_path: Path | None = None,
    signer: str | None = None,
) -> tuple[dict, list[dict]]:
    """Reveal the batch secret and return the selected candidates."""
    allowed_signers, _allowed_hash, signer_value = _prepare_human_signature(
        descriptor,
        reviewer=reviewer,
        signer=signer,
        allowed_signers_path=allowed_signers_path,
        signing_key=signing_key,
        signature_path=signature_path,
        print_payload=False,
        command="spot-check-batch --stage close",
    )
    with _sampling_ledger_lock(workspace):
        batches, problems = read_sampling_events(workspace, descriptor)
        if problems:
            raise AcceptanceError("; ".join(problems))
        batch = batches.get(batch_id)
        if batch is None:
            raise AcceptanceError(f"no sampling batch {batch_id!r} exists")
        if len(batch["events"]) < 2:
            raise AcceptanceError(f"sampling batch {batch_id!r} has no sealed manifest")
        if batch["closed"]:
            raise AcceptanceError(f"sampling batch {batch_id!r} is already closed")
        secret, secret_hex = _read_secret(_resolve_input(secret_path))
        if sha256_bytes(secret) != batch["commitment"]:
            raise AcceptanceError(
                f"the revealed secret does not reproduce the commitment published for batch "
                f"{batch_id!r}; that is not the secret this batch committed to"
            )
        stamp = (reviewed_at or datetime.now(timezone.utc).date().isoformat()).strip()
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", stamp):
            raise AcceptanceError(f"--reviewed-at {stamp!r} must be a YYYY-MM-DD date")
        sealed = batch["events"][1]
        entry = _sampling_event(
            workspace,
            event="close",
            batch_id=batch_id,
            reviewer=reviewer,
            reviewed_at=stamp,
            signer=signer_value,
            allowed_signers=allowed_signers,
            sequence=3,
            previous_event_sha256=sealed["_event_hash"],
            extra={
                "policy_path": batch["policy"].get("path"),
                "policy_sha256": batch["policy"].get("sha256"),
                "policy_event_sha256": batch["policy"].get("event_sha256"),
                "rate": batch["rate"],
                "commitment": None,
                "candidates": None,
                "secret": secret_hex,
            },
        )
        entry["signature"] = sign_policy_payload(
            sampling_event_signature_payload(entry),
            signing_key=signing_key,
            signature_path=signature_path,
            namespace=SAMPLING_SIGNATURE_NAMESPACE,
        )
        entry["sampling_hash"] = sampling_event_hash(entry)
        verify_sampling_event(entry, descriptor)
        _append_sampling_event(workspace, entry)
        selected = [
            candidate
            for candidate in batch["candidates"]
            if sampling_candidate_selected(secret, candidate, batch["rate"])
        ]
    return entry, selected


# ---------------------------------------------------------------------------
# Acceptance audit report (chainlink #291)
# ---------------------------------------------------------------------------
_POLICY_REF_IN_NOTE_RE = re.compile(r"policy=(sha256:[0-9a-f]{64})")
_VERIFICATION_REF_IN_NOTE_RE = re.compile(r"verification=(VR-[0-9a-f]{16})")


def acceptance_audit(
    workspace: Path,
    descriptor: dict,
    *,
    policy_path: Path | None = None,
) -> dict:
    """A read-only view of every verifier-agent approval and grant.

    Chainlink #291. Each approval carries the artifact hash, verifier
    identity, verification record id, policy hash, grant id, and its
    spot-check/revoked status. A revoked policy hash (or a policy with a
    rejected spot check) puts every approval and grant under that hash on the
    re-review list. Nothing is written and nothing is approved here.
    """
    approvals, problems = read_approvals(workspace)
    spot_checks, spot_problems = read_spot_checks(workspace, descriptor)
    problems = list(problems) + list(spot_problems)
    sampling_batches, sampling_problems = read_sampling_events(workspace, descriptor)
    problems.extend(sampling_problems)
    _acceptances, revocations, ledger_problems, _legacy, last_events = read_policy_ledger_events(
        workspace
    )
    problems.extend(ledger_problems)

    revocations_report: list[dict] = []
    revoked_by_sha: dict[str, dict] = {}
    for row in revocations:
        rel = row.get("policy_path")
        last_line, last_kind = last_events.get(rel, (0, ""))
        # A revocation permanently marks its policy hash for re-review, even
        # if the human later re-signs the path: approvals made while that hash
        # was revoked do not silently regain trust. `in_force` reports whether
        # the revocation is also the path's current state (which is what makes
        # `load_policy` human-required now).
        in_force = last_kind == "revocation" and row.get("_ledger_line") == last_line
        report = {
            "policy_path": rel,
            "policy_sha256": row.get("policy_sha256"),
            "policy_id": row.get("policy_id"),
            "policy_version": row.get("policy_version"),
            "reviewer": row.get("reviewer"),
            "revoked_at": row.get("revoked_at"),
            "reason": row.get("reason"),
            "in_force": in_force,
        }
        try:
            verify_policy_revocation(row, descriptor)
        except AcceptanceError as exc:
            report["valid"] = False
            report["problem"] = str(exc)
            problems.append(f"revocation of {rel} does not verify: {exc}")
        else:
            report["valid"] = True
            revoked_by_sha[row["policy_sha256"]] = row
        revocations_report.append(report)

    current_policy = None
    current_policy_problem = None
    try:
        current_policy = load_policy(workspace, descriptor, policy_path=policy_path)
    except AcceptanceError as exc:
        current_policy_problem = str(exc)
        problems.append(current_policy_problem)

    rejected_shas = {
        (row.get("policy") or {}).get("sha256")
        for row in spot_checks
        if row.get("_authority")
        and row.get("decision") == "reject"
        and (row.get("policy") or {}).get("sha256")
    }
    re_review_shas = set(revoked_by_sha) | rejected_shas

    verification_records, verification_problems = read_verification_records(workspace)
    problems.extend(verification_problems)
    records_by_id = {record.get("verification_id"): record for record in verification_records}
    policy_sha_by_verification = {
        record.get("verification_id"): (record.get("policy") or {}).get("sha256")
        for record in verification_records
    }

    approvals_report: list[dict] = []
    re_review_required: list[dict] = []
    for row in approvals:
        policy = row.get("policy") or {}
        artifact = row.get("artifact") or {}
        verification = row.get("verification_record") or {}
        policy_sha = policy.get("sha256")
        policy_event = policy.get("event_sha256")
        record = records_by_id.get(verification.get("id")) or {}
        record_artifact = record.get("artifact") or {}
        record_policy = record.get("policy") or {}
        if policy_event is None:
            policy_event = record_policy.get("event_sha256")
        # The verification id already binds the exact staged draft; the
        # approval row's artifact hash is the promoted target's bytes (the
        # approved write adds the review block), so the sampling candidate
        # and spot-check binding use the verification record's draft hash.
        binding = {
            "verification_id": verification.get("id"),
            "verification_sha256": record.get("record_sha256"),
            "artifact": {"sha256": record_artifact.get("sha256")},
            "policy": {"sha256": policy_sha, "event_sha256": policy_event},
        }
        decisions = [
            decision
            for decision in spot_checks
            if decision.get("_authority") and _spot_check_matches(decision, binding)
        ]
        decision = decisions[-1]["decision"] if decisions else None
        sampling_status: str | None = None
        sampled: bool | None = None
        batch_id = None
        if (
            record.get("record_sha256")
            and record_artifact.get("path")
            and record_artifact.get("sha256")
            and policy_sha
            and policy_event
        ):
            try:
                sampling_status, batch = sampling_decision_for(
                    workspace,
                    descriptor,
                    verification_id=verification.get("id") or "",
                    verification_sha256=record["record_sha256"],
                    artifact_path=record_artifact["path"],
                    artifact_sha256=record_artifact["sha256"],
                    policy_path=record_policy.get("path") or policy.get("path") or "",
                    policy_sha256=policy_sha,
                    policy_event_sha256=policy_event,
                    _loaded=(sampling_batches, sampling_problems),
                )
            except AcceptanceError as exc:
                problems.append(str(exc))
                sampling_status = "invalid"
                batch = None
            sampled = True if sampling_status == "selected" else (
                False if sampling_status == "not-selected" else None
            )
            if batch is not None:
                batch_id = batch["batch_id"]
        if decision == "confirm":
            spot_label = "confirmed"
        elif decision == "reject":
            spot_label = "rejected"
        elif sampling_status == "selected":
            # Chainlink #293 nit: a sampled approval that is still waiting for
            # its signed human decision is `pending`, not `not-sampled`.
            spot_label = "pending"
        else:
            spot_label = "not-sampled"
        re_review = policy_sha in re_review_shas or decision == "reject"
        registrations = row.get("agent_registrations")
        entry = {
            "approval_id": row.get("approval_id"),
            "artifact": {
                "path": artifact.get("path"),
                "sha256": artifact.get("sha256"),
                "kind": artifact.get("kind"),
                "risk_tier": artifact.get("risk_tier"),
            },
            "verifier": (row.get("verifier") or {}).get("identity"),
            "verification_id": verification.get("id"),
            "agent_registrations": registrations,
            "registration_ids": (
                [registrations.get("author"), registrations.get("verifier")]
                if isinstance(registrations, dict)
                else []
            ),
            "author_registration_id": (
                registrations.get("author") if isinstance(registrations, dict) else None
            ),
            "verifier_registration_id": (
                registrations.get("verifier") if isinstance(registrations, dict) else None
            ),
            "policy_sha256": policy_sha,
            "policy_path": policy.get("path"),
            "policy_event_sha256": policy_event,
            "grant_id": row.get("grant_id"),
            "spot_check": spot_label,
            "sampled": sampled,
            "sampling": {
                "status": sampling_status,
                "batch_id": batch_id,
            },
            "policy_revoked": policy_sha in revoked_by_sha,
            "re_review_required": re_review,
            "review": row.get("review"),
        }
        approvals_report.append(entry)
        if re_review:
            re_review_required.append(
                {"kind": "approval", "id": row.get("approval_id"), "policy_sha256": policy_sha}
            )

    ledger = write_authorization.read_grant_ledger(workspace)
    if ledger.error is not None:
        problems.append(ledger.error)
    grants_report: list[dict] = []
    for grant in ledger.entries:
        if grant.issuer_kind != write_authorization.ISSUER_KIND_VERIFIER_AGENT:
            continue
        policy_match = _POLICY_REF_IN_NOTE_RE.search(grant.note or "")
        verification_match = _VERIFICATION_REF_IN_NOTE_RE.search(grant.note or "")
        verification_id = verification_match.group(1) if verification_match else None
        policy_sha = policy_match.group(1) if policy_match else None
        if policy_sha is None and verification_id is not None:
            policy_sha = policy_sha_by_verification.get(verification_id)
        re_review = policy_sha in re_review_shas
        grants_report.append(
            {
                "grant_id": grant.grant_id,
                "path": grant.path,
                "issuer": grant.issuer,
                "verification_id": verification_id,
                "policy_sha256": policy_sha,
                "issued_at": grant.issued_at,
                "expires_at": grant.expires_at,
                "revoked": grant.grant_id in ledger.revoked,
                "re_review_required": re_review,
            }
        )
        if re_review:
            re_review_required.append(
                {"kind": "grant", "id": grant.grant_id, "policy_sha256": policy_sha}
            )

    return {
        "kind": "ligature.acceptance-audit",
        "schema_version": SCHEMA_VERSION,
        "separation_mode": (
            current_policy.separation
            if current_policy is not None
            else SEPARATION_OS_USER
        ),
        "policy": (
            {
                "path": current_policy.rel_path,
                "sha256": current_policy.sha256,
                "event_sha256": current_policy.event_hash,
                "policy_id": current_policy.policy_id,
                "version": current_policy.version,
                "revoked": current_policy.revoked,
                "spot_check_rate": current_policy.spot_check_rate,
                "separation": current_policy.separation,
            }
            if current_policy is not None and not current_policy.is_default
            else None
        ),
        "policy_problem": current_policy_problem,
        "approvals": approvals_report,
        "grants": grants_report,
        "spot_checks": [
            {name: value for name, value in row.items() if not name.startswith("_")}
            for row in spot_checks
        ],
        "sampling_batches": [
            {
                "batch_id": batch["batch_id"],
                "closed": batch["closed"],
                "commitment": batch["commitment"],
                "rate": batch["rate"],
                "policy": batch["policy"],
                "candidate_count": len(batch["candidates"]),
                "selected": sorted(batch["selected"]),
                "reviewer": batch["reviewer"],
            }
            for batch in sorted(sampling_batches.values(), key=lambda item: item["batch_id"])
        ],
        "revocations": revocations_report,
        "re_review_policies": sorted(sha for sha in re_review_shas if sha),
        "re_review_required": re_review_required,
        "problems": problems,
        "ok": not problems,
    }


# ---------------------------------------------------------------------------
# Deployment doctor (chainlink #285)
# ---------------------------------------------------------------------------
def _access(path: Path, mode: int) -> bool:
    """Whether the effective identity (the account running Ligature) has `mode`."""
    try:
        return os.access(path, mode, effective_ids=True)
    except TypeError:  # pragma: no cover -- platform without effective_ids
        return os.access(path, mode)


def _effective_uid() -> int:
    return os.geteuid()


def _writable_state(path: Path) -> str:
    """`writable`, `not-writable`, `creatable` or `absent` for one path."""
    if path.exists():
        return "writable" if _access(path, os.W_OK) else "not-writable"
    parent = path.parent
    while not parent.exists() and parent != parent.parent:
        parent = parent.parent
    if parent.exists():
        return "creatable" if _access(parent, os.W_OK) else "absent"
    return "absent"


# ---------------------------------------------------------------------------
# Role profiles (chainlink #303)
#
# `doctor acceptance --role` checks the permissions one role actually has.
# Each role must write its own outputs and must not write, own, or be able to
# replace the paths that belong to another role. The check reads what the
# account running the doctor can see; it cannot prove the host is intact.
# ---------------------------------------------------------------------------
ROLE_AUTHOR = "author"
ROLE_VERIFIER = "verifier"
ROLE_OWNER = "owner"
ROLE_NAMES = (ROLE_AUTHOR, ROLE_VERIFIER, ROLE_OWNER)
DRAFT_ROLE_KEY = "draft-root"
POLICY_ALLOWED_SIGNERS_ENV = "POLICY_ALLOWED_SIGNERS"
POLICY_SIGNING_KEY_ENV = "POLICY_SIGNING_KEY"


def _with_lock_siblings(keys: tuple[str, ...]) -> tuple[str, ...]:
    """Each ledger's `.lock` sibling is protected like the ledger it guards."""
    return keys + tuple(f"{key}-lock" for key in keys if key.endswith("-ledger"))


OWNER_KEYS = _with_lock_siblings(
    ("policy", "descriptor", "signers", "policy-ledger", "spot-check-ledger")
)
VERIFIER_KEYS = _with_lock_siblings(
    ("approval-ledger", "sampling-ledger", "grant-ledger", "verification-records")
)
ROLE_PROFILES: dict[str, dict[str, tuple[str, ...]]] = {
    ROLE_OWNER: {"must_write": OWNER_KEYS, "must_not_write": ()},
    ROLE_VERIFIER: {
        "must_write": VERIFIER_KEYS,
        "must_not_write": OWNER_KEYS + (DRAFT_ROLE_KEY,),
    },
    ROLE_AUTHOR: {
        "must_write": (DRAFT_ROLE_KEY,),
        "must_not_write": OWNER_KEYS + VERIFIER_KEYS,
    },
}
HOST_INTEGRITY_NOTE = (
    "doctor cannot prove host integrity. It reads the permissions visible to this process and "
    "the paths it can see; it does not show that no kernel, root or other process can reach a "
    "profile's files. Treat the report as evidence for a human reviewer, not as a certificate."
)
_PROTECTED_WRITE_BITS = stat.S_IWGRP | stat.S_IWOTH
_POSIX_ACL_ACCESS_XATTR = "system.posix_acl_access"
_ACL_USER = 0x02
_ACL_GROUP = 0x08
_ACL_WRITE = 0x02


def _read_acl_xattr(path: Path) -> bytes | None:
    try:
        return os.getxattr(path, _POSIX_ACL_ACCESS_XATTR)
    except OSError:  # no ACL, or no xattr support on this filesystem
        return None


def _acl_write_grants(path: Path) -> list[str]:
    """Named users and groups with a write entry in the path's access ACL."""
    blob = _read_acl_xattr(path)
    if blob is None:
        return []
    # Linux ACL xattr: a 4-byte version header, then 8-byte (tag, perm, id) entries.
    body = blob[4:]
    if len(body) % 8:
        return ["unparseable access ACL"]
    grants: list[str] = []
    for tag, perm, ident in struct.iter_unpack("<HHI", body):
        if perm & _ACL_WRITE and tag in (_ACL_USER, _ACL_GROUP):
            grants.append(f"{'user' if tag == _ACL_USER else 'group'}:{ident}")
    return grants


def _inherited_sockets() -> list[dict]:
    """Sockets open in this process, read from /proc/self/fd."""
    found: list[dict] = []
    try:
        entries = list(Path("/proc/self/fd").iterdir())
    except OSError:
        return found
    for entry in entries:
        try:
            target = os.readlink(entry)
        except OSError:
            continue
        if target.startswith("socket:"):
            found.append({"fd": int(entry.name), "target": target})
    return found


def _ancestor_chain(path: Path) -> list[tuple[Path, Path]]:
    """(directory, child) pairs from the path's parent up to the filesystem root."""
    pairs: list[tuple[Path, Path]] = []
    child, parent = path, path.parent
    while True:
        if parent.is_dir():
            pairs.append((parent, child))
        if parent == parent.parent:
            return pairs
        child, parent = parent, parent.parent


def _can_replace_entry(directory: Path, child: Path, uid: int) -> bool:
    """Whether `uid` can unlink or rename `child` out of `directory`."""
    if not child.exists() or not _access(directory, os.W_OK | os.X_OK):
        return False
    dir_stat = directory.stat()
    if not dir_stat.st_mode & stat.S_ISVTX:
        return True
    return uid in (dir_stat.st_uid, child.stat().st_uid)


def _protected_parent_problem(directory: Path, uid: int) -> str | None:
    """Why a directory above an owner-protected path is not owner-safe, if it is not."""
    dir_stat = directory.stat()
    if dir_stat.st_uid not in (0, uid):
        return f"owned by uid {dir_stat.st_uid}"
    if dir_stat.st_mode & _PROTECTED_WRITE_BITS and not dir_stat.st_mode & stat.S_ISVTX:
        return (
            "group- or world-writable without the sticky bit "
            f"(mode {stat.S_IMODE(dir_stat.st_mode):04o})"
        )
    return None


def _role_path_row(key: str, requirement: str, path: Path, workspace: Path) -> dict:
    try:
        rel = _rel(path, workspace)
    except AcceptanceError:
        rel = str(path)
    row: dict = {
        "key": key,
        "requirement": requirement,
        "path": rel,
        "state": _writable_state(path),
    }
    if path.exists():
        st = path.stat()
        row.update(
            owner_uid=st.st_uid,
            group_gid=st.st_gid,
            mode=f"{stat.S_IMODE(st.st_mode):04o}",
            acl_write=_acl_write_grants(path),
        )
    return row


def _role_profile(
    role: str,
    *,
    workspace: Path,
    targets: dict[str, list[Path]],
    lane_active: bool,
    separation_mode: str,
    registrations: list[dict],
    signing_key: Path | None,
    findings: list[dict],
) -> dict:
    """Evaluate one role's profile; its findings are appended to `findings`."""
    uid = _effective_uid()
    profile = ROLE_PROFILES[role]
    role_findings: list[dict] = []
    rows: dict[str, list[dict]] = {"must_write": [], "must_not_write": []}
    owner_dirs_checked: set[Path] = set()

    def flag(code: str, message: str, **detail) -> None:
        role_findings.append({"code": code, "role": role, "message": message, **detail})

    if uid == 0:
        flag(
            "role-root",
            f"the {role} role runs as root (uid 0); root reads and writes every path, so no "
            "role separation holds for this account",
        )
    # Registered-agent author and verifier share the account that runs the doctor, so
    # the OS write set is not separable there; their profile checks the registrations,
    # the signing key and the inherited fds instead.
    os_level = role == ROLE_OWNER or separation_mode == SEPARATION_OS_USER
    for requirement in (("must_write", "must_not_write") if os_level else ()):
        if requirement == "must_write" and role == ROLE_VERIFIER and not lane_active:
            continue
        for key in profile[requirement]:
            for path in targets.get(key, []):
                row = _role_path_row(key, requirement, path, workspace)
                rows[requirement].append(row)
                rel = row["path"]
                if requirement == "must_write":
                    if row["state"] in ("not-writable", "absent"):
                        flag(
                            "role-must-write-missing",
                            f"the {role} role cannot write {rel} ({key}), which its profile "
                            "requires; fix ownership or the write set before relying on this role",
                            path=rel,
                        )
                    if role == ROLE_OWNER:
                        _owner_checks(row, path, uid, flag, owner_dirs_checked)
                    continue
                if row["state"] in ("writable", "creatable"):
                    flag(
                        "role-write-forbidden",
                        f"the {role} role can write {rel} ({key}); that path belongs to another "
                        "role and must not be writable by it",
                        path=rel,
                    )
                if row.get("owner_uid") == uid:
                    flag(
                        "role-owns-protected",
                        f"{rel} ({key}) is owned by the {role} role's uid {uid}, so the role can "
                        "change its mode and contents",
                        path=rel,
                    )
                for directory, child in _ancestor_chain(path):
                    if _can_replace_entry(directory, child, uid):
                        flag(
                            "role-replaceable-ancestor",
                            f"the {role} role can rename or unlink {rel} ({key}) through "
                            f"{directory}, so it can replace the file without writing it",
                            path=rel,
                            directory=str(directory),
                        )

    if role != ROLE_OWNER:
        for sock in _inherited_sockets():
            flag(
                "inherited-socket",
                f"the {role} role holds fd {sock['fd']} open ({sock['target']}); a socket it can "
                "use may reach the human's ssh-agent or a signing service. Close it before the "
                "agent starts",
                fd=sock["fd"],
                target=sock["target"],
            )
        if signing_key is None and separation_mode == SEPARATION_REGISTERED_AGENT:
            flag(
                "role-signing-key-undeclared",
                f"{POLICY_SIGNING_KEY_ENV} is unset, so doctor cannot show that the {role} role "
                "cannot read the policy signing key; declare the key path",
            )
        if signing_key is not None and signing_key.exists() and _access(signing_key, os.R_OK):
            flag(
                "signing-key-reachable",
                f"the policy signing key {signing_key} is readable by the {role} role; an agent "
                "holding it can sign its own policy",
                path=str(signing_key),
            )
    if lane_active and separation_mode == SEPARATION_REGISTERED_AGENT:
        by_role = {
            agent_role: [row for row in registrations if row.get("role") == agent_role]
            for agent_role in AGENT_ROLES
        }
        for agent_role in AGENT_ROLES:
            if not by_role[agent_role]:
                flag(
                    "role-registration-missing",
                    f"no {agent_role} is registered in {AGENT_REGISTRATIONS_REL}; the "
                    "registered-agent lane needs a registration for each agent role",
                    agent_role=agent_role,
                )
        for author_row in by_role[ROLE_AUTHOR]:
            for verifier_row in by_role[ROLE_VERIFIER]:
                if author_row.get("identity") == verifier_row.get("identity") or (
                    author_row.get("run_id") == verifier_row.get("run_id")
                ):
                    flag(
                        "role-registration-not-distinct",
                        "the author and verifier registrations share an identity or run id; "
                        "one agent cannot hold both roles",
                    )

    findings.extend(role_findings)
    return {
        "name": role,
        "separation_mode": separation_mode,
        "lane": "verifier-agent" if lane_active else "human-required",
        "checks": "os-accounts" if os_level else "registered-agent",
        "effective_uid": uid,
        "must_write": rows["must_write"],
        "must_not_write": rows["must_not_write"],
        "host_integrity": {"proven": False, "note": HOST_INTEGRITY_NOTE},
        "ok": not role_findings,
    }


def _owner_checks(row: dict, path: Path, uid: int, flag, owner_dirs_checked: set[Path]) -> None:
    """The owner profile: owner-owned files and their parents must not be shared."""
    rel = row["path"]
    if "owner_uid" in row:
        if row["owner_uid"] != uid:
            flag(
                "role-owner-mismatch",
                f"{rel} ({row['key']}) is owned by uid {row['owner_uid']}, not by the owner's uid "
                f"{uid}; the owner cannot vouch for a file another account owns",
                path=rel,
            )
        if int(row["mode"], 8) & _PROTECTED_WRITE_BITS:
            flag(
                "role-protected-mode",
                f"{rel} ({row['key']}) is group- or world-writable (mode {row['mode']})",
                path=rel,
            )
        if row["acl_write"]:
            flag(
                "role-protected-mode",
                f"{rel} ({row['key']}) has a named write ACL entry: {', '.join(row['acl_write'])}",
                path=rel,
            )
    for directory, _child in _ancestor_chain(path):
        if directory in owner_dirs_checked:
            continue
        owner_dirs_checked.add(directory)
        problem = _protected_parent_problem(directory, uid)
        if problem is not None:
            flag(
                "role-protected-parent",
                f"{directory} above {rel} is {problem}; another account can replace the owner's "
                "files through it",
                path=str(directory),
            )


def acceptance_doctor(
    workspace: Path,
    descriptor: dict,
    descriptor_path: Path,
    *,
    policy_path: Path | None = None,
    strict: bool = False,
    role: str | None = None,
) -> dict:
    """Report the OS-separation preconditions for agent-run acceptance.

    Chainlink #285. `ligature doctor acceptance` is the deployment check that
    the rest of the feature assumes:

    * the policy, descriptor and acceptance ledgers are not writable by the
      agent that runs verify-stage/approve-stage (otherwise the agent can
      rewrite the policy or forge the audit rows);
    * no verification record was made by the same OS user as its author;
    * `SSH_AUTH_SOCK` is not visible to the agent (otherwise it can ask the
      human's ssh-agent to sign a policy);
    * ssh-keygen is installed (the feature fails closed without it).

    The report is data; `strict` only decides the caller's exit code. A
    workspace with no policy is reported as the safe human-required default.

    `role` (author, verifier or owner) adds the Chainlink #303 role profile:
    the paths that role must write, the paths it must not write, own, or be
    able to replace, and the process-level exposures it can see. In role mode
    the generic `writable` findings are replaced by the role findings.
    """
    policy = policy_path or (workspace / DEFAULT_POLICY_REL)
    entries: list[tuple[str, str, Path]] = [
        ("policy", "the signed acceptance policy", policy),
        ("descriptor", "the user-owned project descriptor", descriptor_path),
        (
            "policy-ledger",
            "the acceptance-policy hash/signature ledger",
            workspace / POLICY_LEDGER_REL,
        ),
        (
            "approval-ledger",
            "the acceptance approval audit ledger",
            workspace / APPROVAL_LEDGER_REL,
        ),
        (
            "spot-check-ledger",
            "the human spot-check audit ledger",
            workspace / SPOT_CHECK_LEDGER_REL,
        ),
        (
            "sampling-ledger",
            "the commit-reveal sampling ledger",
            workspace / SAMPLING_LEDGER_REL,
        ),
        (
            "grant-ledger",
            "the protected-write grant ledger",
            workspace / write_authorization.GRANT_LEDGER_REL,
        ),
        (
            "verification-records",
            "the verification-record directory",
            workspace / VERIFICATION_DIR_REL,
        ),
    ]
    files: list[dict] = []
    findings: list[dict] = []
    targets: dict[str, list[Path]] = {key: [path] for key, _description, path in entries}
    for key, _description, path in entries:
        if key.endswith("-ledger"):
            targets[f"{key}-lock"] = [ledger_lock_path(path)]
    for key, description, path in entries:
        state = _writable_state(path)
        try:
            rel = _rel(path, workspace)
        except AcceptanceError:
            rel = str(path)
        files.append(
            {"role": key, "description": description, "path": rel, "state": state}
        )
        if state == "writable" or (key != "policy" and state == "creatable"):
            findings.append(
                {
                    "code": "writable",
                    "role": key,
                    "path": rel,
                    "message": (
                        f"{description} at {rel} is {state} by the account running "
                        "Ligature; move it outside the agent's write set before relying on "
                        "verifier-agent approval"
                    ),
                }
            )

    # Chainlink #288: the signer-list anchor is the descriptor's trust root.
    # Report a missing, malformed or stale anchor here, so an operator sees
    # the deployment gap before a signature is refused at load time.
    try:
        policy_rel = _rel(policy, workspace)
    except AcceptanceError:
        policy_rel = str(policy)
    try:
        descriptor_rel = _rel(descriptor_path, workspace)
    except AcceptanceError:
        descriptor_rel = str(descriptor_path)
    anchor: str | None = None
    anchor_state = "anchored"
    try:
        anchor = _policy_anchor_config(descriptor)
    except AcceptanceError as exc:
        anchor_state = "malformed"
        findings.append(
            {
                "code": "malformed-signers-anchor",
                "field": f"write_set.{POLICY_SIGNERS_ANCHOR_FIELD}",
                "path": descriptor_rel,
                "message": str(exc),
            }
        )
    else:
        if anchor is None:
            anchor_state = "missing"
            findings.append(
                {
                    "code": "missing-signers-anchor",
                    "field": f"write_set.{POLICY_SIGNERS_ANCHOR_FIELD}",
                    "path": descriptor_rel,
                    "message": (
                        f"project-descriptor.json does not declare write_set."
                        f"{POLICY_SIGNERS_ANCHOR_FIELD}: a signed policy row cannot be anchored "
                        "to a human-owned signer list, so verifier-agent acceptance cannot be used"
                    ),
                }
            )
        else:
            ledger_entries, _ledger_problems, _legacy_lines = read_policy_ledger(workspace)
            relevant = [
                entry for entry in ledger_entries if entry.get("policy_path") == policy_rel
            ]
            if relevant:
                row_anchor = relevant[-1].get("allowed_signers_sha256")
                if row_anchor != anchor:
                    anchor_state = "mismatched"
                    findings.append(
                        {
                            "code": "mismatched-signers-anchor",
                            "field": f"write_set.{POLICY_SIGNERS_ANCHOR_FIELD}",
                            "path": descriptor_rel,
                            "expected": anchor,
                            "row": row_anchor,
                            "message": (
                                f"the latest signed policy row's allowed_signers hash "
                                f"({row_anchor}) does not match {descriptor_rel} write_set."
                                f"{POLICY_SIGNERS_ANCHOR_FIELD} ({anchor}); the row is not "
                                "authority until it is re-signed against the anchored key set"
                            ),
                        }
                    )

    # Chainlink #306: load the policy and registration ledger best-effort so
    # the doctor can report the separation mode, actor registrations, and
    # unregistered/role-mismatched records.
    try:
        loaded_policy = load_policy(
            workspace,
            descriptor,
            policy_path=policy if policy.exists() else None,
        )
    except AcceptanceError:
        loaded_policy = None
    separation_mode = (
        loaded_policy.separation if loaded_policy is not None else SEPARATION_OS_USER
    )
    registrations, registration_problems = read_agent_registrations(workspace)
    records, problems = read_verification_records(workspace)
    same_user_runs: list[dict] = []
    legacy_records: list[dict] = []
    unregistered_records: list[dict] = []
    role_mismatched_records: list[dict] = []
    identity_conflict_records: list[dict] = []
    registration_record_failures: list[dict] = []
    for record in records:
        author = record.get("author") or {}
        verifier = record.get("verifier") or {}
        if not has_os_evidence(record):
            legacy_records.append(
                {
                    "verification_id": record.get("verification_id"),
                    "artifact": (record.get("artifact") or {}).get("path"),
                }
            )
            continue
        if (
            separation_mode != SEPARATION_REGISTERED_AGENT
            and same_os_user(author, verifier)
        ):
            same_user_runs.append(
                {
                    "verification_id": record.get("verification_id"),
                    "artifact": (record.get("artifact") or {}).get("path"),
                    "uid": author.get("uid"),
                    "username": author.get("username"),
                }
            )
    for run in legacy_records:
        findings.append(
            {
                "code": "legacy-verification",
                "verification_id": run["verification_id"],
                "path": run["artifact"],
                "message": (
                    f"verification {run['verification_id']} for {run['artifact']} predates the "
                    "OS-separation uid evidence; it is skipped, not authority, and must be "
                    "re-made by `ligature verify-stage`"
                ),
            }
        )
    for run in same_user_runs:
        findings.append(
            {
                "code": "same-user-verification",
                "verification_id": run["verification_id"],
                "path": run["artifact"],
                "message": (
                    f"verification {run['verification_id']} for {run['artifact']} ran as uid "
                    f"{run['uid']} ({run['username']!r}), the same OS user as its author; "
                    "approve-stage will refuse it until the verifier runs as a different user"
                ),
            }
        )
    for problem in problems:
        findings.append(
            {
                "code": "unusable-verification-record",
                "message": problem,
            }
        )
    for problem in registration_problems:
        findings.append(
            {
                "code": "unusable-agent-registration",
                "message": problem,
            }
        )
    if separation_mode == SEPARATION_REGISTERED_AGENT and not registration_problems:
        for record in records:
            failure = registered_agent_separation_error(
                record.get("author") or {},
                record.get("verifier") or {},
                policy=loaded_policy,
                descriptor=descriptor,
                record_logged_at=record.get("logged_at"),
                workspace=workspace,
                registrations=registrations,
                registration_problems=registration_problems,
            )
            if failure is None:
                continue
            detail = {
                "verification_id": record.get("verification_id"),
                "artifact": (record.get("artifact") or {}).get("path"),
                "code": failure.code,
                "message": str(failure),
            }
            if failure.code == REG_IDENTITY_CONFLICT:
                identity_conflict_records.append(detail)
            elif failure.code in (
                REG_AUTHOR_ROLE_MISMATCH,
                REG_VERIFIER_ROLE_MISMATCH,
            ):
                role_mismatched_records.append(detail)
            elif failure.code in (
                REG_AUTHOR_UNREGISTERED,
                REG_VERIFIER_UNREGISTERED,
            ):
                unregistered_records.append(detail)
            else:
                registration_record_failures.append(detail)
            findings.append(
                {
                    "code": failure.code,
                    "verification_id": record.get("verification_id"),
                    "path": (record.get("artifact") or {}).get("path"),
                    "message": str(failure),
                }
            )
    # Registrations with no matching verification activity (either role).
    activity: set[tuple[str, str, str]] = set()
    for record in records:
        author = record.get("author") or {}
        verifier = record.get("verifier") or {}
        if isinstance(author.get("identity"), str) and isinstance(author.get("run_id"), str):
            activity.add(("author", author["identity"], author["run_id"]))
        if isinstance(verifier.get("identity"), str) and isinstance(verifier.get("run_id"), str):
            activity.add(("verifier", verifier["identity"], verifier["run_id"]))
    without_activity = [
        {
            "registration_id": row.get("registration_id"),
            "role": row.get("role"),
            "identity": row.get("identity"),
            "run_id": row.get("run_id"),
            "registered_at": row.get("registered_at"),
        }
        for row in registrations
        if (row.get("role"), row.get("identity"), row.get("run_id")) not in activity
    ]
    if separation_mode == SEPARATION_REGISTERED_AGENT:
        for row in without_activity:
            findings.append(
                {
                    "code": "registered-agent-without-activity",
                    "registration_id": row["registration_id"],
                    "role": row["role"],
                    "identity": row["identity"],
                    "run_id": row["run_id"],
                    "message": (
                        f"{row['role']} registration {row['registration_id']} for "
                        f"{row['identity']!r} run {row['run_id']!r} has no matching verification "
                        "record activity"
                    ),
                }
            )

    ssh_auth_sock = os.environ.get("SSH_AUTH_SOCK")
    if ssh_auth_sock:
        findings.append(
            {
                "code": "ssh-auth-sock",
                "message": (
                    "SSH_AUTH_SOCK is visible to the account running Ligature "
                    f"({ssh_auth_sock!r}); an agent with this environment can ask the "
                    "human's ssh-agent to sign a policy, so clear it for agent runs"
                ),
            }
        )

    ssh_keygen = ssh_keygen_path()
    if ssh_keygen is None:
        findings.append(
            {
                "code": "ssh-keygen-missing",
                "message": (
                    "ssh-keygen is not on PATH; policy signing and verification fail closed, "
                    "so verifier-agent approval cannot be used"
                ),
            }
        )

    # Chainlink #293 nit: the doctor must report a policy whose latest signed
    # human event is a revocation. The best-effort load happened above so the
    # separation mode could be evaluated with the same policy.
    policy_state: dict | None = None
    if loaded_policy is not None:
        policy_state = {
            "path": loaded_policy.rel_path,
            "sha256": loaded_policy.sha256,
            "event_sha256": loaded_policy.event_hash,
            "revoked": loaded_policy.revoked,
            "revoked_at": loaded_policy.revoked_at,
            "separation": loaded_policy.separation,
        }
        if loaded_policy.revoked:
            findings.append(
                {
                    "code": "revoked-policy",
                    "path": loaded_policy.rel_path,
                    "revoked_at": loaded_policy.revoked_at,
                    "message": (
                        f"acceptance policy {loaded_policy.rel_path} is revoked ("
                        f"{loaded_policy.revocation_reason!r} at {loaded_policy.revoked_at}); "
                        "every artifact is human-required and no verifier-agent grant is backed "
                        "until a fresh signed acceptance re-activates the path"
                    ),
                }
            )

    role_block: dict | None = None
    if role is not None:
        signers_env = os.environ.get(POLICY_ALLOWED_SIGNERS_ENV)
        if signers_env:
            targets["signers"] = [Path(os.path.abspath(signers_env))]
        targets[DRAFT_ROLE_KEY] = [
            workspace / crate["specs_search_root"]
            for crate in descriptor.get("crates", [])
            if isinstance(crate, dict) and isinstance(crate.get("specs_search_root"), str)
        ]
        signing_key_env = os.environ.get(POLICY_SIGNING_KEY_ENV)
        role_block = _role_profile(
            role,
            workspace=workspace,
            targets=targets,
            lane_active=(
                loaded_policy is not None and loaded_policy.signed and not loaded_policy.revoked
            ),
            separation_mode=separation_mode,
            registrations=registrations,
            signing_key=Path(os.path.abspath(signing_key_env)) if signing_key_env else None,
            findings=findings,
        )
        # The generic `writable` rule still reports every ledger this account can
        # write unless this role is the one required to write it. In registered-agent
        # mode all roles share one account, so the OS write set is not separable and
        # the role profile replaces the rule there (documented in acceptance-policy.md).
        required = {row["key"] for row in role_block["must_write"]}
        registered = separation_mode == SEPARATION_REGISTERED_AGENT
        findings[:] = [
            finding
            for finding in findings
            if finding["code"] != "writable" or not (registered or finding["role"] in required)
        ]

    report = {
        "kind": "ligature.acceptance-doctor",
        "schema_version": SCHEMA_VERSION,
        "strict": strict,
        "effective_identity": current_os_identity(),
        "ssh_keygen": ssh_keygen,
        "signature_namespace": POLICY_SIGNATURE_NAMESPACE,
        "ssh_auth_sock": ssh_auth_sock,
        "signing_key_exposure": {
            "ssh_auth_sock": ssh_auth_sock,
            "exposed": bool(ssh_auth_sock),
            "note": (
                "SSH_AUTH_SOCK is visible: an agent in this account can ask the human's "
                "ssh-agent to sign policy/spot-check rows. Use a passphrase-protected key, "
                "ssh-agent confirmation, or a hardware token, and clear SSH_AUTH_SOCK for agent runs"
            ),
        },
        "separation_mode": separation_mode,
        "separation_mode_note": (
            "(self-declared, not tamper-resistant): an agent in the same account can forge a "
            "registration; this provides process discipline, an audit trail, accident prevention "
            "and detection of unregistered actors, not protection against a hostile agent"
            if separation_mode == SEPARATION_REGISTERED_AGENT
            else "(hardened): author and verifier must be different OS users"
        ),
        "policy_state": policy_state,
        "registrations": {
            "path": AGENT_REGISTRATIONS_REL,
            "checked": len(registrations),
            "records": [
                {
                    "registration_id": row.get("registration_id"),
                    "role": row.get("role"),
                    "identity": row.get("identity"),
                    "run_id": row.get("run_id"),
                    "registered_at": row.get("registered_at"),
                }
                for row in registrations
            ],
            "problems": list(registration_problems),
            "unregistered": unregistered_records,
            "role_mismatched": role_mismatched_records,
            "identity_conflicts": identity_conflict_records,
            "record_failures": registration_record_failures,
            "without_activity": without_activity,
        },
        "signers_anchor": {
            "field": f"write_set.{POLICY_SIGNERS_ANCHOR_FIELD}",
            "policy": policy_rel,
            "state": anchor_state,
            "sha256": anchor,
        },
        "files": files,
        "verification": {
            "checked": len(records),
            "same_user": same_user_runs,
            "legacy": legacy_records,
            "problems": list(problems),
        },
        "findings": findings,
        "ok": not findings,
    }
    if role_block is not None:
        report["role"] = role_block
    return report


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
        + "".join(
            f': "${{{name}:?set {name} to your human identity}}"\n'
            if name == "REVIEWER"
            else f': "${{{name}:?set {name} to the human-owned file path}}"\n'
            for name in ("REVIEWER", "POLICY_SIGNING_KEY", "POLICY_ALLOWED_SIGNERS")
            if f"${name}" in command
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
