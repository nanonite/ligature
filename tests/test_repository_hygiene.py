"""Repository-local ignores for Ligature's own runtime state (chainlink #219).

``run-verifier`` writes only under two workspace-relative trees: published run
records under ``ci/results/verifier-runs`` and the explicit ``--fetch-cache``
Cargo home under ``ci/cache/cargo-home``. The repository already ignored the
former; a fetched cache must not be committed either. This is about this
checkout's ignore rules only -- no workspace template or configure-crate path
writes a ``.gitignore`` (verified by ``git grep``).
"""
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class RepositoryHygieneTest(unittest.TestCase):
    def test_runtime_cargo_cache_and_results_are_gitignored(self):
        ignored = (ROOT / ".gitignore").read_text().splitlines()
        self.assertIn("ci/cache/", ignored)
        self.assertIn("ci/results/", ignored)

    @unittest.skipUnless(
        shutil.which("git") is not None and (ROOT / ".git").exists(),
        "git and a work tree are required for git check-ignore",
    )
    def test_git_check_ignore_accepts_the_runtime_paths(self):
        for relative in (
            "ci/cache/cargo-home/" + "0" * 64 + "/registry/index/seed",
            "ci/results/verifier-runs/WP-DEMO/creusot/run-1/run.json",
        ):
            with self.subTest(relative=relative):
                completed = subprocess.run(
                    ["git", "-C", str(ROOT), "check-ignore", "-q", relative],
                    check=False,
                )
                self.assertEqual(completed.returncode, 0, relative)
