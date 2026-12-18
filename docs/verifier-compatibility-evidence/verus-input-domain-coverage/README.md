# Verus input-domain coverage capture (chainlink #250)

Captured on 2026-11-25 against the pinned Verus build, using the real
compiler and real captured stdout/JSON rather than a fixture or a mock:

- Verus `0.2026.05.24.ecee80a` (toolchain `1.95.0-x86_64-unknown-linux-gnu`)
- `verus-identity.txt` records the wrapper and real binary SHA-256 values and
  the exact version output.

`cargo-verus`/`verus` were not on `PATH` (`which cargo-verus` failed), but the
exact pinned toolchain was installed in the Nix store, so the probes were run
with `/nix/store/27i6r8lidzkiqnnkrnn8l4gajcyfhdv6-verus-tools/bin/verus`
(which execs the real binary listed in `verus-identity.txt`). `commands.sh`
reproduces every capture.

## Question

Can Ligature generate a lemma of the shape

```rust
proof fn domain_covered_<obl>(<bindings>)
    requires <the target function's actual requires>
    ensures input_domain_<obl>(<bindings>)
```

and have the pinned Verus prove that the target's own `requires` implies the
manifest's domain predicate, so `record-assurance` can derive
`evidence.scope.input_domain` from `--output-json` and no
`--verus-input-domain` declaration is needed?

## Result: no supported mechanical route in this pin

The generated spec fn from #249 is a representation, not a proof. In this
pinned Verus build there is no way to write the lemma without copying the
target's `requires` expression from something other than the verifier's
machine output, and no supported way to compile a generated lemma against a
private target without editing that target's module. The human path from
#246/#248 therefore remains the only supported way to supply a Verus input
domain.

### (a) Can the lemma be bound to the target without parsing Verus source?

No.

- **Naming convention alone is insufficient.** A lemma that only has a
  conventional name does not know the target's `requires`; the `requires`
  clause must be present in the lemma for Verus to prove anything about it.
- **`call_requires` / `target.requires(args)` cannot supply the requires as a
  hypothesis.** The pinned Verus documents and emits only the one-way generic
  axiom
  `user-declared requires ==> call_requires(target, args)`, not the reverse
  (`reference-signature-fnonce.md` in the Verus guide; the same is visible in
  the generated VIR's `fndef_axioms`). Captured proof:
  - `call_requires_forward` proves `x == 0 ==> call_requires(target, (x,))`
    and succeeds.
  - `call_requires_reverse` assumes `call_requires(target, (x,))` and tries
    to prove `x == 0`; it fails with `postcondition not satisfied`.
  - `trait_requires_reverse` does the same through `target.requires((x,))`
    and fails identically.
  - `coverage_call_requires` is the intended generated lemma shape. It assumes
    `call_requires(target, (...))` and fails to prove the domain postcondition.
- **The only shape that verified copied the real requires text.**
  `coverage_copied_requires` writes `0 < offset, offset <= out_len` directly in
  the lemma (the same text as the target's `requires`) and succeeds. That text
  is not present in `--output-json`; it would have to be recovered from source
  or VIR.
- **A Ligature-owned `ci/harness` file is a sibling module.** The real pilot
  target `snappy_verus::incremental_copy_slow::incremental_copy_slow` is
  private (`pilot-verus-source-excerpt.txt`). `coverage_sibling_module` tries
  to name it from a sibling module and is refused with
  `error[E0603]: function target is private`; the same probe only passes after
  the target is made `pub` (`coverage_sibling_module_public`). Binding to a
  private target would require placing the lemma in the target's module, i.e.
  editing the target source, not deriving a fact from verifier output.
- **`--log vir` / `--export` are not a supported substitute.**
  `--log vir` does expose the requires AST (`vir-target-require.txt`), but it
  is an internal S-expression debug dump with no stable schema; reading it
  back to source would still be parsing Verus source. `--export` writes a
  bincode blob (`export-file.txt`, `export-first-bytes.txt`); the pin's JSON
  serializer is commented out in `export_crate`. Neither gives Ligature a
  documented requires expression it can safely turn into a lemma, and neither
  solves compiling that lemma into the target's module.

### (b) What does `--output-json` expose for lemma/proof functions, and how is a failed lemma reported?

Each `func-details` entry exposes exactly two fields,
`obligation_proof_notes` and `failed_proof_notes`; there is no expression, no
`requires`/`ensures`, and no per-item identity. This is visible in every
`*.func-details.txt` capture.

| probe | `verification-results` | note in `obligation_proof_notes` | note in `failed_proof_notes` |
| --- | --- | --- | --- |
| `coverage_copied_requires` (lemma proved) | `success: true`, `errors: 0` | yes | no |
| `coverage_call_requires` (lemma's `ensures` failed) | `success: false`, `errors: 1` | yes | yes |
| `coverage_internal_assert` (lemma's ensures note, internal assert failed) | `success: false`, `errors: 1` | yes | no |

The third row matters: a note can remain in `obligation_proof_notes` even
when the lemma failed, if the failing proof obligation is not the `ensures`
item carrying the note. A reader must therefore require whole-crate success
and zero errors; a proof-note string alone is not a proof and the JSON still
does not identify the expression the note was attached to (the limitation
#242 recorded).

### (c) Can the manifest domain be expressed as a predicate?

Yes, and #249 already does so: `required_assurance.input_domain_predicate` is
rendered into a deterministic, hashed
`ci/harness/input_domain_<Concept>_<ID>.rs` spec fn. It is a reviewed
predicate, not a proof; the probe's `input_domain_Test_C001` is just another
spec fn with no proof notes. Expressing the predicate was never the missing
piece; relating it to the target's own `requires` is.

## What Verus would have to expose

For this pinned workflow to become mechanical, the verifier would need at
least one of:

1. A sound reverse generic axiom for a named function
   (`call_requires(f, args) <==> the function's declared requires`), or an
   equivalent supported way for a proof function to assume a named callee's
   own requires. The one-way axiom is not enough.
2. An official, documented `--output-json` field carrying the exact
   `requires` expression (and parameter identities) for the function key, so
   Ligature can generate the lemma without reading source or an internal VIR
   dump.
3. A supported attribute or proof mechanism that attaches a coverage proof to
   an existing function without editing its source, plus a supported way to
   place generated proof code in that function's module so private targets can
   be named.
4. Per-proof-obligation identity in `--output-json` (the expression/item the
   note belongs to), not only note strings, so a coverage note can be
   distinguished from a note that merely appears after an unrelated failed
   assertion.

Until then Ligature keeps the human path: `--verus-input-domain
<obligation>=<domain>` plus `--verus-input-domain-declared-by <identity>`,
recorded with `input_domain_provenance: "declared"` (#246/#248) and never
reported as machine-verified. The generated spec fn from #249 remains a
bound, reviewed artifact.

## Captures

- `coverage_*.rs` / `.stderr.txt` / `.stdout.json`: the lemma probes and the
  raw Verus result.
- `coverage_*.func-details.txt`: the exact per-function entries and whole-run
  counters extracted from the raw JSON.
- `call_requires_*`, `trait_requires_*`: the one-way generic-requires probes.
- `coverage_sibling_module*`: module-visibility probe for a generated lemma.
- `vir-target-require.txt`: the target's `:require` block from `--log
  vir-simple`, the only machine output that contains the expression.
- `export-*`: `--export` is a bincode file, not a documented JSON contract.
- `verus-guide-call-requires-axiom.txt`: the pinned source's own statement of
  the one-way `requires ==> call_requires` axiom.
- `verus-export-source-excerpt.txt`: the pinned `export_crate` implementation
  showing the bincode serialization (and the commented-out JSON writer).
- `pilot-verus-source-excerpt.txt`: the real pilot's private target and its
  multi-part `requires` clause.
- `verus-identity.txt`: pinned version and binary hashes.
