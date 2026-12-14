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

import enum
import errno
import hashlib
import json
import os
import re
import shlex
import shutil
import stat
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
SPOT_CHECK_LEDGER_REL = "ci/results/acceptance_spot_checks.jsonl"
VERIFICATION_DIR_REL = "ci/results/verifications"
PENDING_DIR_REL = "ci/results/pending_human_steps"

POLICY_KIND = "ligature.acceptance-policy"
POLICY_REVOCATION_KIND = "ligature.acceptance-policy-revocation"
APPROVAL_KIND = "ligature.acceptance-approval"
SPOT_CHECK_KIND = "ligature.acceptance-spot-check"
RECORD_KIND = "ligature.verification-record"
SCHEMA_VERSION = "1.0"

#: The policy ledger row schema. `1.0` is the chainlink #283/#284 hash-pin
#: row: it was only an acceptance hash computed by the same process that
#: wrote it, so anyone who could write the ledger could mint one. Chainlink
#: #285 replaces it with a real `ssh-keygen -Y` signature row; old `1.0`
#: rows are recognised, ignored and reported as needing a re-sign, never
#: honored.
POLICY_LEDGER_SCHEMA_VERSION = "1.1"
LEGACY_POLICY_LEDGER_SCHEMA_VERSION = "1.0"

#: Chainlink #291: the ledger also holds two other event kinds. They are not
#: policy acceptances and never grant authority by themselves. A revocation is
#: a human-signed withdrawal of one policy pin; a spot-check row is one human's
#: confirm/reject decision over a deterministically sampled agent approval.
POLICY_REVOCATION_SCHEMA_VERSION = "1.0"
SPOT_CHECK_SCHEMA_VERSION = "1.0"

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


class SeparationFailure(str):
    """A refusal message that also carries its structured `code`.

    It is a `str` so existing callers that embedded the reason in a report or
    passed it to `write_pending_step(reason=...)` keep working unchanged,
    while `_find_verification()`/`approve-stage` can branch on `.code`.
    """

    def __new__(cls, code: str, message: str):
        failure = super().__new__(cls, message)
        failure.code = code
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
# SSH policy signatures
# ---------------------------------------------------------------------------
#: The fields the human's SSH key signs. Everything that decides who signed
#: the policy and exactly which bytes they signed is here; `logged_at` and
#: the self-hash are deliberately outside the payload.
_POLICY_SIGNED_FIELDS = (
    "kind",
    "schema_version",
    "policy_path",
    "policy_sha256",
    "policy_id",
    "policy_version",
    "reviewer",
    "reviewed_at",
    "signer",
    "signature_namespace",
    "allowed_signers_sha256",
)

#: The full row that `acceptance_hash` covers. It adds the signature and
#: the pinned allowed_signers content, so editing either in place is visible
#: even before ssh-keygen runs.
_POLICY_ROW_FIELDS = (
    *_POLICY_SIGNED_FIELDS,
    "allowed_signers",
    "signature",
)

#: Chainlink #291: a revocation row is a new, signed ledger event. It reuses
#: the same `ligature-policy` namespace and the same pinned allowed_signers
#: content/anchor rules as a policy acceptance, but it has its own binding
#: (the policy bytes it withdraws, the human, the date and a required reason).
#: It deliberately does not reuse `_POLICY_SIGNED_FIELDS`: adding fields there
#: would change the payload every existing policy signature covers.
_POLICY_REVOCATION_SIGNED_FIELDS = (
    "kind",
    "schema_version",
    "policy_path",
    "policy_sha256",
    "policy_id",
    "policy_version",
    "reviewer",
    "revoked_at",
    "reason",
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
    """Self-hash over the revocation row (logged_at/revocation_hash excluded)."""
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
) -> str:
    """Produce the armored SSH signature over `payload`.

    Exactly one of `signing_key` (sign now) and `signature_path` (use a
    signature made elsewhere) is accepted. The signer supplies the human's
    own key; Ligature never stores or invents one.
    """
    if (signing_key is None) == (signature_path is None):
        raise AcceptanceError(
            "signing an acceptance policy requires exactly one of --signing-key "
            "(sign now with ssh-keygen) or --signature (a pre-made ssh-keygen -Y "
            "signature), because the hash row alone is not authority"
        )
    if signature_path is not None:
        try:
            signature = signature_path.read_text()
        except OSError as exc:
            raise AcceptanceError(f"cannot read the policy signature {signature_path}: {exc}") from exc
        if "BEGIN SSH SIGNATURE" not in signature:
            raise AcceptanceError(
                f"{signature_path} does not contain an armored SSH signature "
                "(expected a `-----BEGIN SSH SIGNATURE-----` block)"
            )
        return signature
    with tempfile.TemporaryDirectory(prefix="ligature-policy-sign-") as raw:
        payload_path = Path(raw) / "policy-row"
        payload_path.write_bytes(payload)
        result = _run_ssh_keygen(
            [
                "-Y",
                "sign",
                "-f",
                str(signing_key),
                "-n",
                POLICY_SIGNATURE_NAMESPACE,
                str(payload_path),
            ]
        )
        signature_file = Path(str(payload_path) + ".sig")
        if result.returncode != 0 or not signature_file.exists():
            detail = result.stderr.decode("utf-8", "replace").strip() or "no stderr"
            raise AcceptanceError(
                f"ssh-keygen could not sign the acceptance-policy row with {signing_key} "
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


def _verify_policy_row_signature(entry: dict, descriptor: dict | None, payload_fn) -> None:
    """Shared `ssh-keygen -Y verify` check for a signed policy-ledger row.

    Checks, in order: the row names the fixed namespace, its pinned
    allowed_signers content matches its own hash *and* the hash the
    project descriptor anchors, and ssh-keygen accepts `payload_fn(entry)`
    with the named signer. Any failure is an AcceptanceError; there is no
    "hash row only" path. Chainlink #291 reuses this for revocation rows so
    they inherit exactly the same signer-list anchor rules as acceptances.
    """
    for name in ("signer", "signature", "allowed_signers", "allowed_signers_sha256"):
        value = entry.get(name)
        if not isinstance(value, str) or not value.strip():
            raise AcceptanceError(
                f"acceptance-policy row is missing {name}: a hash-pin row without an "
                "ssh-keygen signature is not authority"
            )
    namespace = entry.get("signature_namespace")
    if namespace != POLICY_SIGNATURE_NAMESPACE:
        raise AcceptanceError(
            f"acceptance-policy signature namespace {namespace!r} is not "
            f"{POLICY_SIGNATURE_NAMESPACE!r}; a signature made for another purpose is refused"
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
            "the policy row's allowed_signers hash does not match the trusted anchor in "
            f"project-descriptor.json write_set.{POLICY_SIGNERS_ANCHOR_FIELD} (row "
            f"{entry['allowed_signers_sha256']}, anchor {anchor}); a row that carries its own "
            "signer list is not authority"
        )
    with tempfile.TemporaryDirectory(prefix="ligature-policy-verify-") as raw:
        allowed_path = Path(raw) / "allowed_signers"
        signature_file = Path(raw) / "policy.sig"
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
                POLICY_SIGNATURE_NAMESPACE,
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
            f"the acceptance-policy signature from signer {entry['signer']!r} does not "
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
    #: Chainlink #291: fraction (0..1) of verifier-agent approvals a human has
    #: asked to spot-check. 0 means none; the value only comes from the signed
    #: policy, so an agent cannot lower it without a fresh human signature.
    spot_check_rate: float = 0.0
    #: Set when the latest human event for this policy path is a signed
    #: revocation. A revoked policy keeps its path/id for reporting but has no
    #: rules, so every artifact is human-required (`policy_decision`).
    revoked: bool = False
    revoked_at: str | None = None
    revocation_reason: str | None = None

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
    spot_check_rate_for(document)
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
    """Self-hash over the whole row (excluding `logged_at`/the hash itself).

    This is an integrity check, not authority: a writer who can rewrite the
    row can recompute it. `verify_policy_signature()` is what makes the row
    the human's attestation, and it runs on every load.
    """
    return sha256_text(canonical_json({name: entry.get(name) for name in _POLICY_ROW_FIELDS}))


def policy_ledger_path(workspace: Path) -> Path:
    return workspace / POLICY_LEDGER_REL


def _policy_acceptance_problem(entry: dict, lineno: int, path: Path, version) -> str | None:
    if version != POLICY_LEDGER_SCHEMA_VERSION:
        return (
            f"acceptance-policy ledger {path} line {lineno}: schema_version "
            f"{version!r} is not {POLICY_LEDGER_SCHEMA_VERSION!r}"
        )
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


def _policy_revocation_problem(entry: dict, lineno: int, path: Path) -> str | None:
    version = entry.get("schema_version")
    if version != POLICY_REVOCATION_SCHEMA_VERSION:
        return (
            f"acceptance-policy ledger {path} line {lineno}: revocation schema_version "
            f"{version!r} is not {POLICY_REVOCATION_SCHEMA_VERSION!r}"
        )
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
    """Read every policy-ledger event, in order.

    Returns `(acceptances, revocations, problems, legacy_lines, last_events)`.
    `last_events` maps a policy path to `(line, "acceptance"|"revocation")`,
    the latest human event for that path -- a re-signed policy becomes active
    again, and a signed revocation wins over an older acceptance.

    Chainlink #291: `read_policy_ledger()` remains the acceptance-only view
    used by existing callers; this function also parses revocations so the
    loader and the audit report can see the policy's real state.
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
    last_events: dict[str, tuple[int, str]] = {}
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
            if version == LEGACY_POLICY_LEDGER_SCHEMA_VERSION:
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
            acceptances.append(entry)
            last_events[entry["policy_path"]] = (lineno, "acceptance")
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
            revocations.append(entry)
            last_events[entry["policy_path"]] = (lineno, "revocation")
            continue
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
        {name: value for name, value in entry.items() if name != "_ledger_line"}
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

    content = json.dumps(document, indent=2) + "\n"
    digest = sha256_bytes(content.encode("utf-8"))

    # Chainlink #284: every ledger read/check happens BEFORE the protected
    # file is rewritten. A damaged ledger used to be discovered only after
    # the policy bytes had already changed, leaving an unsigned policy on
    # disk; now a refusal here writes nothing.
    entries, _revocations, problems, _legacy, last_events = read_policy_ledger_events(workspace)
    if problems:
        raise AcceptanceError("; ".join(problems))
    review_binding = {
        "policy_path": rel,
        "policy_sha256": digest,
        "policy_id": document["policy_id"],
        "policy_version": version,
        "reviewer": reviewer,
        "reviewed_at": stamp,
    }
    latest = next((entry for entry in reversed(entries) if entry["policy_path"] == rel), None)
    revoked = last_events.get(rel, (0, ""))[1] == "revocation"
    # Chainlink #291: a re-sign after a signed revocation is the human's way
    # back to an active policy, so the "nothing to re-sign" refusal does not
    # apply when a revocation is the latest event.
    if (
        not print_payload
        and not revoked
        and latest is not None
        and _policy_review_binding(latest) == review_binding
    ):
        # Refuse only when the existing row is genuinely usable. A row whose
        # signature no longer verifies is exactly the case a re-sign must be
        # able to repair.
        try:
            verify_policy_signature(latest, descriptor)
        except AcceptanceError:
            pass
        else:
            raise AcceptanceError(
                f"acceptance policy {rel} is already signed by {reviewer!r} at {stamp} with this exact "
                "content; nothing to re-sign"
            )
    entry = {
        "kind": POLICY_KIND,
        "schema_version": POLICY_LEDGER_SCHEMA_VERSION,
        **review_binding,
        "signer": signer,
        "signature_namespace": POLICY_SIGNATURE_NAMESPACE,
        "allowed_signers": allowed_signers,
        "allowed_signers_sha256": allowed_signers_hash,
        "logged_at": datetime.now(timezone.utc).isoformat(),
    }
    if print_payload:
        # Nothing is written: the caller prints exactly these bytes (without
        # a signature) for an external `ssh-keygen -Y sign`. Chainlink #287.
        return None, entry
    entry["signature"] = sign_policy_payload(
        policy_signature_payload(entry),
        signing_key=signing_key,
        signature_path=signature_path,
    )
    entry["acceptance_hash"] = _policy_hash(entry)
    # The human's actual signature is verified before anything is written.
    # A row that cannot be checked never becomes a policy acceptance.
    verify_policy_signature(entry, descriptor)

    # Validation, the SSH signature and every ledger check passed; only now
    # touch the protected file. If the pin append fails after this point,
    # restore the original bytes so a policy edit never exists without its
    # signature row.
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

    try:
        document = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise AcceptanceError(f"acceptance policy {path} cannot be read as JSON: {exc}") from exc
    if not isinstance(document, dict):
        raise AcceptanceError("acceptance policy must be a JSON object")
    # Only a currently valid signed policy can be revoked. Loading it here also
    # fails closed on an unsigned/edited/revoked policy before a new signed row
    # is ever written.
    current = load_policy(workspace, descriptor, policy_path=path)
    if current.is_default:
        raise AcceptanceError(
            f"acceptance policy {path} is not signed, so there is no human policy pin to revoke"
        )
    if current.revoked:
        raise AcceptanceError(
            f"acceptance policy {rel} is already revoked at {current.revoked_at} by "
            f"{current.revocation_reason or 'an earlier signed revocation'}"
        )
    digest = sha256_file(path)

    stamp = (revoked_at or datetime.now(timezone.utc).date().isoformat()).strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", stamp):
        raise AcceptanceError(f"--revoked-at {stamp!r} must be a YYYY-MM-DD date")
    entry = {
        "kind": POLICY_REVOCATION_KIND,
        "schema_version": POLICY_REVOCATION_SCHEMA_VERSION,
        "policy_path": rel,
        "policy_sha256": digest,
        "policy_id": document["policy_id"],
        "policy_version": document["version"],
        "reviewer": reviewer,
        "revoked_at": stamp,
        "reason": reason,
        "signer": signer,
        "signature_namespace": POLICY_SIGNATURE_NAMESPACE,
        "allowed_signers": allowed_signers,
        "allowed_signers_sha256": allowed_signers_hash,
        "logged_at": datetime.now(timezone.utc).isoformat(),
    }
    if print_payload:
        return None, entry
    entry["signature"] = sign_policy_payload(
        policy_revocation_signature_payload(entry),
        signing_key=signing_key,
        signature_path=signature_path,
    )
    entry["revocation_hash"] = _policy_revocation_hash(entry)
    verify_policy_revocation(entry, descriptor)
    _append_policy_revocation(workspace, entry)
    revoked_policy = Policy(
        path=path,
        rel_path=rel,
        sha256=digest,
        policy_id=document["policy_id"],
        version=document["version"],
        rules={},
        raw=document,
        signed=True,
        default_risk_tier=document.get("default_risk_tier", "high"),
        artifact_risk_tiers=(),
        spot_check_rate=0.0,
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
_POLICY_CACHE: dict[tuple[str, str, str, str, str, str], Policy] = {}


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

    digest = sha256_file(path)
    entries, revocations, problems, legacy, last_events = read_policy_ledger_events(workspace)
    if problems:
        raise AcceptanceError("; ".join(problems))
    latest = next((entry for entry in reversed(entries) if entry["policy_path"] == rel), None)
    if latest is None:
        migration = (
            f" The ledger has {len(legacy)} legacy hash-only row(s) from before ssh-keygen "
            "signing; re-sign to migrate them."
            if legacy
            else ""
        )
        raise AcceptanceError(
            f"acceptance policy {path} exists but has no signed acceptance row with an "
            f"ssh-keygen signature in {policy_ledger_path(workspace)}: an unsigned policy is not "
            f"authority.{migration} Run "
            "`ligature sign-acceptance-policy --reviewer <human> --signing-key <key> "
            "--allowed-signers <file>`"
        )
    if latest["policy_sha256"] != digest:
        raise AcceptanceError(
            f"acceptance policy {path} has changed since it was signed "
            f"(signed {latest['policy_sha256']}, current {digest}): the hash pin no longer matches, "
            "so a policy edit without a fresh human signature is refused. Re-run "
            "`ligature sign-acceptance-policy --reviewer <human> --signing-key <key> "
            "--allowed-signers <file>` after reviewing the change"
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
    anchor = policy_allowed_signers_anchor(descriptor)
    last_line, last_kind = last_events.get(rel, (0, ""))
    cache_key = (
        str(path.resolve()),
        digest,
        anchor,
        latest["acceptance_hash"],
        str(last_line),
        last_kind,
    )
    cached = _POLICY_CACHE.get(cache_key)
    if cached is not None:
        return cached
    verify_policy_signature(latest, descriptor)

    # Chainlink #291: a revocation is the latest human event for this path.
    # The acceptance row above proves the policy was genuinely signed (and the
    # file still matches it); the signed revocation then withdraws that
    # authority. The returned policy keeps path/id/version for reporting but
    # carries no rules, so policy_decision() says human-required everywhere and
    # passing_verification_ids() backs nothing.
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
        revoked_policy = Policy(
            path=path,
            rel_path=rel,
            sha256=digest,
            policy_id=document["policy_id"],
            version=document["version"],
            rules={},
            raw=document,
            signed=True,
            default_risk_tier=document.get("default_risk_tier", "high"),
            artifact_risk_tiers=(),
            spot_check_rate=0.0,
            revoked=True,
            revoked_at=revocation["revoked_at"],
            revocation_reason=revocation["reason"],
        )
        _POLICY_CACHE[cache_key] = revoked_policy
        return revoked_policy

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
# Spot checks (chainlink #291)
# ---------------------------------------------------------------------------
_SPOT_CHECK_BINDING_FIELDS = (
    "verification_id",
    "artifact",
    "policy",
    "decision",
    "review",
)


def _spot_check_binding(record: dict) -> dict:
    return {name: record.get(name) for name in _SPOT_CHECK_BINDING_FIELDS}


def spot_check_hash(record: dict) -> str:
    return sha256_text(canonical_json(_spot_check_binding(record)))


def spot_check_id_for(record: dict) -> str:
    digest = hashlib.sha256(
        canonical_json({"kind": SPOT_CHECK_KIND, **_spot_check_binding(record)}).encode("utf-8")
    ).hexdigest()
    return "SC-" + digest[:16]


def spot_check_ledger_path(workspace: Path) -> Path:
    return workspace / SPOT_CHECK_LEDGER_REL


def spot_check_digest(verification_id: str, policy_sha256: str) -> str:
    """The deterministic sample key for one verification under one policy.

    Chainlink #291: no randomness, no wall clock and no process state. The
    same verification id and policy hash always produce the same digest, so a
    sampled approval cannot be re-rolled by re-running `approve-stage`, and
    the decision is reproducible in an audit on another machine.
    """
    return hashlib.sha256(
        canonical_json(
            {"verification_id": verification_id, "policy_sha256": policy_sha256}
        ).encode("utf-8")
    ).hexdigest()


def spot_check_selected(verification_id: str, policy_sha256: str, rate: float) -> bool:
    """Whether this verification falls in the signed policy's sample.

    `rate` is the signed policy's `spot_check_rate` (0..1). 0 selects nothing,
    1 selects everything, and any other value selects exactly the digests
    below `rate * 2**256`.
    """
    if rate <= 0:
        return False
    if rate >= 1:
        return True
    digest = int(spot_check_digest(verification_id, policy_sha256), 16)
    return digest < int(rate * (1 << 256))


def build_spot_check_record(
    *,
    verification_id: str,
    artifact: dict,
    policy: dict,
    decision: str,
    reviewer: str,
    reviewed_at: str,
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
        "artifact": artifact,
        "policy": policy,
        "decision": decision,
        "review": {"reviewer": reviewer.strip(), "reviewed_at": reviewed_at},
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
    expected = spot_check_hash(record)
    if record.get("spot_check_hash") != expected:
        raise AcceptanceError("spot-check row does not hash to its own binding")
    if record.get("spot_check_id") != spot_check_id_for(record):
        raise AcceptanceError("spot-check id does not match its binding")
    return record


def append_spot_check(workspace: Path, record: dict) -> Path:
    validate_spot_check_record(record)
    path = spot_check_ledger_path(workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as stream:
        stream.write(json.dumps(record, sort_keys=True) + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    return path


def read_spot_checks(workspace: Path) -> tuple[list[dict], list[str]]:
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
        try:
            validate_spot_check_record(entry)
        except AcceptanceError as exc:
            problems.append(f"acceptance spot-check ledger {path} line {lineno}: {exc}")
            continue
        entries.append(entry)
    return entries, problems


def spot_check_decision_for(
    workspace: Path,
    *,
    verification_id: str,
    policy_sha256: str,
    artifact_sha256: str,
) -> dict | None:
    """The latest human spot-check decision for this exact approval input.

    A decision is bound to the verification id, the policy hash and the
    artifact hash; a decision made about different bytes is not reused.

    Chainlink #297: a `reject` is terminal for that binding. Returning the
    latest row would let a later `confirm` (appended by hand, or by a racy
    writer) resurrect evidence a human already rejected, so any reject for
    the exact binding wins regardless of its position in the ledger. A
    malformed ledger fails closed instead of reading as "no decision", which
    would quietly turn a damaged history into a pending or passing approval.
    """
    entries, problems = read_spot_checks(workspace)
    if problems:
        raise AcceptanceError(
            "the acceptance spot-check ledger is corrupt, so no spot-check decision can be "
            "trusted; fix the ledger before relying on it:\n"
            + "\n".join(f"  - {problem}" for problem in problems)
        )
    match = None
    for entry in entries:
        if (
            entry.get("verification_id") == verification_id
            and (entry.get("policy") or {}).get("sha256") == policy_sha256
            and (entry.get("artifact") or {}).get("sha256") == artifact_sha256
        ):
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
) -> dict:
    """Record a human's confirm/reject over one sampled approval.

    Chainlink #291. This is a human-only act: a declared verifier-agent or
    supervisor identity is refused. The row is an audit record, not a signed
    authority row; a reject also puts every approval/grant under the policy
    hash on the audit report's re-review list.
    """
    if not isinstance(reviewer, str) or not reviewer.strip():
        raise AcceptanceError("spot-check-approval requires a non-empty --reviewer")
    reviewer = reviewer.strip()
    declared_automation = _declared_exception_identities(descriptor)
    if reviewer in declared_automation:
        raise AcceptanceError(
            f"--reviewer {reviewer!r} is declared as an automation identity "
            "(write_set.authorized_verifiers/authorized_supervisors); a spot-check is a human "
            "decision and cannot be performed by an agent identity"
        )
    if decision not in ("confirm", "reject"):
        raise AcceptanceError(
            f"--decision {decision!r} is not `confirm` or `reject`"
        )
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
    if not policy.get("sha256") or not policy.get("path"):
        raise AcceptanceError(
            f"verification record {verification_id} pinned no signed acceptance policy; there is "
            "no policy approval to spot-check"
        )
    stamp = (reviewed_at or datetime.now(timezone.utc).date().isoformat()).strip()
    spot = build_spot_check_record(
        verification_id=verification_id,
        artifact=dict(record.get("artifact") or {}),
        policy={
            "path": policy.get("path"),
            "sha256": policy.get("sha256"),
            "policy_id": policy.get("policy_id"),
            "version": policy.get("version"),
        },
        decision=decision,
        reviewer=reviewer,
        reviewed_at=stamp,
    )
    # Chainlink #297: a rejection is terminal for its exact binding, so a
    # later confirm is refused here rather than relying only on the read path
    # (which independently gives a reject priority). A malformed ledger also
    # refuses, because a new row cannot make a damaged history trustworthy.
    existing, problems = read_spot_checks(workspace)
    if problems:
        raise AcceptanceError(
            "the acceptance spot-check ledger is corrupt, so a new spot-check decision cannot "
            "be recorded against it; fix the ledger first:\n"
            + "\n".join(f"  - {problem}" for problem in problems)
        )
    if decision == "confirm":
        binding = (
            verification_id,
            spot["policy"]["sha256"],
            spot["artifact"]["sha256"],
        )
        for row in existing:
            if row.get("decision") != "reject":
                continue
            if (
                row.get("verification_id"),
                (row.get("policy") or {}).get("sha256"),
                (row.get("artifact") or {}).get("sha256"),
            ) == binding:
                raise AcceptanceError(
                    f"verification record {verification_id} was rejected by a human spot check "
                    "for this exact artifact and policy; a rejection is terminal and a later "
                    "confirm cannot override it -- obtain a fresh verification or human "
                    "adjudication"
                )
    append_spot_check(workspace, spot)
    return spot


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
    spot_checks, spot_problems = read_spot_checks(workspace)
    problems = list(problems) + list(spot_problems)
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
        if row.get("decision") == "reject" and (row.get("policy") or {}).get("sha256")
    }
    re_review_shas = set(revoked_by_sha) | rejected_shas

    approvals_report: list[dict] = []
    re_review_required: list[dict] = []
    for row in approvals:
        policy = row.get("policy") or {}
        artifact = row.get("artifact") or {}
        verification = row.get("verification_record") or {}
        policy_sha = policy.get("sha256")
        # The verification id already binds the exact staged draft; the
        # approval row's artifact hash is the promoted target's bytes (the
        # approved write adds the review block), so comparing it here would
        # never match the spot-check row's draft hash.
        decisions = [
            decision
            for decision in spot_checks
            if decision.get("verification_id") == verification.get("id")
            and (decision.get("policy") or {}).get("sha256") == policy_sha
        ]
        decision = decisions[-1]["decision"] if decisions else None
        sampled: bool | None = None
        if (
            current_policy is not None
            and not current_policy.is_default
            and current_policy.sha256 == policy_sha
            and not current_policy.revoked
        ):
            sampled = spot_check_selected(
                verification.get("id") or "",
                policy_sha or "",
                current_policy.spot_check_rate,
            )
        re_review = policy_sha in re_review_shas or decision == "reject"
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
            "policy_sha256": policy_sha,
            "policy_path": policy.get("path"),
            "grant_id": row.get("grant_id"),
            "spot_check": (
                "confirmed"
                if decision == "confirm"
                else "rejected"
                if decision == "reject"
                else "not-sampled"
            ),
            "sampled": sampled,
            "policy_revoked": policy_sha in revoked_by_sha,
            "re_review_required": re_review,
            "review": row.get("review"),
        }
        approvals_report.append(entry)
        if re_review:
            re_review_required.append(
                {"kind": "approval", "id": row.get("approval_id"), "policy_sha256": policy_sha}
            )

    verification_records, verification_problems = read_verification_records(workspace)
    problems.extend(verification_problems)
    policy_sha_by_verification = {
        record.get("verification_id"): (record.get("policy") or {}).get("sha256")
        for record in verification_records
    }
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
        "policy": (
            {
                "path": current_policy.rel_path,
                "sha256": current_policy.sha256,
                "policy_id": current_policy.policy_id,
                "version": current_policy.version,
                "revoked": current_policy.revoked,
                "spot_check_rate": current_policy.spot_check_rate,
            }
            if current_policy is not None and not current_policy.is_default
            else None
        ),
        "policy_problem": current_policy_problem,
        "approvals": approvals_report,
        "grants": grants_report,
        "spot_checks": spot_checks,
        "revocations": revocations_report,
        "re_review_policies": sorted(sha for sha in re_review_shas if sha),
        "re_review_required": re_review_required,
        "problems": problems,
        "ok": not problems,
    }


# ---------------------------------------------------------------------------
# Deployment doctor (chainlink #285)
# ---------------------------------------------------------------------------
def _writable_state(path: Path) -> str:
    """`writable`, `not-writable`, `creatable` or `absent` for one path."""
    exists = path.exists()
    if exists:
        flags = os.W_OK
        try:
            writable = os.access(path, flags, effective_ids=True)
        except TypeError:  # pragma: no cover -- platform without effective_ids
            writable = os.access(path, flags)
        return "writable" if writable else "not-writable"
    parent = path.parent
    while not parent.exists() and parent != parent.parent:
        parent = parent.parent
    if parent.exists():
        try:
            creatable = os.access(parent, os.W_OK, effective_ids=True)
        except TypeError:  # pragma: no cover
            creatable = os.access(parent, os.W_OK)
        return "creatable" if creatable else "absent"
    return "absent"


def acceptance_doctor(
    workspace: Path,
    descriptor: dict,
    descriptor_path: Path,
    *,
    policy_path: Path | None = None,
    strict: bool = False,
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
    for role, description, path in entries:
        state = _writable_state(path)
        try:
            rel = _rel(path, workspace)
        except AcceptanceError:
            rel = str(path)
        files.append(
            {"role": role, "description": description, "path": rel, "state": state}
        )
        if state == "writable" or (role != "policy" and state == "creatable"):
            findings.append(
                {
                    "code": "writable",
                    "role": role,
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

    records, problems = read_verification_records(workspace)
    same_user_runs: list[dict] = []
    legacy_records: list[dict] = []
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
        if same_os_user(author, verifier):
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

    return {
        "kind": "ligature.acceptance-doctor",
        "schema_version": SCHEMA_VERSION,
        "strict": strict,
        "effective_identity": current_os_identity(),
        "ssh_keygen": ssh_keygen,
        "signature_namespace": POLICY_SIGNATURE_NAMESPACE,
        "ssh_auth_sock": ssh_auth_sock,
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
