# Mode P (porting project) CLI flow — intended state machine

This document exists so that future work on error handling and misuse
cases can be scoped by a single question: **does this command respect its
position in the flow below?** It is not a new contract — `docs/cli-contract.md`
remains the authority on grammar and per-command semantics,
`docs/trust-and-compatibility-boundaries.md` on read/write authority, and
`plan.md` §6 on the underlying stage model (Stage 0 through Stage 8C).
This document maps CLI commands directly onto **plan.md's own stage
numbers** — it does not invent a parallel numbering. `ligature init --mode
port` is the entry point; the worked example throughout is
`<path-to-neargye-workspace>` (chainlink #52), whose real,
on-disk layout is used below — not a hypothetical.

Every stage tag below is taken verbatim from the pipeline's own source
(`cmd_gate_g18`/`cmd_gate_g20`/`cmd_gate_g19`'s docstrings,
`scripts/gate_g14.py`, `cmd_doctor`'s capability text, `docs/cli-contract.md`
§2/§3/§6/§7), not inferred. Where a command's actual stage differs from
where it's invocable in practice, both are stated separately rather than
picking one.

Everything here is Mode P (`mode: port` — a foreign-language source port
validated by differential testing, plan.md §1.1, §11). Mode R
(`mode: greenfield`) shares the same CLI and most of the same stages;
where it diverges (Stage 8B is `G10R` instead of differential testing, no
`third_party`/oracle artifacts) is noted but not the focus here.

## 1. Three authority regimes, not one

Every command sits in exactly one of three regimes (plan.md §6.1,
`docs/trust-and-compatibility-boundaries.md` §4–§7). Misuse analysis
should ask, for each command, which regime it's in — a command that
behaves as if it were in a different regime than documented is the shape
almost every gap found so far (§6) actually took:

- **Deterministic, read-only.** `status`, `check`, every `validate <kind>`,
  every `gate <gate-id>`, `doctor`, `version`, `toolchain`. Never write, by construction
  — `check`'s own schema requires `mutated_workspace: const false`. No LLM
  ever runs here. A finding from this regime is `mechanized-gate` authority
  and can legitimately block.
- **LLM-side, non-normative.** `draft <kind>` only. Produces a `.draft`
  file, never a target path directly, never authoritative until reviewed.
  Output from this regime is `llm-advisory` authority and can **never** be
  the sole reason an exit code is non-zero (`trust-and-compatibility-
  boundaries.md` §7).
- **Explicit authority, three different kinds — do not collapse them.**
  `approve <op>` requires `--reviewer` (a **named human**, logged to
  `ci/results/review_log.jsonl`) — this is a human checkpoint, including
  `approve promotion`, which is mechanically deterministic *and* requires
  `--reviewer`; "deterministic" and "requires an explicit reviewer" are not
  mutually exclusive, and describing `approve promotion` as merely "no
  LLM" undersells that it is also a human checkpoint. `init` and `migrate`
  require only **the operator running the command**, no named-reviewer
  audit trail — but see §5, since `init` and `migrate --force` differ in
  whether that operator authority is actually gated. The three writing
  `report` sub-verbs (`feature-ledger`, `contact-sheet`,
  `gold-set-measurement`) require **no authority at all** — they write
  generated projections, never a reviewed artifact
  (`trust-and-compatibility-boundaries.md` §5). Regenerating over a
  previous projection is always safe, but `report feature-ledger` is not
  unconditionally safe: it refuses (exit 1, file untouched) when its
  destination already holds a schema-valid assurance report, so run
  `record-assurance` after `report feature-ledger`, or point the manifest's
  `report.emit` at a free `ci/results/*.json` path (#88).

## 2. Stage-by-stage: what each CLI command does at each plan.md stage

This replaces a from-scratch numbering with a direct table against
plan.md's own stages. "invocable" means the command can be *run* in that
state without erroring on missing prerequisites; it does not mean running
it is meaningful yet (e.g. `gate g18` is invocable the moment any witness
spec exists, but reports little until interactions declaring
`witness_required` exist too).

| plan.md stage | what happens | CLI command(s) | regime |
|---|---|---|---|
| Stage P0 (bootstrap) | `ligature init --mode port` writes managed files + a **schema-valid but placeholder-content** descriptor (see §4) | `init` | operator |
| — (operator, off-CLI) | operator replaces the placeholder `port_source`, `verifier_policy`, `crates[]`, `review` fields with real project values; `check`/`status` report a `P0` finding while the descriptor still holds the shipped example values (`check next` recommends editing it), though `draft`/`validate` themselves still do not gate on it — see §4 | `check`, `status` | read-only |
| Stage 0 | evidence intake: claim + origin + semantic_disposition + lifecycle | `draft evidence-intake` → `promote-evidence` | LLM-side → mechanical |
| Stage 1/2 | concepts (L1), intra-contracts (L2) | `draft concept-to-code` → `approve` (concept spec + constraint-id production; #105 gave the staged spec a promotion path, without which every `applies_to` check in Stage 4 stayed unverifiable and G18/G19/G20 had no reachable input) | LLM-side → human |
| Stage 3 | interactions (I) + reliance (O) + boundary contracts + bridge specs + witness specs + exemptions + protocol-debt records + conflict resolutions + closure profile — independent candidate sources | `draft boundary-drafting`/`interaction-drafting`/`bridge-drafting`/`witness-drafting`/`exemption-drafting`/`protocol-debt-drafting`/`conflict-resolution-drafting`/`closure-profile-drafting` → `approve draft`/`pair`/`exemption-pair` | LLM-side → human |
| Stage 4 | adjudication: G1a/G1b/G2/G2+/R2/G4/G5/G11/G15, **plus G18** (witness coverage) | `validate boundary\|interaction\|exemption\|protocol-debt\|bridge\|evidence\|conflict-resolution\|witness`, `gate g18` | read-only |
| Stage 4.5 | promotion (detached receipt, explicit `artifact_manifest`); **G20** (witness degeneracy, warn); generated projections | `approve promotion`, `validate promotion`, `gate g20`, `report feature-ledger`, `report contact-sheet` | deterministic+human / read-only / projection |
| Stage 5 | emission (`emit_stubs.py`, G8) — not yet implemented in this codebase as of this writing | — | — |
| Stage 6 | attach gate (attachment dimension only) — not yet implemented | — | — |
| Stage 7 | work-package manifest, derived from the plan and validated project artifacts, then written under an exact-path grant | `generate-work-package`, `validate work-package` | bounded generator write / read-only |
| — (orchestration) | one issue → one owner → one worktree → one PR; real implementation happens here (`crates/*/src/`, the actual port) | *(not a `ligature` command)* | — |
| Stage 8A | implementation verification: C_static extraction, callsite scope, bridge checks, R1/G16, **G19** (witness determinism, re-dispatches `witness_backend` fresh and compares against the witness spec's stored `determinism.value_hash` — it does not parse `render-witness`'s output file, though `render-witness` is what puts a value there to compare against in the first place) | `extract-c-static`, `validate callsites`, `check-bridges`, `gate g9`, `gate r1-g16`, `render-witness`, `gate g19` | read-only (internal ops write, §3) |
| Stage 8B | acceptance (non-normative): Mode P = differential testing, Mode R = G10R | *(project-specific tooling, not a `ligature` command — plan.md's own G10 is not implemented anywhere in this codebase; nothing in `gate <gate-id>` reads `ci/results/differential_ledger.json` or any equivalent)* | — |
| Stage 8C | release closure: **G14** `satisfies()` over the transitive closure + CG6 well-foundedness discharge, reading a human-approved closure profile (`specs/_closure/<cluster>.json` — G14 refuses if absent; it does not create the file) against work-package manifests, callsite reports, and bridge data → confirms `closure_kind` or names a degradation record. A degraded cluster summary names the accepted ceiling and affected condition while retaining the declared closure kind; for Kani generic-callee CG3 this distinguishes `per-instantiation` from type-universal coverage. Stage 3 profile drafting and Stage 7 manifest generation support profile-first and manifest-first ordering; G14 checks the completed profile membership against manifests tied to the accepted cluster promotion receipt. The ACHIEVED side is produced by **`record-assurance`** (#87) from native verifier evidence: why3find, Verus JSON, or a rerun exact Kani 0.68 harness, whose bare manifest name resolves through feature-selected compiler metadata (#132/#133). Successful harness assertions are required; ancillary unreachable safety checks are retained and checked by G14 on rerun (#140). A package with no provided guarantees and required bridges uses `record-assurance --bridges-only`, which copies current records only after clean G9 validation (#141). Kani remains bounded and a broader manifest scope still blocks closure | `validate closure`, `record-assurance`, `gate g14` | read-only (`record-assurance` writes the report, §3) |
| (cross-cutting) | pilot-cluster ranking, gold-set measurement — not stage-bound, meaningful once concept/verifier/edge structure exists | `report pilot-cluster`, `validate gold-set`, `report gold-set-measurement` | read-only / projection |

Two corrections to a natural first reading of this table:

- **The closure profile is an input to Stage 8C, not its output.**
  `gate g14` reads `specs/_closure/<cluster>.json`'s declared `closure_kind`
  and checks it against the evidence it can actually compute
  (`check_closure_kind`); it does not write that file. Stage 3's
  `closure-profile-drafting` template plus `approve` produces the reviewed
  profile. Its `work_packages` can come from approved Stage 7 plans before
  manifest generation (profile-first), or from generated manifests
  (manifest-first). Stage 7 permits the latter ordering when no profile
  exists; after approval, G14 checks the two sets against the accepted
  promotion receipt before closure can pass.
- **`report feature-ledger`/`contact-sheet` are Stage 4.5, not Stage 8A.**
  They project over G18/G19/G20 findings, but the ledger/contact-sheet
  generation itself is a Stage 4.5 review artifact (plan.md §16.5's "review
  projections, never promotion inputs" — `cmd_doctor`'s own capability text
  tags both `generate-feature-ledger` and `generate-contact-sheet` "Stage
  4.5"). Producing them *usefully* benefits from Stage 8A data existing
  (G19's determinism result, in particular), but their own stage tag is
  4.5, and running them earlier than that data exists just yields a
  thinner report, not an error.

## 3. Command-by-command placement, with prerequisites

| command | earliest invocable state | prerequisite data | regime | mutates |
|---|---|---|---|---|
| `init --mode port` | Stage P0 (first run); rerun with a **different** binary now reports an `adjudicator pin mismatch` conflict instead of silently re-pinning — use `migrate --upgrade`/`--force` to re-pin deliberately (#65, fixed) | none | operator | managed files, `.codex/skills/`, `.ligature/`, `scripts/` (the two witness-renderer scripts G13 hash-pins — #84), **and** `project-descriptor.json` + `docs/reliance-policy.md` (written once, then marked user-owned) |
| `doctor` | any state, including before `init` | none — reports `installation: not-initialized`; when a valid descriptor declares `toolchains[]`, rechecks those selections and fails on an unknown, unverified, pair-mismatched or lock-mismatched entry | read-only | — |
| `version [--verify]` | any state, including before `init` (inspects the running binary, not the workspace) | none | read-only | — |
| `toolchain list|show|plan|lock|check` | any state for `list`/`show`/`lock`; `plan`/`check` need a schema-valid descriptor with a `toolchains[]` selection, or an explicit `--entry` for `plan`/`lock` | the descriptor's `toolchains[]` entry id; optional `lock_id` and committed `flake.lock` for `check` | read-only (never invokes Nix, never writes a workspace file) | — |
| `status [--json]` | any state, including before `init` — reports `descriptor.state: absent` | none | read-only | — |
| `check [--json]` | any state, including before `init` — reports exit 2, `conditions: [invalid_input]`, `next_action: null` | none | read-only | — |
| `write-set-check [--json] [--issue N]` | any state with a schema-valid descriptor (before `init`: `unknown`, exit 2) | a `project-descriptor.json` with a `write_set`; `--issue N` additionally consumes the write grants recorded for that issue (chainlink #114) | read-only | — |
| `authorize-write --issue N --path P --op K --issuer <name>` | any state with a schema-valid descriptor declaring the `protected_roots` pattern the path falls in | a `project-descriptor.json` with a non-empty `write_set.protected_roots`; `write_set.authorized_supervisors` for `--issuer-kind supervisor` | human checkpoint (default), or an automation identity the descriptor whitelists | one append-only entry in `ci/results/protected-writes.jsonl`; refuses (exit 2, nothing written) for a path no `protected_roots` covers, one `allowed_roots` already permits, an absolute/escaping/vacuous/directory path, an undeclared supervisor, a TTL outside `[1, 86400]`, `--one-shot` on a pattern, a replayed grant id, or a ledger inside a protected root (chainlink #114) |
| `scaffold-crate --issue N --crate <name>` | Stage P0+, when a **declared** crate of this `mode: port` workspace does not exist yet | an active issue-scoped `write` grant at `<crate_dir>/Cargo.toml` (recorded by `authorize-write`), a `project-descriptor.json` whose `crates[]` declares the crate, and a `protected_roots` pattern covering its manifest | reads an existing capability record; records none of its own | at most two files: `<crate_dir>/Cargo.toml` (protected, grant-authorized, never overwritten with different bytes) and `<crate_dir>/src/lib.rs` (`allowed_roots`, no grant needed, never overwritten). Refuses (exit 2, nothing written) for an undeclared/ambiguous/escaping/glob crate name, a non-`port` mode, a target inside a pipeline artifact location, a `specs/` tree or the pinned upstream checkout, a manifest `protected_roots` does not cover or `allowed_roots` already permits, no active grant, or a `--grant-id` mismatch. Idempotent (`unchanged`, nothing written) on identical bytes. Records Cargo's offline workspace-membership check with the descriptor, doctor and write-set results, and exits 1 with the receipt if a blocking post-write check failed (chainlink #115) |
| `generate-work-package --plan <path> --issue N --toolchain <value> --target <triple>` | Stage 7, after authoritative Stage 4/4.5 inputs and the #121 derivation layer exist | JSON/YAML plan, valid project descriptor and canonical closure/promotion/spec inputs, Git HEAD, explicit toolchain/target/features, and an active exact-path `write` grant for `ci/manifest/<WP>.json` under `protected_roots` | reads the active grant; appends a work-package-generation use-audit row | atomically creates `ci/manifest/<WP>.json` only after derivation and `validate-work-package` pass. Identical reruns record `unchanged`; conflicting bytes, missing/expired/wrong-issue/wrong-op/wrong-path/replayed grants, invalid inputs, or invalid ledger history refuse with exit 2 and no manifest write (chainlink #122) |
| `draft <kind>` | Stage 0/3 | a valid `<crate>/specs/` layout per the descriptor | LLM-side | writes `<target>.draft` only. Every shipped template is listed by `ligature draft --help`, and an unregistered name is refused with that list (chainlink #105) |
| `approve draft \| pair \| exemption-pair` | Stage 3, one draft must exist (evidence excluded -- it carries no `review` block, and `promote-evidence` is its path) | a staged `.draft` file | human checkpoint | promotes a draft to its target path; with no draft beside the target it refuses in one line naming the draft and `ligature draft` instead of crashing (chainlink #102), and the paired verbs name every absent draft because they promote all-or-none |
| `promote-evidence` | Stage 0, one evidence draft must exist | a staged `evidence/<id>.json.draft` | mechanical (no `--reviewer`; evidence is non-normative) | renames the draft to its target + an audit entry (chainlink #79) |
| `validate boundary\|interaction\|exemption\|protocol-debt\|bridge\|evidence\|conflict-resolution\|witness` | Stage 4 | the relevant `specs/_<kind>/` directory | read-only | — |
| `gate g18` | Stage 4 | witness specs + interactions declaring `witness_required` | read-only | — |
| `approve promotion` | Stage 4.5, post-`validate` | a clean validation pass | human checkpoint (`--reviewer` + `--policy-path` + `--artifact...`) | `specs/_promotions/<cluster>.json` |
| `validate promotion` | Stage 4.5 | a promotion receipt | read-only | — |
| `gate g20` | Stage 4.5 | witness specs with `value_distribution` declared | read-only | — |
| `report feature-ledger` | Stage 4.5 (richer once Stage 8A data exists) | G18/G19/G20 findings, whatever is available | projection, no authority | `ci/results/feature_ledger.json` |
| `report contact-sheet` | Stage 4.5 (same caveat) | same | projection, no authority | `docs/witnesses/_contact_sheet.svg` |
| `validate work-package` | Stage 7 | a work-package manifest | read-only | — |
| `extract-c-static` | Stage 8A | real crate source | internal op, writes | `ci/results/c_static/` |
| `decide-callsites --decisions <file> --reviewer <name>` | Stage 8A, after `extract-c-static` and a `gate-r1-g16` exit 3 (or whenever a reviewable tier decision exists) | a currently valid C_static report set and a decisions file whose ids all resolve | human checkpoint (never run it on a human's behalf) | writes each selected site's `risk_tier`, `risk_tier_source` (`human` for this lane) and `risk_review` rationale, then appends one SHA-256-bound entry to `ci/results/callsite_decisions.jsonl`. Unknown, ambiguous or source-stale ids refuse the whole set with exit 2 and nothing written; `validate-callsites` rejects a hand-edited tier with no matching latest ledger entry (#211) |
| `validate callsites` | Stage 8A | C_static reports | read-only | — |
| `check-bridges` | Stage 8A | bridge specs + a configured verifier backend | internal op, writes | `ci/results/bridge_checks/` |
| `gate g9` | Stage 8A | bridge-check results | read-only | — |
| `gate r1-g16` | Stage 8A | C_static reports | read-only | — |
| `render-witness` | Stage 3 (first rendering) through Stage 8A (re-rendering for G19) | a witness spec + configured `witness_backend` | internal op, writes | a witness's declared `output.path`, `determinism.value_hash` |
| `gate g19` | Stage 8A | a witness spec with a stored `determinism.value_hash` | read-only | — |
| `validate closure` | Stage 8C | a closure profile | read-only | — |
| `gate g14` | Stage 8C | closure profile **+** work-package manifests **+** callsite reports **+** bridge data | read-only | — |
| `record-assurance` with verifier inputs, or `--bridges-only` for a bridge-only package | Stage 8C, after verifier evidence exists | a schema-valid work-package manifest plus the verifier's own evidence; Kani 0.68 resolves the manifest's bare `kani_...` function to one feature-selected qualified identity, then runs it exactly; bridge-only mode requires no provided guarantees, at least one required bridge, and clean G9 validation | mechanical (every field derived from checked evidence + manifest; no `--reviewer`) | the manifest's own `report.emit` path — an assurance report; Kani is rerun at record time and by G14, source/harness hashes are rechecked, and a bounded-scope mismatch is recorded truthfully but stays unmet by G14 (#87/#129/#132/#133/#141) |
| `report pilot-cluster` | any state with authored clusters (Stage 3+) | concept/verifier/edge structure | read-only | stdout only |
| `validate gold-set` | any state with a gold set authored | a gold-set fixture | read-only | — |
| `report gold-set-measurement` | any state with a gold set + candidate predictions | same | projection, no authority | `ci/results/gold_set/` (unless `--no-write`) |
| `migrate [--upgrade\|--prune]` | any state, post-`init`, explicit operator recovery | none | operator, read-only unless a flag given | managed files |
| `migrate --force <path>` | any state, post-`init` | none | operator, flag-gated | the named managed file, **and** re-pins `gate_integrity` (calls the same `apply_plan()` as `--upgrade` — see §5) |
| `migrate --assumptions [--apply --reviewer <name>]` | Stage 7+ (once generated work-package manifests contain legacy composite `assumption_ref`s) | such a manifest | operator, `--apply` requires `--reviewer` | `ci/manifest/*.json` **only** — never a reviewed boundary contract |

## 4. The unenforced Stage P0 → "really described" transition

`init --mode port`'s descriptor isn't blank — it's a **copy of
`schemas/examples/project-descriptor.port.example.json`** with only
`project.name`, `crate_naming_convention`, `crates[]`, and `gate_integrity`
overwritten (`scripts/ligature_install.py:_render_descriptor`). Everything
else survives verbatim from the example fixture, confirmed on disk:

```
port_source.repository:       "<path-to-cpp-source-repository>"
verifier_policy.default:      "creusot"
review.reviewer:               "example-reviewer"
```

This is schema-valid — `mode: port` + a `port_source` object satisfies the
descriptor schema's own `if`/`then` — so before #67 nothing downstream
distinguished "the operator filled this in for real" from "the operator
left the generated example in place." A sequence run against a freshly
init'd, never-edited workspace proceeded silently until something much
later (the oracle build step, off-CLI) failed for an unrelated-looking
reason.

**Fixed (#67), as an explicit finding rather than a schema rule.** A
descriptor still holding the shipped example values is now reported by
`check`/`status` as a `P0` finding (severity `high`, authority
`human-decision-pending`): `check` exits `1`, and `check next` recommends
editing the descriptor instead of a downstream refresh. The comparison
lives in `scripts/ligature_install.py` (`descriptor_placeholder_fields`),
which owns the example fixtures, and is surfaced through
`scripts/project_state.py`'s project-state report — deliberately **not**
through the installation report's managed-file vocabulary, which
classifies product-owned files, not a user-owned file nobody has edited
yet.

The schema-level alternative was rejected: a "reject the literal example
value" rule is more brittle (a legitimate project could coincidentally
want a similar-looking path), and descriptor schemas are a stable public
contract (`docs/trust-and-compatibility-boundaries.md` §1) that such a
change would have to justify more carefully than a read-only finding does.
The finding is deliberately conservative about coincidence:
`review.reviewer` and (for `mode: port`) `port_source.repository` are
flagged on their own — the example's `"example-reviewer"` and example path
are unambiguous placeholders — but `verifier_policy.default: "creusot"` is
a value a real project can legitimately choose, so it is named only when
the descriptor is byte-identical to the example everywhere `init` does not
overwrite it. A real project that happens to pick `creusot` alongside a
real reviewer and repository is not flagged.

### Declaring the intended closure_kind (chainlink #73)

The per-pilot bootstrap step is: `init --mode port`, then fill in
`project-descriptor.json` — set `verifier_policy.default` **and the
intended `closure_kind`** — before any code exists. `verifier_policy.default`
was expressible; the intended `closure_kind` was not, in any shape: the
date-creusot pilot's probe matrix (top-level `closure_kind`,
`verifier_policy.closure_kind`, a top-level `closure` object,
`verifier_policy.closure_kinds`) was rejected by the schema 1.0 on every
row, and `init` exposed no switch for it either. The pilot could only
record the intent outside the tool (its `analysis/ligature/closure-intent.json`),
which the tool cannot read back at G14 time.

The descriptor schema now has the field the pilot was looking for: a
top-level, optional `closure_kind` (`deductive` | `bounded` | `partial`,
plan.md §4's vocabulary — the third value added by chainlink #85, see
below). It records **intent only** — each cluster's closure profile
(`specs/_closure/<cluster>.json`) remains the authoritative per-cluster
declaration at Stage 8C, and gate g14 recomputes `closure_kind` from the
evidence actually present, so a declared intent can never launder a
bounded cluster into a deductive one. The field is deliberately absent
from the init template: a project that has not chosen an intent yet must
not be silently defaulted to `deductive`. `status --json` reads the
declaration back as `descriptor.closure_kind` (null when absent, invalid,
or undeclared).

### Declaring a partially-verified closure (chainlink #85)

The same vocabulary gap existed one layer down, at the declaration that
is actually authoritative: `docs/closure-profile-schema.json`'s
`closure_kind` accepted only `deductive` and `bounded`, so a pilot that
cannot achieve full deductive closure had no way to state its actual
state — `validate-closure` rejected `partial` (and `mixed`, `degraded`)
at G1a with `'…' is not one of ['deductive', 'bounded']`, leaving only
rounding the claim up to `deductive` (over-claiming) or down to
`bounded` (claiming a uniform guarantee over a closure that does not
deliver one uniformly).

The enum gains exactly one value, `partial` (plan.md §4): partially
verified — part of the closure carries the guarantee its evidence
supports and part does not. `deductive` and `bounded` are uniform claims
over the whole closure; `partial` claims strictly less than either, so
gate g14's evidence-kind check never refutes it (that check polices
`deductive` over a Kani result, and `bounded` under an all-deductive
closure), while everything `partial` describes is still policed by the
findings that own it: a missing achieved record blocks whatever the kind
says, and a failing closure condition still needs its own degradation
record. The value is accepted everywhere the vocabulary appears — the
descriptor's intent field, `status --json`'s descriptor and per-cluster
echoes (`schemas/project-state.schema.json`), and the feature ledger.
`mixed` and `degraded` are deliberately not kinds: `degraded` already
names g14's own outcome for a cluster released under a degradation
record (orthogonal to whichever kind it declares), and the
evidence-composition fact `mixed` would name is already carried by
`conditions.single_verifier_system` and the closure's own evidence
kinds.

### An invalid descriptor names its offender (chainlink #73)

A descriptor the schema rejects used to be reported as `conditions:
[invalid_input]` next to an **empty findings list**, a `null`
`next_action`, and — in `status` — a gate-integrity detail of "no project
descriptor present" while `descriptor.path` named the file that existed.
A descriptor typo was indistinguishable from a missing descriptor, and the
only recovery path was trial and error against an undocumented schema.

`check` now emits a `P0` finding (severity `high`, authority
`mechanized-gate`) that names the offending property with its JSON path
and the permitted alternatives — `$.port_source: unexpected property
'commit'; permitted: language, oracle_build_command, repository` for the
pilot's `port_source.commit` probe — and `check next` recommends fixing
`project-descriptor.json` as a `human-decision` action (no CLI command
can repair a descriptor). `status` carries the same diagnostic as an open
finding, and its gate-integrity detail reads "project descriptor is
present but invalid: …" so the two states stay distinguishable. The same
diagnostic is in the `ProjectDescriptorError` message every
`load_project_descriptor` caller already prints.

### A mistyped key says which key it looks like (chainlink #106)

Naming the offender and the permitted set was still not enough on its
own. The permitted set is flat and alphabetical, so a key the schema has
never had and a key someone *meant* to write produced one
undifferentiated `unexpected property '<key>'` line: `zzz_not_a_real_field`
and `defualt` — the pilot's own misspelling of `verifier_policy.default` —
were the same message, and recovering the intended key meant eyeballing
all fourteen top-level names. Three cases now read three ways:

| what you wrote | what the diagnostic says |
| --- | --- |
| a key the schema never had | `unexpected property 'zzz_not_a_real_field'; permitted: …` — no suggestion |
| a mistyped permitted key | `unexpected property 'closure_kinds'; permitted: …; did you mean 'closure_kind'?` |
| a real key in the wrong object | `unexpected property 'defualt'; permitted: …; did you mean '$.verifier_policy.default' (a property of $.verifier_policy, not of $)?` |

The third row is the probe matrix's own shape: `default` is not permitted
at the top level, so the permitted list alone would send the reader after
a *sibling* (`crates`) and confidently nowhere useful. The suggestion
therefore names the object the key actually belongs to.

A near miss is measured with Damerau-Levenshtein distance, not plain
Levenshtein — `defualt` is one adjacent transposition from `default`, which
plain Levenshtein scores as two edits, indistinguishable from an unrelated
key. Case is folded and `_` is ignored where that helps (`Mode`,
`oraclebuildcommand`), and a proper prefix counts as one edit however long
the omitted tail (`closure` → `closure_kind`, the pilot's own probe
shape). The budget is two edits — one for keys of four characters or
fewer — because a suggestion the user cannot act on costs them the very
thing this diagnostic exists to give back. **A key with no near miss gets
no suggestion at all**, so the `port_source.commit` line quoted above is
byte-identical to what it always was: that message is part of this
document, and a caller may already match on it.

Where the candidates come from is read off
`schemas/project-descriptor.schema.json` itself, not from a hand-kept list
of key names, so a suggestion cannot outlive a key the schema has dropped.
An **open** object accepts any key, so there is no correct home to point a
rejected key at inside one and the walk stops there — which after #104 is
`verifier_policy.clusters`, the only deliberately open object left in the
descriptor (and its keys are cluster names, which the schema cannot
enumerate).

### `verifier_policy`: the open object, the undisclosed enum, the unexpressible second verifier (chainlink #76)

`verifier_policy` was the only object in the descriptor that permitted
unknown keys — every other object is `additionalProperties: false`. The
rule was "arbitrary keys, every value a member of an undocumented
three-value enum", which produced three defects in the one field a
`creusot`/`verus`/`kani` pilot is named after:

1. **Silent acceptance.** A misspelled key (`defualt: "kani"`) validated,
   `check` exited 0 with `findings: []`, and the typo was
   indistinguishable from a real key.
2. **An undiscoverable, unreported value domain.** Exactly `creusot` |
   `verus` | `kani` were accepted (case-sensitive, exact, no composition,
   no whitespace tolerance) — and no command reported the effective
   policy: `status --json` and `check --json` contained zero occurrences
   of the string "verifier" in either the valid or the invalid case.
3. **An unexpressible — but fake-writable — second verifier.** Every
   composition shape (`verifiers: [...]`, `additional: [...]`,
   `per_kind: {...}`, `default: "verus+kani"`) was rejected, while an
   arbitrary extra key holding a second enum member validated and was
   then silently discarded by every reader.

#76 documented rather than closed the object, because per-cluster
overrides are load-bearing: gate g9 resolves
`policy.get(cluster, policy["default"])`, and the shipped greenfield
example itself declares `"verifier_policy": { "default": "creusot",
"scheduling": "kani" }`. The schema's `verifier_policy` description
stated the key set and `$defs/verifier` named the three permitted values
and the exact-match rule; `supporting` (an array of enum members) became
the declared shape for multi-verifier composition; `status --json` began
echoing the effective policy as `descriptor.verifier_policy`; and `init`
started shipping `schemas/project-descriptor.schema.json` into the
project root itself. **Defect 1 survived all of it** — see below.

### `verifier_policy` is closed (chainlink #104)

Documenting an open object does not constrain it. After #76 the shipped
1.2.0 and 1.2.1 binaries still accepted `{"default": "creusot",
"defualt": "kani"}` at `present-valid`, and a `fallback` key that 1.1.1
had **rejected** had regressed to accepted — `additionalProperties:
{$ref: verifier}` makes the rule "any key name, as long as the value is a
member of the enum", so neither a misspelling nor a key naming no cluster
could fail. `check` exited 0 with `findings: []`, and #76's own mitigation
(the `status --json` echo, which showed the typo under `clusters` as an
override for a cluster named `defualt`) could only make a *valid*
descriptor legible; it could not make an invalid one fail.

The object is closed now — `additionalProperties: false`, exactly three
keys — and the per-cluster overrides it could not be closed around moved
under `clusters`:

```json
"verifier_policy": { "default": "creusot", "clusters": { "scheduling": "kani" } }
```

`clusters` is the one open object left in the descriptor, and it is open
because its keys *are* cluster names, which a schema cannot enumerate.
What it does is refuse a key that could not name a cluster in any
artifact: `propertyNames` carries the same `^[a-z0-9]+(?:-[a-z0-9]+)*$`
pattern `docs/closure-profile-schema.json` and
`schemas/project-state.schema.json` already require of a cluster, so
`{"clusters": {"Crypto_Mixed": "kani"}}` is rejected at load rather than
waiting forever to be read. A key that *could* name a cluster the
workspace has not declared yet still validates — a project declares its
clusters before it drafts their profiles.

Every failure is now a named, actionable diagnostic rather than a silent
pass or a probe:

| what you wrote | what the diagnostic says |
| --- | --- |
| `defualt` (the pilot's misspelling) | `unexpected property 'defualt'; permitted: clusters, default, supporting; did you mean 'default'?` |
| `fallback` (the reported regression) | `unexpected property 'fallback'; permitted: clusters, default, supporting` |
| `closure_kind` (the pilot's second probe) | `unexpected property 'closure_kind'; …; did you mean '$.closure_kind' (a property of $, not of $.verifier_policy)?` |
| `clusters: {"Crypto_Mixed": "kani"}` | `$.verifier_policy.clusters.Crypto_Mixed: 'Crypto_Mixed' is not a name this object accepts for a key; permitted: a name matching ^[a-z0-9]+(?:-[a-z0-9]+)*$` |

The `closure_kind` row is strictly better than what #76 gave: while the
object was open, that key was accepted and failed only on its *value*, so
the line said `'deductive' is not one of ['kani','creusot','verus']` —
naming neither the field the pilot wanted nor the fact that the key was
wrong at all. It is now rejected as a key, and the near-miss machinery
(#106) points at where `closure_kind` really lives. The `propertyNames`
row needed its own branch in `_diagnostic_line`: jsonschema reports that
failure against the *containing* object with the offending key as its
"instance", so the raw line named `$.verifier_policy.clusters` — a path
the user never wrote — and hid which key inside it was wrong.

**The migration, and its one honest cost.** A descriptor written by
1.1.x–1.2.x that declared a per-cluster override as a sibling of
`default` (`"scheduling": "kani"`) no longer validates; the operator
moves it under `clusters`. That is the whole point — that key is
indistinguishable from a typo, and no amount of documentation separates
them — but it is a user-owned file, so `migrate` will not rewrite it
(chainlink #78's rule for normative user-owned documents still holds) and
the recovery path is the load-time diagnostic above. `init` ships the new
shape, and a workspace that never declared an override is unaffected:
`clusters` is optional and `default` alone is the common case.

### `write_set`: the enforcement boundary that nothing enforced (chainlink #77)

`project-descriptor.json`'s `write_set` (`allowed_roots` /
`protected_roots`) is the only thing the descriptor says keeps an
implementation inside its crate's `src/` and `tests/` and away from the
pinned upstream checkout, `ci/manifest/**` and the specs. In v1.0 it was
consumed by nothing and mentioned in no file `init` generates — not the
hash-pinned skill authority region, not any of the three prompts — and the
descriptor accepted every shape of the object, including
`allowed_roots: ["**"]` and `protected_roots: []`, rejecting only the
object's total removal. The date-creusot pilot's repro (`rust/rogue/evil.rs`,
`rust/rogue/notes.txt`, `docs/evil.md` next to a filled descriptor) was
reported by every command as nothing: `check --json` exited 0 with
`findings: []`, `status --json` carried no write-set state, and `doctor`'s
command list had no write-set verb.

The fix makes the boundary machine-checked rather than merely declared,
in the report's option (a) shape. `scripts/write_set.py` evaluates the
write set against the workspace's actual files: a file is accounted for by
an `allowed_roots` pattern, a `protected_roots` pattern, the ownership
manifest (`ci/manifest/installation.json`), a declared crate's `specs/`
tree, a canonical pipeline location (`ci/`, `evidence/`, workspace-level
`specs/_<kind>/`, `docs/witnesses/` — places the pipeline writes, not the
agent), a Creusot 0.16 native certificate directly under a declared crate's
`why3find.proofs/` (when a `creusot` toolchain selection covers that crate;
#323), or the pinned upstream checkout (`port_source.repository` when it
names a directory inside the workspace). Everything else is an out-of-set
write. `ligature write-set-check [--json]` reports the violations and
exits 0/1/2 per the exit-code contract; `status --json` carries the
verdict as `write_set.state` (`clean` / `violations` / `unknown`) — the
`status.gate_integrity`-style state, so #74's missing-check-gate problem
does not repeat; `check --json` carries one high-severity `write-set`
finding per violation, so `check` exits 1 on the pilot's repro. The
vacuous declaration shapes the schema accepts (`allowed_roots: ["**"]`,
`protected_roots: []`) are flagged as violations of the write set's own
purpose rather than rejected by the schema — descriptor schemas are a
stable public contract (§1 of trust-and-compatibility-boundaries.md), and
the codebase's own precedent for exactly this situation (#67's Stage-P0
placeholder) is a conservative finding, not a schema rule. Files inside
`protected_roots` that nothing vouches for are reported separately as a
non-blocking protected-surface audit: the check cannot distinguish a
project's own protected files from an agent's intrusion into a protected
area and must not fail closed on the former. The same change closes the
descriptor-level `gate_integrity` path-escape gap (companion evidence on
#74): an entry resolving outside the workspace (absolute, or a `../`
traversal) is refused rather than hashed against someone else's file. The
installed skill's authority region gains a binding write-set rule and the
command table gains the verb; all three prompts gain a write-set note.

### `protected_roots` was accounted for, not enforced (chainlink #103)

#77 made the write set machine-checked, but it checked only one half of
it. `protected_roots` was an *accounted-for* category — a file inside one
needed no declaration, because the pattern matching it was the
declaration — and two location carve-outs made that almost total for the
places the pipeline actually writes: any file under `ci/` (a canonical
pipeline location) and any file under a declared crate's `specs/` tree
passed for free. The date-creusot pilot planted three files inside its own
`protected_roots` — `ci/manifest/PROBE.json` and two spec-tree probes —
and `write-set-check` reported `write set: clean`, `violations: []`, exit
0, output byte-identical to the no-probe baseline, in three consecutive
releases (1.1.0, 1.2.0, 1.2.1). So an agent, or a human, treating that
command as evidence of the skill's authority boundary 5 got a false
all-clear: the check could not distinguish "stayed inside the write set"
from "wrote a new normative interaction spec into the protected specs
tree", which is precisely the boundary the authority region declares
binding.

A file inside a `protected_roots` pattern is now a violation unless a
declaration vouches for **that file**: product-managed in the ownership
manifest, a declared user-owned document, the ownership manifest itself
(which records the managed set, so it cannot vouch for its own path out of
it), or a pipeline artifact the pipeline's own artifact system recognizes
— by the same discriminators `status` uses, so the protected surface is
judged by the artifact system the pilot actually runs rather than by a
second hand-kept list that could drift from it. Both carve-outs are
removed. The classes are reported separately and each is labelled,
because only one is a boundary-5 breach:

- `out-of-set` — written where no root permits at all.
- `protected-write` — written inside a protected root the pipeline owns,
  in a file the artifact system does not recognize.
- `declaration` — a write-set shape that enforces nothing.

`check --json` carries one high-severity `write-set` finding per
`protected-write`, so the gate a run is judged on fails on it, not just
the dedicated command.

**The half that stays non-blocking, named rather than hidden.** A protected
file in a location the pipeline writes *nothing* into — a project's own
`Cargo.toml`, `.github/`, `scripts/`, `rust-toolchain.toml` — cannot be
attributed: nothing in the workspace separates the project's file from an
agent's, and failing closed on it would leave every mature workspace
permanently red, which is how a check gets ignored. Those stay in
`protected_unvouched` and in a per-pattern `protected_surface` report,
but the audit is now complete (no carve-out hides any of it) and `details`
says in words that the verdict does not cover them, so `clean` can no
longer be read as "boundary 5 holds everywhere". The same report asks that
`clean` be distinguishable from "found nothing to check", which
`protected_surface` answers per pattern: every declared protected pattern
is reported with how many files it covered, and one matching no file at
all is named as protecting nothing on disk rather than checked-and-clean.
Recognition of a pipeline artifact comes from
`project_state._discover_artifact_files`, its kind → identity-field table,
and a new `project_state.artifact_dirs()` -- never a second hand-kept list
of "which paths the pipeline writes", which could drift from the artifact
system and re-open the hole the moment a kind was added.
`ArtifactDirectoryConsistencyTest` asserts that registry and that
discovery name the same directories in both directions. `<target>.json.draft`
inside an artifact directory is accounted for as well:
`review_checkpoint.stage_draft`, reached through `ligature draft`, is the
pipeline's own command writing inside a protected tree, and a staged draft
is inert until `approve` promotes it.

A file *nested below* an artifact directory lands in that same audit
rather than the blocking class, for the same reason: the discriminators
disagree about depth, so its provenance is not decidable here.

Closing the remaining half needs what closed #105's and #113's: an explicit
human-checkpointed command that writes the protected artifact, never an
agent's hand edit.

### A sanctioned protected write had no route out (chainlink #114)

The sentence above names a shape; #113 and #107 are what forced the issue
open. A protected-root write that is **sanctioned** -- a recurring edit the
work genuinely needs, to a path nobody may hand-edit -- had exactly two
routes, and both are worse than the defect they work around: widen
`allowed_roots` (which deletes the boundary the write is supposed to live
inside), or have someone edit the file outside every tool (which
`write-set-check` cannot tell apart from an intrusion, and which the audit
trail then records as nothing at all). The swisstable-verus pilot measured
the first one dead at Stage 4.5 for exactly this reason (#113: a normative
user-owned document that is a `protected_root`, whose only supported fix was
a hand-edit no agent could make).

`ligature authorize-write --issue N --path P --op K --issuer <name>` is the
third route, and it is tool-mediated by construction:

```
$ ligature authorize-write --issue 114 --path ci/manifest/WP-114.json \
      --op write --issuer operator --one-shot
grant: GW-c71ec0d81471
issue: 114
path: ci/manifest/WP-114.json (exact)
op: write
one_shot: yes -- one exact file rather than a standing grant. write-set-check reports the write it authorizes as `spent`, which is an attribution and not a count: a workspace snapshot counts no edits to that file, so what bounds this grant is its TTL. Issue a further grant for further sanctioned writes
issuer: operator (human)
issued at: 2026-10-03T12:00:00+00:00
expires at: 2026-10-03T12:15:00+00:00 (ttl 900s)
ledger: ci/results/protected-writes.jsonl (line 1)

$ ligature write-set-check --json --issue 114
write set: clean          # ...and authorized_writes[] carries the grant id
```

The record binds the exact path (or an explicitly bounded pattern), the
operation, the issue, `issued_at`/`expires_at`, the one-shot flag, the named
issuer, a `grant_id` that is a hash of exactly those fields, and audit
metadata. **Every one of those is recomputed on read**, which is what makes
the record a capability rather than a permission: `expires_at` must equal
`issued_at + ttl_seconds` with `ttl_seconds` inside `[1, 86400]`, the
`grant_id` must match the binding it names, the path's own classification must
agree with its `path_kind`, and the issuer is re-verified against the
descriptor's `write_set.authorized_supervisors` whitelist every time a record
is honored.

So a grant cannot widen `allowed_roots` (`authorize-write` refuses a path no
`protected_roots` pattern covers, refuses a path `allowed_roots` already
permits, and the ledger is consulted on the protected branch only),
cannot authorize another operation (`op` is a closed vocabulary, and only
`write` is consumable by a file walk), cannot outlive its TTL (nor begin before it: a
record whose window has not opened yet is reported `not-yet-issued` and authorizes
nothing), cannot cover
another issue or path (it is scoped to one issue, which is why
`status`/`check`/`write-set-check` all take `--issue N` and all honor the
same records -- with no `--issue`, no grant is consulted and the verdict is
the pre-#114 one), and cannot be edited in place into something else.
Re-issuing an identical grant is refused as a replay, so a retry of the
issuing command is idempotent instead of a way to stack grants; the
supervisor lane is reachable only for a declared identity, so an agent
cannot widen its own authority by naming itself; and `--note` is recorded
audit metadata that no check ever reads back as authority.

An authorized write is reported, not excused: it appears in
`authorized_writes[]` with its grant id, issuer, issue, expiry and status
(`spent` for a one-shot grant -- an attribution, not a consumed count: the
write it names was attributed to that grant, and a read-only check counts no
edits to the file afterwards, so `details` says so rather than letting the
word imply a counter it never kept), counts under its pattern's
`protected_surface[].authorized`, and is named in `details`. The ledger is
carried too, with every record's status and every line that claims to be a
grant and is not usable -- so a workspace whose grants all expired says so
instead of reporting the protected write as unauthorized and leaving the
reader to guess.

### The capability record had nothing to generate (chainlink #115)

The record above makes a sanctioned protected write *authorizable*. It says
nothing about what the bytes should be, and for one write that gap stalls the
whole pilot: a Mode P project whose declared crate does not exist yet has no
`Cargo.toml`, so `extract-c-static`, `validate` and `gate g14` all have nothing
to read, and nothing in `crates[]` will ever be created on its own. The only
supported bootstrap was a human hand-writing a `protected_roots` file under
`authorize-write` — non-deterministic, unstaged, and indistinguishable in the
audit trail from any other protected write.

`ligature scaffold-crate --issue N --crate <name>` is the other half:

```
$ ligature authorize-write --issue 115 --path rust/date-creusot-core/Cargo.toml \
      --op write --issuer operator --one-shot
grant: GW-8c3ec5254cff
…

$ ligature scaffold-crate --issue 115 --crate date-creusot-core
crate: date-creusot-core
crate dir: rust/date-creusot-core
mode: port
issue: 115
grant: GW-8c3ec5254cff (write, operator (human), expires …, ledger line 1)
manifest: rust/date-creusot-core/Cargo.toml (created) -- protected by 'rust/*/Cargo.toml', authorized by GW-8c3ec5254cff
  absent -> sha256:4b4f72a8… (683 bytes)
source-skeleton: rust/date-creusot-core/src/lib.rs (created) -- allowed_roots: no capability record required
  absent -> sha256:a1f39940… (760 bytes)
check descriptor: ok (blocking)
check manifest: ok (blocking)
check source-skeleton: ok (blocking)
check write-set: ok (blocking)
check doctor: ok (recorded)
write set: clean
outcome: scaffolded
state: ok
```

**Two files, and only one of them is a protected write.** The manifest needs
the capability record; the `src/lib.rs` skeleton is inside `allowed_roots` and
needs none. So the missing-crate pilot bootstraps **without anyone holding raw
`Cargo.toml` write scope** — the one protected write it does need is bounded to
one file, one operation, one issue and one expiry, and it is consumed by the
same `write_authorization` reader `write-set-check` uses, so the verb cannot
believe a grant is live when the conformance check would call it `expired`,
`other-issue` or `ledger-protected`.

**Nothing is supplied.** There is no content flag and no target flag: both
files are pure functions of the descriptor's declared `crate_dir`, so the bytes
are reproducible and a caller has nothing to inject. The verb accepts only a
descriptor-declared crate name (the `crate_dir` or its final segment) and
refuses an undeclared, ambiguous, absolute, escaping or glob-bearing one, a
non-`port` mode, and any target inside a canonical pipeline artifact location,
a declared crate's `specs/` tree, or the pinned upstream checkout — judged by
`write_set`'s own predicates, so the refusal cannot disagree with the
conformance check.

**Idempotent, or it fails clearly.** A manifest already holding exactly the
rendered bytes is `unchanged` and nothing is written — the second run's
`before_hash` is the first's `after_hash`, which is how determinism becomes
checkable rather than asserted. A manifest holding *different* bytes is
refused outright, never overwritten; an existing `src/lib.rs` is `preserved`,
because that content belongs to the implementing agent.

**Verified before success.** The `write-set` check is `write_set.check_write_set`'s
own verdict, including whether it attributes the write just made to *this*
grant id — the proof that the record covered the write rather than merely
existing. `doctor`'s verdict is recorded rather than enforced beyond its
descriptor gate, because this verb writes none of the files `migrate` /
`accept-policy` own. A blocking check that fails exits 1 with the receipt still
printed: the files are on disk at that point, and the honest report is the one
that says so.

### The normative user-owned document that nothing drift-checked (chainlink #78)

`docs/reliance-policy.md` is user-owned — `init` installs the template and
never overwrites it — but it is also a **normative input**: the standing
governance document Stage 3 boundary drafting applies its resolution rule
from, and whose `Policy version: <name>@<major>.<minor>` line
`accept-promotion` reads to compute a promotion receipt's
`policy_version`. The ownership manifest recorded `base_hash` and
`expected_hash` for it, implying a guarantee nothing made: neither value
was ever compared, so the document could be rewritten — including to
contradict its own fixed resolution table — while `doctor`, `check` and
`status` all reported healthy. The only detectable state was a deleted
file, and only `doctor` noticed that, as one `MISSING` line. The
descriptor's `compatibility_policy.reliance_policy_path` pointer was
equally inert: read by nothing, so a workspace could declare a nonexistent
policy document (or one outside the project root) and still validate as
`present-valid` with `check` exit 0, and nothing checked that
`accept-promotion --policy-path` named the file the descriptor declares.

The fix compares what the manifest already records. A normative
user-owned document's on-disk content is checked against the manifest's
reviewed `base_hash`: a mismatch (or a missing file) makes `doctor`
report `DRIFTED`/`MISSING` and exit 1, makes `check` emit a high-severity
`policy-drift` finding and exit 1, and drops `status --json`'s
`installation_manifest.state` from `current` to `drifted` with the drift
carried as an open finding. The recorded base moves only through the
explicit accept path `ligature accept-policy --reviewer <name>` —
`init`/`migrate` never re-base a normative user-owned file to whatever is
on disk, so a reviewed edit is recorded rather than silent — and the
document must carry exactly one `Policy version:` marker line, the same
convention `accept-promotion` reads, so the recorded hash always
corresponds to a policy that can yield a policy_version. The descriptor's
`reliance_policy_path` is now validated (`check` fails closed when it
names a nonexistent file or a path outside the project root) and consumed
as the default for both accept commands, with a disagreeing explicit
`--policy-path` refused. A legacy manifest that records no `base_hash`
adopts the on-disk content once, so a pre-#78 workspace becomes
drift-checkable rather than permanently unverifiable.

### The marker line that made Stage 4.5 unreachable (chainlink #113)

#78's rule is that a normative policy must carry exactly one
`Policy version: <name>@<major>.<minor>` line, because that line is what
`accept-promotion` reads to compute a receipt's `policy_version`. But
`init` installs the policy as a template, placeholders and all: the line
it writes is the literal ``Policy version: `<policy-name>@<major>.<minor>`` ``,
which yields no version. So every freshly initialized workspace shipped a
document both accept commands refuse — `accept-promotion` with `must have
exactly one ... marker line -- found 0`, and `accept-policy`, the command
that exists to accept it, because the marker it demanded was the marker it
should have set. The document is a `protected_root` in the installed
descriptor and the hash-pinned skill forbids any agent from writing there,
so the deadlock had no supported exit: only a human editing a file no
automation could touch.

The swisstable-verus pilot measured the cost (chainlink #114, ligature
1.2.1): 14 boundary contracts, 15 interactions, 6 bridges and 1 conflict
resolution, every one of them approved at exit 0, and then
`accept-promotion` refusing the whole 48-artifact set on the policy's
placeholder — before the human-ruling gate, so no ruling could have helped.

The advance is now one human command:

```
ligature accept-policy --reviewer <name> --version reliance-policy@1.2
```

It stamps that one marker line and records the stamped document as the
reviewed `base_hash`, atomically, refusing a malformed version and
refusing to invent or choose a marker line that is not there. The same
command bumps a real version on a substantive policy change. Because
stamping changes the document's bytes, a human ruling recorded over the
pre-stamp version no longer covers it: `record-ruling` again, then
promote.

The condition is also reported long before Stage 4.5 — on the document's
own line of the `init`/`doctor`/`migrate` inventory, as a non-zero
`doctor` exit, and as a blocking high-severity `policy-version-marker`
finding in `check --json` and `status --json`. `init` itself still exits 0
and still reports `installation: current`, because an unfilled template is
not installation drift: nothing conflicted, nothing was modified, and the
one command that resolves it is named on the line itself.

Deliberately out of scope: the template's *other* unfilled placeholders —
the owner line, the schema-version line, the project-specific additions
and the change-history row, which a human must author too and which the
pilot report counted alongside the marker. Only the marker is detected,
because only the marker is mechanically load-bearing (it is what the
promotion path parses), and a generic "this document still contains
`<...>`" check would flag legitimate prose and generics in a real policy.
Those four remain the human's to fill in; `accept-policy --version`
deliberately touches one line and no other.

### The descriptor `doctor` never looked at (chainlink #109)

`--descriptor` is the global flag the same descriptor in every command
takes, and `doctor` was the one command that accepted it and ignored it:
it resolved the descriptor from `ci/manifest/installation.json`'s own
`descriptor_path`. Pointed at a candidate descriptor — the natural way to
ask "is my descriptor OK?" — it read the workspace's own file, printed
`schema: valid`, and exited 0. On a `swisstable-verus` probe carrying an
out-of-enum `closure_kind`, `status` reported `descriptor:
present-invalid`, `check --json` exited 5, `write-set-check` exited 2 with
`write_set.state: unknown`, and `doctor` exited 0: a false pass from the
pre-flight gate, on the one question a CI job is most likely to ask before
doing work the descriptor does not authorise.

`doctor` now validates the descriptor the flag names, resolved as the other
commands resolve it (as given, absolute or cwd-relative, and not required
to be inside the workspace), and reports it as its own `descriptor in
force:` line above the inventory; an invalid, absent, or unreadable one
exits 2, the same invalid-input code #74's own gate already used. The
inventory is unchanged on purpose: `--descriptor` picks what doctor
*validates*, not what `init` installed, so a `user-owned` line for the
installed descriptor and a gate line for a candidate stay two statements
about two files rather than one silently standing in for the other.
Naming the installed descriptor is not an override (both paths are
compared after `resolve()`, so plain `doctor` is unchanged), and a flag
never supplied is not one either — `main()` records `--descriptor` as
supplied before filling in the workspace default, so an uninitialized
workspace still reports `not-initialized` and exits 0 instead of failing
closed on a descriptor file it never had. `migrate` keeps recovering the
descriptor the manifest recorded: it recovers what `init` installed, not
what a caller is trialling.

## 5. The adjudicator trust-pin sub-state-machine

Orthogonal to §2 — this tracks *which binary is trusted*, not *how far the
project's artifacts have progressed*. It resets to nothing before `init`
and should only move under explicit operator action:

```
UNPINNED  (pre-#57 manifest, or before init)
    │  init (first run)
    ▼
PINNED  ── doctor/status/check with the SAME binary ──▶ PINNED (stays)
    │  init rerun with the SAME binary ──▶ PINNED (stays; pin field no-op)
    │
    │  doctor/status/check with a DIFFERENT binary
    ▼
DRIFTED/MISMATCH  (reported, never silently repaired for a READ command —
    │              confirmed: doctor correctly reports "adjudicator pin:
    │              mismatch" without touching the manifest)
    │  init rerun with a DIFFERENT binary
    ▼
CONFLICT  (init reports "adjudicator pin mismatch", exits non-zero, and
    │      freezes the ENTIRE install, not just the pin: the recorded pin,
    │      installed_product_version/installed_schema_versions, and every
    │      managed-file "upgrade" the refused binary would have written all
    │      stay exactly as the trusted binary left them. A genuinely new
    │      ("create") file still installs; "unchanged"/"user-owned" are
    │      untouched as always — chainlink #65 + #68)
    │  migrate --upgrade | --force <path>   (explicit, operator-gated —
    │                                        both call apply_plan(), which
    │                                        also re-pins gate_integrity
    │                                        as a side effect of the flag
    │                                        the operator explicitly gave)
    ▼
PINNED  (re-pinned, deliberately, under an explicit flag)
```

Both columns of that state machine are now tested. On the read path, a
swapped-in binary is caught by `doctor` without touching the manifest:
`tests/test_zipapp_out_of_checkout.py`'s
`test_source_checkout_is_refused_after_a_packaged_init` reruns `doctor`
from an *unattested source checkout* against a workspace pinned to a
*packaged* build and asserts `"unattested"`. On the `init` path, the same
file's `AdjudicatorRepinAcceptanceTest` builds two genuinely different
packaged artifacts — a `git worktree` at a pre-#65 commit plus the current
tree — and asserts that first init pins normally, a same-binary rerun is a
no-op on the pin, a different-binary rerun exits non-zero with
`adjudicator pin mismatch` and leaves the pin unchanged, and
`migrate --upgrade` re-pins deliberately.

The gap #65 closed: `init` reruns used to bypass this state machine
entirely — `init_workspace()` always called `apply_plan()`, which
unconditionally rewrote `gate_hashes["@adjudicator"]` to whatever binary was
running it, with no comparison and no flag. A rerun under the **same**
binary that was already pinned was a genuine no-op on this field, and still
is; a rerun under a **different** content hash silently re-pinned, exiting
`0` with `installation: current` and no signal. Now `init_workspace()`
compares the running executable's identity against the recorded pin before
applying, reports the `CONFLICT` state above when they differ, and preserves
the existing pin; deliberate re-pinning goes through `migrate
--upgrade`/`--force`, the same explicit path managed-file drift already
uses (chainlink #65).

The gap #68 closed: #65 froze only the trust pin. On that same conflict path
`apply_plan()` still wrote `installed_product_version`/
`installed_schema_versions` from the currently running (refused) binary and
applied every `"upgrade"`-outcome managed file rendered from that binary's
registry — so the pin was preserved while the workspace's content and
version claims could silently move ahead of it, a mixed-provenance install
the manifest did not surface. Now the conflict path passes the *recorded*
versions through (mirroring how `adjudicator_record` is already passed) and
refuses to write any `"upgrade"`-outcome content, while still installing a
genuinely new `"create"` file. `migrate --upgrade` — not a bare `init`
rerun — is the one explicit action that applies the refused binary's content
and version and re-pins the adjudicator (chainlink #68).

## 6. Known gaps, seeded for future misuse-case review

Findings already surfaced by real use of this flow (the #52 pilot, its
independent review, and review of an earlier draft of this document),
kept here so error-case work starts from what's already known:

- **#65** (closed) — `init` rerun no longer silently re-pins
  `gate_integrity[@adjudicator]` to whatever binary invokes it. When the
  running executable's content hash differs from the recorded one,
  `init_workspace()` reports an `adjudicator pin mismatch` conflict, exits
  non-zero, and leaves the pin byte-for-byte untouched; first init and a
  same-binary rerun are unchanged. Deliberate re-pinning goes through the
  explicit `migrate --upgrade`/`--force` path, as with managed-file drift.
  Covered by `tests/test_ligature_install.py` (mocked identities) and
  `tests/test_zipapp_out_of_checkout.py`'s `AdjudicatorRepinAcceptanceTest`
  (two genuinely different packaged builds). See §5.
- **#68** (closed) — an adjudicator conflict freezes the whole install, not
  just the pin. `init_workspace()`'s conflict path passes the previously
  recorded `installed_product_version`/`installed_schema_versions` through
  instead of the refused binary's, and refuses to write any managed-file
  `"upgrade"`-outcome content rendered from that binary; a genuinely new
  `"create"` file still installs. `migrate --upgrade` remains the one
  explicit action that applies the new content/version and re-pins.
  Covered by `tests/test_ligature_install.py`'s
  `AdjudicatorConflictFreezesInstallTest` (mocked renderer and version,
  plus the `create`-still-installs boundary). The pre-#65 vs current
  builds constructed in `AdjudicatorRepinAcceptanceTest` do not differ in
  managed-file content (both render from unchanged templates), so no
  end-to-end case was added there. See §5.
- **#66** (closed) — `gate g14`'s `load_manifests` no longer globs every
  `ci/manifest/*.json` as a work-package manifest: it now discriminates on
  shape (`work_package`/`definition_of_done` top-level keys) before
  work-package schema validation, so `ligature init`'s own
  `ci/manifest/installation.json` is skipped rather than reported
  schema-invalid (severity `high`). A genuinely malformed work-package
  manifest still fails closed, including one that has lost `schema` — the
  key `installation.json` also lacks. Confirmed on the #52 pilot: `gate
  g14` now exits 0 on the closing `semver-core` cluster with
  `installation.json` in place. Originally documented as finding F1 in the
  pilot's `docs/limitations.md`.
- **#72** (closed) — `status --json` applied the same misreading #66 fixed
  in `gate g14`: `project_state._discover_artifact_files` globbed every
  `ci/manifest/*.json` as a work-package manifest, so `ligature init`'s own
  `ci/manifest/installation.json` surfaced as a `work-package` artifact with
  lifecycle `invalid`, contradicting the same document's
  `installation_manifest.state: current` (and `doctor`'s
  `installation: current`) after every successful `init --mode port`.
  `status` now reuses `gate_g14.looks_like_work_package_manifest` so the two
  walks cannot drift apart on what a work-package manifest is. Unparseable
  files stay in the discovery set and are still reported honestly as invalid
  work-packages; a schema-invalid work-package manifest is still reported as
  `work-package`/`invalid`. Covered by regression tests in
  `tests/test_project_state.py` and an end-to-end assertion in
  `tests/test_zipapp_out_of_checkout.py`.
- **#73** (closed) — the project-descriptor schema 1.0 had no
  `closure_kind` field, so the intended closure_kind could not be declared
  in the tool's own input before any code exists (the date-creusot pilot's
  four probe shapes were all rejected, and `init` had no switch), and an
  invalid descriptor was rejected with no actionable diagnostic: `check`
  reported `conditions: [invalid_input]` next to an empty findings list
  and a null `next_action`, and `status`'s gate integrity claimed "no
  project descriptor present" while the descriptor file sat right there.
  The descriptor schema gains an optional top-level `closure_kind`
  (`deductive` | `bounded` — the vocabulary #85 later extended with
  `partial`) recording intent only — per-cluster closure
  profiles remain authoritative at Stage 8C — which `status --json` reads
  back as `descriptor.closure_kind`. An invalid descriptor now produces a
  `P0` finding naming the offending property with its JSON path and the
  permitted alternatives, a `human-decision` `next_action` recommending
  the fix, and a gate-integrity detail of "project descriptor is present
  but invalid: …". Covered by regression tests in
  `tests/test_project_state.py`, `tests/test_project_descriptor_schema.py`,
  and `tests/test_pipeline.py`, plus end-to-end assertions in
  `tests/test_zipapp_out_of_checkout.py`. See §4.
- **#64** (closed) — release artifacts now honestly record
  `source_dirty`/`working_tree_diff_hash` rather than mislabeling a dirty
  build clean; relevant here because §5's PINNED state's *meaning*
  depends on `source_commit` being trustworthy provenance, which #64 made
  true — and #65 (closed) made the pin *mechanism* enforce that on the
  `init` path too, not only on read.
- **#67** (closed) — the Stage P0 descriptor-placeholder gap. `check`/
  `status` now report a `P0` finding (severity `high`, authority
  `human-decision-pending`) while the descriptor still holds the shipped
  example values — `review.reviewer`, and `port_source.repository` for
  `mode: port`; `verifier_policy.default` only as part of a fully untouched
  descriptor, so a coincidental `creusot` choice is never flagged alone.
  `check next` recommends editing the descriptor rather than a downstream
  refresh. A genuinely edited descriptor is not flagged. See §4.
- **#69** (closed) — Boundary G2+'s concept resolver did not skip
  `_`-prefixed directories, unlike the witness validator
  (`validate_witness.py`'s `part.startswith("_")` skip), so a witness spec
  and a boundary contract naming the same concept collided ambiguously at
  Stage 4 — **only when such a witness actually exists**; the #52 pilot
  avoided the collision by witnessing a different concept
  (`VersionOrder.compare` rather than `SemVer`), so this was a real but
  conditional gap, not one every Mode P project hits. G2+ now skips those
  directories via `project_descriptor.is_underscore_artifact_path` — the
  same predicate the witness/G18/pilot-cluster resolvers now share, so the
  convention cannot drift apart across validators again. A genuinely
  ambiguous pair of concept specs outside those directories still reports
  the ambiguity: the candidate set was narrowed, not the check disabled.
  Documented in `docs/limitations.md` (F2).
- **#70** (closed) — concept-spec schema conflict across tools. G2+'s
  `constraints[].id` and `gate g18`'s `queries[].witness_required` are
  proposed concept-to-code extensions, already decided
  (`docs/concept-to-code-modifications.md` gaps #5/#6, chainlink #33/#40)
  but not yet applied upstream, while `report pilot-cluster` validated
  against the unmodified vendored schema, which rejected both fields —
  no single concept spec could satisfy all three tools at Stage 3/4.
  `select_pilot_cluster.py` now validates against a copy of the live
  vendored schema extended in memory with both already-decided fields
  (`load_extended_concept_spec_schema()`), each pulled from its own
  regression-tested proposed-patch artifact so the local copy can't
  drift from what's actually proposed. `constraint.id` is accepted as
  optional there, deliberately diverging from #40's own "required"
  decision, since requiring it today would reject every spec that
  hasn't done the backfill #40 describes — a regression, not the fix
  this asked for. `vendor/concept-to-code` remains untouched either
  way. Originally documented as finding F3 in `docs/limitations.md`.
- **Not a gap: `select-pilot-cluster`'s rubric correctly excludes any
  bounded-only (Kani) cluster.** `plan.md` §14 states this explicitly —
  "deductive-closure value... Must be **> 0** to be eligible at all...
  It is 0 whenever... its sole verifier is `kani`" — this is the
  original, deliberate spec for the pilot-selection rubric (chainlink
  #4/#50), not an implementation artifact. A real, honestly-closed
  Stage 8C cluster with only bounded (Kani) closure — like the #52
  pilot's own `semver-core` — is genuinely, correctly `eligible: False`
  for `report pilot-cluster`: the pilot-selection role was always
  designed to pick the pipeline's *strongest* demonstrable claim
  (deductive closure) first, not any honest closure. `#50` stays
  correctly blocked on this specifically — it needs a real project with
  a genuinely deductive-closure (Creusot/Verus) cluster, separate,
  unstarted work, not a rubric fix. Originally documented as finding F4
  in `docs/limitations.md`; no chainlink issue filed, since nothing
  here is a defect to track.

- **#175** (implemented; operator closes the issue) — `migrate --upgrade`'s audit reported a successful
  managed-file upgrade but named only pre-existing policy drift, leaving
  an operator who read only `migrate --json` blind to user-authored
  content the newer release already rejects: a descriptor invalid under
  the #133 disjoint write-set glob rule, existing work-package manifests
  invalid under the #173 harness-naming break, and pre-#105 concept specs
  missing their required review block. The audit now validates those
  three surfaces after the write and puts the findings in
  `required_human_action` (with `ligature check --json` named as the
  consolidated surface). It also distinguishes `files_written` from the
  ownership-manifest record diff, so the user-owned descriptor's
  record-only re-base reads as `file_written: false` rather than as a
  tenth edited file. Exit 1 with `result: current` is the documented
  fail-closed signal, not a failed write; `docs/exit-code-contract.md`
  records it.

Nine items above (seven closed, #175 implemented and awaiting
operator closure, one resolved as "working as designed");
none of the open ones blocks a Mode P project from *genuinely* reaching
Stage 8C closure — they're either fixed, or (F4) correctly-behaving code
against a real, separate scope gap (`#50` needing a deductive-closure
project) that isn't this rubric's own fault. They're listed here
because each is a concrete instance of the question this document exists
to make routine:
*does this command's behavior match where the state machine says it
should sit* — and each one is a case where it didn't, quietly, until
someone actually ran the sequence for real.
