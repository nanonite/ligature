# Verifier-run version record — export and evidence check v1.0

Pilot for chainlink #256. A native verifier run already records everything a
later comparison needs (`docs/verifier-run-schema.json`, `scripts/verifier_run.py`).
This read-only layer adds only the two questions a common version record must
answer without guessing:

1. **Which artifact is this?** `artifact_id`, scoped to the selected workspace
   and built from the recorded `run_root`, `work_package`, `verifier` and
   `run_id`. The recorded root spelling is preserved verbatim, including an
   absolute custom output root.
2. **Which producer build wrote it?** `producer_version`, populated only from
   that run's own digest-matching `producer-provenance.json`, never from the
   exporter's build, a neighboring `dist/PROVENANCE.json`, the verifier version
   or the toolchain.

The native `schema_version` and native `revision` are preserved. The v1.0
native format has no revision field, so the export says `"revision": null`.

```sh
python3 scripts/verifier_run_export.py export \
  --workspace . --run ci/results/verifier-runs/WP-DEMO/creusot/run-1 \
  > /path/you/choose/run-1.export.json

python3 scripts/verifier_run_export.py check \
  --workspace . --run ci/results/verifier-runs/WP-DEMO/creusot/run-1 \
  --expected /path/you/choose/run-1.export.json
```

`--run` accepts either a `run.json` or its run directory. `export` always prints
the artifact JSON to stdout. `--out` is refused with an actionable message;
use shell redirection if you want to retain the document. Shell redirection is
performed before Ligature starts and may overwrite or create any path, so
choosing a safe destination is the caller's responsibility. `check --json`
prints the evidence report. Exit codes are `0` for a complete match, `1` for a
mismatch or an incomplete check, and `2` for usage or an unreadable/invalid
record or export. The export shape is pinned by
`docs/verifier-run-export-schema.json`.

These commands were introduced after the 1.6.7 bundle. Source-checkout users
of the earlier `--out` pilot must remove that option and retain stdout themselves.

The exporter writes nothing to disk: it cannot validate, protect, create, rename
or replace a redirected destination. Avoid redirecting to the run record,
recorded input/output paths, lockfile, producer provenance, configuration, or
Cargo cache. The `check --expected` option remains available for comparing a
retained export on a later invocation.

## Export

The export carries the native configuration digest, every recorded
`input_hashes` path and digest with its resolution base (`workspace` or
`absolute`), the lockfile path/hash from `configuration` even when it also
appears in `input_hashes`, and the cache listing digest separately as cache
metadata. `record.sha256` covers the exact `run.json` file bytes, including
whitespace and the final newline.

A schema-valid historical record that fails today's `run-verifier --check`
still exports. Export is a description, not an approval; it does not replace
the current verifier-run check, verifier/toolchain pins, release behavior
gates or the human release review.

### Producer provenance

`run-verifier` writes `producer-provenance.json` at the root of a new run
directory only when the running build is a verified packaged Ligature build
(`scripts/adjudicator.py`). The document records the product version, bundle
content hash, and the build's source commit/dirty state when present, including
the recorded working-tree diff hash for a dirty build. It is bound into the
existing v1.0 `outputs` list before `run.json` is published, so no schema
change and no user-supplied provenance file are involved.

Runs from an unattested source checkout remain exportable with
`producer_version: null`. The export's `producer` block distinguishes:

- `match`: the listed output exists and its bytes match the bound SHA-256;
- `mismatch`: the listed output exists but no longer matches its bound digest;
- `unavailable`: no output is listed, the file is missing/unreadable, or a
  digest-matching document names no product version.

## Evidence check

`check` recomputes the native configuration digest from the configuration
payload using the run writer's compact, sorted UTF-8 JSON rules (including the
same optional `extra_args`/`why3find` handling). It hashes file-backed inputs
as raw bytes, resolves workspace-relative input/lockfile/cache paths under the
selected workspace, resolves run outputs and `producer-provenance.json`
relative to the selected run directory, and allows the selected run directory
as the second base for generated inputs. Exact absolute input paths are used
as recorded.

A relative path that escapes its resolution base, a symlink (which the
verifier excludes from evidence), or an unreadable/missing file is
`unavailable` — never `match`. Every check reports its recorded path identity
and expected digest even when the evidence cannot be read. A mismatch fails
the check. Missing, unreadable or unresolvable evidence makes the check
incomplete.

The cache check uses the native listing digest over sorted relative paths and
file sizes. A match establishes only names and sizes: a same-size content edit
leaves it unchanged, so no cache match implies content verification.

## Policy boundary

- The raw `run.json` digest computed without a retained export is a baseline
  only. A prior-integrity claim requires a previously retained expected digest.
- Export and evidence comparison confer no current policy approval or
  assurance admission.
- Both commands are read-only: the selected record and its evidence files are
  never modified.
- The pilot is scoped to the Ligature verifier-run format and workflow.
