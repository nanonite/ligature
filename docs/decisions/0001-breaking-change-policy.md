# Decision record 0001: exit-code and severity-escalation changes are breaking

- **Status:** Accepted
- **Date:** 2026-11-25
- **Issue:** chainlink #227 (follow-up to #225/#226)
- **Policy:** [`docs/release-process.md`](../release-process.md) §3

## Context

The 1.6.0 upgrade shipped two undeclared behavior changes that only a
prior-release oracle could see:

- #226: on `icl-creusot-verus@5ab82c3`, `check --json` moved from exit 0 with
  186 findings and 0 high findings to exit 1 with 168 high findings. One rule
  (#211's G1b rationale provenance rule) rewrote 168 findings in a single
  pilot.
- #225: the `crypto-mixed@fb63f8e` report claimed an exit-code change that did
  not exist. `check` exited 0 under both 1.5.2 and 1.6.0 on the same tree; the
  exit 1 came from `write-set-check` on two untracked files, and the old text
  preview hid the two high write-set findings behind the first 20 findings.

The test suite pinned current behavior, so a deliberate or accidental change
passed it by definition. Neither case was visible under a behavior heading in
the 1.6.0 changelog. A reviewer reading only `check` text could not see the
#225 cause at all.

## Decision

1. An exit-code change or a severity escalation (raw finding severity or
   normalized `check` severity) is a breaking change.
2. A release containing one must ship:
   - a dedicated `### Changed (behavior)` changelog heading, separate from
     ordinary `### Changed`,
   - migration guidance naming the command or edit that repairs a workspace,
   - a decision record under `docs/decisions/`, and
   - a cross-release diff showing exactly which pilots change.
3. Release prep runs the deterministic repo-hosted corpus gate
   (`scripts/release_diff_corpus.py`) and may supplement it with
   `scripts/release_diff.py` over pinned external pilot repositories. Every
   difference in exit code, `result.conditions`, or finding
   `(severity, gate_id, subject, dedup_key)` must map to a changelog entry or
   decision record. An unmapped difference, an execution error or an unused
   allowlist entry blocks the release.
4. The expensive Kani/Verus revalidation stays out of the default lane and is
   opt-in (`--revalidate`), so a policy diff is not confused with verifier
   availability.

## Rejected alternatives

- **Treat only rule changes as breaking.** Rejected: #226 changed no rule yet
  rewrote 168 findings; severity and exit code are what workspace owners see.
- **Compare only finding counts.** Rejected: a severity escalation can keep
  counts identical while turning a passing check into a blocking one.
- **Trust the report's claimed cause.** Rejected: #225's premise was false.
  The note must be written against a reproduced diff, not an issue summary.
- **Run the full corpus in default CI.** Rejected: real pilots and verifier
  toolchains are too expensive and environment-dependent. The hermetic
  synthetic-repo/fake-binary tests pin the gate's mechanics; release prep runs
  the real corpus.

## Consequences

- The gate needs a corpus file whose roots come from the corpus or environment,
  never a local path committed to the repository.
- Release managers must keep the allowlist current; unused entries are
  reported and block publication (chainlink #302) so stale allowances do not
  become permanent.
- De-escalations are not breaking but are still differences that must be
  mapped, because an unexplained de-escalation can hide a weakened gate.
- `check` gained an explicit `--no-revalidate` opt-out so the gate can hold
  verifier availability constant; its default behavior is unchanged.
