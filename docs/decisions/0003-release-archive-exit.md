# Decision 0003 — Fail publication when a requested archive cannot be written

Accepted 2026-12-17 for issue #313.

A release needs both the comparison report and the bundle hashes. A warning
alone allowed publication without that evidence. Reusing exit 1 or 2 would
make an archive failure indistinguishable from a blocked comparison or an
input error.

The standalone corpus gate therefore returns 3 if an explicit `--archive`
write fails, even when the comparison itself passed. It preserves the
original verdict in any report it could write. An optional `--out` failure
still emits a warning. The exit codes of `ligature check` are unchanged.

Release automation must stop on any nonzero result. For exit 3, choose a
writable archive directory and rerun the [release gate](../release-process.md).
