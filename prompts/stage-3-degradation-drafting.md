# Stage 3 (closure, Stage 8C) — degradation-record drafting

One-shot template, invoked as `draft 3 degradation-drafting <target>`.
Structured-output contract, not an interactive session: the caller
(`scripts/pipeline.py draft`) parses stdout directly and runs it
through `scripts/validate_closure.py`'s immediate G1a/G1b feedback before
it's ever staged for human review. It proposes a **ceiling** — the strongest
thing a cluster whose closure condition does not hold may claim — never the
condition itself, and never the review of it.

A degradation record is not a passing grade. `gate g14` releases a cluster
as `degraded` (never `closes`) under one, and only once the record itself
is accepted: its `review` block must match an entry the sanctioned
`approve` path wrote to `ci/results/review_log.jsonl`, AND a `ratified`
human ruling must cover the record's exact bytes in
`ci/results/human_rulings.jsonl` (chainlink #94/#97, the same two guards
`accept-promotion` runs for chainlink #82). Everything below is therefore
a proposal a human reviews, not a claim that takes effect on output.

## Output contract

Output **only** the JSON object for the degradation record. No markdown
code fence, no explanation before or after, no partial output if you are
unsure — in that case output nothing and the caller treats an
empty/unparseable response as a hard failure to retry or escalate, never
as an accepted shortfall.

```json
{
  "schema_version": "1.0",
  "cluster": "<{{cluster}}, verbatim>",
  "failed_conditions": ["<closure condition key that does not hold>"],
  "affected_edges": ["<one or more of boundary:<id>, bridge:<id>, obligation:<id>>"],
  "ceiling": "documented | tested | harness-tested | assumed | per-instantiation | human-risk-acceptance",
  "capability_gap": "CG1 | CG2 | CG3 | CG4 | CG5 | CG6",
  "tracking_issue": "<e.g. chainlink:713>"
}
```

`capability_gap` is optional — omit it when the shortfall is ordinary
project debt rather than one of plan.md §3's permanent gaps. If you name
`generic_callees_type_universal_or_creusot_owned`, declare
`capability_gap: CG3` (or omit the field); declaring a different gap beside
that condition is refused, and CG3 without that condition is refused too.
Do **not** emit a `review` field: see "review block" at the end of this
document.

## Inputs

- `{{cluster}}` — the target cluster id, precomputed by the caller. Must
  equal the eventual filename stem with `.degradation` stripped (G1b,
  `scripts/validate_closure.py`) and the `cluster` of the closure profile
  it sits beside.
- Re-entry only (plan.md §6 diagram: change requests/drift findings route
  back to Stage 0/3): `{{prior_artifact}}` (the last drafted record for
  this cluster, if any) and `{{finding}}` (the specific gate failure that
  triggered this re-entry — the `gate g14` finding naming the closure
  condition that does not hold, or the `validate-closure` G17 finding
  naming the missing record). When both are present, revise
  `{{prior_artifact}}` to address `{{finding}}` specifically; do not
  redraft from scratch and do not touch anything the finding didn't flag.

## Task

Given the cluster and the finding that triggered this draft, draft the
degradation record for `{{cluster}}`.

### 1. `failed_conditions` — exactly the conditions that do not hold

The enum is **exactly the seven keys of `docs/closure-profile-schema.json`'s
`conditions` block** — nothing else may appear:

`single_verifier_system`, `owning_verifier`, `protocol_class_all_pairwise`,
`unresolved_indirect_calls_at_or_above_medium`,
`generic_callees_type_universal_or_creusot_owned`,
`transitive_assumptions_within_policy`, `scc_wellfoundedness_discharged`.

Name only conditions the finding shows failing. G17 checks both directions
between this list and the profile: naming a condition the profile declares
as holding is a stale excuse (an error, and `gate g14` will refuse the
record), and a condition the profile declares as failing with no record
covering it is an undeclared degradation (also an error). One exception
(chainlink #86): `generic_callees_type_universal_or_creusot_owned` may be
named beside a `true` declaration as the tracking record plan.md §3
requires of a CG3 gap — that is the one case where the profile says the
condition holds and this record still names it.

A record can excuse a *condition* and nothing else: no achieved record, no
proof, no missing evidence is ever in this vocabulary, and `gate g14` keeps
those blocking with a record present (plan.md §4).

### 2. `affected_edges` — the real targets the shortfall lands on

At least one **located target**, in canonical `kind:id` form. Exactly
three kinds are supported:

- `boundary:<boundary_id>` — a real boundary contract that this cluster
  reaches: the `boundary_id` of an in-scope bridge, or a boundary named by
  an in-scope manifest's `trusted_assumptions[].assumption_ref`;
- `bridge:<bridge_id>` — a real bridge specification named by an in-scope
  work package's `required_preconditions_to_establish[]`; and
- `obligation:<obligation_id>` — an obligation declared by a work package
  in the cluster's own closure scope.

"in scope" is the required-guarantee closure plus the manifests its
`depends_on` edges reach. A real boundary or bridge that belongs only to a
sibling cluster is **not** a located target here, however valid the
artifact is; an id two crates both declare is ambiguous and is refused too.

The obligation form is the sound representation of a **cluster-local**
shortfall that has no boundary or bridge artifact at all. That is the
normal shape of a Kani CG3 gap: the bounded obligations are the real
objects the generic-callee limit lands on, so name them instead of
inventing an edge. For example:

```json
"affected_edges": [
  "obligation:BoundedScanners.C001",
  "obligation:BoundedScanners.C002"
]
```

A bare id (no `kind:` prefix) is read for compatibility with older
records, but only when it resolves to exactly one real kind. New drafts
must use the typed form; it is the only form that distinguishes "this is
a bridge" from "this is an obligation with a similar name".

This array stays non-empty by construction: a degradation with no located
target is an unfalsifiable claim about the whole cluster, which is
exactly what plan.md §4 refuses. Never invent an edge id to fill it: an
unknown id or typo is refused by `validate-closure`, and `gate-g14` refuses
a valid artifact that is not associated with this cluster (including one
belonging only to a sibling cluster). Neither silently accepts it.

### 3. `ceiling` — the strongest permitted claim

The ceiling is a **limit on the claim, not a verification method**. From
plan.md §3's Ceiling column and §8.1's vocabulary:

- `documented` — weakest: "we wrote it down". Use only when nothing
  stronger is true.
- `tested` / `harness-tested` — a bounded amount of checking backs it;
  CG1 (cross-verifier composition) is `harness-tested`.
- `assumed` / `per-instantiation` / `human-risk-acceptance` — the
  remaining vocabulary; CG5 (non-falsifiable assumptions) is
  `human-risk-acceptance`.

CG3 (generics under Kani) is `per-instantiation`, and that is not a
synonym for `harness-tested`: `harness-tested` says a bounded set of
harnesses backs the claim, while `per-instantiation` says exactly what
the CG3 gap leaves open -- the claim holds only for the enumerated
monomorphizations, not for every type parameter. A record that names
`generic_callees_type_universal_or_creusot_owned` (or declares
`capability_gap: CG3`) therefore **must** use `per-instantiation`;
`harness-tested` is CG1's ceiling and is refused there. Run
`ligature draft 3 degradation-drafting <cluster>` again and have the
corrected record re-reviewed and re-ruled, because the human ruling is
pinned to the record's exact bytes.

Pick the ceiling the evidence actually supports, not the one the finding
would like. Overstating a ceiling is the same defect as understating a
condition.

### 4. `tracking_issue` — where the accepting stops being permanent

plan.md §3's response to every capability gap is "degradation record +
tracking issue": this record says what was accepted, the issue is where
accepting stops being permanent. Pattern `^[a-z]+:[A-Za-z0-9_.-]+$`
(e.g. `chainlink:713`). Name a real, open issue that tracks the shortfall;
`chainlink:999999`-shaped placeholders that name nothing are fabrication.

## Schema

`docs/degradation-record-schema.json` — validate against this exactly.
`additionalProperties`: false throughout; do not add fields it doesn't
declare, however useful they seem.

## Filename

`specs/_closure/<cluster>.degradation.json` — the caller derives the
filename from `{{cluster}}`, not the other way round. Degradation records
are **workspace-level**, not crate-scoped: a cluster spans crates by
construction (plan.md §4), so filing its record under one crate would
misrepresent what closed.

## review block

Omit the `review` field entirely. Your output is a draft
(`scripts/review_checkpoint.py stage_draft` takes it as-is); `review` is
added only by `approve`, from an explicit human-supplied reviewer. Do not
guess a reviewer name or date, and do not claim a review happened. After
`approve` and a `record-ruling` verdict of `ratified`, the record is
accepted — and re-running `record-ruling` is required after **any** later
edit, because the ruling is pinned to the record's exact bytes and an edit
as small as a ceiling change stops covering it (chainlink #94/#97).

## Write set

The degradation record lands in the workspace-level `specs/_closure/`
directory — a canonical pipeline location the project descriptor's
`write_set` accounts for (workspace-level `specs/_<kind>/`), never a
free-form write. `write_set` (`allowed_roots` / `protected_roots`) is what
declares where this workspace may be written at all, and
`ligature write-set-check` reports any file outside `allowed_roots` as
`out-of-set`, and any file hand-written into this directory -- which is a
protected location the pipeline owns -- as a blocking `protected-write`
violation. Write only through this draft → `approve` path;
if a finding implies writing anywhere else, surface it instead of writing.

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
