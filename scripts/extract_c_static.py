#!/usr/bin/env python3
"""Coarse C_static extraction: the minimum viable realized-call extractor.

plan.md §9, chainlink #24. Produces one docs/callsite-schema.json report
per crate: the call sites discovered in that crate's sources, each with a
source-level method identity for the caller, a stable call-site location,
and an HONEST resolution class.

What this is, exactly
---------------------
A *syntactic* extractor: a Rust lexer (comments, all string/char/raw/byte
literal forms, lifetimes) followed by a brace-depth structural pass that
tracks `impl`/`fn` context, then a token-level classification of each call
expression. It is deliberately NOT a regex over raw source -- a regex
cannot tell `foo(` inside a string literal from a real call, cannot pair
`impl` with the block it opens, and cannot walk back over a turbofish.
plan.md §9's coarse *compiler-backed* extractor, and MIR after it, remain
future work for release-critical clusters or disputed edges.

Because it has no name resolution and no types, it never claims soundness:
every report it writes carries `extractor_backing: syntactic` and
`completeness_claim: discovered-lower-bound`, which the schema itself
enforces as a pair (chainlink #24: "no regex-only completeness claim").
The reporting rule that follows from that is plan.md §9's own: **"all
discovered call sites resolved"**, never "all call sites resolved" -- see
scripts/gate_r1_g16.py, which owns the reporting side.

Scoping: C is a relation between *local concept operations*, so the concept
universe is every type with an `impl` block in the scanned sources plus every
concept whose receiverless free-function operation resolves to a module-scope
function in this owner's source (chainlink #260). A call that cannot reach any
of those -- `HashMap::new()`, an undeclared free function, another crate's API
-- is out of C's domain and is counted in out_of_scope_call_sites, not tiered
as an unresolved edge. Tiering every std call `medium` would bury the real
dispatch risk in noise, which is the same paralysis plan.md §9.1 rejects a
blanket `unresolved > 0 -> block` for.

Classification (plan.md §9's three classes, exactly):

  definite-direct-call    `Type::m(..)` / `Self::m(..)` / `self.m(..)`
                          where the concept is local and owns `m`; also a
                          direct or imported call to a declared module
                          free-function operation.
  possible-dispatch       `expr.m(..)` where `m` is a local concept
                          method name but the receiver's type is unknown.
                          The method name is recorded; a concept is NOT
                          invented for it.
  unresolved-indirect-call `f(..)` / `expr(..)` where the callee cannot be
                          named at all -- a bare binding is
                          indistinguishable from a fn pointer or closure
                          without name resolution, unless a `use` or module
                          identity resolves it to a declared operation.

Risk tiers: the extractor only ever emits `medium` with
`risk_tier_source: extractor-default`. It has no basis for critical/high,
and emitting `low` would silently accept a limitation nobody looked at.
Moving a tier is a human decision carrying its own review block; `--previous`
carries such human tiers across a re-extraction by callsite_id, which is
deterministic for unchanged source.

Callee shape (chainlink #107): a `definite-direct-call` also records what
its CALLEE's own body is, because R1's disposition for a cross-concept
call absent from I turns on exactly that (a callee that cannot carry a
boundary is drift worth reporting but not a blocker; one that can is a
block). The shape is computed here from the callee's source and pinned to
that body's token hash, then RE-DERIVED by scripts/validate_callsites.py
G1b against the same source -- computed, never stored-and-trusted, the same
discipline `callsite_coverage` already gets. See classify_callee_shape()
for the grammar and its stated residual; anything the grammar does not
positively prove is `general`, which is the blocking half.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import warnings
from dataclasses import dataclass, field, replace
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python 3.10
    import tomli as tomllib  # type: ignore[no-redef]

EXTRACTOR_NAME = "coarse-syntactic-callgraph"
EXTRACTOR_VERSION = "0.4.12"
EXTRACTOR_BACKING = "syntactic"
COMPLETENESS_CLAIM = "discovered-lower-bound"

SUPPORTED_CALL_FORMS = [
    "associated-path-call",
    "self-method-call",
    "inherent-method-call-by-name",
    "module-free-function-call",
]
UNSUPPORTED_CALL_FORMS = [
    "macro-expanded-call",
    "generated-code",
    "ffi-callback",
    "call-to-non-local-type",
]
SCANNED_ITEM_KINDS = ["inherent-impl-method", "trait-impl-method"]

DEFAULT_RISK_TIER = "medium"

CONCEPT_RE = re.compile(r"^[A-Z][A-Za-z0-9]*$")
METHOD_RE = re.compile(r"^[a-z][a-z0-9_]*$")

# Idents that can precede `(` without being a call.
NON_CALL_IDENTS = {
    "if", "while", "for", "match", "return", "in", "as", "else", "let",
    "loop", "move", "unsafe", "where", "fn", "impl", "struct", "enum",
    "trait", "mod", "use", "pub", "const", "static", "type", "ref",
    "break", "continue", "yield", "await", "dyn", "and", "or", "not",
}


class ExtractionError(Exception):
    pass


# --------------------------------------------------------------------------
# Lexing
# --------------------------------------------------------------------------

def strip_noncode(src: str) -> str:
    """Blank out comments and every literal form, preserving length and
    newlines so line numbers and offsets stay exact.

    This is the step a regex-only extractor skips, and the reason it
    cannot make an honest completeness statement: `"foo(bar)"` inside a
    string, a `//` commented-out call, and a `'a` lifetime all look like
    code to a pattern match. Handles: line comments, nested block
    comments, `"..."`, `b"..."`, raw strings with any hash count
    (`r#"..."#`, `br##"..."##`), char and byte-char literals, and
    lifetimes (which are NOT char literals and must not open one)."""
    out = list(src)
    i = 0
    n = len(src)

    def blank(start: int, end: int) -> None:
        for k in range(start, min(end, n)):
            if out[k] != "\n":
                out[k] = " "

    while i < n:
        c = src[i]
        if c == "/" and i + 1 < n and src[i + 1] == "/":
            j = src.find("\n", i)
            j = n if j == -1 else j
            blank(i, j)
            i = j
            continue
        if c == "/" and i + 1 < n and src[i + 1] == "*":
            depth = 1
            j = i + 2
            while j < n and depth:
                if src.startswith("/*", j):
                    depth += 1
                    j += 2
                elif src.startswith("*/", j):
                    depth -= 1
                    j += 2
                else:
                    j += 1
            blank(i, j)
            i = j
            continue
        # raw strings: r"..." / r#"..."# / br##"..."##
        raw = re.match(r"(?:b?r)(#*)\"", src[i:])
        if raw and (i == 0 or not (src[i - 1].isalnum() or src[i - 1] == "_")):
            hashes = raw.group(1)
            terminator = '"' + hashes
            j = src.find(terminator, i + raw.end())
            j = n if j == -1 else j + len(terminator)
            blank(i, j)
            i = j
            continue
        if c == '"' or (c == "b" and i + 1 < n and src[i + 1] == '"'):
            j = i + (1 if c == '"' else 2)
            while j < n:
                if src[j] == "\\":
                    j += 2
                    continue
                if src[j] == '"':
                    j += 1
                    break
                j += 1
            blank(i, j)
            i = j
            continue
        if c == "'" or (c == "b" and i + 1 < n and src[i + 1] == "'"):
            start = i + (1 if c == "'" else 2)
            # A lifetime is `'ident` NOT followed by a closing quote. A
            # char literal is `'x'` or `'\n'`. Getting this backwards
            # swallows arbitrary code between two lifetimes.
            rest = src[start:]
            if src[start:start + 1] == "\\":
                j = start + 2
                while j < n and src[j] != "'":
                    j += 1
                j = min(j + 1, n)
            else:
                m = re.match(r"[A-Za-z_][A-Za-z0-9_]*", rest)
                if m and not rest[m.end():m.end() + 1] == "'":
                    i = start + m.end()  # lifetime: leave it as code
                    continue
                j = start + 1
                if j < n and src[j] == "'":
                    j += 1
                else:
                    i = start
                    continue
            blank(i, j)
            i = j
            continue
        i += 1
    return "".join(out)


@dataclass(frozen=True)
class Token:
    kind: str  # "ident" | "num" | "punct"
    text: str
    line: int
    start: int


_TOKEN_RE = re.compile(
    r"""
      (?P<ident>[A-Za-z_][A-Za-z0-9_]*)
    | (?P<num>[0-9][0-9A-Za-z_.]*)
    | (?P<punct>::|->|=>|\S)
    """,
    re.VERBOSE,
)


def tokenize(code: str) -> list[Token]:
    tokens: list[Token] = []
    line = 1
    pos = 0
    for match in _TOKEN_RE.finditer(code):
        line += code.count("\n", pos, match.start())
        pos = match.start()
        kind = match.lastgroup
        tokens.append(Token(kind, match.group(), line, match.start()))
    return tokens


# --------------------------------------------------------------------------
# Structural pass
# --------------------------------------------------------------------------

@dataclass
class MethodSpan:
    concept: str
    method: str
    sig_start: int  # token index of the `fn` keyword
    start: int  # token index of the body's opening brace
    end: int    # token index of the body's closing brace


def _impl_type(tokens: list[Token], i: int) -> tuple[str | None, int]:
    """Given the index of an `impl` ident, return (base type name, index of
    the token that opens its block, or -1). Skips the generic parameter
    list so `impl<T> Foo<T>` is Foo and not T, and honours a top-level
    `for` so `impl Trait for Foo` is Foo and not Trait."""
    j = i + 1
    angle = 0
    if j < len(tokens) and tokens[j].text == "<":
        angle = 1
        j += 1
        while j < len(tokens) and angle:
            if tokens[j].text == "<":
                angle += 1
            elif tokens[j].text == ">":
                angle -= 1
            elif tokens[j].text == ">>":
                angle -= 2
            j += 1
    header_start = j
    angle = 0
    brace = -1
    for_at = -1
    while j < len(tokens):
        text = tokens[j].text
        if text == "<":
            angle += 1
        elif text == ">":
            angle -= 1
        elif text == "for" and angle == 0 and for_at == -1:
            for_at = j
        elif text == "{" and angle == 0:
            brace = j
            break
        elif text == ";" and angle == 0:
            return None, -1
        j += 1
    if brace == -1:
        return None, -1
    scan_from = for_at + 1 if for_at != -1 else header_start
    name: str | None = None
    k = scan_from
    while k < brace:
        if tokens[k].kind == "ident":
            name = tokens[k].text
            # a path keeps walking (`crate::model::Foo`), a generic stops
            if k + 1 < brace and tokens[k + 1].text == "::":
                k += 2
                continue
            break
        if tokens[k].text in {"&", "mut"} or tokens[k].kind == "punct":
            k += 1
            continue
        k += 1
    return name, brace


def _matching_brace(tokens: list[Token], open_index: int) -> int:
    depth = 0
    for k in range(open_index, len(tokens)):
        if tokens[k].text == "{":
            depth += 1
        elif tokens[k].text == "}":
            depth -= 1
            if depth == 0:
                return k
    return len(tokens) - 1


def find_method_spans(
    tokens: list[Token], declared: list[tuple[str, str]] | None = None
) -> list[MethodSpan]:
    """Every `fn` whose immediately enclosing item is an `impl` block on a
    concept-shaped type. A nested `fn`, a trait's default body, and an
    `impl` on a non-concept-shaped type (`impl Trait for &str`) are all
    deliberately excluded -- their calls are counted as unattributed
    rather than attributed to a method identity that doesn't exist.

    `declared`, when given, receives every impl-level method-shaped
    `(concept, method)` name this pass saw -- including one whose body it
    could not locate. Those names exist in the source even when the
    extractor cannot index their body, and callers use the list to report a
    call to one as unresolved rather than letting it disappear into
    out_of_scope (#170)."""
    spans: list[MethodSpan] = []
    i = 0
    while i < len(tokens):
        token = tokens[i]
        if token.kind == "ident" and token.text == "impl" and (
            i == 0 or tokens[i - 1].text not in {"::", "."}
        ):
            name, brace = _impl_type(tokens, i)
            if brace == -1:
                i += 1
                continue
            end = _matching_brace(tokens, brace)
            if name is not None and CONCEPT_RE.match(name):
                spans.extend(_methods_in_impl(tokens, name, brace + 1, end, declared))
            i = end + 1
            continue
        i += 1
    return spans


def _methods_in_impl(
    tokens: list[Token],
    concept: str,
    start: int,
    end: int,
    declared: list[tuple[str, str]] | None = None,
) -> list[MethodSpan]:
    spans: list[MethodSpan] = []
    i = start
    depth = 0
    while i < end:
        text = tokens[i].text
        if text == "{":
            depth += 1
        elif text == "}":
            depth -= 1
        elif depth == 0 and tokens[i].kind == "ident" and text == "fn":
            if i + 1 < end and tokens[i + 1].kind == "ident":
                method = tokens[i + 1].text
                body = _find_body(tokens, i + 2, end)
                if METHOD_RE.match(method):
                    if declared is not None:
                        declared.append((concept, method))
                    if body != -1:
                        close = _matching_brace(tokens, body)
                        spans.append(MethodSpan(concept, method, i, body, close))
                        i = close
        i += 1
    return spans


def _find_body(tokens: list[Token], start: int, end: int) -> int:
    """The `{` opening this fn's body, or -1 for a bodyless signature (a
    trait requirement) -- whose `;` must not leak into the next block.

    A `;` only ends the signature at the top level of the type, so every
    nested type form has to be tracked: `(...)` for tuples and `Fn(..)`
    bounds, `<...>` for generics, and `[...]` for ARRAY TYPES. The last one
    is chainlink #170: `-> [u8; 16]` is a ubiquitous crypto return type,
    and treating its `;` as the end of the signature silently dropped the
    method -- as a caller AND as a callee. A `{` is likewise only the body
    when it is not nested inside one of those forms (a const-generic
    expression such as `[u8; { N + 1 }]`)."""
    angle = 0
    paren = 0
    bracket = 0
    for k in range(start, end):
        text = tokens[k].text
        if text == "(":
            paren += 1
        elif text == ")":
            paren -= 1
        elif text == "[":
            bracket += 1
        elif text == "]":
            bracket -= 1
        elif text == "<":
            angle += 1
        elif text == ">":
            angle -= 1
        elif text == ";" and paren == 0 and bracket == 0 and angle == 0:
            return -1
        elif text == "{" and paren == 0 and bracket == 0 and angle == 0:
            return k
    return -1


# --------------------------------------------------------------------------
# Module free functions and their concept operations (chainlink #260)
# --------------------------------------------------------------------------

# A `#[path = "..."]` attribute is a string literal, so the normal token
# stream has it blanked. Module discovery therefore reads the raw source for
# this one attribute; every other decision still comes from the lexer.
_PATH_ATTRIBUTE_RE = re.compile(r'#\s*\[\s*path\s*=\s*"([^"]+)"\s*\]')
_SIG_NAME_RE = re.compile(r"\bfn\s+([A-Za-z_][A-Za-z0-9_]*)")
_PATH_FOLLOWED_BY_MOD_RE = re.compile(
    r"\s*(?:#\s*\[[^\]]*\]\s*)*(?:pub(?:\s*\([^)]*\))?\s+)?"
    r"mod\s+[A-Za-z_][A-Za-z0-9_]*\s*;"
)


@dataclass(frozen=True)
class FreeFunction:
    """A module-level Rust function, with the source identity that keeps two
    owners of the same file apart: its own module path and the owner's file."""

    name: str
    module: tuple[str, ...]
    path: Path
    inline_depth: int
    # The crate target (lib, a bin, ...) whose module tree this function
    # belongs to. Rust compiles each target as its own crate, so names never
    # resolve across targets (chainlink #263).
    target: Path | None = None


@dataclass(frozen=True)
class ConceptOperation:
    concept: str
    method: str
    spec_path: Path


@dataclass
class ModuleUses:
    """The names one module has in scope: explicit `use` bindings (alias ->
    path) and every glob import's base path. Globs are a list, not one slot,
    because Rust permits several (`use a::*; use b::*;`) and a name may be
    reachable through any of them."""

    aliases: dict[str, tuple[str, ...]] = field(default_factory=dict)
    globs: list[tuple[str, ...]] = field(default_factory=list)


@dataclass(frozen=True)
class Placement:
    """Where one source file sits inside one crate target's module tree."""

    target: Path
    module: tuple[str, ...]
    ranges: list[tuple[int, int, tuple[str, ...]]]


@dataclass
class SourceLayout:
    sources: list[Path]
    free_functions: list[FreeFunction]
    # target root -> module path -> imports in scope
    uses_by_module: dict[Path, dict[tuple[str, ...], ModuleUses]]
    # file -> one placement per target whose module tree reaches it. A file
    # declared as a module by both `lib.rs` and `main.rs` is walked once per
    # target, so each target indexes and resolves its own copy (#265).
    placements: dict[Path, list[Placement]]


def _source_sort_key(path: Path, crate_root: Path) -> str:
    return Path(os.path.relpath(path, crate_root)).as_posix()


def _within_workspace(candidate: Path, workspace_root: Path | None) -> bool:
    if workspace_root is None:
        return True
    return candidate == workspace_root or workspace_root in candidate.parents


def _path_module_target(
    source: Path,
    declared: str,
    workspace_root: Path | None,
    base_dir: Path | None = None,
) -> Path | None:
    """Resolve one `#[path = "..."]` value against its declaring file.

    Both the module walk and source discovery call this, so a target that
    is outside the workspace is refused in exactly one place and cannot
    enter one view of the source tree while the other ignores it."""
    candidate = ((base_dir if base_dir is not None else source.parent) / declared).resolve()
    if not _within_workspace(candidate, workspace_root):
        return None
    return candidate


def _path_attribute_before(
    raw: str, stripped: str, position: int
) -> str | None:
    """The `#[path = "..."]` value that governs the item at `position`.

    `raw` carries the string literal; `stripped` is the same length with
    comments and literals blanked. A match counts only when its `#` survives
    stripping, so a commented-out attribute cannot steer the module walk
    even though the regex reads the raw text. A `;` or brace between the
    attribute and the item means it belongs to an earlier item."""
    found = None
    for match in _PATH_ATTRIBUTE_RE.finditer(raw, 0, position):
        if match.start() >= len(stripped) or stripped[match.start()] != "#":
            continue
        between = stripped[match.end():position]
        if any(char in between for char in ";{}"):
            continue
        found = match.group(1)
    return found


def _discover_source_files(crate_root: Path, workspace: Path | None = None) -> list[Path]:
    """The crate's source set: one view shared by extraction and G1b.

    Every `.rs` file under the crate directory is always included. Files
    outside that directory join only when the module walk follows a
    `#[path]` to them, so a `#[path]` in a file the walk never reaches cannot
    add a file (#261), while a source the walk does reach stays in the
    binding (#262).
    """
    return _source_layout(crate_root, workspace).sources


def _glob_source_files(crate_root: Path) -> list[Path]:
    """Every `.rs` file under the crate root (chainlink #260).

    A `#[path]` source outside the crate directory is added by the module
    walk in `_source_layout`, not here.
    """
    crate_root = crate_root.resolve()
    if not crate_root.is_dir():
        raise ExtractionError(f"crate root does not exist or is not a directory: {crate_root}")
    return sorted(
        {p.resolve() for p in crate_root.glob("**/*.rs") if p.is_file()},
        key=lambda p: _source_sort_key(p, crate_root),
    )


def _child_module_file(
    path: Path,
    name: str,
    raw: str,
    stripped: str,
    mod_token_start: int,
    inline_path: tuple[str, ...] = (),
    workspace_root: Path | None = None,
    mod_rs: bool = False,
) -> tuple[Path, bool] | None:
    if mod_rs:
        base = path.parent
    else:
        base = path.with_suffix("")
    base = base.joinpath(*inline_path)
    declared = _path_attribute_before(raw, stripped, mod_token_start)
    if declared is not None:
        # rustc resolves a #[path] relative to the declaring file's directory
        # at the top level, but under the inline module's directory when the
        # `mod x;` sits inside an inline module (chainlink #261).
        candidate = _path_module_target(
            path, declared, workspace_root, base if inline_path else None
        )
        if candidate is not None and candidate.is_file():
            # A file loaded through #[path] is a module root of its own:
            # rustc resolves its child modules beside it (`shared/inner.rs`,
            # not `shared/codec/inner.rs`), so its own `mod x;` must see the
            # same layout (chainlink #262).
            return candidate, True
        return None
    # An ordinary `mod x;` is the crate's own source: the workspace bound is a
    # `#[path]` rule only, so a symlinked crate keeps its children (#261).
    for candidate in (base / f"{name}.rs", base / name / "mod.rs"):
        resolved = candidate.resolve()
        if resolved.is_file():
            return resolved, resolved.name == "mod.rs"
    return None


def _parse_use_tree(
    text: str,
) -> tuple[dict[str, tuple[str, ...]], list[tuple[str, ...]]]:
    """`use a::b::{c, d as e, *};` -> (alias -> path, glob base paths).

    Deliberately the same small grammar scripts/scope_analysis.py uses; a
    `use` this cannot read contributes no binding rather than a guessed one.
    A `*` inside braces (`use a::{b, *};`) is kept as a glob base just like a
    trailing `a::*`, and multiple globs stay separate rather than overwriting
    one another."""
    text = re.sub(r"\s*::\s*", "::", text.strip())
    if not text:
        return {}, []
    if text == "*":
        return {}, [()]
    if text.endswith("::*"):
        return {}, [tuple(segment for segment in text[:-3].split("::") if segment)]
    if "{" in text:
        before, inside = text.split("{", 1)
        inside = inside.rsplit("}", 1)[0]
        base = tuple(segment for segment in before.split("::") if segment)
        aliases: dict[str, tuple[str, ...]] = {}
        globs: list[tuple[str, ...]] = []
        parts: list[str] = []
        depth = 0
        current: list[str] = []
        for char in inside:
            if char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
            if char == "," and depth == 0:
                parts.append("".join(current))
                current = []
            else:
                current.append(char)
        if current:
            parts.append("".join(current))
        for part in parts:
            part_aliases, part_globs = _parse_use_tree(part)
            for alias, path in part_aliases.items():
                aliases[alias] = base + path
            for glob in part_globs:
                globs.append(base + glob)
        return aliases, globs
    alias_match = re.search(r"\s+as\s+", text)
    if alias_match:
        path = text[:alias_match.start()]
        alias = text[alias_match.end():]
        segments = tuple(segment for segment in path.strip().split("::") if segment)
        return ({alias.strip(): segments} if alias.strip() else {}), []
    segments = tuple(segment for segment in text.split("::") if segment)
    return ({segments[-1]: segments} if segments else {}), []


def _walk_module_scope(
    tokens: list[Token],
    start: int,
    end: int,
    module: tuple[str, ...],
    path: Path,
    raw: str,
    stripped: str,
    inline_depth: int,
    inline_path: tuple[str, ...],
    reachable: bool,
    workspace_root: Path | None,
    free_functions: list[FreeFunction],
    uses_by_module: dict[tuple[str, ...], ModuleUses],
    children: list[tuple[Path, tuple[str, ...], bool]],
    module_ranges: list[tuple[int, int, tuple[str, ...]]],
    mod_rs: bool,
) -> None:
    uses = uses_by_module.setdefault(module, ModuleUses())
    module_ranges.append((start, end, module))
    i = start
    while i < end:
        text = tokens[i].text
        if text == "mod" and i + 1 < end and tokens[i + 1].kind == "ident":
            name = tokens[i + 1].text
            following = tokens[i + 2].text if i + 2 < end else ""
            if following == "{":
                close = _matching_brace(tokens, i + 2)
                _walk_module_scope(
                    tokens, i + 3, close, module + (name,), path, raw, stripped,
                    inline_depth + 1, inline_path + (name,), reachable,
                    workspace_root, free_functions, uses_by_module, children,
                    module_ranges, mod_rs,
                )
                i = close + 1
                continue
            if following == ";" and reachable:
                child = _child_module_file(
                    path, name, raw, stripped, tokens[i].start, inline_path,
                    workspace_root, mod_rs,
                )
                if child is not None:
                    children.append((child[0], module + (name,), child[1]))
                i += 3
                continue
            i += 1
            continue

        if text == "impl":
            _name, brace = _impl_type(tokens, i)
            if brace != -1:
                i = _matching_brace(tokens, brace) + 1
                continue
            i += 1
            continue

        if text == "trait":
            j = i + 1
            angle = 0
            while j < end:
                if tokens[j].text == "<":
                    angle += 1
                elif tokens[j].text == ">":
                    angle -= 1
                elif tokens[j].text == "{" and angle == 0:
                    j = _matching_brace(tokens, j)
                    break
                elif tokens[j].text == ";" and angle == 0:
                    break
                j += 1
            i = j + 1
            continue

        if text == "fn" and i + 1 < end and tokens[i + 1].kind == "ident":
            name = tokens[i + 1].text
            body = _find_body(tokens, i + 2, end)
            if body != -1:
                close = _matching_brace(tokens, body)
                if reachable and METHOD_RE.match(name):
                    free_functions.append(FreeFunction(name, module, path, inline_depth))
                i = close + 1
                continue
            i += 1
            continue

        if text == "use":
            j = i + 1
            statement: list[Token] = []
            depth = 0
            while j < end:
                if tokens[j].text == "{":
                    depth += 1
                elif tokens[j].text == "}":
                    depth -= 1
                elif tokens[j].text == ";" and depth == 0:
                    break
                statement.append(tokens[j])
                j += 1
            rendered = " ".join(token.text for token in statement)
            aliases, globs = _parse_use_tree(rendered)
            uses.aliases.update(aliases)
            for glob in globs:
                if glob not in uses.globs:
                    uses.globs.append(glob)
            i = j + 1
            continue

        if text in {"struct", "enum", "union", "type", "const", "static"}:
            j = i + 1
            while j < end:
                if tokens[j].text == "{":
                    j = _matching_brace(tokens, j) + 1
                    break
                if tokens[j].text == ";":
                    j += 1
                    break
                j += 1
            i = j
            continue

        i += 1


def _separate_crate_source(path: Path, crate_root: Path) -> bool:
    """`tests/`, `examples/` and `benches/` directly under the crate root, or
    under a directory that is itself a crate root (holds a `Cargo.toml`,
    `lib.rs` or `main.rs`), are separate crates in rustc, never a library
    target's entry. A workspace member that merely lives in a directory
    named `examples` is not (#269, #271)."""
    try:
        parts = path.relative_to(crate_root).parts
    except ValueError:
        return False
    base = crate_root
    for part in parts[:-1]:
        if part in ("tests", "examples", "benches") and (
            base == crate_root
            or any((base / name).is_file() for name in ("Cargo.toml", "lib.rs", "main.rs"))
        ):
            return True
        base = base / part
    return False


def _cargo_entry_paths(crate_root: Path) -> list[Path]:
    """`[lib] path` and `[[bin]] path` files from Cargo.toml that exist inside
    the crate root (#269)."""
    try:
        data = tomllib.loads((crate_root / "Cargo.toml").read_bytes().decode("utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return []
    tables = [data["lib"]] if isinstance(data.get("lib"), dict) else []
    if isinstance(data.get("bin"), list):
        tables += [t for t in data["bin"] if isinstance(t, dict)]
    found: list[Path] = []
    for table in tables:
        value = table.get("path")
        if isinstance(value, str):
            try:
                candidate = (crate_root / value).resolve()
                if candidate.is_file() and candidate.is_relative_to(crate_root):
                    found.append(candidate)
            except (OSError, ValueError, RuntimeError):
                continue
    return found


def _source_layout(crate_root: Path, workspace: Path | None = None) -> SourceLayout:
    crate_root = crate_root.resolve()
    workspace_root = workspace.resolve() if workspace is not None else None
    sources = _glob_source_files(crate_root)
    free_functions: list[FreeFunction] = []
    uses_by_target: dict[Path, dict[tuple[str, ...], ModuleUses]] = {}
    placements: dict[Path, list[Placement]] = {}

    roots = [
        candidate
        for candidate in (
            crate_root / "src" / "lib.rs",
            crate_root / "src" / "main.rs",
            crate_root / "lib.rs",
            crate_root / "main.rs",
        )
        if candidate.is_file()
    ]
    # `src/bin/*.rs` and `src/bin/*/main.rs` are entry points too. A crate
    # with only bin targets has no lib/main root, so without these its
    # `#[path]` modules would never be walked (#262).
    bin_dir = crate_root / "src" / "bin"
    if bin_dir.is_dir():
        roots.extend(
            sorted(
                path
                for path in [*bin_dir.glob("*.rs"), *bin_dir.glob("*/main.rs")]
                if path.is_file()
            )
        )

    # Each entry-point root is its own target: rustc compiles a lib and every
    # bin as separate crates, so their module trees and names never mix
    # (chainlink #263). `queue` items are (path, module, mod_rs, target).
    queue: list[tuple[Path, tuple[str, ...], bool, Path]] = []
    if roots:
        # A Cargo.toml `[lib]`/`[[bin]]` path is an entry beside the standard
        # roots too (#269).
        ordered = [root.resolve() for root in roots]
        ordered += sorted(
            {p for p in _cargo_entry_paths(crate_root) if p not in ordered},
            key=lambda path: _source_sort_key(path, crate_root),
        )
        for resolved in ordered:
            queue.append((resolved, (), True, resolved))
    else:
        # No standard entry point. Entries are the `[lib]`/`[[bin]]` paths
        # Cargo.toml declares plus any `lib.rs`/`main.rs` the crate glob finds
        # outside `tests/`, `examples/` and `benches/` (each a separate crate).
        # Each is its own target with the root module. Nothing else is queued,
        # so the `mod` walk alone places the remaining files; an orphan or a
        # stray `mod.rs` is unreached. A crate with no entry at all has no
        # targets, so every file is reported in `unreached_sources` (#268,
        # #269).
        entries = {
            path.resolve()
            for path in sources
            if path.name in ("lib.rs", "main.rs")
            and not _separate_crate_source(path, crate_root)
        }
        entries.update(_cargo_entry_paths(crate_root))
        for entry in sorted(entries, key=lambda path: _source_sort_key(path, crate_root)):
            queue.append((entry, (), True, entry))

    visited: set[tuple[Path, Path]] = set()
    while queue:
        path, module, mod_rs, target = queue.pop(0)
        if (target, path) in visited:
            continue
        visited.add((target, path))
        ranges: list[tuple[int, int, tuple[str, ...]]] = []
        placements.setdefault(path, []).append(Placement(target, module, ranges))
        try:
            raw = path.read_text()
        except (OSError, UnicodeDecodeError):
            continue
        stripped = strip_noncode(raw)
        tokens = tokenize(stripped)
        children: list[tuple[Path, tuple[str, ...], bool]] = []
        found: list[FreeFunction] = []
        _walk_module_scope(
            tokens, 0, len(tokens), module, path, raw, stripped, 0, (), True,
            workspace_root, found, uses_by_target.setdefault(target, {}), children,
            ranges, mod_rs,
        )
        free_functions.extend(replace(function, target=target) for function in found)
        for child, child_module, child_mod_rs in children:
            if (target, child) not in visited:
                queue.append((child, child_module, child_mod_rs, target))

    reachable = set(placements)
    sources = sorted(set(sources) | reachable, key=lambda p: _source_sort_key(p, crate_root))
    return SourceLayout(
        sources, free_functions, uses_by_target, placements
    )


def _free_function_index(free_functions: list[FreeFunction]) -> dict[tuple[tuple[str, ...], str], list[FreeFunction]]:
    index: dict[tuple[tuple[str, ...], str], list[FreeFunction]] = {}
    for function in free_functions:
        index.setdefault((function.module, function.name), []).append(function)
    return index


def _free_path_lookup(
    index: dict[tuple[tuple[str, ...], str], list[FreeFunction]],
    path: tuple[str, ...],
) -> list[FreeFunction]:
    if not path:
        return []
    return index.get((path[:-1], path[-1]), [])


def _resolve_free_function(
    index: dict[tuple[tuple[str, ...], str], list[FreeFunction]],
    uses: ModuleUses,
    module: tuple[str, ...],
    path: tuple[str, ...],
) -> list[FreeFunction]:
    """Resolve a call path or a bare imported name to its local free
    function(s). `#[path]` owners keep their own module tree, so the same
    text in two crates never resolves across owners.

    A bare name follows Rust's own order: the call site's module item, then
    an explicit `use`, then every glob import. It never falls back to a
    crate-root function that was not imported -- that fallback was a guess,
    not source identity, and it silently bound an unrelated root function
    from a nested module."""
    if not path:
        return []
    if len(path) == 1:
        name = path[0]
        same_module = _free_path_lookup(index, (*module, name))
        if same_module:
            return same_module
        if name in uses.aliases:
            return _resolve_free_function(
                index, ModuleUses(), module, uses.aliases[name]
            )
        glob_matches: list[FreeFunction] = []
        for base in uses.globs:
            glob_matches.extend(
                _resolve_free_function(index, ModuleUses(), module, (*base, name))
            )
        unique: list[FreeFunction] = []
        for match in glob_matches:
            if match not in unique:
                unique.append(match)
        return unique
    if path[0] == "crate":
        return _free_path_lookup(index, path[1:])
    if path[0] == "self":
        return _free_path_lookup(index, (*module, *path[1:]))
    if path[0] == "super":
        base = list(module)
        index_at = 0
        while index_at < len(path) and path[index_at] == "super":
            base = base[:-1]
            index_at += 1
        return _free_path_lookup(index, (*base, *path[index_at:]))
    relative = _free_path_lookup(index, (*module, *path))
    if relative:
        return relative
    return _free_path_lookup(index, path)


def _path_segments(tokens: list[Token], head: int) -> tuple[str, ...]:
    segments = [tokens[head].text]
    index = head
    while index >= 2 and tokens[index - 1].text == "::" and tokens[index - 2].kind == "ident":
        segments.insert(0, tokens[index - 2].text)
        index -= 2
    return tuple(segments)


def _signature_params(rust_sig: str) -> str | None:
    """The text after the parameter list's `(`, skipping an optional generic
    parameter list (`fn mask<T: Copy>(x: T)`). A signature without a readable
    `fn name...(` returns None.

    Inside the generic list, a `>` that is part of a closure return arrow
    (`Fn(u32) -> u32`), a fat arrow (`=>`) or a comparison (`>=`) does not
    close an angle bracket. Counting it would leave the scan past the real
    parameter list and make a valid free function look like a method."""
    match = re.search(r"\bfn\s+[A-Za-z_][A-Za-z0-9_]*", rust_sig)
    if not match:
        return None
    i = match.end()
    n = len(rust_sig)
    while i < n and rust_sig[i].isspace():
        i += 1
    if i < n and rust_sig[i] == "<":
        depth = 0
        while i < n:
            char = rust_sig[i]
            if char == "<":
                depth += 1
            elif char == ">":
                previous = rust_sig[i - 1] if i else ""
                following = rust_sig[i + 1] if i + 1 < n else ""
                if previous == "-" or previous == "=" or following == "=":
                    i += 1
                    continue
                depth -= 1
                if depth == 0:
                    i += 1
                    break
            i += 1
        while i < n and rust_sig[i].isspace():
            i += 1
    if i < n and rust_sig[i] == "(":
        return rust_sig[i + 1:]
    return None


def _signature_has_receiver(rust_sig: str) -> bool:
    """Whether a parsed query signature takes a receiver.

    An unparseable signature is NOT silently treated as a receiver: the
    caller reports a diagnostic and skips it, because guessing would either
    hide a free-function operation or bind a method as one."""
    params = _signature_params(rust_sig)
    if params is None:
        return False
    params = params.lstrip()
    if re.match(r"&\s*(?:'[A-Za-z_][A-Za-z0-9_]*\s*)?(?:mut\s+)?self\b", params):
        return True
    return bool(re.match(r"(?:mut\s+)?self\b", params))


def _concept_spec_files(directory: Path) -> list[tuple[Path, dict]]:
    if not directory.is_dir():
        return []
    found: list[tuple[Path, dict]] = []
    for path in sorted(directory.glob("*.json")):
        if path.name.startswith("_"):
            continue
        try:
            data = json.loads(path.read_text())
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict) or not isinstance(data.get("concept"), str):
            continue
        if not isinstance(data.get("queries"), list) and not isinstance(data.get("commands"), list):
            continue
        found.append((path, data))
    return found


def _recursive_concept_spec_files(directory: Path) -> list[tuple[Path, dict]]:
    if not directory.is_dir():
        return []
    found: list[tuple[Path, dict]] = []
    for path in sorted(directory.rglob("*.json")):
        relative = path.relative_to(directory)
        if any(part.startswith("_") for part in relative.parts):
            continue
        try:
            data = json.loads(path.read_text())
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict) or not isinstance(data.get("concept"), str):
            continue
        if not isinstance(data.get("queries"), list) and not isinstance(data.get("commands"), list):
            continue
        found.append((path, data))
    return found


def _is_under_specs_dir(path: Path, owner: Path) -> bool:
    try:
        path.relative_to(owner / "specs")
    except ValueError:
        return False
    return True


def _specs_level(path: Path, search_root: Path) -> Path:
    """The `specs/` directory a concept file belongs to inside an explicit
    search root. A file directly in the root uses the root itself; otherwise
    the nearest `specs` ancestor up to (but not past) the root."""
    if path.parent == search_root:
        return search_root
    for parent in path.parents:
        if parent == search_root:
            break
        if parent.name == "specs":
            return parent
    return path.parent


def _score_specs_levels(
    candidates: list[tuple[Path, dict]], crate_root: Path, search_root: Path
) -> list[tuple[int, Path, dict]]:
    """Score each candidate spec by how near its `specs/` level is to the
    crate being extracted (longer shared path = nearer).

    An explicit search root can contain both `crate/specs/codec.json` and a
    workspace-level `specs/codec.json`. Shadowing is applied per operation in
    `_concept_operations`: a nearer declaration of a function wins over a
    farther one, but an operation declared only at a farther level is kept
    (chainlink #261)."""
    scored: list[tuple[int, Path, dict]] = []
    for path, data in candidates:
        level = _specs_level(path, search_root).resolve()
        try:
            common = Path(os.path.commonpath((str(level), str(crate_root))))
            score = len(common.parts)
        except ValueError:
            score = -1
        scored.append((score, path, data))
    return scored


@dataclass(frozen=True)
class _OperationDeclaration:
    """One `(concept, method)` candidate before de-duplication and shadowing.

    `bindable` is whether the declaration can bind a free function: its
    signature parses and has no receiver. The signature text is kept so the
    surviving declaration can report an unparseable one after the fact."""

    score: int
    operation: ConceptOperation
    bindable: bool
    unparseable: bool
    rust_sig: str


def _concept_operations(
    crate_root: Path,
    workspace: Path,
    specs_search_root: Path | None,
    skipped: list[str] | None = None,
) -> list[ConceptOperation]:
    """Concept operations owned by the crate being extracted.

    An explicit `specs_search_root` wins over the default upward walk, so a
    narrower root cannot be shadowed by a broader ancestor `specs/`. Within
    that root, concepts must still belong to this crate (a spec directly in
    the root, or one under this crate's own `specs/` tree). Only without an
    explicit root does the nearest crate-local `specs/` directory win, so
    `leveldb-verus` binds its own `StorageCodec` operations rather than the
    sibling Kani `Codec` declarations for the same shared source.

    Shadowing is per method name over *all* declarations, including ones
    that cannot bind: the nearest declaration of a name wins even when it is
    an `&self` method or has an unparseable signature, and only then are
    non-bindable declarations dropped. That keeps a farther receiverless
    function from binding when the nearest declaration of its name is a
    method (#262). Duplicate `(concept, method)` declarations are resolved
    by score first, so a farther file that happens to sort earlier cannot
    displace the nearer one, and a score tie prefers a bindable declaration
    over an `&self` or unparseable one (#264). Receiver-taking signatures
    are skipped: they are methods, not module free functions. Diagnostics
    are emitted only for the nearest declaration of each name, so a
    duplicate that lost to a nearer declaration is not reported as skipped
    and one declaration produces one entry (#264)."""
    crate_root = crate_root.resolve()
    stop = workspace.resolve()

    def owned_specs(search_root: Path) -> list[tuple[Path, dict]]:
        candidates = _recursive_concept_spec_files(search_root)
        owners = [crate_root, *crate_root.parents]
        return [
            (path, data)
            for path, data in candidates
            if path.parent == search_root
            or any(_is_under_specs_dir(path, owner) for owner in owners)
        ]

    specs: list[tuple[Path, dict]] = []
    scores: dict[Path, int] = {}
    if specs_search_root is not None:
        root = specs_search_root.resolve()
        scored = _score_specs_levels(owned_specs(root), crate_root, root)
        specs = [(path, data) for _score, path, data in scored]
        scores = {path: score for score, path, _data in scored}
    if not specs:
        directory = crate_root
        while True:
            specs = _concept_spec_files(directory / "specs")
            if specs:
                break
            if directory == stop or directory.parent == directory:
                specs = []
                break
            directory = directory.parent
    if not specs:
        specs = _concept_spec_files(stop / "specs")

    # (concept, method) -> candidate declaration. The highest-scored
    # declaration of each pair is the one that may bind, so a farther
    # duplicate cannot win just because it sorts first. On a score tie a
    # bindable declaration beats a non-bindable one, so a command-style
    # `&self` declaration can no longer block the receiverless query for the
    # same concept.
    declarations: dict[tuple[str, str], _OperationDeclaration] = {}
    for path, data in specs:
        score = scores.get(path, 0)
        concept = data.get("concept")
        if not isinstance(concept, str) or not CONCEPT_RE.match(concept):
            continue
        for section in ("queries", "commands"):
            entries = data.get(section)
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, dict) or not isinstance(entry.get("rust_sig"), str):
                    continue
                rust_sig = entry["rust_sig"]
                match = _SIG_NAME_RE.search(rust_sig)
                if not match:
                    continue
                method = match.group(1)
                if not METHOD_RE.match(method):
                    continue
                unparseable = _signature_params(rust_sig) is None
                bindable = not unparseable and not _signature_has_receiver(rust_sig)
                key = (concept, method)
                existing = declarations.get(key)
                if existing is None or _declaration_wins(
                    (score, bindable, not unparseable, path), existing
                ):
                    declarations[key] = _OperationDeclaration(
                        score,
                        ConceptOperation(concept, method, path),
                        bindable,
                        unparseable,
                        rust_sig,
                    )

    # Shadow over every declaration of a method name, not just bindable ones.
    nearest: dict[str, int] = {}
    for declaration in declarations.values():
        method = declaration.operation.method
        nearest[method] = max(nearest.get(method, declaration.score), declaration.score)

    # Diagnostics describe only the declaration that survives de-duplication
    # and shadowing -- the nearest declaration of each method name. A farther
    # duplicate a nearer one displaced is not reported, and one surviving
    # declaration yields at most one warning and one skipped entry.
    surviving: list[ConceptOperation] = []
    for declaration in declarations.values():
        operation = declaration.operation
        if declaration.score != nearest[operation.method]:
            continue
        if declaration.unparseable:
            if skipped is not None:
                skipped.append(f"{operation.concept}.{operation.method}")
            warnings.warn(
                f"concept operation {operation.concept}.{operation.method} in "
                f"{operation.spec_path} has an unparseable rust_sig "
                f"{declaration.rust_sig!r}; skipping it",
                RuntimeWarning,
                stacklevel=2,
            )
        if declaration.bindable:
            surviving.append(operation)
    return surviving


def _declaration_wins(candidate: tuple, existing: "_OperationDeclaration") -> bool:
    """Whether `candidate` (score, bindable, parseable, spec path) displaces
    `existing`: nearer first, then bindable, then parseable, and finally the
    smaller spec path so the choice never depends on file order (#266)."""
    score, bindable, parseable, path = candidate
    current = (
        existing.score,
        existing.bindable,
        not existing.unparseable,
    )
    if (score, bindable, parseable) != current:
        return (score, bindable, parseable) > current
    return str(path) < str(existing.operation.spec_path)


def _operations_by_name(
    operations: list[ConceptOperation],
) -> dict[str, tuple[ConceptOperation, ...]]:
    grouped: dict[str, list[ConceptOperation]] = {}
    for operation in operations:
        grouped.setdefault(operation.method, []).append(operation)
    return {name: tuple(items) for name, items in grouped.items()}


def _operation_for_free_function(
    function: FreeFunction,
    operations: dict[str, tuple[ConceptOperation, ...]],
) -> ConceptOperation | None:
    """A free function binds to a concept operation only when it is declared
    at module scope in its own file and exactly one concept names it. A
    nested `mod wrong_target` function (inline or a child file module) has a
    different source identity and is not folded into the outer module's
    operation. Ambiguity is judged on the *resolved* function -- two concepts
    naming one operation is ambiguous, but an unrelated same-named function
    in another module does not unbind this one; `_resolve_free_function`
    already chose by module path."""
    if function.inline_depth != 0:
        return None
    candidates = {operation.concept: operation for operation in operations.get(function.name, ())}
    if len(candidates) != 1:
        return None
    return next(iter(candidates.values()))


# --------------------------------------------------------------------------
# Callee shape (chainlink #107)
# --------------------------------------------------------------------------
VALUE_DOMAIN_INQUIRY = "value-domain-inquiry"
GENERAL_CALL = "general"

# Signature tokens that disqualify a value-domain inquiry whatever the body
# says: `unsafe` can do anything at all, `async` can await, and `extern` is
# a foreign ABI whose body is not this source's to read.
SHAPE_BLOCKING_SIGNS = {"unsafe", "async", "extern"}

# The body's keyword vocabulary. Everything else an identifier can be is
# rejected, so a keyword nobody thought of cannot slip in through silence --
# the same closed-grammar discipline scripts/bridge_harness.py takes.
# `if` and `return` are the two that may be followed by `(` without being a
# call; `while`/`for`/`match`/`loop` are absent on purpose, since a loop or
# a match arm is not this shape.
SHAPE_BODY_KEYWORDS = {
    "as", "else", "false", "if", "let", "mut", "return", "self", "Self", "true",
}

# Punctuation a closed boolean expression may contain. Note what is NOT here
# and why: `[`/`]` (indexing can panic), `?` (early return), `->`/`=>`
# (closure/match syntax, whose arms are a different shape), and every
# assignment operator (see _body_is_closed_expression for how `=` is
# distinguished from `==`).
SHAPE_BODY_PUNCT = {
    "{", "}", "(", ")", ",", ";", ".", "::",
    "&", "|", "!", "<", ">", "+", "-", "*", "/", "%", "^",
}

# A cast's target type is an identifier too, and `as` is the one keyword
# that introduces one, so the closed primitive vocabulary is listed rather
# than the (open) set of type names a cast may name.
PRIMITIVE_TYPES = {
    "bool", "char", "str", "f32", "f64",
    "i8", "i16", "i32", "i64", "i128", "isize",
    "u8", "u16", "u32", "u64", "u128", "usize",
}


def method_syntax_hash(tokens: list[Token], span: MethodSpan) -> str:
    """The stable anchor for one method body: a sha256 over its
    comment- and literal-stripped token text, so a reformatting does not
    invalidate it but a change to the body does. The SAME function hashes
    the caller (`source.syntax_hash`) and the callee
    (`callee_shape_evidence.syntax_hash`), which is what lets G1b re-derive
    a recorded classification and check it was computed from this body and
    not some other one."""
    joined = " ".join(t.text for t in tokens[span.start:span.end + 1])
    return "sha256:" + hashlib.sha256(joined.encode()).hexdigest()


def _returns_bool(tokens: list[Token], span: MethodSpan) -> bool:
    """The declared return type is literally `bool`, and the modifiers in
    front of the `fn` keyword are not `unsafe`/`async`/`extern`. Both are
    found in the signature region: the return type at paren depth 0 between
    the `fn` keyword and the body's `{` (so a `->` inside a parameter type
    -- a closure argument, `Fn() -> bool` -- is not mistaken for it), and
    the modifiers by walking back over the contiguous identifiers the
    `fn` keyword sits behind (`pub unsafe const async extern fn`)."""
    paren = 0
    j = span.sig_start - 1
    while j >= 0 and tokens[j].kind == "ident":
        if tokens[j].text in SHAPE_BLOCKING_SIGNS:
            return False
        j -= 1
    for k in range(span.sig_start, span.start):
        text = tokens[k].text
        if text == "(":
            paren += 1
        elif text == ")":
            paren -= 1
        elif text == "->" and paren == 0:
            nxt = tokens[k + 1] if k + 1 < span.start else None
            return nxt is not None and nxt.text == "bool"
    return False


def _is_macro_bang(body: list[Token], i: int) -> bool:
    """`name! (..)`, `name! [..]`, `name! {..}`. A macro is the one way this
    grammar could be handed a body it never saw: its expansion is not in
    the token stream. `matches!`, `debug_assert!` and `unreachable!` are
    therefore disqualifying, exactly as a call is."""
    if i + 1 >= len(body) or body[i + 1].kind != "ident":
        return False
    return i + 2 < len(body) and body[i + 2].text in {"(", "[", "{"}


def _let_bound_indices(body: list[Token]) -> set[int]:
    """Token indices of the names a `let` (or `let mut`) introduces. Both
    halves matter: the name is readable anywhere in the body afterwards, and
    the `=` immediately after it is a BINDING rather than an assignment."""
    indices: set[int] = set()
    for i, token in enumerate(body):
        if token.kind != "ident" or token.text != "let":
            continue
        j = i + 1
        if j < len(body) and body[j].text == "mut":
            j += 1
        if j < len(body) and body[j].kind == "ident":
            indices.add(j)
    return indices


def _is_assignment(body: list[Token], i: int) -> bool:
    """A lone `=` is an assignment; `==`, `!=`, `<=` and `>=` are two tokens
    each (`=`,`=` / `!`,`=` / `<`,`=` / `>`,`=`), so this is the only
    place in the grammar where an assignment can hide."""
    nxt = body[i + 1].text if i + 1 < len(body) else ""
    if nxt == "=":
        return False
    prev = body[i - 1].text if i else ""
    return prev not in {"=", "!", "<", ">"}


def _body_is_closed_expression(tokens: list[Token], span: MethodSpan) -> bool:
    """Every token in this body is one this grammar can account for, and
    nothing in it can call, mutate, panic-by-index, or expand into calls
    the token stream does not contain.

    The names a body may read are exactly the values it was given -- its
    parameters and its `let` bindings (`_local_bindings`, the same helper
    the call classifier uses) -- plus its own fields and constants. A bare
    identifier that is none of those is disqualifying, since no name
    resolution can say what it would have been."""
    body = tokens[span.start + 1:span.end]
    let_bound = _let_bound_indices(body)
    bindings = {body[i].text for i in let_bound} | _local_bindings(tokens, span)
    for i, token in enumerate(body):
        text = token.text
        prev = body[i - 1].text if i else ""
        nxt = body[i + 1].text if i + 1 < len(body) else ""
        if token.kind == "num":
            continue
        if token.kind == "ident":
            if text in SHAPE_BODY_KEYWORDS:
                continue
            if nxt == "(" and text not in {"if", "return"}:
                return False  # a CALL, however it was spelled
            if prev in {".", "::"} or nxt in {".", "::"}:
                continue  # a field or associated name, or a path prefix
            if text.isupper() and any(c.isalpha() for c in text):
                continue  # a CONSTANT: the callee's own data, not code
            if prev == "as" and text in PRIMITIVE_TYPES:
                continue
            if text in bindings:
                continue
            return False  # an unknown identifier is not proof of anything
        if text == "=":
            if i - 1 not in let_bound and _is_assignment(body, i):
                return False
            continue
        if text == "!" and _is_macro_bang(body, i):
            return False
        if text not in SHAPE_BODY_PUNCT:
            return False
    return True


def classify_callee_shape(tokens: list[Token], span: MethodSpan) -> str:
    """`value-domain-inquiry` or `general` -- the one question R1's new
    severity rung turns on, so the reasoning is written out rather than
    left in a helper.

    A `value-domain-inquiry` is a method whose ANSWER is a fact about the
    value it was handed: it returns `bool`, and its body is a closed
    expression over its own fields and constants under the grammar above
    -- no call, no macro invocation, no assignment, no indexing, no loop,
    no `unsafe`/`async`/`extern`. Nothing in such a body can observe or
    change anything the caller did not already hold, so an edge into it
    cannot carry a boundary: there is no state to protect, no assurance to
    rely on, and nothing for an interaction's `edge_class` to say. That is
    the whole claim, and it is a syntactic one.

    The stated residual, because the extractor is syntactic and this is not
    a soundness claim: arithmetic in such a body can still panic the way
    any arithmetic can (overflow in a debug build, a divide by zero), and a
    `static` read is indistinguishable from a `const` read without name
    resolution. Both are properties of the VALUE's domain, which is what a
    domain predicate is about; neither is a boundary on the edge.

    Everything else is `general` -- including a callee whose body this
    extractor never located. The grammar is closed on purpose: a shape
    nobody thought of is `general`, which is the blocking half."""
    if not _returns_bool(tokens, span):
        return GENERAL_CALL
    if not _body_is_closed_expression(tokens, span):
        return GENERAL_CALL
    return VALUE_DOMAIN_INQUIRY


@dataclass(frozen=True)
class CalleeShape:
    """A classification and the body it was computed from. The pair is the
    unit of comparison: a shape without its pin cannot be re-derived, and a
    pin without its shape proves nothing."""
    shape: str
    syntax_hash: str


def callee_shape_index_from_parsed(
    parsed: list[tuple[Path, list[Token], list[MethodSpan]]],
) -> dict[tuple[str, str], CalleeShape]:
    """(concept, method) -> CalleeShape over already-parsed sources. A key
    with more than one definition (an inherent method and a trait method of
    the same name, say) is `general`: which body the call reaches is not
    this extractor's to decide, so it declines to. The pin covers all of a
    key's bodies, so it changes if any of them does."""
    grouped: dict[tuple[str, str], list[tuple[list[Token], MethodSpan]]] = {}
    for _path, tokens, spans in parsed:
        for span in spans:
            grouped.setdefault((span.concept, span.method), []).append((tokens, span))

    index: dict[tuple[str, str], CalleeShape] = {}
    for key, found in grouped.items():
        shapes = [classify_callee_shape(tokens, span) for tokens, span in found]
        bodies = " ".join(
            " ".join(t.text for t in tokens[span.start:span.end + 1]) for tokens, span in found
        )
        index[key] = CalleeShape(
            VALUE_DOMAIN_INQUIRY if all(s == VALUE_DOMAIN_INQUIRY for s in shapes) else GENERAL_CALL,
            "sha256:" + hashlib.sha256(bodies.encode()).hexdigest(),
        )
    return index


def callee_shape_index(
    crate_root: Path, workspace: Path | None = None
) -> dict[tuple[str, str], CalleeShape]:
    """The same index built from a crate directory, for a consumer that
    holds only paths (validate_callsites re-deriving a recorded shape
    against the source it was computed from). Raises ExtractionError when
    the crate cannot be read, which is what lets a caller treat an
    unreadable crate as "no claim can be verified" rather than "no claim
    exists". `workspace` bounds `#[path]` targets exactly as extraction
    does, so a shared source outside the workspace cannot appear in one view
    and be refused by the other (#262)."""
    parsed: list[tuple[Path, list[Token], list[MethodSpan]]] = []
    for path in rust_sources(crate_root, workspace):
        try:
            text = path.read_text()
        except UnicodeDecodeError as e:
            raise ExtractionError(f"{path} is not readable as UTF-8 text: {e}")
        tokens = tokenize(strip_noncode(text))
        parsed.append((path, tokens, find_method_spans(tokens)))
    return callee_shape_index_from_parsed(parsed)


# --------------------------------------------------------------------------
# Call classification
# --------------------------------------------------------------------------

@dataclass
class Counters:
    unattributed: int = 0
    out_of_scope: int = 0
    macros: int = 0
    std_leaf_callsites: list[dict] = field(default_factory=list)


@dataclass
class RawCallsite:
    call_class: str
    caller_concept: str
    caller_method: str
    callee_concept: str | None
    callee_method: str | None
    expression: str
    line: int
    path: str
    syntax_hash: str


@dataclass
class CrateFacts:
    """The concept universe: types with an impl block, and the methods each
    one owns. Built over the whole crate before classification, since a
    call in file A may target a concept defined in file B.

    `declared_methods` is the wider set: every impl-level method NAME the
    structural pass saw, whether or not it could locate the body. A name
    there and not in `methods_by_concept` is a callee the extractor could
    not index; a call to it must surface as unresolved (#170)."""
    concepts: set[str] = field(default_factory=set)
    methods_by_concept: dict[str, set[str]] = field(default_factory=dict)
    declared_methods: set[tuple[str, str]] = field(default_factory=set)

    @property
    def all_methods(self) -> set[str]:
        return {m for ms in self.methods_by_concept.values() for m in ms}

    @property
    def declared_names(self) -> set[str]:
        return {m for _concept, m in self.declared_methods}

    def add(self, spans: list[MethodSpan]) -> None:
        for span in spans:
            self.concepts.add(span.concept)
            self.methods_by_concept.setdefault(span.concept, set()).add(span.method)

    def add_declared(self, declared: list[tuple[str, str]]) -> None:
        self.declared_methods.update(declared)


def _walk_back_turbofish(tokens: list[Token], j: int) -> int:
    """`m::<T>(` -- step back over a balanced generic argument list so the
    method ident, not the `>`, is what gets classified."""
    if j < 0 or tokens[j].text != ">":
        return j
    depth = 0
    k = j
    while k >= 0:
        if tokens[k].text == ">":
            depth += 1
        elif tokens[k].text == "<":
            depth -= 1
            if depth == 0:
                return k - 2 if k >= 2 and tokens[k - 1].text == "::" else k - 1
        k -= 1
    return j


ITEM_KEYWORDS = {"fn", "struct", "enum", "trait", "union", "mod", "macro_rules"}


def attribute_ranges(tokens: list[Token]) -> list[tuple[int, int]]:
    """`#[...]` / `#![...]` spans. Attribute arguments are call-shaped
    (`#[cfg(test)]`, `#[derive(Clone)]`) but are not calls; counting them
    would inflate every honesty counter in the report."""
    ranges: list[tuple[int, int]] = []
    i = 0
    while i < len(tokens):
        if tokens[i].text == "#":
            j = i + 1
            if j < len(tokens) and tokens[j].text == "!":
                j += 1
            if j < len(tokens) and tokens[j].text == "[":
                depth = 0
                k = j
                while k < len(tokens):
                    if tokens[k].text == "[":
                        depth += 1
                    elif tokens[k].text == "]":
                        depth -= 1
                        if depth == 0:
                            break
                    k += 1
                ranges.append((i, k))
                i = k + 1
                continue
        i += 1
    return ranges


def _in_ranges(index: int, ranges: list[tuple[int, int]]) -> bool:
    return any(start <= index <= end for start, end in ranges)


def count_macro_invocations(tokens: list[Token], attributes: list[tuple[int, int]]) -> int:
    """`name!(..)`, `name![..]`, `name!{..}`. A macro can expand to calls
    that are nowhere in the source token stream, so this count is a real
    blind spot, reported rather than glossed over. `#![..]` is an inner
    attribute, not a macro -- hence the ident requirement."""
    count = 0
    for i in range(1, len(tokens) - 1):
        if tokens[i].text != "!" or _in_ranges(i, attributes):
            continue
        if tokens[i - 1].kind == "ident" and tokens[i + 1].text in {"(", "[", "{"}:
            count += 1
    return count


def _local_bindings(tokens: list[Token], span: MethodSpan) -> set[str]:
    """Names bound as values in this method: parameters and `let` bindings.
    A call on one of those is a call through a value -- a fn pointer, a
    closure, a trait object in a box -- which is exactly the
    unresolved-indirect-call class, and exactly what a name-resolution-free
    extractor must not pretend to have resolved."""
    names: set[str] = set()
    for k in range(span.sig_start, span.start):
        if tokens[k].kind == "ident" and k + 1 < span.start and tokens[k + 1].text == ":":
            names.add(tokens[k].text)
    for k in range(span.start, span.end):
        if tokens[k].kind == "ident" and tokens[k].text == "let":
            j = k + 1
            if j < span.end and tokens[j].text == "mut":
                j += 1
            if j < span.end and tokens[j].kind == "ident":
                names.add(tokens[j].text)
    return names


def _expression_text(tokens: list[Token], j: int, call: int) -> str:
    """A readable rendering of the call expression -- what a human needs in
    front of them to set a risk tier deliberately."""
    start = max(0, j - 4)
    parts = [t.text for t in tokens[start:call + 1]]
    separators = {";", ",", "{", "}", "=", "(", ")", "&&", "||"}
    cut = max((k for k, part in enumerate(parts[:-1]) if part in separators), default=-1)
    parts = parts[cut + 1:]
    while parts and parts[0] in {".", "::"}:
        parts.pop(0)
    rendered = ""
    for part in parts:
        if part in {".", "::", "("} or rendered.endswith((".", "::")) or not rendered:
            rendered += part
        else:
            rendered += " " + part
    return (rendered + "...)") if rendered else "<call>"


def _receiver_is_shadowed_pattern(
    tokens: list[Token], index: int, call_index: int, span: MethodSpan
) -> bool:
    """Conservatively recognize non-simple binders that can shadow a receiver."""
    before = tokens[span.sig_start:index]
    after = tokens[index + 1 : call_index]

    # `for map in ...`, including destructuring loop patterns.
    if any(token.text == "for" for token in before) and any(
        token.text == "in" for token in after
    ):
        loop_start = max(
            (i for i in range(span.sig_start, index) if tokens[i].text == "for"),
            default=-1,
        )
        if loop_start >= 0 and not any(
            token.text == "in" for token in tokens[loop_start + 1 : index]
        ):
            return True

    # Closure parameters lie between a pair of bars. A receiver in the body
    # is after the closing bar and therefore does not match this condition.
    pipe_before = [i for i in range(span.sig_start, index) if tokens[i].text == "|"]
    pipe_after = [i for i in range(index + 1, call_index) if tokens[i].text == "|"]
    if pipe_before and pipe_after:
        return True

    # Nested patterns in `if let`, `while let`, and tuple/struct `let`
    # bindings: the identifier is a binder when it precedes the pattern's `=`.
    latest_let = max(
        (i for i in range(span.sig_start, index) if tokens[i].text == "let"),
        default=-1,
    )
    if latest_let >= 0 and not any(
        token.text == "=" for token in tokens[latest_let + 1 : index]
    ):
        return True

    # A match-arm pattern binds before `=>`; ordinary arm-body uses occur
    # after the arrow.
    return any(token.text == "=>" for token in after)


def _known_std_leaf_reason(
    tokens: list[Token],
    span: MethodSpan,
    receiver: Token | None,
    receiver_index: int,
    call_index: int,
    method: str,
) -> str | None:
    """Recognize known std methods only on unshadowed, typed local receivers."""
    if (
        receiver is None
        or receiver.kind != "ident"
        or receiver_index == 0
        or tokens[receiver_index - 1].text in {".", "::"}
    ):
        return None
    accepted = {
        "to_string": {"str", "String"},
        "get": {"str", "String", "Vec", "VecDeque", "BTreeMap", "HashMap", "BTreeSet", "HashSet"},
        "insert": {"BTreeMap", "HashMap", "BTreeSet", "HashSet"},
        "remove": {"BTreeMap", "HashMap", "BTreeSet", "HashSet"},
    }
    types = accepted.get(method)
    if types is None:
        return None

    # Track the latest binding before this call. An untyped later `let`
    # shadows an earlier typed binding and must not inherit its std type.
    receiver_type = None
    for index in range(span.sig_start, min(call_index, span.end)):
        if tokens[index].text != receiver.text:
            continue
        is_parameter = index < span.start and index + 1 < span.start and tokens[index + 1].text == ":"
        previous = tokens[index - 1].text if index > span.sig_start else ""
        is_let = previous == "let" or (
            previous == "mut" and index > span.sig_start and tokens[index - 2].text == "let"
        )
        if not is_parameter and not is_let:
            if _receiver_is_shadowed_pattern(tokens, index, call_index, span):
                receiver_type = None
            continue
        if index + 1 >= span.end or tokens[index + 1].text != ":":
            receiver_type = None
            continue
        type_index = index + 2
        while type_index < span.end and tokens[type_index].text in {"&", "mut", "'"}:
            type_index += 1
        type_end = type_index
        while type_end < span.end and tokens[type_end].text not in {",", ")", ";", "="}:
            type_end += 1
        receiver_type = [token.text for token in tokens[type_index:type_end]]

    if not receiver_type:
        return None
    if method == "get" and receiver_type[0] == "[":
        return f"known std method {method} on explicitly typed slice"

    # Resolve only the outermost named type, never a nested std type.
    outer = receiver_type[:receiver_type.index("<")] if "<" in receiver_type else receiver_type
    type_name = next((part for part in reversed(outer) if part != "::"), "")
    if type_name == "str" and type_name in types:
        return f"known std method {method} on explicitly typed {type_name}"
    path = "".join(outer)
    std_paths = {
        "String": {"std::string::String", "alloc::string::String"},
        "Vec": {"std::vec::Vec", "alloc::vec::Vec"},
        "VecDeque": {"std::collections::VecDeque", "alloc::collections::VecDeque"},
        "BTreeMap": {"std::collections::BTreeMap", "alloc::collections::BTreeMap"},
        "HashMap": {"std::collections::HashMap"},
        "BTreeSet": {"std::collections::BTreeSet", "alloc::collections::BTreeSet"},
        "HashSet": {"std::collections::HashSet"},
    }
    if path in std_paths.get(type_name, set()) and type_name in types:
        return f"known std method {method} on explicitly typed {type_name}"
    return None


def classify_span(
    tokens: list[Token],
    span: MethodSpan,
    facts: CrateFacts,
    rel_path: str,
    counters: Counters,
    attributes: list[tuple[int, int]] | None = None,
    free_contexts: list[
        tuple[
            dict[tuple[tuple[str, ...], str], list[FreeFunction]],
            ModuleUses,
            tuple[str, ...],
        ]
    ]
    | None = None,
    operations: dict[str, tuple[ConceptOperation, ...]] | None = None,
) -> list[RawCallsite]:
    syntax_hash = method_syntax_hash(tokens, span)
    results: list[RawCallsite] = []
    own_methods = facts.methods_by_concept.get(span.concept, set())
    bindings = _local_bindings(tokens, span)
    attributes = attributes or []
    free_contexts = free_contexts or []
    operations = operations or {}

    def emit(call_class: str, callee_concept, callee_method, token: Token, expression: str) -> None:
        results.append(
            RawCallsite(
                call_class=call_class,
                caller_concept=span.concept,
                caller_method=span.method,
                callee_concept=callee_concept,
                callee_method=callee_method,
                expression=expression,
                line=token.line,
                path=rel_path,
                syntax_hash=syntax_hash,
            )
        )

    def free_operation(path: tuple[str, ...]) -> ConceptOperation | None:
        # A file shared by several targets is resolved against each target's
        # own module tree; the first target that binds the call wins.
        for index, uses, module in free_contexts:
            matches = _resolve_free_function(index, uses, module, path)
            if len(matches) != 1:
                continue
            operation = _operation_for_free_function(matches[0], operations)
            if operation is not None:
                return operation
        return None

    for i in range(span.start, span.end + 1):
        if tokens[i].text != "(" or _in_ranges(i, attributes):
            continue
        j = _walk_back_turbofish(tokens, i - 1)
        if j < 0:
            continue
        head = tokens[j]
        expression = _expression_text(tokens, j, i)

        if head.text == ")" or head.text == "]":
            # a call applied to the result of another expression
            counters.out_of_scope += 1
            continue
        if tokens[i - 1].text == "!":
            continue  # macro invocation; counted once per file, not here
        if head.kind != "ident" or head.text in NON_CALL_IDENTS:
            continue

        name = head.text
        prev = tokens[j - 1].text if j >= 1 else ""

        if prev in ITEM_KEYWORDS:
            # a nested item's own signature, not a call
            continue

        if prev == "::":
            # `<Self as Codec>::mask(..)` and `Bar::<T>::mask(..)` are not
            # plain identifier paths: `_path_segments` would collapse them to
            # a bare `mask` and could bind an unrelated free function, so
            # only a path whose segment before `::` is an identifier is
            # eligible for free-function resolution. Everything else falls
            # through to the existing owner logic below.
            if j >= 2 and tokens[j - 2].kind == "ident":
                path = _path_segments(tokens, j)
                operation = free_operation(path)
            else:
                operation = None
            if operation is not None:
                emit("definite-direct-call", operation.concept, operation.method, head, expression)
                continue
            owner = tokens[j - 2] if j >= 2 else None
            if owner is None or owner.kind != "ident":
                counters.out_of_scope += 1
                continue
            concept = span.concept if owner.text == "Self" else owner.text
            if not METHOD_RE.match(name):
                # `Enum::Variant(x)` is construction, not a call relation
                continue
            if concept in facts.concepts and name in facts.methods_by_concept.get(concept, set()):
                emit("definite-direct-call", concept, name, head, expression)
            elif concept in facts.concepts and (concept, name) in facts.declared_methods:
                # The method is declared by this concept but this run has no
                # body span for it, so it cannot be resolved to an indexed
                # callee. Reporting it as out_of_scope would hide a real
                # edge; an unresolved class keeps it auditable (#170).
                emit("possible-dispatch", None, name, head, expression)
            else:
                counters.out_of_scope += 1
            continue

        if prev == ".":
            receiver_index = j - 2
            receiver = tokens[receiver_index] if receiver_index >= 0 else None
            std_reason = _known_std_leaf_reason(tokens, span, receiver, receiver_index, j, name)
            if std_reason is not None:
                counters.std_leaf_callsites.append({
                    "caller": f"{span.concept}::{span.method}",
                    "expression": expression,
                    "line": head.line,
                    "reason": std_reason,
                    "source_path": rel_path,
                })
                continue
            if not METHOD_RE.match(name):
                counters.out_of_scope += 1
                continue
            if receiver is not None and receiver.text == "self" and name in own_methods:
                emit("definite-direct-call", span.concept, name, head, expression)
            elif (
                name in facts.all_methods
                or (span.concept, name) in facts.declared_methods
                or name in facts.declared_names
            ):
                # The method name belongs to some local concept -- or to a
                # local impl-level declaration this run could not index;
                # either way, which receiver type this is, and which body
                # it reaches, stays unknown without name resolution. Never
                # dropped into out_of_scope (#170).
                emit("possible-dispatch", None, name, head, expression)
            else:
                counters.out_of_scope += 1
            continue

        # bare `name(...)`. A call on a parameter or `let` binding is a
        # call through a VALUE -- fn pointer, closure, boxed trait object
        # -- which no amount of syntax can resolve, and is precisely
        # CG2's territory. An explicitly imported (`use`) or same-module
        # free function is a real operation of this owner and wins over a
        # merely same-named method, because a method is not reachable as a
        # bare call. A remaining name that is also a local concept method is
        # ambiguous for the old reason; anything else is out of C's domain.
        if METHOD_RE.match(name) and name in bindings:
            emit("unresolved-indirect-call", None, None, head, expression)
        else:
            operation = free_operation((name,))
            if operation is not None:
                emit("definite-direct-call", operation.concept, operation.method, head, expression)
            elif METHOD_RE.match(name) and (
                name in facts.all_methods or name in facts.declared_names
            ):
                emit("unresolved-indirect-call", None, None, head, expression)
            else:
                counters.out_of_scope += 1

    return results


# --------------------------------------------------------------------------
# Report assembly
# --------------------------------------------------------------------------

def _callsite_id(concept: str, method: str, index: int) -> str:
    return f"CS-{concept.upper()}-{method.upper().replace('_', '-')}-{index:03d}"


def rust_sources(crate_root: Path, workspace: Path | None = None) -> list[Path]:
    crate_root = crate_root.resolve()
    if not crate_root.is_dir():
        raise ExtractionError(f"crate root does not exist or is not a directory: {crate_root}")
    return _discover_source_files(crate_root, workspace)


def compute_source_binding(
    crate_root: Path,
    crate_dir: str,
    config_scope: dict,
    sources: list[Path] | None = None,
    workspace: Path | None = None,
) -> dict:
    """Bind an observation to its exact Rust source snapshot and config.

    Source paths are relative to the crate root so the binding is stable
    across workspace copies. A `#[path]` module outside the crate root is
    recorded with its `..` path, because that shared file IS part of what
    this owner compiled -- omitting it would let two verifier owners collapse
    into one source identity. File names and content hashes both participate;
    so do the extractor identity and target/features/cfg.
    """
    crate_root = crate_root.resolve()
    listed_sources = rust_sources(crate_root, workspace) if sources is None else sources
    file_records = []
    for path in listed_sources:
        try:
            relative = Path(os.path.relpath(path, crate_root)).as_posix()
            content_hash = hashlib.sha256(path.read_bytes()).hexdigest()
        except (OSError, ValueError) as exc:
            raise ExtractionError(f"cannot bind source file {path}: {exc}") from exc
        file_records.append({"path": relative, "sha256": content_hash})
    file_records.sort(key=lambda record: record["path"])

    normalized_scope = {
        "target": config_scope["target"],
        "features": sorted(config_scope["features"]),
        "cfg": sorted(config_scope["cfg"]),
    }
    payload = {
        "crate_dir": crate_dir,
        "extractor": {"name": EXTRACTOR_NAME, "version": EXTRACTOR_VERSION},
        "config_scope": normalized_scope,
        "source_files": file_records,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return {
        "algorithm": "sha256",
        "digest": "sha256:" + hashlib.sha256(encoded).hexdigest(),
        "file_count": len(file_records),
    }


def extract_crate(
    crate_root: Path,
    workspace: Path,
    report_id: str,
    crate_dir: str,
    config_scope: dict,
    previous: dict | None = None,
    specs_search_root: Path | None = None,
) -> dict:
    layout = _source_layout(crate_root, workspace)
    sources = layout.sources
    parsed: list[tuple[Path, list[Token], list[MethodSpan]]] = []
    facts = CrateFacts()
    counters = Counters()

    for path in sources:
        try:
            text = path.read_text()
        except UnicodeDecodeError as e:
            raise ExtractionError(f"{path} is not readable as UTF-8 text: {e}")
        tokens = tokenize(strip_noncode(text))
        declared: list[tuple[str, str]] = []
        spans = find_method_spans(tokens, declared)
        facts.add(spans)
        facts.add_declared(declared)
        parsed.append((path, tokens, spans))

    skipped_operations: list[str] = []
    operations = _concept_operations(
        crate_root, workspace, specs_search_root, skipped_operations
    )
    operations_by_name = _operations_by_name(operations)
    free_indexes = {
        target: _free_function_index(
            [f for f in layout.free_functions if f.target == target]
        )
        for target in {f.target for f in layout.free_functions}
    }
    bound_concepts = {
        operation.concept
        for function in layout.free_functions
        for operation in [_operation_for_free_function(function, operations_by_name)]
        if operation is not None
    }

    raw: list[RawCallsite] = []
    unreached: list[str] = []
    for path, tokens, spans in parsed:
        rel = _relative(path, workspace)
        attributes = attribute_ranges(tokens)
        resolved = path.resolve()
        placed = layout.placements.get(resolved, [])
        if not placed:
            # No target's module walk reaches this file (an `include!`, a
            # `cfg_attr` path, an orphan, or a separate crate such as
            # tests/). Resolving its free-function calls would mean guessing
            # an owner, so they stay unresolved and the file is reported
            # instead (#267).
            unreached.append(rel)
        counters.macros += count_macro_invocations(tokens, attributes)
        counters.unattributed += _count_unattributed_calls(tokens, _covered_ranges(spans), attributes)
        for span in spans:
            contexts = []
            for placement in placed:
                module = _module_at(placement.ranges, span.start, placement.module)
                contexts.append(
                    (
                        free_indexes.get(placement.target, {}),
                        layout.uses_by_module.get(placement.target, {}).get(
                            module, ModuleUses()
                        ),
                        module,
                    )
                )
            raw.extend(
                classify_span(
                    tokens, span, facts, rel, counters, attributes,
                    free_contexts=contexts,
                    operations=operations_by_name,
                )
            )

    callsites = _to_records(raw, previous, callee_shape_index_from_parsed(parsed))
    return {
        "schema_version": "1.1",
        "report_id": report_id,
        "crate_dir": crate_dir,
        "source_binding": compute_source_binding(
            crate_root, crate_dir, config_scope, sources, workspace=workspace
        ),
        "coverage_scope": {
            "extractor": EXTRACTOR_NAME,
            "extractor_version": EXTRACTOR_VERSION,
            "extractor_backing": EXTRACTOR_BACKING,
            "supported_call_forms": list(SUPPORTED_CALL_FORMS),
            "unsupported_call_forms": list(UNSUPPORTED_CALL_FORMS),
            "completeness_claim": COMPLETENESS_CLAIM,
        },
        "config_scope": config_scope,
        "attribution_scope": {
            "scanned_item_kinds": list(SCANNED_ITEM_KINDS),
            "local_concepts": sorted(facts.concepts | bound_concepts),
            "unattributed_call_sites": counters.unattributed,
            "out_of_scope_call_sites": counters.out_of_scope,
            "std_leaf_call_sites": counters.std_leaf_callsites,
            "macro_invocations": counters.macros,
            **(
                {"skipped_concept_operations": sorted(set(skipped_operations))}
                if skipped_operations
                else {}
            ),
            **({"unreached_sources": sorted(set(unreached))} if unreached else {}),
        },
        "callsites": callsites,
        "callsite_coverage": coverage_counts(callsites),
    }


def coverage_counts(callsites: list[dict]) -> dict:
    resolved = sum(1 for c in callsites if c["call_class"] == "definite-direct-call")
    return {
        "discovered": len(callsites),
        "resolved": resolved,
        "unresolved": len(callsites) - resolved,
    }


def _relative(path: Path, workspace: Path) -> str:
    try:
        return str(path.resolve().relative_to(workspace.resolve()))
    except ValueError:
        return str(path)


def _covered_ranges(spans: list[MethodSpan]) -> list[tuple[int, int]]:
    return [(s.start, s.end) for s in spans]


def _module_at(
    ranges: list[tuple[int, int, tuple[str, ...]]],
    token_index: int,
    default: tuple[str, ...],
) -> tuple[str, ...]:
    """The innermost inline module containing a token. `ranges` is appended
    outer-first, so the deepest covering range wins."""
    found = default
    for start, end, module in ranges:
        if start <= token_index <= end and len(module) >= len(found):
            found = module
    return found


def _count_unattributed_calls(
    tokens: list[Token], covered: list[tuple[int, int]], attributes: list[tuple[int, int]]
) -> int:
    """Call-shaped expressions outside every scanned method body. Counted,
    never attributed -- see attribution_scope's own schema description.
    An item's own signature (`fn dispatch(`, `struct Wrapper(`) and an
    attribute's arguments are call-SHAPED but are not calls; counting
    them would inflate the very number that exists to be honest."""
    count = 0
    for i, token in enumerate(tokens):
        if token.text != "(":
            continue
        if any(start <= i <= end for start, end in covered) or _in_ranges(i, attributes):
            continue
        if tokens[i - 1].text == "!":
            continue
        j = _walk_back_turbofish(tokens, i - 1)
        if j < 0:
            continue
        head = tokens[j]
        if head.kind != "ident" or head.text in NON_CALL_IDENTS:
            continue
        if j >= 1 and tokens[j - 1].text in ITEM_KEYWORDS:
            continue
        count += 1
    return count


def _to_records(
    raw: list[RawCallsite],
    previous: dict | None,
    shapes: dict[tuple[str, str], CalleeShape],
) -> list[dict]:
    human_tiers = _human_tiers(previous)
    seen: dict[tuple[str, str], int] = {}
    records: list[dict] = []
    for item in raw:
        key = (item.caller_concept, item.caller_method)
        seen[key] = seen.get(key, 0) + 1
        callsite_id = _callsite_id(item.caller_concept, item.caller_method, seen[key])
        record: dict = {
            "callsite_id": callsite_id,
            "call_class": item.call_class,
            "caller": {"concept": item.caller_concept, "method": item.caller_method},
            "source": {
                "path": item.path,
                "symbol": f"{item.caller_concept}::{item.caller_method}",
                "line": item.line,
                "syntax_hash": item.syntax_hash,
            },
        }
        if item.call_class == "definite-direct-call":
            record["callee"] = {"concept": item.callee_concept, "method": item.callee_method}
            record["risk_tier_source"] = "not-applicable"
            # What the callee's own body is, computed here and re-derived by
            # validate-callsites G1b. A callee this extractor located but
            # could not place in its own index is recorded as `general` --
            # and carries no pin, because there is no body to pin: the claim
            # to be re-derived is the default one.
            shape = shapes.get((item.callee_concept, item.callee_method))
            record["callee_shape"] = shape.shape if shape else GENERAL_CALL
            if shape is not None and shape.shape == VALUE_DOMAIN_INQUIRY:
                record["callee_shape_evidence"] = {"syntax_hash": shape.syntax_hash}
        else:
            if item.call_class == "possible-dispatch":
                record["callee_method"] = item.callee_method
            record["unresolved_expression"] = item.expression
            carried = human_tiers.get(callsite_id)
            if carried is not None:
                record["risk_tier"] = carried["risk_tier"]
                record["risk_tier_source"] = carried.get("risk_tier_source", "human")
                record["risk_review"] = carried["risk_review"]
            else:
                record["risk_tier"] = DEFAULT_RISK_TIER
                record["risk_tier_source"] = "extractor-default"
        records.append(record)
    return records


def _human_tiers(previous: dict | None) -> dict[str, dict]:
    """Human risk decisions survive a re-extraction; extractor defaults do
    not (a re-run must be free to re-derive its own). Keyed by
    callsite_id, which is deterministic for unchanged source."""
    if not isinstance(previous, dict):
        return {}
    carried: dict[str, dict] = {}
    for record in previous.get("callsites") or []:
        if not isinstance(record, dict):
            continue
        if record.get("risk_tier_source") not in ("human", "verifier-agent"):
            continue
        if not isinstance(record.get("risk_review"), dict) or not record.get("risk_tier"):
            continue
        carried[record.get("callsite_id")] = {
            "risk_tier": record["risk_tier"],
            "risk_tier_source": record["risk_tier_source"],
            "risk_review": record["risk_review"],
        }
    return carried


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("crate_root", type=Path, help="Crate directory to scan for **/*.rs")
    parser.add_argument("--workspace", type=Path, default=Path("."))
    parser.add_argument("--crate-dir", required=True, help="The descriptor's crates[].crate_dir for this crate")
    parser.add_argument("--report-id", required=True, help="Must equal the output filename stem (G1b)")
    parser.add_argument(
        "--target", required=True,
        help="Rust target triple this observation is relative to. Required, never guessed: "
             "C is configuration-relative (plan.md §5), and an invented target makes R1's "
             "configuration comparison meaningless.",
    )
    parser.add_argument("--feature", action="append", default=[], help="Enabled cargo feature, repeatable")
    parser.add_argument("--cfg", action="append", default=[], help="Enabled cfg predicate, repeatable")
    parser.add_argument(
        "--specs-search-root", type=Path, default=None,
        help="Root containing this crate's concept specs; default discovers the nearest specs/ "
             "directory owned by the crate",
    )
    parser.add_argument(
        "--previous", type=Path, default=None,
        help="An earlier report whose human-set risk tiers should be carried over by callsite_id",
    )
    parser.add_argument("--out", type=Path, default=None, help="Write the report here instead of stdout")
    args = parser.parse_args(argv)

    previous = None
    if args.previous is not None:
        try:
            previous = json.loads(args.previous.read_text())
        except (OSError, json.JSONDecodeError) as e:
            print(f"error: --previous {args.previous} is not readable JSON: {e}", file=sys.stderr)
            return 2

    config_scope = {
        "target": args.target,
        "features": sorted(set(args.feature)),
        "cfg": sorted(set(args.cfg)),
    }

    try:
        report = extract_crate(
            args.crate_root, args.workspace, args.report_id, args.crate_dir, config_scope, previous,
            specs_search_root=args.specs_search_root,
        )
    except ExtractionError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2

    text = json.dumps(report, indent=2, sort_keys=False) + "\n"
    if args.out is None:
        print(text, end="")
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text)
        coverage = report["callsite_coverage"]
        print(
            f"wrote {args.out}: {coverage['discovered']} discovered, "
            f"{coverage['resolved']} resolved, {coverage['unresolved']} unresolved "
            f"({COMPLETENESS_CLAIM})"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
