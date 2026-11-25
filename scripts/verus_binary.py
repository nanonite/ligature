#!/usr/bin/env python3
"""Resolve and hash the Verus executable a Ligature record is about.

The Verus ``--output-json`` document identifies a build by version, profile,
platform, Rust toolchain and commit, but it does **not** carry the SHA-256 of
the binary that produced it (chainlink #242).  The pilot environment contained
two builds with the same version string and different binary hashes, so the
version alone cannot distinguish them.

This module resolves the executable the same way ``configure-crate`` does --
an explicit ``verifier_backends.verus.command`` word that names ``verus`` when
one is declared, otherwise ``verus`` on ``PATH`` -- and hashes exactly that
file.  The hash identifies the executable resolved when the record was made,
not a hash carried by the evidence itself; a later change of the resolved
executable is what the checks detect.  Resolution is best-effort: callers record the hash when it is available
and leave the optional field absent when it is not, so a workspace without a
local Verus installation can still read and re-check older evidence.
"""
from __future__ import annotations

import hashlib
import os
import shlex
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))


def _descriptor_command(descriptor: dict | None) -> str | None:
    if not isinstance(descriptor, dict):
        return None
    backends = descriptor.get("verifier_backends")
    if not isinstance(backends, dict):
        return None
    verus = backends.get("verus")
    if not isinstance(verus, dict):
        return None
    command = verus.get("command")
    return command if isinstance(command, str) else None


def resolve_verus_binary(
    workspace: Path, descriptor: dict | None = None
) -> Path | None:
    """Return the selected Verus executable, or ``None`` when none resolves.

    A declared ``verifier_backends.verus.command`` wins.  If it names a
    ``verus`` word that is not executable from the workspace, this returns
    ``None`` rather than falling back to a different binary behind the
    descriptor's back.  Without a declaration, ``verus`` on ``PATH`` is used.
    """
    workspace = workspace.resolve()
    command = _descriptor_command(descriptor)
    if command is not None:
        try:
            words = shlex.split(command)
        except ValueError:
            words = []
        for word in words:
            candidate = Path(word)
            if candidate.name != "verus":
                continue
            if "/" not in word:
                # A slash-free word is a PATH lookup, like configure-crate's.
                found = shutil.which(word)
                if found is None:
                    continue
                candidate = Path(found)
            elif not candidate.is_absolute():
                candidate = workspace / candidate
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return candidate.resolve()
        return None
    found = shutil.which("verus")
    if not found:
        return None
    path = Path(found).resolve()
    return path if path.is_file() and os.access(path, os.X_OK) else None


def verus_binary_sha256(
    workspace: Path, descriptor: dict | None = None
) -> str | None:
    """``sha256:<hex>`` of the selected Verus executable, or ``None``."""
    path = resolve_verus_binary(workspace, descriptor)
    if path is None:
        return None
    digest = hashlib.sha256()
    try:
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1 << 20), b""):
                digest.update(chunk)
    except OSError:
        return None
    return "sha256:" + digest.hexdigest()
