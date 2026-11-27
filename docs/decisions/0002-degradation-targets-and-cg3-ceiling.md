# Decision record 0002: degradation targets are typed real artifacts; CG3's ceiling is per-instantiation

- **Status:** Accepted
- **Date:** 2026-11-27
- **Issue:** chainlink #253 (pilot evidence: full-ligature-port-workspace #225/#221, Ligature 1.6.6)
- **Policy:** [`docs/release-process.md`](../release-process.md) §3, decision 0001

## Context

`docs/degradation-record-schema.json` and the Stage 3 drafting prompt described
`affected_edges` as real `boundary_id` or `bridge_id` values, but the schema
accepted any non-empty string and no consumer cross-referenced it. The TinyXML2
Kani cluster has a local CG3 generic-callee gap and **no** boundary or bridge
artifact; its reviewed record named the five real obligations
`BoundedScanners.C001..C005` and used `ceiling: harness-tested`. `validate-closure`
and `gate g14` accepted that record, not because obligations are a supported
target or `harness-tested` a supported CG3 ceiling, but because nothing checked
either question. The pilot also showed a record can name an invented edge with no
finding at all.

Two different semantics were conflated:

- a **located target** (`affected_edges`) is a real object the shortfall lands
  on; an obligation is a real object when a cluster-local gap has no boundary or
  bridge; and
- a **ceiling** is a limit on the claim. CG3's limit is `per-instantiation`
  (the claim holds only for enumerated monomorphizations), while
  `harness-tested` is CG1's evidence-method ceiling and does not state that
  limit. They are not synonyms.

## Decision

1. `affected_edges` entries are located targets of exactly three kinds:
   - `boundary:<boundary_id>` — a real boundary contract;
   - `bridge:<bridge_id>` — a real bridge specification; and
   - `obligation:<obligation_id>` — an obligation declared by a work-package
     manifest in the cluster's own closure scope.

   The typed form is canonical. A bare id remains accepted for compatibility
   only when exactly one kind owns it; an ambiguous bare id, unknown id,
   wrong-kind typed id, or unknown `kind:` prefix is refused.
2. The schema keeps the structural contract: known kind prefixes, no
   whitespace, non-empty id. It does not claim to cross-reference artifacts.
   `scripts/validate_closure.py` checks every record against real workspace
   artifacts, and `gate-g14` re-checks against the stricter cluster-scoped set
   (valid boundary/bridge lookups and this closure's own obligations). A target
   defect is untagged and drops the accepted record, so no `failed_conditions`
   vocabulary can excuse it.
3. Obligations are the sound representation of a **cluster-local** shortfall
   with no boundary or bridge. The record must never invent an edge to satisfy
   the non-empty array.
4. A record that names
   `generic_callees_type_universal_or_creusot_owned` or declares
   `capability_gap: CG3` must use `ceiling: per-instantiation`, and a non-CG3
   record may not use `per-instantiation`. A contradictory `capability_gap` is
   refused.
5. Human review and the hash-pinned ruling are unchanged. Any correction to a
   record changes its bytes, so it must be re-reviewed and re-ruled.

## Amendment (chainlink #254)

Decision 2's "stricter cluster-scoped set" needed to apply to boundaries and
bridges, not only obligations. The gate now derives their eligibility from the
cluster's actual cross-references over its required-guarantee closure and
`depends_on`-reached scope: a `bridge:` target must be named by an in-scope
work package's `required_preconditions_to_establish[]`, and a `boundary:`
target must be that bridge's `boundary_id` or an in-scope manifest's
`trusted_assumptions[].assumption_ref.boundary_id`. A valid artifact owned only
by a sibling cluster is therefore refused, as is an id two crates both declare
(ambiguous, so it cannot identify one artifact). Legitimate local and
dependency-reached targets, including legacy bare ids that resolve uniquely,
still release. `validate-closure` remains the structural workspace-wide check;
only the release gate computes the closure and can decide association. The
same association rule applies when G14 is invoked without a project descriptor:
the structural index may establish that a real artifact exists, but it never
makes a sibling-only target eligible (chainlink #255).

## Compatibility and migration

- Every previously valid **real** target keeps working: bare boundary and
  bridge ids still resolve, and bare obligation ids now resolve where they
  previously happened to pass. No record needs a mechanical rewrite to remain
  valid.
- A record that named an invented or wrong-kind id, or a CG3 gap with
  `harness-tested`, now fails closed. That is a severity escalation and is
  therefore recorded under `### Changed (behavior)` in the changelog.
- Migration for a refused record:
  1. run `ligature validate-closure` and read the named target/ceiling finding;
  2. replace the target with `boundary:`, `bridge:` or `obligation:` naming a
     real artifact (for a cluster-local CG3 gap, the obligations in the
     cluster's work packages);
  3. set `ceiling: per-instantiation` for CG3;
  4. re-stage the draft, `approve` it, and `record-ruling` again because the
     previous ruling covers the old bytes.
- The TinyXML2 disposable fixture is **not** migrated by this decision and is
  **not** an approval; the real Phase 3 hold remains in force.

## Rejected alternatives

- **Keep arbitrary strings and warn.** Rejected: `affected_edges` is what makes
  the claim located. A warning leaves an invented edge releasable.
- **Require a boundary/bridge always.** Rejected: it forces a cluster-local CG3
  gap either to invent an edge or to remain unreleasable, exactly the pilot's
  representation gap.
- **Treat `harness-tested` as a synonym for `per-instantiation`.** Rejected: it
  loses the specific CG3 limit and reuses CG1's ceiling for a different gap.
- **Make obligations global instead of cluster-scoped.** Rejected: an obligation
  in a sibling cluster would locate a shortfall this cluster does not own.

## Consequences

- The drafting prompt, schema descriptions, validators, G14 report, and plan §4
  now state one contract.
- G14's JSON `degradation` object reports the record's `affected_edges`
  verbatim, so an operator can see what the human actually ratified.
- New records should use the typed form even though bare legacy ids remain
  accepted.
- Future artifact kinds need an explicit target-kind addition here; they must
  not be smuggled in through a bare id.
