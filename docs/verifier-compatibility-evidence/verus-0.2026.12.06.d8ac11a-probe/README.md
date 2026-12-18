# Verus 0.2026.12.06.d8ac11a probe

Measured 2026-12-11 with the real release binary, on linux/x86_64:

- Verus `0.2026.12.06.d8ac11a` (tag `release/0.2026.12.06.d8ac11a`, commit
  `d8ac11accc6e2977d3f2b528d81cca437b47f18f`; stable, published
  2026-12-07T06:31:41Z, not a prerelease);
- Rust `1.100.1` (`rustc 1.100.1 (20ddd0171 2026-11-25)`), the current stable
  channel, with `rustc`, `rust-std`, `cargo`, `rustfmt`, `rustc-dev` and
  `llvm-tools`;
- the x86 Linux asset `verus-0.2026.12.06.d8ac11a-x86-linux.zip`, SHA-256
  `48b15010f46aa5a8f9bf3452dd8729643db2b99bd536dc74367310e15a156d0e`
  (GitHub release asset digest and local `sha256sum` agree).

The release zip is pinned in the matrix by its Nix `fetchzip` fixed-output
hash `sha256-/0YdeHPX8zSj0FCkulcZcea0ZdRuMZmno0F6wUXgaxc=`, computed with
`nix-prefetch-url --unpack`. The matrix's `nix` lock is the retained pilot
flake input (it pins nixpkgs, not Verus); this probe ran directly with the
installed 1.100.1 toolchain.

## Upstream facts re-verified

`upstream-pins.txt` records the live commands and output:

- `git ls-remote` resolves the tag to
  `d8ac11accc6e2977d3f2b528d81cca437b47f18f` (the old pin is
  `ecee80a2139923d503338e6989f79fb690ec7847`);
- the tag's `rust-toolchain.toml` names `1.100.1` and the six required
  components;
- the GitHub release asset inventory reports the x86 Linux zip and its
  digest above;
- `versions.txt` records the executable's own `--version` output and bundled
  `version.json`, which agree with the tag and commit.

The prerelease `release/rolling/0.2026.12.10.4ee4c0d` was deliberately not
used.

## Release notes and CLI/output review

The stable releases in this range have **no prose release-notes body** (the
GitHub `body` is `null` for `0.2026.12.06.d8ac11a`), and the tag carries no
`RELEASES.md`/`CHANGELOG.md` at the repository root. This is the one upstream
fact that could not be verified from publisher notes; the review therefore
used the tag comparison (671 commits) and the source at both tags.

`upstream-pins.txt` lists the commits that could affect Ligature's wrappers or
parsers:

- `rust_verify` moved from `getopts` to `clap` and `air` also moved to `clap`;
  the flags Ligature uses are unchanged in the new `--help`;
- `rust_verify -vV` now also prints `verus <version> (<sha>)` for Cargo
  fingerprinting; Ligature does not parse `-vV`;
- `--output-json` gained a `def-path` key inside each
  `times-ms.smt.smt-run-module-times[].function-breakdown[]` entry. The
  `func-details` map Ligature reads is unchanged: each function still carries
  exactly `obligation_proof_notes` and `failed_proof_notes`, and
  `verification-results` still carries `success`, `verified`, `errors` and
  `is-verifying-entire-crate`. In this release the toolchain/vstd pass *also*
  emits a `func-details` map, so both concatenated documents carry the two
  keys; the existing last-document-with-both rule selects the crate result,
  which the end-to-end run confirms;
- proof-note handling for `ensures` changed so a noted postcondition is also
  usable by callers. The note is still reported in `func-details`; the
  positive and negative captures below show `obligation_proof_notes` and
  `failed_proof_notes` behave as before;
- `cargo-verus` added `fmt` and `toolchain list`, changed `-v/--verbose` to a
  counted `-v`, and added `--verify-trusted`, `--override-verus-version` and
  `--check-toolchain` to `verify`. `verify` and its Cargo-forwarded
  `-- --output-json` form are unchanged; Ligature's command shape does not use
  the removed `--verbose` spelling;
- the `no-cheating` policy was tightened. Ligature passes none of the
  disallowed flags.

No wrapper or parser change was needed. Ligature still asks `cargo verus
verify ... -- --output-json`, reads the concatenated JSON document stream,
keeps the last document that has both `verification-results` and
`func-details`, and binds the `ligature:<obligation>` note from that document.

## Command shapes and results

Direct `cargo-verus` capture (the fixture is `probe.rs`; the crate depends on
`vstd = "=0.0.0-2026-12-06-0432"` and sets
`[package.metadata.verus] verify = true`):

```sh
cargo verus verify -- --output-json
```

Positive proof `demo::add_comm_probe`:

- exit 0;
- `verification-results`: `success=true`, `verified=1`, `errors=0`,
  `is-verifying-entire-crate=true`;
- `func-details["demo::add_comm_probe"]`: the note `ligature:Probe.C001` in
  `obligation_proof_notes`, empty `failed_proof_notes`.

Negative control (the same function with `r == a + b + 1`):

- exit 101;
- `verification-results`: `success=false`, `verified=0`, `errors=1`;
- the note appears in both `obligation_proof_notes` and
  `failed_proof_notes`;
- stderr names `postcondition not satisfied` and the note.

`positive.stdout.json` and `negative.stdout.json` retain the crate document
with `func-details` filtered to the probe function (the vstd pass carries over
two thousand unrelated function entries with empty notes). The complete
`verification-results` and `verus` objects are verbatim.

## Ligature end to end

`ligature-end-to-end.txt` records the real `run-verifier` and
`record-assurance` flow on a Cargo crate using this release:

- positive run: `status: completed`, exit 0, `proof/verus.json` published and
  hashed, `--check` (`validate_verifier_run`) returns no errors;
- `record-assurance --verus-json ...` records `Demo.C001` and stamps
  `verifier_version` and `verus_version` as `0.2026.12.06.d8ac11a`;
- negative run: `status: failed`, exit 101, and `record-assurance` refuses with
  `does not report whole-crate Verus success (success=False, errors=1)`.

`ligature-surfaces.txt` shows `toolchain list|show|plan|lock|check`, `doctor`,
`version`, `export-verifier-run` and `check-verifier-run` resolving the new
pin, and a run record edited to the old pin being rejected as unsupported.

## Evidence files

- `versions.txt` — exact version/component/asset-hash capture;
- `upstream-pins.txt` — live tag, toolchain, asset and commit-range checks;
- `probe.rs` — the positive fixture source;
- `positive.stdout.json`, `negative.stdout.json` — Verus crate documents;
- `negative.stderr.txt` — the failed-postcondition compiler output;
- `positive.stderr.txt` — the positive build completion log;
- `ligature-end-to-end.txt` — real run-verifier/record-assurance flow;
- `ligature-surfaces.txt` — read-only surface and stale-record checks.

This is synthetic and intake-path evidence only. It is not production source
proof coverage, and the negative control demonstrates failure detection, not
coverage.
