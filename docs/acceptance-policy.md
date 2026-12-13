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
`--policy`) and runs:

```sh
ligature sign-acceptance-policy --policy docs/acceptance-policy.json --reviewer alice
```

The command:

1. refuses if the policy path is not a protected-root document, or if the
   reviewer is a declared verifier-agent or supervisor;
2. requires exactly one rule per `(artifact_kind, risk_tier)`, validates the
   optional `default_risk_tier` / `artifact_risk_tiers` mapping, and refuses
   any rule that tries to make a reserved category agent-approvable;
3. reads and checks the acceptance ledger *before* touching the policy, then
   stamps the policy's `review` block (`reviewer`, `reviewed_at`) and writes
   the file atomically; if the pin append then fails, the original bytes are
   restored (chainlink #284);
4. appends one signed acceptance row to
   `ci/results/acceptance_policy.jsonl`, binding the exact policy bytes
   (`policy_sha256`), policy id/version, reviewer and date.

That row is the hash pin. Every later policy load recomputes the file's
SHA-256 and requires the latest row for that path to match. Editing the
policy without re-signing makes it unusable; a policy file that exists but
was never signed is an error, not a silent fallback.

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
    {"artifact_kind": "witness",     "risk_tier": "low",    "authority": "verifier-agent-allowed"}
  ],
  "spot_check": {"percentage": 10},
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
| `verifier-agent-allowed` | A verifier-agent may approve **only** with a passing verification record from a different identity and run, and only through a one-shot grant issued for that artifact and hash. |
| `auto-on-mechanical-pass` | Accepted by the schema but **deferred**: the loader refuses a policy that uses it. Treating it as "verifier-agent-allowed" would be a silent semantic change; refusing it is stricter and honest. |

Rules that cannot be overridden, whatever the file says (the loader refuses
the policy rather than ignoring the rule):

* `promotion`, `closure`, `risk-tier-lowering` and `policy` are always
  `human-required`.
* Any rule at `high` or `critical` risk tier is always `human-required`.
  This includes high-tier call-site decisions.
* Only `concept`, `boundary`, `interaction`, `bridge` and `witness` may be
  `verifier-agent-allowed` in this slice. Other kinds (evidence,
  conflict-resolution, closure profiles, callsite decisions, promotion)
  stay human-required even at low tier; widening that list is a later,
  separately tested policy change.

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
* the policy path, policy SHA-256, policy id and version (or null when no
  policy file was loaded);
* one entry per check with its status and a hash of its inputs.

The deterministic body is everything above. The written file additionally
carries `logged_at`, the real write instant (chainlink #284), so
`approve-stage` can select the newest record; it is excluded from
`verification_id` and `record_sha256`, so a re-run with the same inputs keeps
the same id and an existing attested record is never overwritten. Older
records without the field are ordered by their file mtime.

The author identity/run id is recorded here and carried into the approval
row, so the approval cannot substitute a different author. Real signed author
attestation (an author-signed stage record rather than a caller-supplied
string) is **chainlink #285**, not this slice; `verify-stage` already refuses
an `--author`/`--author-run` equal to any declared verifier-agent or
supervisor identity.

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
* A cryptographic signature. The record carries a self-hash
  (`record_sha256`) and is bound to a declared verifier identity; it is an
  attestation in the same audit-trail sense as
  `review_log.jsonl`/`human_rulings.jsonl`, not a signature over a key.

## 6. Two-key approval

`ligature approve-stage <stage> --issue N --artifact PATH... --approver ID
--approver-run RUN`:

1. loads the signed policy (or the human-required default);
2. resolves each artifact's kind and derives its risk tier from the signed
   policy (an optional `--risk-tier` may only restate or raise it);
3. asks `policy_decision()`. Reserved/high-tier/unknown rules produce a
   pending-human record and **continue with other artifacts**, so one
   human-required artifact never stalls the batch;
4. for `verifier-agent-allowed`, requires a verification record that
   * matches this artifact's current draft SHA-256,
   * passed all implemented checks,
   * names the same verifier identity and run id as `--approver`/`--approver-run`,
   * names an author identity/run id different from the verifier's,
   * carries the current policy SHA-256;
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
the same path -- still authorizes nothing (chainlink #286).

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
  too, so the protected-writes ledger cross-references it.
* **Batch.** Both verbs accept repeated `--artifact`; with none, they
  discover staged drafts (`*.draft`) under `--stage-dir` (default: the
  workspace). Results are per artifact and the command continues after a
  pending/failing artifact, which is what "one auditable operation" means
  here.
* **Spot-check / revoke.** The schema accepts `spot_check.percentage`, and
  approval rows are listable by artifact. The sampling workflow and a
  `revoke` verb are **deferred** (see §8); the policy loader currently
  records but does not enforce a sampling quota.

## 8. What this slice implements and what it defers

Implemented now:

1. `verifier-agent` issuer kind, declared only through
   `write_set.authorized_verifiers`; `human` grants refused for that
   identity; verifier-agent grants refused for any other identity.
2. The human-signed acceptance policy, its schema, hash pin and protected
   path checks; default human-required with no policy.
3. `verify-stage` with deterministic, reproducible records, batch
   artifacts, existing validators/write-set/gates, and explicit deferred
   checks.
4. `approve-stage` two-key approval: separate author/verifier identity and
   run, current artifact hash, current policy hash, one-shot grant, audit
   row.
5. Pending-human escalation records with `DRY=1` scripts; batch continues.
6. Audit rows with the required four fields.
7. #284 hardening: the grant reader enforces the verifier-agent lane on read
   (one-shot, exact stage-artifact path, backing passing verification record)
   with closed `invalid-verifier-grant`/`no-verification-record`/`revoked`
   statuses; the caller cannot lower the policy-derived risk tier; approval
   validates before minting a grant, builds the audit row before promotion,
   and withdraws the grant if the promotion fails.

Deferred, explicitly (not silently weakened):

* `auto-on-mechanical-pass` (schema value refused by the loader).
* Verifier-agent approval for evidence, conflict-resolution, callsite
  decisions, promotion and closure — those stay human-required.
* `decide-callsites --issuer-kind verifier-agent`, `record-ruling` and
  `accept-promotion` under policy. `callsite_decisions.ISSUER_KINDS` remains
  `human` only in this slice; that is stricter than the proposal.
* Source-level `adversary-table`/constraint coverage beyond G1a/G2+.
* Spot-check sampling enforcement and the `revoke-policy` / re-review path.
* Cryptographic signing of records/policies (the repo-wide audit-trail
  model is retained; see §9).

## 9. Residual risk, stated plainly

Like `review_log.jsonl`, `human_rulings.jsonl` and
`protected-writes.jsonl`, these records are an **audit trail, not a
signature**. Anyone who can write the workspace can append a row. Three
things still hold, and are the reason the feature is safe to use:

1. A verifier-agent is only honored when declared in the descriptor, and the
   descriptor is a user-owned protected document.
2. The policy is hash-pinned to a human-signed row; editing it without a
   fresh signature disables it (fail-closed).
3. The author/verifier split and the run-id split are recomputed from the
   verification record and the approval arguments on every approval; a
   record naming the same identity or run is refused structurally.

A deliberate forgery remains a deliberate, logged act. Closing that gap
needs a real signing key and is outside this slice.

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
