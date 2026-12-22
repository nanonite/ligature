# Trust and compatibility boundaries — v1.0

Chainlink #55. What is promised, what is not, and who may write what.

Design rule (`plan.md` §1.0): facts about a proof are derived by a deterministic
step from the verifier's output or a hashed artifact; a human statement is a
last resort, recorded as a claim and never reported as machine-verified.

## 1. What is stable public API

- The grammar in `docs/cli-contract.md` (top-level verbs, artifact-kind /
  gate-id / operation / report-id vocabularies, the legacy-alias mapping).
- `schemas/project-state.schema.json` (`ligature status --json`) and
  `schemas/consolidated-check.schema.json` (`ligature check --json`), each
  independently versioned by their own `schema_version`.
- `docs/exit-code-contract.md`'s five codes and their precedence order.
- `docs/verifier-compatibility-matrix.json` and its schema: the versioned, evidence-linked tested verifier/toolchain matrix a build publishes, plus the descriptor's optional `toolchains[]` selection shape. A matrix entry is a measurement of exact pins, never an upstream support guarantee; a later release publishes a new matrix instead of editing or relabelling an already-attested zipapp (#174).
- Every schema under `docs/*-schema.json` and `schemas/*.schema.json` that
  a `validate <kind>` command checks an artifact against — these are
  already versioned (`schema_version` fields, e.g.
  `docs/closure-profile-schema.json`'s `"const": "1.0"`) and that practice
  continues.

## 2. What is explicitly NOT stable public API

- Python module paths and names under `scripts/*.py`.
- Individual gate *implementation* function/file names (`cmd_gate_g14`,
  `gate_g14_workspace`, etc.) — the gate-id `g14` is public; where its code
  lives is not.
- The internal-operation flat commands in `docs/cli-contract.md` §7
  (`extract-c-static`, `check-bridges`, `render-witness`) beyond the
  transition window described there.
- `docs/implementation-inventory.json`'s own field values for `module` /
  `func` (informational cross-references, explicitly not frozen — see the
  schema's own description).

## 3. Which output schemas are versioned compatibility contracts

`project-state` (1.0) and `consolidated-check` (1.0), plus every artifact
schema already in `docs/`/`schemas/`. A breaking change to any of these
requires a new `schema_version` and a migration note; #59 owns the
specific migration mechanics for the assumption registry, not this
document, but the versioning discipline here applies uniformly.

`docs/implementation-inventory.json` + its schema is versioned
(`inventory_version`) but is **not** a compatibility contract in the same
sense — it describes this repository's own current contents and is
expected to change every time a runtime file is added, removed, or
reclassified. Its stability guarantee is "drift-tested," not "frozen."

## 4. Which commands are read-only

`status`, `check`, `write-set-check`, `check-stage`, every `validate <kind>`, every
`gate <gate-id>`, `doctor`/`version`, and `toolchain list|show|plan|lock|check`. None of
these write to the workspace under any circumstances. This is enforced
today by construction (none of the corresponding `cmd_*` functions call
any write path) and is schema-enforced going forward for `check` via
`consolidated-check.schema.json`'s required `mutated_workspace: const
false` field — which also means `check` may never internally invoke
`extract-c-static`/`check-bridges`/`render-witness` (docs/cli-contract.md
§7), since those write; `check` can only *recommend* running one of them
via `next_action`, never run it itself.

`report <report-id>` is **not** in this read-only list — see §5. Three of
its four report-ids write a generated projection file; only
`report pilot-cluster` is genuinely read-only.

`record-assurance` (#87) is **not** in this read-only list either — it
writes the one artifact `gate g14` reads, a work package's assurance
report at its manifest's own `report.emit` path (see §5).

`extract-scope` (#218) is **not** in this read-only list: it writes
`ci/results/scope/<cluster>.json`, a generated observation, from the
promoted closure profile's `scope` declaration. Its `--check` mode is
read-only and recomputes the walk from the stored declaration/source/build/
manifest/evidence inputs, refusing a stored result whose classifications,
sites, counts or binding differ; input hashes alone never authenticate the
derived output. The scope declaration is trusted only after the same two
facts Stage 4.5 requires: its `review` block has a matching entry in
`ci/results/review_log.jsonl`, and a `ratified` human ruling covers the
profile's exact current bytes in `ci/results/human_rulings.jsonl`. A
schema-valid review block typed into the file is not approval, and editing
the declaration after a ruling makes it stale rather than reusing the old
approval. Boundary contracts are held to the same standard before their checks
may run. Both modes execute only a sanctioned compiler-analysis producer and
sanctioned boundary-check commands they find in the declaration, require the
command to run the declaration's hash-pinned runner, and require its output to
reproduce the recorded payload/receipt. A file hash, a self-declared tool
identity, or command text that was not run cannot establish exclusion, and an
unapproved declaration executes nothing and establishes no `outside` result.
A boundary receipt is not by itself a discharged guarantee: the boundary's
reviewed `callee_guarantees` must match the caller work package's actual
manifest requirement, and that requirement's `required_assurance` must be
established by a current provider assurance record or a sanctioned bridge plus
its passing check record. An unrelated guarantee, a missing requirement, an
unprovided obligation or an unsatisfied record leaves the callee body
reachable and reports the missing proof; the contract's other claims are never
reported as discharged. The bridge declaration itself is pinned by path and
hash, and its recorded check is re-bound to the current declaration: the
harness hash must be what that declaration compiles to, the dispatch must have
exited 0, and the achieved record must name that harness and hash. Provider,
bridge and bridge-declaration evidence identities are pinned in the result, so
editing them after the walk makes `--check` stale.

`authorize-write` (#114) is **not** in this read-only list either — it
appends one capability record to `ci/results/protected-writes.jsonl` and
nothing else. It is the only command that issues a grant, so it is a human
checkpoint (or an identity the descriptor explicitly whitelists) by
construction. `scaffold-crate` and `generate-work-package` consume only an
already-active grant for their own exact protected path; they cannot issue or
widen one. `write-set-check --issue N` remains the conformance-report
consumer, while those generators use the shared reader before writing. The
read-only guarantee on the check is what bounds the snapshot semantics — see
§8's one-shot paragraph.

`scaffold-crate` (#115) is **not** in this read-only list either, and it is
the one command that writes a `protected_roots` path *without* being the thing
that authorizes it: it writes a crate's `Cargo.toml` and its `src/lib.rs`, and
refuses unless an `authorize-write` record for that exact manifest is already
active — so the authority for the protected write stays where §5 puts it (a
recorded capability record, never the writing command's own say-so). The
asymmetry is the point: the `src/lib.rs` skeleton is inside `allowed_roots`,
needs no record at all, and is never overwritten once it exists. What
`scaffold-crate` cannot do is more than it is given: no content flag and no
target flag, both files pure functions of the descriptor's declared
`crate_dir`, and a manifest that already holds different bytes is refused
rather than rewritten.

## 5. Which operations may write, and under what authority

| operation | writes | authority |
|---|---|---|
| `draft <kind>` | a new draft artifact | none required — Stage 0/3, LLM-proposed, explicitly non-normative until reviewed |
| `approve <op>` | promotes a draft (attaches `review`) | `--reviewer` (required, human identity). Every normative artifact type goes through it, concept specs included since #105 -- a concept spec's `constraints[].id` is what a boundary contract's `callee_guarantees` is verified against (G2+), its `queries[]` what a witness spec's G2 resolves against, and its `queries[].witness_required` the declared set G18 measures, so promoting one without a human would mean an unreviewed vocabulary decides which checks run |
| `init` (#58) | installs owned files into a target repo | operator running the command; must not silently overwrite user-owned content |
| `migrate` (#59) | rewrites legacy references to registry form | operator running the command, staged (phase A-D per #59), never rewrites a reviewed artifact without its own human checkpoint |
| `report feature-ledger` (#88) | `ci/results/feature_ledger.json` | none required — a generated projection, safe to regenerate over a previous ledger; refuses (exit 1, file untouched) to overwrite a schema-valid assurance report already at the destination — run `record-assurance` after `report feature-ledger`, or point the manifest's `report.emit` at a free `ci/results/*.json` path; see the `record-assurance` row for the mirror rule |
| `report contact-sheet` | `docs/witnesses/_contact_sheet.svg` | none required — same as above |
| `report gold-set-measurement` | `ci/results/gold_set/` (default; `--no-write` suppresses it) | none required — same as above |
| `accept-promotion` (#45, #82) | a promotion receipt under `specs/_promotions/` | `--reviewer` (required, human identity); the accepted artifact set and the policy document's own `Policy version:` line are the authority inputs, each accepted artifact's own `review` block must be provable to the sanctioned approve path (a matching entry in `ci/results/review_log.jsonl`) **and** every artifact in the set must carry a `ratified` human ruling over its current content in `ci/results/human_rulings.jsonl` -- a block that merely exists in the file, or an approval an unattended agent recorded, is not authority, and neither is silence (#82) |
| `record-ruling` (#82) | one append-only entry in `ci/results/human_rulings.jsonl` | `--reviewer` (required, human identity) plus an explicit `--verdict ratified\|rejected` over an explicit `--artifact` set; this is the human-decision event Stage 4.5 is gated on, so it is a human checkpoint exactly like `approve` -- an agent must not run it either |
| `decide-callsites` (#211, #292, #296, #293) | each selected C_static record's `risk_tier`/`risk_tier_source` (`human` or `verifier-agent`)/`risk_review` (including `rationale`), plus one hash-bound append-only entry in `ci/results/callsite_decisions.jsonl` | `--reviewer` (required, human identity for the default lane) plus `--decisions <file>`, whose ids are all resolved against a **currently valid** report before anything is written: unknown, ambiguous or source-stale ids refuse the whole set. `--issuer-kind` accepts `human` (default) or, for low-tier decisions only, `verifier-agent` under a signed `callsite-risk-decision/low` rule plus exactly one `stage-8a` batch manifest in a passing, OS-separated verification record (each record authorizes one batch and is consumed once; a replay, a changed decision set or changed report bytes refuse). `validate-callsites` G1b requires every reviewed tier to match the latest ledger decision, so the field is not authority on its own: a hand-edited tier fails validation instead of passing G16. Chainlink #293: a signed `spot_check_rate` needs a closed commit-reveal sampling batch and a signed `ligature-spot-check` decision; a reject is terminal. |
| `accept-policy` (#78, #113) | the ownership manifest's reviewed `base_hash` for the normative reliance-policy document, and -- with `--version` -- that document's single `Policy version:` marker line | `--reviewer` (required, human identity); the only path through which a normative user-owned document's recorded base moves — `init`/`migrate` never re-base it (#78). `--version <name>@<major>.<minor>` writes to the document itself, and only its one marker line: the sanctioned way to reach an accepted state from the template `init` installs, whose placeholder marker yields no `policy_version` and therefore blocks every promotion. A human checkpoint for that reason, and for `accept-policy`'s own: an agent must ask the human to run it (#113) |
| `promote-evidence` (#79) | renames a staged evidence draft (`evidence/<id>.json.draft`) to its target, plus an audit entry in `ci/results/evidence_promotions.jsonl` | none required — evidence is non-normative (no `review` block, not a human checkpoint per plan.md §7.2), so promotion is mechanical (G1a/G1b re-validate + atomic rename); the human checkpoint remains on evidence-conflict-resolution, not evidence itself |
| `record-assurance` (#87/#129/#132/#133/#140) | a work package's assurance report at its manifest's own `report.emit` path (the achieved side `gate g14` reads) | none required — Creusot/Verus evidence is reopened from its native proof format; Kani 0.68 resolves the manifest's bare `kani_...` function to one fully qualified identity from fresh compile-only metadata under the manifest's features, reruns that identity exactly at record time and by G14, and checks source/harness hashes. Explicit harness assertions must succeed; unreachable assertions and cover properties are not accepted as proof, while ancillary unreachable safety checks are preserved in a recorded result summary that G14 compares on rerun. Missing and ambiguous identities fail closed. The only caller declaration — which evidence is about which obligation — is checked against the manifest; Kani's bounded scope is written as a harness-specific bound and is never widened to satisfy a broader `minimum_scope`. Thus no `review` block is needed; the one human identity is a Verus `minimum_scope.input_domain`, whose `--verus-input-domain` text must name `--verus-input-domain-declared-by` because #250 confirmed the pinned Verus cannot prove or expose that domain mechanically (see `docs/verifier-compatibility-evidence/verus-input-domain-coverage/`), and the recorded domain is labelled a claim. A feature ledger already occupying the path is replaced with a warning naming the collision; content that is neither artifact is refused rather than destroyed |
| `authorize-write` (#114, #283) | one append-only capability record in `ci/results/protected-writes.jsonl`, authorizing a single write into a declared `protected_roots` path — the only thing besides a pipeline artifact that can make a `write-set-check` protected-write finding non-blocking | `--issuer NAME` (required, human identity) plus the record's own binding: `--issue N`, `--path P`, `--op write\|delete`, `--ttl` (a grant never outlives `issued_at + ttl`, and never starts before `issued_at` either — §8), `--one-shot` (one exact file; §8's closing paragraphs say what it does not bound). In the `human` lane (the default) it is a human checkpoint exactly like `approve`/`accept-policy`/`record-ruling`, and an agent must ask the human to run it — #103's enforcement left a protected write that is genuinely *sanctioned* with only two routes, both worse than the defect: widen `allowed_roots`, which deletes the boundary, or hand-edit a file outside every tool, which the audit trail cannot tell apart from an intrusion. In the `supervisor` lane the identity must be declared in the descriptor's `write_set.authorized_supervisors` whitelist, and grant consumers re-verify that on every use, so withdrawing the identity withdraws the grant on the next run. The `verifier-agent` lane (#283) is narrower still: the identity must be declared in `write_set.authorized_verifiers`, the grant must be `--one-shot`, and its path must sit in a `specs/` or `evidence/` stage-artifact tree; it is issued by `approve-stage` from a passing verification record and a human-signed acceptance policy, never typed as a general permission. A declared verifier-agent/supervisor identity is structurally refused when it tries to mint an `issuer-kind human` grant. Nothing else is authority: no prose field is ever read when deciding whether a grant authorizes a write, and a grant cannot widen `allowed_roots`, authorize a different operation, outlive its TTL (or begin before it), or cover a different issue or path. The ledger is an audit trail, not a signature — see §8's closing paragraph for what that forecloses and what it does not |
| `sign-acceptance-policy` (#283, attested #285) | the protected acceptance policy's `review` block and one `ssh-keygen -Y` signed row in `ci/results/acceptance_policy.jsonl` | `--reviewer` (required, human identity), `--allowed-signers` (required; its exact bytes are pinned in the row), and exactly one of `--signing-key`/`--signature`; the policy document's path must be inside `protected_roots` and outside `allowed_roots`. The row binds the exact policy SHA-256, id, version, reviewer, date, signer and namespace (`ligature-policy`); editing the policy or the row without a fresh signature makes it inert, and a missing ssh-keygen fails closed. An identity declared as a verifier-agent/supervisor is refused structurally, and the loader refuses a rule that makes a reserved kind or a high/critical tier agent-approvable. This is the one human act per project/stage; `docs/acceptance-policy.md` states the trust model and the OS-separation deployment requirement |
| `verify-stage` (#283) | one deterministic verification record per artifact under `ci/results/verifications/` | No approval authority. It runs the existing `approve` validators, the read-only write-set check and the stage-shaped gates; refuses an author identity/run equal to the verifier's. A record binds artifact/body/source/report/policy hashes and is replayable in a clean archive; deferred checks are named rather than passed |
| `approve-stage` (#283) | the artifact target (through the ordinary `review_checkpoint.approve()` path), one one-shot `verifier-agent` write grant, and one audit row in `ci/results/acceptance_approvals.jsonl` | A passing verification record from a *different* identity and run than the author, the current draft hash, the current signed policy hash, and `verifier-agent-allowed` for `(artifact kind, risk tier)`. Reserved kinds (`promotion`, `closure`, `risk-tier-lowering`, `policy`) and every high/critical tier stay human-required regardless of policy; a human-required or unverifiable artifact becomes a pending-human record with a `DRY=1` script and the batch continues. The audit row lists artifact hash, verifier identity, verification record id and policy hash |
| `check-stage` (#294) | **nothing** (read-only) | Replays the signed policy-pinned stage manifest, verification records, review log and approval ledger through the same validation logic as `verify-stage`/`approve-stage`, reporting per artifact `ready`/`blocked`/`pending-human`/`complete` with machine-readable reasons. An undeclared artifact is human-required; the manifest can only narrow policy authority, never widen it, and cannot delegate reserved human decisions |
| `generate-work-package` (#122/#134) | one canonical `ci/manifest/<WP>.json` plus one successful-use audit row in `ci/results/protected-writes.jsonl` | a JSON/YAML plan, validated descriptor-backed sources, explicit toolchain/target/features, and an active exact-path `write` grant for the same issue; closure-profile input is optional for manifest-first scheduling, while an existing profile constrains membership; it cannot choose another path or edit conflicting existing bytes, and G14 checks final membership against manifests tied to the accepted cluster promotion receipt |
| `scaffold-crate` (#115) | at most two files for a **declared** crate of a `mode: port` workspace: `<crate_dir>/Cargo.toml` (protected) and `<crate_dir>/src/lib.rs` (`allowed_roots`) — nothing else: no descriptor, no ledger line, no artifact, no artifact directory | **None of its own.** It records no capability, so it cannot widen its own authority: the protected manifest write requires an `authorize-write` record already active for exactly that path and issue, consumed through the same reader `write-set-check` uses, and the command refuses (exit 2, nothing written) when there is not one — naming the issuing command. The `src/lib.rs` write needs no record because `allowed_roots` already permits it, and is never overwritten once present. Both files are pure functions of the descriptor's declared `crate_dir` (there is no content flag and no target flag), so a caller can inject nothing and determinism is checkable by hash: identical bytes are `unchanged`, different bytes are refused rather than rewritten. It writes no implementation code and no normative policy or spec content — those belong to a work package through the ordinary worker/human path — and its `doctor` check is recorded rather than enforced beyond the descriptor gate, since it owns none of the files `migrate`/`accept-policy` do |
| `configure-crate` (#125/#212/#322) | one existing declared crate's build configuration under `mode: port`: its `Cargo.toml` plus, for `cargo-creusot`/`cargo-kani`, `rust-toolchain.toml`, an optional `.cargo/config.toml` creusot-std patch, and for every profile a grant-authorized or `allowed_roots`-permitted `Cargo.lock` update (for `cargo-verus`, migrating a pre-profile exact `vstd` pin on the initial event under the manifest's exact-path grant) | An active exact-path `write` grant for the same issue and manifest, and one for each changed non-manifest file unless `allowed_roots` already permits it. The command applies one typed `cargo-verus`, `cargo-creusot` or `cargo-kani` profile derived from the descriptor's tested `toolchains[]` selection, validates Cargo plus the profile's verifier, and records before/after SHA-256 hashes for every build file plus validation. It refuses missing crates or selections, conflicting dependency sources or patches, unapproved toolchain/channel repins, or validation failures; failed validation restores every original file that was written and, only when that lock write was authorized, `Cargo.lock`. An unauthorized protected lock is never written: the Cargo root is resolved first and every resolving Cargo command then runs with `--locked`, so an absent or stale lock is refused with the exact `authorize-write --path .../Cargo.lock` input instead of a transient write and restore. The lock actually retained is proved with `cargo check --locked --offline`; for Verus an unauthorized stale lock still refuses with `cargo-lock-unvalidated`. Other declared crate manifests are checked for byte preservation |

`report pilot-cluster` writes nothing (stdout only) and belongs in §4's
read-only list in every respect except that it shares the `report` verb
with three operations that do write — `report` as a *verb* is therefore
mixed-authority by report-id, not uniformly read-only or uniformly
writing; docs/cli-contract.md §6 gives the per-report-id breakdown.

None of the three `report` writes is a reviewed/promoted artifact —
`is_generated_review_projection()` (§16.5/§16.6) already refuses to let
any of these three be listed in a promotion's own `artifact_manifest`.
`extract-c-static`/`check-bridges`/`render-witness`
(docs/cli-contract.md §7) also write — `ci/results/c_static/`,
`ci/results/bridge_checks/`, a witness's declared `output.path`
respectively — under the same no-authority-required, always-regenerable
discipline as the `report` writes above; they are omitted from this
table only because they are not top-level verbs (§7), not because they
don't write.

## 6. `status`/`check` cannot approve or promote

Neither command has, or will have, any code path that attaches a `review`
block, writes to a `_promotions/` receipt, or otherwise changes an
artifact's lifecycle. `consolidated-check.schema.json`'s `next_action` can
only ever *name* a command to run next (`kind: automated-command`'s
`command` string) — the schema has no field through which `check` itself
claims to have performed that action. Producing a recommendation is not
performing it.

## 7. LLM recommendations are advisory

Any finding or next-action entry whose `authority` is `llm-advisory`
(`consolidated-check.schema.json`) carries no blocking weight on its own —
it cannot be the sole reason `result.exit_code` is non-zero. Only
`mechanized-gate` and `human-decision-pending` authorities can drive a
blocking exit code; `llm-advisory` findings are informational until a
mechanized gate or a human confirms them. This mirrors plan.md's own
Stage 0/3 discipline: LLM output is a draft proposal, never itself a
passing check.

## 8. Human checkpoints remain human

`approve <op>` requires `--reviewer` on every path (plan.md §7.2); no
future `check`/`status` output can substitute for it. A `human_decision`
entry in `project-state.schema.json` moves from `pending` to `recorded`
only through a real human review event (which `approve`/`accept-promotion`
already record via `review`/`--reviewer`), never through a mechanized gate
run reclassifying it on its own.

A `review` block on its own is also not that event (#82): it is
self-asserted data, indistinguishable on disk from a block somebody
typed. `accept-promotion` therefore proves each accepted artifact's
block against `ci/results/review_log.jsonl` -- the append-only record
`approve` writes -- and refuses the promotion when no approval entry
matches, so crossing the Stage 4.5 checkpoint still requires a real
review event, not a plausible-looking field.

That still is not sufficient, and Stage 4.5 says so: an unattended
agent can run `approve` itself, leaving audit entries no provenance
check can tell apart from a human's, and artifacts with no `review`
block at all (evidence records promoted outside any tool path) are
invisible to the check by construction. So `accept-promotion` also
requires a recorded human ruling -- `record-ruling --reviewer <name>
--verdict ratified|rejected --artifact <path>...`, appended to
`ci/results/human_rulings.jsonl` -- covering every artifact of the
accepted set at its current content. Missing, `rejected`, stale (the
file changed since the ruling) or unreadable all refuse. Like `approve`,
`record-ruling` is a human checkpoint: a human ruling on a review block
written out-of-band, or on a set promoted by hand, is recorded there,
never inferred and never supplied by the agent.

The write-grant ledger (`authorize-write`, #114) is the same kind of trail
and carries the same residual, stated rather than glossed: an entry
*appended* by someone with write access to `ci/results/` is
indistinguishable from one `authorize-write` wrote — which is a boundary
breach in its own right and is exactly what the agent-facing rule forbids.
What the trail does *not* permit is an entry edited in place: `grant_id` is
a hash of the fields the grant's authority is of (issue, path, operation,
one-shot, issuer, issuer-kind, issued-at, TTL) and the consumer recomputes
it, so a record edited to authorize a different path, issue, operation or
time under a preserved id is rejected and reported. Deleting a whole line
cannot be detected by any append-only trail; what can be, and is, is that
`authorize-write` refuses to record a grant at all when the ledger itself
sits inside a declared protected root, so a workspace cannot reach a state
where every append to its own capability trail is a boundary breach. The
consumer holds the same half of that rule, because a writer-side refusal a
hand-appended line walks straight past is not a refusal: `write-set-check`
reports every record read out of such a ledger as `ledger-protected` and
honors none of them. Without it, a grant naming the ledger's own path would
let a capability trail vouch for its own presence in a declared protected
root -- the same thing `write_set` has refused since #103, when a canonical
pipeline location was allowed to account for a file the descriptor protects.

The `work-package-generation` audit events (`generate-work-package`, #164)
share that trail and that residual, and add one of their own: an unsigned
hash ledger is *not* cryptographic authentication. Regeneration binds the
existing manifest's exact bytes to the latest event that wrote it and to the
unique preceding grant that authorized that write at its recorded instant,
so a same-package edit, a rollback to older generated bytes, a deleted file,
and a no-op that merely observed an edited file all fail closed -- but the
binding is only as trustworthy as the ledger it reads. An actor who can forge
both the ledger and the manifest can satisfy it, exactly as such an actor can
forge a grant. What the check does establish, without any signature, is that
the bytes on disk are the bytes some audited generation actually produced and
that no later run silently re-blessed different ones; restoring the last
generated bytes is the supported repair, and `--adopt-existing` records
provenance for a legacy manifest only when its bytes are byte-identical to
the fully validated candidate, so it cannot launder an arbitrary edit.

**What a write grant does not bound, stated here rather than in a
readme.** `--one-shot` binds one exact file instead of a standing grant for
the TTL, and `write-set-check` reports the write it authorized as `spent`
while the grant itself stays `active` until it expires. That is an
*attribution*, not a consumed count: a workspace snapshot observes which
files exist, not how many times each was written, so no read-only consumer
can tell the write a one-shot grant authorized from a later edit to the same
file. The report says so in `details` on every surface that carries it, and
the grant's TTL is what bounds the attribution.
Recording a consumed count would require the consumer to write, and the
read-only guarantee is the one §4's `mutated_workspace: const false`
makes machine-checkable -- so the honest option is to report the limit, not
to spend a stronger guarantee on it. A grant's *window* is bounded at both
ends and recomputed on read: `now >= expires_at` is `expired`, `issued_at`
after the run's clock is `not-yet-issued`, and both authorize nothing while
being reported rather than dropped.

**What a scaffold does not bound, stated here rather than in a readme.**
`scaffold-crate` (#115) writes one protected file on the strength of a grant,
and the honest limit is that it cannot *count* what happened afterwards either.
Its own determinism guarantee is about the bytes it emits, not about the file's
history: a manifest already holding different bytes is refused, but a manifest
rewritten after the scaffold by any other route is indistinguishable from one
nobody touched, because a workspace snapshot observes which files exist, not how
many times each was written — the same residual `--one-shot` carries above, and
it is why the command never overwrites rather than offering a `--force`. Nor
does the scaffold constrain *use* of the crate afterwards: it declares no
behaviour and no dependency, so whether the resulting crate builds is the work
package's question, decided by Stage 7 and the gates, not by this command's
`cargo` opinion (there is no `cargo` here at all — the `manifest` check
re-parses the emitted bytes as TOML and compares them, which is a weaker
guarantee than a build and is reported as exactly that).

**Existing Cargo profile edits have a dedicated writer.**
`configure-cargo-profile` updates only the typed settings named for one
workspace-root `[profile.<name>]` table, requires an active exact-path grant
for `Cargo.toml`, and validates both the TOML merge and Cargo's manifest
metadata. Its audit event records the issuer, issue, profile, requested
values, and validation result. It does not copy diffs, commits, or rollback
content into Ligature's ledger: Git provides those operations. If Cargo
validation fails, the command restores the original file before refusing.

**Existing crate manifests use a crate-scoped profile command.**
`configure-crate --issue N --crate <name> --profile <profile>` selects one
existing crate named by the port descriptor, and the grant must cover exactly
that crate's `Cargo.toml` (plus one for each changed non-manifest build file
unless `allowed_roots` already permits it). `cargo-verus` adds only the exact
toolchain-matched `vstd` pin (migrating an existing pre-profile exact `vstd`
pin on the initial event under the crate manifest's exact-path grant, while
unpinned values and conflicting post-profile pins refuse),
`package.metadata.verus.verify = true`, and the `cfg(verus_only)` lint entry. `cargo-creusot` and `cargo-kani` resolve the
descriptor's tested `toolchains[]` selection covering the crate: Creusot pins
the pair's exact `creusot-std`, writes the selected Rust channel, optionally
patches `creusot-std` to the matrix wrapper's `share/creusot-std`, and declares
`cfg(creusot)`; Kani writes no verifier dependency, writes the selected Rust
channel, and declares `cfg(kani)`. Each audit records before/after hashes for
the selected manifest, the workspace manifest, every other existing declared
crate manifest, every profile build file, and `Cargo.lock`. It reports
successful Cargo metadata/check/test, the profile's verifier query or Verus
verify/build, and build-file preservation. An unauthorized lock write is
refused without repair; a grant-authorized or `allowed_roots`-permitted update
is kept. The retained lock is then proved with
`cargo check --locked --offline`; an unauthorized stale or absent lock that
cannot satisfy it refuses with the exact `Cargo.lock` grant input rather than
recording the transient lock as validated (`cargo-lock-unvalidated` for Verus,
`cargo-lock-unauthorized-change` for the other profiles). The printed diff and
durable history remain in Git.
`doctor` reconciles the recorded build files by path across the workspace's
authorized events: a root `Cargo.lock` or `rust-toolchain.toml` shared by two
member crates is judged against the latest authorized update, not the first
crate's superseded hash. The first observation of a path establishes the
baseline; afterwards only a newer update that records a usable exact write
grant (or lies under `allowed_roots`) and changes the before/after hash may
move it. An unchanged observation is a report, not a new baseline, so a
successful reconfiguration that merely sees an out-of-band lockfile write
cannot bless it. An event with no usable exact write grant cannot supersede an
earlier audit, unaudited drift is still reported, and each crate's toolchain
selection is checked independently.

## 9. Witnesses and differential agreement falsify, never prove

Per plan.md §16 (G18/G19/G20) and the codebase's own repeated discipline
(`witness_renderer.py`: "fail loudly, never substitute"; G19: regenerate
and compare `value_hash`, never `render_hash`): a witness or a differential
test that AGREES with an expectation is evidence the expectation was not
falsified in this instance, not a proof of universal correctness or
equivalence. `project-state.schema.json` keeps `generated_observations`
(witness summaries: determinism, degeneracy) structurally separate from
`obligations[].achieved_assurance` for exactly this reason — nothing in
either schema lets a witness observation stand in for an assurance
dimension.

## 10. Binary attestation is specified here, implemented under #57

`project-state.schema.json`'s `binary_identity` object (`verified`,
`content_hash`, `version`) is the shape #57's `ligature version --verify`
and `doctor` populate. **Implemented by #57.** A packaged zipapp reports
`verified: "true"` only after recomputing its own content hash and matching
the embedded build attestation, and the interpreter/platform contract;
`verified: "unknown"` remains the only honest value from a source checkout
(`python3 scripts/pipeline.py`, no build hash to check). The same build
identity is pinned by the installed descriptor's `gate_integrity` under the
`@adjudicator` entry; an unattested or mismatched adjudicator fails closed.
See `docs/packaging.md`, whose §4 states the boundary explicitly:
`verified: "true"` is a self-consistency and pin-persistence check, not a
signature against a root of trust outside the archive -- it catches a
binary swapped in after `ligature init`, not a compromised binary at the
first `init` itself.

## 11. Assumption-registry migration is specified under #59

Nothing in this task's schemas or CLI contract invents assumption-registry
resolution, dual-resolution of legacy `boundary_id`/`tracking_issue`/
`assumption_hash` composites, or the phase A-D migration sequence — all of
that is #59's own scope. Where `project-state.schema.json` or
`consolidated-check.schema.json` need to reference an assumption
(currently: nowhere directly — obligations reference `obligation_id`, not
assumption identity), #59 extends these schemas with its own minor version
bump rather than this task guessing its shape now.

**Implemented by #59.** `docs/assumption-registry-schema.json` (v1.0) and
`scripts/assumption_registry.py` add the registry, phase-B dual-resolution
with a non-blocking deprecation finding for the legacy composite, phase-C
`ligature migrate --assumptions` reference rewriting (generated work-package
manifests only; reviewed boundary content is never auto-rewritten), and the
phase-D version mechanism (`ASSUMPTION_REF_LEGACY_REMOVAL_VERSION`).
`status`/`check` themselves still need no assumption field: the new G21
gate runs in `validate` and does not change either output schema.

## 12. Ambiguities explicitly deferred

- Exact `required_assurance`/`achieved_assurance` dimension vocabulary
  (`project-state.schema.json`'s `assurance_dimension.dimension` is an
  open string, not a closed enum) — #56 owns closing it once the real
  computation exists to enumerate against.
- Whether `check`'s gate-discovery is purely descriptor-driven or also
  consults installed-manifest state — #56.
- The real shape of `--json`'s relationship to the human-readable form
  (same command, `--json` flag, vs. separate rendering path) — #56.
- ~~Packaged-resource discovery replacing `Path(__file__)` (named directly
  in `docs/implementation-inventory.json`'s `vendored_runtime_assets`
  entry for `vendor/concept-to-code/schemas/spec.schema.json`)~~ —
  resolved by #57: every such lookup now goes through
  `scripts/resources.py`, which uses `importlib.resources` from a zipapp and
  the repository root from a source checkout. See `docs/packaging.md`.
- The ownership-manifest three-way-comparison mechanics
  (`installation_manifest` here only models the STATE such a manifest
  produces, not how it's computed or stored) — #58.
