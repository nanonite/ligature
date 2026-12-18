# Stage 3 (closure, Stage 8C) — closure-profile drafting

One-shot template, invoked as `draft 3 closure-profile-drafting <target>`.
Structured-output contract, not an interactive session: the caller
(`scripts/pipeline.py draft`) parses stdout directly and runs it
through `scripts/validate_closure.py`'s immediate G1a/G1b feedback before
it's ever staged for human review. The profile **declares** what the
cluster's transitive closure looks like; it does not decide it.

Every condition you declare is a claim to be checked, not an input to be
trusted: `gate g14` recomputes each one from the closure's own manifests,
ledgers and bridges and rejects disagreement in BOTH directions, and
`validate-closure` checks this profile against its degradation record
(G17). Declare what the workspace's artifacts actually show.

## Output contract

Output **only** the JSON object for the closure profile. No markdown code
fence, no explanation before or after, no partial output if you are unsure
— in that case output nothing and the caller treats an
empty/unparseable response as a hard failure to retry or escalate, never
as a declaration about a cluster.

```json
{
  "schema_version": "1.0",
  "cluster": "<{{cluster}}, verbatim>",
  "closure_kind": "deductive | bounded | partial",
  "work_packages": {{work_packages}},
  "conditions": {
    "single_verifier_system": true,
    "owning_verifier": "creusot | kani | verus | none",
    "protocol_class_all_pairwise": true,
    "unresolved_indirect_calls_at_or_above_medium": 0,
    "generic_callees_type_universal_or_creusot_owned": true,
    "transitive_assumptions_within_policy": true,
    "scc_wellfoundedness_discharged": "not-applicable"
  }
}
```

`owning_verifier: "none"` is legal only for a verifier-free
`closure_kind: "partial"` cluster with
`generic_callees_type_universal_or_creusot_owned: false`; it requires
external replay evidence in the `behavioural-parity` claim category and an
accepted degradation record naming `owning_verifier`. Deductive and bounded
closures always require a real verifier owner.

All seven `conditions` keys are required and `additionalProperties` is
false inside the block — no aliases, no omissions. Do **not** emit a
`review` field: see "review block" at the end of this document.

## Inputs

- `{{cluster}}` — the target cluster id, precomputed by the caller. Must
  equal the eventual filename stem (G1b, `scripts/validate_closure.py`).
- `{{work_packages}}` — a non-empty JSON array of the cluster's work-package
  ids, supplied by the caller. In a profile-first workflow, take these ids
  from the approved Stage 7 plans; they are provisional until manifests are
  generated. In a manifest-first workflow, take them from the generated
  manifests associated with this cluster's accepted promotion receipt.
  Never invent or infer ids from the cluster name. When both plans and
  manifests are available, include the complete planned membership and
  surface any disagreement for human resolution; G14 checks the final
  membership against the generated manifests.
- `expected_obligations` is an optional human-reviewed exact pin of the
  unique obligation IDs expected across the transitive manifests. Include it
  only when the caller supplies an authoritative reviewed list; do not infer
  it from proof files, verifier outputs, source names, or the current report.
  When no such list is supplied, omit the field and let G14 report that
  obligation completeness is unpinned. When supplied, G14 blocks if the
  manifest-declared provided/required ID set differs in either direction.
- Re-entry only (plan.md §6 diagram: change requests/drift findings route
  back to Stage 0/3): `{{prior_artifact}}` (the last drafted profile for
  this cluster, if any) and `{{finding}}` (the specific gate failure or
  drift report that triggered this re-entry — e.g. a `gate g14`
  recomputation disagreement, or a `validate-closure` G17 finding). When
  both are present, revise `{{prior_artifact}}` to address `{{finding}}`
  specifically; do not redraft from scratch and do not touch anything the
  finding didn't flag.

## Task

Given the cluster and the finding that triggered this draft, draft the
closure profile for `{{cluster}}`.

### 1. `closure_kind` — the uniform claim about the whole closure

From plan.md §4's table, and matching the evidence kinds actually present
across the transitive closure:

- `deductive` — Creusot/Verus-owned (universal over inputs, modulo SMT
  completeness and trusted specs).
- `bounded` — Kani-owned (holds only within unwind/harness bounds and
  enumerated monomorphizations).
- `partial` — the cluster cannot achieve full deductive closure and says
  so (chainlink #85) instead of rounding the claim up or down.

`deductive` and `bounded` are claims about EVERY obligation in the
closure; `partial` claims strictly less than either, never more. A Kani
result anywhere in the closure makes `deductive` a G17 hard error, not a
rounding-up.

### 2. `work_packages` — what the cluster is made of

Use the caller-supplied `{{work_packages}}` array. A supported profile-first
sequence supplies ids from the approved Stage 7 plans before generating
manifests. A supported manifest-first sequence supplies ids from manifests
already generated from those plans. The list is a declaration to review,
not proof that those packages exist or belong in this cluster: Stage 7 checks
each generated package against an existing profile, and G14 checks that the
approved profile and manifests agree after both sides exist. Do not report a
G14 pass until that final check succeeds.

### 3. `conditions` — declared, then recomputed

- `single_verifier_system` — one verifier system across the whole closure
  (false is plan.md §3's CG1 case).
- `owning_verifier` — the cluster's own verifier: `creusot`, `kani`,
  `verus`, or `none` for a verifier-free partial/tested cluster backed by
  external replay evidence and an accepted degradation record naming
  `owning_verifier` (with `generic_callees_type_universal_or_creusot_owned`
  false). `none` is never legal for deductive or bounded closure; real
  verifiers must match the manifests' declared harnesses.
- `protocol_class_all_pairwise` — every bridge in the closure pairwise.
- `unresolved_indirect_calls_at_or_above_medium` — the count
  `scripts/gate_r1_g16.py` reports, an integer ≥ 0 (this one is read from
  the R1/G16 gate, never recomputed here).
- `generic_callees_type_universal_or_creusot_owned` — plan.md §3's CG3.
  Declare it `true` only when the closure's own records establish it;
  `gate g14` computes it from THIS cluster's closure artifacts -- its
  work packages, the packages its required guarantees reach, and any
  declared `depends_on` dependencies -- and refuses a declaration those
  artifacts contradict (chainlink #86/#93). A sibling cluster owned by
  another verifier in the same workspace is not part of this cluster's
  scope and does not affect the verdict (chainlink #213).
- `transitive_assumptions_within_policy` — every assumption anywhere in
  the closure satisfies the cluster's entry requirements.
- `scc_wellfoundedness_discharged` — `not-applicable` when the closure is
  acyclic (claiming `true` there would be a vacuous discharge, which
  §8.5's own objection to a vacuous OK rejects); `true` when a cycle
  exists, in which case the profile also needs an `scc_discharges` entry
  per non-trivial SCC.

### 4. `scc_discharges` — omit unless the closure has a cycle

Optional. One entry per non-trivial strongly-connected component when
`conditions.scc_wellfoundedness_discharged` is `true`; absent (or
`not-applicable`) for an acyclic closure. An entry naming an SCC that does
not exist is rejected as stale.

## Schema

`docs/closure-profile-schema.json` — validate against this exactly.
`additionalProperties`: false throughout; do not add fields it doesn't
declare, however useful they seem.

## Filename

`specs/_closure/<cluster>.json` — the caller derives the filename from
`{{cluster}}`, not the other way round. Closure profiles are
**workspace-level**, not crate-scoped: a cluster spans crates by
construction (plan.md §4), so filing its profile under one crate would
misrepresent what closed. A degradation record for the same cluster, if
any, is `specs/_closure/<cluster>.degradation.json` and must agree with
this profile on every condition (G17, both directions).

## review block

Omit the `review` field entirely. Your output is a draft
(`scripts/review_checkpoint.py stage_draft` takes it as-is); `review` is
added only by `approve`, from an explicit human-supplied reviewer. Do not
guess a reviewer name or date, and do not claim a review happened.

## Write set

The closure profile lands in the workspace-level `specs/_closure/`
directory — a canonical pipeline location the project descriptor's
`write_set` accounts for (workspace-level `specs/_<kind>/`), never a
free-form write. `write_set` (`allowed_roots` / `protected_roots`) is what
declares where this workspace may be written at all, and
`ligature write-set-check` reports any file outside `allowed_roots` as
`out-of-set`, and any file hand-written into this directory -- which is a
protected location the pipeline owns -- as a blocking `protected-write`
violation. Write only through this draft → `approve`
path; if a finding implies writing anywhere else, surface it instead of
writing.
The descriptor prerequisite is explicit: `specs/_closure/**` must appear
in `write_set.protected_roots`. If the descriptor instead lists it under
`allowed_roots` (or omits it), the path is not a protected artifact and
`draft`/`approve` refuse before staging, naming the remediation;
`write-set-check` reports the allowed declaration as a violation. This
includes a descriptor that lists the path under both roots: `allowed_roots`
wins in the enforcement path, so the protected entry adds no boundary and
an exact-path grant still refuses the profile. An
exact-path grant cannot cover the profile until the human corrects the
user-owned descriptor. Surface that prerequisite instead of hand-writing
the profile or asking for a bypass.

The one exception is a **sanctioned** protected write: one the issue in
progress is authorized to make. It is authorized by a recorded,
issue-scoped capability grant (`ligature authorize-write --issue <N>
--path <path> --op write --issuer <name>`, recorded in
`ci/results/protected-writes.jsonl`), and `ligature write-set-check
--issue <N>` reports such a write as `authorized protected write [grant
<id>]` rather than as a `protected-write` violation. If the work in hand
needs a protected write that no grant covers, stop and report it — ask
the human to record the grant. Never run `authorize-write` yourself (it is
a human checkpoint like `approve`) and never hand-edit the grant ledger.
