# Kani 0.67.0 assertion-form capture

Captured from the real installed verifier on 2026-11-25:

- `cargo-kani 0.67.0` (`cargo +1.95.0 kani --version`)
- CBMC 6.8.0 (`cbmc-6.8.0`), as printed in each `*.stdout.txt`

The crate in this directory was verified one harness at a time with the same
command shape `record-assurance` uses:

```sh
cargo +1.95.0 kani -Z unstable-options \
  --harness proofs::<name> --exact --output-format regular \
  --output-into-files --target-dir <temporary-directory>
```

For every harness, `<name>.result.txt` is the exact text Kani wrote to
`result_output_dir/proofs::<name>` and `<name>.stdout.txt` is the captured
stdout/stderr of the run. `src/lib.rs` is the source that produced them.

## What each assertion form reports

| Harness | Explicit assertion form | Kani check name | Description |
| --- | --- | --- | --- |
| `kani_assert_with_message` | `kani::assert(x == x, "x equals itself")` | `proofs::kani_assert_with_message.assertion.1` | `x equals itself` (verbatim, no prefix) |
| `assert_macro` | `assert!(x == x, "x equals itself")` | `proofs::assert_macro.assertion.1` | `""x equals itself""` (Kani wraps the message in quotes, so the inner quotes are literal) |
| `assertions_in_bounded_loop` | `kani::assert(..., "element reflexive")` and `assert!(...)` inside `while i < 3` with `#[kani::unwind(5)]` | `proofs::assertions_in_bounded_loop.assertion.3` and `.assertion.6` | `element reflexive` and `assertion failed: xs[i] == xs[i]` |
| `assertions_in_bounded_loop` | compiler-inserted indexing/overflow checks | `.assertion.1`, `.assertion.2`, `.assertion.4`, `.assertion.5`, `.assertion.7`, plus `.array_bounds.*` | `index out of bounds: ...`, `attempt to add with overflow` |
| `direct_bounds_only` | no explicit assertion; `xs[i]` after `kani::assume(i < 3)` | `proofs::direct_bounds_only.assertion.1` | `index out of bounds: ...` (compiler safety, not an assertion) |
| `assume_only` | `kani::assume(x < 100)` | none; `RESULTS:` is empty | n/a |
| `cover_only` | `kani::cover!(x == 3)` | `proofs::cover_only.cover.1` | `cover condition: x == 3` |
| `safety_only` | helper `read_at` indexes a slice | checks are named `proofs::read_at.*`, not under the harness | n/a |

## Notes for the intake

- `kani::assert(cond, "message")` and `assert!` both use the
  `<qualified-harness>.assertion.<n>` namespace. Kani does not prefix a
  `kani::assert` message with `assertion failed:`, so that prefix alone cannot
  be the acceptance rule.
- Compiler-inserted checks also use `.assertion.<n>` (for example the
  `index out of bounds` and `attempt to add with overflow` checks above). Their
  descriptions are Rust/CBMC safety diagnostics, not assertion text.
- In this capture a bounded loop produced one assertion check per assertion
  source location, not one per unwinding iteration. The intake accepts any
  number of `<harness>.assertion.<n>` checks and requires at least one
  successful one.
- Checks from a helper function (`proofs::read_at.*`) are not named under the
  harness and are not harness assertions.
