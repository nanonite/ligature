# Release process and cross-release behavior gate — v1.1 (chainlink #227/#302)

This is the release-prep checklist for Ligature itself. It extends
[`docs/packaging.md`](packaging.md) §5 (building a release) with the checks a
release must pass before it is published, and it makes the breaking-change
policy for `check` behavior explicit.

The release-blocking gate is hermetic and repo-hosted: committed golden
project inputs are materialized into deterministic temporary Git repositories
and run through the previous and candidate bundles with revalidation off.
External pilots remain supplemental coverage, not a prerequisite for running
the gate. The cheap mechanics are also pinned by `tests/test_release_diff.py`.

## 1. Build the candidate bundle

```sh
python3 scripts/build_zipapp.py --out dist
sha256sum dist/ligature.pyz
```

Record the source commit and `source_dirty` from `dist/PROVENANCE.json`. A
release build should be clean; `build_zipapp.py` records dirtiness rather than
refusing, so the release manager must read it.

## 2. Run the cross-release behavior diff

### Repo-hosted deterministic corpus (release-blocking)

```sh
python3 scripts/release_diff_corpus.py \
  --baseline releases/v1.8.5/ligature.pyz \
  --candidate dist/ligature.pyz \
  --allowlist release-diff-corpus-allowlist.json \
  --archive build/release-archive
```

The corpus gate uses its own allowlist,
[`release-diff-corpus-allowlist.json`](../release-diff-corpus-allowlist.json),
and passes `--scope repo-corpus` to the shared diff engine. External pilots use
[`release-diff-allowlist.json`](../release-diff-allowlist.json) (scope
`pilot`), so a reviewed pilot-only entry never makes the corpus gate fail as
unused and vice versa.

The golden inputs live under
`tests/fixtures/release_diff/repo_corpus/cases/`:
`clean`, `blocking-protected-write`, `warning`, `invalid-descriptor` and
`stale-evidence`. `manifest.json` records the frozen Git metadata (branch,
author/committer names and emails, commit timestamp, message) and
`expected.json` pins the baseline release identity (`version`, artifact
`sha256` and attested `content_hash`), each case's input tree hash, per-file
hashes, Git commit and expected baseline `check --json` observation (exit
code, conditions and finding fingerprints). The script materializes the inputs
into fresh temporary repositories without using ambient Git identity, hooks,
filters or paths; regeneration must reproduce every pinned value exactly. A
supplied baseline whose release identity differs from the pin blocks the gate
with exit 1, even when all observations coincide; the message names the
pinned and supplied bundles and says to re-pin after publishing.

A deliberate fixture update or baseline rollover is regenerated and reviewed
with `scripts/release_diff_corpus.py --baseline <published-bundle>
--update-expected`, which runs that bundle on both sides. Regeneration must
succeed before `expected.json` is written; a failed regeneration preserves the
existing pins. `--update-expected` is a re-pin, never a verification: it refuses
`--candidate`, `--out` and `--archive`, and verification never regenerates
pins automatically. Review observation changes separately from unexpected
input-hash changes, commit the pins, then rerun the gate normally.

Each case runs through `scripts/release_diff.py` with revalidation off
(`check --no-revalidate`), and each bundle first installs its own fresh
export: a corpus entry with `{"reinstall": {"mode": "port", "name": "alpha"}}`
runs that bundle's `init --mode port --name alpha`, while an export that
already carries `ci/manifest/installation.json` is re-pinned with that
bundle's `migrate --upgrade` when the bundle advertises the command. A corpus
entry can opt out of automatic re-pinning with `"reinstall": null` or
`{"reinstall": {"mode": "none"}}`. If a bundle does not advertise
`migrate --upgrade` or its `migrate --help` probe fails, the skipped re-pin is
recorded in the project's `reinstall_skipped` entries with distinct
`not-advertised` and `probe-failed` reasons (and in the summary output), never
silently dropped. This is the chosen fix for the #301 finding
that a workspace installed by one release diffed as unmapped
`gate_integrity_failed` / `exit-code 1<->5` / `high gate-integrity:@adjudicator`
differences under the other release. Reinstall is deterministic, so the
corpus needs no standing allowlist entry for that expected difference.

The gate writes `release-diff.json` plus `bundle-hashes.json` (both bundles'
artifact SHA-256 and attested `content_hash`, and the corpus/allowlist hashes)
into the `--archive` directory, including a minimal blocked report and the
bundle hashes when regeneration, fixture/git materialization or bundle input
fails before a full report is produced; the same blocked report is written to
`--out` when given, replacing any stale report from an earlier run so a
consumer cannot read an old pass for a blocked run. An unwritable `--out` path
only emits a warning and never replaces the original error or exit code. If an
explicitly requested `--archive` cannot be written (including the minimal
blocked archive on an early failure), the gate still reports its verdict and
the original error or warning, but exits `3` rather than `0`/`1`/`2`, so a run
missing the archived `release-diff.json` and `bundle-hashes.json` audit trail
is never mistaken for a complete one. **Publication is
blocked** on any of:

* an execution error (a project could not be exported, installed, or checked),
* an unmapped difference, or
* an unused allowlist entry,

and likewise on a golden-corpus regeneration or baseline-observation identity
mismatch. If any project errors, `release_diff.py` reports allowlist entries
that matched nothing as `unevaluated_allowlist_entries` instead of
`unused_allowlist_entries`: the execution error still blocks with exit 1, the
ambiguous entries are not also blamed as stale, and stale-entry detection
resumes on the next clean run. Entries that already matched remain used.
Exit codes: `0` pass; `1` gate blocked; `2` usage, fixture, corpus or bundle
input error; `3` an explicitly requested `--archive` could not be written (the
gate verdict is still reported).

### Supplemental external pilots

Compare additional real pilot repositories with the same gate:

```sh
python3 scripts/release_diff.py \
  --baseline releases/v1.8.5/ligature.pyz \
  --candidate dist/ligature.pyz \
  --corpus /path/outside/the/repo/release-corpus.json \
  --allowlist release-diff-allowlist.json \
  --out build/release-diff.json
```

The shared engine defaults to the `pilot` allowlist scope. Pilot allowlist
entries are only exercised when the supplemental external pilot run happens;
the repo-hosted corpus gate checks only its dedicated corpus file and does not
validate pilot entries.

Exit codes:

| code | meaning |
|---|---|
| 0 | every project's behavior is unchanged, or every difference is allowlisted, with no unused allowlist entries |
| 1 | an unmapped difference, an execution/reinstall error, or an unused allowlist entry (unmatched entries are reported as unevaluated when a project errors; the error still blocks) |
| 2 | usage, corpus, allowlist, or input-bundle error |

The report is machine-readable JSON. Per project it records the process exit
code, `result.conditions`, and every finding keyed by
`(severity, gate_id, subject, dedup_key)`. Differences are classified as
`exit-code`, `condition-added`, `condition-removed`, `severity-change`
(with `direction: escalation` or `de-escalation`), `finding-added`,
`finding-removed`, or `run-error`. The report also records each bundle's
file `sha256`, `version`, attested `content_hash` and
`no_revalidate_supported` flag.

### Corpus

A corpus file is release input, not a source-checkout file. It contains one
record per pinned pilot:

```json
[
  {
    "name": "crypto-mixed",
    "root_env": "LIGATURE_PILOT_CRYPTO_MIXED",
    "commit": "fb63f8e",
    "descriptor": "project-descriptor.json"
  },
  {
    "name": "tinyxml2-creusot-kani",
    "root": "../pilots/tinyxml2-creusot-kani",
    "commit": "c5a378d",
    "reinstall": {"mode": "port", "name": "tinyxml2"}
  }
]
```

`root_env` names an environment variable holding the pilot root; `root` is an
absolute path, a path relative to the corpus file, or a string containing
`$VAR`/`${VAR}` references. A pilot root is **never** hardcoded in this
repository. The checked-in example under
`tests/fixtures/release_diff/corpus.example.json` uses `root_env` only and
`commit: "HEAD"` because its synthetic repository is created at test time; a
real release corpus must pin a commit hash, never a moving ref.

Each pilot is exported with `git archive <commit>` into a fresh temporary
directory per binary. The gate never writes to the pilot working tree, and the
baseline and candidate runs never share an export, so revalidation writes
cannot leak between them. With the per-binary reinstall step, an input made by
`init --mode port` is initialized by the same bundle that checks it rather
than inheriting `ci/manifest/installation.json`'s pin from whichever release
built the committed workspace.

### Revalidation

Kani/Verus revalidation is **off by default**. When a bundle supports
`check --no-revalidate`, the gate passes it; `--revalidate` opts back in for a
run that must also compare verifier availability. A bundle that predates the
flag is still run (the report records
`no_revalidate_supported: false` for it), because the gate must be able to
compare against older releases.

### Allowlist

Every difference must map to a changelog entry or a decision record. An
unmapped difference blocks the release, and so does an unused entry. The two
gates have separate allowlist files with disjoint review lifecycles:

* [`release-diff-allowlist.json`](../release-diff-allowlist.json) is for
  supplemental external pilots (`scope: "pilot"`). Its entries are only
  exercised when the external pilot run actually runs.
* [`release-diff-corpus-allowlist.json`](../release-diff-corpus-allowlist.json)
  is for the deterministic repo-hosted corpus (`scope: "repo-corpus"`), and is
  the corpus gate's default.

The optional file-level `scope` must be `pilot` or `repo-corpus`; an unknown
scope, or a scope that does not match the gate (including the swapped or
empty allowlist file), exits 2. Legacy files with no `scope`, bare lists and
unversioned objects are accepted as pilot-only. The shape is:

```json
{
  "schema_version": "1.0",
  "scope": "pilot",
  "entries": [
    {
      "id": "226-g1b-rationale",
      "project": "icl-creusot-verus",
      "kind": "severity-change",
      "gate_id": "g1b",
      "subject": "crate::item",
      "dedup_key": "g1b:...",
      "from": "info",
      "to": "high",
      "changelog": "1.6.0",
      "decision_record": "docs/decisions/0001-breaking-change-policy.md",
      "note": "why this difference is deliberate"
    }
  ]
}
```

Every entry must name at least a `changelog` or a `decision_record`. Fields
that are present constrain the match; absent fields are wildcards. An entry
that matches nothing is reported under `unused_allowlist_entries` and exits 1
(blocking publication), so stale allowances cannot linger unnoticed. If any
project errored, unmatched entries are reported under
`unevaluated_allowlist_entries` instead (counted separately in `summary`, and
shown in the human report); the execution error still exits 1.

## 3. Breaking-change policy

An **exit-code change** or a **severity escalation** is a breaking change.
This includes both a finding's raw severity and `check`'s normalized severity
(for example, an error-severity G1b finding normalizing to high and setting
`blocking_findings`). An `info -> high` change counts even when the underlying
rule is unchanged: #226 rewrote 168 findings in one pilot that way.

A release that contains a breaking change must:

1. use a dedicated `### Changed (behavior)` heading in `CHANGELOG.md` under
   that release, separate from ordinary `### Changed`;
2. include migration guidance: the exact command or edit a workspace owner
   must run, and what disappears when they do;
3. link a decision record under `docs/decisions/` that states the rule, why it
   is deliberate, and what was rejected; and
4. include the cross-release diff report (or its summary and the projects it
   names) showing exactly which pilots change and how.

Non-breaking differences still need an allowlist entry, but may cite only a
changelog entry. Severity de-escalations are not breaking, but they are still
differences and must be mapped; an unexplained de-escalation can hide a
weakened gate.

**Verify the claimed change before writing the note.** #225 is the cautionary
case: the reported exit 1 was not caused by `check` at all. The old text
preview printed a medium G14 finding and cut off the two high write-set
findings that actually set `blocking_findings`; both binaries exited 1 for
`write-set-check` on the same upgraded workspace. The changelog entry had to
document both the renderer fix and the falsified premise, not invent an
exit-code policy change.

The decision record for this policy is
[`docs/decisions/0001-breaking-change-policy.md`](decisions/0001-breaking-change-policy.md).

## 4. Release checklist

- [ ] Candidate built from a clean tree; `PROVENANCE.json` commit and
      `source_dirty` recorded.
- [ ] Repo-hosted golden corpus gate
      (`scripts/release_diff_corpus.py --archive <dir>`) exits 0: no
      execution errors, no unmapped differences, no unused entries in
      `release-diff-corpus-allowlist.json`, and the supplied baseline matches
      the identity pinned in `expected.json`; regeneration reproduces the
      pinned input hashes/commits and baseline observations.
- [ ] `release-diff.json` and `bundle-hashes.json` are archived with the
      release record (bundle SHA-256 plus attested content hash, and the
      corpus allowlist hash).
- [ ] External pilots, when run as supplemental coverage, also exit 0 or
      every difference is allowlisted and reviewed; no stale allowlist entry
      remains.
- [ ] Every exit-code change and severity escalation has a
      `### Changed (behavior)` entry with migration guidance and a linked
      decision record.
- [ ] Allowlist entries cite the release's changelog entry (and a decision
      record when breaking); there are no unused entries.
- [ ] After publishing the release, roll the pins forward with
      `python3 scripts/release_diff_corpus.py --baseline releases/<new-version>/ligature.pyz --update-expected`
      (the published bundle runs on both sides), review the observation
      changes separately from any unexpected input-hash changes, commit the
      `expected.json` pins in their own reviewed commit, then rerun the corpus
      gate normally and confirm it exits 0.
- [ ] `python3 -m pytest -q` passes.
