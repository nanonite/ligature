# Ligature CLI contract — grammar v1.0

Chainlink #55. This is the stable public surface `ligature` (the future
packaged binary, #57) and `python3 scripts/pipeline.py` (today's source
checkout entrypoint) both commit to. The real `status`/`check` bodies were
implemented by #56; `init`, `doctor`'s install diagnostics, and `migrate`
by #58; `version` and `doctor`'s binary attestation by #57. This
document specifies the grammar and the mapping every registered
`pipeline.py` subcommand (`scripts/pipeline.py:build_parser()`,
cross-checked by `tests/test_inventory_drift.py` and
`tests/test_cli_contract.py`) resolves to, so the remaining bodies are
implemented against a fixed target instead of inventing one mid-build.
The current per-command exit outcomes and `--json` support are indexed in
`docs/exit-code-contract.md`; that matrix records observed dispatcher
behavior separately from the shared target code vocabulary.

Module and function names (`scripts/*.py`, `cmd_*`) are explicitly **not**
frozen by this contract — only the strings in the tables below are public
API. A future rename of `scripts/gate_g14.py` or `cmd_gate_g14` is an
internal refactor; a rename of `gate g14` is a breaking CLI change.

## 1. Grammar

Two levels: `ligature <top-level-verb> [<argument>] [flags...]`.

```
ligature init [--mode greenfield|port]      # #58
ligature doctor                              # #57/#58
ligature doctor acceptance [--strict] [--policy PATH] [--json] [--role author|verifier|owner]  # #285/#306/#303 -- OS-separation deployment check: separation-mode (os-user|registered-agent), writable policy/descriptor/ledgers, same-user verifier runs or unregistered/role-mismatched/identity-conflicted registrations, registrations without activity, SSH_AUTH_SOCK signing-key exposure, ssh-keygen, and the missing/malformed/mismatched allowed-signers anchor (#288); `--role` checks one role's profile instead (#303)
ligature version [--verify]                  # #57
ligature toolchain list|show|plan|lock|check [--json]  # #174 -- tested verifier matrix + per-root reproducible Nix toolchains
ligature schema list [--json]                # #157 -- inspect schemas packaged with this binary
ligature schema show <name> [--json]         # #157 -- inspect one bundled schema and its related schemas
ligature schema export <name> --output <path>  # #157 -- write a build-pinned, self-contained schema export
ligature contract [--json]                    # #167 -- print this build's bundled per-command CLI contract
ligature status [--json] [--revalidate]      # #56/#166 -- project state; Kani reruns are explicit
ligature check [--json] [next] [--issue N] [--no-revalidate]  # #56/#227 -- consolidated gate run + next action; --no-revalidate reads recorded Kani evidence without rerunning it
ligature write-set-check [--json] [--issue N]  # #77, #103, #114 -- read-only write-set conformance
ligature authorize-write --issue N --path P --op K --issuer <name> [--issuer-kind human|supervisor|verifier-agent] [--one-shot] [--verification PATH]  # #114/#283 -- record one issue-scoped capability for a sanctioned protected-root write
ligature scaffold-crate --issue N --crate <name>  # #115 -- deterministic Cargo.toml + canonical src skeleton for a missing declared crate of a port-mode project
ligature configure-crate --issue N --crate <name> --profile cargo-verus   # #125 -- configure an existing declared crate's Verus Cargo profile
ligature configure-crate --issue N --crate <name> --profile cargo-creusot # #212 -- Creusot build profile from the descriptor's tested selection
ligature configure-crate --issue N --crate <name> --profile cargo-kani    # #212 -- Kani build profile from the descriptor's tested selection
ligature configure-cargo-profile --issue N --profile <name> [typed settings...]  # merge authorized Cargo profile settings into the workspace-root manifest
ligature generate-work-package --plan <path> --issue N --toolchain <value> --target <triple> [--feature <name> ...] [--regenerate] [--adopt-existing]  # #122/#164 -- derive and authorize ci/manifest/WP-*.json from validated workspace authority; --regenerate atomically updates this package's own existing generated manifest
ligature migrate-work-package --upgrade --issue N [--grant-id GW-ID] [--json]  # #328 -- grant-bound upgrade of legacy bare functions in the issue's uniquely identified manifest
ligature accept-policy --reviewer <name> [--version <name>@<major>.<minor>]  # #78, #113 -- record a reviewed governance change
ligature sign-acceptance-policy --reviewer <name> --allowed-signers <file> (--signing-key <key>|--signature <file>|--print-signing-payload) [--signer <id>] [--policy <path>] [--reviewed-at YYYY-MM-DD]  # #283/#285/#287/#288 -- human-sign one stage acceptance policy with ssh-keygen (namespace ligature-policy), anchor the allowed_signers hash in the descriptor, and record the signed row. File arguments resolve against the invoking directory. Print mode names the pinned --reviewed-at on stderr and refuses --signing-key/--signature
ligature revoke-acceptance-policy --reviewer <name> --reason <text> --allowed-signers <file> (--signing-key <key>|--signature <file>|--print-signing-payload) [--signer <id>] [--policy <path>] [--revoked-at YYYY-MM-DD]  # #291 -- human-sign a revocation of one policy pin; the path fails closed to human-required until a fresh signature re-activates it. An automation identity cannot run it
ligature spot-check-approval --verification-id VR-... --batch-id <batch> --decision confirm|reject --reviewer <name> --allowed-signers <file> (--signing-key <key>|--signature <file>|--print-signing-payload) [--signer <id>] [--reviewed-at YYYY-MM-DD] [--json]  # #291/#293 -- record a signed human confirm/reject over an approval selected by a closed commit-reveal sampling batch; a reject is terminal and lists the policy's approvals/grants for re-review
ligature spot-check-batch --stage open|seal|close --batch-id <batch> --reviewer <name> --allowed-signers <file> (--signing-key <key>|--signature <file>) [--secret-file <file>] [--candidates <file>] [--policy PATH] [--reviewed-at YYYY-MM-DD] [--json]  # #293 -- human-controlled commit-reveal sampling: open commits to a 256-bit secret, seal freezes the ordered candidate manifest, close reveals the secret and selects candidates by HMAC-SHA256 below rate*2^256
ligature acceptance-audit [--policy PATH] [--json]  # #291/#293 -- read-only report of every verifier-agent approval and grant with artifact/verification/policy/grant ids and signed spot-check/revoked/sampling status
ligature register-agent --role author|verifier --identity ID --run RUN [--model M] [--policy PATH]  # #306/#309 -- append a self-hashed declared-role row to ci/results/agent_registrations.jsonl before acting; required in the signed policy's registered-agent separation mode (self-declared, not tamper-resistant). Refuses the descriptor/policy human reviewer identity (honouring global --descriptor and --policy) and warns if either check could not be loaded
ligature verify-stage <stage> [--artifact PATH ...] [--decisions PATH] [--author ID --author-run RUN --verifier ID --verifier-run RUN] [--policy PATH] [--risk-tier TIER] [--report PATH ...] [--gate g18|g20|g9|r1-g16 ...] [--json]  # #283/#284/#285/#296 -- deterministic, replayable acceptance checks; records author/verifier uid+username; the policy derives the risk tier, --risk-tier may only restate or raise it; stage-8a --decisions verifies one call-site decision batch
ligature approve-stage <stage> --issue N [--artifact PATH ...] [--approver ID --approver-run RUN] [--policy PATH] [--risk-tier TIER] [--json]  # #283/#284/#285/#291/#292 -- policy engine: derived-tier two-key approval with OS-uid separation or a pending-human DRY=1 step; verifier-agent-allowed and clean-mechanical-pass auto artifacts; a signed spot_check_rate routes deterministic samples to a human
ligature check-stage --stage ID [--artifact PATH ...] [--policy PATH] [--json]  # #294 -- read-only stage manifest replay: per-artifact ready|blocked|pending-human|complete with machine-readable reason codes; never writes or widens policy authority
ligature accept-fixture-value --path <descriptor-field> --reviewer <name>  # #145 -- explicitly retain one unchanged shipped fixture value
ligature promote-evidence <target>           # #79 -- mechanically promote a staged evidence draft
ligature record-ruling --reviewer <name> --verdict ratified|rejected --artifact <path> [--issuer-kind human]  # #82 -- the human-ruling gate accept-promotion enforces; always human (#292)
ligature decide-callsites --decisions <file> --reviewer <name> [--issuer-kind human|verifier-agent] [--verification-id VR-...] [--policy PATH] [--decided-at YYYY-MM-DD]  # #211/#292 -- record Stage 8A risk tiers and their provenance; verifier-agent only for low-tier decisions under a signed policy
ligature reduce-scope --cluster <name> --work-package <WP> --function <path>|--obligation <id> [--function ...|--obligation ...] --reason <text> --capability-gap <text> --evidence <path> --verifier creusot|kani|verus --tool-version <version> --reviewer <name>  # #232/#238 -- record an unverifiable region (human checkpoint)
ligature restore-scope --reduction-id <SR-ID> --evidence <path> --tool-version <version> --reviewer <name>  # #232/#238 -- widen a reduced region back under a strictly newer pin (human checkpoint)
ligature extract-scope --cluster <name> [--compiler-evidence <path>] [--out <path>] [--check]  # #218 -- compute one cluster's reviewed scope/reachability result; --check recomputes and fails closed on stale or altered evidence
ligature run-verifier [--work-package <WP>] [--verifier creusot|verus|kani] [--run-id <id>] [--fetch-cache] [--dry-run] [--check <run.json|dir>]  # #219 -- resolve one verifier run from the manifest and execute it in isolated build/proof/config roots with pinned inputs and an atomic run record
ligature export-verifier-run --run <run.json|dir>  # #256/#258 -- read-only version record JSON to stdout; redirect stdout yourself to retain it
ligature check-verifier-run --run <run.json|dir> [--expected <export.json>] [--json]  # #256 -- recompute a run's native configuration digest, input/output/producer-provenance bytes and cache listing; 0 complete match, 1 mismatch/incomplete, 2 usage
ligature record-assurance <work-package> --proof <obligation>=<path> [...]  # #87 -- assemble a work package's assurance report from verifier evidence
ligature record-assurance <work-package> --bridges-only  # #141 -- assemble a no-guarantee package report from passing G9 bridge records
ligature record-assurance <work-package> --verus-json <output.json> --verus-function <obligation>=<func-details-key> [--verus-input-domain <obligation>=<domain> ...]  # #129/#246 -- ingest Verus's official per-function JSON results; a minimum_scope.input_domain needs an explicit declared domain because the JSON exposes no requires clause
ligature record-assurance <work-package> --kani-crate <package-dir> --kani-harness <obligation>=<harness> [...]  # #132/#133/#140 -- resolve and rerun a manifest-named Kani 0.68 harness, then record its bounded result
ligature record-assurance <work-package> --external-result <obligation>=<path> [...]  # #171/#329 -- ingest a versioned external-tool observation or behavioural-parity replay result declared in the project descriptor
ligature validate <artifact-kind> <target>   # deterministic, per-artifact
ligature gate <gate-id> [--json]             # deterministic, cross-artifact; JSON supported for g14 and r1-g16
ligature draft <artifact-kind> <target>      # Stage 0/3, write-set preflight, then one-shot LLM
ligature approve <operation> <target...>     # human checkpoint
ligature migrate [--upgrade|--prune|--force <path>]  # #58 installed-file recovery
ligature migrate --assumptions [--apply --reviewer <name>]  # #59 phase-C reference migration
ligature report <report-id>                  # extension verb, see §3
```

`report` is one addition beyond the ten verbs #55's own issue text names.
It exists because four of today's real commands (`select-pilot-cluster`,
`measure-gold-set`, `generate-feature-ledger`, `generate-contact-sheet`)
are none of validate/gate/draft/approve/check: each produces a
**human-facing artifact or ranking that is not a pass/fail gate, not an
artifact validator, and never itself subject to promotion/review**.
Forcing them under `check` would misrepresent one-time planning output
(pilot-cluster ranking) and standing review surfaces (the contact sheet)
as part of `check`'s per-run gate loop; giving them no top-level verb at
all would violate #55's own instruction not to silently lose reporting
commands. `report` is the minimal, explicitly justified extension, and
every verb still has exactly one job.

`schema` is an offline inspection surface for the JSON Schema documents
shipped in the installed binary. `schema list` reports their stable catalog
names, schema versions, exact document hashes, packaged resource paths, and
the Ligature/adjudicator identity. `schema show <name>` prints the schema
document plus any related bundled schema documents; `--json` returns a
versioned envelope. `schema export <name> --output <path>` writes that same
self-contained envelope and refuses to overwrite an existing path. The
envelope's `schema.document` field is the exact JSON Schema; the surrounding
metadata pins it to the installed Ligature version and attested binary. For
example, the closure-profile and degradation-record schemas are each shown
with the other schema included as a related resource. The catalog comes from
the binary's bundled inventory, so these commands work offline and users do
not need to guess checkout-internal paths.

`toolchain` is the tested-compatibility and reproducible-environment surface
(chainlink #174). `toolchain list` prints a versioned matrix of the verifier,
Rust, solver/support-tool, platform and source/content pins this release was
actually exercised against, with each result classified `intake-only`,
`synthetic`, or `project-level` and every entry carrying its exclusions.
`toolchain show <entry-id>` prints one entry and its retained evidence
links/hashes. `toolchain plan` resolves a descriptor `toolchains[]` selection
(or `--entry`) to the exact matrix entry, rechecks the Creusot /
`creusot-std` pair, and prints the selection's source identity and Nix lock/source identity.
`toolchain lock` prints that lockable Nix input/lock or content-addressed
store document, and
`toolchain check` validates every descriptor selection plus any declared
committed `flake.lock`. The commands are read-only: no workspace file is
written and Nix is never invoked. A matrix entry is a measurement, never an
upstream support guarantee; `version`/`doctor` also report the same matrix,
and a later release publishes a new matrix rather than editing or relabelling
an already-attested zipapp.

**Implemented by #245.** That same matrix is now the supported-version
table, not merely an informational one. Every *used* verifier must be
installed at exactly a tested, selectable entry's version: "exact" means the
installed executable's own reported version string equals a supported entry,
never a prefix or a semver-compatible neighbour. A project uses a verifier
when its descriptor declares a `verifier_backends` entry or a `toolchains[]`
selection, or a work-package manifest names it through a guarantee or bridge
precondition harness; a project that uses none is never asked to install
one. `doctor` prints a `Verifier versions:` section and exits **1** for an
absent or unsupported used verifier; `check` emits a high-severity
`verifier-version` finding, so its normal blocking-findings exit applies.
`run-verifier` resolves the installed version before doing any work,
`--dry-run` reports an absent/unsupported pin as a pending
`verifier-version-unsupported` warning, and execution refuses with that
stable code before creating a run root or invoking Cargo. A matrix entry may
carry an optional `binary_sha256`; when it does, a same-version executable
with a different hash is a finding (`verifier-binary-unsupported`). The hash
is never required. The table is upgrade-only: there is no downgrade path,
and an older installed verifier is unsupported rather than "compatible
enough".

The verbs added since are of one kind each, and are named here so the
grammar is not read as a frozen list: `promote-evidence` (#79) and
`record-assurance` (#87) each own one promotion or projection no existing
verb could perform; `record-ruling` (#82) and `accept-policy` (#78/#113)
each own one explicit human checkpoint on an artifact the pipeline cannot
promote without it; `write-set-check` (#77/#103) and `authorize-write`
(#114) are the write-set pair — one read-only conformance report, one
record of the capability that report consumes — and `authorize-write`
exists because #103's enforcement left a *sanctioned* protected-root write
with no route out (§8). `scaffold-crate` (#115) is the generator that
record then feeds: a port-mode pilot whose declared crate does not exist
has no manifest, so nothing downstream can run, and the only supported
bootstrap was a human hand-writing a protected-root file.
`decide-callsites` (#211) is the missing writer for G16's medium tier:
before it, a human risk decision existed only as two fields hand-edited
into a regenerated report, with no ledger entry, reviewer identity or
rationale — so it was indistinguishable from any other edit to a
generated file. `generate-work-package`
(#122) consumes the same bounded capability to create the canonical Stage 7
manifest from validated authority. None of them is a supervisory verb, and
none changed the two-level grammar.

**Agent-run stage acceptance (#283, hardened by #284, attested by #285, anchored by #287).**
`sign-acceptance-policy` is the one human act per project/stage: it stamps
the protected policy's `review` block, signs the canonical policy row with
`ssh-keygen -Y sign -n ligature-policy`, pins the `allowed_signers` content
and appends the signed row to `ci/results/acceptance_policy.jsonl`. The
signer list is anchored by the descriptor's
`write_set.acceptance_allowed_signers_sha256`, so a row that carries its own
attacker key set is refused even when it is correctly signed by that key.
`--print-signing-payload` emits the exact bytes to sign for an external
`ssh-keygen -Y sign`; signing-input file arguments resolve against the
invoking directory. A missing ssh-keygen or an unverifiable signature is
refused before anything is written; a pre-#285 hash-only row is never
authority. `verify-stage` is read-only with respect to artifacts and writes
only deterministic verification records under `ci/results/verifications/`;
it reuses the existing validators, write-set check and gates, and records
the author's and verifier's OS uid/username. Records that predate that
evidence are skipped as needing a re-verify rather than failing the batch.
`approve-stage` is the policy engine: for a
`verifier-agent-allowed` artifact it requires a passing verification record
from a different identity/run **and OS user**, validates the draft and both
hashes before minting a one-shot `verifier-agent` write grant for the exact
path (so a refusal leaves no live grant), then promotes through the ordinary
`review_checkpoint.approve()` path and appends the audit row last. Chainlink
#292 implements `auto-on-mechanical-pass` for the five low-tier stage-artifact
kinds only: the same two-key path, but every implemented check must have
passed and no deferred check may be recorded as passed. A
`human-required` artifact, a same-user verification, a missing/stale/tampered
verification record or a failed check becomes a pending-human record with a
`DRY=1` preview script and does not stop the rest of the batch.
`doctor acceptance --strict` reports the deployment gaps that would make
that separation fictional. #284 makes the risk
tier a product of the signed policy (`artifact_risk_tiers`, highest match
wins, else `default_risk_tier: high`); `--risk-tier` may only restate or raise
it, and the caller cannot lower a high-mapped artifact to agent approval.
With no policy file every artifact is `human-required`, which is the pre-#283
behaviour. The trust model and deferred slices are in
`docs/acceptance-policy.md`.

**Registered-agent separation mode (#306).** `separation` is an optional
field in the human-signed acceptance policy: `os-user` (default, today's
hardened behaviour) or `registered-agent` (single-account setups). In
`registered-agent` mode each agent runs `ligature register-agent --role
author|verifier --identity ID --run RUN [--model M]` before making
ligature-related changes, appending a self-hashed row (registration id, role,
identity, run id, model, registered_at, uid/username, pid, ppid, process
start time) to `ci/results/agent_registrations.jsonl`. `verify-stage`,
`approve-stage`, the low-tier `decide-callsites` lane, the grant reader and
`check-stage` require a matching author and verifier registration that
predates the verification record, distinct identities and run ids, a
descriptor-declared verifier and no human-reviewer identity (and one identity
cannot register under both roles); refusals carry structured
`registered-agent-*` codes and a `register-agent` remedy, except a dual-role
identity conflict, whose remedy is a distinct identity. Verifier-agent
approval is allowed only at `low` tier and the loader refuses a zero
`spot_check_rate`; call-site and auto-on-mechanical-pass keep their existing
limits and reserved/high/critical/promotion/closure stay human. Approval rows
and `acceptance-audit` list the author/verifier registration ids.
`doctor acceptance` reports `separation-mode: registered-agent`
(self-declared, not tamper-resistance) or `os-user`, unregistered or
role-mismatched verification records, identity-conflicted records in their
own `identity_conflicts` bucket (distinct-identity remedy), registrations
without activity and `SSH_AUTH_SOCK` signing-key exposure. The hard boundary remains the human
key (policy signature, spot-check confirm, revocation): protect it with a
passphrase, `ssh-agent` confirmation or hardware token and keep
`SSH_AUTH_SOCK` out of agent environments.

**Role profiles (#303).** `doctor acceptance --role author|verifier|owner`
checks the permissions that one role has against that role's profile: the
paths it must write, and the paths it must not write, own, or be able to
replace (a rename or unlink through a writable parent). It also reports an
inherited socket, a readable policy signing key, root (uid 0), and, in
`registered-agent` mode with the lane active, a missing author or verifier
registration, a pair of registrations that share an identity or run id, or an
undeclared signing key. In `registered-agent` mode the author and verifier
profiles do not check the OS write set. Without `--role` the report is
unchanged. `--role` without the `acceptance` section is a usage error (exit 2).
The text and JSON reports state that doctor cannot prove host integrity: it
reads only what the running account can see. The reference Linux deployment is
in `docs/acceptance-policy.md`.

**Revoke, spot-check and audit (#291).** `revoke-acceptance-policy` is a
human-only signed withdrawal of one policy pin: it appends a signed
revocation to the policy ledger, so `load_policy` returns no rules
(everything human-required) and every verifier-agent grant under that policy
stops being backed until a fresh `sign-acceptance-policy` re-activates the
path. A policy field `spot_check_rate` (0..1, default 0) makes `approve-stage`
sample each passing approval deterministically from
`sha256(verification_id, policy_sha256)`; a selected approval becomes a
pending-human step and is never auto-approved. `spot-check-approval` records
the human's `confirm`/`reject`; a reject lists every approval and grant under
that policy hash for re-review. `acceptance-audit` is the read-only report of
those approvals and grants, with spot-check and revoked status. Lowering the
rate, changing the policy, or revoking it without the corresponding
human-signed row is refused by the hash pin and the signer-list anchor.
`decide-callsites --issuer-kind verifier-agent` shares the same sample; it
validates the lane and batch consumption first, and a reject is terminal for
that exact binding (chainlink #297).
`decide-callsites --decisions <file>` resolves a relative `<file>` against
`--workspace` (the workspace root), not against the invoking directory, in
both `decide-callsites` and `verify-stage stage-8a --decisions`; the resolved
path must remain inside the workspace or the command refuses it.

**Auto-on-mechanical-pass and low-tier call-site decisions (#292).**
`auto-on-mechanical-pass` is implemented only for `concept`, `boundary`,
`interaction`, `bridge` and `witness` at `low` risk; the loader refuses it
for evidence, call-site decisions, promotion/closure/policy/risk-tier
lowering and every medium/high/critical tier. `approve-stage` still requires
the OS-separated verification record and one-shot grant, and additionally
requires every implemented check to be `pass` (a `not-applicable` gate is not
a pass) with no deferred check recorded as passed.
`decide-callsites --issuer-kind verifier-agent --verification-id VR-…
--policy PATH` records low-tier call-site decisions only, under a signed
`callsite-risk-decision/low → verifier-agent-allowed` rule and a passing,
OS-separated low-tier verification under that same policy. The review block
and ledger entry carry the verification id and policy hash; the signed
`spot_check_rate` can route the decision to a human confirm. Chainlink #297
moves that deterministic sample behind the whole lane and consumption
preflight, makes a `reject` terminal for its exact binding, and fails closed
on a malformed spot-check ledger. Medium/high/
critical call-site decisions, `record-ruling` and `accept-promotion` remain
human-only regardless of policy.

**Stage manifest and `check-stage` (#294).** An optional
`specs/stage-manifest.json`, pinned by digest in the signed acceptance policy,
declares per stage/artifact-kind producer/verifier/approver roles, required
checks, permitted paths, predecessor artifacts and hand-off evidence.
`verify-stage` and `approve-stage` enforce the declaration through shared
validation (descriptor-authorized identities, author/verifier/run/OS-user
separation, required checks and prerequisite hashes) and treat a missing
declaration as human-required. A manifest can only narrow policy authority,
never widen it, and cannot delegate reserved human decisions. `check-stage
--stage <id> --json` is read-only and replays existing evidence to report
`ready`/`blocked`/`pending-human`/`complete` with reason codes and a next
action; exit 0 when all complete/ready, 3 when pending-human with nothing
blocked, 1 when blocked or manifest/evidence is invalid.

**Separate policy lanes (#295).** `policy_decision()` requires a
keyword-only lane. `ARTIFACT_APPROVAL` (used by `approve-stage` and both
`write_authorization` checks) honours only the five stage-artifact kinds;
`CALLSITE_DECISION` (used by `decide-callsites --issuer-kind verifier-agent`)
honours only `callsite-risk-decision` at `low` tier and is never
`auto-on-mechanical-pass`. Asking in the wrong lane returns
`human-required`, so a call-site rule cannot approve a draft or back a write
grant and an artifact rule cannot mint call-site authority. An omitted or
unknown lane is refused. The signed policy schema and signature format are
unchanged.

**Unverifiable regions (#232/#238).** `reduce-scope` and `restore-scope`
own the two audited halves of one operation: narrowing a cluster's verified
scope when a pinned verifier turns out unable to handle part of it, and
widening it back when a newer pin gains that capability. Both append one
entry to `ci/results/scope_reductions.jsonl`, validated against
`docs/scope-reduction-schema.json` and hash-chained to the prior entry.
They write only that ledger — never a manifest; `generate-work-package`
(and `--regenerate`) verifies the active entries, subtracts their
functions/obligations/provided guarantees from the derived manifest, and
records the reduction ids in `provenance.scope_reductions` and the
protected-writes audit event (#239), and `check`/`status`/`gate g14`
report them as scope-reduced, never as covered (#240). Restoring a
reduction removes it from the active set, so the next regeneration
re-adds the region. `reduce-scope` requires a canonical
`ci/manifest/<work_package>.json` that actually declares every named
function/obligation, plus a workspace-relative evidence file whose SHA-256
is pinned. `restore-scope` takes no region arguments: it copies the region
from the reduction it names, refuses an unknown, restore-entry or
already-restored id, re-verifies that the reduction's evidence still
hashes to its recorded value, and refuses unless `--tool-version` is
strictly newer than the reduction's — Ligature is upgrade-only, so there
is no downgrade path. Both are human checkpoints like `record-ruling` and
`accept-policy`: `--reviewer` is required, has no default, and an agent
must never run them on a human's behalf.

**Degradation record vs unverifiable region (#241).** These are two
different mechanisms, and neither substitutes for the other. A
*degradation record* (`specs/_closure/<cluster>.degradation.json`) excuses
a failing closure **condition** (`failed_conditions` is a closed enum of
condition keys such as `single_verifier_system`) for a cluster that stays
whole: the cluster keeps the same functions and obligations, G14 still
evaluates that scope, and an accepted record releases it as `degraded`,
never as `closes`. It cannot drop an obligation or function; there is no
vocabulary in it for "the proof is missing". An *unverifiable region*
removes specific functions and/or obligations from the cluster's declared
scope because the *pinned* verifier cannot handle them, and names every
removed member in `ci/results/scope_reductions.jsonl`. It is not a closure
condition and is never treated as one: a recorded reduction explains a
member the regenerated manifest no longer declares, and the members are
reported as **scope-reduced** — named with the recorded verifier, pin and
capability gap — never as covered or achieved. A cluster with an active
region is `blocked`; with its own accepted degradation record it is
released as `degraded` and the region stays visible in the summary and
JSON. A downstream cluster that needs a guarantee in another cluster's
region is a separate decision (see below). "Scope-reduced" is a state of
the *obligations and report*, not a new `closure_kind` and not a synonym
for `degraded`: a cluster can be scope-reduced while still `blocked`, and
a `degraded` cluster with no active region is not scope-reduced.

**Degradation targets and the CG3 ceiling (#253/#254).** `affected_edges`
locates the shortfall on a real target, spelled `boundary:<id>`, `bridge:<id>`
or `obligation:<id>` (a bare legacy id is accepted only when it resolves to
exactly one kind). An obligation is a real target when a cluster-local gap —
the normal Kani CG3 case — has no boundary or bridge artifact; never invent
an edge to fill the array. `validate-closure` cross-references every entry
against real workspace artifacts; `gate-g14` then requires the target to be
**associated with this cluster's own scope**. A bridge is in scope only when
an in-scope work package's `required_preconditions_to_establish[]` names it;
a boundary only when an in-scope bridge's `boundary_id` or an in-scope
manifest's `trusted_assumptions[].assumption_ref.boundary_id` names it. The
scope includes the required-guarantee closure and `depends_on` dependencies,
so a legitimate dependency target stays valid while a genuine artifact owned
only by a sibling cluster — or an id whose association is ambiguous — refuses
the record and keeps the cluster blocked. A record naming
`generic_callees_type_universal_or_creusot_owned` (or declaring
`capability_gap: CG3`) must use `ceiling: per-instantiation`; `harness-tested`
is CG1's ceiling and is not a synonym. The G14 `--json` report's
`degradation.affected_edges` shows the targets the accepted record names.

**Upgrade-only (#241).** Ligature supports verifier-version upgrades only;
there is no downgrade path. "Degradation" always means narrowing the
verifier scope of the codebase, never switching to an older tool or
contract version. A region's `tool_version` may be superseded only by a
strictly newer pin, and a restore requires evidence captured under that
newer pin; `restore-scope` refuses anything else. Reverting a verifier or
a contract to make an unverifiable region provable is not a supported
route.

**Worked example: Kani 0.67.0 and `pshufb` (#241).** In `snappy-verus-kani`
(#187, Ligature 1.6.1), Kani 0.67.0 / CBMC 6.8.0 verifies 16 harnesses over
a ported model but cannot lower the real SSSE3 `pshufb` intrinsic, so
`ssse3_pshufb_matches_model` fails on the intrinsic and the optimized
`IncrementalCopy` path can be covered only as a bounded model. A human
records the region (an agent may prepare the command; a human runs it):

```sh
ligature reduce-scope --cluster snappy-core \
  --work-package WP-SNAPPY-KANI-001 \
  --function snappy::incremental::copy_optimized \
  --obligation OBL-SNAPPY-SSSE3-PSHUFB \
  --reason "Kani 0.67.0/CBMC 6.8.0 cannot lower the SSSE3 pshufb intrinsic; only a bounded model of the optimized IncrementalCopy path is covered." \
  --capability-gap kani-ssse3-intrinsic-lowering \
  --evidence analysis/intake/kani-attempt.log \
  --verifier kani --tool-version "kani 0.67.0 / CBMC 6.8.0" \
  --reviewer alice
ligature generate-work-package --plan ... --issue 187 --toolchain ... \
  --target ... --regenerate
```

`gate g14` then names the active region and keeps the cluster blocked, or
releases it `degraded` with "closed with N scope-reduced obligations" under
its own accepted degradation record; `status` marks the affected obligation
dimensions `scope-reduced`, never `achieved`. When a strictly newer pin can
lower the intrinsic, the human runs `ligature restore-scope
--reduction-id <SR-id> --evidence analysis/intake/kani-0.68-attempt.log
--tool-version "kani 0.68.0 / CBMC 6.9.0" --reviewer alice`; the next
regeneration re-adds the region and a fresh run must prove it.

**Changelog convention (#241).** A scope reduction or restore is a
*decided change*, never an accident of tooling: every such operation that
changes what a release claims is recorded in `CHANGELOG.md` under the
release's `### Changed` section (or `### Added` while unreleased), naming
the cluster/work package, the region and the capability gap, alongside any
degradation-record change. The ledger is the audit record; the changelog
is the reader-facing statement that the verified surface moved, and the
verbs are never run silently by an agent.

**Reporting unverifiable regions (#240).** An active region — a `reduce`
entry with no later `restore` — is never reported as covered. `gate g14`
adds it to the cluster's `scope_reductions` in `ligature.g14-report.v1`
and names the reduction id, verifier, pinned `tool_version`, capability
gap, work package and region members in its findings. A cluster with an
active region cannot report `closes`: it is `blocked` unless it has its
own accepted degradation record, in which case G14 releases it as
`degraded` and reports that the cluster is "closed with N scope-reduced
obligations" under the accepted ceiling. A downstream cluster whose
`required_guarantees` include an obligation in another cluster's active
region is likewise `blocked`, with a blocking finding naming that
reduction; the owner's degradation record does not release it — it needs
its own. Neither case ever counts the region as evaluated or achieved: a
stale report record for a reduced obligation is excluded from G14's
`evaluated_obligation_records` and `rechecked_proof_artifacts`. The
reviewed `expected_obligations` pin is compared against the
post-reduction manifest scope **plus** the recorded reduced set, so a
reduction explains a missing member while an unrecorded (silent) drop
still fails. `status --json` carries the same regions on
`clusters[].scope_reductions`, on `clusters[].scope_reduced` and on the
top-level `scope_reductions`, and marks affected `obligations[]` with
`scope_reduced` while their required dimensions report `scope-reduced`
(never `achieved`) and achieved_assurance stays empty. `check --json`
carries the regions on its top-level `scope_reductions` and as G14
findings; both commands print the region id, verifier, tool version and
capability gap in their text output. An unreadable or edited ledger fails
closed as a blocking finding rather than being treated as an empty,
fully-covered scope. `check`/`check next` recommends the human release
decision through the shared structured `next_action` (#235):
`kind: human-decision`, `supplied_by: human`, with the degradation-record
approval and `record-ruling` steps as ordered prerequisites; replacing it
with a `restore-scope` under a strictly newer pin is the other human
route.

**Migrating pre-#211 reports (#226).** Reports produced before #211 therefore cannot satisfy
its provenance rule, even though their `risk_review` block names a
reviewer and date; upgrading a pilot makes each such tier a G1b error
(high in `check`), not an info finding. Migrate them with one bulk
`decide-callsites --decisions <file> --reviewer <name>` run covering
every affected `callsite_id`, supplying the rationale the old report
never recorded; there is no automatic backfill or grandfather path
because an unprovenanced tier would reopen the gap #211 closes (#226).

`generate-work-package` (#122) is the Stage 7 producer for the canonical
`ci/manifest/WP-*.json` consumed by validation and gates. It reads a JSON or
YAML plan, validates descriptor-backed closure, promotion, boundary,
interaction and bridge inputs with their existing validators, and derives
the manifest using the field-to-source map in `work_package_manifest.py`.
`--issue` must match both the plan and an active grant; `--toolchain`,
`--target` and repeatable `--feature` provide configuration provenance, with
target/features checked against selected interaction scopes. Every
`--feature` is also checked against the feature graph Cargo reports for the
crate(s) owning the plan's functions: `default` is always accepted, and any
other name must be a declared feature or an optional-dependency implicit
feature, otherwise generation refuses with `unknown-feature` before writing
anything (#231). The output path is always
`ci/manifest/<work_package>.json`; callers cannot supply a path or manifest
bytes. A new file is atomically written only after the derived data
passes `validate-work-package` and an exact-path `write` grant is proven.

Successful runs append a strict `work-package-generation` event to
`ci/results/protected-writes.jsonl`, recording issue, grant id, path,
before/after hashes and command result. The grant reader ignores this event
as authority. An identical rerun is recorded as `unchanged` without touching
the manifest. A grant already recorded as creating a manifest cannot create
it again if the file is later removed; a new write requires a new grant.
Conflicting bytes, missing/expired/mismatched grants, invalid inputs and
invalid audit history fail closed. `--json` prints either the audit record or
a refusal object with a stable error code, message and required inputs.

`scaffold-crate` is a top-level verb rather than a flag on `authorize-write`
because the two own different halves of one operation and must not be
fusable: `authorize-write` decides *whether* a protected write is authorized
and records that fact; `scaffold-crate` writes the bytes and verifies them
against the record. Folding the generator into the issuer would put the
content of a crate manifest on the same command as the human checkpoint that
authorizes writing it, which is the arrangement #114 was opened to avoid.
It is also the reason the verb carries no `--content` flag: the manifest is a
pure function of the descriptor, so there is nothing for a caller to supply
and nothing for a checkpoint to police (§8).

`configure-cargo-profile` changes only typed keys named on the command line
in one workspace-root `[profile.<name>]` table. It requires an active
exact-path `write` grant for `Cargo.toml`, preserves all other TOML bytes and
parsed values, validates the result with Cargo metadata, and records a strict
authorization/profile/validation event in
`ci/results/protected-writes.jsonl`. Git remains the source for the file's
diff, history, and rollback; Ligature does not copy those into its audit. A
one-shot grant cannot authorize a second changed profile operation.

`configure-crate` updates the existing build configuration of one
descriptor-declared crate in a port workspace. Every profile requires an active
exact-path `write` grant for that crate manifest; a changed non-manifest build
file needs its own exact-path grant or must already be under `allowed_roots`.
`--profile cargo-verus` pins the exact `vstd` version shipped with the selected
Verus toolchain (migrating an existing pre-profile exact `vstd` pin on the
initial event under the crate manifest's exact-path grant; unpinned values and
conflicting pins after a prior profile event still refuse), opts the crate into
Verus verification, and declares `cfg(verus_only)` for Rust's cfg lint.
`--profile cargo-creusot` and `--profile cargo-kani` resolve the descriptor's
`toolchains[]` selection that covers the crate's `crate_dir`. `cargo-creusot`
pins the selected pair's exact `creusot-std` (migrating an existing legacy
unpinned dependency when there is no prior profile event; a conflicting pinned
version still refuses), writes the selected Rust channel
to `rust-toolchain.toml`, optionally adds a `[patch.crates-io]` `creusot-std`
path to the selected matrix wrapper's `share/creusot-std` (override with
`--creusot-std-path`), and declares `cfg(creusot)`. `cargo-kani` adds no
verifier dependency, writes the selected Rust channel, and declares `cfg(kani)`.
The selected package is matched to the descriptor's `crate_dir`; Cargo's
workspace root may be any ancestor of that crate inside the Ligature project,
including the project root or the nested crate directory. A standalone nested
crate does not need a project-root `Cargo.toml`.
It preserves unrelated TOML values and other declared crate manifests, runs
Cargo metadata/check and `cargo test`, and for Verus additionally runs
`cargo verus verify` and `cargo verus build` (printing the selected crate
before each). For Creusot it verifies the installed identity with
`cargo creusot version` (the plugin's supported version subcommand; 0.16.0
rejects `--version`), and for Kani with `cargo kani --version`. The observed
`cargo-creusot`/`cargo-kani` version is compared exactly with the selected
matrix entry's primary version (and, when reported, the Creusot Rust toolchain
line with the entry's channel); an unavailable or mismatching identity refuses
the configuration and restores every written file rather than recording the
matrix claim as if it had been observed. The Cargo root and `Cargo.lock` path
are established before any resolving command, and the lock's authorization is
decided then: a path under `allowed_roots`, or a protected path with an active
exact write grant (its one-shot replay checked before anything runs), may be
updated. Every resolving Cargo command for an unauthorized protected lock runs
with `--locked`, so Cargo fails closed without writing it; an absent or stale
lock refuses and names the exact `authorize-write --path .../Cargo.lock` input
rather than restoring a transient write (`cargo-lock-unvalidated` for Verus,
`cargo-lock-unauthorized-change` for the other profiles); a lock outside both
`allowed_roots` and `protected_roots` refuses with
`cargo-lock-not-in-write-set` and asks for a descriptor declaration, because no
grant could authorize it. A grant-authorized or allowed-roots change is kept
and recorded, and the lock actually retained is proved with
`cargo check --locked --offline`.
Failure-path rollback only rewrites the lock when it changed and that write was
authorized; an unexpected unauthorized change is reported, not repaired by
another write. Its
strict audit event records the toolchain selection, before/after hashes for the
selected manifest, workspace and other declared crate manifests, profile build
files and `Cargo.lock`, and validation outcomes; the normal diff is printed for
review, while Git retains durable history and rollback.
`doctor` reconciles those build-file audits by path, keeping the first
observation of a path as its baseline and letting only a newer authorized
change move it: the workspace-root `Cargo.lock` and `rust-toolchain.toml`
shared by two member crates are judged against a later sibling's authorized
update rather than the first crate's superseded hash. An event with no usable
exact grant cannot become that latest state, and an unchanged observation
cannot become a new baseline merely by being newer, so a successful
reconfiguration does not bless an out-of-band lockfile write. Unaudited drift
still fails, and each crate's descriptor selection is checked independently.
The fast suite keeps synthetic Cargo/verifier fixtures for hermetic unit
coverage. Real-tool integration coverage is opt-in because it needs the
installed selected tools; from a source checkout run
`LIGATURE_RUN_REAL_VERIFIER_INTEGRATION=1 python3 -m pytest
tests/test_configure_crate_profile.py -k real_verifier_integration -q -s`.
It builds disposable temporary workspaces (never the TinyXML2 pilot), resolves
the selected matrix entry, and exercises both profile routes with the real
`cargo-creusot` wrapper or installed `cargo-kani` and real Cargo. It proves the
retained lock with `cargo check --locked --offline`, shows that real Cargo
rejects an empty `creusot-std` patch directory and rolls back, and -- when a
second real `cargo-creusot` is available, or
`LIGATURE_REAL_CREUSOT_MISMATCH_EXECUTABLE` names one -- proves a real
version-mismatch rollback. Missing tools, toolchains, or cache prerequisites
are reported as explicit skips, never as passing verifier validation.
Toolchain version changes require an explicit transition from the last
successful profile event; initial-event exceptions are migrating a legacy
pre-profile unpinned `creusot-std` dependency to the selected exact pin, and
migrating a pre-profile exact `vstd` pin to the active Verus pin, each under
the crate manifest's exact-path grant. Verus version discovery accepts the CLI's version
and toolchain fields either at the JSON top level or nested under `verus`.
For package layouts that expose `verus` through a shell wrapper, discovery
follows only a literal absolute `exec <verus-path> \"$@\"` target (including the
Nix package wrapper) and reads the exact version from that distribution's
`vstd/Cargo.toml`; it never guesses `vstd` from the Verus release tag or
evaluates wrapper shell text.

`report` is **not** uniformly read-only — see §6's own write column. This
was wrongly stated as a blanket "read-only" property in an earlier
revision of this contract; it is corrected here because #56/#57 need the
per-report-id truth, not a category label that doesn't hold for three of
the four report-ids.

`--workspace` and `--descriptor` remain global flags on every subcommand,
unchanged from today's `build_parser()`. Put them before the subcommand,
for example `ligature --workspace <dir> check-bridges`; argparse rejects
`ligature check-bridges --workspace <dir>`. The root and `check-bridges`
help output state this placement. A subcommand that accepts a global flag
must act on it: a flag accepted and then ignored is worse than one rejected,
because the operator reads the verdict as being about the file they named
(#109, #132).

`record-assurance` (#87) is a top-level verb rather than a flag on
`gate g14` because the two are the two halves of one artifact with three
different jobs between them: `gate g14` *reads* the achieved side,
`record-assurance` *writes* it, and `check` must stay read-only (§7). It
is the producer `docs/assurance-report-schema.json` never had for its
obligation half (the bridge half already has
`gate_g9.bridge_records_for()`): it assembles a work package's report at
that manifest's own `report.emit` path from the verifier's own proof
certificates, so `gate g14` can check whether obligations are discharged
instead of reporting "recorded no achieved assurance" for a workspace
whose proofs are complete (the date-creusot pilot, chainlink #87). Every
field of the record is derived from the verifier evidence and the manifest --
never asserted -- and the one thing the caller does declare, which
evidence is about which obligation, is checked rather than trusted. For
Creusot, use repeatable `--proof <obligation>=<path>` mappings and the
certificate must sit under a directory named for that obligation's own
concept. For Verus guarantees, pass the official `verus --output-json`
result with `--verus-json <path>` and one repeatable
`--verus-function <obligation>=<func-details-key>` mapping per guarantee.
The provided guarantee's manifest field `harness` must be exactly
`"verus"`; that field classifies the verifier. It does not name the Rust
function. The function key belongs only in `--verus-function`, and the
work-package validator rejects other values such as `"counter_capacity"`
with the JSON field path. The accepted evidence kinds must include
`verus-deductive-check`. For example:

```json
{
  "obligation_id": "ChaCha20.C004",
  "required_assurance": {
    "required_claims": ["postcondition-holds"],
    "accepted_evidence_kinds": ["verus-deductive-check"]
  },
  "harness": "verus"
}
```

```sh
ligature record-assurance WP-CRYPTO-VERUS-001 \
  --verus-json analysis/p4-5-q2/verus.json \
  --verus-function ChaCha20.C004=verus_probe::counter_capacity
```

The function key must exactly match an entry in Verus's `func-details`,
and the function's `ensures` clause must contain the inner attribute
`#![verifier::proof_note("ligature:<obligation>")]`. Verus JSON is
accepted only when `verification-results.success` is true, the run is
marked as whole-crate, and its error count is zero; the function's
`obligation_proof_notes` must contain the exact marker and
`failed_proof_notes` must not. Aggregate `verified` counts never bind an
obligation to a proof.

**What the Verus JSON does and does not expose (chainlink #242).** The
retained `--output-json` evidence from the snappy-verus-kani pilot
(`analysis/m6-2d-2026-11-24/verus-*.json`) shows that each
`func-details` entry carries exactly two fields: `obligation_proof_notes`
(the note strings that were proved) and `failed_proof_notes`. There is no
list of `ensures` items, no per-item index, no expression text, and no
function-level marker. Consequently an `--verus-function` binding cannot
address an `ensures` item by index (`FUNCTION[:ENSURES_INDEX]=OBLIGATION`)
or by a function-level marker: the result would be unchecked against the
verified function, and this command refuses to record a binding the
evidence cannot confirm. The note itself is the only machine link the JSON
offers.

**Duplication requirement.** In the pinned Verus build an `ensures` item
that carries a `proof_note` is enforced in the callee but is **not
assumed at call sites**. The supported shape is therefore to keep the real
postcondition as an unannotated item and add an annotated duplicate that
carries `ligature:<obligation>`; a proof function's annotated
postcondition remains visible to callers, so its single annotated item is
enough. `record-assurance` emits a warning-level finding when an annotated
item for the mapped obligation is not textually identical to an
unannotated item (or to a top-level conjunction of unannotated items) in
the same function, naming the obligation, function and Rust file. The
warning does not refuse the record; it exists so an edited original and
its annotated copy cannot drift apart unnoticed. This duplication is a
Verus limitation, not a Ligature requirement on the specification.

**Binary identity.** The JSON identifies the build by version, profile,
platform, Rust toolchain and commit, but not by the SHA-256 of the `verus`
executable; two builds in the pilot environment shared the version
`0.2026.05.24.ecee80a` with different executable hashes, and before
chainlink #242 neither `run-verifier` run records nor `record-assurance`
carried a binary hash. The measured pin is now `0.2026.12.06.d8ac11a`; the
same-version/different-hash rule below is unchanged. `record-assurance`
therefore records an optional `verus_binary_sha256` scope entry when it can
resolve the selected executable (the project descriptor's
`verifier_backends.verus.command` word named `verus`, otherwise `verus` on
`PATH`), and `gate g14` compares it when the entry is present. A
same-version/different-hash build is recorded and reported, never refused
on version alone; an older record without the field stays valid.

**Version stamp.** `record-assurance` also stamps the exact verified
version as an optional `evidence.scope.verifier_version` (chainlink #245):
the normalized supported pin for Verus and Kani evidence. A recorded version
that is not a tested, selectable matrix entry -- or that contradicts an
exact descriptor `toolchains[]` pin -- refuses the record; missing Verus
version information is refused as a clear finding because an exact pin
cannot be established. Existing records without the additive field stay
valid, and `gate g14` compares the field when present exactly as it already
compares `verus_version`/`kani_version`. Why3find certificates carry no
cargo-creusot version, so a Creusot record legitimately has no generic
version field.

**Declared Verus input domain (chainlink #246).** The pinned Verus
`--output-json` exposes no `requires` clause (see #242 above), so
`record-assurance` cannot derive the input domain a Verus proof assumes.
When a Verus guarantee declares `required_assurance.minimum_scope.input_domain`,
state that domain with a repeatable
`--verus-input-domain <obligation>=<domain>` mapping, alongside the
obligation's `--verus-function` mapping:

```sh
ligature record-assurance WP-SNAPPY-VERUS \
  --verus-json analysis/m6-2g-2026-11-24/verus-crate-output.json \
  --verus-function IncrementalCopySlow.C001=... \
  --verus-input-domain IncrementalCopySlow.C001='any in-bounds copy whose offset is positive and at most the output position'
```

The declared text is recorded verbatim as `evidence.scope.input_domain` and
compared with the manifest requirement exactly as the Kani path compares its
bounded domain. It is never copied from, or inferred from, the requirement.
A missing declaration, a declaration naming an obligation with no
`--verus-function` mapping, or a domain that does not match the manifest is
refused. The refusal names the human-supplied declaration and the exact
`--verus-input-domain` command through the shared structured `next_action`
shape (`kind: human-decision`, `supplied_by: human`). Packages with no
`minimum_scope`, and the Kani path, are unchanged.

**The declaration is auditable and labelled a claim (chainlink #248).** A
Verus input domain is the one fact the pinned verifier cannot re-derive, so a
declaration carries its provenance rather than sitting beside machine-derived
hashes as if it were one of them. `--verus-input-domain-declared-by
<identity>` names the human who stated the domain and is required whenever
`--verus-input-domain` is used, with no default. The record's scope gains
three additive provenance keys beside `input_domain`:

| key | value |
|---|---|
| `input_domain` | the domain text, verbatim |
| `input_domain_provenance` | the literal `declared` |
| `input_domain_declared_by` | the identity passed to `--verus-input-domain-declared-by` |
| `input_domain_sha256` | `sha256:<hex>` over the UTF-8 bytes of the recorded `input_domain` |

The last three keys are optional in the schema: an existing record from
#246 stays structurally valid. `gate g14` and `check` recompute the hash and
check `declared_by` when the marker is present; a marker that contradicts the
recorded text is an error. A legacy Verus record with `input_domain` but no
marker remains valid and non-blocking, and is reported as an `info` G14
finding naming the re-recording command, so the claim is visibly flagged
rather than silently trusted. `status --json` reports the same fact on each
affected obligation as `declared_input_domain` (`value`,
`provenance` -- `"declared"`, or null for a legacy record that predates the marker --
`declared_by`, `sha256`), emitted only for a supported record, and `status` text prints a
`human-declared, not machine-verified` line; neither surface ever calls the
domain verified.

A declaration for an obligation whose manifest has no
`minimum_scope.input_domain` requirement is **refused**, not warned about:
there is no requirement for the human claim to answer, and recording it would
attach a claim to nothing. `--verus-input-domain-declared-by` without any
`--verus-input-domain` is likewise invalid. Refusals exit 2 and write
nothing.

**Coverage lemma research (chainlink #250).** The intended mechanical route
was a generated `proof fn domain_covered_<obl>(...) requires <target requires>
ensures input_domain_<obl>(...)` whose proved `proof_note` would let
`record-assurance` derive `evidence.scope.input_domain` from `--output-json`
without a declaration. Against the pinned Verus build that route is not
supported, so it is not implemented and the declaration above remains
required. The real captured probes and the exact output shape are under
`docs/verifier-compatibility-evidence/verus-input-domain-coverage/`; the
short version is:

- A lemma needs the target's own `requires` as its hypothesis. The pinned
  `call_requires`/`target.requires(args)` exposes only
  `user requires ==> call_requires(target, args)`; the reverse is not
  available, so a lemma cannot learn the target's requires from it.
- The only lemma shape that verified copied the requires expression into the
  lemma. `--output-json` does not contain that expression (each `func-details`
  entry has exactly `obligation_proof_notes` and `failed_proof_notes`), and
  `--log vir`/`--export` are an internal S-expression dump and a bincode blob,
  not a documented requires contract.
- A Ligature-owned `ci/harness/` lemma is a sibling module. It cannot name a
  private target; the pilot's `incremental_copy_slow` is private, and putting
  the lemma in that module would be a source edit rather than a derivation
  from verifier output.
- A failed lemma is not distinguishable by notes alone: a failed `ensures`
  puts the note in both lists, but a failed internal assertion can leave the
  note in `obligation_proof_notes` with `failed_proof_notes` empty. Whole-crate
  success and zero errors are mandatory, and the JSON still does not identify
  the expression the note belongs to.

Verus would have to expose at least one of: the reverse generic axiom for a
named function (so a proof can assume its declared requires), a documented
`--output-json` requires expression, a supported way to attach a coverage
proof to an existing function/module without editing it, or per-obligation
expression identity in the output. Until then a generated predicate is a bound
reviewed artifact, never a coverage proof, and the declared domain is reported
as a claim.

**Verus-expressible input domain (chainlink #249).** A prose domain cannot be
checked against a Verus proof, so a reviewed interaction may carry an additive
machine representation beside the label it already declares:

```json
"required_assurance": {
  "required_claims": ["postcondition-holds"],
  "accepted_evidence_kinds": ["verus-deductive-check"],
  "minimum_scope": {
    "input_domain": "positive in-bounds copy",
    "feature_set": "default"
  },
  "input_domain_predicate": {
    "language": "verus",
    "bindings": [
      {"name": "offset", "type": "usize"},
      {"name": "out_len", "type": "usize"}
    ],
    "expression": "0 < offset && offset <= out_len"
  },
  "trust_policy": {"assumptions_allowed": []}
}
```

`minimum_scope.input_domain` stays the human-readable label and remains exactly
what `record-assurance` compares with `evidence.scope.input_domain`.
`input_domain_predicate` is a closed object: `language` is `verus`, `bindings`
are the ordered, snake_case parameters of the generated function, and
`expression` is one Verus boolean expression. The predicate is optional; a
manifest or interaction without one is unchanged.

For a **provided** guarantee whose manifest harness is `verus`,
`generate-work-package` renders the predicate into a deterministic,
Ligature-owned source file and records the binding beside the guarantee:

```json
"input_domain_spec": {
  "language": "verus",
  "path": "ci/harness/input_domain_IncrementalCopySlow_C001.rs",
  "function": "input_domain_IncrementalCopySlow_C001",
  "sha256": "sha256:..."
}
```

The generated file is a `pub open spec fn input_domain_<Concept>_<ID>(...) ->
bool` whose source is a pure function of the reviewed predicate:

```rust
verus! {

pub open spec fn input_domain_IncrementalCopySlow_C001(
    offset: usize,
    out_len: usize,
) -> bool {
    0 < offset && offset <= out_len
}

}
```

The file name and function name are derived from the obligation id, and the
parameter order follows `bindings`. Ligature checks the predicate's lexical
envelope before rendering it: one line, no statements (`;`, `{`, `}`), no
comments, no string literals or attribute syntax, ASCII only, and balanced
parentheses/brackets. That envelope is not a Verus parser and proves nothing
about the predicate. chainlink #250 tested the generated coverage-lemma route
against the pinned Verus and found no supported mechanical way to relate it to
the proof's own `requires` clause: `call_requires` carries only
`user requires ==> call_requires` (not the reverse), `--output-json` exposes
only proof-note lists, and a Ligature-owned `ci/harness` file is a sibling
module that cannot name a private target. The captured probes are under
`docs/verifier-compatibility-evidence/verus-input-domain-coverage/`; the
predicate remains a bound reviewed artifact and the declared domain from
#246/#248 remains required. A predicate with no
`minimum_scope.input_domain` prose label, a non-Verus `language`, or a
provided guarantee whose harness is not `verus` is refused before any
manifest or source file is written.

The binding is hashed and bound, not merely placed in a directory:
`gate g14` and `check` regenerate the spec from the manifest's reviewed
predicate and require the file's bytes and SHA-256 to match, exactly as a
generated Kani/bridge harness is re-derived. An edited, missing or stale
`ci/harness/input_domain_*.rs` file is a blocking G14 finding;
`write-set-check` recognizes only the byte-identical regenerated file and
reports a hand edit as an out-of-set/protected-root write rather than
excusing everything under `ci/harness/`. A workspace with no Verus predicate
gains no `input_domain_spec` key and no generated file, so its canonical
manifest bytes are unchanged.

The report records the JSON path and SHA-256, plus a
hash of Rust source files covered by the manifest's `allowed_write_set`.
`record-assurance` refuses a JSON result older than those sources, and
`gate g14` re-opens the same JSON, checks both hashes, and checks the
function marker again (#129). These records establish Verus evidence for
the named guarantees. Creusot and Verus are both deductive and establish
CG3's type-universal disjunct; Kani remains bounded per monomorphization.
It writes nothing on a refusal
and exits 0 (recorded) / 1 (the evidence does not establish the
obligation) / 2 (invalid input), per docs/exit-code-contract.md.

A work package with no `provided_guarantees` but one or more required bridge
preconditions uses `record-assurance <work-package> --bridges-only`. Ligature
loads the project descriptor, runs the G9 bridge validation, requires a
current passing record for every bridge named by that package, and writes only
those records with an empty `obligation_records` array. Other workspace bridge
records are not copied. Missing records, G9 findings, invalid records, or a
record that does not satisfy the package's required assurance stop the write.
G14 still validates the report and evaluates the bridge records against the
manifest; this option creates no obligation guarantee and does not waive a
gate. It is invalid for packages that provide obligations or require no
bridges.

```sh
ligature --workspace <workspace> record-assurance WP-AEAD --bridges-only
```

`gate g14` reports assurance scope from the manifests reached in the
transitive closure, independently of its dependency graph: unique provided
obligation IDs, unique required obligation IDs, and unique obligation IDs
whose provider report contains a matching achieved record that G14 evaluates.
It reports required bridge counts and matching bridge-record counts
separately. A bridge-only package therefore shows zero obligation records
alongside its bridge scope; a package with no obligations or bridges is
marked `no obligation or bridge scope declared`. `closure_kind=deductive`
describes the declared closure profile and does not, by itself, mean a method
was proved.

For Kani, use repeatable `--kani-harness <obligation>=<harness>` mappings and
one `--kani-crate <workspace-relative-package-dir>` containing the package's
`Cargo.toml`. The input harness is the bare function name in that obligation's
manifest `harness`, starts with `kani_`, and must be one explicit Rust function
definition in the manifest's `write_policy.allowed_write_set`. Example:

```sh
ligature --workspace <workspace> record-assurance WP-CRYPTO \
  --kani-crate crates/crypto-mixed-core \
  --kani-harness ChaCha20.C002=kani_chacha20_apply_keystream_output_length
```

Ligature does not ingest a detached Kani summary file. Kani 0.68.0 adds
`--export-json`, but that result format is not accepted by this interface;
`--output-into-files` still writes human-readable per-harness result text
alongside CBMC build artifacts, and the supported intake reruns the exact
harness and consumes that regular output. Ligature checks
`cargo +<manifest-toolchain> kani --version`, verifies that the Rust toolchain
host equals manifest `provenance.target`, and requires Cargo metadata with
`--locked` to succeed. The version probe accepts both the release banner
(`Kani Rust Verifier 0.68.0 (cargo plugin)`) and the legacy
`cargo-kani 0.68.0`/`kani 0.68.0` line. Before proof execution, Ligature runs
Kani's compile-only
mode with the same manifest features and an isolated temporary target directory:

```sh
cargo +<manifest-toolchain> kani -Z unstable-options \
  --manifest-path <package>/Cargo.toml --only-codegen \
  [--no-default-features] [--features <non-default-manifest-features>] \
  --target-dir <temporary-directory>
```

Ligature reads Kani 0.68.0's generated `*.kani-metadata.json` files from that
temporary target. For Rust target crate names selected from locked Cargo
metadata, `proof_harnesses[].pretty_name` is treated as Kani's harness
identity. Ligature requires the manifest's bare name to match exactly one
identity's final `::` component. It refuses missing names, multiple matches,
malformed metadata, or an unexpected metadata shape. This compile-only output
is used only to resolve identity; it does not establish assurance and is never
recorded as proof. Because Kani's `list` subcommand does not accept manifest
features, Ligature uses compile-only metadata generated with the package's
actual feature selection, including feature-gated harnesses.

Ligature then runs the exact qualified identity. See the
[official Kani release notes](https://github.com/model-checking/kani/releases).

```sh
cargo +<manifest-toolchain> kani -Z unstable-options \
  --manifest-path <package>/Cargo.toml --harness <qualified-identity> --exact \
  --output-format regular --output-into-files [--no-default-features] \
  [--features <non-default-manifest-features>] --target-dir <temporary-directory>
```

`--no-default-features` is included when `default` is absent from manifest
provenance; `--features` lists the remaining declared features when nonempty.

Only `cargo-kani 0.68.0` regular output is accepted. Ligature requires exactly
one `Checking harness <qualified-identity>...` line and the complete Kani run
summary on stdout. It reads Kani's fresh per-harness text file at
`<temporary-directory>/result_output_dir/<qualified-identity>`, which must contain a
complete numbered `Check N:` sequence (empty for a zero-check assume-only
run) with one recognized status and description per check,
`** 0 of N failed` with a matching optional unreachable count, and
`VERIFICATION:- SUCCESSFUL`. Every explicit assertion from the selected
harness must be `SUCCESS`; at least one such assertion must be present.
Kani 0.68 reports every assertion form under
`<qualified-harness>.assertion.<n>`: `assert!`/`assert_eq!`/
`debug_assert!` descriptions start with `assertion failed: <expr>` (or are
the quoted custom message), and `kani::assert(cond, "msg")` reports the
message verbatim with no prefix. All of these are accepted, including
assertions inside a bounded loop. Compiler-inserted safety checks share the
same `.assertion.<n>` namespace but describe overflow, bounds, `unwrap` and
explicit-panic diagnostics; they are not explicit assertions. `kani::assume`
alone emits no check at all (an empty `RESULTS:` with `** 0 of 0 failed` is a
complete zero-check run), and `kani::cover` emits a `.cover.<n>` property, so
neither counts. Checks named under another function (helper, std or library
code) are not harness assertions. When no successful harness assertion
remains, the refusal names the accepted forms, the counts found (harness
assertion checks by status, compiler-safety checks, and checks attributed to
other functions), and the change to make. Ancillary safety checks with
status `UNREACHABLE` are allowed because they do not establish the
obligation, and their check names and descriptions are kept in
`evidence.scope.kani_result_summary` for review. An unreachable assertion
is vacuous and rejected. Cover properties are not accepted by this assertion
intake. `FAILURE`, `UNDETERMINED`, unknown statuses, malformed or incomplete
check blocks, mismatched aggregates, missing summaries, and nonzero process
status record no result. Stdout must also report `Manual Harness Summary:
Complete - 1 successfully verified harnesses, 0 failures, 1 total.` A timeout,
missing result file, extra harness, different Kani version, or different
transcript shape also records no result. This per-run text file is produced
inside a fresh temporary target directory; Ligature does not accept a
caller-provided copy. G14 reruns the same harness, checks the recorded result
summary when one is present, and rechecks the allowed-source and harness
SHA-256 values. If a legacy record lacks a summary but the fresh run contains
unreachable checks, G14 refuses it until it is re-recorded. It never accepts
a detached success line as proof. The captured per-form outputs are in
`docs/verifier-compatibility-evidence/kani-0.67-assertion-forms/` and
`docs/verifier-compatibility-evidence/kani-0.68-probe/`.

The Kani record's `input_domain` is `the bounded model encoded by Kani harness
<name>`, pinned to its exact harness and Rust-source hashes. Ligature does not
infer the semantic input range from arbitrary Rust code. It never copies a
manifest's `minimum_scope` into the achieved record. When the manifest asks
for a broader scope, Ligature still writes the narrower, accurate Kani record
and warns that the requirement remains unmet; `gate g14` reads the record but
fails the unchanged `minimum_scope` comparison. This records useful bounded
evidence without turning it into an unbounded guarantee. G14 re-derives the
exact harness-specific `input_domain` label from the manifest, so editing the
report cannot broaden the recorded bound. The claim kind is taken from the
manifest and must be exactly one supported claim.

`gate g14` re-opens what `record-assurance` wrote rather than taking it
on declaration (chainlink #92): every obligation record's
`evidence.scope.proof_targets` is resolved and re-read in the verifier's
own format. A Creusot target is checked as the why3find certificate it
claims to be -- workspace containment, the obligation's concept
anchor (a concept directory or a native `why3find.proofs/` dotted
certificate name), a non-empty `proofs` section with no stuck subgoal and at
least one proved goal, nothing older than its Coma program. A Verus
target is checked as the official whole-crate `--output-json` result,
with its recorded hash, exact function key, obligation proof note, and
manifest-scoped Rust source hash checked again. A Kani target is rerun for
its exact manifest harness and checked against its recorded source and
harness hashes. All three evidence formats must still
establish the obligation -- and every derived field
(`evidence.kind`/`verifier`/`harness` from the
manifest's own `harness`, `config` from its `provenance`) is re-derived
from that manifest and must agree. A record that names no proof evidence,
whose evidence cannot be re-opened or no longer establishes the
obligation, or that its manifest contradicts blocks the cluster with a
finding naming the field, exit 1; no degradation record excuses these
(`failed_conditions` holds closure-condition keys only), and the check
is read-only -- `gate g14` opens certificates, it never writes them.

The CG3 verdict `gate g14` prints (`generic_callees_type_universal_or_
creusot_owned` is *VERIFIED from artifact data*) is computed from THIS
CLUSTER's closure, not the whole workspace (chainlink #93, scoped per
cluster in chainlink #213): every obligation and bridge in the closure
AND in every work package it reaches through a declared `depends_on`
(transitively, with a target resolving to no manifest failing closed)
must have its own achieved record, and verifier capability must be
established positively within that scope -- every record in the scope's
readable assurance ledgers and every declared guarantee harness in the
scope's manifests must be Creusot or Verus deductive evidence. `depends_on`
is scheduling metadata for the scoped model; until a workspace's semantic
dependencies are migrated to explicit `required_guarantees`, G14 still
traverses it conservatively and reports an info finding naming any package
reached only that way (chainlink #220). Anything
else (a Kani or unknown record or harness in scope, an unrecorded
obligation, an unreadable ledger, a dangling `depends_on`) withholds the
verdict and reports the condition as the capability gap it is: exit 1
unless a degradation record names the condition with `capability_gap:
CG3` and a tracking issue, with which the cluster is released as
degraded (exit 0), never as closed. A sibling cluster owned by another
verifier in the same workspace is a separate closure and neither
establishes nor refutes this cluster's condition; if this cluster's own
transitive closure spans verifiers, `single_verifier_system` is computed
false and a `true` declaration is a contract violation, not a silent
fallback. The same per-cluster scope governs the call-site
conditions (chainlink #213): C_static is observed per crate, and
`unresolved_indirect_calls_at_or_above_medium` and a bridge's stricter
`all-discovered-resolved` demand are computed from the reports for the
crates this cluster's own closure owns, not from a workspace-wide sum.
Crate ownership is not closure ownership (the same review's second
gap): two independent clusters may place work packages in the same
crate, so one C_static report can contain both. Each unresolved call
site is attributed by its caller role to the work package whose
manifest `functions[]` path names it (`shared::Alpha::run` owns
`Alpha::run`). A site owned only by a same-crate sibling is excluded; a
caller claimed on both sides is ambiguous and withholds the
observation; one no manifest declares is counted only when no sibling
package exists in that crate, and is otherwise unattributable and
withheld. The same attributed set feeds a bridge's
`all-discovered-resolved` demand. Ownership is a crate DIRECTORY, not a
normalized basename: `crates/shared` and `other/shared` both spell the
identifier `shared`, but a report counts only when its own `crate_dir`
is the exact directory the descriptor assigns the function identifier
to, so a sibling's clean report never substitutes for a missing own
report. Two declared crate directories that normalize to one identifier
(`crates/shared`/`other/shared`, or `crates/a-b`/`crates/a_b`) cannot be
distinguished by a manifest `functions[]` path and withhold the
observation as ambiguous; an invalid report withholds only its own exact
directory. A cluster crate with no readable report, a report whose crate
cannot be established, or an unattributable unresolved site withholds
the observation (exit 1 with the reason)
rather than reading zero or borrowing a sibling's report. An
`info`-severity note tagged with a condition -- including the VERIFIED
note itself -- is a reported state, never a `limitations=` entry in
`ligature status`; only findings that still limit the cluster are.

When the cluster has a stored call-site scope result at
`ci/results/scope/<cluster>.json`, `gate g14` recomputes it from the current
promoted declaration, source and pinned build before using it (chainlink
#220). A fresh result classifies the unresolved C_static callers that the
crate-wide attribution above assigned to this closure: `outside` callers are
reported as justified exclusions with their evidence identity and no longer
count toward `unresolved_indirect_calls_at_or_above_medium` or a bridge's
`all-discovered-resolved` demand; `reachable` callers remain subject to
R1/G16's risk policy; `indeterminate` callers are a separate, UNTAGGED
blocker naming the caller, crate and missing evidence. A caller absent from
the scope result is indeterminate, never outside. A stored result that is
stale, altered, unreadable or not reproducible is an error and establishes
no exclusion, even when the crate-wide count would otherwise be zero. A
workspace with no stored result keeps the legacy conservative crate-wide
handling. `gate-g14 --json` reports the state, result path/hash, counts,
per-site observations and scope uncertainty under each cluster's
`callsite_scope`; `ligature status` reports the state, counts and attributed
caller names, and `ligature check --json` carries the same per-cluster
`callsite_scope` entries alongside its blocking findings.

A degradation record may release a cluster only once its OWN acceptance
is provenanced and ruled on (chainlink #97, shared with
`accept-promotion` via `scripts/degradation_review.py`): its `review`
block must match an entry the sanctioned `approve` path appended to this
workspace's `ci/results/review_log.jsonl`, and a `ratified` human
ruling must cover the record's exact current bytes in
`ci/results/human_rulings.jsonl` (record it with `ligature record-ruling
--reviewer <name> --verdict ratified --artifact <path>`; re-run it after
ANY edit, since the ruling is pinned to those bytes). A record that is
hand-written, unruled, rejected, or stale against its own ruling excuses
nothing at all -- the cluster stays BLOCKED with both reasons named, and
`released under an accepted degradation record` is never printed. The
G17 recomputation and the ceiling/`tracking_issue` rules are unchanged
for a record that does clear both checks.

A record may only be acted on at all if `validate-closure` accepts it:
`gate g14` reads records only through `validate_closure.
load_degradation_records()`, so the two commands share one notion of
which records count (chainlink #99/#100). A record `validate-closure`
refuses -- one naming a stale excuse its own profile contradicts (G17),
one that is schema-invalid or whose `failed_conditions` is not an array
of condition keys, one whose cluster disagrees with its filename, one
with no valid profile beside it, or one filed outside `specs/_closure/`
-- is named as an error and excuses nothing, so `gate g14` exits 1 on
every one of them and never prints a cluster as released under it. A
record held but unusable is never the same as a workspace declaring no
degradation at all, and the two commands' exit status agrees on all of
these. The single documented exception is chainlink #86's CG3 key:
`generic_callees_type_universal_or_creusot_owned` is the one condition
no profile/record comparison can settle, so a record naming it beside a
`true` declaration is the tracking record a capability gap requires and
stays valid; `gate g14` alone rejects that one as stale once the
cluster's own closure artifacts verify the condition, which is the only
case of `gate g14` refusing where `validate-closure` accepts.

`ligature status` and `ligature check` read degradation records through
that same loader (chainlink #101), so all three commands share one notion
of which records count. A cluster's `limitations=` and its
`degraded`/`unknown` state come only from a record the loader accepts; a
record it refuses contributes neither, and `status` then reports exactly
what it reports on a workspace that declares no degradation at all.
`limitations=` entries are always closure-condition keys: a record whose
`failed_conditions` is a string rather than an array is refused, never
iterated into one limitation per character. The reason a record was
refused is reported by the two commands that do the refusing --
`validate-closure` runs inside `check`, as does `gate g14` -- so it is
not restated as a limitation here. Closure PROFILES are unchanged:
`status` still derives `closure_kind` and the cluster list from the
profile files under `specs/_closure/`, which were never a record-side
concern.

There is no `ligature start` or other supervisory verb that runs the phase
loop autonomously. `approve`/`promote` are human-authority checkpoints
(`approve()` already requires an explicit `_REQUIRED` `validate_fn`); a
command that drove the loop itself would either stop at every such
checkpoint, adding nothing over an agent calling `check`/`next`, act, and
`check`/`next` again, or cross the human-approval boundary silently. The
binary stays a passive oracle -- `status` for state, `check`/`next` for the
single recommended next action -- and `.codex/skills/ligature/SKILL.md`
(#58) is what instructs the agent to drive that loop.

## 2. `validate <artifact-kind>`

All thirteen `G1a`/`G1b`(+) legacy `validate-*` commands become one verb,
`<artifact-kind>` selecting which. `target`/`manifest`/`receipt` positional
arguments and each command's own flags carry over unchanged.

| artifact-kind | legacy flat command | notes |
|---|---|---|
| `boundary` | `validate` | bare `validate` was ambiguous once other kinds existed; `boundary` names what it actually checks (G1a/G1b/G2+) |
| `interaction` | `validate-interaction` | includes computed eligibility, G2++, G4 evidence-link resolution, G5 grounding warning, G15, R2 |
| `exemption` | `validate-exemption` | |
| `protocol-debt` | `validate-protocol-debt` | |
| `bridge` | `validate-bridge` | G1a/G1b/G2 |
| `evidence` | `validate-evidence` | workspace-level |
| `conflict-resolution` | `validate-conflict-resolution` | workspace-level, G11 |
| `work-package` | `validate-work-package` | takes `manifest` positional + `--specs-search-root` |
| `promotion` | `validate-promotion` | takes `receipt` positional |
| `callsites` | `validate-callsites` | workspace-level, over C_static reports |
| `witness` | `validate-witness` | G1a/G1b/G2 |
| `gold-set` | `validate-gold-set` | |
| `closure` | `validate-closure` | G1a/G1b/G17 |

Interaction `evidence_links` resolve against workspace-level `evidence/*.json`
records that pass G1a/G1b and have a unique canonical ID. A missing or
invalid evidence record is a blocking G4 finding during validation,
approval, and promotion acceptance; a bare ID in an interaction is not
treated as evidence.

G5 warns during draft and validation when an interaction declares reliances
but has no resolvable evidence link. Promotion acceptance blocks the same
ungrounded reliances. Since the schema stores `evidence_links` on the
interaction rather than on each reliance, the mechanical check treats the
linked records as shared context for that interaction's reliances; reviewers
still assess whether the claims support each obligation.

For the two path-taking kinds, `work-package` and `promotion`, the
positional `manifest`/`receipt` path is checked before anything else the
command would load: a missing path or a directory is refused with one
line on stderr naming the path and the kind of file the command expected
(`error: manifest not found: <path>`, `error: receipt not found: <path>`,
`error: manifest path is a directory, expected a file: <path>`), exit 1,
never a Python traceback (chainlink #83). `validate-work-package` and
`validate-promotion` -- the §10 aliases for `validate work-package` /
`validate promotion` -- report exactly this line: an alias is routing,
never a second error policy (§9).

A staged `<target>.json.draft` (what `draft` writes, promoted by
`approve`) is **not** an artifact under review: for every kind `draft`
can stage, the `validate` that owns that kind skips `*.draft` in
discovery, so a staged draft is neither reported nor counted until it is
approved. `draft` writes its output only after the immediate schema/naming,
computed-eligibility, descriptor-policy, and workspace-resolvable evidence-link
checks pass. An explicitly dangling `evidence_links` ID is a G4 error before
staging; if a standalone validator has no workspace evidence context it says
G4 was not resolved rather than claiming the link is valid. G5 remains a
warning for an intentionally incomplete reliance. A failed candidate never
becomes a staged draft (#131/#153).
`validate interaction` and `validate boundary` have done so
since chainlink #90, `validate evidence` since #79, and `validate
closure` since #98; chainlink #110 extended the same rule to the five
that were still collecting their own — `validate bridge`, `validate
witness`, `validate exemption`, `validate protocol-debt` and `validate
conflict-resolution` — and to the boundary naming/layout scan, which
reported a staged boundary draft as "not a .json file (suffix: '.draft')"
while `validate` ignored the same file. The rule is one definition,
`review_checkpoint.is_staged_draft()`, that each such discovery function
filters on, so the next kind added inherits it. The distinction is the
suffix, not the absence of `review`: an unreviewed artifact at its real
`<id>.json` path is still validated and reported -- `check` normalizes
that exact case to a pending human decision rather than a mechanized
failure (chainlink #90). Gold sets and C_static reports are outside it
only because no `draft` template produces one: they have no staging step
to be confused with.

Closure profiles and degradation records (`specs/_closure/<cluster>.json`
/ `<cluster>.degradation.json`) go through `draft`/`approve` like every
other normative artifact type (chainlink #98) -- workspace-level, not
crate-scoped, dispatched the same way conflict-resolution records
already are. Before this, hand-writing the target file directly was the
only way either could ever exist at all, which is exactly how #94's
pilot finding produced a degradation record with a fabricated `review`
block and no corresponding approval: there was no sanctioned path for
#96/#97's provenance checks to ever see satisfied. `draft` gives
immediate G1a/G1b feedback with `review` not yet required and rejects a
model- or human-supplied `review` block outright (the same checkpoint
discipline every other draft-capable artifact type carries); `approve`
re-validates with `review` required, writes it, and appends the
matching entry to `ci/results/review_log.jsonl` that `review_checkpoint.
review_provenance_gaps()` -- and so `gate g14`'s own provenance check,
chainlink #97 -- requires before a degradation record may release
anything. Approve-time validation is deliberately G1a/G1b only, never
G17's cross-artifact profile/record consistency: G17 is inherently a
two-artifact question, and `validate-closure` / `gate g14` already run
it over the whole cluster and fail closed in both directions, so a
transient inconsistency between two independently-approved artifacts
(most visibly, a brand-new cluster's first profile declaring a failing
condition before its degradation record is drafted and approved) is
caught there rather than deadlocked here.

## 3. `gate <gate-id>`

The six standalone cross-artifact gates become one verb. Gates that are
checked *inline* inside a `validate <kind>` run (G1a, G1b, G2/G2+/G2++,
G11, G15, R2 — see `docs/implementation-inventory.json`'s `gates` array)
are **not** independently invocable subcommands today and this contract
does not add them as one; they remain reachable only via the `validate`
call that exercises them.

| gate-id | legacy flat command |
|---|---|
| `r1-g16` | `gate-r1-g16` |
| `g9` | `gate-g9` |
| `g14` | `gate-g14` |
| `g18` | `gate-g18` |
| `g19` | `gate-g19` |
| `g20` | `gate-g20` |

`gate-g14 --json` and `gate g14 --json` emit the versioned
`ligature.g14-report.v1` document defined by the bundled
`docs/g14-report-schema.json`. The report names the transitive work packages,
manifest-provided and required obligation IDs, assurance records G14 evaluates,
bridge records, and proof artifact references G14 rechecks. Step 5's trust sweep
reads the assumptions declared by those reviewed artifacts as well as the ones
an achieved record carries: every `trusted_assumptions[].assumption_ref` of a
work package in the closure, and every `assumptions[]` entry of a boundary
contract one of its bridges relies on, is held against the cluster's entry
assurance policies. A registry id is compared by its `assumption_id`; a legacy
composite resolves to the registry entry it uniquely names, so adopting the
registry does not make the sweep vacuous (#210). Its scope counts
distinguish provided, required, and evaluated obligations. `scope.kind` marks
an empty, bridge-only, obligations-only, or combined scope; `closure_kind`
describes the profile's declared closure mode and does not itself mean a proof
was consumed. An optional human-reviewed `expected_obligations` list in the
closure profile pins the exact obligation set; without that list the report
states `unpinned`. When the workspace has active unverifiable regions
(#240), `clusters[].scope_reductions` names each one (reduction id,
verifier, `tool_version`, `capability_gap`, relation `own`/`downstream`)
and `scope.scope_reduced_obligations`/`scope_reduced_functions` carry the
members; the cluster is never `closes`, and a pinned
`expected_obligations` list is compared against the post-reduction scope
plus the recorded reduced set. G14 never guesses expected scope from proof
files found on disk. JSON exit codes match the ordinary gate result: 0 when no cluster is
blocked, 1 when blocked or no closure profile is available. When
`specs/_closure/` itself is missing, the refusal names the producer
sequence — `ligature draft 3 closure-profile-drafting <target> --var work_packages=<JSON array of WP ids>`, then the
human `ligature approve <target> --reviewer <human>` checkpoint — in its
structured `next_action` rather than only naming the profile schema
(chainlink #237).

`gate-r1-g16 --json` and `gate r1-g16 --json` emit the versioned
`ligature.r1-g16-report.v1` document described by
`docs/r1-g16-report-schema.json`. It separates gate acceptance, source-target
resolution, and interaction reconciliation. Counts distinguish discovered,
checked against I, unresolved, undeclared warning, undeclared blocking, and
configuration-mismatched calls. Each accepted C_static report has its own
counts. `discovery_completeness` is always `syntactic-lower-bound`: a complete
report never claims that syntactic discovery found every source call.
Warnings remain visible and retain their current non-blocking default.
Projects may opt into the stricter policy by setting
`interaction_policy.require_complete_reconciliation` to `true` in the project
descriptor; absence or `false` preserves the existing risk-tiered behavior.

`gate r1-g16` is three-valued (0 / 1 / 3) and since chainlink #107 also
prints one severity that is reported **without** blocking: an undeclared
cross-concept `definite-direct-call` whose callee is a computed
`value-domain-inquiry` (§9.1's second table row, and the `WARN:` section of
its output) exits 0 while being carried by `check --json` as a non-blocking
`medium` finding. It is not counted as `checked`, and it is not a claim that
the workspace has nothing to look at — see `docs/exit-code-contract.md`'s
code 0.

## 4. `draft <artifact-kind>`

Already effectively nested: `draft <stage> <template_name> <target>` keeps
its shape unchanged, `template_name` filling the `<artifact-kind>` slot.
No legacy flat commands to reconcile — `draft` was never flat.

`template_name` is resolved through the one registry in
`scripts/draft_templates.py` (chainlink #105), which is also what
`draft --help` prints and what `init` copies into `.ligature/prompts/`;
`ligature draft --help` lists **every** shipped template, what it drafts,
where the artifact belongs, and which command promotes it:

| stage | template | drafts | target | promoted by |
|---|---|---|---|---|
| 0 | `evidence-intake` | evidence record | `evidence/<id>.json` | `promote-evidence` (mechanical) |
| 3 | `concept-to-code` | concept spec | `<crate_dir>/specs/<snake_case(concept)>.json` | `approve` |
| 3 | `boundary-drafting` | boundary contract | `<crate_dir>/specs/_boundaries/<boundary_id>.json` | `approve` |
| 3 | `interaction-drafting` | interaction spec | `<crate_dir>/specs/_interactions/<interaction_id>.json` | `approve <interaction> <protocol-debt>` (pair) |
| 3 | `bridge-drafting` | bridge specification | `<crate_dir>/specs/_bridges/<bridge_id>.json` | `approve` |
| 3 | `witness-drafting` | witness specification | `<crate_dir>/specs/_witnesses/<snake_case(concept)>.<query>.json` | `approve` |
| 3 | `exemption-drafting` | exemption record | `<crate_dir>/specs/_exemptions/<interaction_id>.json` | `approve-exemption-pair` |
| 3 | `protocol-debt-drafting` | protocol-debt record | `<crate_dir>/specs/_protocol_debt/<interaction_id>.json` | `approve` (pair) |
| 3 | `conflict-resolution-drafting` | conflict-resolution record | `specs/_conflicts/<id>.json` (workspace-level) | `approve` |
| 3 | `closure-profile-drafting` | closure profile | `specs/_closure/<cluster>.json` (workspace-level) | `approve` |
| 3 | `degradation-drafting` | degradation record | `specs/_closure/<cluster>.degradation.json` (workspace-level) | `approve` |

### Compile-time evidence records (#156)

Evidence kind `compile-time` classifies evidence about compiler-enforced
assertions or const-evaluation conditions. It is separate from the verifier
evidence kinds in `required_assurance.accepted_evidence_kinds`. This label
does not prove that a compiler ran successfully, record the compiler command
or toolchain, satisfy a reliance, or establish G14 closure. A source file
containing an assertion shows what is declared; a claim about an actual
compiler result must point to preserved output and still needs a trusted,
reproducible compiler workflow before it can support assurance.

Shape-only example (the values below are synthetic and must be replaced with
the actual repository, commit, source or output path, content hash, and line
range before use):

```json
{
  "schema_version": "1.0",
  "id": "E-1042",
  "kind": "compile-time",
  "claim": "The source declares a compile-time assertion for queue capacity",
  "origin": {
    "repository": "https://example.test/queue-project",
    "commit": "0123456789abcdef",
    "symbol": "TaskQueue::CAPACITY_ASSERTION",
    "path": "src/queue.rs",
    "content_hash": "sha256:0000000000000000000000000000000000000000000000000000000000000000",
    "line_hint": "24-31"
  },
  "semantic_disposition": "required",
  "lifecycle": "accepted",
  "confidence": "medium",
  "mode": "R"
}
```

Use the supported Stage 0 draft and mechanical evidence promotion:

```sh
ligature draft 0 evidence-intake evidence/E-1042.json \
  --var source_material='compile-time assertion and its preserved compiler output' \
  --var project_descriptor='<project descriptor JSON>' \
  --var prior_artifact='(none)' --var finding='(none)'
ligature validate-evidence
ligature promote-evidence evidence/E-1042.json
```

Evidence records are intentionally non-normative and have no `review` block;
`approve` is not their promotion path. The example's synthetic values must
not be treated as a real source record. A promoted `compile-time` record
remains source evidence only and does not become a proof certificate or
assurance record.

A name not in the registry is refused with the complete list for the stage
asked for (and, when the name belongs to the other stage, which stage it
belongs to) — one line at exit 1. It used to be
`error: no template at /tmp/ligature-data-XXXX/prompts/stage-3-<name>.md`:
a path the caller never typed, in a directory that did not exist when they
ran the command, naming no alternative, after `--help` had listed two of
the eleven. Every `prompts/*.md` is in the registry, enforced by a test, so
a template cannot ship undiscoverable and cannot be discoverable unshipped.

`closure-profile-drafting` requires `--var work_packages=<JSON array>`.
Use ids from approved Stage 7 plans for profile-first scheduling, or ids
from generated manifests for manifest-first scheduling. The profile remains
a human-approved declaration; G14 checks its membership against manifests
associated with the cluster's accepted promotion receipt.

## Concept-spec search roots (#149)

Boundary guarantee and witness query references resolve concept specs only
under the owning crate's `crates[].specs_search_root` in
`project-descriptor.json`. `validate`, `validate-witness`, `status`, `check`,
and the related gates use that same root. They do not fall back to a workspace
scan for authority. A descriptor-backed missing, invalid, ambiguous, or
mislocated concept spec is reported with the exact root and a repair step;
an otherwise plausible spec outside the root is diagnostic evidence only.
For `TaskQueue.C003`, add or repair the canonical, schema-valid
`task_queue.json` under the declared root, or correct the descriptor root.
Stable constraint IDs remain optional for compatibility: when a valid spec
has constraints without IDs, the result names that separate limitation and
Ligature does not invent an ID. The standalone validator's optional
`--specs-search-root` is its only authority because it has no project
descriptor.

### Stable constraint IDs (#154)

`constraints[].id` is an author-assigned stable identity (`C` followed by
three digits), accepted by Ligature's extended concept-spec schema even
though the vendored schema has not adopted the upstream extension. Preserve
IDs when revising a concept spec; assign each ID to one reviewed constraint,
keep IDs unique within the spec, and never recycle an ID for a different
constraint. Ligature does not derive IDs from source text, symbols, or array
position. A duplicate ID is rejected at draft and approval time because G2+
must resolve a reference to exactly one constraint.

To add IDs to an existing concept spec, stage a revision with
`ligature draft 3 concept-to-code <crate>/specs/<concept_snake_case>.json`,
review the generated `.draft`, then promote that exact draft with
`ligature approve --reviewer <human> <target>`. Approval remains the required
human checkpoint for this normative vocabulary. A G2+ reference such as
`TaskQueue.C003` whose resolved spec has no IDs stays visibly unresolved and
names both the requested ID and this repair path; a dangling ID also names
the spec and offers the two reviewed repairs: correct the reference to an
existing ID, or add the intended constraint and author-assigned ID through
the draft/approve path. Neither diagnostic asserts that the guarantee is
valid, and neither path weakens G2+.

## Interaction verifier policy (#151)

Descriptor-aware interaction drafting, approval, and workspace validation
resolve caller and callee concept specs only through the declared
`crates[].specs_search_root` values. A reliance's accepted evidence kinds must
be produced by the callee cluster's declared owner or a declared supporting
verifier, and the owning verifier's evidence kind must remain in the accepted
set; supporting evidence cannot substitute for the owner. An absent, invalid,
ambiguous, or mislocated spec prevents Ligature from inferring verifier
ownership. Interactions without reliances and without a `cross-verifier` edge
are not invalidated just because the descriptor default changes.

For an explicitly cross-verifier edge, compatible evidence intake does not
establish that verifier systems compose. Ligature surfaces the conditional
assurance ceiling, while G14's CG1 closure check remains authoritative: if the
achieved closure uses multiple verifier systems, it requires the accepted,
reviewed `harness-tested` degradation record. Standalone interaction
validation without descriptor context cannot establish project verifier
policy and does not claim to check it.

Before rendering the prompt or invoking the configured backend, `draft`
resolves the destination against the project write set. A path matched by
`allowed_roots` is writable. A path under `protected_roots` is writable only
when it is a supported canonical artifact destination handled by Ligature's
draft and review flow (for example, a boundary under a declared crate's
`specs/_boundaries/` or `evidence/<id>.json`). Crate membership by itself does
not authorize a draft: an in-crate path outside every allowed root is refused
before generation. Generic protected-write grants do not apply to `draft`;
they cannot widen `allowed_roots` or make an unsupported destination
promotable. Use the command that owns the relevant sanctioned protected write.

## 5. `approve <operation>`

| operation | legacy flat command | authority |
|---|---|---|
| `draft` | `approve` | `--reviewer` (required), single target |
| `pair` | `approve-pair` | `--reviewer`, interaction + protocol-debt, atomic |
| `exemption-pair` | `approve-exemption-pair` | `--reviewer`, interaction + exemption, atomic (R2 bootstrap) |
| `promotion` | `accept-promotion` | `--reviewer` + `--policy-path` + repeatable `--artifact`; Stage 4.5's own deterministic, no-LLM generator |

`draft` promotes every template in §4's table except evidence, whose
promotion path is `promote-evidence` (§10). Concept specs joined that set
in #105: until then `draft 3 concept-to-code` staged a file nothing could
promote, and `approve` refused a concept spec verbatim with
`no validator recognizes target ...`. A concept spec is normative — plan.md
§7.2's own human-sign-off list names "new concepts" first, its
`constraints[].id` is what a boundary contract's `callee_guarantees`
resolves against (G2+), its `queries[]` what a witness spec's G2
cross-reference resolves against, and its `queries[].witness_required` the
declared feature set G18 measures coverage over — so it is promoted by
`approve` with a human `--reviewer`, like every other normative artifact,
and its schema carries this pipeline's own `review` block
(`docs/concept-to-code-modifications.md` gap #7) rather than getting a
mechanical promotion path like evidence. The consequence is the point of
the fix: with a promoted spec present, `approve` on a boundary contract now
resolves `applies_to` and refuses one whose guarantee does not cover the
callee method. Without one it approves at exit 0 and reports `applies_to`
merely "unverifiable" — a missing gate that is silent, and silent exactly
where a human is signing off.

**Implemented by #102.** Every operation promotes an *already-staged*
draft: `approve <operation>` reads `<target>.draft` and never writes
content itself. The pilot (date-creusot `date-ligature-101`, mirrored from
full-ligature-port chainlink #106) met the resulting gap as a ~15-frame
`FileNotFoundError` traceback at exit 1 — nothing on stdout, and a message
naming `<target>.json.draft`, a file the caller was never told about, so a
typo'd target and a re-run of an approval read as a corrupt installation.
Three states reach it and all three now read as one line:

```
error: nothing was promoted: no staged draft at <target>.draft -- this command promotes an already-staged draft and never writes content itself: stage one with `ligature draft <stage> <template> <target>` (`ligature draft --help` lists every template), or copy the target itself to <target>.draft
```

— a target nobody drafted; a target whose draft the promotion that created
it already consumed (the ordinary idempotency question, since every
pipeline step that is safe to retry asks it); and a record hand-written
straight to its target path, which is the state the `gate-g14` remediation
sends an operator to fix. The paired verbs promote all-or-none, so they say
so — `promotes all 2 drafts as one transaction` — and name every draft that
is *absent* in the same line, leaving a staged sibling exactly where it was
for the retry. The preflight lives in
`review_checkpoint.require_staged_drafts()`, the one function all three
promotion paths open with, so the three verbs cannot word the same refusal
differently; the `no staged draft at` opening is deliberately the one
`promote-evidence` already answered this identical condition with (§10). No
refusal writes anything, and none appends to
`ci/results/review_log.jsonl`: that trail records review events, and no
review happened. Exit is **1** through the same `PipelineError` fold (#83).

`promotion` is the one operation whose inputs must already carry both
requirements of #82 before anything is written:

- **provenance** — `accept-promotion` reads every accepted artifact's own
  `review` block back against the approval audit log
  (`ci/results/review_log.jsonl`, the append-only trail `approve` writes)
  and refuses when no matching approval entry exists — so `--reviewer`
  names *who is accepting the promotion*, never who approved the
  artifacts being promoted, and a `review` block that was merely typed
  into a file cannot pass. Artifacts with no `review` block (the reliance
  policy document, evidence records) have nothing to prove *here*, which
  is exactly the hole the second requirement fills;
- **a human ruling** — every artifact in the manifest must also carry a
  `ratified` verdict over its current content in
  `ci/results/human_rulings.jsonl`, recorded by `record-ruling --reviewer
  <name> --verdict ratified|rejected --artifact <path> [--artifact
  <path> ...]` (§1, §10). Provenance cannot ask whether a human has ruled
  on the accepted *set*: an unattended agent can run `approve` itself (its
  audit entries are indistinguishable), and records promoted outside any
  tool path have no review block to check. A `rejected` ruling, a missing
  ruling, or one recorded over an older version of the file all refuse.

A refusal exits 1 per the exit-code contract, names the offending
artifacts, and writes no receipt and no audit entry.

## 6. `report <report-id>`

| report-id | legacy flat command | writes? |
|---|---|---|
| `pilot-cluster` | `select-pilot-cluster` | no — prints a ranking/report to stdout only |
| `gold-set-measurement` | `measure-gold-set` | **yes**, by default (`ci/results/gold_set/`); today's `--no-write` flag carries over and suppresses it |
| `feature-ledger` | `generate-feature-ledger` | **yes** — `ci/results/feature_ledger.json`, a generated projection |
| `contact-sheet` | `generate-contact-sheet` | **yes** — `docs/witnesses/_contact_sheet.svg`, a generated projection |

Three of the four report-ids write a **generated projection**: a
derived, regenerate-from-source file that is never hand-edited, never
itself promoted, and never a gate input on its own (plan.md §16.5's own
"review projections, never promotion inputs" boundary — see
`docs/trust-and-compatibility-boundaries.md` §5 for the full write-vs-
authority table). `report` is therefore explicitly **not** a read-only
verb as a category; §4 of the trust-boundaries document lists only the
genuinely read-only top-level verbs, and `report` is not among them.

## 7. Internal operations `check` may recommend but never runs

Three commands are data-refresh/dispatch steps that a `gate` depends on:
`extract-c-static` (feeds `gate r1-g16`), `check-bridges` (feeds
`gate g9`), `render-witness` (feeds `gate g18`/`g19` and the `report`
generators). All three write to the workspace (`ci/results/c_static/`,
`ci/harness/` plus `ci/results/bridge_checks/`, and a witness's declared
`output.path` respectively). Generated bridge harnesses under
`ci/harness/` are part of the write-set audit: unless `allowed_roots` covers
them, `write-set-check` reports them as out-of-set; if `protected_roots`
covers them, the existing issue-scoped grant rules apply (#132).

**`check` is strictly read-only (see `docs/trust-and-compatibility-
boundaries.md` §4, `schemas/consolidated-check.schema.json`'s
`mutated_workspace: const false`) and never invokes any of these three
automatically.** An earlier revision of this contract claimed `check`
performed this orchestration on its own as a normal part of running —
that was wrong, and contradicted both the trust-boundaries document and the schema's own
`mutated_workspace` guarantee at the same time; #56 cannot implement all
three promises simultaneously, so this contract now commits to exactly
one: `check` reads, it never writes. When a gate's prerequisite data is
missing or stale, `check` reports that gate's `outcome` as `blocked` with
a `reason` naming the specific missing prerequisite, and — when nothing
more severe is already blocking — may *recommend* running the refresh via
`next_action` (`kind: automated-command`). Recommending a command is not
running it; the operator (human or an outer orchestration layer that is
explicitly not `check` itself) decides whether to run it.

When a descriptor-declared crate root is missing or is not a directory,
`check` reports a blocking `crate-prerequisite` finding. If C_static reports
are also missing, the `r1-g16` blocked reason names the absent roots, and
`next_action` asks the operator to create or scaffold them before extraction.
For a port workspace, `scaffold-crate --issue N --crate <name>` can create a
declared crate when an active issue-scoped write grant exists. `check` does
not recommend `extract-c-static` until the crate-root prerequisite is met.

**The stable part of that recommendation is `action_id`, not `command`.**
A round-3 external review found the first version of this fix still
pointed the ONLY machine-consumable field (`command`) at these same three
unversioned flat names — a consumer trying to key off next_action had
nothing stable to key off after all. Resolved by splitting the two
concerns `schemas/consolidated-check.schema.json`'s `next_action` now
exposes separately:

| stable `action_id` (v1.0, closed `enum`) | what it recommends | today's `command` value (advisory only, not covered by any stability promise) |
|---|---|---|
| `refresh-c-static` | run `extract-c-static` | `ligature extract-c-static [...args]` |
| `refresh-bridge-checks` | run `check-bridges` | `ligature check-bridges` |
| `refresh-witness` | run `render-witness` | `ligature render-witness <witness_id> --renderer <...>` |
| `author-interaction` | draft an interaction spec (see `schemas/examples/consolidated-check.blocked.example.json`) | `ligature draft interaction <target>` |
| `promote-evidence` | promote a staged evidence draft (chainlink #79) | `ligature promote-evidence <target>` |

`action_id` is required whenever `next_action.kind` is `automated-command`
and forbidden otherwise, and is schema-closed to exactly the five values
above as of v1.0 (round-4 external review: an earlier revision left this
field an open pattern, which let any well-formed but undefined string —
`invented-unstable-action` was the confirmed repro — validate; that is
not actually a versioned vocabulary, so it's closed with a JSON Schema
`enum` instead). `command` is always present and non-null whenever `kind`
is `automated-command` — its VALUE carries no stability guarantee and may
point at a legacy flat name that changes shape, but the field itself is
never omitted or null for this kind (a still-earlier revision of this
paragraph claimed `command` "may be null" here too, which directly
contradicted the schema's own conditional; that claim is removed, not the
requirement). Automated tooling consuming `check --json` output MUST
branch on `action_id`, never parse or pattern-match `command`. Extending
this enum with a new value is an additive, minor schema-version change,
same discipline as any other enumeration in this contract; #56 is
expected to add more as `check`'s own recommendation logic grows (e.g.
for further `validate`/`gate`/`approve` follow-ups), each one landing
here and in the schema together, never one without the other.

**Structured next action (chainlink #235).** Every `next_action` object
carries the same small shape, built by one shared helper
(`scripts/next_action.py`) so `status`'s stage guidance and `check next`
cannot drift apart:

| field | type | meaning |
|---|---|---|
| `kind` | enum | `automated-command`, `human-decision`, `external-authority-missing`, `backend-unavailable` |
| `description` | string | the human-readable next step |
| `missing` | string | **required** — the absent input this action would supply, named concretely |
| `supplied_by` | `"human"` or `"agent"` | **required** — who can supply `missing`: a human-authority checkpoint, or work an unattended agent may perform |
| `command` | string or null | the literal invocation, when there is one; null for a pure decision |
| `prerequisite` | optional array | ordered `{missing, supplied_by, command}` records for a multi-step remedy |
| `action_id` | enum | stable identifier, required for `automated-command` and forbidden otherwise |

`supplied_by` is independent of `kind`: a `human-decision` action may list
agent-work prerequisites (draft an artifact) before the human checkpoint
that approves it. Consumers should read `missing`/`supplied_by` for "what
and who", and `action_id` (never `command`) for an automated action's
stable identity. `schemas/consolidated-check.schema.json` defines this
shape (`$defs/next_action`, `$defs/next_action_prerequisite`).

**Missing-input refusals carry the same shape (chainlink #236).** The
commands below do not decide a project's next stage; they refuse because
an input they only consume does not exist. Each refusal now includes the
same `next_action` object (never a second shape):

* `generate-work-package` with `error.code: missing-source` because no
  promotion receipt exists for the selected cluster emits a top-level
  `next_action` (`human-decision`, `supplied_by: human`) naming
  `accept-promotion` as the human checkpoint that mints the receipt and
  the approved Stage 3 boundary/interaction/closure artifacts it requires.
  `error.required_inputs` names those specific inputs and exact command
  instead of the generic list of five artifact families. The text refusal
  prints the same action after the `error:` line. Exit code stays 2.
* `validate-work-package` (both `validate work-package` and the
  standalone CLI), `run-verifier` (`--dry-run`, `--fetch-cache`, and a
  real run), `run-verifier --check`, and `record-assurance`, when the
  work-package manifest they must read is missing, emit a
  `human-decision` `next_action` whose `missing` is that manifest path and
  whose `prerequisite` list is: author a Stage 7 plan, take the human
  exact-path `authorize-write --path <that manifest> --op write` grant,
  then run `generate-work-package --plan ... --issue ... --toolchain ...
  --target ...`. The description states that none of these readers can
  create the manifest. Exit codes stay 1/2 as before.
* JSON surfaces carry the field in the same place a refusal document
  already lives: `generate-work-package --json` puts `next_action` beside
  `error`; `run-verifier --json` (and its always-JSON `--dry-run`) emits a
  refusal document `{error, next_action}`; `run-verifier --check --json`
  adds `next_action` beside `valid`/`errors`. `validate-work-package` and
  `record-assurance` have no JSON mode, so the field appears in their text
  refusal.
* `gate-g14` refusing because `specs/_closure/` does not exist uses the
  same text refusal surface: the `error:` line names the real producer
  commands, and the following `next_action` (`human-decision`,
  `supplied_by: human`) names the agent draft
  `ligature draft 3 closure-profile-drafting <target> --var work_packages=<JSON array of WP ids>` and the human
  checkpoint `ligature approve <target> --reviewer <human>`. It no longer
  points at `docs/closure-profile-schema.json` as though authoring a
  profile were the step; approval is a human checkpoint and `gate-g14`
  cannot accept an unapproved profile. Exit code stays 1 through
  `pipeline.py` and 2 through the standalone `scripts/gate_g14.py`, as
  before (chainlink #237, parent #234 defect 4).

**Exit 0 is not progress (chainlink #234 defect 5, documented by #235).**
`check next` can exit **0** while `next_action.kind` is `human-decision`
(for example, a Stage 7 plan or a Stage 3-6 prerequisite). The exit code
describes the consolidated gate result; it is not a statement that an
agent has work it may run. An automation loop MUST branch on
`next_action.kind` and `next_action.supplied_by`, never on exit 0 alone —
repeating a "successful" `check next` that names a human checkpoint is an
infinite loop, not progress. This changes no exit code: `check` still
returns `result.exit_code`, and `human_decision_required` (exit 3) is only
one condition among several (see `docs/exit-code-contract.md`).

**Not-applicable is not not-yet-reached (chainlink #208).** When a valid
descriptor declares toolchain selections, verifier output files exist under a
crate root (for example Creusot's `<crate>/verif/**/proof.json` or
`<crate>/why3find.proofs/*.json`),
C_static/bridge-check data exists, or a promotion receipt exists — but no
work-package manifest is present under `ci/manifest/` — `check` must not
report the downstream gates as `not-applicable`. It reports them as
`skipped` with a reason beginning `not yet reached:`.

**A started Stage 3 is not a started Stage 7 (chainlink #235, defect 1).**
`generate-work-package` validates its Stage 3-6 inputs (a promotion
receipt, interaction specs, boundary contracts, closure profiles) before
the Stage 7 write grant, so a workspace with verifier output but no Stage
3-6 artifact file cannot reach Stage 7 at all. In that state:

* `status` and `check` say **`No Stage 3 artifacts`** and name the
  prerequisite first — never `Stage 7 not started`;
* the `next_action` is a `human-decision` whose `missing` is the approved
  Stage 3-6 artifact set, whose `prerequisite` list names both the agent
  drafts (`ligature draft 3 concept-to-code <target>`,
  `ligature draft 3 boundary-drafting <target>`,
  `ligature draft 3 interaction-drafting <target>`,
  `ligature draft 3 closure-profile-drafting <target> --var work_packages=<JSON array of WP ids>`) and the human
  checkpoints (`ligature approve <target> --reviewer <human>`, or
  `ligature approve-pair <interaction> <protocol-debt> --reviewer
  <human>`, then `ligature accept-promotion <cluster> --reviewer <human>
  --policy-path <policy> --artifact <path>`);
* only once at least one Stage 3-6 artifact file exists (draft, invalid
  and drifted ones still count as started; their own findings say what is
  wrong) does the `stage-7` finding fire, with the reason beginning exactly

```text
Stage 7 not started: no ci/manifest/WP-*.json
```

and the sanctioned next sequence (`draft plan` → `authorize-write` →
`generate-work-package`). The finding is a warning: it makes the stage
visible without changing the documented exit code. Its `next_action` is a
`human-decision` naming that sequence, with `prerequisite` entries for the
plan (human-authored) and the exact-path `ligature authorize-write` grant;
it offers no `action_id`/`command` because the plan is authored rather than
generated and `authorize-write` is a human checkpoint. A plain initialized
workspace with no verification evidence keeps the existing
`not-applicable` outcomes; the distinction is what prevents an unstarted
Stage 7 from reading as a finished project.

For a review-required artifact, `check next` also checks approval provenance
before relying on its `review` field. A matching `ci/results/review_log.jsonl`
entry establishes that the sanctioned approval path ran; it does not prove a
human made the decision. Before Stage 4.5, an exact-content `ratified` ruling
in `ci/results/human_rulings.jsonl` is the separate human checkpoint. When
that ruling is missing or stale, `next_action` is `kind: human-decision`,
names the artifact, and describes the supported
`ligature record-ruling --reviewer <your-name> --verdict ratified|rejected
--artifact <path>` command. Its `command` remains null and it has no
`action_id`, so automated consumers cannot execute or infer authority from
the recommendation. A reviewer name inside an artifact is never treated as
the human's identity.

The three flat commands themselves are **not** promoted to stable public
API by this contract — no removal version is promised because they are
not being deprecated, they are being kept as the only way to actually
perform the refresh `check` can merely name. Their existing flat names
keep working (CI matrices that parallelize C_static extraction by target
triple, for instance, still need direct invocation) but that surface is
explicitly unversioned: it may change shape without notice, and is not
covered by §9's alias-removal policy — this is exactly why `action_id`,
not `command`, is the contract surface.

## 8. The `status` stub → `doctor`

Today's `status` (`cmd_status`, pipeline.py:1909) prints a **capability
manifest** — which flat commands exist and which stages remain
unimplemented. That is categorically different from #56's real
`ligature status`, which will report **project state** (per-artifact
lifecycle, per-obligation assurance, per-cluster closure — see
`schemas/project-state.schema.json`). Reusing the name for both would let
a capability list stand in for a project-state report, exactly the
conflation #55 was opened to prevent.

Resolution: the existing capability summary moves to `doctor`'s
capability-reporting half (`doctor` also owns install/version diagnostics
under #57/#58; a capability listing is one more thing a doctor reports).
**`status` is reserved exclusively for project state, unconditionally,
from the product's first packaged release** — there is no version window
in which the bare name means anything else. No packaged `ligature`
binary has ever shipped (#57 is what would ship one), so there is no
real compatibility obligation to honor a "`status` = capability list"
meaning under any version umbrella; inventing a 1.x transition window for
a meaning that has never been publicly released was itself the defect an
earlier revision of this contract had, alongside contradicting §1's own
grammar table, which already lists `ligature status` as the #56
project-state query.

Today's literal `python3 scripts/pipeline.py status` invocation (source
checkout only, pre-packaging) is not covered by this contract's
compatibility-alias policy (§9) at all — it is this repository's own
development-time behavior, not a released product's public API.

**Implemented by #56.** `status` now prints real project state
(`cli-contract §1`'s grammar, `schemas/project-state.schema.json`) and
`check` prints the read-only consolidated check
(`schemas/consolidated-check.schema.json`); this is the change that
rewired `cmd_status`. The old capability text did not disappear — it moved
to `doctor`, which now owns it (alongside the install/version diagnostics
#57/#58 will add), so there is no version window and no deprecation notice
owed: `status` means project state unconditionally, and `doctor` means the
capability manifest unconditionally.

**Implemented by #58.** `doctor` also owns the install/version
diagnostics the resolution above anticipated. It reads the ownership
manifest at `ci/manifest/installation.json`, classifies every installed
file (`unchanged`/`upgrade`/`conflict`/`missing`/`obsolete`/`user-owned`),
and — because the `ligature` skill's authority section is canonical,
hash-pinned product content — recomputes that authority region's hash and
verifies it. A modified managed file (including an edited authority
region) makes `doctor` exit non-zero; it never auto-repairs. `init`
installs, `migrate` is the explicit, human-invoked recovery path.

**Implemented by #175.** `migrate --upgrade`'s audit is a post-write
report, not a write receipt. It now distinguishes `files_written` (the
managed paths this run actually wrote) from `changed_paths` (the
ownership-manifest record diff), because a user-owned file such as
`project-descriptor.json` can appear in the latter when its recorded base
hash is re-based to content already on disk: the user-owned file's bytes
are never written, and the audit now says so with `file_written: false`,
`change_kind: "manifest-record"`, and `user_owned_files` (`written`,
`records_updated`, `records_rebased`). The same audit validates the
user-authored inputs the upgrade did not write — the descriptor (schema,
including the disjoint write-set glob rule), every existing
work-package manifest under `ci/manifest/`, and every concept spec under
the descriptor's declared `specs_search_root` — using the same validators
`doctor`/`check` use. Those findings appear under
`post_upgrade_validation` and in `required_human_action`, which also names
`ligature check --json` for the consolidated set. A successful upgrade
therefore exits **1** when the post-upgrade validation has findings, while
`result` stays `current`: the write completed, and the remaining work is
user-authored repair. `docs/exit-code-contract.md` records the exit
semantics.

**Implemented by #64.** `doctor` and `version --verify` also report the
running build's source provenance from its embedded attestation: the
`source_commit`, and for a build made from a dirty working tree a `source:`
line naming it `DIRTY working tree` with a `working_tree_diff_hash` over the
uncommitted state. A dirty build is still a self-consistent, correctly
attested artifact, so this is reported, not treated as an integrity
failure; `PROVENANCE.json` carries the same three fields.

**Implemented by #74.** `doctor` also validates the user-owned
`project-descriptor.json` against the product's own
`schemas/project-descriptor.schema.json` -- the same schema and validator
`check` fails closed on -- and annotates the descriptor's `user-owned`
inventory line with its schema state (`schema: valid`, `schema: invalid
(see check for detail)`, `schema: absent`, or `schema: unreadable`). A
descriptor state `check` reports `invalid_input` for (invalid, absent, or
unreadable) makes `doctor` exit **2** -- the exit-code contract's
invalid-input code, checked before every other condition per its
precedence -- so a workspace the pipeline cannot check is never reported
as a healthy, current installation. `check` remains the detail surface
for the offending property; `doctor` never repairs the descriptor (it is
user-owned, and `migrate --force` refuses it).

**Implemented by #245.** `doctor` also checks the verifiers the project
actually uses. It derives the supported table from the tested, selectable
compatibility-matrix entries, discovers use from
`verifier_backends`, `toolchains[]`, and work-package manifest harnesses,
and asks each installed executable for its own version. It prints a
`Verifier versions:` section; `none in use` is a clean result, while an
absent or unsupported used verifier is a blocking doctor state and exits
**1**. A matrix entry's optional `binary_sha256` is compared when declared,
never required. The same observations become high-severity
`verifier-version` findings in `check`, so the two surfaces cannot disagree
about a workspace. A manifest-only project with no declared verifier
configuration still gets unsupported/version-unavailable findings, but an
absence there is marked not-required rather than inventing an install
obligation; once any verifier surface is declared, every used verifier is
required.

**Implemented by #109.** That descriptor gate follows the global
`--descriptor` flag, which `doctor` had been accepting and ignoring: it
resolved the descriptor from `ci/manifest/installation.json`'s own
`descriptor_path`, so `--descriptor <invalid>.json doctor` printed
`schema: valid` and exited **0** -- a clean verdict about a file it never
opened -- while `status`, `check` and `write-set-check` all failed closed
on that same file. Four commands could not be made to agree about which
descriptor was in force, and the disagreement was a false pass on the
command an operator is most likely to reach for as a pre-flight gate.

`doctor` now validates the descriptor `--descriptor` names, resolved
exactly as the other commands resolve it (as given: absolute, or relative
to the cwd, and not required to be inside the workspace), and reports it
as its own `descriptor in force: <path>  schema: <state>` line above the
inventory. The inventory is unchanged: `--descriptor` selects the
descriptor doctor *validates*, never the one `init` installed, so a
`user-owned` line for the installed descriptor and a gate line for a
candidate are two statements about two files rather than one silently
standing in for the other. Naming the installed descriptor is not an
override -- the two paths are compared after resolution, so
`--descriptor <workspace>/project-descriptor.json doctor` is byte-identical
to plain `doctor`. A flag that was never supplied is not an override
either: `--descriptor`'s filled-in default is the workspace default, and
treating it as an operator's choice would make a never-initialized
workspace fail closed on a descriptor file it never had.
`migrate` deliberately keeps recovering the descriptor the manifest
recorded -- it recovers what `init` installed, not what a caller is
trialling -- so it is never handed the flag.

**Implemented by #155.** `doctor` lists
`generate-work-package` as an implemented Stage 7 command. This is the
plan-driven generator: it consumes an explicit validated plan and validated
workspace artifacts under the documented grant checks. It does not infer a
plan or package scope from promoted I/O. `doctor` reports automatic
promoted-I/O plan synthesis separately as not implemented; command presence
does not claim that automatic workflow exists.

**Implemented by #108.** Every command that loads the project descriptor
loads it through one shared guard, so a workspace with no
`project-descriptor.json` is reported the same way everywhere instead of
only where some caller happened to pre-check the file.
`extract-c-static` and `validate` used to reach the user as a raw
`FileNotFoundError` traceback at exit 1 -- so did `check-bridges`,
`gate-g9`, `gate-g14`/`g18`/`g19`/`g20`, `generate-feature-ledger`,
`generate-contact-sheet`, `measure-gold-set`, `select-pilot-cluster`,
`draft`, `approve` and `promote-evidence`, which left a worker with a
traceback as the only signal that a pilot root was not initialized yet
(the swisstable-verus pilot's `swisstable-verus-mcp-007`). The condition
is now one line on stderr and nothing on stdout --

```
error: cannot read project descriptor <path>: no such file -- run `ligature init --mode <mode>` to create one, or pass --descriptor <path> to name a descriptor that exists
```

-- naming both the file the command wanted and the command that creates
it, which is the message `migrate --upgrade` already gave for the same
root ("workspace is not initialized; run `ligature init --mode <mode>`
first"). Exit is **1** through the pipeline's documented `PipelineError`
fold (#83) and **2** from the standalone CLIs, which already did
(`measure-gold-set`, `select-pilot-cluster`, `validate-work-package`,
`validate-promotion-receipt`); the exit-code contract's invalid-input code
2 is the target for every surface, and `pipeline.py`'s dispatch does not
reach it yet for the reason `docs/exit-code-contract.md` records as known
drift (#56/#57/#58). Because the guard's message names the file itself,
the two standalone call sites that used to wrap it in their own
`cannot read project descriptor` prefix -- which printed the path and the
phrase twice for one missing file -- now print the guard's line
unchanged. A missing file, a directory and undecodable bytes are three
distinct conditions with three distinct lines, so a `--descriptor` naming
a directory is never answered with advice to run `init`. The commands that
report an absent descriptor as data -- `status` (`descriptor: absent`,
exit 0), `check` (`invalid_input`, exit 5) and `write-set-check`
(`descriptor: absent`, exit 2) -- are unchanged: they never needed the
file, so they never had the crash. Related but fixed elsewhere: the same
crash *shape* on a different input -- a missing `<target>.draft` sibling
for `approve` / `approve-pair` / `approve-exemption-pair` -- is
chainlink #102's, and that pre-flight belongs to those commands rather
than to the descriptor loader (§5).

**Implemented by #75.** `check` also fails closed on installation
integrity: when the descriptor's `gate_integrity` pins are drifted,
missing, or unverifiable against the ownership manifest's recorded hashes
(`status --json`'s `gate_integrity.state` is anything but `pinned`),
`check` reports the `gate_integrity_failed` condition and exits **5** --
the exit-code contract's new top-precedence code, so a compromised gate
definition voids every other signal the run could produce -- with one
high-severity finding per drifted or missing path naming it (or a single
workspace-level finding when no individual path can be named). The same
run drops `status --json`'s `installation_manifest.state` from `current`
to `drifted`/`unknown`, so the machine-readable status no longer reports a
clean installation whose gate definitions have been altered. `doctor`'s
`skill authority hash` line is derived from the manifest's recorded
`authority_hash` (plus the file's conflict state), so a tampered
skill-authority file is never attested as `verified` on the line directly
above that file's `CONFLICT` line, and `init` installs
`schemas/project-descriptor.schema.json` into `.ligature/schemas/`
alongside the other two bundled schemas.

**Implemented by #77.** `ligature write-set-check` makes the descriptor's
`write_set` (`allowed_roots` / `protected_roots`) machine-checked rather
than merely declared: it reports the files in the workspace that are
outside every `allowed_roots` pattern and not otherwise accounted for by
the ownership manifest, a declared user-owned document, a pipeline
artifact, a declared crate's `specs/` tree, or a canonical pipeline
location (`ci/results/`, `evidence/`, workspace-level `specs/_<kind>/`,
`docs/witnesses/`) -- the date-creusot pilot's `rust/rogue/evil.rs`
repro, which every v1.0 command reported nothing for. Creusot 0.16 native
certificates directly under a declared crate's `why3find.proofs/` directory are
accounted for when a `creusot` toolchain selection covers that crate (#323); a
certificate elsewhere, nested deeper, or for another verifier still reports. It
also reports the
files inside `protected_roots` that nothing vouches for (the
protected-surface audit, non-blocking), and flags the vacuous
declaration shapes the schema accepts -- an `allowed_roots` pattern
matching every path (`"**"`), an empty `protected_roots`, and an
`allowed_roots` pattern that makes the canonical `specs/_closure/**`
closure-artifact directory ordinary writable space -- as violations of the
write set's own purpose. This includes an overlapping declaration where a
`protected_roots` pattern also names the path: `allowed_roots` wins in the
enforcement path, so the protected half adds no boundary and an exact-path
grant still refuses the canonical file. The
last one is the M4-pilot prerequisite (chainlink #131): closure profiles
and degradation records are protected pipeline artifacts, so allowing that
path would silently make a hand-written profile undetectable and leave no
exact-path grant able to cover its canonical file. `status --json` carries the
verdict as `write_set.state` (`clean` / `violations` / `unknown`),
`check --json` carries one high-severity `write-set` finding per
violation (so `check` exits 1 on an out-of-set file, the same
blocking-findings code every other high-severity finding uses), and the
command itself exits 0/1/2 per the exit-code contract. The same change
closes the descriptor-level `gate_integrity` path-escape gap: an entry
resolving outside the workspace (absolute, or a `../` traversal) is
refused rather than hashed against someone else's file -- the discipline
`validate_work_package.check_gate_integrity` already applies to
work-package manifests.

**Build and runtime state is not agent output (#176).** The filesystem
walk skips paths the workspace's own git ignore rules exclude, read from
`git ls-files --others --ignored --exclude-standard` when the workspace
has a `.git` entry. Tracked files are never reported by git as ignored,
so a committed file remains subject to the write set no matter what a
`.gitignore` says. It also prunes standard build/tool directories --
`target/`, `node_modules/`, `.venv/`, the common Python test/lint caches,
and Chainlink's `.chainlink/` runtime state -- even when the workspace is
not a git checkout. The Neargye pilot's documented `cargo build` / `cargo test` steps left a 129 MB
`target/` tree (664 of 721 findings) and `.chainlink` runtime state (36
findings), which made the check permanently red for following its own
reproduction instructions. Skipping happens at the walk, before any root
or grant lookup: build output inside `allowed_roots` or `protected_roots`
is still build output. A real out-of-set write is untouched by either
rule and remains a violation.

Descriptor loading also rejects any `allowed_roots` / `protected_roots`
glob pair whose languages intersect, using the same exact pattern
intersection checker as Stage 7 G13. This runs before later work-package
gates; `init` checks the rendered descriptor template before writing it.
The shipped port and greenfield templates scope Cargo/build/Kani files to
the workspace root or `crates/*`, so those protected patterns do not
overlap the source and test roots (#133).

`doctor` runs the same semantic descriptor checks as `check` and `status`.
An allowed/protected overlap makes the descriptor present-invalid, causes
`doctor` to exit 2, and prints both conflicting patterns with a scope
repair: review and narrow or otherwise revise the declared patterns so
they are disjoint while retaining the protected-root boundary (#144).
Doctor never edits the descriptor or silently narrows the user's policy.

Each `crates[].crate_dir` is resolved from the workspace root. Absolute
paths, `..` traversal, and symlinks that resolve outside the workspace
make the descriptor invalid before crate validators or extraction run
(#146). A symlink resolving to another in-workspace directory is allowed.
A missing but otherwise in-scope crate remains a separate prerequisite:
once higher-priority descriptor review is complete, `check` reports it
and recommends creating or scaffolding the crate before extraction; crate
commands refuse until the directory exists.

**Descriptor fixture values require an explicit P0 decision (#145).**
`check` identifies shipped example values that remain in the descriptor,
including `port_source.oracle_build_command` even when other port fields
were edited. Replace obvious sentinels such as `review.reviewer` and
`port_source.repository`. If a legitimate value intentionally matches its
shipped example, record that decision with
`ligature accept-fixture-value --path port_source.oracle_build_command
--reviewer <name>` (or the exact field named by P0). The record includes
reviewer, date, and a SHA-256 of the canonical JSON field value; changing
the value makes the record stop satisfying P0. `init` creates no acceptance
records, and this command is a human checkpoint.

**`protected_roots` is enforced (#103).** #77 shipped the protected half
as an *accounted-for* category, and two location carve-outs made it
invisible rather than merely soft: any file under `ci/` (a canonical
pipeline location) and any file under a declared crate's `specs/` tree
passed for free. The date-creusot pilot planted three files inside its own
`protected_roots` -- `ci/manifest/PROBE.json` and two spec-tree probes --
and `write-set-check` reported `write set: clean`, `violations: []`, exit
0, output byte-identical to the no-probe baseline, in three consecutive
releases (1.1.0 through 1.2.1). A file inside a `protected_roots` pattern
is now a **violation** unless a declaration vouches for that specific
file: product-managed in the ownership manifest, a declared user-owned
document, the ownership manifest itself (which records the managed set and
so cannot vouch for its own path out of it), or a **pipeline artifact** --
a file the pipeline's own artifact system recognizes, by the same
discriminators `status` uses (the kind's identity field; the
`work_package` / `definition_of_done` keys for a work-package manifest).
The broad carve-outs are gone: only `ci/results/` and `ci/cache/cargo-home/`
remain canonical pipeline-output prefixes, and no canonical path excuses a
file inside `protected_roots`. `ci/cache/cargo-home/` is where
`run-verifier --fetch-cache` writes its pinned Cargo cache
(`<lockfile-sha256>/.ligature-cache.json`, `.package-cache`, the registry
tree), so a sanctioned verb's own output cannot trip the check a worker runs
under (#244); the exemption is narrow -- sibling paths under `ci/cache/`
remain ordinary write-set paths because nothing else writes there.
`ci/harness/` is audited as an ordinary write-set path,
so a generated harness outside all declared roots is reported. The two
violation classes are reported separately, each labelled, because only the
second is a breach of the installed skill's authority boundary 5:

| class | meaning | blocking |
|---|---|---|
| `out-of-set` | written where no root permits at all | yes (exit 1) |
| `protected-write` | written inside a protected root the pipeline owns, in a file the artifact system does not recognize | yes (exit 1) |
| `declaration` | a write-set shape that enforces nothing (`allowed_roots: ["**"]`, `protected_roots: []`) | yes (exit 1) |
| *(audit)* | a protected file in a location the pipeline writes nothing into (a project's own `Cargo.toml`, `.github/`, `scripts/`) | **no** -- see below |

**What stays non-blocking, and why.** A protected file in a location the
pipeline writes nothing into is reported in `protected_unvouched` and in
a per-pattern `protected_surface`, but does not fail the check: nothing in
a workspace distinguishes the project's own `Cargo.toml` from one an agent
wrote, so failing closed on it would leave every mature workspace
permanently red and teach the operator to ignore the command. The audit is
now *complete* (no carve-out hides any of it) and `details` states in
words that the verdict does not cover those files, so a `clean` verdict can
no longer be read as "boundary 5 holds everywhere". The report also asks
that `clean` be distinguishable from "found nothing to check", which
`protected_surface` answers per pattern: every declared `protected_roots`
pattern is reported with how many files it covered, how many are
violations, and how many are unattributed; and a pattern matching no file
at all is named as such (`protected_root (matched no file): ...`), because a
protected root nothing matches protects nothing on disk and is not a
surface that was checked. Recognition of a pipeline artifact is not a
second hand-kept list of "which paths the pipeline writes": it comes from
`project_state._discover_artifact_files`, its kind -> identity-field table,
and a new `project_state.artifact_dirs()`, so the protected surface is
judged by the artifact system the pipeline actually runs and cannot drift
from it (asserted in both directions by
`ArtifactDirectoryConsistencyTest`). `<target>.json.draft` inside an
artifact directory is accounted for too -- `review_checkpoint.stage_draft`,
reached through `ligature draft`, is the pipeline's own command writing
inside a protected tree, and a staged draft is inert until `approve`
promotes it. A file *nested below* an artifact directory is audited rather
than called a violation, because the artifact discriminators disagree
about depth (`_discover_artifact_files` reads one level deep;
`validate_interaction.find_interaction_files` walks any depth deliberately,
so a nested placement surfaces as its own G1b violation) and its
provenance is not decidable in one place. The unclosed half of the
boundary is labelled rather than silent; what closes it is the same
discipline #105 and #113 applied to their own dead ends (an explicit
human-checkpointed command that writes the protected artifact, never an
agent's hand edit).

**Implemented by #114.** That last sentence named the shape of the remedy
without saying what to do about a protected write that is *sanctioned* --
which is not the same problem as a protected write that should not happen
at all. #113 hit it exactly (a workspace whose normative policy document is
a `protected_root` and whose only supported fix was a hand-edit no agent
could make), and #107 hit it from the other end (an interaction spec whose
only home is a `protected_root` an agent is forbidden to write). Enforcement
with no exit is enforcement that pushes the work out of the tool, and both
of the routes left were worse than the defect: widen `allowed_roots`, which
deletes the boundary the write is supposed to live inside, or hand-edit a
file, which is precisely what the conformance check cannot tell apart from
an intrusion.

`ligature authorize-write` is the third route: a **tool-mediated,
issue-scoped capability record** authorizing one bounded protected-root
write, appended to `ci/results/protected-writes.jsonl`, which
`write-set-check` consumes grants for conformance reporting, and
`scaffold-crate`/`generate-work-package` consume grants for their own bounded
generator writes; no command can use a grant outside its issue, path and op.

| flag | what it binds |
|---|---|
| `--issue N` | the issue this grant is scoped to (positive integer, required) |
| `--path P` | the exact workspace-relative path, or an explicitly bounded pattern |
| `--op K` | `write` (create or replace the content -- the only operation the check consumes) or `delete` (recorded for the audit trail; a file's absence is not observable here) |
| `--ttl S` / `--one-shot` | `expires_at = issued_at + S` (default 900s, ceiling 86400s); `--one-shot` binds one exact file instead of a standing grant, and is reported `spent` — an attribution, not a consumed count (see below) |
| `--issuer NAME` / `--issuer-kind human\|supervisor` | the named issuer, and which lane it issued in |
| `--note` / `--issued-at` | audit metadata only, and the timestamp the expiry is computed from (a timestamp in the future is refused: a grant cannot be issued for a time that has not happened) |

What a grant cannot do, each of them recomputed on read rather than trusted
from the record's own field -- the same discipline #112 applied to a
bridge's `callee_shape`:

* **not widen `allowed_roots`.** `authorize-write` refuses a path no
  declared `protected_roots` pattern covers *and* a path `allowed_roots`
  already permits, and the ledger is consulted on the protected branch only,
  so a grant can never excuse an out-of-set write even if a line were
  appended to the ledger by hand.
* **not authorize another operation.** `op` is a closed vocabulary and only
  the operation named is authorized; a `delete` grant cannot make an
  existing file clean.
* **not outlive its TTL.** The reader recomputes `expires_at` from
  `issued_at + ttl_seconds` *and* rechecks the TTL's own bounds
  (`1 <= ttl_seconds <= 86400`), so a hand-written line naming a year of
  authority with a self-consistent `expires_at` is rejected as well as a
  hand-edited one; an expired record authorizes nothing (it is reported as
  `expired`, not dropped). The other end of the window is closed too: a
  record whose `issued_at` is still ahead of the clock the checking run
  decides against is reported `not-yet-issued` and authorizes nothing — the
  only relation the reader recomputes (`now < expires_at`) would otherwise
  call a future-dated line unexpired — and `authorize-write` refuses to
  record one in the first place. Both boundaries are inclusive and both are
  decided by arithmetic against the run's own clock, so expiry and
  non-issue are deterministic: the same command over the same bytes reports
  the same verdict, with nothing to sleep for and no clock race.
* **not cover another issue or path.** A grant authorizes its own issue
  only, which is why `write-set-check`, `status` and `check` all take
  `--issue N` and all honor the same records; with no `--issue`, no grant is
  consulted at all and the verdict is exactly what it was before #114.
* **not be edited in place.** `grant_id` is a hash of the fields the
  grant's authority is of, so moving the authorization to another path,
  issue, operation, TTL or issuer under a preserved id is rejected. A
  repeated id in the ledger is a `duplicate`, and `authorize-write` refuses
  to record one at all, which makes a retry of the issuing command
  idempotent rather than a way to stack grants.

**The issuer is a named identity, never prose.** `--issuer` is required with
no default. `--issuer-kind human` (the default) is a human checkpoint on the
same terms as `approve`/`accept-policy`/`record-ruling` -- the installed
skill says an agent must never run it. `--issuer-kind supervisor` is the
automation lane, reachable only for an identity the descriptor explicitly
declares in `write_set.authorized_supervisors`, a machine-checkable
whitelist `write-set-check` re-verifies *every time it honors a record* --
so withdrawing the identity from the descriptor stops the grant on the next
run, and a hand-written record naming a supervisor nobody declared
authorizes nothing. `--note` is recorded and excluded from the grant id: no
prose field is consulted when deciding whether a grant authorizes a write,
and it cannot invalidate a real record either.

**Reported, not excused.** A protected write an active grant covered is
clean *and* leaves `authorized_writes[]` in `write-set-check --json` with its
grant id, issue, operation, issuer, expiry and status (`active`, or `spent`
for a `--one-shot` grant), counts under its pattern's
`protected_surface[].authorized`, and is named in `details`. The ledger
itself is carried in `grants[]` with every record's status
(`active`/`expired`/`not-yet-issued`/`other-issue`/`unverified-issuer`/
`duplicate`/`no-issue-named`/`ledger-protected`, plus #284's
`invalid-verifier-grant` for a hand-appended verifier record that is not the
narrow one-shot exact `specs/`/`evidence/` capability,
`no-verification-record` when no *current* passing record supports it -- a
record whose verifier is not the grant's issuer, or whose policy hash or
staged-draft hash is no longer current, does not (chainlink #286) -- and
`revoked` when a later `grant-revoked` event withdraws it) and every line that claims
to be a grant and is not usable with the reason -- including when the ledger
cannot be read at all, which yields no grant rather than an unproven one,
and names the reason in `grants.error` rather than only the word
`unreadable`.

**What `spent` is, and what it is not.** A `--one-shot` grant binds one
exact file (never a pattern), and the write it authorizes is reported
`spent` rather than `active` in `authorized_writes[]`. The *grant* stays
`active` in `grants[].entries[]` until it expires, because until then it
still covers the one path it names -- `spent` is about the write, not about
the grant. That attribution is the whole of what a one-shot grant enforces.
A workspace snapshot observes which files exist, not how many times each was
written, so `write-set-check` cannot tell the write a one-shot grant
authorized from a later edit to the same file -- and it says so, in
`details`, on every surface that carries it, rather than letting the word
`spent` imply a counter it never kept. The bound that does apply is the
grant's own TTL: the attribution stands until the grant expires, which is
why a one-shot entry carries its `expires_at` like any other and why a file
needing further sanctioned writes needs a further grant (each its own
append-only record). This is the same kind of residual `protected_unvouched`
is reported under, and it is a deliberate limit rather than an oversight:
enforcing a one-shot *count* would mean writing the observation down, and
`check`'s machine-readable `mutated_workspace: const false` guarantee
(`schemas/consolidated-check.schema.json`) is not available to spend on it.

**A trail inside a protected root is not a capability record.** A declared
`protected_roots` pattern covering `ci/results/` is a workspace
`authorize-write` refuses to record a grant in, so a record read out of one
cannot have come from the command whose rules `write-set-check` enforces. The
consumer therefore holds the same half of that rule rather than trusting the
writer to be the one that wrote: every record in such a ledger is reported
`ledger-protected` and authorizes nothing, and the pattern is carried in
`grants.ledger_protected`. The case that makes it load-bearing is a grant
naming the ledger's *own* path — honored, it would move that file out of the
protected-surface audit and report a declared protected root over
`ci/results/` as one that was checked and found vouched, which is exactly the
"a canonical pipeline location excuses a protected root" mistake #103
closed.

**The trust model, stated.** The ledger is an audit trail, not a signature:
the same model `record-ruling`/`human_rulings.jsonl` and
`approve`/`review_log.jsonl` already use, with the same residual -- an entry
*appended* by someone with write access to `ci/results/` is
indistinguishable from one `authorize-write` wrote. What #114 adds over that
is the recomputation above (an existing entry cannot be edited into a
different authorization) and one refusal that removes the residual's sharpest
edge: `authorize-write` refuses to record anything when the ledger itself is
inside a declared protected root, so a workspace cannot reach a state where
every append to its own capability trail is a boundary breach.

| surface | with `--issue N` | without |
|---|---|---|
| `write-set-check` | an active grant for that issue authorizes its own path/op | the pre-#114 verdict; `details` says no grant was consulted |
| `status --json` / `check --json` | the same write-set state, through the same call | the same |
| `authorize-write` | records the grant, exit 0 | records nothing, exit 2, one line naming the refused condition |
| `scaffold-crate` | consumes the record covering this manifest and writes it | writes nothing, exit 2, one line naming the issuing command |
| `generate-work-package` | consumes an active exact-path `write` grant and records the write | writes no manifest |
| `configure-cargo-profile` | consumes an active exact-path `write` grant for root `Cargo.toml`, validates the typed profile merge with Cargo, and records the authorization/profile/validation event | writes no profile setting |
| `configure-crate` | consumes an active exact-path `write` grant for the declared crate's `Cargo.toml` (and one per changed non-manifest build file), validates the selected `cargo-verus`, `cargo-creusot` or `cargo-kani` profile and records build-file hashes | writes no profile setting |

`--issue` is the same flag with the same meaning on every write-authorization
surface, so
none of them can report a different write-set verdict about the same
workspace and the same run; a `--issue` no grant can name (anything that is
not a positive integer, which `authorize-write` refuses) matches no record
and yields the same fail-closed verdict rather than a permissive one.

Stage 7 generation also consumes only an active exact-path `write` grant,
but it additionally records the successful write in this same ledger. The
grant remains the capability; the generation event is a use record that
prevents a deleted output from being recreated by replaying an old grant.
This use record does not make one-shot grants count writes for the general
filesystem walk, and `write-set-check` continues to report grants using its
existing status vocabulary.

**The generator that record feeds (chainlink #115).** All of the above makes
a sanctioned protected write *authorizable*; it says nothing about what the
bytes should be. A port-mode pilot whose declared crate does not exist yet has
no `Cargo.toml`, so `extract-c-static`, `validate` and `gate g14` all have
nothing to read, and until #115 the only supported bootstrap was a human
writing a `protected_roots` file by hand under `authorize-write` -- which
stalls the worker and yields a manifest nobody can reproduce.
`ligature scaffold-crate --issue N --crate <name>` is the missing half.

**It writes exactly two files, and they are not the same kind of write.** The
manifest (`<crate_dir>/Cargo.toml`) is a protected-root write and requires an
active issue-scoped `write` grant at exactly that path, read through
`write_authorization`'s own ledger reader and status rules -- the same ones
`write-set-check` consumes, so the verb cannot believe a grant is live when the
conformance check would report it `expired`, `not-yet-issued`, `other-issue`,
`duplicate`, `unverified-issuer` or `ledger-protected`. The source skeleton
(`<crate_dir>/src/lib.rs`) is inside `allowed_roots`, needs no capability record
at all, and is never overwritten once it exists. **That asymmetry is the
acceptance criterion, made literal:** a missing-crate pilot bootstraps without
anyone holding raw `Cargo.toml` write scope, because the one protected write it
does need is bounded to one file, one operation, one issue and one expiry --
and the `src/lib.rs` write needs none.

**Nothing is supplied.** There is no `--content`/`--manifest`/`--path` flag and
no way to name a target other than a declared crate: both files are pure
functions of the descriptor's declared `crate_dir` plus two module constants
(`version = 0.1.0`, `edition = 2021`), with no clock, no ambient file and no
neighbouring crate read into the decision. So a caller has nothing to inject, a
checkpoint has nothing extra to police, and the emitted bytes are checkable by
a consumer rather than asserted in prose. The verb writes no implementation
code and no normative policy or spec content, and refuses outright a target
that lands in a canonical pipeline artifact location, a declared crate's
`specs/` tree, or the pinned upstream checkout -- judged by `write_set`'s own
predicates, so the refusal cannot disagree with the conformance check about
which paths are spec artifacts.

**Idempotent, or it fails clearly.** A manifest already on disk holding exactly
the rendered bytes is reported `unchanged` and nothing is written; the second
run's `before_hash` equals the first's `after_hash`, which is what makes
determinism checkable. A manifest already on disk with *different* bytes is
refused, never overwritten -- a manifest is a build input somebody may depend
on. An existing `src/lib.rs` is reported `preserved` with its hashes and left
alone, because that content belongs to the implementing agent.

**Verified, not asserted.** Before reporting success the verb re-derives every
claim it makes and records each as a named check in its receipt
(`docs/scaffold-receipt-schema.json`): `descriptor` (via `doctor`'s own gate,
read against the file this run used, #109's discipline), `manifest` (re-parsed
as TOML and compared byte for byte with what the renderer claims to have
written), `source-skeleton`, `write-set` (`write_set.check_write_set`'s **own**
verdict, including whether it attributes this write to *this* grant id -- the
proof the capability record actually covered the write rather than merely
existing), and `doctor` (`ligature_install.inspect()`). Four are blocking;
`doctor` is recorded rather than enforced beyond its descriptor gate, because
this verb writes none of the files `migrate`/`accept-policy` own, and making a
pre-existing condition fail a bootstrap would hide which command fixes it. A
blocking check that fails exits 1 with the receipt still printed: at that point
the files are on disk, and the honest report is the one that says so.

| flag | what it binds |
|---|---|
| `--issue N` | the issue this scaffold is for (positive integer, required) -- the same issue the authorizing record was issued for |
| `--crate NAME` | the crate, as this workspace's descriptor declares it: the `crate_dir` or its final segment, never anything else |
| `--grant-id GW-ID` | optional, and a check rather than a filter: pins which record must authorize the manifest, and a mismatch is refused rather than silently substituted |
| `--json` | the versioned receipt: issue, grant consumed, both generated paths with before/after hashes, and every check's result |

### Stage 7 manifest generation (chainlink #122)

`ligature generate-work-package --plan <path> --issue N --toolchain <value>
--target <triple> [--feature <name> ...] [--grant-id GW-ID] [--regenerate]
[--adopt-existing] [--json]` is the
Stage 7 writer. The plan is a JSON or YAML `WorkPackageRequest`; it selects
scope but cannot supply normative content. Descriptor-backed canonical
promotion receipts, boundaries, interactions and bridges are loaded only
after their existing validators accept them. A closure profile is optional
for manifest-first scheduling. When one exists, it constrains package and
dependency membership; when it does not, G14 checks those relationships
after the profile is approved. The manifest deriver's field/source table is
the content policy; the command runs
`validate-work-package` over the result before attempting a write.
That validation uses the same descriptor-declared canonical boundary
directories as the `validate-work-package` CLI, so trusted assumptions must
resolve inside the project's declared crates before a file can be written. A
registry-form `assumption_id` is also resolved against `specs/_assumptions/`
at validation and generation time, so a plan or manifest naming an
unregistered id is refused where it is authored rather than only by a later
workspace-wide G21 pass (#210).

The only output path is `ci/manifest/<work_package>.json`, where the package
id comes from the plan. When the selected authoritative interaction declares a
Verus `input_domain_predicate` for a provided guarantee, the command also owns
the deterministic `ci/harness/input_domain_<obligation>.rs` source files its
manifest binds (chainlink #249), and writes nothing else. The plan's `issue`
must equal `--issue`; the grant
must be active for that same issue, have `op: write`, and name that exact
canonical path as an exact grant. Pattern grants are not accepted. The target
is atomically created; different existing bytes are left untouched unless
`--regenerate` is supplied. Before a regeneration or a no-op, the existing
bytes must match the latest grant-backed generation event for this canonical
path and package. Only an event that wrote the manifest (`created`,
`regenerated`, `adopted`) establishes provenance; an older matching hash, an
`unchanged` no-op event, and a same-package edit (for example a changed
`report.emit` or obligation scope) cannot. A prior grant must precede the
event and cover its exact issue, path and recorded time; it may have expired
since generation. Missing, edited, rolled-back or orphaned generation state
is refused without changing the manifest or the ledger. Restore the last
generated bytes from a trusted backup before retrying; deleting the file
cannot bypass the guard.

For a legacy manifest with no prior generation event, `--adopt-existing`
records an `adopted` event only when the existing bytes exactly equal the
fully validated candidate, under a fresh exact-path grant. It never rewrites
the manifest and cannot bless an arbitrary edit or replace existing
provenance. The adoption grant cannot authorize a subsequent change.

The ledger is trusted workspace audit state, not a cryptographically signed
history; simultaneous forgery of both the ledger and the manifest is outside
this hash-consistency check's trust boundary.



The grant id, issue, path,
before/after hashes and successful command result are appended as a strict
`work-package-generation` event in `ci/results/protected-writes.jsonl`.
`write-set-check` ignores that event as a capability. A previous successful
write prevents deletion from bypassing provenance; an identical
rerun remains a no-op and is itself auditable.

`--toolchain`, `--target` and repeatable `--feature` are provenance inputs;
the target and features must agree with the selected interactions'
`realization.config_scope`. Each `--feature` is additionally validated
against Cargo before anything is written (chainlink #231). The generator
reads `cargo metadata --offline --no-deps` for the crate(s) whose identifiers
the plan's functions start with, so a manifest can never record a feature the
package does not have and defer that failure to `run-verifier`. `default`
names Cargo's default feature set and is always accepted, including for a
crate with no `[features]` table. Every other name must appear in the
metadata feature graph, which includes implicit features for optional
dependencies. An unknown name refuses with `unknown-feature`, naming the
offending value and the declared features; no manifest or audit event is
written. A missing crate `Cargo.toml` or a failed metadata read refuses with
`feature-metadata-unavailable` rather than guessing. The base commit is read from the workspace Git
HEAD. `--json` prints the audit event on success; a refusal returns exit 2
with `error.code`, `error.message` and `error.required_inputs`, plus a
top-level `next_action` when the refusal is a missing input another
command can produce (chainlink #236). The human
surface names the refused input and points to the required grant command.
The resulting canonical file is discovered by project-state, `check`,
`write-set-check`, and Stage 8's G14 manifest loader. The generation command
and `validate-work-package` enforce G1a/§10.1; later project checks retain
their own gate results and fail-closed exit codes.

This is plan-driven generation only. Ligature has no automatic generator
that infers a plan or package scope from promoted interactions and other I/O;
`doctor` reports that separate capability gap explicitly.

### Legacy bare-function migration (chainlink #328)

`ligature migrate-work-package --upgrade --issue N [--grant-id GW-ID] [--json]`
upgrades the unique `ci/manifest/WP-*.json` whose `issue` is `chainlink:N`.
Each bare `functions[]` name receives the crate identifier selected by that
manifest's `write_policy.allowed_write_set` and the project descriptor. If
the allowed roots do not identify exactly one declared crate, the migration
refuses without writing. Already-qualified names are retained.

The command requires an active exact-path `write` grant for the manifest,
validates the fully upgraded candidate with `validate-work-package`, writes
atomically, and appends a `work-package-generation` audit event with
`result: upgraded` and `command: migrate-work-package`. It changes only
`functions[]`; obligations, requirements, assurances, and all other manifest
fields are carried through unchanged. Run `authorize-write` for the manifest
path before invoking the migration. A prior write grant cannot be replayed,
and all refusal paths leave manifest bytes and the audit ledger unchanged.


#### Mixed-verifier projects: one package per verifier (chainlink #209)

A work package's cluster has one owning verifier, and every
`provided_guarantees` entry must be producible by that verifier. A
mixed-verifier project (a descriptor with per-crate `toolchains[]`, or a
Creusot crate called from Verus) therefore uses **one package per
cluster/verifier**, not one package containing obligations from several
verifier systems. Each package keeps its own `--toolchain`/`--target`
provenance, and each cluster's closure profile keeps its own
`conditions.owning_verifier`.

The cross-package edge is expressed with the ordinary manifest fields:

- the provider's obligation id goes in the consumer plan's
  `required_obligations` (for example a Verus package requiring
  `Codomain.C001`, provided by a Creusot package);
- the provider package may also be named in `depends_on`. A dependency that
  belongs to another cluster's approved closure profile is a declared
  cross-cluster dependency; an id no profile names is still refused as
  dangling.

The required guarantee's `required_assurance` comes from the reviewed
interaction reliance, or from the provider concept's reviewed constraint.
It is checked against the **provider's** cluster policy, not the requiring
package's owning verifier: requiring Creusot deductive evidence from a
Creusot-owned provider is correct even when the consumer package is
Verus-owned. A package still cannot *provide* another verifier's obligation.

G14 evaluates the edge across packages: it follows `required_guarantees` to
the providing package, loads that package's `report.emit` record, and applies
`satisfies()` to the required assurance. Because that transitive closure then
contains evidence from both verifier systems, CG1's
`single_verifier_system` condition is **false** -- it is an evaluated gate
result, not an unchecked trust assumption. The cluster must declare its
actual degraded state (a reviewed degradation record with the accepted
ceiling, typically `harness-tested`, and a `partial` closure kind where
appropriate) rather than claiming full deductive closure. This split is the
intended model; Ligature does not accept a single mixed-verifier package.

#### Packaged workflow and common refusals (chainlink #124)

Run generation from the initialized project root after its descriptor,
accepted promotion receipt, and selected crate artifacts are valid. The
workspace must be the Git repository root and have a committed HEAD. If a
closure profile exists, the plan's `work_package` must appear in its
membership. Without a profile, package and dependency membership are
provisional until G14 checks the approved profile against manifests tied to
the cluster's accepted promotion receipt. Each selected interaction must
agree with the requested target and feature set. Function paths use Rust
crate identifiers, so a Cargo package named `black-box-fixture-core` is
referenced as `black_box_fixture_core::...`.

Both orderings are supported. In profile-first order, provide approved plan
ids as provisional membership; Stage 7 refuses any generated package omitted
from that profile. In manifest-first order, generate all cluster manifests
from approved plans before drafting the profile. In either order, approve the
profile through the human checkpoint, then run G14; a missing, extra, or
cross-cluster package blocks closure.
Both orders require one descriptor prerequisite: `specs/_closure/**` must be
declared in `write_set.protected_roots`, not `allowed_roots`. Closure profiles
and degradation records are protected pipeline artifacts, so the protected
declaration is what lets `draft`, the human `approve` checkpoint,
`write-set-check`, and an exact-path grant enforce the same boundary. A
descriptor that instead allows the path (or declares neither root) is refused
by `draft`/`approve` before staging with the remediation, and
`write-set-check` reports the allowed declaration as a violation. A path named
by both roots is still unprotected: `allowed_roots` wins in the enforcement
path, so an overlapping `protected_roots` entry does not make the canonical
file grant-eligible, and an allowed/protected overlap is rejected when the
descriptor loads. An exact-path grant cannot cover the canonical profile path
until the user-owned descriptor is corrected; do not hand-write the profile or
promote it from an unprotected path. `init` installs this protected
declaration in both the greenfield and port templates.

Profile-first:

```text
ligature draft 3 closure-profile-drafting specs/_closure/<cluster>.json --var cluster=<cluster> --var 'work_packages=["WP-A","WP-B"]'
ligature approve specs/_closure/<cluster>.json --reviewer <human>
ligature authorize-write --issue N --path ci/manifest/<WP>.json --op write --issuer <human>
ligature generate-work-package --plan <path> --issue N --toolchain <value> --target <triple> [--feature <name> ...]
ligature gate g14
```

Manifest-first:

```text
ligature authorize-write --issue N --path ci/manifest/<WP>.json --op write --issuer <human>
ligature generate-work-package --plan <path> --issue N --toolchain <value> --target <triple> [--feature <name> ...]
ligature draft 3 closure-profile-drafting specs/_closure/<cluster>.json --var cluster=<cluster> --var 'work_packages=["WP-A","WP-B"]'
ligature approve specs/_closure/<cluster>.json --reviewer <human>
ligature gate g14
```

Repeat the exact-path grant and generation for every manifest. The supplied
membership list must include the complete set of plans or generated manifests
for the cluster. A profile-first declaration is provisional until its
manifests exist, and a manifest-first set is provisional until its profile
is approved and G14 accepts the match.

The normal sequence is:

```text
ligature authorize-write --issue N --path ci/manifest/<WP>.json --op write --issuer <human>
ligature generate-work-package --plan <path> --issue N --toolchain <value> --target <triple> [--feature <name> ...] --json
ligature validate-work-package ci/manifest/<WP>.json
ligature doctor
ligature check --json --issue N
ligature write-set-check --json --issue N
```

`authorize-write` is a human checkpoint in its default lane. It must bind the
same issue and exact canonical output path the generator will use. The
manifest pins the actual bytes of every workspace file in descriptor
`gate_integrity`; the virtual `@adjudicator` installation pin is checked by
doctor/check and is not a workspace runner hash. G13 rechecks the manifest's
file hashes before Stage 7 accepts it.

| refusal code | common cause |
|---|---|
| `issue-mismatch` | the plan's `issue` differs from `--issue` |
| `unknown-feature` | a `--feature` other than `default` is not declared by the package crate(s), including optional-dependency implicit features |
| `feature-metadata-unavailable` | the crate `Cargo.toml` is missing or `cargo metadata --offline --no-deps` cannot report its feature graph |
| `missing-or-invalid-grant` | no active exact-path `write` grant matches the issue and canonical output |
| `invalid-closure-input`, `invalid-promotion-input` | an authoritative artifact is invalid, missing, or stale against its recorded hash |
| `missing-source`, `contradictory-source` | the selected cluster, obligation, bridge, crate, or configuration cannot be resolved consistently |
| `derived-manifest-invalid` | the candidate did not pass the same G1a/§10.1 checks as `validate-work-package` |
| `input-domain-spec-write-failed` | the manifest declares an `input_domain_predicate` but the generated `ci/harness/input_domain_*.rs` source could not be rendered or written; a refusal restores any source files it changed |
| `invalid-expression`, `invalid-bindings`, `unsupported-language`, `input-domain-not-verus`, `input-domain-label-missing` | the reviewed `input_domain_predicate` is outside the accepted representation, its guarantee is not `verus`, or its prose `minimum_scope.input_domain` label is missing |
| `target-conflict` | canonical output exists with different bytes; it is left untouched |
| `grant-replayed` | a successful grant is being used to recreate a deleted manifest |
| `ledger-invalid` | the protected-write audit history contains malformed grant or generation data |

Machine-readable refusals include `error.code`, `error.message`, and
`error.required_inputs`. A refused generation leaves no new manifest; an
existing conflicting manifest stays byte-for-byte unchanged. `check` keeps
its normal exit code for unrelated blocked gates, even when it discovers and
loads the generated package.

**Implemented by #78.** A user-owned normative document (`docs/reliance-policy.md`)
could not be drift-checked, and the ownership manifest recorded
`base_hash`/`expected_hash` for it that were never compared -- the
standing governance document could be rewritten, including to contradict
its own fixed resolution table, while `doctor`, `check` and `status`
all reported healthy. The on-disk content of a normative user-owned
document is now compared against the manifest's reviewed `base_hash`:
a mismatch or a missing file makes `doctor` report `DRIFTED`/`MISSING`
and exit 1, makes `check` emit a high-severity `policy-drift` finding
and exit 1, and drops `status --json`'s `installation_manifest.state`
from `current` to `drifted` with the drift carried as an open finding.
The recorded base moves only through the new explicit accept path
`ligature accept-policy --reviewer <name>` (analogous to
`accept-promotion`): `init`/`migrate` never re-base a normative
user-owned file to whatever is on disk, and the document must carry
exactly one `Policy version: <name>@<major>.<minor>` marker line -- the
same convention `accept-promotion` reads -- so the recorded hash always
corresponds to a policy that can yield a policy_version. The
descriptor's `compatibility_policy.reliance_policy_path` pointer was
also read by nothing: it is now validated (`check` fails closed when it
names a nonexistent file or a path outside the project root) and
consumed as the default for both `accept-policy --policy-path` and
`accept-promotion --policy-path`, with an explicit path that disagrees
with the declaration refused. A legacy manifest that records no
`base_hash` adopts the on-disk content once, so a pre-#78 workspace
becomes drift-checkable rather than permanently unverifiable.

**Closed by #113.** The marker line that requirement rests on made
Stage 4.5 unreachable in every workspace. `init` installs
`docs/reliance-policy.md` as the template, placeholders and all, so the
`Policy version:` line it carries is the literal
`<policy-name>@<major>.<minor>` placeholder — which yields no
`policy_version`. Both accept commands refuse such a document:
`accept-promotion` with `must have exactly one ... marker line -- found
0`, before it writes anything, and `accept-policy` — the one command
whose job is to accept this document — because the marker it required was
the marker it should have established. Meanwhile the document is a
`protected_root` in the installed descriptor and the hash-pinned skill
forbids any agent from writing into a protected root, so the only
supported way out of the deadlock was a hand-edit no agent could make. The
pilot measured it (chainlink #114, swisstable-verus, ligature 1.2.1): a
completely correct Stage 4.5 sequence — 14 boundary contracts, 15
interactions, 6 bridges and 1 conflict resolution, all approved at exit 0
— died at `accept-promotion`.

Two halves, both in the command that already owns the document:

* **`accept-policy --version <name>@<major>.<minor>`** stamps the single
  `Policy version:` line and records the stamped document as the reviewed
  `base_hash`, in one atomic write. That line and nothing else in the
  document changes; the value is validated against the same pattern the
  marker line itself accepts, so this command cannot produce a document
  `accept-promotion` would later refuse. It is also how a real version is
  bumped on a substantive policy change. Like `approve`, `accept-promotion`
  and `record-ruling`, it is a human checkpoint — never run it on a human's
  behalf. Without `--version` nothing is written but the manifest, and a
  document with no well-formed marker is still refused. A document with no
  marker line at all, or with more than one, is refused rather than
  guessed at.
* **Early reporting.** An unstamped marker is reported where it can be
  acted on long before Stage 4.5: on the document's own line of the
  `init`/`doctor`/`migrate` inventory (with the command named), as a
  non-zero `doctor` exit, and as a high-severity blocking
  `policy-version-marker` finding in `check --json` / `status --json`.
  `init` itself still exits 0 and still reports `installation: current`:
  an unfilled template is not installation drift — nothing conflicted and
  nothing was modified — so the two installation verdicts keep the meaning
  they had, and the outstanding condition is the finding. A *missing*
  document remains `policy-drift`'s own signal, so one defect never
  produces two findings.

**Implemented by #208.** `status` names a not-yet-started Stage 7 in the
human surface and the JSON document. When the workspace has crates,
declared toolchains, verifier output files, C_static/bridge-check data or a
promotion receipt but no `ci/manifest/WP-*.json`, the text output gains a
line beginning

```text
pipeline stage: Stage 7 not started: no ci/manifest/WP-*.json;
```

and `status --json` carries the same text as the summary of a medium
`stage-7` open finding. The line states the evidence that puts the project
past a blank workspace and the sanctioned next sequence. It changes no exit
code and does not claim the work package was attempted; a plain initialized
workspace with no such evidence prints no stage line.

### Kani cost and recorded freshness (#166)

status --json is a cheap read-only query by default. It checks recorded Kani source and harness hashes against the workspace and reports verification.mode: "recorded"; it does not launch Cargo or Kani. The project-state schema is version 1.1 and includes the verification mode. Use status --revalidate only when a fresh Kani run is wanted; it reruns each recorded harness through G14 and can take minutes and several GB of memory per harness.

| command | verifier work and expected cost |
|---|---|
| status / status --json | no verifier process; checks recorded source and harness hashes |
| status --revalidate | reruns each recorded Kani harness; minutes and several GB per harness are possible |
| check, gate g14, gate-g14 | G14 reruns Kani evidence for every Kani assurance record in the checked closure; minutes and several GB per harness are possible |
| record-assurance with --kani-crate / --kani-harness | resolves the feature-selected harness and runs one exact Kani harness; minutes and several GB per harness are possible |
| check-bridges | invokes each configured bridge verifier once per generated harness; runtime and memory depend on that verifier |
| configure-crate --profile cargo-verus | invokes Cargo and Verus validation for the selected crate; Verus verify/build each print per-crate progress to stderr |
| configure-crate --profile cargo-creusot | invokes Cargo check/test and the installed `cargo creusot version` probe for the selected crate; it prints the crate before the Creusot query |
| configure-crate --profile cargo-kani | invokes Cargo check/test and the installed `cargo kani --version` probe for the selected crate; it prints the crate before the Kani query |

Every Kani rerun prints the obligation and harness being checked to stderr before invoking the verifier. A recorded status does not assert that Kani was rerun in this invocation; source and harness freshness is shown separately.

## 9. Compatibility alias policy

Every legacy flat command not listed in §7 (internal) becomes a
compatibility alias for its stable nested equivalent (§2 validate, §3
gate, §5 approve, §6 report). An alias:

- Accepts exactly the same arguments and flags as it does today.
- Produces byte-identical stdout/stderr and the same exit code as invoking
  the stable nested form directly (§ exit-code contract,
  `docs/exit-code-contract.md`) — a compatibility alias is a routing
  decision, never a second implementation that can drift from the first.
- Is removed no earlier than product version **2.0.0**. Aliases are not
  planned for removal before then; 2.0.0 is a floor, not a committed
  target date.

`status` is explicitly **not** governed by this section — see §8's own
resolution, which reserves the bare name for project state from the
first release rather than treating it as an alias with a removal floor.

## 10. Legacy command → disposition (complete, 70/70)

Every command `scripts/pipeline.py:build_parser()` registers today,
mapped to exactly one disposition. `tests/test_cli_contract.py` asserts
this table has exactly one row per registered command name and that the
set of names matches `pipeline.registered_commands()` exactly.

| legacy command | disposition |
|---|---|
| `migrate-work-package` | stable (#328); upgrades bare `functions[]` entries in the unique manifest for `--issue N` to the sole crate selected by `write_policy.allowed_write_set` and the descriptor. Requires an active exact-path `write` grant, validates before an atomic write, and appends a hashed `upgraded` audit event. Refuses without changing bytes when the issue has no unique manifest, crate mapping is ambiguous, the candidate is invalid, or the grant is absent/replayed. |
| `write-set-check` | stable; read-only write-set conformance report -- files outside `allowed_roots` (`out-of-set`) and files inside `protected_roots` that no declaration vouches for (`protected-write`), relative to the project descriptor, with the verdict also carried as `status --json`'s `write_set.state` and as high-severity `write-set` findings in `check --json`. The protected surface is reported per declared pattern, including patterns matching no file (#77, #103, §8). `--issue N` scopes the write grants it consumes to one issue; with no `--issue`, no grant is consulted. `authorized_writes[]` reports what a grant covered (including a `--one-shot` grant's `spent` attribution) and `grants[]` carries the whole ledger with each record's status, so the audit is a machine-readable surface rather than a claim (#114, §8) |
| `authorize-write` | stable; records ONE issue-scoped capability authorizing a single sanctioned write into a declared `protected_roots` path, as an append-only entry in `ci/results/protected-writes.jsonl` -- the third route out of the dead end #103's enforcement left (widen `allowed_roots`, hand-edit outside every tool, or record a bound grant; §8, #114). The record binds the exact path or an explicitly bounded pattern, the operation (`write`|`delete`), the issue, `issued_at`/`expires_at`, the one-shot flag, the named issuer, the grant id (a hash of that binding, recomputed on read) and audit metadata. Refused, writing nothing, for a path no `protected_roots` pattern covers, one `allowed_roots` already permits, an absolute/escaping/vacuous/directory path, an undeclared `--issuer-kind supervisor`, a TTL outside `[1, 86400]`, an `--issued-at` in the future, `--one-shot` on a pattern, a replayed grant id, or a ledger that itself sits inside a protected root. A human checkpoint in the `human` lane; the `supervisor` lane needs the identity declared in `write_set.authorized_supervisors`. Exits 0/2 per docs/exit-code-contract.md |
| `scaffold-crate` | stable; writes a MISSING crate's `Cargo.toml` and canonical `src/lib.rs`, deterministically and from the project descriptor alone, in a Mode P (`port`) workspace -- the generator half of `authorize-write`'s capability record (§8, #115). Exactly two files: the manifest, which is a protected-root write and requires an active issue-scoped `write` grant at exactly that path (read through the same `write_authorization` reader `write-set-check` consumes), and the skeleton, which is inside `allowed_roots`, needs no capability record, and is never overwritten once it exists. There is no flag for manifest content and no flag naming a target: both files are pure functions of the descriptor's declared `crate_dir`, and the command accepts only a descriptor-declared crate name. Refused, writing nothing, for a crate no `crates[]` declares (or one two of them declare alike), an absolute/escaping/glob name, a non-`port` mode, a target inside a canonical pipeline artifact location, a declared crate's `specs/` tree or the pinned upstream checkout, a manifest no `protected_roots` pattern covers or `allowed_roots` already permits, no active grant (with the status that stopped each nearby record named), a `--grant-id` mismatch, or an existing manifest whose bytes differ. Idempotent by hash: identical bytes are `unchanged` and nothing is written. Emits a versioned receipt (`docs/scaffold-receipt-schema.json`) recording the issue, the grant consumed, both generated paths with before/after hashes, and the result of every named check -- including offline Cargo workspace membership and `write_set.check_write_set`'s OWN verdict on the write just made. Exits 0/1/2 per docs/exit-code-contract.md |
| `generate-work-package` | stable; reads a JSON/YAML Stage 7 plan and descriptor-backed canonical promotion, boundary, interaction and bridge inputs; closure profile is optional for manifest-first scheduling and constrains package/dependency membership when present. Derives the manifest with scripts/work_package_manifest.py, and writes only `ci/manifest/<work_package>.json` after the derived document passes `validate-work-package` and an active exact-path `write` grant for the same issue/path is verified (#122/#134). The issue must match the plan; toolchain/target/features are explicit and selected interaction configuration is checked. Refused, writing nothing, for an invalid/mismatched plan, invalid authoritative inputs, missing/expired/wrong-issue/wrong-operation/wrong-path/replayed grant, a conflicting target, a symlink/escaping target or invalid audit history. Identical bytes are `unchanged`. `--regenerate` (#164) permits an atomic in-place replacement when the derived candidate differs, but only of this package's own existing generated `work-package-manifest/1.0` whose existing bytes match the latest grant-backed generation event (hand-edited, foreign, rolled-back, orphaned or deleted content is refused, the old bytes are kept on every refusal, and a grant that already authorized a change to the path cannot authorize another). Explicit `--adopt-existing` records provenance for an exact validated legacy candidate under a fresh grant without rewriting it. When `ci/results/scope_reductions.jsonl` holds an active (reduced and not restored) region for this cluster/work package, the generator first verifies the whole hash chain (`docs/scope-reduction-schema.json`), subtracts the named functions from `functions`, the named obligation/bridge ids from the flat `obligations` index, and the named provided obligations from `definition_of_done.provided_guarantees`, then records the reduction id(s) in `provenance.scope_reductions`. A missing ledger or a set with no active reduction for this package changes nothing, so existing workspaces generate byte-identically; a malformed, edited or broken-chain ledger refuses with `scope-reduction-ledger-invalid` before any write. Restoring a reduction removes it from the active set, so the next regeneration re-adds the region. Each successful run appends a strict event with issue, grant id, path, before/after hashes, `result` (`created`/`unchanged`/`regenerated`/`adopted`) and command result to `ci/results/protected-writes.jsonl`, plus the same `scope_reductions` ids when an active reduction narrowed the manifest; this event is ignored by the grant reader and binds existing bytes to the latest grant-backed write, preventing replay, hand edits and rollback. After profile approval, G14 checks exact membership against manifests tied to the accepted cluster promotion receipt. `--json` emits that event or a structured error with stable code, message and required inputs; exits 0/2 per docs/exit-code-contract.md |
| `configure-cargo-profile` | stable; merges only typed profile keys named by the caller into the workspace-root `[profile.<name>]` table in `Cargo.toml`. Requires an active exact-path `write` grant for issue N and `Cargo.toml`; invalid fields, wrong-issue or pattern grants, invalid TOML, and Cargo metadata failures are refused. Failed Cargo validation restores the original file. Unrelated TOML text and values are preserved. Successful and unchanged runs append a strict event (`docs/cargo-profile-audit-schema.json`) recording issuer, issue, profile, typed values, result, and validator status. The event contains no Git diff, commit history, or rollback copy; those remain Git's job. A one-shot grant authorizes at most one changed profile operation. Exits 0/2 per docs/exit-code-contract.md |
| `configure-crate` | stable; `--crate` selects one existing descriptor-declared crate and `--profile` applies one typed `cargo-verus`, `cargo-creusot` or `cargo-kani` configuration in a port workspace. Requires an active exact-path grant for the same issue and manifest, plus one for each changed non-manifest build file unless `allowed_roots` already permits it. `cargo-verus` derives an exact `vstd` pin from the installed Verus distribution, migrates a pre-profile exact `vstd` pin on the initial event under the manifest grant, and refuses a Rust toolchain mismatch, foreign dependency source, or conflicting post-profile pin. All profiles participate in grant-authorized or allowed-roots `Cargo.lock` updates; an unauthorized stale or missing lock refuses. `cargo-creusot`/`cargo-kani` derive the Rust channel, exact `creusot-std` pair member and wrapper patch from the descriptor's tested `toolchains[]` selection; they refuse a missing selection, an unapproved channel/repo repin, a conflicting patch, or an installed verifier identity/version that does not match the selected entry. Creusot identity comes from the plugin's supported `cargo creusot version` subcommand (cargo-creusot rejects `--version`); Kani from `cargo kani --version`. Each event records the executable, probe command and observed version under `validation.verifier_identity` only after the probe matches. Preserves unrelated manifest values and sibling crate manifests, and never writes an unauthorized protected `Cargo.lock` (resolving Cargo commands run with `--locked`; a grant-authorized update is kept and recorded), validating with Cargo metadata/check/test plus the profile's verifier query or Verus verify/build. The retained lockfile is proved with `cargo check --locked --offline` before success is reported; an absent or stale lock that cannot satisfy the locked query is refused (`cargo-lock-unvalidated` for Verus, `cargo-lock-unauthorized-change` for the other profiles, or `cargo-lock-not-in-write-set` when no root covers it) with the exact `authorize-write --path .../Cargo.lock` input or descriptor declaration. Successful and unchanged events validate against `docs/cargo-verus-profile-audit-schema.json` or `docs/crate-profile-audit-schema.json`, recording authorization, profile transition, before/after hashes and validator status; Git retains the printed diff, history and rollback. Exits 0/2 per docs/exit-code-contract.md (#125, #212, #322) |
| `validate` | alias → `validate boundary` |
| `validate-interaction` | alias → `validate interaction` |
| `validate-exemption` | alias → `validate exemption` |
| `validate-protocol-debt` | alias → `validate protocol-debt` |
| `validate-bridge` | alias → `validate bridge` |
| `validate-evidence` | alias → `validate evidence` |
| `validate-conflict-resolution` | alias → `validate conflict-resolution` |
| `validate-work-package` | alias → `validate work-package` |
| `validate-promotion` | alias → `validate promotion` |
| `validate-callsites` | alias → `validate callsites` |
| `validate-witness` | alias → `validate witness` |
| `validate-gold-set` | alias → `validate gold-set` |
| `validate-closure` | alias → `validate closure` |
| `gate-r1-g16` | alias → `gate r1-g16`; `--json` emits `ligature.r1-g16-report.v1` (§3) |
| `gate-g9` | alias → `gate g9` |
| `gate-g14` | alias → `gate g14`; `--json` emits `ligature.g14-report.v1` (§3); reruns Kani evidence and can take minutes and several GB per harness (#166); active unverifiable regions are named and never counted as covered, a cluster carrying one is never `closes` (#240) |
| `gate-g18` | alias → `gate g18` |
| `gate-g19` | alias → `gate g19` |
| `gate-g20` | alias → `gate g20` |
| `draft` | stable (already nested; no flat legacy form) |
| `approve` | alias → `approve draft` |
| `approve-pair` | alias → `approve pair` |
| `approve-exemption-pair` | alias → `approve exemption-pair` |
| `accept-promotion` | alias → `approve promotion` |
| `accept-policy` | stable; records a reviewed change to the normative reliance-policy document as the manifest's reviewed `base_hash` (the explicit accept path for governance drift; `--policy-path` defaults to the descriptor's `compatibility_policy.reliance_policy_path`, and a disagreeing explicit path is refused) (#78, §8). `--version <name>@<major>.<minor>` stamps the document's single `Policy version:` marker line first — that line and nothing else — so the template `init` installs can reach an accepted state, and be re-versioned, without a hand-edit of a `protected_root`; a human checkpoint like `approve` and `accept-promotion` (#113, §8) |
| `sign-acceptance-policy` | stable human checkpoint (#283/#285/#287/#288); stamps one protected acceptance policy's `review` block, signs the canonical policy row with `ssh-keygen -Y sign -n ligature-policy`, pins the `allowed_signers` bytes and appends the signed `1.1` row to `ci/results/acceptance_policy.jsonl` binding the exact policy bytes, id, version, reviewer, date and signer. The pinned signer-list hash must equal `write_set.acceptance_allowed_signers_sha256` in the descriptor, so a row cannot anchor its own signer list. `--print-signing-payload` prints the exact bytes to sign and writes nothing, names the pinned `--reviewed-at` on stderr, and refuses `--signing-key`/`--signature`; `--signing-key`/`--signature`/`--allowed-signers` resolve against the invoking directory. Refuses a policy path not covered by `protected_roots` (or one under `allowed_roots`), a reviewer or signer that is a declared verifier-agent/supervisor, a signer list that is not the descriptor's anchor, a duplicate rule pair, a rule that makes a reserved kind or high/critical tier agent-approvable, an unverifiable/wrong-namespace/unknown-signer signature, a missing ssh-keygen, and a legacy hash-only row as authority. Exit 0 signed / 2 refused |
| `revoke-acceptance-policy` | stable human checkpoint (#291); signs one revocation row in the fixed `ligature-policy` namespace over the policy path, exact policy bytes hash, id, version, reviewer, date, reason and signer, appends it to `ci/results/acceptance_policy.jsonl`, and makes that path the latest event. `load_policy` then returns a policy with no rules, so everything is human-required and no verifier-agent grant is backed until a fresh `sign-acceptance-policy` re-activates it. Uses the same `allowed_signers`-anchor and `ssh-keygen -Y` rules as signing; a declared verifier-agent/supervisor reviewer or signer is refused. `--print-signing-payload`/`--signature` round-trip like signing. Exit 0 revoked / 2 refused |
| `spot-check-approval` | stable human checkpoint (#291, signed by #293); records one `ligature.acceptance-spot-check` audit row (`confirm` or `reject`) for a verification id selected by a closed commit-reveal sampling batch. The row is signed with `ssh-keygen -Y` in the `ligature-spot-check` namespace against the descriptor-anchored `allowed_signers` list and binds the decision, reviewer/date, policy acceptance event hash, verification id and complete record digest, artifact path/hash and sampling batch commitment. A declared automation identity is refused. `confirm` lets a re-run of `approve-stage` proceed; `reject` is terminal for that exact binding and puts every approval/grant under the policy hash on the `acceptance-audit` re-review list. Legacy #291 self-hashed rows are display-only and never authority. Exit 0 recorded / 2 refused |
| `spot-check-batch` | stable human checkpoint (#293); the commit-reveal sampling lifecycle shared by `approve-stage` and `decide-callsites`. `--stage open --secret-file F` publishes a signed commitment `SHA256(secret)` for a fresh 256-bit batch secret; `--stage seal --candidates F` signs the frozen, ordered manifest of passing verification ids (each bound to its verification digest and a unique artifact slot); `--stage close --secret-file F` reveals the secret and selects candidates when `HMAC-SHA256(secret, canonical_candidate) < rate·2²⁵⁶`. Every event is signed in `ligature-sampling` and chained per batch; no candidate has authority before closure, and duplicate slots, late insertion, an incorrect reveal or a second closed batch covering one candidate are refused. Exit 0 recorded / 2 refused |
| `acceptance-audit` | stable read-only report (#291/#306); lists every verifier-agent approval with artifact hash, verifier identity, verification record id, policy hash, grant id, `spot-check`/`revoked`/`re-review-required` status and the author/verifier registration ids when the approval ran under registered-agent separation, plus verifier-agent grants and the re-review list. It writes nothing and approves nothing. `--policy` lets it report whether a current approval falls in that signed policy's sample. Exit 0 clean report / 1 unreadable or tampered ledger/policy |
| `register-agent` | stable agent role declaration (#306/#309); appends one self-hashed `ligature.agent-registration` row to `ci/results/agent_registrations.jsonl` recording role (`author` or `verifier`), identity, run id, optional model, registered_at, effective uid/username, pid, ppid and process start time. Refuses the descriptor/policy human reviewer identity resolved through the same `--descriptor` and `--policy` paths as the acceptance commands (including a default `docs/acceptance-policy.json`), and warns when the descriptor or policy could not be loaded so the check could not run. Used by the signed policy's registered-agent separation mode; self-declared evidence, not tamper-resistant. Exit 0 recorded / 2 refused |
| `verify-stage` | stable (#283, hardened #284, attested #285, anchored #287, batch-bound #296, registered-agent #306); runs deterministic acceptance checks over one stage's staged artifacts and writes one replayable verification record per artifact under `ci/results/verifications/`. Reuses the `approve` validator dispatcher, the read-only write-set check, the Stage 3/4 G18/G20 gates and the Stage 8 G9/R1-G16 gates (each gate runs once per invocation, findings scoped to the target); the deterministic body contains no wall-clock or absolute path and binds artifact/body/source/report/policy hashes plus the author and verifier identity/run and OS uid/username (the author's draft owner uid via `lstat`, the verifying process's effective uid), while `logged_at` (outside the hash and id) records the write instant. The id uses a derived separated/same-user OS marker rather than the raw uids, so a separated record reproduces the same id on another machine; the raw uid evidence still changes the record's self-hash. A symlinked draft is refused. The risk tier is derived from the signed policy's `artifact_risk_tiers`/`default_risk_tier`; `--risk-tier` may only restate or raise it. Chainlink #296: `stage-8a --decisions <file> [--artifact <c_static-report>]` verifies one proposed Stage 8A decision batch instead of a stage draft — it validates the decisions against currently valid reports and the signed `callsite-risk-decision/low` policy lane, and records `inputs.callsite_decisions` (version 1: the resolved, sorted decision tuples plus each affected C_static report's workspace-relative path and pre-write SHA-256) inside the verification id/hash. Deferred checks are named (`record-signing` for the row itself), never silently passed. Exit 0 all pass / 1 any check or record failure |
| `approve-stage` | stable policy engine (#283, hardened #284/#286/#287, attested #285, extended #292, registered-agent #306); derives each artifact's risk tier from the signed policy and approves `verifier-agent-allowed` artifacts only with a passing verification record from a different identity and run **and OS user** (author uid ≠ verifier uid; the approving process is the verifying user, not the author), the current draft hash, the current policy hash, and a one-shot `verifier-agent` grant for the exact path. Chainlink #292: `auto-on-mechanical-pass` uses the same two-key path but additionally requires every implemented check to be `pass` (not `not-applicable`) and no deferred check recorded as passed; the grant reader recomputes the same rule. OS-separation is filtered before the newest record is chosen, so a newer same-user record cannot shadow an older separated one; when no candidate survives, the pending reason names that specific condition (legacy record, same OS user, or wrong approving user). It validates the draft and both hashes before minting the grant, builds/validates the audit row before promotion (including the author/approver uid), appends it last, and revokes the grant if the promotion still fails. A failure after `approve()` wrote the target is reported as a promoted-but-unaudited partial state, not a refusal; a target changed by a concurrent draft edit is restored to its pre-promotion bytes, and a failed revocation reports the still-active grant id; `--risk-tier` may only equal or raise the derived tier. `human-required`, same-user verification, missing/stale/tampered verification and failed checks become pending-human records with a `DRY=1` script (shell-quoted, so `$REVIEWER` is literal until `DRY=0`); the batch continues. Under a signed `separation: registered-agent` policy the OS-uid split is replaced by author/verifier role registrations predating the record (`registered-agent-*` codes with a `register-agent` remedy), only low-tier approval is allowed, the loader requires `spot_check_rate > 0`, and approval rows carry the author/verifier registration ids. Exit 0 all approved / 3 at least one pending human / 1 unexpected failure |
| `check-stage` | stable read-only stage orchestration view (#294); replays the signed policy-pinned `specs/stage-manifest.json`, verification records, review log and acceptance approval ledger through the same validation logic as `verify-stage`/`approve-stage`, and reports per artifact `ready`/`blocked`/`pending-human`/`complete` with machine-readable reason codes and next actions (schema: `docs/stage-check-schema.json`). An undeclared artifact is human-required; a manifest can only narrow policy authority, never widen it, and cannot delegate reserved human decisions. Writes nothing. Exit 0 all complete/ready, 3 pending-human, 1 blocked/corrupt/invalid manifest |
| `accept-fixture-value` | stable human checkpoint; accepts only a supported unchanged shipped descriptor value, records reviewer/date and a SHA-256 of its exact JSON value under `review.accepted_fixture_values`, and lets P0 distinguish an explicit decision from initialization. Sentinel identity/repository values cannot be accepted; a later value change invalidates the record (#145, §8) |
| `promote-evidence` | stable; mechanically promotes a staged evidence draft (`evidence/<id>.json.draft`) to its target and records the move in `ci/results/evidence_promotions.jsonl` -- the Stage 0 promotion path `approve` cannot provide (evidence carries no `review` block, so `review_checkpoint.approve()` cannot promote it). No `--reviewer`: evidence is non-normative, so promotion is mechanical, not a human checkpoint (#79, §1). The `compile-time` evidence kind is descriptive only and is not verifier assurance (#156) |
| `record-ruling` | stable human checkpoint (#82); records an explicit human verdict (`ratified`\|`rejected`) over an exact artifact set in `ci/results/human_rulings.jsonl` -- the human-ruling gate `accept-promotion` enforces: no receipt is minted until every artifact in the accepted set carries a `ratified` ruling over its current content (#82, §5). Chainlink #292: `--issuer-kind` accepts `human` only; promotion accept and closure remain human-required regardless of policy, and low-tier call-site decisions use `decide-callsites` instead |
| `decide-callsites` | stable checkpoint for Stage 8A; records bulk risk-tier decisions for C_static call sites. `--decisions <file>` is workspace-relative (resolved against `--workspace`, not the invoking directory, with containment enforced) and is a JSON document with a non-empty `decisions` array of `{callsite_id, risk_tier, rationale, report_id?}`; every id is resolved against a **currently valid** report before anything is written, so an unknown, ambiguous (same id in two reports without `report_id`) or stale id refuses the whole set. Writes `risk_tier`, `risk_tier_source: human`, and a `risk_review` carrying the reviewer, date and rationale, then appends one entry to `ci/results/callsite_decisions.jsonl` whose SHA-256 binds the exact reviewed set. `--issuer-kind human` is the default. Chainlink #292: `--issuer-kind verifier-agent --verification-id VR-… --policy PATH` is permitted only for low-tier decisions under a signed `callsite-risk-decision/low → verifier-agent-allowed` rule with a passing, OS-separated low-tier verification under that same policy; the review block and ledger entry then carry the verification id and policy hash, the report row's `risk_tier_source` is `verifier-agent`, and a signed `spot_check_rate` requires a closed commit-reveal sampling batch plus a signed human confirm. Chainlink #296: that verification must be `verify-stage stage-8a --decisions <file>` output with `artifact.kind == callsite-risk-decision`, `artifact.risk_tier == low`, stage `stage-8a` and an `inputs.callsite_decisions` batch manifest; the writer recomputes the resolved decision set and report hashes (also from fresh reports under the lock), refuses an unrelated kind, a missing manifest, a changed rationale, an added/removed target or changed report bytes/path, and treats a `verification_id` already in the ledger as a replay. The replay check, revalidation, writes and ledger append are serialized under one workspace lock, and a corrupt ledger fails closed. Chainlink #297/#293: the lane, the one-shot consumption check and target resolution all run before the commit-reveal sample, so an ineligible record never leaves a confirm remedy; a missing or unclosed batch leaves a pending-human remedy, a signed `reject` is terminal for its exact binding (a later confirm cannot override it and no remedy is emitted), and a malformed sampling/spot-check ledger fails closed. The human lane refuses `--verification-id`/`--policy`; `--decisions` is workspace-relative (resolved against `--workspace`, not the invoking directory, and required to stay inside the workspace) in both `decide-callsites` and `verify-stage`. Under `separation: registered-agent` the lane requires matching author/verifier registrations predating the record instead of OS-uid separation. Medium/high/critical decisions stay human. `--decided-at` defaults to today. `validate-callsites` G1b rejects a `human` tier with no rationale or no matching latest ledger entry, so a hand-edited tier is not a decision (#211, §9.1; #292; #296; #297) |
| `reduce-scope` | stable human checkpoint (#232/#238); records one unverifiable region — functions and/or obligation ids a pinned Creusot/Kani/Verus cannot handle — as a `reduce` entry in `ci/results/scope_reductions.jsonl`, validated against `docs/scope-reduction-schema.json` and hash-chained to the prior entry. The canonical `ci/manifest/<work_package>.json` must declare every named member, the evidence path must be workspace-relative/existing and is pinned by SHA-256, and a region already active in another reduction is refused. Writes only the ledger — never a manifest; `generate-work-package --regenerate` subtracts the region and records the reduction id (#239), and `check`/`status`/`gate g14` report it as scope-reduced, never as covered (#240). `--reviewer` is required and has no default; never run it on a human's behalf. Exit 0 recorded / 2 refused |
| `restore-scope` | stable human checkpoint (#232/#238); records a `restore` entry that widens the region named by `--reduction-id` back. Refuses an unknown id, an id naming a restore entry, an already-restored reduction, a reduction whose recorded evidence no longer hashes to its pinned value, and any `--tool-version` that is not **strictly newer** than the reduction's — Ligature is upgrade-only, so there is no downgrade path. The region, cluster, work package, verifier and capability gap are copied from the reduction; the new evidence is hashed and pinned. Writes only the ledger. Exit 0 recorded / 2 refused |
| `record-assurance` | stable; Kani evidence invokes an exact harness rerun with per-harness progress; this can take minutes and several GB per harness (#166). It assembles a work package's assurance report at its manifest's own `report.emit` path from verifier evidence and writes it atomically -- the achieved side `gate g14` reads (#87, §1). It stamps the evidence's exact supported verifier version as optional `evidence.scope.verifier_version` and refuses evidence whose version is unsupported or contradicts a descriptor pin (#245). Creusot uses `--proof <obligation>=<path>` (legacy `proof.json` or Creusot 0.16 native `why3find.proofs/*.json`) and records a complete certificate's verifier-derived universal input domain, which `satisfies()` treats as strictly stronger than a narrower `minimum_scope.input_domain` (#163) -- never as a copy of the requirement; Verus uses official `--output-json` with `--verus-json <path>` and repeatable `--verus-function` mappings (#129), plus an optional repeatable `--verus-input-domain <obligation>=<domain>` declaration recorded verbatim as `evidence.scope.input_domain` because that JSON exposes no `requires` clause; a missing or mismatching declaration is refused with a structured human `next_action` rather than guessed or copied from the requirement, while the Kani path is unchanged (#246; #250 confirmed no generated coverage lemma can replace that declaration in the pinned Verus); Kani uses `--kani-crate`/`--kani-harness`, resolves the manifest's bare function through feature-selected Kani 0.68 compile metadata, and reruns one exact qualified identity (#132/#133). Successful harness assertions are required; ancillary unreachable safety checks are retained in the report summary, and G14 compares that summary against its fresh rerun (#140). Kani scope names the bounded model and never copies a broader `minimum_scope`; G14 consumes the record but leaves that guarantee unmet. A package with no provided guarantees and required bridges uses `--bridges-only`, which requires a clean G9 validation and copies only the package's passing bridge records (#141). Verus requires whole-crate success and the exact proof note in its `ensures` clause; because the pinned Verus does not assume a proof_note-bearing item at call sites, the supported shape keeps the original unannotated postcondition and an annotated duplicate, and the command warns if the two expressions are not textually identical (chainlink #242). The Verus scope also records an optional `verus_binary_sha256` when the selected executable resolves; G14 compares it when present, so same-version/different-hash builds are reported rather than conflated. `--external-result <obligation>=<path>` (#171) ingests a project-declared `external-<name>` observation described by `docs/external-evidence-result-schema.json`: the result must match the descriptor's pinned tool version/hash, the manifest's external kind, a non-functional claim the declaration permits, its closure ceiling, and the current Rust source snapshot; G14 re-reads the same binding. External evidence can never satisfy a deductive claim, and a closure containing it must declare `closure_kind: partial` rather than deductive/bounded. A verifier-free partial/tested profile (`owning_verifier: none`) uses the observational `behavioural-parity` replay claim and requires an accepted degradation record naming `owning_verifier`; it is reported as degraded, never closed, and deductive/bounded claims remain refused. Every record is derived from verifier evidence and manifest provenance. Feature-ledger collision warns; unknown content is refused. Exits 0/1/2 per docs/exit-code-contract.md |
| `select-pilot-cluster` | alias → `report pilot-cluster` |
| `measure-gold-set` | alias → `report gold-set-measurement` |
| `generate-feature-ledger` | alias → `report feature-ledger` |
| `generate-contact-sheet` | alias → `report contact-sheet` |
| `extract-c-static` | internal operation `check` may recommend, never runs (§7) |
| `extract-scope` | generator; computes one cluster's reviewed scope/reachability result from the closure profile's `scope` declaration only after its `review` block matches the sanctioned approval audit log and a `ratified` human ruling covers the profile's exact current bytes (plan.md §8.6, #218), writing `ci/results/scope/<cluster>.json`. Resolves Cargo package/target and qualified Rust item identities, walks declared roots through reachable helper bodies, and emits `reachable`/`outside`/`indeterminate` with a reason and evidence identity per site. Exclusion is accepted only from a reviewed `scope.compiler_analysis` declaration whose hash-pinned producer is executed this run and reproduces the exact semantic evidence (sound supported-form completeness, zero unresolved sites), or from a reviewed boundary whose hash-pinned check runner is executed against this source and emits a receipt bound to the current boundary, source digest and build AND whose `callee_guarantees` intersect the caller work package's actual manifest requirement with current provider-assurance or sanctioned bridge-check evidence satisfying that requirement's `required_assurance`. The result records only the matched guarantees as discharged; the contract's unrelated claims stay diagnostic, and a wrong/missing/unmet guarantee, a bare passing receipt or changed provider/bridge evidence cannot seal the body. A bare JSON file with a self-declared tool/coverage, a matching file hash with no execution, a command that bypasses the pinned runner, a sibling package, unmatched caller, indirect target, macro expansion or cfg gap stays indeterminate. An unapproved or later-edited declaration fails closed before any producer or boundary check runs. The result is bound to the declaration, scanned source bytes, `Cargo.toml`, `Cargo.lock`, toolchain file, Cargo configuration and build script, the Cargo-selected target list and effective feature closure (not just the literal manifest feature list), target/cfg/toolchain and evidence identities. Target source paths come from `cargo metadata`, so an explicit `[lib]`/`[[bin]]`/`[[test]]`/`[[example]]`/`[[bench]]` path is the crate/target root rather than a module named after the file; the same metadata resolves a manifest/selector crate identifier (for example an explicit `[lib] name` or `[[bin]] name`) that differs from the crate directory. A compiler-reached body is attributed to the compiler-analysis evidence, not the syntactic walk. A bridge-backed discharge pins the reviewed bridge declaration by path and hash, recompiles its harness from the current declaration, requires the recorded dispatch to have exited 0, and requires the achieved record's harness name and `harness_hash` to match, so a re-approved but changed bridge, a check for another harness or a failed dispatch cannot establish exclusion. `--check` re-opens the existing result, recomputes the walk from the same inputs, and fails closed on a stale binding or any altered classification, site, count or binding without writing. Never routed through draft/approve: the declaration is the promoted profile, the result is an observation |
| `run-verifier` | stable; resolves one verifier run from a work-package manifest and an explicitly selected `creusot`, `verus` or `kani` verifier (inferred only when the manifest's provided harnesses name exactly one supported verifier; an unrecognized harness refuses), using `cargo metadata --locked --no-deps` for the Cargo package/target and the manifest `provenance` for the toolchain, target triple and feature set. Every run gets its own `target/`, `proof/`, `tmp/`, verifier `config/` and `cargo-home/` roots under `ci/results/verifier-runs/<WP>/<verifier>/<run-id>/`; shared Cargo files are never written. Every verifier starts in the crate directory, so a crate-local `.cargo/config.toml` is applied by Cargo and pinned alongside the workspace/ancestor layers; the pinned cargo-kani 0.68.0 has no `--target` and ignores `CARGO_BUILD_TARGET` (verified experimentally), so a run whose manifest provenance target is not the Cargo host triple refuses with `target-unsupported` instead of recording a pin that does nothing. A Creusot run requires both the stable `verif/why3find.json` source (pinned by SHA-256) and the crate-root `why3find.json` copy cargo-creusot reads; execution refuses with `why3find-config-missing` when either is absent and `why3find-config-mismatch` when they differ, while `--dry-run`/`--fetch-cache` report the pending requirement instead of refusing. cargo-creusot compiles into the crate-local `verif/<target>/` tree that its own why3find step reads, so run-verifier lets it write there and then moves this run's generated target directory and `why3find.proofs/` into the per-run `proof/` root; pointing Creusot's `OUTPUT_DIR` at `proof/` instead made why3find find no `.coma` files and was removed. The staged copy may be removed after the proof without invalidating `--check`; run-verifier never writes the staged `why3find.json` into the shared crate directory. For Creusot and Verus, manifest feature `default` names Cargo's default feature set and is never passed literally: while `default` is declared, `--no-default-features` is omitted and `--features` lists only the remaining declared features (the flag is omitted when none remain); when `default` is absent, `--no-default-features` is passed and `--features` lists the declared features. run-verifier passes no Kani feature flags and refuses a manifest with a non-default feature. The command passes the toolchain, package, target, lockfile (`--locked`), explicit `--config` file, resolved feature flags and verifier-specific output arguments; Verus remains a supported verifier (not experimental), and its command forwards `-- --output-json` after the `--lib`/`--bin` selector (the position cargo-verus accepts), captures stdout's JSON document stream, keeps the last document that carries both `verification-results` and `func-details` (the crate result; the first is the toolchain/vstd pass, #252) as `proof/verus.json`, and lists it in `outputs` with its SHA-256 so `record-assurance --verus-json` can consume a result bound to `run.json` and `--check` re-hashes it. A completed Verus run with no JSON document on stdout is published `failed` with a reason naming `--output-json` and `proof/verus.json`. `validate-work-package` and `doctor` report a manifest `functions[]` entry whose first path segment names no `crates[].crate_dir` basename (normalizing `-` to `_`) with the exact fix (prefix the crate identifier, or declare the crate and regenerate), instead of leaving `run-verifier` to refuse it. The child environment is built from an explicit allowlist, so ambient `CARGO_*`, `RUSTFLAGS`, `RUSTC_WRAPPER`, `RUSTDOCFLAGS`, `CARGO_ENCODED_RUSTFLAGS` and `CARGO_BUILD_*` are not inherited. `HOME`/`RUSTUP_HOME` are passed deliberately for rustup, and `CARGO_HOME` is per-run, seeded by copying the pinned lockfile cache, so `~/.cargo/config.toml` cannot change the build. The record pins the lockfile, runner, manifests, Cargo configuration, build script, descriptor, source files and resulting environment by SHA-256, and the pins are rechecked immediately before execution (a lockfile changed between resolve and execute is refused without creating a run root). A Verus run additionally records the selected `verus` executable's SHA-256 as optional top-level `verus_binary_sha256` when it resolves; the field is additive (absent records stay valid) and `--check` compares it when present, so two builds with the same version string but different binary hashes are distinguishable and reported rather than silently accepted as one build (chainlink #242). The installed verifier's exact reported version is resolved before execution and must equal a tested, selectable matrix entry; an absent/unsupported pin refuses with `verifier-version-unsupported` (`verifier-binary-unsupported` for a declared-hash mismatch) before a run root is created, while `--dry-run` reports it as a pending warning (chainlink #245). A successful run stamps the optional top-level `verifier_version`, and `--check` rejects a recorded version that is no longer supported or contradicts a descriptor pin; records without the field stay valid. A Verus run is verification evidence only when cargo verus actually verified something: if the full captured stdout or stderr contains cargo-verus's warning that it `did not find any crates that opted into verification`, the run is published with `status: failed` and a reason naming the `[package.metadata.verus] verify = true` Cargo.toml opt-in (or `verus!` blocks), and `process.verification_evidence.no_crates_opted_in` records the finding. `--check` rejects such a record, including a legacy 1.6.3 `completed` record whose recorded `stdout_tail`/`stderr_tail` contains the warning, so it is never a valid basis for `record-assurance`; the run record itself is still published as evidence of what happened. `--dry-run` reports a package whose `cargo metadata` shows no Verus opt-in as a pending `no-verification-opt-in` requirement without refusing the run. Kani and Creusot have no equivalent check yet: the captured pilot evidence contains no stable zero-harness/zero-goal output signature (Creusot's `No files to prove` already exits nonzero), so that remains unverified (chainlink #243). The record is published atomically only after the command completes; a shared input that changes during the run fails the run, and the run root is never reused. `--dry-run` prints the resolved command and hashes without creating anything; `--check <run.json|dir>` alone does not require `--work-package`, recomputes the configuration digest, rebuilds the per-verifier command from the same builder and compares exact flag values (including recorded `--extra-arg` values) while deriving the build directory, `--config` file and crate manifest from the run root and recorded crate directory, and verifies every input/output hash. A Verus record must list the captured `proof/verus.json` and it must be a readable JSON object; its command is also compared flag-for-flag, so a dropped `--offline`, `--locked`, selector or resolved feature flag fails. A record published under an older command shape (including 1.6.1 records that forwarded `default` literally, and shape-2 Verus records with no machine-readable result) fails with an explicit "predates the current verifier command shape; re-run" message. Default runs use the shared pinned Cargo cache at `ci/cache/cargo-home/<lockfile-sha256>/` and run offline. The cache is populated only by the explicit `--fetch-cache` step, which runs `cargo fetch --locked` with the pinned toolchain and no `--target` filter so the whole locked graph is present, including crates reachable only for non-host targets (cargo-verus's offline `cargo metadata` resolves all target dependencies, e.g. `bumpalo` through wasm-bindgen). The cache records its fetch shape in `ci/cache/cargo-home/<lockfile-sha256>/.ligature-cache.json`; a cache or run record from the older `--target` fetch shape is reported stale by `--check` and refused with `cache-stale` at execution, and re-running `--fetch-cache` refreshes it in place. `--dry-run` reports that same stale cache as a pending `cache-stale` warning naming the exact `ligature run-verifier --fetch-cache --work-package <WP> --verifier <verifier>` refresh command, without refusing or creating anything; a current-shape cache produces no warning. A missing cache refuses with `cache-missing` at execution instead of falling back to the network, and `--dry-run` likewise reports it as a pending `cache-missing` warning (the same shared check, so the two cannot drift). Runs copy the cache into their per-run `CARGO_HOME` and never write the shared cache. `run.json` records the cache key, path, file count, fetch shape and a names-and-sizes listing digest, so `--check` detects a changed cache. Source pinning follows every reachable workspace/path-dependency package (including `[patch]` path entries): each target's Rust module tree is walked through `mod`/`#[path]`/statically resolvable `include!` targets, with `build.rs` included; that includes `mod` declarations inside `verus! { }` blocks, and a literal `#[path = "..."]` is followed rather than mistaken for a non-literal one. An inline `mod name { ... }` (including inside a `verus!` block) is not statically unwrapped, so the package falls back to whole-directory hashing and `run.json` records the reason; the fallback is conservative (it hashes more, never less). Registry dependencies are not hashed from source; they are covered by the lockfile checksum and cache digest. Ancestor `.cargo/config.toml`/`config` files that Cargo would read are hashed as inputs (chosen over a note-only record), so ancestor configuration changes fail the pinned-input check. An interrupted run (for example KeyboardInterrupt) deliberately leaves `.incomplete` and no `run.json`: the run never completed and must be retried with a fresh run id. Verifier-tool passthrough is explicit: Creusot gets `WHY3CONFIG`, `Z3_EXE` and `LD_LIBRARY_PATH`; Verus gets `VERUS_Z3_PATH`, `Z3_EXE` and `LD_LIBRARY_PATH`; Kani gets `KANI_HOME` and `LD_LIBRARY_PATH`. `run.json` records those names only, never their values. For `Z3_EXE` and `VERUS_Z3_PATH`, the resolved executable must exist and be executable, and its SHA-256 is recorded; `--check` fails if the binary changes or disappears (the variable must still be set for that check). `XDG_CONFIG_HOME`/`XDG_CACHE_HOME`/`XDG_DATA_HOME` are per-run directories, while `RUSTUP_TOOLCHAIN` is deliberately dropped so the explicit `+toolchain` controls the build. If the user's `~/.cargo/config.toml` exists, the run records that it was dropped rather than copying its contents. Configure-crate remains the sanctioned writer for shared build files; a corrupt audit ledger is a refusal, and a relevant audited build-file drift refuses the run before Cargo is invoked (#219, plan.md §8.6 step 3) |
| `export-verifier-run` | stable pilot (#256); read-only export of one schema-valid native verifier-run record as a workspace-scoped version record, written to stdout only. It preserves the native `schema_version`/`revision` (v1.0 has no revision), recorded `run_root`, exact `run.json` byte digest, native configuration digest, recorded input references with their resolution base, lockfile and cache listing digest. `producer_version` comes only from that run's own digest-matching `producer-provenance.json` output. A historical record that fails today's `run-verifier --check` still exports; invalid records exit 2. `--out` is refused (#258); callers may redirect stdout, and destination safety is their responsibility |
| `check-verifier-run` | stable pilot (#256); read-only evidence check of one native record against a retained export. It recomputes the raw `run.json` digest, the native configuration digest (compact sorted UTF-8 JSON, same optional-field rules as the writer), raw-byte input/lockfile/output/producer-provenance hashes, and the cache listing over sorted relative names and sizes. Workspace-relative references resolve under the selected workspace, generated inputs may also resolve under the selected run directory, exact recorded absolute inputs are used as recorded, and escaping/symlinked/unreadable evidence is `unavailable` -- never `match`. Mismatch fails; unavailable or a baseline-only digest is incomplete. Exit 0 complete match, 1 mismatch/incomplete, 2 usage or invalid record/export |
| `check-bridges` | internal operation `check` may recommend, never runs (§7); the command itself dispatches each generated harness to its configured verifier and prints per-harness progress |
| `render-witness` | internal operation `check` may recommend, never runs (§7) |
| `status` | stable project-state query (#56, §8); does not rerun Kani by default, while `--revalidate` opts into G14 Kani reruns (#166); active unverifiable regions appear on `clusters[].scope_reductions`, top-level `scope_reductions` and as `scope_reduced` obligations, never as achieved (#240) |
| `check` | stable read-only consolidated gate run + one recommended next action (#56, §7); G14 reruns Kani evidence and can take minutes and several GB per harness (#166); active unverifiable regions appear as G14 findings and structured `scope_reductions` (#240) |
| `doctor` | stable capability/install-diagnostics report; owns the capability text `status` used to print, verifies the skill authority hash (§8, #58), reports the used verifiers' exact supported versions and exits 1 for an absent/unsupported/mismatched pin (#245), reports/verifies the executable's own build attestation (#57), and fails closed on the descriptor `--descriptor` names (§8, #74/#109). `doctor acceptance [--strict] [--json]` (#285/#306) reports separation-mode (`os-user` or `registered-agent`), writable policy/descriptor/ledger files, same-user verification runs or unregistered/role-mismatched/identity-conflicted registrations, registrations without activity, `SSH_AUTH_SOCK` signing-key exposure, ssh-keygen availability and the missing/malformed/mismatched allowed-signers anchor (#288); `--strict` exits 1 on any finding |
| `version` | stable; reports product version and the executable's build identity, `--verify` recomputes and checks the embedded attestation, and both report the build's source provenance (`source_commit`, and `source_dirty`/`working_tree_diff_hash` for a dirty tree) (§1, §8, #57, #64) |
| `toolchain` | stable; read-only tested verifier/toolchain matrix (`list`, `show`) and per-project-root selection (`plan`, `lock`, `check`). `list`/`show`/`check`/`plan` accept `--json`; `plan` resolves to exact pins and source identity, `lock` prints the lockable Nix document, and `check` rechecks Creusot/creusot-std compatibility, matrix evidence hashes and any declared `flake.lock` (#174) |
| `gate` | stable; nested cross-artifact gate runner, `gate <gate-id>` dispatches the six standalone gates in §3; `gate g14 --json` emits `ligature.g14-report.v1` (#57 grammar v1.0, #159) |
| `report` | stable; nested reporting verb, `report <report-id>` dispatches the four report generators in §6 (#57 grammar v1.0) |
| `init` | stable; installs mode-correct managed files + versioned skill into a target repo, plus the two witness-renderer scripts G13 hash-pins (#84, §8, #58) |
| `migrate` | stable; explicit recovery/upgrade for installed managed files (#58) and `--assumptions` reference migration (#59 phase C). `--upgrade` also refreshes the manifest's `gate_hashes` (the pins `gate_integrity` checks) from the actually installed managed files, updates only managed installation metadata, preserves the user-owned descriptor and normative policy, keeps a locally modified managed file's old pin instead of adopting the drifted bytes, and `--json` emits the machine-readable audit result (old/new version, changed paths, hashes, required human action) so `doctor`, `status --json`, `check --json` and `write-set-check` all read the same post-migration state (#117). The audit also separates `files_written` from the manifest record diff, reports user-owned record re-bases explicitly, and validates the descriptor, existing work-package manifests, and concept specs after the write; post-upgrade findings are added to `required_human_action`, `ligature check --json` is named as the consolidated detail surface, and a successful write can therefore exit 1 fail-closed (#175, `docs/exit-code-contract.md`) |
| `schema` | stable; `schema list` and `schema show <name>` inspect only JSON Schemas shipped in this binary; the catalog and versioned JSON envelopes include exact schema hashes and installed build/adjudicator identity. `schema export <name> --output <path>` writes a self-contained envelope including related schemas and refuses to overwrite. Offline; no checkout/network access or internal-path guessing required (#157) |
| `contract` | stable; prints the exact `docs/cli-contract.md` shipped in this executable, without requiring a checkout or installation. `--json` emits `ligature.cli-contract.v1` with grammar version, SHA-256, and the complete contract text (#167) |

No command from today's registered set is deliberately unsupported —
every one of the 55 has a nested home, an internal-operation classification,
or (for `status`) a documented retirement. This table is exhaustive by
construction: `tests/test_cli_contract.py` fails if
`pipeline.registered_commands()` ever contains a name absent from it, or
this table ever names a command that command registration removed.

## 11. Versioning

This document is grammar **v1.0**. A breaking change to the grammar
(removing/renaming a top-level verb, changing an artifact-kind/gate-id
vocabulary in an incompatible way) requires a new major grammar version and
follows the alias-removal floor in §9. Additive changes (a new
artifact-kind, a new gate-id, a new report-id) are minor and do not require
a version bump — they extend an already-open enumeration.
