# Kani 0.68.0 probe

Measured 2026-12-11 with the real installed verifier:

- `cargo-kani 0.68.0` (`kani-0.68.0`, release tag commit
  `0d2328a93f0e0ff66132d6bfa1a7d884877cf862`, released 2026-09-16);
- Rust `nightly-2026-08-21`, `rustc 1.100.0-nightly (8925ea358 2026-08-20)`;
- bundled CBMC `6.11.0` (`cbmc-6.11.0`);
- bundled Kissat `4.0.1`.

`versions.txt` records the exact version commands and output. The normal run
used CaDiCaL 3.0.0, the solver Kani selected by default; Kissat is the
upstream-pinned bundled solver, not the default used by this capture.

## Upstream pins re-verified

`upstream-pins.txt` records the live commands and output used to re-check the
task's upstream facts against tag `kani-0.68.0`:

- the tag resolves to `0d2328a93f0e0ff66132d6bfa1a7d884877cf862`;
- `rust-toolchain.toml` names `nightly-2026-08-21` and the components
  `llvm-tools`, `rustc-dev`, `rust-src`, `rustfmt`;
- `kani-dependencies` pins `CBMC_VERSION="6.11.0"` and `KISSAT_VERSION="4.0.1"`.

The release notes between `kani-0.67.0` and `kani-0.68.0` add
`--export-json`, `--log-file`, SARIF output, a progress indicator and a
verbose version line, and warn when the CBMC on `PATH` differs from the
bundled version. Ligature's intake still invokes the regular output mode with
`--output-format regular --output-into-files`; the captured regular output
below keeps the same `RESULTS:`, `SUMMARY:`, `VERIFICATION:- ` and
`Manual Harness Summary:` shape the wrapper parses. No wrapper change was
needed for the new flags.

## Command shape

From this directory, one harness at a time (the shape `record-assurance`
uses, without its temporary target directory):

```sh
cargo +nightly-2026-08-21 kani -Z unstable-options \
  --harness <harness> --exact --output-format regular --output-into-files \
  --target-dir <temporary-directory>
```

`src/lib.rs` has one positive harness and one deliberately failing negative
harness. `positive.stdout.txt`/`positive.result.txt` are the complete stdout
and per-harness result file for the positive run; `negative.stdout.txt`/
`negative.result.txt` are the same for the negative run.

## Result

Positive harness `kani_increment_matches_postcondition_for_all_nonmax_inputs`:

- exit 0;
- `** 0 of 3 failed`;
- `VERIFICATION:- SUCCESSFUL`;
- `Complete - 1 successfully verified harnesses, 0 failures, 1 total.`

Negative harness `kani_increment_negative_control`:

- exit 1;
- `** 1 of 4 failed`;
- `Check 4: kani_increment_negative_control.assertion.3` is `FAILURE` with
  `assertion failed: increment(x) == x + 2`;
- `VERIFICATION:- FAILED`;
- `Complete - 0 successfully verified harnesses, 1 failures, 1 total.`

The negative capture is what makes the positive capture meaningful: the tool
is not merely launching, it distinguishes a proved harness from a failed
obligation. Neither harness is production source proof coverage.

## Ligature end-to-end check

The same installed Kani 0.68.0 also drives Ligature's own `record-assurance`
fixture end to end:

```sh
python3 -m pytest -q tests/test_record_assurance.py -k installed_kani_068
```

That test builds a work-package manifest and crate, resolves the bare
`kani_...` harness through fresh compile-only metadata, reruns the exact
identity with Ligature's command shape, records the assurance report, and
opens it through G14's record checks. It passed on this machine on 2026-12-11.
