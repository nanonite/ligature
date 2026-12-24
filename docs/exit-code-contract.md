# Ligature exit-code contract — v1.0

Chainlink #55. Reconciles two exit-code conventions that exist side by side
in the codebase today:

- Every standalone `scripts/validate_*.py`/`scripts/gate_*.py` `main()`
  (each independently invocable, e.g. `python3 scripts/validate_evidence.py`)
  returns **2** for a precondition/usage error (missing workspace, bad
  `--interactions` syntax, `FileNotFoundError`) and **0**/**1** for
  pass/findings, per `scan_summary.py`'s shared pattern.
- `scripts/pipeline.py`'s dispatcher (`main()`) catches an escaping
  `PipelineError`, `ManifestInputError`, or `SchemaError` and prints a
  user-facing error with exit **1**. Individual command handlers can return
  their documented command-specific codes; `cmd_gate_r1_g16` is one example,
  returning a genuine three-valued 0/1/3. `SchemaError` is used by the
  bundled-schema inspection commands (#157).

This is a real, pre-existing inconsistency, not a hypothetical one: the
same underlying condition (a missing prerequisite directory) exits 2 when
you run `validate_boundary_naming.py` directly and 1 when the identical
check runs inside `pipeline.py gate-r1-g16`'s own precondition guard. This
contract is the reconciled target both call sites converge on; it does not
itself change `pipeline.py`'s current dispatch (that belongs to whichever
of #56/#57/#58 next touches `main()`'s `except PipelineError` handling) —
`tests/test_exit_code_contract.py` tests the **specified** precedence table
below via `scripts/exit_codes.py`'s pure resolver, not `pipeline.py`'s
current behavior, which is called out below as a known, open drift.

## Codes

| code | meaning | today's precedent |
|---|---|---|
| **0** | The selected handler completed its non-failing outcome. This does not promise that a query found no findings: `status` emits a state report and exits 0 even when that report describes an invalid descriptor. Warnings may also accompany a 0 result. | `status`; clean validators and gates; successful operations |
| **1** | A command-specific failure: commonly blocking findings, an operation refusal, an unavailable backend, or a managed-file conflict. Read the command profile below; this is not a single universal category. | Most validators, gates, and commands whose `PipelineError` is caught by the dispatcher |
| **2** | Usage error from `argparse`, or a command-specific invalid-input/refusal result. Several commands intentionally use 2 at runtime; the dispatcher also maps uncategorized `PipelineError` to 1, so 2 is not a universal invalid-input code. | Parser usage; selected commands below |
| **3** | A command-specific third result. `gate-r1-g16` and its nested `gate` route use it for a pending human risk decision; `gate-g20` uses it for visible warnings. `check` uses 3 for its human-decision condition. | `gate-r1-g16`, `gate-g20`, `check` |
| **4** | `check`'s current consolidated result for a backend-unavailable condition when no higher-precedence condition is present. The general dispatcher does not currently classify every backend failure separately. | `check` |
| **5** | Gate-integrity failure. The workspace's gate definitions are drifted, missing, or unverifiable against the installation manifest's recorded hashes, so `check` cannot trust its basis. | `check` |

Values 6+ are reserved; this contract does not assign them.

**Verifier version enforcement (chainlink #245).** An absent or
unsupported verifier the project actually uses is a blocking finding, never
a new exit code: `doctor` returns **1**, `check` returns its normal
blocking-findings code (**1**) through a high-severity `verifier-version`
finding, `run-verifier` refuses resolution/execution with **2** and the
stable `verifier-version-unsupported` code (or `verifier-binary-unsupported`
for a declared-hash mismatch), and `record-assurance` refuses with **1**
when the evidence's recorded version is absent or not a supported/pinned
entry. A project that does not use a verifier is never failed for not
having it. `--dry-run` still exits **0** and reports the verifier condition
as a pending warning, like the cache and why3find pending checks.

**Exit 0 is not a progress signal for `check next` (chainlink #234 defect
5, documented by #235).** `check next` (`ligature check next`, or
`check --json`) can exit **0** while `next_action.kind` is
`human-decision`. The exit code reports the consolidated gate result; it
does not say an agent has runnable work. A `human-decision` next action
can arise without a `human_decision_required` exit-3 condition because
the finding that raises it may be `authority: mechanized-gate` (for
example the `stage-7` finding or the Stage 3-6 prerequisite finding),
not `human-decision-pending`. An automation loop MUST branch on
`next_action.kind` and `next_action.supplied_by`, never on exit 0 alone:
treating exit 0 as "keep going" repeats the same human checkpoint
forever. This documentation changes no exit code — in particular,
`human-decision` as a `next_action.kind` does not force exit 3; only the
`human_decision_required` condition does, and the documented precedence
below still decides the code.

## Precedence

When a single command run could report more than one of these
simultaneously, the **highest-precedence condition present wins** and is
the code returned (never a bitmask, never "the last one computed"):

```
5  (gate-integrity failure)      highest — the check's basis is compromised
2  (invalid input/state)
1  (blocking findings)
4  (missing/unavailable backend)
3  (human decision required)
0  (clean/success)               lowest
```

Rationale for the top condition: a drifted or missing gate definition
voids every other signal the run could produce — if the gates themselves
cannot be trusted, even "your input was invalid" cannot be acted on,
because the descriptor cannot be trusted to declare what is pinned in the
first place (chainlink #75). Rationale for the middle two: a genuine
blocking finding is unambiguous and actionable without any further
information, so it outranks "an external backend was unavailable" — you
don't need the backend to know the workspace has a real problem. "Backend
unavailable" in turn outranks "human decision required": exit 3 is a
*complete, precise* diagnosis (the mechanized checks ran fully and the
only remaining gap is a human call); exit 4 means the mechanized checks
could not even finish running, which is a less complete state than 3 and
must not be silently reported as if it were the more precise one.

`scripts/exit_codes.py` implements this precedence as a pure function,
`resolve(conditions: frozenset[str]) -> int`, over the same six names
(`gate_integrity_failed`, `invalid_input`, `blocking_findings`,
`backend_unavailable`, `human_decision_required`, plus the empty set
meaning clean) for consolidated `check`. `status` emits state and returns
0 when it can produce its report; it does not use this resolver. The helper
has no side effects and does not read the filesystem or invoke any gate —
it is pure precedence arithmetic over a set the caller already computed,
tested directly by `tests/test_exit_code_contract.py`.

## Registered command behavior (current dispatcher)

This section records the behavior of the installed `ligature` dispatcher,
not the aspirational shared vocabulary above. It is intentionally separate
from that target table because legacy commands still use different return
conventions. It covers every top-level name registered by
`pipeline.build_parser()`; aliases use the same handler as their nested
route. An `argparse` syntax/choice error exits 2 before a handler runs.
For runtime behavior, `pipeline.main()` catches `PipelineError`,
`ManifestInputError`, and `SchemaError` and returns 1 unless a command handles that error
itself. In particular, a failed operation may return 1 or 2 depending on
the command.

Only commands whose row says **yes** accept `--json`; other commands reject
that flag. JSON output is the command's documented schema or receipt, not a
generic envelope.

| command(s) | current handler outcome | `--json` |
|---|---|---|
| `migrate-work-package` | 0 upgraded and audit event appended; 2 invalid issue/manifest, ambiguous crate mapping, missing/invalid/replayed grant, invalid upgraded candidate, or write/audit refusal. Refusal paths preserve manifest bytes. | yes |
| `check` | Returns `result.exit_code`: 0 clean/non-blocking, 1 blocking finding, 2 invalid input, 3 pending human decision, 4 backend unavailable, or 5 gate-integrity failure, with the shared precedence above. `--no-revalidate` reads recorded Kani evidence without rerunning it (chainlink #227); the default still revalidates. | yes |
| `status` | 0 when the version 1.1 project-state report is produced. State findings are data, not an exit threshold. Default status checks recorded Kani source/harness freshness without rerunning Kani; `--revalidate` opts into G14 reruns. | yes |
| `write-set-check` | 0 clean; 1 conformance violations; 2 when a valid write-set cannot be evaluated. | yes |
| `doctor` | 0 current/healthy; 1 managed-file, descriptor, policy state, a used verifier being absent/unsupported, or a Creusot/Verus/Kani work-package manifest whose `functions[]` name no descriptor crate needs action; 2 installation metadata is unreadable/unavailable. `doctor acceptance` is 0 with an informational report (any findings are data) and, with `--strict`, 1 when any separation finding (including registered-agent unregistered/role-mismatched/identity-conflicted records or registrations without activity, and any `--role` profile finding) is reported; 2 for an unreadable descriptor, or for `--role` without `acceptance`. | yes |
| `version` | 0 for a version report or a successful `--verify`; 1 when `--verify` rejects the executable attestation. | no |
| `toolchain` | 0 when `list`/`show`/`plan`/`lock` produces its report or `check` finds no selection/evidence/lock problem; 1 when `check` reports a matrix, evidence or locked-identity problem; 2 for an unknown entry, invalid selection, unreadable descriptor or invalid lock. Read-only. | yes |
| `schema` | 0 when the bundled catalog/schema is inspected or exported; 1 for an unknown bundled schema, unreadable resource, or refused export. Argparse usage errors exit 2. | yes |
| `contract` | 0 when the exact CLI contract bundled in the executable is printed as Markdown or the versioned JSON envelope. | yes |
| `init` | 0 completed without conflicts; 1 managed conflicts/drift; 2 command-handled invalid input/refusal. | no |
| `migrate` | 0 completed without conflicts and, after `--upgrade`/`--force`, without post-upgrade validation findings; 1 managed conflicts/drift, unresolved migration, or post-upgrade validation findings; 2 command-handled invalid input/refusal. A successful `--upgrade` may exit 1 while `result` is `drifted` or `current`: the write completed and `files_written` names what changed. | yes |
| `validate`, `validate-interaction`, `validate-exemption`, `validate-protocol-debt`, `validate-bridge`, `validate-evidence`, `validate-conflict-resolution`, `validate-work-package`, `validate-promotion`, `validate-callsites`, `validate-witness`, `validate-gold-set`, `validate-closure` | 0 no blocking validation findings; 1 findings or a dispatcher-caught refusal/error. | no |
| `gate-g9`, `gate-g18`, `gate-g19` | 0 passed; 1 blocked/findings or dispatcher-caught prerequisite error. | no |
| `gate-g14` | 0 when no cluster is blocked; 1 when a cluster is blocked, workspace findings contain errors, or no closure profile exists. | yes |
| `gate-r1-g16` | 0 accepted under current project policy; 1 blocked or dispatcher-caught prerequisite error; 3 human decision required. Acceptance can coexist with visible warnings and incomplete interaction reconciliation. | yes |
| `gate-g20` | 0 pass; 1 structural/blocking finding; 3 visible warning(s). | no |
| `gate` | Delegates to the selected gate: code 0 or 1 for ordinary gates, plus 3 for R1/G16 human decision or G20 warnings. `gate g14 --json` emits `ligature.g14-report.v1`; `gate r1-g16 --json` emits `ligature.r1-g16-report.v1`; other gates reject `--json`. | yes |
| `report` | Delegates to the selected report: pilot selection returns 0/1/2 (eligible/no eligible/invalid report); gold-set measurement returns 0/1 (measured/unmeasurable); generated ledgers and contact sheets return 0/1 (written/refused). | no |
| `select-pilot-cluster` | 0 eligible ranking; 1 no eligible cluster; 2 invalidating input findings. A dispatcher-caught exception returns 1. | no |
| `measure-gold-set` | 0 measurement available, including when omissions are reported; 1 no valid measurement could be produced. | no |
| `generate-feature-ledger`, `generate-contact-sheet` | 0 generated; 1 refusal or generation error. | no |
| `extract-c-static`, `render-witness`, `check-bridges` | 0 operation succeeded; 1 dispatcher-caught refusal/error or failed bridge dispatch/check. | no |
| `extract-scope` | 0 result written or `--check` reproduced the stored result exactly; 1 `--check` found stale/invalid evidence, an altered classification/site/count/binding, or a dispatcher-caught error; 2 declaration/selector/evidence refusal with nothing written. | no |
| `run-verifier` | 0 verifier run completed (or `--dry-run`/`--check` succeeded); 1 verifier command failed/timed out, a shared input changed during the run, or `--check` found a stale/tampered record; 2 resolution/configuration refusal with nothing executed, including an absent/unsupported used verifier (`verifier-version-unsupported`) or a declared-hash mismatch (`verifier-binary-unsupported`). | yes |
| `export-verifier-run` | 0 schema-valid export JSON written to stdout; 2 usage, unreadable/non-JSON, unsupported native schema version, a record failing the native schema, or `--out` supplied (stdout redirection is caller-controlled). The command never writes an export file. | no |
| `check-verifier-run` | 0 every check matched and an expected export was supplied; 1 any mismatch, or an incomplete check (unavailable/unresolvable evidence, or no expected export so the raw digest is only a baseline); 2 usage or an unreadable/invalid record or expected export. | yes |
| `accept-promotion`, `record-ruling`, `draft`, `approve`, `approve-pair`, `approve-exemption-pair`, `promote-evidence` | 0 operation completed; 1 refusal, failed review/checkpoint, unavailable draft backend, or dispatcher-caught error. | no |
| `decide-callsites` | 0 decisions recorded; 2 invalid/refused decisions file, an unknown/ambiguous/stale callsite id, or a C_static report set that is not currently valid. Nothing is written on nonzero exit. | no |
| `accept-policy`, `accept-fixture-value` | 0 decision recorded; 2 command-handled invalid input/refusal. | no |
| `reduce-scope`, `restore-scope` | 0 scope-reduction record appended; 2 command-handled refusal (invalid cluster/work-package/region, missing or escaping evidence, unreadable/tampered ledger chain, unknown/already-restored reduction, or a tool version that is not strictly newer for a restore). Nothing is written on nonzero exit. | no |
| `record-assurance` | 0 report written; 1 evidence does not establish the requested obligation, including evidence whose recorded verifier version is absent or not a supported/pinned entry (`verifier-version-unsupported`); 2 malformed, unsupported, or otherwise invalid input. No report is written on nonzero exit. | no |
| `authorize-write` | 0 grant recorded; 2 invalid or refused grant request. | yes |
| `sign-acceptance-policy` | 0 policy signed with a verified `ssh-keygen -Y` signature and pinned; 2 command-handled refusal (unprotected path, invalid rule set, automation-identity reviewer, already signed at identical bytes, unreadable policy, missing ssh-keygen, wrong namespace, unknown signer, or a signature that does not verify). Nothing is written on refusal. | no |
| `revoke-acceptance-policy` | 0 signed revocation appended and the policy now fails closed to human-required; 2 command-handled refusal (automation-identity reviewer/signer, empty reason, unsigned/already-revoked policy, unprotected path, signer list not the descriptor anchor, missing ssh-keygen, wrong namespace, unknown signer, or a signature that does not verify). Nothing is written on refusal. | no |
| `spot-check-approval` | 0 the signed human confirm/reject audit row is appended; 2 command-handled refusal (unknown verification id, a batch that is missing/not closed/does not select the candidate, a policy-acceptance mismatch, automation-identity reviewer/signer, unsigned or forged decision, invalid decision). Nothing is written on refusal. | yes |
| `spot-check-batch` | 0 the signed sampling event (open/seal/close) is appended; 2 command-handled refusal (automation-identity reviewer/signer, missing/duplicate batch, malformed or duplicate candidate manifest, a candidate whose verification/policy does not match, an incorrect secret reveal, or a batch that is already sealed/closed). Nothing is written on refusal. | yes |
| `acceptance-audit` | 0 report produced with no ledger/policy problems; 1 an unreadable or tampered approval/spot-check/policy/grant ledger, or a current policy that cannot be verified. The report is read-only and writes nothing. | yes |
| `register-agent` | 0 the self-hashed author/verifier registration row is appended to `ci/results/agent_registrations.jsonl`; 2 command-handled invalid/refused input (invalid role, empty identity or run, missing workspace, unreadable/unwritable ledger). Nothing is written on refusal. | no |
| `verify-stage` | 0 every artifact's verification record passed; 1 any validation/write-set/gate/record failure or refusal. Artifact bytes are never written. | yes |
| `approve-stage` | 0 every artifact approved under policy; 3 at least one artifact is pending a human step (the rest of the batch was processed); 1 unexpected approval/audit failure. | yes |
| `check-stage` | 0 no artifact is blocked or pending-human (all complete or ready); 3 at least one artifact is pending-human and none blocked; 1 at least one artifact is blocked, evidence/ledger is corrupt, or the pinned manifest/policy is invalid. Read-only; writes nothing. | yes |
| `scaffold-crate` | 0 created/already scaffolded; 1 post-generation validation failed; 2 invalid or refused request. | yes |
| `configure-cargo-profile`, `configure-crate`, `generate-work-package` | 0 completed/unchanged; 2 command-handled invalid input or authorization refusal. | yes |

The `--json` column is checked against parser registrations by
`tests/test_cli_contract.py`. This table is an observed source-level
contract; release acceptance additionally checks representative outcomes
through the packaged binary. A source-only table is not evidence that a
deployed binary contains those behaviors.

**`migrate --upgrade` exit semantics (chainlink #175).** `migrate` can
write every managed-file upgrade successfully and still exit **1**. That is
the fail-closed result, not a failed write:

* `result` remains the installation status (`current`/`drifted`/
  `conflict`/`upgradable`) computed after the writes.
* `files_written` lists exactly the paths the run wrote. A user-owned file
  appears there only when it was missing and the upgrade created it; an
  existing user-owned file's bytes are never replaced.
* `post_upgrade_validation` reports whether the descriptor, existing
  work-package manifests, and concept specs pass the running release's
  validators. `state: findings` means a human must repair user-authored
  content; the same findings appear in `required_human_action`, and
  `ligature check --json` is the consolidated detail surface.
* `changed_paths` is the ownership-manifest record diff, not the write
  list. A user-owned descriptor appears there when its recorded base hash
  is re-based to the content already on disk (`file_written: false`,
  `change_kind: "manifest-record"`); `user_owned_files.records_rebased`
  names those records explicitly.

So exit 0 means both the installation and the post-upgrade validation were
clean. Exit 1 with `result: current` and a non-empty
`post_upgrade_validation.findings` is the precise "the upgrade wrote, now
repair this user content" signal.

## Compatibility aliases

Per `docs/cli-contract.md` §9, every compatibility alias (e.g. `validate`
for `validate boundary`) MUST return the same code its stable nested form
would for identical input — an alias is routing, never a second exit-code
policy.

## Known dispatcher mismatch with the shared target

`pipeline.py`'s current `except (PipelineError, ManifestInputError): return 1` collapses what
the shared target classifies as exit 2 (workspace/descriptor missing, precondition artifacts
absent) into exit 1 (blocking findings) for every command except
`gate-r1-g16`, which already special-cases its own preconditions to a
`PipelineError` too (still folding to 1 at the `main()` level rather than
2) — meaning even `gate-r1-g16` does not yet reach this contract's exit 2
for its own precondition checks; only its 0/1/3 findings-tier split is
real today. This contract records the target split (`PipelineError`
should carry enough information for `main()` to distinguish "invalid
input/state" from "blocking findings", and a new exception or flag for
"backend unavailable" is needed for exit 4); wiring it is left to
whichever of #56/#57/#58 next changes `main()`'s dispatch, per #55's own
scope boundary (inventory and contracts, not the state engine). The
registered-command matrix above records the runtime result until a separate
behavior change deliberately reconciles this mismatch.

## Standalone release gate (`scripts/release_diff_corpus.py`)

The repo-hosted release-diff corpus gate is a standalone script, not a
`ligature` command, and uses the standalone `0`/`1`/`2` convention for its gate
verdict: `0` pass, `1` blocked, `2` usage, fixture, corpus or bundle input
error. When an explicitly requested `--archive` output (its `release-diff.json`
and `bundle-hashes.json` audit trail) cannot be written, it keeps the verdict
and the original error or warning but returns the distinct code **3** instead
of `0`/`1`/`2`; an unwritable `--out` report path remains only a warning. For
this script code `3` means "archive write failed", not "human decision
required".
