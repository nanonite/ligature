#!/usr/bin/env bash
# Reproduce the chainlink #250 captures with the pinned Verus build.
#
# The wrapper below was the install on this host; `which cargo-verus` did not
# find it on PATH. It execs the real binary recorded in verus-identity.txt.
set -euo pipefail

VERUS="${VERUS:-$(command -v verus || true)}"
[ -n "$VERUS" ] || { echo "set VERUS to the pinned verus binary (see verus-identity.txt)" >&2; exit 2; }
OUT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

run() {
  local name="$1"
  set +e
  "$VERUS" --crate-type=lib "$OUT/$name.rs" \
    --output-json > "$OUT/$name.stdout.json" 2> "$OUT/$name.stderr.txt"
  local code=$?
  set -e
  printf '%s: exit %s\n' "$name" "$code"
}

run coverage_call_requires
run coverage_copied_requires
run coverage_internal_assert
run call_requires_forward
run call_requires_reverse
run trait_requires_forward
run trait_requires_reverse
run coverage_sibling_module
run coverage_sibling_module_public

# Internal VIR dump that contains the target's requires expression.
"$VERUS" --crate-type=lib "$OUT/coverage_copied_requires.rs" \
  --log vir-simple --log vir-option=no_span > /dev/null 2> "$OUT/vir-log.stderr.txt"

# --export is bincode, not JSON.
"$VERUS" --crate-type=lib "$OUT/coverage_copied_requires.rs" \
  --export "$OUT/copied.export" > "$OUT/export.stdout.txt" 2> "$OUT/export.stderr.txt"
file "$OUT/copied.export" > "$OUT/export-file.txt"
ls -l "$OUT/copied.export" >> "$OUT/export-file.txt"
od -An -tx1 -N16 "$OUT/copied.export" > "$OUT/export-first-bytes.txt"
rm -f "$OUT/copied.export"
