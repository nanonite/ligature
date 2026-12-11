# Tested verifier compatibility and reproducible toolchains — v1.0 (#174)

Ligature publishes the verifier/toolchain combinations it was actually
exercised against. This is a **measured compatibility record**, not an
upstream support guarantee and not approval of production proof coverage.

The authoritative, machine-readable document is
[`docs/verifier-compatibility-matrix.json`](verifier-compatibility-matrix.json),
validated by
[`docs/verifier-compatibility-matrix-schema.json`](verifier-compatibility-matrix-schema.json).
Run any of these read-only surfaces:

```sh
ligature version                 # summary plus every tested entry
ligature doctor                  # same matrix, plus installation checks
ligature toolchain list --verbose
ligature toolchain show <entry-id>
ligature toolchain plan --entry <entry-id> --json
ligature toolchain lock --entry <entry-id>
```

## What the matrix records

Each entry fixes:

- the verifier and its exact version;
- the Rust toolchain (and, where recorded, the `rustc` version/commit);
- solver/support tools, including the Creusot `creusot-std` pair member;
- the platform (`os`, `architecture`, target triple);
- the exact Ligature build(s) the measurement was made with (artifact
  SHA-256, content hash and source commit);
- retained evidence paths with SHA-256 hashes;
- the result class of every evidence item: `intake-only`, `synthetic`, or
  `project-level`;
- the source identity and, where available, a lockable Nix source/input
  identity;
- the entry's exclusions.

`intake-only` means the tool launched and its output/environment could be
recorded. `synthetic` means a purpose-built probe obligation was proved or
checked. `project-level` means a declared project source obligation was
proved/checked and meets the release gates. A successful launch never reads
as proof coverage.

## Measured entries

Kani 0.68.0, Verus 0.2026.12.06.d8ac11a and Creusot 0.16.0 were measured on
2026-12-11 from a Ligature 1.6.9 source checkout and are not labelled as attested
release bundles; the maintainer re-publishes the matrix with the next bundle.
Older measurements remain as evidence and do not relabel the 1.4.3 artifact.

| Verifier | Exact pins | Evidence level | Selection |
| Creusot | `cargo-creusot 0.16.0` + `creusot-std 0.16.0`; Rust `nightly-2026-10-26`; Why3/why3find and Alt-Ergo/Z3/cvc4/cvc5/Colibri2 pinned | intake + synthetic (positive proof passed, negative fixture failed as expected) | selectable, built from source at the signed `v0.16.0` tag with its locked flake inputs and a content-addressed wrapper/source NAR identity |
| Creusot | `cargo-creusot 0.16.0` + `creusot-std 0.16.0`; Rust `nightly-2026-10-26`; Why3/why3find and Alt-Ergo/Z3/cvc4/cvc5/Colibri2 pinned | intake + synthetic (positive proof passed, negative fixture failed as expected) | selectable, built from source at the signed `v0.16.0` tag with its locked flake inputs and a content-addressed wrapper/source NAR identity |
| Verus | `0.2026.12.06.d8ac11a`; Rust `1.100.1` (`rustc 1.100.1`, `20ddd0171`) | intake + synthetic (positive proof `success=true`, `verified=1`, `errors=0`; deliberately failing control `success=false`, `errors=1`) | selectable, with the pinned nixpkgs input and release-zip hash |
| Kani | `cargo-kani 0.68.0`; CBMC `6.11.0`; Kissat `4.0.1`; Rust `nightly-2026-08-21` (`rustc 1.100.0-nightly`, `8925ea358`) | intake + synthetic (positive harness successful, deliberately failing control reports `VERIFICATION:- FAILED`) | selectable for planning; no portable Nix lock is claimed |
| Creusot declared shell (historical) | `cargo-creusot 0.14.0-dev` with `creusot-std 0.14.0`; Rust `nightly-2026-08-03` | intake only | **not selectable** — exact pair mismatch, superseded by the tested 0.16.0 release |

None of these entries establishes production source proof coverage or
resolves the historical 0.14 declared-shell mismatch (epic #2). The
historical 0.14 row is retained as an explicit negative control so that
mismatch cannot be mistaken for the tested 0.16.0 release pair.

Kani and Creusot now require different Rust nightlies. The matrix models that
per entry: `toolchain.rust.toolchain` is selected and rendered by
`toolchain plan`/`lock`, and `toolchain check` compares the descriptor selection
against the entry it names. A Kani selection uses `nightly-2026-08-21`; a
Creusot 0.12 selection keeps `nightly-2026-04-21`. There is no shared
matrix-wide Rust channel to keep in sync.

Each entry carries its own Rust toolchain. Verus uses stable `1.100.1`; the
other rows keep the toolchain recorded in their own entry, so there is no
shared matrix-wide channel to keep in sync. The Verus stable slot moved from
`1.95.0` to `1.100.1` with this pin.

## Exact supported versions are enforced (#245)

The tested, selectable rows above are also the supported-version table.
Ligature probes the installed executable's own reported version and requires
an exact match; a prefix, a semver-compatible neighbour, or an older build
is unsupported. The table is upgrade-only -- a release moves it forward and
there is no downgrade path. `doctor` and `check` report an absent or
unsupported verifier the project actually declares, `run-verifier` refuses
before executing, and `record-assurance` refuses evidence that names an
unsupported version. A matrix entry may add an optional `binary_sha256` for
a measured executable; when declared, a same-version binary with a different
hash is a finding, but the hash is never required. Only verifiers the
project uses -- through `verifier_backends`, a `toolchains[]` selection, or
a work-package harness -- are required, so a project that does not use Verus
is never blocked for lacking `cargo-verus`.

## Verus remains supported (#222)

Verus is a supported verifier, not an experimental or refused one. The
`0.2026.12.06.d8ac11a` re-check found the `--output-json` contract Ligature
uses unchanged: the added `def-path` key is inside function-breakdown
entries, while `func-details` still carries `obligation_proof_notes` and
`failed_proof_notes` and `verification-results` still carries `success`,
`verified` and `errors`. A `run-verifier` Verus run forwards `-- --output-json`
in the position cargo-verus accepts, captures the crate document to
`proof/verus.json`, and lists it in `run.json` `outputs` by SHA-256, so
`record-assurance --verus-json` consumes a result bound to the run record and
`--check` re-hashes it. The remaining gaps are named rather than implied:

- A manifest written before 1.6.1 may use concept/type names in
  `functions[]` (`ControlBytes::is_empty`) instead of a crate-prefixed Rust
  path. `run-verifier` cannot resolve it; `validate-work-package` and
  `doctor` now report the exact prefix/regeneration fix. The swisstable-verus
  baseline needs that traceable manifest regeneration before it can be a
  1.6.1 Verus control.
- `record-assurance` still requires the exact
  `#![verifier::proof_note("ligature:<obligation>")]` annotation in the
  verified source. A workspace with none (swisstable-verus) can produce the
  JSON but cannot record obligation assurance without a source change. This
  is an evidence-intake requirement, not a Verus run failure.
- The Verus input domain remains a reviewed human declaration (#246/#248)
  because the pinned `--output-json` exposes no `requires` clause; it is
  never reported as machine-verified.
- `gate-g14` still requires closure profiles. A workspace with no
  `specs/_closure` is not a release pass.

## Per-project-root selection

The project descriptor may select one entry per independent root:

```json
{
  "toolchains": [
    {
      "project_root": ".",
      "verifier": "creusot",
      "matrix_entry": "creusot-0.16.0-nightly-2026-10-26-x86_64-linux",
      "lock_id": "sha256:abbe39a3ff4ae0b4e332f6f16d8fc3432003237816d385ea34c478bda485f07e"
    }
  ]
}
```

`ligature toolchain check` rechecks the entry exists, is tested/selectable,
matches the declared verifier, has a compatible `cargo-creusot` /
`creusot-std` pair, matches an optional `lock_id`, and matches every
matrix-pinned node and input edge in an optional committed `flake.lock`.
Extra project-local flake inputs are allowed. A Verus selection may add
`"nix": { "lockfile": "flake.lock" }`; a Creusot 0.16 selection pins the
retained store `lock_id` and the tag-locked flake inputs, and does not declare
a separate project `flake.lock`. Nothing in the check writes a file or invokes
Nix.

## Reproducible Creusot Nix identity

The selectable Creusot entry records the exact content-addressed store/source
identity that the measured control used, built from the signed `v0.16.0` tag
because the release publishes no binaries:

- wrapper `/nix/store/3hc4m7904xyyljk1kzgxgciar7mcflv3-creusot-wrapped`,
  NAR hash `sha256-mism3q3W9keGgmu6H4vaZLylX32WgsOaFrOT7XDDplM=`;
- source `/nix/store/4xs01z9hjc4kxgbn74sxpvgcjzyjvs4v-creusot-source`,
  NAR hash `sha256-TA3mG6s/Q/O6s4UtP+TAvOVrc/oLqmNM0458x1Jsu3o=`,
  content address `fixed:r:sha256:0ymvdi9cfz4fsd667ahbz9rnprdwq3j3ybc5nfxg6hrzmcdyc3ac`;
- the matching `creusot-std 0.16.0` source is the same retained source
  identity.

The entry also records the locked `nixpkgs`, `rust-overlay`, `crane` and
`flake-parts` inputs from the tag's committed `flake.lock`. The store/source
NAR hashes are local outputs of that exact tag plus those inputs, not a
downstream binary release. `ligature toolchain lock --entry <id>` prints
`ligature.toolchain-lock.v1` with that store identity and a `lock_id` computed
over the canonical record; `toolchain plan --entry <id> --json` prints the
same identity in a selection envelope. A project can pin `lock_id` in its
descriptor. `toolchain check` refuses a declared `nix.lockfile` for an entry
that retains no flake lock document, rather than silently ignoring it; the
0.16.0 entry keeps the store identity and the locked inputs instead.

The Verus entry does publish a flake-derived identity: its nixpkgs input is
locked by revision and NAR hash, and its release zip is pinned by a
fixed-output hash. `toolchain check` compares every matrix-pinned node and
input edge in a committed `flake.lock`; extra project-local inputs are
allowed.

A future Ligature release publishes a new matrix as a reviewed build input.
It must not edit or relabel an already-attested zipapp: the old artifact's
matrix digest and evidence hashes are part of its identity.

## Evidence

Retained evidence lives under
[`docs/verifier-compatibility-evidence/`](verifier-compatibility-evidence/).
The original pilot record is
[`LIGATURE-VERIFIER-COMPATIBILITY.md`](verifier-compatibility-evidence/LIGATURE-VERIFIER-COMPATIBILITY.md);
the probe results and version logs are linked from each matrix entry with
their exact SHA-256. A release bundles those files and recomputes their
hashes during `version --verify`/`doctor`.

A future Ligature release publishes a new matrix as a reviewed build input.
It must not edit or relabel an already-attested zipapp: the old artifact's
matrix digest and evidence hashes are part of its identity.
