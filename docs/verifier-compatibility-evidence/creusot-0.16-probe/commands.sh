#!/bin/sh
# Re-create the Creusot 0.16.0 compatibility probes from the upstream tag.
# The release ships no binaries, so build it from source with the tag's flake.
set -eu

TAG=v0.16.0
COMMIT=bd2a1c60706e73bbf0ab720f2399467d5d22ec8c
WORK=${WORK:-/tmp/opencode/creusot-build}
PROBE=${PROBE:-/tmp/opencode/creusot-probe-016}
WRAPPER=${WRAPPER:-$WORK/result}

git clone --branch "$TAG" --depth 1 https://github.com/creusot-rs/creusot.git "$WORK/creusot"
test "$(git -C "$WORK/creusot" rev-parse HEAD)" = "$COMMIT"

# Alt-Ergo 2.6.4 is marked unfree upstream; allow it for this local build only.
( cd "$WORK/creusot" && NIXPKGS_ALLOW_UNFREE=1 nix build .#default --impure --out-link "$WRAPPER" )
"$WRAPPER/bin/cargo-creusot" creusot version

# Positive fixture: a real proof obligation.
mkdir -p "$PROBE/crate/src"
cp "$(dirname "$0")/positive-fixture.rs" "$PROBE/crate/src/lib.rs"
cp "$WRAPPER/why3find.json" "$PROBE/crate/why3find.json"
cat > "$PROBE/crate/Cargo.toml" <<'EOF'
[package]
name = "ligature_creusot_probe"
version = "0.1.0"
edition = "2021"

[dependencies]
creusot-std = "0.16.0"

[lints.rust]
unexpected_cfgs = { level = "warn", check-cfg = ['cfg(creusot)'] }
EOF
( cd "$PROBE/crate" && PATH="$WRAPPER/bin:$PATH" CARGO_HOME="$PROBE/cargo-home" \
    "$WRAPPER/bin/cargo-creusot" creusot -- --locked --offline )

# Negative fixture: the same tool must reject a deliberately false postcondition.
mkdir -p "$PROBE/negative/src"
cp "$(dirname "$0")/negative-fixture.rs" "$PROBE/negative/src/lib.rs"
cp "$WRAPPER/why3find.json" "$PROBE/negative/why3find.json"
sed 's/ligature_creusot_probe/ligature_creusot_negative/' \
    "$PROBE/crate/Cargo.toml" > "$PROBE/negative/Cargo.toml"
if ( cd "$PROBE/negative" && PATH="$WRAPPER/bin:$PATH" CARGO_HOME="$PROBE/cargo-home" \
    "$WRAPPER/bin/cargo-creusot" creusot -- --locked --offline ); then
    echo "negative fixture unexpectedly passed" >&2
    exit 1
fi
