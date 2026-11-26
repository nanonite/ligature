# Release process and cross-release behavior gate — v1.0 (chainlink #227)

This is the release-prep checklist for Ligature itself. It extends
[`docs/packaging.md`](packaging.md) §5 (building a release) with the checks a
release must pass before it is published, and it makes the breaking-change
policy for `check` behavior explicit.

The gate is release-prep tooling, not a default-CI lane: it runs real released
binaries over real pilot trees. The cheap, hermetic part of the same contract
is pinned by `tests/test_release_diff.py`, which uses synthetic git repositories
and fake binaries that print canned `check --json` documents.

## 1. Build the candidate bundle

```sh
python3 scripts/build_zipapp.py --out dist
sha256sum dist/ligature.pyz
```

Record the source commit and `source_dirty` from `dist/PROVENANCE.json`. A
release build should be clean; `build_zipapp.py` records dirtiness rather than
refusing, so the release manager must read it.

## 2. Run the cross-release behavior diff

Compare the previous released bundle with the candidate over the pinned pilot
corpus:

```sh
python3 scripts/release_diff.py \
  --baseline releases/v1.6.5/ligature.pyz \
  --candidate dist/ligature.pyz \
  --corpus /path/outside/the/repo/release-corpus.json \
  --allowlist release-diff-allowlist.json \
  --out build/release-diff.json
```

Exit codes:

| code | meaning |
|---|---|
| 0 | every project's behavior is unchanged, or every difference is allowlisted |
| 1 | an unmapped difference, or a pilot could not be exported/run |
| 2 | usage, corpus, allowlist, or input-bundle error |

The report is machine-readable JSON. Per project it records the process exit
code, `result.conditions`, and every finding keyed by
`(severity, gate_id, subject, dedup_key)`. Differences are classified as
`exit-code`, `condition-added`, `condition-removed`, `severity-change`
(with `direction: escalation` or `de-escalation`), `finding-added`,
`finding-removed`, or `run-error`.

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
    "commit": "c5a378d"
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
cannot leak between them.

### Revalidation

Kani/Verus revalidation is **off by default**. When a bundle supports
`check --no-revalidate`, the gate passes it; `--revalidate` opts back in for a
run that must also compare verifier availability. A bundle that predates the
flag is still run (the report records
`no_revalidate_supported: false` for it), because the gate must be able to
compare against older releases.

### Allowlist

Every difference must map to a changelog entry or a decision record. An
unmapped difference blocks the release. The repository-level allowlist is
[`release-diff-allowlist.json`](../release-diff-allowlist.json); its shape is:

```json
{
  "schema_version": "1.0",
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
that matches nothing is reported under `unused_allowlist_entries` so stale
allowances are visible; it does not fail the gate by itself.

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
- [ ] Corpus contains every pinned pilot (`name`, `root`/`root_env`, `commit`,
      `descriptor`), with at least one fixture per release for the hermetic
      test path.
- [ ] `python3 scripts/release_diff.py ...` exits 0, or every nonzero
      difference is allowlisted and reviewed.
- [ ] Every exit-code change and severity escalation has a
      `### Changed (behavior)` entry with migration guidance and a linked
      decision record.
- [ ] Allowlist entries cite the release's changelog entry (and a decision
      record when breaking); there are no unexplained stale entries.
- [ ] `python3 -m pytest -q` passes.
