# Agent-run stage acceptance — trust model and policy (v1.0)

Chainlink #283. This document is the design record for the acceptance
policy, the verification record, the verifier-agent identity, and the
two-key approval path. The code in `scripts/acceptance_policy.py` implements
the slices named in [§8](#8-what-this-slice-implements-and-what-it-defers).
Nothing here changes the existing human checkpoints: with no acceptance
policy present, every artifact stays `human-required` and `approve` behaves
exactly as it did before this feature.

## 1. Why this exists

Every Stage 0/3 artifact currently ends in a human-typed step:
`authorize-write --issuer-kind human` (the draft grant and the canonical
grant), `approve --reviewer`, `decide-callsites`, `record-ruling` and
`accept-promotion`. A stage with 42 artifacts therefore means 126 human
keystrokes. The operator ran those steps by hand to learn and confirm the
process. The intended end state is agent-run *verification*, with the human
setting policy once and handling exceptions.

The design rule that must not move: **the authoring agent never approves
its own work**. Ligature already refuses an LLM's own recommendation as
authority (`review_checkpoint.approve` requires a named reviewer and a
recorded audit event; `accept-promotion` requires a matching review entry
and a ratified human ruling). This feature adds a second, mechanically
checkable principal — a `verifier-agent` — but only where a human-signed
policy allows it.

## 2. The three principals

| principal | may author | may verify | may approve | may change policy |
|---|---|---|---|---|
| authoring worker (the LLM/agent that stages a draft) | yes | no | no | no |
| verifier-agent (a separate identity, model and run id) | no | yes | only under policy, never for its own authoring run | no |
| human policy owner | yes (outside the pipeline) | yes | yes | yes, by signing the policy |

Separation is structural, not a convention:

* A verification record names an **author identity + author run id** and a
  **verifier identity + verifier run id**. `verify-stage` refuses when they
  are equal (same identity or same run id). `approve-stage` refuses a record
  whose author is the verifier or whose run ids coincide, and refuses a
  verifier that is not the identity recorded on the grant.
* OS separation is recorded, not assumed (chainlink #285). A verification
  record also carries the **author uid/username** (the staged draft's owner)
  and the **verifier uid/username** (the verifying process's effective uid);
  an approval row carries the same author uid and the approving process's
  effective uid. `approve-stage` refuses a record when the author and
  verifier uid are equal, when the approving process is the author's user,
  or when it is not the verifying user. Identity strings cannot fake this
  half; a single-user deployment therefore cannot use the verifier-agent
  lane until it separates the users (see [§5.1](#51-os-separation-deployment-requirement)).
* A verifier-agent must be declared in
  `project-descriptor.json` → `write_set.authorized_verifiers`. An
  undeclared identity cannot issue a `verifier-agent` grant and is reported
  `unverified-issuer` by the grant reader, exactly like an undeclared
  supervisor. A verifier-agent grant is also refused unless it is one-shot,
  names a `specs/` or `evidence/` path, and is backed by a passing
  verification record for that exact path under the current signed policy.
* A declared verifier-agent cannot be used as the reviewer of a
  `sign-acceptance-policy` step or as the issuer of a `human` grant.
  `authorize-write` refuses `--issuer-kind human` when the issuer is a
  declared verifier-agent. That is the structural half of "an agent cannot
  mint issuer-kind human"; the remaining half is the existing audit model
  (see [§9](#9-residual-risk-stated-plainly)).
* The acceptance policy is a protected-root document. Its loader refuses a
  path not covered by `protected_roots` (or one covered by `allowed_roots`),
  and the policy engine never issues a verifier-agent grant for the policy
  path itself. A verifier-agent therefore cannot edit the policy through
  Ligature.

## 3. What the human signs once

The human writes `docs/acceptance-policy.json` (or another path passed to
`--policy`), keeps the public keys that may sign policies in an
`allowed_signers` file (the `ssh-keygen` format) outside both agents' write
sets, records that file's hash in the descriptor as
`write_set.acceptance_allowed_signers_sha256`, and runs:

```sh
ligature sign-acceptance-policy \
  --policy docs/acceptance-policy.json \
  --reviewer alice \
  --allowed-signers ~/.config/ligature/acceptance-allowed-signers \
  --signer alice@example.com \
  --signing-key ~/.ssh/id_ed25519
```

`--signature <file>` accepts a pre-made `ssh-keygen -Y` signature instead of
`--signing-key` (for a human whose key lives in an agent, not on disk). Use
`--print-signing-payload` with no key or signature to print the exact
canonical row bytes to stdout, sign them externally with
`ssh-keygen -Y sign -n ligature-policy -f <key>`, and pass the resulting
armored signature to `--signature`. Print mode also names the `reviewed_at`
stamp it embedded on stderr: pass that same `--reviewed-at` when submitting
the signature, because the row pins the date. Combining
`--print-signing-payload` with `--signing-key` or `--signature` is refused
(print mode writes nothing and signs nothing). `--signing-key`, `--signature`
and `--allowed-signers` resolve against the directory the command was invoked
from. The namespace is fixed to `ligature-policy`; neither the namespace nor
the signed payload is caller-parameterised.

The command:

1. fails closed if `ssh-keygen` is not on `PATH` -- there is no fallback to
   the old self-computed hash row;
2. refuses if the policy path is not a protected-root document, if the
   reviewer or signer is a declared verifier-agent or supervisor, or if the
   `allowed_signers` file's hash is not the descriptor's anchor;
3. requires exactly one rule per `(artifact_kind, risk_tier)`, validates the
   optional `default_risk_tier` / `artifact_risk_tiers` mapping, and refuses
   any rule that tries to make a reserved category agent-approvable;
4. reads and checks the acceptance ledger *before* touching the policy, then
   stamps the policy's `review` block (`reviewer`, `reviewed_at`) and writes
   the file atomically (chainlink #284);
5. builds the canonical policy row: the policy bytes hash, id, version,
   reviewer, date, signer, namespace and the **pinned `allowed_signers`
   content hash**. It signs those exact canonical bytes with
   `ssh-keygen -Y sign -n ligature-policy` (or reads the supplied signature),
   and **verifies the signature with `ssh-keygen -Y verify` before writing
   anything**; and
6. appends one signed acceptance row to
   `ci/results/acceptance_policy.jsonl`, binding the exact policy bytes
   (`policy_sha256`), policy id/version, reviewer, date, signer and the
   pinned `allowed_signers` bytes. If the pin append fails after the policy
   write, the original policy bytes are restored.

The row is both a hash pin and a signed attestation. Every later policy load
recomputes the file's SHA-256, matches the latest row for that path, checks
that the row's pinned signer-list hash is the descriptor's
`write_set.acceptance_allowed_signers_sha256` anchor, and verifies the row's
SSH signature in the `ligature-policy` namespace against the pinned
`allowed_signers` content. The anchor is what stops a writer who can rewrite
`ci/results/acceptance_policy.jsonl` (and the policy) from embedding their
own key and signing with it: the row's own hash is not authority. Editing the
policy, the row, the allowed-signers content or the anchor without
re-signing makes the policy unusable; a policy file that exists but was
never signed is an error, not a silent fallback.

Rows written by the pre-#285 command (`schema_version: "1.0"`, a
self-computed `acceptance_hash` only) and the pre-#293 signed `1.1` rows are
**legacy**: they are archived as audit evidence, never treated as authority,
and reported by the loader. The first `2.0` acceptance for a path is a signed
*genesis*: `sequence: 1`, no predecessor, and
`legacy_ledger_sha256` committing to the digest of every row it replaces plus
the chosen `legacy_state`. Re-running `sign-acceptance-policy` appends that
genesis and a new acceptance; the old rows stay in place for audit.

### 3.1 Hash-chained policy history (chainlink #293)

Acceptance and revocation rows share a `2.0` envelope carrying
`sequence` and `previous_event_sha256`; one chain is maintained per normalized
policy path. The human's SSH signature in `ligature-policy` covers the
complete canonical payload, including the event kind, sequence and
predecessor, and `acceptance_hash`/`revocation_hash` is the SHA-256 of the
complete signed envelope (signature included). The next event names that hash.

The writer holds a workspace lock, re-reads and validates the head, and only
then appends, so two concurrent signers cannot both take the same sequence.
The loader requires `sequence: 1` to be a genesis and every later event to be
exactly one sequence higher with a matching predecessor; a copied acceptance,
a reordered pair, a skipped sequence or concurrent siblings is a **problem for
the whole ledger**, and no agent authority is inferred from a damaged chain.
This is what makes a copied old acceptance after a signed revocation inert:
its sequence and predecessor no longer fit the chain. Tail truncation or
replacement with a valid historical prefix is **explicitly out of scope** for
this slice: there is no independently protected signed head pin, so a writer
who can rewrite the ledger can shorten the chain to an older valid prefix and
remove a trailing revocation. The compensating **OS-permission requirement**
is that `ci/results/acceptance_policy.jsonl` (and its `.lock` sibling), the
policy document and the descriptor are writable only by the human policy
owner, never by an agent or verifier process; `ligature doctor acceptance
--strict` reports a writable policy/descriptor/ledger so the operator can fix
the deployment. A signed latest-head checkpoint remains future work, not a
weakened promise of the per-path hash chain.

Verification records, approval rows and grants bind to the **acceptance event
hash** as well as the policy byte hash. Re-accepting identical policy bytes
(e.g. after a revocation) is a new event, so a record or grant made under the
earlier acceptance is stale and cannot be revived. The genesis rule means the
loader never infers authority from legacy ordering: a workspace with only
legacy rows fails closed until a human signs a chained acceptance.

The genesis is necessarily the first *acceptance*, so it records
`legacy_state: "active"`; a human who wants the chain to begin revoked signs
that genesis and then appends a signed revocation (a genesis revocation would
have no acceptance to withdraw). This is one deliberate, stated deviation from
the design wording: it is the smallest way to commit to the legacy digest
without letting legacy ordering choose the state.

`ci/manifest` is the natural home for a committed copy of the pin, but this
slice stores the canonical pin under `ci/results/` (the pipeline's canonical
output location) so `write-set-check` treats it as pipeline output rather
than as an unowned file inside a protected manifest tree. The acceptance row
is the pin; the policy document carries the version marker in the same
`name@major.minor` form the reliance policy uses.

## 4. The policy document

Schema: [`docs/acceptance-policy-schema.json`](acceptance-policy-schema.json).

```json
{
  "schema_version": "1.0",
  "policy_id": "AP-swisstable-stage3",
  "version": "swisstable-stage3@1.0",
  "default_risk_tier": "high",
  "artifact_risk_tiers": [
    {"path_glob": "crates/*/specs/_boundaries/*.json", "risk_tier": "medium"},
    {"path_glob": "crates/*/specs/_bridges/*.json",    "risk_tier": "medium"}
  ],
  "rules": [
    {"artifact_kind": "concept",     "risk_tier": "low",    "authority": "verifier-agent-allowed"},
    {"artifact_kind": "boundary",    "risk_tier": "medium", "authority": "verifier-agent-allowed"},
    {"artifact_kind": "interaction", "risk_tier": "low",    "authority": "verifier-agent-allowed"},
    {"artifact_kind": "bridge",      "risk_tier": "medium", "authority": "verifier-agent-allowed"},
    {"artifact_kind": "witness",     "risk_tier": "low",    "authority": "verifier-agent-allowed"},
    {"artifact_kind": "boundary",    "risk_tier": "low",    "authority": "auto-on-mechanical-pass"},
    {"artifact_kind": "callsite-risk-decision", "risk_tier": "low", "authority": "verifier-agent-allowed"}
  ],
  "spot_check_rate": 0.1,
  "review": {"reviewer": "alice", "reviewed_at": "2026-12-12"}
}
```

The risk tier is **derived, never caller-chosen** (chainlink #284). Each
artifact path is matched against `artifact_risk_tiers` (workspace-relative
bounded globs); the highest matching tier wins, and with no match the
`default_risk_tier` applies. The default is `high`, so an unmapped artifact
stays human-required. `verify-stage` and `approve-stage` both compute the
tier this way; an optional `--risk-tier` may restate the derived tier or
raise it, and a lower value is refused rather than honored.

The authority vocabulary is:

| authority | meaning in this slice |
|---|---|
| `human-required` | The step is emitted as a pending-human record with a `DRY=1` script. It is never approved by an agent. |
| `verifier-agent-allowed` | A verifier-agent may approve **only** with a passing verification record from a different identity, run and OS user, and only through a one-shot grant issued for that artifact and hash. |
| `auto-on-mechanical-pass` | Chainlink #292: accepted only for `concept`, `boundary`, `interaction`, `bridge` and `witness` at `low` risk. It still needs a passing, OS-separated verification record and the one-shot grant, but additionally the record's implemented checks must **all** be `pass` (a `not-applicable` gate is not a pass) and no deferred check may be recorded as passed. |

Rules that cannot be overridden, whatever the file says (the loader refuses
the policy rather than ignoring the rule):

* `promotion`, `closure`, `risk-tier-lowering` and `policy` are always
  `human-required`.
* Any rule at `high` or `critical` risk tier is always `human-required`.
  This includes high-tier call-site decisions.
* Only `concept`, `boundary`, `interaction`, `bridge` and `witness` may be
  `verifier-agent-allowed` at any non-high tier. Chainlink #292 also allows
  `callsite-risk-decision` at `low` only; its `medium` tier is G16's explicit
  human decision and `high`/`critical` stay human. Other kinds (evidence,
  conflict-resolution, closure profiles, degradation records, promotion)
  stay human-required even at low tier.
* `auto-on-mechanical-pass` is accepted only for the five stage-artifact
  kinds above at `low` risk. The loader refuses it for every other kind
  (including evidence and call-site decisions) and for every other tier.

**Policy lanes (chainlink #295).** A rule is not a blanket grant: every
`policy_decision()` call names one lane. `ARTIFACT_APPROVAL` -- used by
`approve-stage` and both `write_authorization` checks -- honours only the five
stage-artifact kinds and the low-tier auto rule. `CALLSITE_DECISION` -- used
by `decide-callsites --issuer-kind verifier-agent` -- honours only
`callsite-risk-decision` at `low` tier and never returns
`auto-on-mechanical-pass`. Asking in the other lane returns
`human-required`: a call-site rule cannot approve a draft or back a write
grant, and a stage-artifact rule cannot mint call-site authority. An omitted
or unknown lane is refused rather than defaulting to an eligible one.

`spot_check_rate` (chainlink #291/#293) is a number in `0..1`, default `0`
(none). It is part of the signed document, so an agent cannot lower it
without a fresh human signature. When it is non-zero, `approve-stage`
requires the passing verification to be covered by a **closed commit-reveal
sampling batch** (rather than recomputing a sample from inputs the agent can
grind) and routes a selected approval to a pending-human step rather than
approving it; `1` selects every candidate in a closed batch, `0` samples
none. See §3.1 and §7 for the batch lifecycle. The pre-#291
`spot_check.percentage` (0..100) is still read for compatibility (rate =
percentage / 100), but a policy may not declare both spellings.

`separation` (chainlink #306) is `os-user` (default, today's hardened
behaviour) or `registered-agent` (the single-account mode in §5.2). It is
part of the human-signed policy bytes, so flipping it without a fresh
signature is refused by the hash pin. Under `registered-agent` the loader
requires `spot_check_rate > 0` (a zero rate is refused at load) and
`policy_decision()` permits verifier-agent approval only at `low` risk tier;
medium and above stay human-required. Call-site decisions keep their
existing low-tier-only lane, `auto-on-mechanical-pass` keeps its existing
low-tier limits, and reserved kinds, high/critical tiers, promotion and
closure remain human.

With **no policy file**, the effective policy is `human-required` for
everything. That is today's behaviour and is the default in
`effective_policy()`.

## 5. The verification record

Schema: [`docs/verification-record-schema.json`](verification-record-schema.json).

`ligature verify-stage <stage> --artifact PATH...` writes one record per
artifact to `ci/results/verifications/<VR-id>.json`. The deterministic body
contains no wall-clock time and no absolute workspace path, so re-running it
in a clean archive with the same inputs reproduces the same
`verification_id` and the same body (sorted keys, two-space indent); the
written file adds only a `logged_at` timestamp outside that body
(chainlink #284). It binds:

* the staged draft's SHA-256 and the canonical target's SHA-256 (or null for
  a new artifact);
* the canonical JSON of the draft's body with the `review` block removed
  (`body_sha256_modulo_review`), so a later `approve` that only adds a
  review block does not invalidate the verification;
* the source commit, the Ligature product version and content/identity hash
  (`null`/`source-checkout` when running from a source tree);
* SHA-256 of every explicit `--report` and every gate report the run
  produced;
* the verifier identity/run id and the author identity/run id;
* the author's **uid/username** (the staged draft's owner) and the verifier's
  **effective uid/username** (chainlink #285), so a same-user run is visible
  in the record rather than hidden behind two identity strings;
* the policy path, policy SHA-256, policy id and version (or null when no
  policy file was loaded);
* one entry per check with its status and a hash of its inputs.

The deterministic body is everything above. The written file additionally
carries `logged_at`, the real write instant (chainlink #284), so
`approve-stage` can select the newest record; it is excluded from
`verification_id` and `record_sha256`, so a re-run with the same inputs keeps
the same id and an existing attested record is never overwritten. Older
records without the field are ordered by their file mtime.

The author identity/run id and OS identity are recorded here and carried
into the approval row, so the approval cannot substitute a different author.
`verify-stage` already refuses an `--author`/`--author-run` equal to any
declared verifier-agent or supervisor identity; the remaining structural
half is the uid check enforced by `approve-stage`, `authorize-write` and the
grant reader (see §5.1). A signed author/stage record is still future work;
the draft owner's uid is the OS-observable author evidence this slice can use
without inventing a flag. The draft is `lstat`ed: a symlink (or any special
file) is refused rather than lending the link target's owner to the author
evidence. Verification records and approval rows written before #285 have no
uid fields; they remain readable but are skipped as needing a re-verify, so
one legacy file never fails the whole batch. Re-run `verify-stage` and
`approve-stage` to replace them with records that carry the OS evidence.

The `verification_id` stays archive-portable (chainlink #287): it includes
the author/verifier identities and run ids plus a derived
`separated`/`same-user` OS marker, not the raw uid numbers. The same
separated inputs therefore reproduce the same id on another machine, while
the raw uid/username evidence still changes the record's own `record_sha256`.
The pre-#287 id shape (which included raw uids) is still accepted on read.

Implemented checks reuse existing code rather than re-deriving it:

| check | reused implementation |
|---|---|
| `validate` | `pipeline._select_validate_fn` → the same `validate_*` dispatcher `approve` uses (G1a/G1b/G2+) |
| `write-set` | `write_set.check_write_set` — the read-only `write-set-check` |
| `canonical-body` | draft vs. target body, modulo `review`, in canonical JSON |
| `ensures-not-weakened` | prior version's `ensures` and `callee_guarantees` must all still be present |
| `gate:<id>` | `gate_g18`/`gate_g20` for Stage 3/4 artifacts, `gate_g9`/`gate_r1_g16` for Stage 8 artifacts; a missing prerequisite (no reports, no closure profile) is recorded `not-applicable`, not a pass and not a failure |
| explicit reports | SHA-256 only (`--report`), for evidence the caller wants pinned |

Deferred checks are named in the record's `deferred_checks` array, never
silently reported as passing:

* `adversary-table-vs-source` and `constraint-coverage-vs-source` beyond
  what G1a/G2+ already enforce. G2+ resolves every `callee_guarantees` entry
  against the concept spec and rejects role errors, which is the
  machine-checkable half; a source-level coverage proof is a later slice.
* A cryptographic signature over the verification or approval **record**
  itself. The acceptance *policy* is now signed with the human's SSH key
  (chainlink #285); a verification/approval row still carries a self-hash
  (`record_sha256`/`approval_hash`) and a declared identity, and is an
  attestation in the same audit-trail sense as
  `review_log.jsonl`/`human_rulings.jsonl`, not a signature over a key. The
  record's `deferred_checks` names this as `record-signing` rather than the
  older blanket `cryptographic-signature`.

### 5.1 OS-separation deployment requirement

The verifier-agent lane is only as strong as the OS split behind it. A
single account that can author a draft, verify it and approve it has all
three keys, no matter what identity strings it supplies. Deploy it as two
accounts:

* the **authoring** account writes the staged drafts (and owns them);
* the **verifier** account runs `ligature verify-stage`, then
  `ligature approve-stage`; it must not own the draft, and `SSH_AUTH_SOCK`
  must not be exported into its environment (otherwise it can ask the
  human's ssh-agent to sign a policy);
* the **policy owner** keeps the SSH private key and the
  `allowed_signers` file outside both accounts' write sets, records the
  signer file's hash in `project-descriptor.json` as
  `write_set.acceptance_allowed_signers_sha256`, and runs
  `sign-acceptance-policy` as themselves.

`verify-stage` records both uids. `approve-stage` refuses a record when the
author and verifier uid are equal, when the approving process is the
author's user, or when it is not the verifying user, and it filters that
rule before choosing the newest record. The same rule is enforced by
`authorize_write()` and by the grant reader (`passing_verification_ids()`),
so a hand-appended verifier-agent grant citing a legacy or same-user record
backs nothing; the grant status reports `ssh-keygen-unavailable` when the
signature check cannot run at all. The refusal is a pending-human step with
the reason-specific remedy named; it is not a silent fallback.

`ligature doctor acceptance [--strict] [--json]` reports the deployment
preconditions:

* the policy, project descriptor, acceptance-policy ledger, approval ledger,
  grant ledger and verification-record directory, with `writable`,
  `not-writable`, `creatable` or `absent` for the account running the
  command;
* every verification record whose author and verifier uid are the same
  ("same-user verifier runs"), every record that predates the uid evidence
  ("legacy, needs re-verify"), plus unusable records;
* whether `SSH_AUTH_SOCK` is visible;
* whether `ssh-keygen` is installed (missing is a finding: signing and
  verification fail closed, so the lane cannot be used);
* whether the descriptor's `write_set.acceptance_allowed_signers_sha256`
  anchor is present, well formed, and equal to the latest signed policy row's
  pinned signer-list hash (`missing-signers-anchor`,
  `malformed-signers-anchor`, `mismatched-signers-anchor`).

**Role profiles and reference Linux deployment (#303).**
`ligature doctor acceptance --role author|verifier|owner` runs the role's own
profile instead of the generic writable report. Without `--role` the report is
unchanged. Each profile names the paths the role must write and the paths it
must not write, own, or be able to replace:

* `owner` (the human) must write the policy, descriptor, policy and spot-check
  ledgers, the allowed-signers file and each ledger's `.lock` file. Those files
  must be owned by the owner's uid, must not be group- or world-writable, and
  must have no named write ACL. Each directory above them must be owned by root
  or the owner and must not be group- or world-writable, unless it has the
  sticky bit.
* `verifier` (only when the verifier lane is active) must write the approval,
  sampling and grant ledgers, their `.lock` files and the verification records.
  It must not write or own the owner paths or the draft root, and must not be
  able to rename or unlink the owner paths through a parent directory.
* `author` must write the draft root (the crates' `specs_search_root`) and must
  not write the owner or verifier paths.

Generic `writable` findings (the rule without `--role`) are still reported under
a role for every path that role does not have to write, so the owner profile
reports a verifier ledger that the owner account can write. The exception is
`registered-agent` mode, where all roles share one account: the role profile
does not report `writable` findings there, and plain `doctor acceptance` keeps
reporting them.

In `os-user` mode, doctor also reports, for `verifier` and `author`, an inherited
socket and a readable policy signing key (`POLICY_SIGNING_KEY`). Root (uid 0) is
reported as `role-root`, because root reads and writes every path, so no
separation holds for that account. Role findings use the `role-` code prefix,
plus `inherited-socket` and `signing-key-reachable`; `--strict` exits 1 on any
finding.

Access is decided by the account's own access check (`os.access`), which follows
the account's group memberships and ACL entries. Each row records `group_gid` as
evidence, but doctor does not list group members separately. Doctor also does not
check where the `ligature` executable lives or who owns it. Both are out of scope
and are host-integrity matters.

**Host integrity is not proven.** Doctor reads only the permissions and paths
visible to the account that runs it. It cannot show that no kernel, root or
other process can reach a profile's files, or that no other process runs as a
profile's user. The JSON (`role.host_integrity.proven` is `false`) and the text
report both say so. Treat the report as evidence for a human reviewer, not as a
certificate.

**Reference Linux layout (`os-user` mode).** Three accounts: `lig-owner` (the
human's account, which signs policy and runs the human steps), `lig-author`,
and `lig-verify`, with a shared group `lig-shared`.

1. Keep the checkout owned by `lig-owner`, with directories `0755` and files
   `0644`. Only the owner can change the policy, the descriptor, the signing
   key or the allowed-signers file.
2. Keep the policy signing key and the allowed-signers file owner-only (`0600`,
   owned by `lig-owner`), outside any path `lig-author` or `lig-verify` can
   read.
3. Let `lig-author` write only the draft roots: the `specs_search_root`
   directories, owned by `lig-author`.
4. Keep the owner ledgers in `ci/results`, owned by `lig-owner`, with mode
   `1775`, group `lig-shared` and the sticky bit set
   (`chown lig-owner:lig-shared ci/results && chmod 1775 ci/results`).
   The sticky bit stops `lig-verify` from unlinking or renaming files that
   `lig-owner` owns, which is what the `role-replaceable-ancestor` rule checks.
   Create the owner's files before the first run, as `lig-owner`: the policy
   ledger, the spot-check ledger and their `.lock` siblings, mode `0644`. A
   missing file in `ci/results` is creatable by every account that can write the
   directory, so `lig-verify` would otherwise be flagged with
   `role-write-forbidden` for the owner paths:

   ```
   OWNER_FILES="ci/results/acceptance_policy.jsonl ci/results/acceptance_policy.jsonl.lock ci/results/acceptance_spot_checks.jsonl ci/results/acceptance_spot_checks.jsonl.lock"
   sudo -u lig-owner touch $OWNER_FILES
   sudo chown lig-owner:lig-shared $OWNER_FILES
   sudo chmod 0644 $OWNER_FILES
   ```

   `lig-verify` creates its own files the same way, mode `0664` and group
   `lig-shared`, plus the verification-records directory: the approval, sampling
   and grant ledgers (`ci/results/protected-writes.jsonl` for grants) and their
   `.lock` siblings. `lig-owner` and `lig-author` must not be members of
   `lig-shared`, or they can write the verifier's files through the group.

   ```
   VERIFIER_FILES="ci/results/acceptance_approvals.jsonl ci/results/acceptance_approvals.jsonl.lock ci/results/acceptance_sampling.jsonl ci/results/acceptance_sampling.jsonl.lock ci/results/protected-writes.jsonl ci/results/protected-writes.jsonl.lock"
   sudo -u lig-verify touch $VERIFIER_FILES
   sudo chown lig-verify:lig-shared $VERIFIER_FILES
   sudo chmod 0664 $VERIFIER_FILES
   sudo -u lig-verify mkdir -p ci/results/verifications
   sudo chown lig-verify:lig-shared ci/results/verifications
   sudo chmod 0775 ci/results/verifications
   ```
5. Run the verifier agent as `lig-verify` with a clean environment (`env -i`, no
   `SSH_AUTH_SOCK`), with the `ligature` executable installed outside the
   checkout and owned by root. Doctor does not check where the executable lives
   or who owns it.

Check each account after setup:

```
sudo -u lig-verify ligature doctor acceptance --role verifier --strict
sudo -u lig-author ligature doctor acceptance --role author --strict
ligature doctor acceptance --role owner --strict
```

A clean report means the paths and modes above hold for the account that ran
the command. It is not a certificate of host integrity. `registered-agent` mode
is a single-account setup, so the OS write-set rows do not apply to the author
and verifier roles. Their profile (`checks: registered-agent`) instead checks:

* both agent roles are registered (`role-registration-missing`);
* the author and verifier registrations share no identity and no run id
  (`role-registration-not-distinct`);
* `POLICY_SIGNING_KEY` is declared (`role-signing-key-undeclared`) and the role
  cannot read it (`signing-key-reachable`);
* no inherited socket is held, and the role does not run as root.

The owner profile keeps its OS checks in this mode. The registrations are
self-declared, and doctor cannot show that the two roles run under different
accounts; §5.2 and §9 state that limit.

Without `--strict` the command prints the report and exits 0; `--strict`
exits 1 when there is any finding. Run it as the verifier account, in the
environment the verifier agent will use.

### 5.2 Registered-agent separation mode (single-user setups, chainlink #306)

Ligature normally runs inside one logged-in user account, so the OS cannot
tell an author agent from a verifier agent. `os-user` separation therefore
refuses every record whose author and verifier ran as the same uid, leaving
the agent-approval lane unusable in a single-account setup. The explicit
alternative is the human-signed policy field:

```json
{"separation": "registered-agent", "spot_check_rate": 0.1, ...}
```

Under `registered-agent`:

* Each agent declares its role **before** making ligature-related changes:
  `ligature register-agent --role author|verifier --identity ID --run RUN
  [--model M]`. The command appends one self-hashed row to
  `ci/results/agent_registrations.jsonl` (schema
  [`agent-registration-schema.json`](agent-registration-schema.json)) carrying
  `registration_id`, `role`, `identity`, `run_id`, `model`, `registered_at`,
  `uid`/`username`, `pid`, `ppid` and `process_start_time`.
* `verify-stage`, `approve-stage`, the low-tier `decide-callsites` lane, the
  grant reader and `check-stage` require: the author run is registered with
  role `author`, the verifier run with role `verifier`; identities **and**
  run ids differ; the verifier is a descriptor-declared verifier
  (`write_set.authorized_verifiers`); the registration predates the
  verification record (a registration written after the record is refused);
  neither identity is the human reviewer (the signed policy's
  `review.reviewer` or the descriptor's); and one identity may not be
  registered under both roles. Unregistered or role-mismatched actors are
  refused with a structured `registered-agent-*` code and an exact
  `ligature register-agent` remedy; a dual-role identity
  (`registered-agent-identity-role-conflict`) is a separate refusal whose
  remedy is a distinct identity, not re-registering the same one. The
  original OS-uid split is not consulted in this mode; the record still
  carries the uid evidence for audit.
* Verifier-agent approval is allowed only at **`low`** risk tier, never
  medium or above, and `spot_check_rate` must be **> 0** (the loader refuses
  a zero rate rather than clamping it). Call-site decisions keep their
  existing low-tier-only limits, `auto-on-mechanical-pass` keeps its existing
  low-tier limits, and high/critical tiers, promotion, closure and policy
  changes stay human.
* Every approval row records the author and verifier registration ids;
  `acceptance-audit` lists those ids with each approval.
* `ligature doctor acceptance` reports `separation-mode: registered-agent`
  (or `os-user`), unregistered, role-mismatched, or identity-conflicted
  verification records (`unregistered`, `role_mismatched` and its own
  `identity_conflicts` bucket, since a dual-role identity needs a distinct
  identity rather than a different role registration), other per-record
  registration failures (`record_failures`), registrations without matching
  verification activity, and the signing-key exposure
  (`SSH_AUTH_SOCK` visibility). In registered-agent mode a same-OS-user
  record is expected, so it is not reported as `same-user-verification`; a
  corrupt registration ledger is reported once and per-record separation
  checks are skipped until it is fixed. `register-agent` refuses the
  signed-policy/descriptor human reviewer identity up front, resolving the
  descriptor and policy through the real `--descriptor`/`--policy` paths, and
  warns when either load fails so the check did not silently run. A record
  with a missing/non-string identity or run id is refused as
  `registered-agent-record-malformed` (re-verify), and pending approve-stage
  remedies name the code's real action (distinct identity/run re-verify,
  register then verify, ledger inspect/repair via `ligature doctor acceptance`
  for a corrupt registration ledger, or descriptor edit/human lane).

**Honest limit.** Registered-agent separation is **self-declared and not
tamper-resistant**: an agent running in the same account can forge a
registration row (and can edit the self-hash). It gives process discipline,
an audit trail, accident prevention and detection of unregistered actors —
**not** protection against a hostile agent. The hard boundary stays the
**HUMAN key**: the policy signature, spot-check confirms and revocation. Run
that signing key under a passphrase prompt, an `ssh-agent` confirmation
(`ssh-add -c`) or a hardware token, and keep `SSH_AUTH_SOCK` out of agent
environments, so an agent in the same account cannot sign as the human.
`os-user` remains the hardened option when separate accounts are available.

## 6. Two-key approval

`ligature approve-stage <stage> --issue N --artifact PATH... --approver ID
--approver-run RUN`:

1. loads the signed policy (or the human-required default);
2. resolves each artifact's kind and derives its risk tier from the signed
   policy (an optional `--risk-tier` may only restate or raise it);
3. asks `policy_decision()` in the `ARTIFACT_APPROVAL` lane. Reserved/
   high-tier/unknown rules, and any rule for a non-stage kind (including
   `callsite-risk-decision`), produce a
   pending-human record and **continue with other artifacts**, so one
   human-required artifact never stalls the batch;
4. for `verifier-agent-allowed` **and** `auto-on-mechanical-pass`, filters
   candidates on every rule below before choosing the newest, then requires
   a verification record that
   * matches this artifact's current draft SHA-256,
   * passed all implemented checks,
   * names the same verifier identity and run id as `--approver`/`--approver-run`,
   * names an author identity/run id different from the verifier's,
   * carries the current policy SHA-256 and the acceptance event hash
     (chainlink #293: re-accepting identical bytes is a new event, so an old
     record is stale), and
   * carries author and verifier uids that prove OS separation: author uid
     ≠ verifier uid, the approving process's effective uid is the
     verifier's, and it is not the author's. A newer same-user record cannot
     shadow an older separated one; when none survives, the pending reason
     and remedy name the specific condition (legacy record, same OS user, or
     wrong approving user);
   `auto-on-mechanical-pass` additionally requires every implemented check
   to have status `pass` and no deferred check to be recorded as passed
   (chainlink #292); a `not-applicable` gate is not a mechanical pass.
5. validates the draft and re-checks the draft/policy hashes *before* issuing
   the one-shot `verifier-agent` write grant for the exact target path
   (`authorize-write`, TTL ≤ 900 s, `note` must cite the verification id the
   grant relies on), so a refusal leaves no active grant. It then builds and
   validates the approval row, snapshots the target, promotes through
   `review_checkpoint.approve()`, and appends the row last. Each step is
   reported for what it is: a pre-promotion refusal is pending-human, while a
   failure after `approve()` wrote the target is a promoted-but-unaudited
   *partial state* (never a refusal); if a concurrent draft edit was
   promoted, the target is restored to its pre-promotion bytes. A failed
   revocation is reported with the still-active grant id rather than swallowed
   or raised (chainlink #286);
6. appends one approval row to `ci/results/acceptance_approvals.jsonl` with
   artifact SHA-256, verifier identity, verification record id, policy
   hash, grant id and the approval result.

The one-shot grant is not a second, weaker route into the protected tree:
`write-set-check` consumes it (and reports it `spent`), and it cannot
authorize a pattern, another issue, another path, or a longer TTL. The grant
reader itself re-derives the lane's shape (one-shot, exact `specs/`/`evidence/`
path) and requires the cited passing record to name the grant's issuer, the
current signed policy hash, and the current staged-draft hash, so a
hand-appended line that skips the writer -- or cites an old passing record for
the same path -- still authorizes nothing (chainlink #286). For an
`auto-on-mechanical-pass` authority the reader also recomputes the
"every implemented check passed" rule, so a grant backed by a `not-applicable`
gate is inert (chainlink #292).

### Stage manifest and `check-stage` (chainlink #294)

Ligature also offers a light orchestration view layered **on top of** the
signed policy, never in place of it. A workspace may add
`specs/stage-manifest.json` (schema:
[`docs/stage-manifest-schema.json`](stage-manifest-schema.json)) and pin its
exact digest inside the signed policy document:

```json
"stage_manifest": {
  "path": "specs/stage-manifest.json",
  "sha256": "sha256:<64 hex>"
}
```

The manifest is opt-in. With no `stage_manifest` field the pre-#294 policy
behaviour is unchanged. When it is declared, `sign-acceptance-policy` and
`load_policy()` validate the file and its digest; editing the manifest
without a fresh human policy signature is refused exactly like editing the
policy itself.

The manifest declares, per stage and artifact kind: `permitted_paths`,
`producer`/`verifier`/`approver` roles (identity, optional `run_id` and
`agent`/`human` kind), `required_checks`, `predecessors` (optionally with a
pinned `sha256`) and `handoff_evidence` (path, optional `sha256` and kind).
The schema is closed: a manifest cannot invent an `authority` field.

**Verification boundaries, stated plainly:**

* A manifest can only **narrow** policy authority, never widen it. The signed
  policy remains the only source of approval authority; a manifest can turn an
  otherwise agent-eligible artifact into `human-required` (missing stage/kind/
  path declaration, or a human approver role), but it can never make a
  policy-`human-required` artifact agent-approvable. An undeclared artifact is
  human-required.
* It cannot delegate a **reserved human decision**: `promotion`, `closure`,
  `policy`, `risk-tier-lowering`, high/critical risk tiers and non-low
  call-site decisions must keep a human approver; a manifest naming an
  automation approver for them is refused at signing/loading.
* Identities are descriptor-authorized: the verifier and any agent approver
  must be in `write_set.authorized_verifiers`; a declared verifier/supervisor
  identity cannot be the producer or a human role. Producer, verifier and
  approver roles must remain distinct where separation is required, and the
  existing author/verifier identity, run-id and OS-uid separation rules still
  apply at verification and approval. An **agent approver must be the same
  identity (and run id, when declared) as the verifier**: the agent approval
  acts on the verifier's verification record, so a manifest naming a different
  agent identity/run as approver is refused when the manifest is validated
  rather than leaving `check-stage` to advertise an approval `approve-stage`
  would reject. A record whose identity does not match the declared role is a
  `role-impersonation` block.
* Predecessor hashes and hand-off evidence are replayed from disk; a missing
  predecessor, a predecessor still only staged as a draft, a stale pinned
  hash or changed hand-off evidence blocks the dependent artifact.
* The predecessor graph must be acyclic; a cycle is refused when the manifest
  is validated.
* `required_checks` can only add checks (the built-in verification checks or
  `gate:<id>` gates) and each one must be present and `pass` in the
  verification record; a `not-applicable` gate is not a pass.

`ligature check-stage --stage <id> --json` is read-only. It replays the
manifest, verification records, review log and acceptance approval ledger
using the same validation logic as `verify-stage`/`approve-stage` and reports
per artifact `ready`, `blocked`, `pending-human` or `complete` with
machine-readable `reasons` (`code` + `message`) and an optional `next_action`:

* `complete`: the canonical target exists, has a provenanced review entry,
  and for a verifier-agent approval a current acceptance approval row matches
  its bytes and policy acceptance event.
* `ready`: a staged draft has no blocking prerequisite/evidence problem and
  the next agent step is `verify-stage` or `approve-stage`.
* `pending-human`: policy or manifest says human-required, including an
  undeclared artifact or the signed policy's reserved categories, or a
  sampled approval is still waiting on a commit-reveal batch (batch remedy)
  or on a signed human spot-check confirm (confirm remedy). A rejected
  spot-check is terminal and names a fresh verification instead.
* `blocked`: a stale/unprovenanced verification record, a stale or missing
  predecessor/handoff hash, same-UID or legacy OS evidence, role impersonation
  or a failed required check. Reasons carry stable codes such as
  `stale-predecessor-hash`, `stale-verification-record`, `role-impersonation`,
  `same-user`, `required-check-missing` and `manifest-undeclared`.

`check-stage` writes nothing: no records, grants, approvals or pending steps.
It exits 0 when no artifact is blocked or pending-human (all complete/ready),
3 when at least one is pending-human and none blocked, and 1 when blocked,
corrupt evidence or an invalid/tampered manifest is found. The report shape is
[`docs/stage-check-schema.json`](stage-check-schema.json).

### Low-tier call-site decisions under policy (chainlink #292, #295, #296)

`decide-callsites --issuer-kind verifier-agent --verification-id VR-…
--policy PATH` records **low-tier** call-site decisions only. It requires a
signed policy rule `callsite-risk-decision/low → verifier-agent-allowed` and a
passing, OS-separated verification record for a low-tier artifact under that
same policy; `--reviewer` must be the record's verifier. The rule is consumed
in the `CALLSITE_DECISION` policy lane, so a stage-artifact rule cannot
authorize this lane and this rule cannot approve a draft or issue a write
grant (the `ARTIFACT_APPROVAL` lane sees `human-required`).

Chainlink #296 makes the record specific to one decision batch. The record
must come from `ligature verify-stage stage-8a --decisions <file>
[--artifact <c_static-report>]` and carry
`artifact.kind == "callsite-risk-decision"`, `artifact.risk_tier == "low"`,
`stage == "stage-8a"` and `inputs.callsite_decisions`, a versioned manifest of
the resolved, canonically sorted `(report_id, callsite_id, risk_tier,
rationale)` set plus every affected C_static report's workspace-relative path
and pre-write SHA-256. `decide-callsites` recomputes that manifest after
resolving the decisions, and again from freshly read reports under the
workspace lock immediately before mutation. A record for an unrelated
artifact, a legacy record with no manifest, a changed rationale, an
added/removed target, changed report bytes or a changed report path is
refused. Each verification record authorizes exactly one batch: a
`verification_id` already present in `ci/results/callsite_decisions.jsonl` is
a replay, and a corrupt ledger fails closed. The replay check, report
revalidation, report writes and ledger append are serialized under one lock,
so two concurrent callers cannot both consume the same record. The manifest
proves that the recorded decision set and report state are exactly what the
verifier attested; it does not make a separated verifier's substantive
classification correct, which remains a review-quality question.

The report's `risk_review` and the `ci/results/callsite_decisions.jsonl` entry
carry the verification record id and policy hash, both bound by the entry's
hash. A batch containing any `medium`, `high` or `critical` decision is
refused for the agent lane, as is a report that later loses the evidence (G1b
`decision_gaps`). When the signed `spot_check_rate` samples the verification,
the decision is not written until `spot-check-approval` records a human
`confirm`, exactly like a sampled `approve-stage` approval. The default
`--issuer-kind human` lane is unchanged.

`approve-stage` exits 0 when every artifact was approved, 3 when at least
one is pending a human (the batch still processed the rest), and 1 when an
unexpected check/approval failure occurred. That matches the existing
`check`/`gate-r1-g16` three-valued convention.

## 7. Escalation, audit and batch behaviour

* **Pending-human record.** When policy says `human-required`, or a
  verifier-allowed artifact has no valid verification record, or a check
  fails, `approve-stage` writes
  `ci/results/pending_human_steps/<stage>.<artifact>.json` and an executable
  sibling `.sh`. The script defaults to `DRY=1`: it prints the exact
  `ligature approve ...` command and exits without writing. The command is
  assigned with shell quoting, so `$REVIEWER` stays literal on the preview
  path and is expanded only by the `DRY=0` inner `sh -c` (chainlink #284).
  `DRY=0 REVIEWER=<human> ./<script>.sh` runs it. The record names the
  artifact, hash, reason, policy, verification id (if any) and script path.
* **Audit log.** `ci/results/acceptance_approvals.jsonl` is append-only.
  Each row is schema-checked by `scripts/acceptance_policy.py` on read and
  carries the four fields the issue requires: artifact hash, verifier
  identity, verification record id, policy hash. The grant id is recorded
  too, so the protected-writes ledger cross-references it. Spot-check
  decisions are a separate append-only ledger,
  `ci/results/acceptance_spot_checks.jsonl`, and `acceptance-audit` joins
  both with the policy revocation events.
* **Batch.** Both verbs accept repeated `--artifact`; with none, they
  discover staged drafts (`*.draft`) under `--stage-dir` (default: the
  workspace). Results are per artifact and the command continues after a
  pending/failing artifact, which is what "one auditable operation" means
  here.
* **Spot-check sampling (chainlink #293).** A non-zero signed
  `spot_check_rate` means an agent approval must be covered by a
  human-controlled **commit-reveal sampling batch** before it can proceed:
  `ligature spot-check-batch --stage open --secret-file F` publishes a signed
  commitment `SHA256(secret)` for a fresh 256-bit secret; `--stage seal
  --candidates F` signs the frozen, ordered manifest of passing verification
  ids (each with its verification digest and a unique artifact slot); `--stage
  close --secret-file F` reveals the secret and selects candidates when
  `HMAC-SHA256(secret, canonical_candidate) < rate·2²⁵⁶`. No candidate has
  authority before closure, and an agent that can draft verifications and
  re-roll `--verifier-run` cannot see or steer the selection. A missing,
  unclosed, duplicate or abandoned batch is refused. The human then runs
  `ligature spot-check-approval --verification-id <VR> --batch-id <batch>
  --decision confirm|reject --reviewer <human> --allowed-signers <file>
  --signing-key <key>`; the decision is signed in `ligature-spot-check` and
  bound to the policy acceptance event, the verification id and complete
  digest, the artifact and the batch commitment. `confirm` lets a re-run of
  `approve-stage` proceed; `reject` is terminal for that exact binding and
  puts every approval and grant under that policy hash on the re-review list.
  The `decide-callsites --issuer-kind verifier-agent` lane uses the same
  batches and the same terminal rejection.
* **Revocation.** `ligature revoke-acceptance-policy --reviewer <human>
  --reason <text> --allowed-signers <file> --signing-key <key>` appends a
  signed `2.0` revocation event to `ci/results/acceptance_policy.jsonl` in the
  same namespace and chain, with the same descriptor-anchored signer list. It
  withdraws the **latest signed acceptance row**, so a policy whose file was
  edited (or is unreadable) can still be revoked. The revocation is the latest
  chained event, so `load_policy` returns a policy with no rules: everything is
  human-required and no verifier-agent grant is backed. A fresh
  `sign-acceptance-policy` re-activates the path as a **new event**, but
  approvals and grants made under the revoked acceptance remain on the audit
  report's re-review list. A declared verifier-agent or supervisor identity
  cannot revoke.
* **Audit.** `ligature acceptance-audit [--policy PATH] [--json]` is
  read-only. It lists every approval with its artifact hash, verifier
  identity, verification record id, policy hash and acceptance event, grant
  id, signed spot-check/sampling status and revoked/re-review status, plus the
  author/verifier registration ids when the approval ran under
  `registered-agent` separation, and the verifier-agent grants, sampling
  batches and the re-review list. It writes nothing and approves nothing.

## 8. What this slice implements and what it defers

Implemented now:

1. `verifier-agent` issuer kind, declared only through
   `write_set.authorized_verifiers`; `human` grants refused for that
   identity; verifier-agent grants refused for any other identity.
2. The human-signed acceptance policy, its schema, hash pin and protected
   path checks; default human-required with no policy. The pin is an
   `ssh-keygen -Y` signature row in the fixed `ligature-policy` namespace
   over the canonical policy row, with the allowed_signers content pinned
   in the row and anchored by
   `write_set.acceptance_allowed_signers_sha256`; a missing ssh-keygen
   fails closed (chainlink #285/#287).
3. `verify-stage` with deterministic, reproducible records, batch
   artifacts, existing validators/write-set/gates, explicit deferred
   checks, and recorded author/verifier uid/username; a symlinked draft is
   refused and the verification id is portable across machines that share
   the same separated inputs (chainlink #287).
4. `approve-stage` two-key approval: separate author/verifier identity and
   run, distinct OS uids filtered before newest-record selection, current
   artifact hash, current policy hash, one-shot grant, audit row.
5. Pending-human escalation records with `DRY=1` scripts; batch continues.
6. Audit rows with the required four fields and the author/approver uids.
7. #284 hardening: the grant reader enforces the verifier-agent lane on read
   (one-shot, exact stage-artifact path, backing passing verification record)
   with closed `invalid-verifier-grant`/`no-verification-record`/`revoked`
   statuses; the caller cannot lower the policy-derived risk tier; approval
   validates before minting a grant, builds the audit row before promotion,
   and withdraws the grant if the promotion fails.
8. #287 hardening: `authorize_write()` and `passing_verification_ids()`
   enforce the same OS-separation rule as `approve-stage`; legacy records
   are skipped instead of failing the batch; a missing ssh-keygen is
   reported as the grant status `ssh-keygen-unavailable`; and the verified
   policy is cached per process so a grant read does not spawn ssh-keygen
   once per record.
9. `ligature doctor acceptance [--strict] [--json]`: writable
   policy/descriptor/ledger report (including the sampling ledger), same-user
   verifier runs, legacy records, `SSH_AUTH_SOCK` visibility, ssh-keygen
   availability, a revoked policy and the allowed-signers anchor state
   (chainlink #285/#288/#293).
10. #288 hardening: a re-run with the same derived id but different uid
    evidence writes a new `VR-…-u<uid>` record instead of returning the stale
    same-user file (a second conflicting record for that uid is refused with a
    remove-stale-record message); the legacy raw-uid id is accepted only for a
    record that predates #287 (no `verification_id_scheme` marker); print mode
    pins and names `reviewed_at` and rejects signing inputs; separation
    refusals carry a `legacy`/`same-user`/`wrong-approver` code so the remedy
    is not chosen by prose; `authorize_write` checks the record stored on
    disk rather than the caller's dict; and the draft is opened once with
    `O_NOFOLLOW` and stat/read from the same fd.
11. #291 revoke, spot-check and audit: a signed `revoke-acceptance-policy`
    event is the latest human act for its path, so `load_policy` returns no
    rules (everything human-required) and no verifier-agent grant is backed
    until a fresh signature re-activates it; `acceptance-audit` is a read-only
    report of every approval and grant with artifact hash, verifier identity,
    verification id, policy hash, grant id and spot-check/revoked status.
    (#293 replaces #291's self-hashed spot-check row and deterministic
    selector; see item 15.)
12. #292 auto and low-tier call-site decisions:
    `auto-on-mechanical-pass` is implemented only for
    concept/boundary/interaction/bridge/witness at `low` risk. It keeps the
    same two-key path (separated verification record plus one-shot grant) and
    additionally requires every implemented check to be `pass` (a
    `not-applicable` gate is not a pass) and no deferred check recorded as
    passed; the grant reader recomputes the same rule.
    `decide-callsites --issuer-kind verifier-agent` records low-tier call-site
    decisions only, under a signed policy rule and a passing, OS-separated
    low-tier verification under that same policy; the report's `risk_review`
    and ledger entry carry the verification id and policy hash, and the signed
    `spot_check_rate` samples the decision for a human confirm. Promotion
    accept, closure, policy edits, risk-tier lowering and medium/high/critical
    call-site decisions remain human-required regardless of policy.
13. #295 policy lanes: `policy_decision()` requires a keyword-only
    `Lane.ARTIFACT_APPROVAL` or `Lane.CALLSITE_DECISION`. Artifact approval
    honours only the five stage-artifact kinds and never a call-site rule;
    the call-site lane honours only `callsite-risk-decision` at low tier and is
    never auto. Cross-lane requests return `human-required`; an omitted or
    unknown lane raises. The signed policy schema and signature format are
    unchanged.
14. #296 batch binding and one-shot consumption:
    `verify-stage stage-8a --decisions <file>` records the resolved batch and
    each affected C_static report's pre-write SHA-256 in
    `inputs.callsite_decisions`; `decide-callsites --issuer-kind
    verifier-agent` requires that exact manifest (wrong kind, missing
    manifest, changed rationale/target/report bytes or path all refuse) and
    rejects a `verification_id` already present in
    `ci/results/callsite_decisions.jsonl`. The replay check, report
    revalidation, writes and ledger append run under one workspace lock, so
    concurrent callers consume the record exactly once; a corrupt ledger
    fails closed.
15. #293 chained policy history, signed terminal spot checks and
    commit-reveal sampling: acceptance and revocation rows share a `2.0`
    envelope with a per-path sequence and predecessor envelope hash, chosen
    and appended under a workspace lock; a break disables agent authority.
    The first row is a signed genesis committing to the legacy ledger digest.
    Verification records and grants bind to the acceptance event hash, so
    re-accepting identical bytes cannot revive them. Spot-check decisions are
    signed in `ligature-spot-check`, bind the acceptance event, complete
    verification digest, artifact and batch commitment, and a reject is
    terminal across approval, grant validation and audit. `spot-check-batch`
    runs the open/seal/close commit-reveal lifecycle; selection is
    `HMAC-SHA256(secret, candidate) < rate·2²⁵⁶`, and both `approve-stage`
    and the call-site lane use it. The `spot-check-batch` command, the
    `--batch-id`/signing flags on `spot-check-approval`, and the
    `acceptance_sampling.jsonl` ledger are the new surface; no rule is
    weakened and legacy decisions remain display-only.
16. #293 review nits: `approve-stage` no longer emits a `--decision confirm`
    remedy for a rejected spot check (a fresh verification is the remedy);
    the human `decide-callsites` path re-reads and re-resolves reports under
    the decision lock and refuses a stale snapshot; `verify-stage --decisions`
    uses the same provenance-free loader as the writer; `--verification-id`
    and `--policy` are refused in the human lane; `--decisions` resolves
    workspace-relative with containment in both commands; verifier-agent
    call-site rows carry `risk_tier_source: verifier-agent`; the schema
    requires `verification_id` whenever `policy_sha256` is present; doctor
    reports a revoked policy; `revoke-acceptance-policy` withdraws the latest
    signed row even if the file was edited; and the already-revoked message
    prints the reason as a reason, not an actor.
17. #294 stage manifest and `check-stage`: an optional
    `specs/stage-manifest.json` pinned by digest in the signed policy declares
    per stage/artifact kind producer/verifier/approver roles, required checks,
    permitted paths, predecessor hashes and hand-off evidence. `verify-stage`
    and `approve-stage` enforce the declaration (descriptor-authorized roles,
    role separation, required checks, prerequisite hashes and opt-in
    missing-declaration => human-required) while never letting it widen
    policy authority or delegate reserved human decisions. `check-stage --stage
    <id> --json` is a read-only replay reporting ready/blocked/pending-human/
    complete with machine-readable reason codes. No product version bump,
    bundle or vendor edit.
18. #306 registered-agent separation mode: the signed policy's `separation`
    field (`os-user` default or `registered-agent`) selects the single-account
    mode without changing os-user behaviour. `ligature register-agent` appends
    a self-hashed role declaration to `ci/results/agent_registrations.jsonl`;
    verify-stage, approve-stage, the call-site lane, grant reader and
    check-stage require registered author/verifier roles predating the
    record, distinct identities/runs, a declared verifier and no human
    reviewer identity. Registered-agent mode permits verifier-agent approval
    only at low tier, refuses spot_check_rate 0 at load, keeps call-site/auto
    limits and reserved/high/critical human decisions, records registration
    ids in approval rows and `acceptance-audit`, and is reported honestly by
    `doctor acceptance` as self-declared, not tamper-resistant.

Deferred, explicitly (not silently weakened):

* Verifier-agent approval for evidence, conflict-resolution, closure
  profiles, degradation records, promotion and closure — those stay
  human-required.
* `record-ruling` and `accept-promotion` under policy; both remain human-only.
  `record-ruling --issuer-kind` accepts `human` only. Low-tier call-site
  decisions use `decide-callsites --issuer-kind verifier-agent` (§6).
* High/critical call-site decisions and every risk-tier-lowering step remain
  human-required regardless of policy.
* Source-level `adversary-table`/constraint coverage beyond G1a/G2+.
* Cryptographic signing of the verification/approval **records** (the policy
  itself is now SSH-signed). The repo-wide audit-trail model is retained for
  records; see §9.

## 9. Residual risk, stated plainly

Like `review_log.jsonl`, `human_rulings.jsonl` and
`protected-writes.jsonl`, the verification and approval rows are an **audit
trail, not a signature**. Anyone who can write the ledger directory can append
such a row. The policy, revocation, spot-check decision and sampling events
are different: each carries a real `ssh-keygen -Y` signature from the policy
owner (in `ligature-policy`, `ligature-spot-check` or `ligature-sampling`),
and the policy ledger is hash-chained per path. Five things hold, and are the
reason the feature is safe to use:

1. A verifier-agent is only honored when declared in the descriptor, and the
   descriptor is a user-owned protected document.
2. The policy row is signed by the human's SSH key in the fixed namespace,
   and its allowed_signers content is pinned in the row and anchored by the
   descriptor's `write_set.acceptance_allowed_signers_sha256`; editing the
   policy, the row, the allowed-signers content, the anchor or the namespace
   without a fresh signature disables it (fail-closed). A row that embeds an
   attacker's keys and is signed by them fails the anchor check.
   `ssh-keygen` is required.
3. The author/verifier split, the run-id split and the OS uid split are
   recomputed from the verification record not only at approval but also by
   `authorize-write` and the grant reader; a record naming the same identity,
   run or uid backs nothing structurally. Records from before the uid
   evidence are skipped as needing a re-verify.
4. `ligature doctor acceptance --strict` reports the deployment gaps (a
   writable policy/descriptor/ledger, a same-user verifier run, a legacy
   record, a visible `SSH_AUTH_SOCK`, a missing ssh-keygen, a revoked policy)
   so the operator can fix them.
5. Sampling decisions are only authority when a closed, human-sealed batch
   selected the candidate; the secret is committed before the manifest is
   sealed and revealed only at closure, so an agent cannot grind its draft or
   re-roll `--verifier-run` to avoid selection. Each batch must use a fresh
   secret: opening a batch whose commitment matches any existing batch is
   refused because a reused secret makes selection predictable. The stated
   limit is that a leaked secret, colluding operators or unlimited repeated
   submissions are outside what a local commit-reveal can prove; a retry after
   selection is refused, but a human can still authorize a new batch.
   Tail truncation of the hash-chained policy ledger is likewise out of scope
   without an independently protected head pin; the OS-permission requirement
   is that only the human policy owner can write the ledger, policy document
   and descriptor (§3.1).

A deliberate forgery of a verification or approval row remains a deliberate,
logged act; the doctor makes the writable-ledger case visible, and OS
separation makes the same-user case impossible. In `registered-agent` mode
the same-account boundary is deliberately softer: registration is
self-declared and an agent in the account can forge it, so the mode provides
process discipline, audit trail, accident prevention and detection of
unregistered actors, not protection against a hostile agent; the human key
remains the hard boundary and should be protected by a passphrase,
`ssh-agent` confirmation or a hardware token. Signing the verification and
approval records themselves is the remaining deferred step (`record-signing`).

## 10. Mandatory negative tests

`tests/test_acceptance_policy.py` pins:

1. the authoring agent cannot approve its own artifact (same author and
   verifier identity or run id → refused);
2. an agent cannot mint `issuer-kind human` (declared verifier-agent used
   with `--issuer-kind human` → refused; `sign-acceptance-policy` refuses a
   verifier reviewer);
3. a policy edit without a human signature is refused (hash-mismatch and
   unsigned-policy cases);
4. approval requires a verification record from a different run/identity
   than the author;
5. a stale or tampered verification record, or a policy hash that no longer
   matches, is refused;
6. no policy ⇒ `human-required`, and the existing human `approve` path still
   works unchanged.
7. #284: a verifier-agent grant is inert on read when it is not one-shot, not
   an exact `specs/`/`evidence/` path, cites no `VR-` id, cites a record for
   another path, or no mapping is supplied; a refused approval leaves zero
   active grants (and a post-grant promotion failure is revoked);
   `--risk-tier low` is refused for a high-mapped artifact, and an unmapped
   artifact derives the high default; the pending-human preview script does
   not expand `$REVIEWER` on the DRY path.
8. #285: a tampered policy signature is refused; a signature made in the
   wrong namespace is refused; a signer not in the pinned allowed_signers
   file is refused; a missing ssh-keygen fails closed at signing and at load;
   a verification made by the author's own uid is not approvable; and a
   legacy hash-only (`schema_version: "1.0"`) policy row is inert until a
   re-sign appends the `2.0` chained genesis/acceptance row. `doctor acceptance --strict`
   reports writable files, same-user runs and `SSH_AUTH_SOCK`, and exits 1
   on any finding.
9. #287: a correctly signed row that embeds its own signer list fails the
   descriptor anchor; a legacy verification record is skipped (needs a
   re-verify) instead of failing the batch; `authorize_write` and
   `passing_verification_ids` refuse a same-user record; a symlinked draft is
   refused; `--print-signing-payload` plus `--signature` round-trips; a
   declared automation identity is refused as `--signer`; relative signing
   inputs resolve against the invoking directory; the verification id is
   stable across uid-only changes; the policy load is cached per process; and
   a missing ssh-keygen surfaces as the grant status
   `ssh-keygen-unavailable`.
10. #288: a same-id re-run as another uid writes its own record and becomes
    approvable; a conflicting same-uid record is refused without overwriting;
    a new record carrying the legacy id (or an unknown scheme marker) is
    refused while a marker-less pre-#287 record still validates; print mode
    names the stamp and rejects `--signing-key`/`--signature`;
    `os_separation_error` returns the three codes and approve-stage uses them
    (a same-user step is a re-verify, not `doctor --strict`); `authorize_write`
    refuses a caller-supplied record that is not the stored one; the draft is
    opened once with `O_NOFOLLOW` for both owner and bytes; and
    `doctor acceptance` reports missing/malformed/mismatched signer anchors.
11. #291/#293: a signed `revoke-acceptance-policy` event makes the path fail
    closed (no rules, everything human-required) and re-signing restores it;
    `acceptance-audit` reports every approval/grant with artifact hash,
    verifier identity, verification id, policy hash, acceptance event, grant
    id and signed spot-check/sampling/revoked status. Neither human act
    weakens a rule: both reuse the `ssh-keygen -Y` signature and the
    descriptor-anchored `allowed_signers` rules, and refuse a declared
    automation identity.
12. #293: a copied acceptance after a signed revocation, a skipped sequence,
    a wrong predecessor, concurrent siblings and a legacy-only ledger are all
    refused; a legacy `1.1` row is archived and a new genesis is required;
    re-accepting identical bytes does not revive an old grant; a forged
    self-hashed confirm cannot release a sampled approval, a tampered signed
    row fails closed, a confirm signed in the policy namespace is refused,
    and a reject emits no `--decision confirm` remedy (approve-stage and
    decide-callsites); a candidate is pending until the batch closes and an
    incorrect reveal is refused; a confirm from an earlier acceptance does
    not carry over; doctor reports a revoked policy; an edited policy can
    still be revoked via the latest signed row; the already-revoked message
    names the reason as a reason; and the human call-site lane refuses
    verifier flags. Schema-level: verifier-agent call-site rows carry
    `risk_tier_source: verifier-agent`, and `policy_sha256` implies
    `verification_id` in both directions.
13. #294: a cyclic predecessor graph is refused; a stale predecessor hash
    blocks and refuses verification; role impersonation (producer equal to
    verifier, a wrong author record, or an undeclared/human-claimed
    automation identity) is refused or reported blocked; same-UID approval
    remains refused and reported by `check-stage`; a manifest attempting to
    delegate a reserved human decision (promotion, closure, policy,
    risk-tier-lowering or high/critical call-sites) is refused at signing;
    and a manifest cannot widen a `human-required` policy rule -- approval
    stays `pending-human`, and a manifest edit without a fresh policy
    signature is refused by the pinned digest.
14. #306: registered-agent separation refuses an unregistered author or
    verifier, a role-mismatched actor, a same identity registered under both
    roles, a registration made after the verification record, a policy flip
    to `registered-agent` without a human signature, `spot_check_rate: 0`
    at load, and a medium-tier approval (which goes human); os-user mode
    behaves byte-identically to before, no policy still means
    human-required, and doctor/audit report the separation mode, registration
    ids and unregistered/unused registrations.
