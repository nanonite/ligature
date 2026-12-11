# Creusot 0.16.0 probe evidence

Measured 2026-12-11 on linux/x86_64 from the upstream `v0.16.0` tag.

## What was verified upstream

- annotated tag object `1d9d8691d285b91d7f2782ef4fe999f99c71a210`
  dereferences to commit `bd2a1c60706e73bbf0ab720f2399467d5d22ec8c`;
- the tag is signed and its tagger date is 2026-12-02;
- `rust-toolchain` on that commit selects `nightly-2026-10-26` with
  `rustfmt`, `rustc-dev` and `llvm-tools`;
- the `v0.16.0` release has no published binaries, so this probe builds the
  tag from source with its own `flake.nix`;
- the upstream changelog between `v0.12.0` and `v0.16.0` was read. Relevant
  wrapper-facing changes are:
  - `cargo creusot version` and its output lines (`cargo-creusot`, `Rust
    toolchain`, then the support-tool lines) are unchanged;
  - `why3find` is now launched with `--no-autodetect --no-autoload` instead
    of `--no-autodetect-provers` (internal to `cargo-creusot`; Ligature does
    not parse or reproduce that command line);
  - `cargo creusot why3 prove` was already deprecated and remains so;
  - `cargo-creusot` now honours `CARGO_HOME` when updating its Cargo patch
    configuration (0.16.0 is a release, so the Nix wrapper supplies the
    `creusot-std` patch instead of a local dev path);
  - the default prover parallelism is now `num_cpus::get_physical()`;
  - Colibri2 0.7.1 was added, and Alt-Ergo's recommended version moved from
    2.6.2 to 2.6.4; the `creusot-setup` alt-ergo version parser and check are
    otherwise unchanged.

## Measured environment

| Component | Version |
|---|---|
| cargo-creusot | 0.16.0 |
| creusot-std | 0.16.0 |
| Rust | nightly-2026-10-26 (`rustc 1.101.0-nightly (76456a688 2026-10-25)`) |
| Why3 | 1.8.2+git |
| why3find | 1.3.0+dev |
| Alt-Ergo | 2.6.4 |
| Z3 | 5.3.2 |
| cvc4 | 1.8 |
| cvc5 | 1.4.1 |
| Colibri2 | 0.7.1 |

`creusot-version.txt` is the raw `cargo-creusot creusot version` output.
The 0.16.0 `creusot-setup` cvc5 detector does not recognise the full banner
printed by the static cvc5 1.4.1 binary, so that one line says
`cvc5 bad CVC5 version: ... (recommended 1.4.1)`. The version itself
(`cvc5 1.4.1`) was confirmed directly with `cvc5 --version`; this is an
upstream cosmetic detection issue and does not affect the proof.

## Positive fixture

`positive-fixture.rs` is a real Creusot obligation:

```rust
#[requires(a@ < i64::MAX@)]
#[ensures(result@ == a@ + 1)]
pub fn increment(a: i64) -> i64 { a + 1 }
```

Command: `cargo-creusot creusot -- --locked --offline`

Observed result (see `prove.log`):

```text
Proved (verif/ligature_creusot_probe_rlib/increment.coma) ✔
```

Exit code 0. The proof record is
`why3find.proofs/verif.ligature_creusot_probe_rlib.increment.json` and names
Alt-Ergo as the discharging prover.

## Negative fixture

`negative-fixture.rs` keeps the same body but claims a deliberately false
postcondition (`result@ == a@ + 2`). Command is identical.

Observed result (see `negative-prove.log`), exit code 1:

```text
File ".../src/lib.rs", line 5, characters 1-38: proof failed
Goal Coma.vc_wrong_increment: ✘ (1/2)
Error: 1 unproved file
Error: 'why3find prove' failed
```

This is the expected failure verdict; the negative fixture is never reported
as a pass.

## Ligature end-to-end run

The same fixtures were also run through `ligature run-verifier` with a
work-package manifest selecting the new matrix entry. The positive run
completed with `verifier_version: 0.16.0` and recorded
`proof/verif/demo_rlib/increment.coma` plus
`proof/why3find.proofs/verif.demo_rlib.increment.json`; the negative run was
published `failed` with the same `proof failed` verdict. `export-verifier-run`
and `check-verifier-run` then re-hashed the completed record, its inputs and
both proof outputs to `match`.

Retained run artifacts:

- `ligature-end-to-end.txt` — raw command/output transcript for both runs and
  the export check;
- `ligature-run-verifier-positive.json` — the completed positive `run.json`;
- `ligature-run-verifier-negative.json` — the failed negative `run.json`;
- `ligature-export-check.json` — the `check-verifier-run --json` output whose
  overall result is `match`.

## Could not verify / deferred

- The `v0.16.0` tag carries a PGP signature, but the signature was **not**
  independently verified against a trusted upstream key. What was verified is
  that annotated tag object `1d9d8691…` dereferences to commit
  `bd2a1c6070…`, that the tagger/date metadata is `2026-12-02`, and that the
  commit's `rust-toolchain` is `nightly-2026-10-26`.
- No upstream binary or binary hash could be verified: the release publishes
  no binaries. The measurement is a source build from the signed tag.
- Only linux/x86_64 was exercised. aarch64, macOS and Windows were not tested.
- The 0.16.0 `creusot-setup` cvc5 detector prints a cosmetic
  `bad CVC5 version` banner for the static cvc5 1.4.1 binary. That upstream
  detector was not fixed here; `cvc5 --version` confirms 1.4.1 and the proof
  still runs.
- No production-source proof coverage was attempted or claimed; every result
  is synthetic or intake-only as classified in the matrix.
- Nothing else remains unverified or deferred for the tested linux/x86_64
  Creusot 0.16.0 entry.

## Reproduction

`commands.sh` re-creates both probes from the tag. The retained Nix store
paths are the local outputs of the tag plus the `flake.lock` committed at
that tag; `nix-path-info.json` records the wrapper and source NAR hashes.

## Scope

This is synthetic compatibility evidence, not production source proof
coverage. It does not validate any other Creusot version.
