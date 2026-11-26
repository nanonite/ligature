"""Cross-release behavior diff gate tests (chainlink #227).

The fixtures are synthetic git repositories and fake release binaries, so
these tests never touch a real pilot and never need a released artifact. The
fake binaries print canned ``check --json`` documents, which is exactly what
the gate consumes: exit code, ``result.conditions``, and finding keys.

The committed ``tests/fixtures/release_diff/`` tree is itself a two-release
fixture (v1.5.2 and v1.6.0) with a synthetic project, so the gate can be
exercised without the live pilots.
"""
from __future__ import annotations

import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import release_diff

FIXTURE_ROOT = ROOT / "tests" / "fixtures" / "release_diff"
FAKE_BINARY = FIXTURE_ROOT / "fake_ligature.py"


def finding(severity: str, gate_id: str = "g1b", subject: str = "alpha::widget", dedup_key: str | None = None) -> dict:
    return {
        "severity": severity,
        "gate_id": gate_id,
        "subject": subject,
        "dedup_key": dedup_key or f"{gate_id}:{subject}:key",
    }


def document(exit_code: int, *, conditions: list[str] | None = None, findings: list[dict] | None = None) -> dict:
    return {
        "result": {"exit_code": exit_code, "conditions": conditions or []},
        "findings": findings or [],
    }


class ReleaseDiffTest(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory(prefix="ligature-release-diff-test-")
        self.root = Path(self._temporary.name)
        self.addCleanup(self._temporary.cleanup)
        self.pilot = self.make_repo(
            self.root / "pilot",
            {
                "project-descriptor.json": json.dumps({"schema_version": "1.0"}),
                "src/lib.rs": "pub fn widget() -> u32 { 0 }\n",
            },
        )
        self.commit = subprocess.check_output(
            ["git", "-C", str(self.pilot), "rev-parse", "HEAD"], text=True
        ).strip()
        self.argv_log = self.root / "argv.log"

    # -- helpers ---------------------------------------------------------
    def make_repo(self, path: Path, files: dict[str, str]) -> Path:
        for relative, content in files.items():
            target = path / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        env = dict(os.environ)
        env.update(
            {
                "GIT_AUTHOR_NAME": "Release Diff Test",
                "GIT_AUTHOR_EMAIL": "release-diff@example.invalid",
                "GIT_COMMITTER_NAME": "Release Diff Test",
                "GIT_COMMITTER_EMAIL": "release-diff@example.invalid",
            }
        )
        subprocess.run(["git", "init", "-q", str(path)], check=True)
        subprocess.run(["git", "-C", str(path), "add", "-A"], check=True)
        subprocess.run(
            ["git", "-C", str(path), "commit", "-q", "-m", "fixture"],
            check=True,
            env=env,
        )
        return path

    def make_release(
        self,
        name: str,
        responses: dict[str, dict],
        *,
        supports_no_revalidate: bool = True,
    ) -> Path:
        release = self.root / name
        (release / "responses").mkdir(parents=True, exist_ok=True)
        launcher = release / "ligature"
        launcher.write_text(
            "#!/bin/sh\n"
            f"exec {shlex.quote(sys.executable)} {shlex.quote(str(FAKE_BINARY))} "
            f"{shlex.quote(str(release))} \"$@\"\n",
            encoding="utf-8",
        )
        launcher.chmod(0o755)
        if not supports_no_revalidate:
            (release / "no-no-revalidate").write_text("", encoding="utf-8")
        for project, payload in responses.items():
            (release / "responses" / f"{project}.json").write_text(
                json.dumps(payload), encoding="utf-8"
            )
        return launcher

    def write_corpus(self, *, root_env: str | None = None) -> Path:
        entry: dict[str, object] = {
            "name": "alpha",
            "commit": self.commit,
            "descriptor": "project-descriptor.json",
        }
        if root_env is None:
            entry["root"] = str(self.pilot)
        else:
            entry["root_env"] = root_env
        path = self.root / "corpus.json"
        path.write_text(json.dumps([entry]), encoding="utf-8")
        return path

    def run_gate(
        self,
        baseline: Path,
        candidate: Path,
        corpus: Path,
        *extra: str,
        allowlist: Path | None = None,
        environ: dict[str, str] | None = None,
    ) -> tuple[int, dict, str]:
        argv = [
            "--baseline",
            str(baseline),
            "--candidate",
            str(candidate),
            "--corpus",
            str(corpus),
            "--quiet",
            *extra,
        ]
        if allowlist is not None:
            argv.extend(["--allowlist", str(allowlist)])
        out, err = io.StringIO(), io.StringIO()
        env = dict(os.environ)
        env.update(environ or {})
        with mock.patch.dict(os.environ, env, clear=False), redirect_stdout(out), redirect_stderr(err):
            code = release_diff.main(argv)
        return code, json.loads(out.getvalue()), err.getvalue()

    def logged_args(self) -> list[dict]:
        if not self.argv_log.is_file():
            return []
        return [
            json.loads(line)
            for line in self.argv_log.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    # -- the four acceptance cases --------------------------------------
    def test_identical_output_passes_and_pilots_are_not_written(self) -> None:
        payload = document(0, findings=[finding("info")])
        baseline = self.make_release("v1.5.2", {"alpha": payload})
        candidate = self.make_release("v1.6.0", {"alpha": payload})
        before = sorted(path.relative_to(self.pilot) for path in self.pilot.rglob("*"))
        code, report, _ = self.run_gate(
            baseline,
            candidate,
            self.write_corpus(),
            environ={"RELEASE_DIFF_FAKE_ARGV_LOG": str(self.argv_log)},
        )
        self.assertEqual(code, 0, report)
        self.assertTrue(report["ok"])
        self.assertEqual(report["summary"]["unchanged"], 1)
        self.assertEqual(report["projects"][0]["differences"], [])
        after = sorted(path.relative_to(self.pilot) for path in self.pilot.rglob("*"))
        self.assertEqual(before, after, "the gate must not write to the pilot")
        self.assertEqual(
            subprocess.check_output(
                ["git", "-C", str(self.pilot), "status", "--porcelain"], text=True
            ),
            "",
        )
        # Revalidation is off by default when the bundle advertises the flag.
        for record in self.logged_args():
            self.assertIn("--no-revalidate", record["args"])

    def test_changed_exit_code_fails_when_unmapped(self) -> None:
        info = finding("info")
        baseline = self.make_release("v1.5.2", {"alpha": document(0, findings=[info])})
        candidate = self.make_release("v1.6.0", {"alpha": document(1, findings=[info])})
        code, report, _ = self.run_gate(baseline, candidate, self.write_corpus())
        self.assertEqual(code, 1)
        self.assertFalse(report["ok"])
        project = report["projects"][0]
        self.assertEqual(project["status"], "unmapped")
        kinds = [difference["kind"] for difference in project["differences"]]
        self.assertIn("exit-code", kinds)
        self.assertTrue(all(not difference["mapped_by"] for difference in project["differences"]))

    def test_severity_escalation_fails_when_unmapped(self) -> None:
        baseline = self.make_release(
            "v1.5.2", {"alpha": document(0, findings=[finding("info")])}
        )
        candidate = self.make_release(
            "v1.6.0", {"alpha": document(0, findings=[finding("high")])}
        )
        code, report, _ = self.run_gate(baseline, candidate, self.write_corpus())
        self.assertEqual(code, 1)
        project = report["projects"][0]
        self.assertEqual(project["status"], "unmapped")
        self.assertEqual(len(project["differences"]), 1)
        difference = project["differences"][0]
        self.assertEqual(difference["kind"], "severity-change")
        self.assertEqual(difference["direction"], "escalation")
        self.assertEqual((difference["from"], difference["to"]), ("info", "high"))

    def test_allowlisted_severity_escalation_passes(self) -> None:
        baseline = self.make_release(
            "v1.5.2", {"alpha": document(0, findings=[finding("info")])}
        )
        candidate = self.make_release(
            "v1.6.0", {"alpha": document(0, findings=[finding("high")])}
        )
        allowlist = self.root / "allowlist.json"
        allowlist.write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "entries": [
                        {
                            "id": "226-g1b-escalation",
                            "project": "alpha",
                            "kind": "severity-change",
                            "gate_id": "g1b",
                            "subject": "alpha::widget",
                            "dedup_key": "g1b:alpha::widget:key",
                            "from": "info",
                            "to": "high",
                            "changelog": "1.6.0",
                            "decision_record": "docs/decisions/0001-breaking-change-policy.md",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        code, report, _ = self.run_gate(
            baseline, candidate, self.write_corpus(), allowlist=allowlist
        )
        self.assertEqual(code, 0, report)
        self.assertTrue(report["ok"])
        project = report["projects"][0]
        self.assertEqual(project["status"], "mapped")
        self.assertEqual(project["differences"][0]["mapped_by"], ["226-g1b-escalation"])
        self.assertEqual(report["unused_allowlist_entries"], [])

    # -- supporting behavior --------------------------------------------
    def test_revalidate_flag_opts_back_in(self) -> None:
        payload = document(0, findings=[finding("info")])
        baseline = self.make_release("v1.5.2", {"alpha": payload})
        candidate = self.make_release("v1.6.0", {"alpha": payload})
        code, report, _ = self.run_gate(
            baseline,
            candidate,
            self.write_corpus(),
            "--revalidate",
            environ={"RELEASE_DIFF_FAKE_ARGV_LOG": str(self.argv_log)},
        )
        self.assertEqual(code, 0, report)
        self.assertTrue(report["revalidation"])
        for record in self.logged_args():
            self.assertNotIn("--no-revalidate", record["args"])

    def test_older_binary_without_no_revalidate_is_refused_unless_revalidating(self) -> None:
        # Review of #227: one side rerunning Kani/Verus while the other does
        # not would measure verifier availability, not policy.
        payload = document(0, findings=[finding("info")])
        baseline = self.make_release(
            "v1.5.2", {"alpha": payload}, supports_no_revalidate=False
        )
        candidate = self.make_release("v1.6.0", {"alpha": payload})
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = release_diff.main(
                [
                    "--baseline", str(baseline),
                    "--candidate", str(candidate),
                    "--corpus", str(self.write_corpus()),
                    "--quiet",
                ]
            )
        self.assertEqual(code, 2)
        self.assertIn("cannot isolate policy from verifier availability", err.getvalue())

        code, report, _ = self.run_gate(
            baseline,
            candidate,
            self.write_corpus(),
            "--revalidate",
            environ={"RELEASE_DIFF_FAKE_ARGV_LOG": str(self.argv_log)},
        )
        self.assertEqual(code, 0, report)

    def test_allowlist_entry_needs_a_selector_and_names_are_simple(self) -> None:
        bad = self.root / "bad-allowlist.json"
        bad.write_text(json.dumps({"entries": [{"changelog": "1.6.0"}]}))
        with self.assertRaises(release_diff.ReleaseDiffError):
            release_diff.load_allowlist(bad)
        corpus = self.root / "bad-corpus.json"
        corpus.write_text(
            json.dumps(
                {"projects": [{"name": "../x", "commit": "abc", "root": "/tmp/x"}]}
            )
        )
        with self.assertRaises(release_diff.ReleaseDiffError):
            release_diff.load_corpus(corpus)

    def test_committed_two_release_fixture_runs_from_env_root_and_allowlist(self) -> None:
        """Acceptance 3: a fixture for each release, runnable without live pilots."""
        repo = self.make_repo(
            self.root / "fixture-alpha",
            {
                "project-descriptor.json": (
                    FIXTURE_ROOT / "projects" / "alpha" / "project-descriptor.json"
                ).read_text(encoding="utf-8"),
                "src/lib.rs": (
                    FIXTURE_ROOT / "projects" / "alpha" / "src" / "lib.rs"
                ).read_text(encoding="utf-8"),
            },
        )
        baseline = FIXTURE_ROOT / "releases" / "v1.5.2" / "ligature"
        candidate = FIXTURE_ROOT / "releases" / "v1.6.0" / "ligature"
        code, report, _ = self.run_gate(
            baseline,
            candidate,
            FIXTURE_ROOT / "corpus.example.json",
            allowlist=FIXTURE_ROOT / "allowlist.example.json",
            environ={"LIGATURE_RELEASE_DIFF_PILOT": str(repo)},
        )
        self.assertEqual(code, 0, report)
        project = report["projects"][0]
        self.assertEqual(project["status"], "mapped")
        self.assertEqual(
            sorted(difference["kind"] for difference in project["differences"]),
            ["condition-added", "exit-code", "severity-change"],
        )
        self.assertEqual(report["unused_allowlist_entries"], [])

    def test_unmapped_finding_addition_fails_and_reports_key(self) -> None:
        baseline = self.make_release("v1.5.2", {"alpha": document(0)})
        candidate = self.make_release(
            "v1.6.0",
            {
                "alpha": document(
                    0,
                    findings=[
                        finding(
                            "medium",
                            gate_id="g14",
                            subject="alpha::cluster",
                            dedup_key="g14:alpha::cluster:c-static",
                        )
                    ],
                )
            },
        )
        code, report, _ = self.run_gate(baseline, candidate, self.write_corpus())
        self.assertEqual(code, 1)
        difference = report["projects"][0]["differences"][0]
        self.assertEqual(difference["kind"], "finding-added")
        self.assertEqual(
            {
                "severity": difference["finding"]["severity"],
                "gate_id": difference["finding"]["gate_id"],
                "subject": difference["finding"]["subject"],
                "dedup_key": difference["finding"]["dedup_key"],
            },
            {
                "severity": "medium",
                "gate_id": "g14",
                "subject": "alpha::cluster",
                "dedup_key": "g14:alpha::cluster:c-static",
            },
        )


class CheckNoRevalidateFlagTest(unittest.TestCase):
    def test_check_advertises_and_forwards_no_revalidate(self) -> None:
        import pipeline

        parser = pipeline.build_parser()
        help_output = io.StringIO()
        with redirect_stdout(help_output), self.assertRaises(SystemExit) as raised:
            parser.parse_args(["check", "--help"])
        self.assertEqual(raised.exception.code, 0)
        self.assertIn("--no-revalidate", help_output.getvalue())

        args = parser.parse_args(["--workspace", ".", "check", "--json", "--no-revalidate"])
        document = {"result": {"exit_code": 0, "conditions": []}}
        with mock.patch.object(
            pipeline, "build_consolidated_check", return_value=document
        ) as build, redirect_stdout(io.StringIO()):
            self.assertEqual(pipeline.cmd_check(args), 0)
        self.assertFalse(build.call_args.kwargs["revalidate_kani"])

    def test_check_default_still_revalidates(self) -> None:
        import pipeline

        args = pipeline.build_parser().parse_args(["--workspace", ".", "check", "--json"])
        document = {"result": {"exit_code": 0, "conditions": []}}
        with mock.patch.object(
            pipeline, "build_consolidated_check", return_value=document
        ) as build, redirect_stdout(io.StringIO()):
            self.assertEqual(pipeline.cmd_check(args), 0)
        self.assertTrue(build.call_args.kwargs["revalidate_kani"])


if __name__ == "__main__":
    unittest.main()
