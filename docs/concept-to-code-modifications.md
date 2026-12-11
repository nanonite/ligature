# concept-to-code: modifications requested for the reliance-graph pipeline

Tracked as chainlink issue #3 in this workspace. `vendor/concept-to-code` is a
read-only submodule pin — nothing in this list has been applied there. This
is the change request to hand to the concept-to-code repo owner.

## Context

concept-to-code already implements this pipeline's layer 1 (concepts) and
layer 2 (intra-concept contracts): Step A (concept + co-analysis JSON), Step
B (`emit_stubs.py`), Step C (verifier round-trip). The reliance-graph
pipeline is a new layer 3 that sits above it — cross-concept interaction (I),
realized calls (C), and contractual reliance (O) — and needs concept-to-code
to expose a few things it currently doesn't, or confirms a few things it
already does correctly.

## What's already compatible — no change needed

- **`cluster` (required, top-level, `schemas/spec.schema.json`)** — already
  domain-agnostic (`parsing`, `data-model`, `numeric-kernel` are the
  documented examples). This is directly reusable as the grouping key for
  closure profiles and work-package manifests.
- **`verifier` (required, top-level)** — already per-concept. Directly
  reusable for `closure_kind` / cross-verifier-composition detection
  (CG1 in the reliance-graph plan).
- **`depends_on: [{crate, concept, reason}]`** — already a generic,
  declarative semantic-dependency field, consumed today by
  `spec_workspace.py discover/impact/graph`. This is a legitimate partial
  source for the reliance graph's S-graph (candidate interaction edges) —
  see the gap below on making that consumption machine-readable.

## Gaps

### 1. Machine-readable project descriptor

Today, project shape is entirely CLI flags: `--crate-dir`,
`--contracts-crate`, `--specs-search-root`. There is no on-disk artifact a
downstream tool can read to learn "what does this project's concept-to-code
setup look like" without re-deriving it from invocation history.

The reliance-graph pipeline's Stage 0 needs exactly this — a per-project
structure descriptor is its actual external input. Request: an optional
persisted config (e.g. `concept-to-code.toml` or `.concept-to-code/project.json`
at the workspace root) that records the crate-dir / contracts-crate /
specs-search-root bindings concept-to-code is already using per crate, so
other tooling can read the same bindings without guessing. CLI flags should
keep working as overrides.

### 2. `--json` output for `spec_workspace.py discover` / `graph` / `impact`

All three commands are `print()`-only today (confirmed:
`spec_workspace.py:194,382,359`). The reliance graph's S-graph (candidate
interaction edges) wants `depends_on` edges as structured data, not scraped
text. Request: a `--json` flag matching the one `emit_stubs.py`'s sibling
tools already use elsewhere in this ecosystem, emitting the same edges
`cmd_graph`/`cmd_discover` print today as `{concept, dependencies: [{crate,
concept, link, reason}]}`.

### 3. Origin/provenance fields for ported (Mode P) concepts — recommend *not* adding

The reliance-graph plan's evidence schema (§11) wants an `origin: {repository,
commit, symbol, path, content_hash, line_hint}` per evidence record when a
concept is being ported from a non-Rust source (the C++→Rust port test
track). concept-to-code's spec JSON has no such field today.

Recommendation: **do not add this to concept-to-code.** It belongs one layer
up, in the reliance-graph pipeline's own evidence records, which reference a
concept by crate+name. Adding source-provenance metadata to the concept spec
itself would blur the S/I/C/O separation the whole design leans on — concept-
to-code should stay concept-and-contract-only. Flagging this only so the
concept-to-code maintainer doesn't independently reach for the same field in
the same place for the same reason.

### 4. No crate-naming convention needed

An earlier draft of the reliance-graph plan hardcoded a crate-name regex
(`^beast-rs-[a-z]+`). That was never a concept-to-code constraint — crate-dir
is just a path there today — and the current plan drops it in favor of the
project descriptor (gap #1) declaring each project's own convention. No
concept-to-code change follows from this.

### 5. `witness_required` marker on a query — decided: extend the schema

The new feature-witness layer (plan §16) needs a per-query marker recording
"this is a declared feature and must have a witness." The natural spot is on
the query itself, next to `pure: true`:

```json
{ "english": "...", "rust_sig": "fn load_factor(&self) -> f64",
  "pure": true, "witness_required": true }
```

But `schemas/spec.schema.json`'s `query` `$def` has `additionalProperties:
false` (confirmed by reading the schema directly), so this is a **real
schema change** on your side, not something a consuming project can bolt on
quietly the way `depends_on` was added at the top level. Two options:

1. **Add `witness_required: boolean` (optional, default `false`) to the
   `query` `$def` in concept-to-code.** Keeps the marker co-located with the
   thing it describes; `emit_stubs.py`'s query handling (`emit_stubs.py:194`)
   only reads `pure` today and wouldn't need to change.
2. **Don't touch concept-to-code — keep the marker in a pipeline-owned
   feature-declaration list** keyed by `crate::Concept::query`, the same
   pattern used for evidence origin (gap #3): reference into concept-to-code
   by name, don't extend its schema.

**Decided: option 1.** Add `witness_required: boolean` (optional, default
`false`) to the `query` `$def` in `schemas/spec.schema.json`. No code change
required in `emit_stubs.py` — its query handling only reads `pure` today
(`emit_stubs.py:194`) and the new field is inert to it. This is the concrete
request to apply in the concept-to-code repo. Tracked as chainlink issue #33
in `ligature-workspace`.

**Implementation status (chainlink #33):** not yet applied upstream — the
vendored submodule remains an unmodified read-only pin
(`vendor/concept-to-code` at `deac5cd`, `heads/main`) and nothing in this
repository edits it. The literal proposed patch — vendor's real `query`
`$def`, field for field, plus exactly this one new optional property — is
recorded as its own artifact at
`docs/concept-to-code-witness-required-schema.json`, so the extension's own
shape is regression-tested and ready the moment the upstream maintainer
applies it, without ever touching the submodule in the meantime.
`tests/test_concept_to_code_witness_required_schema.py` proves: (1) every
field in the proposed schema other than `witness_required` is pulled
verbatim from the live vendored `query` `$def` — a drift guard, not a
one-time copy, so an upstream schema change would fail this test rather than
silently invalidate the proposal; (2) `witness_required: true` and `false`
both validate; (3) omitting the field validates and its schema `default` is
`false`; (4) every non-boolean value (`"true"`, `1`, `0`, `null`, `[]`,
`{}`) is rejected; (5) `additionalProperties: false` still rejects an
unrelated field after the extension; (6) every one of the 11 real query
objects across every vendored fixture/spec `*.json` file still validates
against the extended schema unchanged — the extension is additive, proven
against real documents rather than only hand-written ones. `emit_stubs.py`
confirmed to need no change (re-read at `emit_stubs.py:192-201`: query
handling is `.get()`-based and reads only `english`, `rust_sig`, `pure` —
an unrecognized key is inert to it either way).

### 6. Stable obligation identifier on `constraint` — decided: add `id`

Found while building the boundary-artifact schema (chainlink #9/#11): checked
`schemas/spec.schema.json`'s `command` and `constraint` `$def`s directly
(both `additionalProperties: false`) and confirmed neither has an `id` or
`name` field. A constraint is identified by nothing but its `english` text
and its position in the `constraints` array. Grepped `emit_stubs.py` and
`spec_workspace.py` for any `C00N`-style id generation — none exists either.

This matters because **the reliance-graph plan references obligations by a
stable id everywhere** — `callee_guarantees: [TaskQueue.C003]` (boundary
specs, §2), `obligations: [Chain.C002]` (work-package manifests, §10),
`reliances[].obligation_id` (interaction specs, §5.1), promotion
`artifact_manifest` entries. None of that is implementable against the
current schema: there is nothing stable to put after the dot. Positional
numbering (Nth constraint = `C00N`) is available without any concept-to-code
change but is exactly the kind of fragility this plan works hard to avoid
elsewhere (`spec_workspace.py check`'s drift detection, gate-implementation
hashing, the whole `additionalProperties: false` discipline) — reordering
constraints with zero semantic change would silently renumber every
downstream reference.

Narrower than it first looked: `query` and `command` already have a de
facto stable identifier — their `rust_sig` embeds the Rust function name
(e.g. `fn load_factor(&self) -> f64`), which is already how §16.1's witness
specs reference a query (`query: load_factor`) and is deterministic and
stable without any schema change. **`constraint` is the only one of the
three with nothing to extract** — no `rust_sig`, nothing but `english` text
and array position.

**Decided: add `id: string` (required, pattern `^C\d{3}$`) to `constraint`
in `concept-to-code`.** Author-assigned at Step A time, like every other id
in this ecosystem (`boundary_id`, `witness_id`, `promotion_id`). Stable
under reordering by construction, unlike a positional scheme. This is a real
schema change (`additionalProperties: false` on `constraint`) plus a
backfill of `id` onto every existing constraint in any project already using
concept-to-code — worth stating plainly to whoever applies it, not
minimizing. `command`/`query` need no change. Tracked as chainlink issue #40
in `ligature-workspace`.

**Implementation status (chainlink #40):** not yet applied upstream, same
posture as gap #5 — the vendored submodule remains an unmodified read-only
pin, and the literal proposed patch (vendor's real `constraint` `$def`,
field for field, plus this one new *required* property) is recorded at
`docs/concept-to-code-constraint-id-schema.json`, drift-tested against the
live vendored `$def` the same way gap #5's proposal is
(`tests/test_concept_to_code_constraint_id_schema.py`). Unlike gap #5,
`id` is required, not optional, so this proposal is honestly
backward-*in*compatible: `ExistingDocumentBackwardIncompatibilityTest`
proves every real constraint in this codebase's own vendored fixtures is
correctly *rejected* by the proposed schema today, precisely because none
of them has been backfilled yet — that's the point of stating the backfill
cost plainly above, made mechanically observable rather than left as a
sentence in this file.

**F3 (docs/limitations.md in a Mode P pilot workspace, chainlink #52):
both gaps #5 and #6 being decided-but-not-yet-upstreamed created a real
three-way conflict.** G2+ (`validate_boundary_contracts.py`) and `gate g18`
already read `constraints[].id`/`queries[].witness_required` when present,
but `scripts/select_pilot_cluster.py` validated concept specs against the
bare vendored schema, whose `additionalProperties: false` rejects both —
so no single concept spec could satisfy all three tools. Resolved
(chainlink #69's investigation) by having `select_pilot_cluster.py`
validate against a copy of the live vendored schema extended in memory
with both fields (`load_extended_concept_spec_schema()`, now owned by
`scripts/validate_concept_spec.py` — chainlink #105 moved it next to the
draft/approve validators that consume the same extended schema), pulling
each field's shape from its own proposed-patch artifact above so the local
copy can't drift from what's actually proposed. `constraint.id` is
deliberately accepted as **optional** there, diverging from this file's
own "required" decision — requiring it today would make the rubric reject
every concept spec that hasn't done the backfill gap #6 describes, which
is a regression, not the fix F3 asked for. A project may start assigning
`id`s now to get G2+'s concrete guarantee resolution instead of its
`no_ids_in_spec` fallback; nothing requires it yet. `vendor/concept-to-code`
itself remains untouched either way.

### 7. `review` block on the concept spec — decided: extend the schema, keep the human checkpoint

Found by the swisstable-verus pilot (chainlink #105): the pipeline could
`draft` a concept spec and could do nothing else with it. `draft 3
concept-to-code` staged `<crate>/specs/<snake>.json.draft`, and `approve`
refused with `no validator recognizes target` — there was no concept-spec
branch in its dispatcher and no other verb covered one. A `.draft` suffix
matches no consumer's `*.json` glob, so the spec was invisible to
everything that reads concept specs, and the failure modes that follow are
quiet rather than loud:

- G2+ could not resolve any `callee_guarantees` entry, so every
  `applies_to` check was skipped and reported `applies_to unverifiable` at
  **info** severity — the pilot measured four boundary contracts whose
  `callee_guarantee.applies_to` did not cover their own callee method
  passing G1a/G1b at draft time and **approving at exit 0**, silently,
  because the check that would have rejected them had nothing to resolve
  against;
- witness `approve` failed closed on `no concept spec under the search
  root declares concept ...`, so no witness could be promoted and G18,
  G19, G20, `generate-feature-ledger` and `generate-contact-sheet` had no
  reachable input;
- `select-pilot-cluster` saw no concepts at all.

The pilot's own diagnosis was that the gate's *absence* was the cost, not
the missing verb: a lost check is quiet, and it is quietest at the exact
moment a human signs off on something that depends on it.

**Decided: accept an optional top-level `review` object on the spec,
exactly as every other artifact schema in this pipeline defines it**
(`{reviewer: string, reviewed_at: date}`, `additionalProperties: false`,
both required, and required at the spec's top level in its **approved**
form). Two properties of that choice are deliberate:

1. **The extension, not a mechanical promotion path.** Evidence records
   are promoted without a reviewer (`promote-evidence`, #79) because they
   are non-normative. A concept spec is the vocabulary every later gate
   resolves against, so promoting one mechanically would let an
   unreviewed spec decide which `applies_to` checks run. `review` keeps
   the human checkpoint the skill's authority region already states for
   every normative artifact.
2. **`emit_stubs.py` needs no change.** It reads `spec` with `.get()`
   throughout (`emit_stubs.py:192-215` re-read: query/command/constraint
   handling reads only `english`, `rust_sig`, `pure`, `logic`, `kind`,
   `source`, `applies_to`), so an unrecognized top-level key is inert to
   it — the same finding gap #5's implementation status recorded.

Tracked as chainlink issue #105. **Implementation status:** not applied
upstream; `vendor/concept-to-code` remains an unmodified read-only pin.
`scripts/validate_concept_spec.py` extends the in-memory schema copy the
same way gaps #5/#6 are handled, and reads the block's own shape from
`docs/boundary-contract-schema.json`'s `$defs.review` rather than copying
it a third time — a review block that is one shape in one schema and a
different shape in another would leave `accept-promotion`'s provenance
check (#82) answering a question about a shape the artifact does not
carry. Because there is no upstream `$def` for a top-level property to
drift from, the drift guard here is that read: a change to this
pipeline's review-block shape reaches the concept spec too, or not at all.

### 8. Free-function operations: receiverless queries and command-only concepts — decided: extend the schema

Found by the LevelDB mixed-verifier port (port workspace #280, chainlink
#259): the shared codec/CRC helpers are module free functions, not
`&self` methods. Two independent parts of the vendored schema made that
shape inexpressible, and both were reproduced on the 1.6.7 bundle:

1. **No receiverless pure query.** `$defs.query.properties.rust_sig` is
   `^fn\s+[A-Za-z_][A-Za-z0-9_]*\s*\(&self[),]`, so a pure scalar observer
   such as `fn mask(crc: u32) -> u32` was refused with **G1a/error** and
   could only be written as a command — even though a command says
   "state change" and `mask` has neither a receiver nor state.
2. **No command-only concept.** The struct/trait conditional
   (`allOf/0/then`) requires `queries`, and `queries` has `minItems: 1`.
   A concept made only of free functions therefore had to invent a
   meaningless `&self` query; omitting `queries` failed at
   **allOf/0/then/required**, and `"queries": []` failed at `minItems`.

**Decided: apply three tightly-scoped extensions in memory**, recorded
field-for-field in `docs/concept-to-code-free-function-operations-schema.json`
and applied by `scripts/validate_concept_spec.load_extended_concept_spec_schema()`:

- `query.rust_sig` accepts a receiverless pure function beside the
  existing `&self` form. The `&self` alternative is unchanged, and
  `&mut self` remains rejected: a mutable receiver is a command, not an
  observation. `self` by value is also rejected.
- `queries` may be empty or omitted from the struct/trait conditional, so
  a command-only concept is expressible.
- A struct/trait concept must still declare at least one query **or**
  command. This keeps "no receiver observation" from silently becoming
  "no operations", which would make an empty spec look purposeful.

Query references already match by the function name embedded in
`rust_sig`, so witnesses and G18 resolve a free-function query with no
further change; the acceptance tests pin that. Command-only concepts are
also inert to `emit_stubs.py`, which iterates the query array and uses
`.get()` throughout.

Tracked as chainlink issue #259. **Implementation status:** not applied
upstream; `vendor/concept-to-code` remains an unmodified read-only pin.
The extractor half — binding module free-function calls (including
distinct owners sharing a source file via `#[path]`) to
`CS-...` callsites — now lands in `extract-c-static` 0.4.1 (chainlink #260),
with the round-four source-set and shadowing fixes in 0.4.2 (chainlink
#262).
A direct `module::function(...)` or an imported `function(...)` resolves to
the free function's own source identity (module path plus owning crate), and
it binds to the receiverless concept operation whose `rust_sig` names it.
An explicit `specs_search_root` (the descriptor's `crates[].specs_search_root`
/ `--specs-search-root`) wins over the default upward walk, so a broad
ancestor `specs/` cannot shadow the narrower root the operator named; without
one, the nearest crate-owned `specs/` directory supplies the operation. Two
verifier crates that compile the same shared file bind their own operations
(e.g. LevelDB's `StorageCodec` in the Verus owner and `Codec` in the Kani
owner) rather than collapsing into one concept. Files reached through
`#[path]` join that owner's `source_binding`, so the shared source is part of
both identities; only a `#[path]` that is really code (not a comment or
string) and is followed by `mod NAME;` (with any visibility, including
`pub mod` and `pub(crate) mod`) is followed, and a target outside the
workspace is refused. Extraction and G1b's recomputation share the same
`#[path]` resolution helper, so both views of the source tree follow and
refuse exactly the same modules. A same-basename function in a nested module
(the fixture's `wrong_target::mask`) has a different module identity and is
counted out-of-scope, never bound. Resolution uses the call site's innermost
inline module too: a bare name follows Rust's order (the module's own item,
then an explicit `use`, then every glob import) and never falls back to an
unimported crate-root function, while `<Self as Trait>::mask(..)` and
`Bar::<T>::mask(..)` are not treated as plain identifier paths. Multiple
glob imports are all kept and `use a::{b, *}` is understood; generic
signatures (`fn mask<T: Copy>(x: T) -> T`, including a closure return arrow
such as `Fn(u32) -> u32`) name their operation like any other, and a
signature the extractor cannot parse is skipped rather than being mistaken
for a receiver, is warned about on stderr, and is recorded in the report as
`attribution_scope.skipped_concept_operations` (chainlink #261, #262). An
explicit search root that reaches several `specs/` levels shadows per method
name: the nearest declaration of a name wins even when it is a method or has
an unparseable signature, so a farther receiverless function cannot bind
underneath it. Duplicate `(concept, method)` declarations are resolved by
score before de-duplication, and a score tie prefers the bindable
declaration over an `&self` or unparseable one, so a command-style method
cannot block the receiverless query for the same concept; an operation
declared only at a farther level is still kept. The unparseable-signature
warning and `skipped_concept_operations` entry describe only the nearest
declaration of a name, so a duplicate displaced by a nearer declaration is
not reported and one declaration produces one entry (chainlink #264). Two
concepts at one level naming the same function stay ambiguous and unbound.
The workspace bound applies to `#[path]` targets only,
so a symlinked crate keeps its ordinary `mod x;` children. The source set
always includes every `.rs` file under the crate directory; a file outside
it joins only when the module walk follows a `#[path]` to it (a `#[path]` in
an unreachable file adds nothing, and G1b's shape index applies the same
workspace bound). `src/bin/*.rs` and `src/bin/*/main.rs` are entry points, so
a bin-only crate still walks its modules, and when no entry point exists the
globbed sources are walked. A file reached through `#[path]` is a mod-rs
root: its own `mod x;` resolves beside it (`shared/inner.rs`), while a
`#[path]` on a `mod x;` inside an inline module resolves under that module's
directory (`dir/inline/x.rs`). The callee stays `general`: the
extractor binds the call edge by source identity but does not lift a
provider's bounded evidence or assumptions across the boundary, so a
consumer input longer than the provider's bounded domain remains open for
R1/G16 rather than being discharged here.

Free functions resolve inside the caller's own crate target (chainlink
#263): the lib and each `src/bin` entry point are separate targets with
separate module trees and imports, as in rustc. A crate with no standard
entry point uses the `[lib]`/`[[bin]]` paths in `Cargo.toml` and every
`lib.rs`/`main.rs` the crate glob finds outside `tests/`, `examples/` and
`benches/` as its own target with the root module (chainlink #269), exactly as the
standard-roots path does; the `mod` walk places every other file, so
`core/codec.rs` declared by `core/lib.rs` is module `codec`. A source file
declared as a module by several targets (`lib.rs` and `main.rs` both declaring
`mod util;`, or a bin and its sibling file) is walked once per target, so each
target indexes and resolves its own copy and a call binds if any target's tree
resolves it. A file no target reaches (`include!`, a `cfg_attr` path, an
orphan, a stray `mod.rs`, or a separate crate such as `tests/`, `examples/`,
`benches/` or the crate-root `build.rs`) is not resolved at all: its
free-function calls stay unbound and the file is listed in
`attribution_scope.unreached_sources` (chainlink #267/#268), because binding
it would mean guessing an owner. A crate with no such entry at all has
no targets, so all of its files are unreached. `attribution_scope.local_concepts`
stays crate-wide: a concept whose operation function exists in any target
counts as local. `lib.rs` and `main.rs` in one fallback directory are two
targets. Same-score spec ties resolve deterministically (bindable, then
parseable, then the smaller spec path). **Known limits (chainlink #266, #272):** a workspace member in a root-level `examples/`, `tests/` or `benches/` directory is treated as a separate crate in the no-entry fallback and stays unreached;
ambiguity is judged per target, so a call ambiguous in one target of a shared
file can still bind through another; and an unparseable declaration shadowed
by a nearer declaration of the same method name on a *different* concept is
not listed in `skipped_concept_operations`.

**Known limits (chainlink #260 rework):** a `use` declared *inside a function
body* is not scanned; it therefore contributes no binding (the bare call
stays out-of-scope rather than being guessed). A concept operation is
identified by its `rust_sig` name; if two module-scope functions of the same
name exist in different modules, only a call that resolves to one of them by
module path binds, and the extractor does not invent which one the concept
"owns" beyond that resolution.
