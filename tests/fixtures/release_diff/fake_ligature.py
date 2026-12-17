#!/usr/bin/env python3
"""A tiny stand-in for a released ``ligature.pyz`` used by release-diff tests.

It is never shipped and never touches a real workspace. Each release directory
contains ``responses/<project>.json``; this script prints that document and
exits with its ``result.exit_code``. ``LIGATURE_RELEASE_DIFF_PROJECT`` (set by
``scripts/release_diff.py``) selects the response. If the release directory
contains a ``no-no-revalidate`` marker, ``check --help`` omits
``--no-revalidate``, modelling a release that predates that flag.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def release_dir(argv: list[str]) -> Path:
    if argv and Path(argv[0]).is_dir():
        path = Path(argv.pop(0)).resolve()
        return path
    return Path(__file__).resolve().parent


def main() -> int:
    args = list(sys.argv[1:])
    here = release_dir(args)
    if "check" in args and "--help" in args:
        flag = "" if (here / "no-no-revalidate").exists() else "  --no-revalidate\n"
        sys.stdout.write("usage: ligature check [--json]\n" + flag)
        return 0
    if "migrate" in args and "--help" in args:
        if (here / "migrate-help-fails").exists():
            sys.stderr.write("error: migrate probe exploded\n")
            return 2
        flag = "" if (here / "no-migrate-upgrade").exists() else "  --upgrade\n"
        sys.stdout.write("usage: ligature migrate [--json]\n" + flag)
        return 0
    project = os.environ.get("LIGATURE_RELEASE_DIFF_PROJECT")
    if not project and "--workspace" in args:
        index = args.index("--workspace")
        if index + 1 < len(args):
            project = Path(args[index + 1]).parent.name
    log_path = os.environ.get("RELEASE_DIFF_FAKE_ARGV_LOG")
    if log_path:
        with Path(log_path).open("a", encoding="utf-8") as log:
            log.write(json.dumps({"release": here.name, "args": args}) + "\n")
    if "init" in args or ("migrate" in args and "--upgrade" in args):
        # install/re-pin steps do not emit a check report; they succeed even
        # when the release's canned check response models a failing check.
        return 0
    response = here / "responses" / f"{project}.json"
    if not response.is_file():
        sys.stderr.write(f"no canned response for project {project!r} in {here}\n")
        return 2
    document = json.loads(response.read_text(encoding="utf-8"))
    sys.stdout.write(json.dumps(document, sort_keys=True, separators=(",", ":")) + "\n")
    return int((document.get("result") or {}).get("exit_code", 0))


if __name__ == "__main__":
    raise SystemExit(main())
