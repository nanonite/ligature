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

import hashlib
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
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
        supports_migrate_upgrade: bool = True,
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
        if not supports_migrate_upgrade:
            (release / "no-migrate-upgrade").write_text("", encoding="utf-8")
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

    def write_allowlist(
        self,
        name: str,
        entries: list[dict],
        *,
        scope: str | None = None,
        version: str | None = "1.0",
    ) -> Path:
        document: dict[str, object] = {}
        if version is not None:
            document["schema_version"] = version
        if scope is not None:
            document["scope"] = scope
        document["entries"] = entries
        path = self.root / name
        path.write_text(json.dumps(document), encoding="utf-8")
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

    def test_unused_allowlist_entry_blocks_the_release(self) -> None:
        payload = document(0, findings=[finding("info")])
        baseline = self.make_release("v1.5.2", {"alpha": payload})
        candidate = self.make_release("v1.6.0", {"alpha": payload})
        allowlist = self.root / "allowlist.json"
        allowlist.write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "entries": [
                        {
                            "id": "stale-entry",
                            "project": "alpha",
                            "kind": "exit-code",
                            "exit_code_from": 0,
                            "exit_code_to": 1,
                            "changelog": "1.6.0",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        code, report, _ = self.run_gate(
            baseline, candidate, self.write_corpus(), allowlist=allowlist
        )
        self.assertEqual(code, 1)
        self.assertFalse(report["ok"])
        self.assertEqual(report["unused_allowlist_entries"], ["stale-entry"])
        self.assertEqual(report["summary"]["unused_allowlist_entries"], 1)
        self.assertEqual(report["projects"][0]["status"], "unchanged")

    def test_allowlist_scope_defaults_legacy_as_pilot_and_rejects_mismatch(self) -> None:
        entries = [
            {
                "id": "pilot-entry",
                "project": "alpha",
                "kind": "exit-code",
                "changelog": "1.6.0",
            }
        ]
        pilot = self.write_allowlist("pilot-allowlist.json", entries, scope="pilot")
        self.assertEqual(len(release_diff.load_allowlist(pilot)), 1)
        with self.assertRaises(release_diff.ReleaseDiffError) as raised:
            release_diff.load_allowlist(pilot, scope="repo-corpus")
        self.assertIn("does not match", str(raised.exception))

        unknown = self.write_allowlist("unknown-scope.json", entries, scope="bogus")
        with self.assertRaises(release_diff.ReleaseDiffError) as raised:
            release_diff.load_allowlist(unknown)
        self.assertIn("unknown", str(raised.exception))

        legacy = self.write_allowlist("legacy-allowlist.json", [], version=None)
        self.assertEqual(release_diff.load_allowlist(legacy), [])
        with self.assertRaises(release_diff.ReleaseDiffError):
            release_diff.load_allowlist(legacy, scope="repo-corpus")

        empty_no_scope = self.write_allowlist("empty-no-scope.json", [])
        self.assertEqual(release_diff.load_allowlist(empty_no_scope), [])
        with self.assertRaises(release_diff.ReleaseDiffError):
            release_diff.load_allowlist(empty_no_scope, scope="repo-corpus")

        bare = self.root / "bare-allowlist.json"
        bare.write_text(json.dumps(entries), encoding="utf-8")
        self.assertEqual(len(release_diff.load_allowlist(bare)), 1)
        with self.assertRaises(release_diff.ReleaseDiffError):
            release_diff.load_allowlist(bare, scope="repo-corpus")

        swapped = self.write_allowlist("swapped.json", [], scope="repo-corpus")
        payload = document(0, findings=[finding("info")])
        baseline = self.make_release("v1.5.2", {"alpha": payload})
        candidate = self.make_release("v1.6.0", {"alpha": payload})
        err = io.StringIO()
        with redirect_stderr(err):
            code = release_diff.main(
                [
                    "--baseline", str(baseline),
                    "--candidate", str(candidate),
                    "--corpus", str(self.write_corpus()),
                    "--allowlist", str(swapped),
                    "--quiet",
                ]
            )
        self.assertEqual(code, 2)
        self.assertIn("does not match", err.getvalue())

    def test_unmatched_allowlist_entries_unevaluated_when_a_project_errors(self) -> None:
        payload = document(0, findings=[finding("info")])
        # beta has no canned response, so its run fails and never reaches
        # map_differences; alpha still maps its reviewed difference.
        baseline = self.make_release("v1.5.2", {"alpha": payload})
        candidate = self.make_release(
            "v1.6.0", {"alpha": document(1, findings=[finding("info")])}
        )
        beta = self.make_repo(
            self.root / "beta-pilot",
            {
                "project-descriptor.json": json.dumps({"schema_version": "1.0"}),
                "src/lib.rs": "pub fn beta() -> u32 { 0 }\n",
            },
        )
        beta_commit = subprocess.check_output(
            ["git", "-C", str(beta), "rev-parse", "HEAD"], text=True
        ).strip()
        corpus = self.root / "two-project-corpus.json"
        corpus.write_text(
            json.dumps(
                [
                    {
                        "name": "alpha",
                        "root": str(self.pilot),
                        "commit": self.commit,
                        "descriptor": "project-descriptor.json",
                    },
                    {
                        "name": "beta",
                        "root": str(beta),
                        "commit": beta_commit,
                        "descriptor": "project-descriptor.json",
                    },
                ]
            ),
            encoding="utf-8",
        )
        allowlist = self.write_allowlist(
            "unevaluated-allowlist.json",
            [
                {
                    "id": "matched-exit",
                    "project": "alpha",
                    "kind": "exit-code",
                    "exit_code_from": 0,
                    "exit_code_to": 1,
                    "changelog": "1.6.0",
                },
                {
                    "id": "stale-entry",
                    "project": "alpha",
                    "kind": "exit-code",
                    "exit_code_from": 7,
                    "exit_code_to": 8,
                    "changelog": "1.6.0",
                },
            ],
            scope="pilot",
        )
        code, report, _ = self.run_gate(baseline, candidate, corpus, allowlist=allowlist)
        self.assertEqual(code, 1)
        self.assertFalse(report["ok"])
        self.assertEqual(report["summary"]["errors"], 1)
        self.assertEqual(report["unused_allowlist_entries"], [])
        self.assertEqual(report["unevaluated_allowlist_entries"], ["stale-entry"])
        self.assertEqual(report["summary"]["unused_allowlist_entries"], 0)
        self.assertEqual(report["summary"]["unevaluated_allowlist_entries"], 1)
        projects = {project["name"]: project for project in report["projects"]}
        self.assertEqual(projects["alpha"]["status"], "mapped")
        self.assertEqual(projects["beta"]["status"], "error")
        summary = release_diff._summary_text(report)
        self.assertIn("unevaluated allowlist entries", summary)
        self.assertNotIn("unused allowlist entries", summary)

    def test_reinstall_runs_init_per_bundle_into_its_own_fresh_export(self) -> None:
        payload = document(0, findings=[finding("info")])
        init_ok = document(0)
        baseline = self.make_release(
            "v1.5.2", {"alpha": payload, "baseline": init_ok, "candidate": init_ok}
        )
        candidate = self.make_release(
            "v1.6.0", {"alpha": payload, "baseline": init_ok, "candidate": init_ok}
        )
        corpus = self.root / "corpus-reinstall.json"
        corpus.write_text(
            json.dumps(
                [
                    {
                        "name": "alpha",
                        "root": str(self.pilot),
                        "commit": self.commit,
                        "descriptor": "project-descriptor.json",
                        "reinstall": {"mode": "port", "name": "alpha"},
                    }
                ]
            ),
            encoding="utf-8",
        )
        code, report, _ = self.run_gate(
            baseline,
            candidate,
            corpus,
            environ={"RELEASE_DIFF_FAKE_ARGV_LOG": str(self.argv_log)},
        )
        self.assertEqual(code, 0, report)
        records = self.logged_args()
        init_records = [record for record in records if "init" in record["args"]]
        self.assertEqual(len(init_records), 2, records)
        workspaces = []
        for record in records:
            if "init" in record["args"]:
                index = record["args"].index("--workspace")
                workspaces.append(record["args"][index + 1])
                self.assertEqual(
                    record["args"][index + 2:],
                    ["init", "--mode", "port", "--name", "alpha"],
                )
            if "check" in record["args"]:
                self.assertIn("--no-revalidate", record["args"])
        self.assertEqual(len(set(workspaces)), 2, workspaces)
        # Every check ran in an export its own bundle just initialized.
        for index, record in enumerate(records):
            if "check" in record["args"]:
                workspace = record["args"][record["args"].index("--workspace") + 1]
                self.assertEqual(records[index - 1]["release"], record["release"])
                self.assertEqual(
                    records[index - 1]["args"][
                        records[index - 1]["args"].index("--workspace") + 1
                    ],
                    workspace,
                )

    def test_initialized_export_is_repinned_with_migrate_before_check(self) -> None:
        payload = document(0, findings=[finding("info")])
        init_ok = document(0)
        baseline = self.make_release(
            "v1.5.2", {"alpha": payload, "baseline": init_ok, "candidate": init_ok}
        )
        candidate = self.make_release(
            "v1.6.0", {"alpha": payload, "baseline": init_ok, "candidate": init_ok}
        )
        pilot = self.make_repo(
            self.root / "installed-pilot",
            {
                "project-descriptor.json": json.dumps({"schema_version": "1.0"}),
                "ci/manifest/installation.json": json.dumps({"mode": "port"}) + "\n",
            },
        )
        commit = subprocess.check_output(
            ["git", "-C", str(pilot), "rev-parse", "HEAD"], text=True
        ).strip()
        corpus = self.root / "corpus-installed.json"
        corpus.write_text(
            json.dumps(
                [{"name": "alpha", "root": str(pilot), "commit": commit}]
            ),
            encoding="utf-8",
        )
        code, report, _ = self.run_gate(
            baseline,
            candidate,
            corpus,
            environ={"RELEASE_DIFF_FAKE_ARGV_LOG": str(self.argv_log)},
        )
        self.assertEqual(code, 0, report)
        records = self.logged_args()
        upgrades = [record for record in records if "migrate" in record["args"]]
        self.assertEqual(len(upgrades), 2, records)
        for record in upgrades:
            index = record["args"].index("--workspace")
            self.assertEqual(record["args"][index + 2:], ["migrate", "--upgrade"])

    def test_report_records_bundle_sha256_and_provenance_content_hash(self) -> None:
        payload = document(0, findings=[finding("info")])
        baseline = self.make_release("v1.5.2", {"alpha": payload})
        candidate = self.make_release("v1.6.0", {"alpha": payload})
        code, report, _ = self.run_gate(baseline, candidate, self.write_corpus())
        self.assertEqual(code, 0)
        self.assertEqual(
            report["baseline"]["sha256"],
            "sha256:" + hashlib.sha256(baseline.read_bytes()).hexdigest(),
        )
        self.assertEqual(
            report["candidate"]["sha256"],
            "sha256:" + hashlib.sha256(candidate.read_bytes()).hexdigest(),
        )
        self.assertIsNone(report["baseline"]["content_hash"])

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


    def _installed_pilot(self):
        pilot = self.make_repo(
            self.root / "installed-pilot",
            {
                "project-descriptor.json": json.dumps({"schema_version": "1.0"}),
                "ci/manifest/installation.json": json.dumps({"mode": "port"}) + "\n",
            },
        )
        commit = subprocess.check_output(
            ["git", "-C", str(pilot), "rev-parse", "HEAD"], text=True
        ).strip()
        return pilot, commit

    def test_initialized_export_reinstall_opt_out_skips_auto_repin(self):
        payload = document(0, findings=[finding("info")])
        init_ok = document(0)
        baseline = self.make_release(
            "v1.5.2", {"alpha": payload, "clean": init_ok}
        )
        candidate = self.make_release(
            "v1.6.0", {"alpha": payload, "clean": init_ok}
        )
        pilot, commit = self._installed_pilot()
        for opt_out in (None, {"mode": "none"}):
            with self.subTest(reinstall=opt_out):
                self.argv_log.unlink(missing_ok=True)
                corpus = self.root / "corpus-opt-out.json"
                corpus.write_text(
                    json.dumps(
                        [
                            {
                                "name": "alpha",
                                "root": str(pilot),
                                "commit": commit,
                                "reinstall": opt_out,
                            }
                        ]
                    ),
                    encoding="utf-8",
                )
                code, report, _ = self.run_gate(
                    baseline,
                    candidate,
                    corpus,
                    environ={"RELEASE_DIFF_FAKE_ARGV_LOG": str(self.argv_log)},
                )
                self.assertEqual(code, 0, report)
                upgrades = [
                    record
                    for record in self.logged_args()
                    if "migrate" in record["args"]
                ]
                self.assertEqual(upgrades, [])

    def test_auto_repin_requires_bundle_to_advertise_migrate_upgrade(self):
        payload = document(0, findings=[finding("info")])
        baseline = self.make_release(
            "v1.5.2", {"alpha": payload}, supports_migrate_upgrade=False
        )
        candidate = self.make_release("v1.6.0", {"alpha": payload})
        pilot, commit = self._installed_pilot()
        corpus = self.root / "corpus-installed.json"
        corpus.write_text(
            json.dumps(
                [{"name": "alpha", "root": str(pilot), "commit": commit}]
            ),
            encoding="utf-8",
        )
        code, report, _ = self.run_gate(
            baseline,
            candidate,
            corpus,
            environ={"RELEASE_DIFF_FAKE_ARGV_LOG": str(self.argv_log)},
        )
        self.assertEqual(code, 0, report)
        upgrades = [
            record for record in self.logged_args() if "migrate" in record["args"]
        ]
        self.assertEqual(len(upgrades), 1, upgrades)
        self.assertEqual(upgrades[0]["release"], "v1.6.0")
        skipped = report["projects"][0].get("reinstall_skipped")
        self.assertTrue(skipped, report)
        self.assertEqual(skipped[0]["label"], "baseline")
        self.assertEqual(skipped[0]["reason"], "not-advertised")
        self.assertIn("does not advertise", skipped[0]["detail"])
        self.assertIn("re-pin skipped", release_diff._summary_text(report))

    def test_auto_repin_records_failed_migrate_probe_distinctly(self):
        payload = document(0, findings=[finding("info")])
        baseline = self.make_release("v1.5.2", {"alpha": payload})
        (Path(baseline).parent / "migrate-help-fails").write_text(
            "", encoding="utf-8"
        )
        candidate = self.make_release("v1.6.0", {"alpha": payload})
        pilot, commit = self._installed_pilot()
        corpus = self.root / "corpus-installed.json"
        corpus.write_text(
            json.dumps(
                [{"name": "alpha", "root": str(pilot), "commit": commit}]
            ),
            encoding="utf-8",
        )
        code, report, _ = self.run_gate(
            baseline,
            candidate,
            corpus,
            environ={"RELEASE_DIFF_FAKE_ARGV_LOG": str(self.argv_log)},
        )
        self.assertEqual(code, 0, report)
        skipped = report["projects"][0].get("reinstall_skipped")
        self.assertTrue(skipped, report)
        self.assertEqual(skipped[0]["label"], "baseline")
        self.assertEqual(skipped[0]["reason"], "probe-failed")
        self.assertIn("exited", skipped[0]["detail"])
        self.assertNotIn("does not advertise", skipped[0]["detail"])
        self.assertIn("probe-failed", release_diff._summary_text(report))

    def test_migrate_upgrade_probe_timeout_is_recorded_as_probe_failure(self):
        bundle = release_diff.Bundle(path=Path("/missing/ligature"), version="x")
        with mock.patch.object(
            release_diff.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired(["ligature", "migrate", "--help"], 1),
        ):
            probe = release_diff._probe_migrate_upgrade(bundle, self.root, 1.0)
        self.assertFalse(probe.supported)
        self.assertEqual(probe.reason, "probe-failed")
        self.assertIn("timed out", probe.detail.lower())

    def test_migrate_probe_is_called_directly_without_legacy_alias(self):
        self.assertFalse(hasattr(release_diff, "_supports_migrate_upgrade"))
        payload = document(0, findings=[finding("info")])
        baseline = self.make_release("v1.5.2", {"alpha": payload})
        candidate = self.make_release("v1.6.0", {"alpha": payload})
        pilot, commit = self._installed_pilot()
        corpus = self.root / "corpus-probe-direct.json"
        corpus.write_text(
            json.dumps([{"name": "alpha", "root": str(pilot), "commit": commit}]),
            encoding="utf-8",
        )
        probes = [
            release_diff.MigrateUpgradeProbe(False, "probe-failed", "mocked probe detail"),
            release_diff.MigrateUpgradeProbe(True, "supported"),
        ]
        with mock.patch.object(
            release_diff, "_probe_migrate_upgrade", side_effect=probes
        ) as probe:
            code, report, _ = self.run_gate(baseline, candidate, corpus)
        self.assertEqual(code, 0, report)
        self.assertEqual(probe.call_count, 2)
        skipped = report["projects"][0].get("reinstall_skipped") or []
        self.assertEqual(len(skipped), 1, report)
        self.assertEqual(skipped[0]["label"], "baseline")
        self.assertEqual(skipped[0]["reason"], "probe-failed")
        self.assertIn("mocked probe detail", skipped[0]["detail"])

    def test_corpus_archive_is_written_when_regeneration_blocks(self):
        import release_diff_corpus as corpus

        golden = self.root / "golden-blocked"
        shutil.copytree(FIXTURE_ROOT / "repo_corpus", golden)
        changed = golden / "cases" / "clean" / "crates" / "alpha-core" / "src" / "lib.rs"
        changed.write_text(changed.read_text(encoding="utf-8") + "// drift\n", encoding="utf-8")
        payload = document(0)
        baseline = self.make_release("v1.5.2", {"clean": payload})
        candidate = self.make_release("v1.6.0", {"clean": payload})
        archive = self.root / "blocked-archive"
        code = corpus.run_gate(
            baseline=Path(baseline),
            candidate=Path(candidate),
            golden_root=golden,
            allowlist=None,
            out=None,
            archive=archive,
            timeout=10,
            quiet=True,
        )
        self.assertEqual(code, 1)
        report = json.loads((archive / "release-diff.json").read_text(encoding="utf-8"))
        self.assertFalse(report["ok"])
        self.assertTrue(report.get("problems") or report.get("blocked_reason"))
        hashes = json.loads((archive / "bundle-hashes.json").read_text(encoding="utf-8"))
        self.assertIn("baseline", hashes)
        self.assertIn("corpus", hashes)

    def test_corpus_archive_is_written_when_release_diff_cannot_run(self):
        import release_diff_corpus as corpus

        payload = document(0)
        baseline = self.make_release(
            "v1.5.2", {"clean": payload}, supports_no_revalidate=False
        )
        candidate = self.make_release("v1.6.0", {"clean": payload})
        archive = self.root / "early-archive"
        out = io.StringIO()
        with redirect_stderr(out):
            code = corpus.run_gate(
                baseline=Path(baseline),
                candidate=Path(candidate),
                golden_root=FIXTURE_ROOT / "repo_corpus",
                allowlist=None,
                out=None,
                archive=archive,
                timeout=10,
                quiet=True,
            )
        self.assertEqual(code, 2)
        report = json.loads((archive / "release-diff.json").read_text(encoding="utf-8"))
        self.assertFalse(report["ok"])
        self.assertTrue(report.get("problems") or report.get("blocked_reason"))
        self.assertTrue((archive / "bundle-hashes.json").is_file())

    def test_corpus_gate_prints_blocked_line_when_report_fails_without_problems(self):
        import release_diff_corpus as corpus

        expected = json.loads(
            (FIXTURE_ROOT / "repo_corpus" / "expected.json").read_text(encoding="utf-8")
        )["cases"]
        responses = {}
        for name, record in expected.items():
            base = record["baseline"]
            responses[name] = {
                "result": {
                    "exit_code": base["reported_exit_code"],
                    "conditions": base["conditions"],
                },
                "findings": base["findings"],
            }
        baseline = self.make_release("v1.5.2", responses)
        candidate = self.make_release("v1.6.0", responses)
        allowlist = self.root / "stale-allowlist.json"
        allowlist.write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "scope": "repo-corpus",
                    "entries": [
                        {
                            "id": "stale-entry",
                            "project": "clean",
                            "kind": "exit-code",
                            "exit_code_from": 0,
                            "exit_code_to": 1,
                            "changelog": "1.6.0",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        out, err = io.StringIO(), io.StringIO()
        with redirect_stderr(err):
            code = corpus.run_gate(
                baseline=Path(baseline),
                candidate=Path(candidate),
                golden_root=FIXTURE_ROOT / "repo_corpus",
                allowlist=allowlist,
                out=None,
                archive=None,
                timeout=10,
                quiet=False,
            )
        self.assertEqual(code, 1)
        self.assertIn("blocked:", err.getvalue())


    def test_corpus_gate_default_allowlist_and_mismatched_scope(self) -> None:
        import release_diff_corpus as corpus

        self.assertEqual(
            corpus.DEFAULT_ALLOWLIST,
            ROOT / "release-diff-corpus-allowlist.json",
        )
        payload = document(0)
        baseline = self.make_release("v1.5.2", {"clean": payload})
        candidate = self.make_release("v1.6.0", {"clean": payload})
        # A pilot-scoped (or legacy unscoped) allowlist is refused by the
        # corpus gate with exit 2 before any bundle runs.
        err = io.StringIO()
        with redirect_stderr(err):
            code = corpus.run_gate(
                baseline=Path(baseline),
                candidate=Path(candidate),
                golden_root=FIXTURE_ROOT / "repo_corpus",
                allowlist=ROOT / "release-diff-allowlist.json",
                out=None,
                archive=None,
                timeout=10,
                quiet=True,
            )
        self.assertEqual(code, 2)
        legacy = self.write_allowlist(
            "legacy-corpus-allowlist.json", [], version=None
        )
        with redirect_stderr(io.StringIO()):
            code = corpus.run_gate(
                baseline=Path(baseline),
                candidate=Path(candidate),
                golden_root=FIXTURE_ROOT / "repo_corpus",
                allowlist=legacy,
                out=None,
                archive=None,
                timeout=10,
                quiet=True,
            )
        self.assertEqual(code, 2)

    def test_corpus_blocked_out_is_written_and_unwritable_archive_keeps_error(self):
        import release_diff_corpus as corpus

        payload = document(0)
        baseline = self.make_release("v1.5.2", {"clean": payload})
        candidate = self.make_release("v1.6.0", {"clean": payload})
        missing_golden = self.root / "missing-golden"
        out_path = self.root / "blocked-out.json"
        archive = self.root / "archive-is-a-file"
        archive.write_text("not a directory\n", encoding="utf-8")
        err = io.StringIO()
        with redirect_stderr(err):
            code = corpus.main(
                [
                    "--baseline", str(baseline),
                    "--candidate", str(candidate),
                    "--golden-root", str(missing_golden),
                    "--out", str(out_path),
                    "--archive", str(archive),
                    "--quiet",
                ]
            )
        self.assertEqual(code, 3, err.getvalue())
        self.assertIn("expected.json", err.getvalue())
        self.assertIn("warning", err.getvalue().lower())
        self.assertNotIn("Traceback", err.getvalue())
        report = json.loads(out_path.read_text(encoding="utf-8"))
        self.assertFalse(report["ok"])
        self.assertIn("expected.json", report["blocked_reason"])

    def test_corpus_blocked_out_is_honoured_without_archive(self):
        import release_diff_corpus as corpus

        golden = self.root / "golden-blocked-out"
        shutil.copytree(FIXTURE_ROOT / "repo_corpus", golden)
        changed = golden / "cases" / "clean" / "crates" / "alpha-core" / "src" / "lib.rs"
        changed.write_text(changed.read_text(encoding="utf-8") + "// drift\n", encoding="utf-8")
        payload = document(0)
        baseline = self.make_release("v1.5.2", {"clean": payload})
        candidate = self.make_release("v1.6.0", {"clean": payload})
        out_path = self.root / "regen-blocked-out.json"
        code = corpus.run_gate(
            baseline=Path(baseline),
            candidate=Path(candidate),
            golden_root=golden,
            allowlist=None,
            out=out_path,
            archive=None,
            timeout=10,
            quiet=True,
        )
        self.assertEqual(code, 1)
        report = json.loads(out_path.read_text(encoding="utf-8"))
        self.assertFalse(report["ok"])
        self.assertTrue(report.get("blocked"))

    def test_corpus_blocked_archive_survives_bundle_hash_error(self):
        import release_diff_corpus as corpus

        payload = document(0)
        baseline = self.make_release("v1.5.2", {"clean": payload})
        candidate = self.make_release("v1.6.0", {"clean": payload})
        archive = self.root / "blocked-hash-archive"
        out_path = self.root / "blocked-hash-out.json"
        err = io.StringIO()
        with (
            mock.patch.object(
                corpus, "_bundle_hashes", side_effect=OSError("hash boom")
            ),
            redirect_stderr(err),
        ):
            code = corpus.main(
                [
                    "--baseline", str(baseline),
                    "--candidate", str(candidate),
                    "--golden-root", str(self.root / "missing-golden"),
                    "--out", str(out_path),
                    "--archive", str(archive),
                    "--quiet",
                ]
            )
        self.assertEqual(code, 3, err.getvalue())
        self.assertIn("expected.json", err.getvalue())
        self.assertIn("warning", err.getvalue().lower())
        self.assertIn("archive", err.getvalue().lower())
        self.assertNotIn("Traceback", err.getvalue())
        self.assertTrue(out_path.is_file())
        report = json.loads(out_path.read_text(encoding="utf-8"))
        self.assertFalse(report["ok"])

    def test_corpus_early_release_diff_error_gets_blocked_archive_and_out(self):
        import release_diff_corpus as corpus

        payload = document(0)
        baseline = self.make_release("v1.5.2", {"clean": payload})
        candidate = self.make_release("v1.6.0", {"clean": payload})
        archive = self.root / "release-diff-error-archive"
        out_path = self.root / "release-diff-error-out.json"
        err = io.StringIO()
        with (
            mock.patch.object(
                corpus.release_diff,
                "main",
                side_effect=release_diff.ReleaseDiffError("bad bundle input"),
            ),
            redirect_stderr(err),
        ):
            code = corpus.main(
                [
                    "--baseline", str(baseline),
                    "--candidate", str(candidate),
                    "--golden-root", str(FIXTURE_ROOT / "repo_corpus"),
                    "--out", str(out_path),
                    "--archive", str(archive),
                    "--quiet",
                ]
            )
        self.assertEqual(code, 2, err.getvalue())
        self.assertIn("bad bundle input", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())
        for path in (out_path, archive / "release-diff.json"):
            report = json.loads(path.read_text(encoding="utf-8"))
            self.assertFalse(report["ok"])
            self.assertIn("bad bundle input", report["blocked_reason"])

    def test_corpus_release_diff_oserror_gets_blocked_archive_and_out(self):
        import release_diff_corpus as corpus

        payload = document(0)
        baseline = self.make_release("v1.5.2", {"clean": payload})
        candidate = self.make_release("v1.6.0", {"clean": payload})
        archive = self.root / "release-diff-oserror-archive"
        out_path = self.root / "release-diff-oserror-out.json"
        err = io.StringIO()
        with (
            mock.patch.object(
                corpus,
                "_run_release_diff",
                side_effect=OSError("release_diff io boom"),
            ),
            redirect_stderr(err),
        ):
            code = corpus.main(
                [
                    "--baseline", str(baseline),
                    "--candidate", str(candidate),
                    "--golden-root", str(FIXTURE_ROOT / "repo_corpus"),
                    "--out", str(out_path),
                    "--archive", str(archive),
                    "--quiet",
                ]
            )
        self.assertEqual(code, 2, err.getvalue())
        self.assertIn("release_diff io boom", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())
        for path in (out_path, archive / "release-diff.json"):
            report = json.loads(path.read_text(encoding="utf-8"))
            self.assertFalse(report["ok"])
            self.assertIn("release_diff io boom", report["blocked_reason"])

    def test_corpus_report_read_oserror_gets_blocked_archive_and_out(self):
        import release_diff_corpus as corpus

        payload = document(0)
        baseline = self.make_release("v1.5.2", {"clean": payload})
        candidate = self.make_release("v1.6.0", {"clean": payload})
        archive = self.root / "report-read-archive"
        out_path = self.root / "report-read-out.json"
        real_read_text = Path.read_text

        def fake_run_release_diff(*, report_path, **_kwargs):
            report_path.write_text("{}", encoding="utf-8")
            return 0

        def flaky_read_text(path, *args, **kwargs):
            if path.name == "report.json":
                raise OSError("report read boom")
            return real_read_text(path, *args, **kwargs)

        err = io.StringIO()
        with (
            mock.patch.object(
                corpus, "_run_release_diff", side_effect=fake_run_release_diff
            ),
            mock.patch.object(Path, "read_text", flaky_read_text),
            redirect_stderr(err),
        ):
            code = corpus.main(
                [
                    "--baseline", str(baseline),
                    "--candidate", str(candidate),
                    "--golden-root", str(FIXTURE_ROOT / "repo_corpus"),
                    "--out", str(out_path),
                    "--archive", str(archive),
                    "--quiet",
                ]
            )
        self.assertEqual(code, 2, err.getvalue())
        self.assertIn("report read boom", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())
        for path in (out_path, archive / "release-diff.json"):
            report = json.loads(path.read_text(encoding="utf-8"))
            self.assertFalse(report["ok"])
            self.assertIn("report read boom", report["blocked_reason"])

    def test_corpus_report_parse_error_gets_blocked_archive_and_out(self):
        import release_diff_corpus as corpus

        payload = document(0)
        baseline = self.make_release("v1.5.2", {"clean": payload})
        candidate = self.make_release("v1.6.0", {"clean": payload})
        archive = self.root / "report-parse-archive"
        out_path = self.root / "report-parse-out.json"

        def fake_run_release_diff(*, report_path, **_kwargs):
            report_path.write_text("{not valid json", encoding="utf-8")
            return 0

        err = io.StringIO()
        with (
            mock.patch.object(
                corpus, "_run_release_diff", side_effect=fake_run_release_diff
            ),
            redirect_stderr(err),
        ):
            code = corpus.main(
                [
                    "--baseline", str(baseline),
                    "--candidate", str(candidate),
                    "--golden-root", str(FIXTURE_ROOT / "repo_corpus"),
                    "--out", str(out_path),
                    "--archive", str(archive),
                    "--quiet",
                ]
            )
        self.assertEqual(code, 2, err.getvalue())
        self.assertIn("not valid JSON", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())
        for path in (out_path, archive / "release-diff.json"):
            report = json.loads(path.read_text(encoding="utf-8"))
            self.assertFalse(report["ok"])
            self.assertIn("not valid JSON", report["blocked_reason"])

    def test_corpus_unusable_report_payloads_get_blocked_archive_and_replace_stale_out(self):
        import release_diff_corpus as corpus

        payload = document(0)
        baseline = self.make_release("v1.5.2", {"clean": payload})
        candidate = self.make_release("v1.6.0", {"clean": payload})
        cases = [
            ("invalid-utf8", b"\xff", "UTF-8"),
            ("null", b"null", "JSON object"),
            ("list", b"[]", "JSON object"),
            ("big-int", b"1" * 5000, "not valid JSON"),
        ]
        for label, report_bytes, reason_fragment in cases:
            with self.subTest(payload=label):
                archive = self.root / f"unusable-report-{label}-archive"
                out_path = self.root / f"unusable-report-{label}-out.json"
                out_path.write_text('{"ok": true}\n', encoding="utf-8")

                def fake_run_release_diff(
                    *, report_path, _report_bytes=report_bytes, **_kwargs
                ):
                    report_path.write_bytes(_report_bytes)
                    return 0

                err = io.StringIO()
                with (
                    mock.patch.object(
                        corpus, "_run_release_diff", side_effect=fake_run_release_diff
                    ),
                    redirect_stderr(err),
                ):
                    code = corpus.main(
                        [
                            "--baseline", str(baseline),
                            "--candidate", str(candidate),
                            "--golden-root", str(FIXTURE_ROOT / "repo_corpus"),
                            "--out", str(out_path),
                            "--archive", str(archive),
                            "--quiet",
                        ]
                    )
                self.assertEqual(code, 2, err.getvalue())
                self.assertNotIn("Traceback", err.getvalue())
                self.assertIn(reason_fragment, err.getvalue())
                out_report = json.loads(out_path.read_text(encoding="utf-8"))
                self.assertFalse(out_report["ok"])
                self.assertTrue(out_report.get("blocked"))
                self.assertIn(reason_fragment, out_report["blocked_reason"])
                archived_report = json.loads(
                    (archive / "release-diff.json").read_text(encoding="utf-8")
                )
                self.assertEqual(archived_report, out_report)
                self.assertTrue((archive / "bundle-hashes.json").is_file())

    def test_corpus_unusable_report_payloads_return_3_when_explicit_archive_fails(self):
        import release_diff_corpus as corpus

        payload = document(0)
        baseline = self.make_release("v1.5.2", {"clean": payload})
        candidate = self.make_release("v1.6.0", {"clean": payload})
        cases = [
            ("invalid-utf8", b"\xff"),
            ("null", b"null"),
            ("list", b"[]"),
            ("big-int", b"1" * 5000),
        ]
        for label, report_bytes in cases:
            with self.subTest(payload=label):
                archive = self.root / f"unusable-report-failed-{label}-archive"
                archive.write_text("not a directory\n", encoding="utf-8")
                out_path = self.root / f"unusable-report-failed-{label}-out.json"
                out_path.write_text('{"ok": true}\n', encoding="utf-8")

                def fake_run_release_diff(
                    *, report_path, _report_bytes=report_bytes, **_kwargs
                ):
                    report_path.write_bytes(_report_bytes)
                    return 0

                err = io.StringIO()
                with (
                    mock.patch.object(
                        corpus, "_run_release_diff", side_effect=fake_run_release_diff
                    ),
                    redirect_stderr(err),
                ):
                    code = corpus.main(
                        [
                            "--baseline", str(baseline),
                            "--candidate", str(candidate),
                            "--golden-root", str(FIXTURE_ROOT / "repo_corpus"),
                            "--out", str(out_path),
                            "--archive", str(archive),
                            "--quiet",
                        ]
                    )
                self.assertEqual(code, 3, err.getvalue())
                self.assertNotIn("Traceback", err.getvalue())
                self.assertIn("warning", err.getvalue().lower())
                self.assertIn("archive", err.getvalue().lower())
                out_report = json.loads(out_path.read_text(encoding="utf-8"))
                self.assertFalse(out_report["ok"])
                self.assertTrue(out_report.get("blocked"))
                self.assertTrue(out_report["blocked_reason"])

    def test_corpus_report_metadata_oserror_gets_blocked_archive_and_replaces_stale_out(self):
        import release_diff_corpus as corpus

        payload = document(0)
        baseline = self.make_release("v1.5.2", {"clean": payload})
        candidate = self.make_release("v1.6.0", {"clean": payload})
        archive = self.root / "report-metadata-archive"
        out_path = self.root / "report-metadata-out.json"
        out_path.write_text('{"ok": true}\n', encoding="utf-8")
        real_is_file = Path.is_file

        def fake_run_release_diff(*, report_path, **_kwargs):
            report_path.write_text('{"ok": true}', encoding="utf-8")
            return 0

        def flaky_is_file(path, *args, **kwargs):
            if path.name == "report.json":
                raise PermissionError("report metadata denied")
            return real_is_file(path, *args, **kwargs)

        err = io.StringIO()
        with (
            mock.patch.object(
                corpus, "_run_release_diff", side_effect=fake_run_release_diff
            ),
            mock.patch.object(Path, "is_file", flaky_is_file),
            redirect_stderr(err),
        ):
            code = corpus.main(
                [
                    "--baseline", str(baseline),
                    "--candidate", str(candidate),
                    "--golden-root", str(FIXTURE_ROOT / "repo_corpus"),
                    "--out", str(out_path),
                    "--archive", str(archive),
                    "--quiet",
                ]
            )
        self.assertEqual(code, 2, err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())
        self.assertIn("report metadata denied", err.getvalue())
        out_report = json.loads(out_path.read_text(encoding="utf-8"))
        self.assertFalse(out_report["ok"])
        self.assertTrue(out_report.get("blocked"))
        self.assertIn("report metadata denied", out_report["blocked_reason"])
        archived_report = json.loads(
            (archive / "release-diff.json").read_text(encoding="utf-8")
        )
        self.assertEqual(archived_report, out_report)
        self.assertTrue((archive / "bundle-hashes.json").is_file())

    def test_corpus_report_metadata_oserror_returns_3_when_explicit_archive_fails(self):
        import release_diff_corpus as corpus

        payload = document(0)
        baseline = self.make_release("v1.5.2", {"clean": payload})
        candidate = self.make_release("v1.6.0", {"clean": payload})
        archive = self.root / "report-metadata-failed-archive"
        archive.write_text("not a directory\n", encoding="utf-8")
        out_path = self.root / "report-metadata-failed-out.json"
        out_path.write_text('{"ok": true}\n', encoding="utf-8")
        real_is_file = Path.is_file

        def fake_run_release_diff(*, report_path, **_kwargs):
            report_path.write_text('{"ok": true}', encoding="utf-8")
            return 0

        def flaky_is_file(path, *args, **kwargs):
            if path.name == "report.json":
                raise PermissionError("report metadata denied")
            return real_is_file(path, *args, **kwargs)

        err = io.StringIO()
        with (
            mock.patch.object(
                corpus, "_run_release_diff", side_effect=fake_run_release_diff
            ),
            mock.patch.object(Path, "is_file", flaky_is_file),
            redirect_stderr(err),
        ):
            code = corpus.main(
                [
                    "--baseline", str(baseline),
                    "--candidate", str(candidate),
                    "--golden-root", str(FIXTURE_ROOT / "repo_corpus"),
                    "--out", str(out_path),
                    "--archive", str(archive),
                    "--quiet",
                ]
            )
        self.assertEqual(code, 3, err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())
        self.assertIn("warning", err.getvalue().lower())
        self.assertIn("archive", err.getvalue().lower())
        out_report = json.loads(out_path.read_text(encoding="utf-8"))
        self.assertFalse(out_report["ok"])
        self.assertTrue(out_report.get("blocked"))
        self.assertIn("report metadata denied", out_report["blocked_reason"])

    def test_corpus_malformed_report_structures_get_blocked_archive_and_replace_stale_out(self):
        import release_diff_corpus as corpus

        payload = document(0)
        baseline = self.make_release("v1.5.2", {"clean": payload})
        candidate = self.make_release("v1.6.0", {"clean": payload})
        base_report = {
            "schema_version": "1.0",
            "ok": True,
            "baseline": {
                "version": "1.5.2",
                "sha256": "sha256:" + "a" * 64,
                "content_hash": None,
            },
            "candidate": {
                "version": "1.6.0",
                "sha256": "sha256:" + "b" * 64,
                "content_hash": None,
            },
            "projects": [],
            "unused_allowlist_entries": [],
            "unevaluated_allowlist_entries": [],
            "summary": {
                "projects": 0,
                "unchanged": 0,
                "mapped": 0,
                "unmapped": 0,
                "errors": 0,
                "differences": 0,
                "unmapped_differences": 0,
                "unused_allowlist_entries": 0,
                "unevaluated_allowlist_entries": 0,
            },
        }
        cases = [
            ("projects-null", {"projects": None}, "'projects'"),
            ("projects-entry-null", {"projects": [None]}, "'projects[0]'"),
            ("baseline-null", {"baseline": None}, "'baseline'"),
            ("candidate-list", {"candidate": []}, "'candidate'"),
            ("summary-null", {"summary": None}, "'summary'"),
            (
                "unused-allowlist-null",
                {"unused_allowlist_entries": None},
                "'unused_allowlist_entries'",
            ),
            (
                "unevaluated-allowlist-object",
                {"unevaluated_allowlist_entries": {}},
                "'unevaluated_allowlist_entries'",
            ),
            (
                "project-differences-null",
                {
                    "projects": [
                        {"name": "clean", "status": "unchanged", "differences": None}
                    ]
                },
                "differences",
            ),
        ]
        for label, changes, reason_fragment in cases:
            with self.subTest(report=label):
                archive = self.root / f"malformed-report-{label}-archive"
                out_path = self.root / f"malformed-report-{label}-out.json"
                out_path.write_text('{"ok": true}\n', encoding="utf-8")
                malformed = dict(base_report)
                malformed.update(changes)
                report_bytes = json.dumps(malformed).encode("utf-8")

                def fake_run_release_diff(
                    *, report_path, _report_bytes=report_bytes, **_kwargs
                ):
                    report_path.write_bytes(_report_bytes)
                    return 0

                err = io.StringIO()
                with (
                    mock.patch.object(
                        corpus, "_run_release_diff", side_effect=fake_run_release_diff
                    ),
                    redirect_stderr(err),
                ):
                    code = corpus.main(
                        [
                            "--baseline", str(baseline),
                            "--candidate", str(candidate),
                            "--golden-root", str(FIXTURE_ROOT / "repo_corpus"),
                            "--out", str(out_path),
                            "--archive", str(archive),
                            "--quiet",
                        ]
                    )
                self.assertEqual(code, 2, err.getvalue())
                self.assertNotIn("Traceback", err.getvalue())
                self.assertIn(reason_fragment, err.getvalue())
                out_report = json.loads(out_path.read_text(encoding="utf-8"))
                self.assertFalse(out_report["ok"])
                self.assertTrue(out_report.get("blocked"))
                self.assertIn(reason_fragment, out_report["blocked_reason"])
                archived_report = json.loads(
                    (archive / "release-diff.json").read_text(encoding="utf-8")
                )
                self.assertEqual(archived_report, out_report)
                self.assertTrue((archive / "bundle-hashes.json").is_file())

    def test_corpus_malformed_report_structures_return_3_when_explicit_archive_fails(self):
        import release_diff_corpus as corpus

        payload = document(0)
        baseline = self.make_release("v1.5.2", {"clean": payload})
        candidate = self.make_release("v1.6.0", {"clean": payload})
        base_report = {
            "schema_version": "1.0",
            "ok": True,
            "baseline": {
                "version": "1.5.2",
                "sha256": "sha256:" + "a" * 64,
                "content_hash": None,
            },
            "candidate": {
                "version": "1.6.0",
                "sha256": "sha256:" + "b" * 64,
                "content_hash": None,
            },
            "projects": [],
            "unused_allowlist_entries": [],
            "unevaluated_allowlist_entries": [],
            "summary": {
                "projects": 0,
                "unchanged": 0,
                "mapped": 0,
                "unmapped": 0,
                "errors": 0,
                "differences": 0,
                "unmapped_differences": 0,
                "unused_allowlist_entries": 0,
                "unevaluated_allowlist_entries": 0,
            },
        }
        cases = [
            ("projects-null", {"projects": None}, "'projects'"),
            ("projects-entry-null", {"projects": [None]}, "'projects[0]'"),
            ("baseline-null", {"baseline": None}, "'baseline'"),
            ("candidate-list", {"candidate": []}, "'candidate'"),
            ("summary-null", {"summary": None}, "'summary'"),
            (
                "unused-allowlist-null",
                {"unused_allowlist_entries": None},
                "'unused_allowlist_entries'",
            ),
            (
                "unevaluated-allowlist-object",
                {"unevaluated_allowlist_entries": {}},
                "'unevaluated_allowlist_entries'",
            ),
            (
                "project-differences-null",
                {
                    "projects": [
                        {"name": "clean", "status": "unchanged", "differences": None}
                    ]
                },
                "differences",
            ),
        ]
        for label, changes, reason_fragment in cases:
            with self.subTest(report=label):
                archive = self.root / f"malformed-report-failed-{label}-archive"
                archive.write_text("not a directory\n", encoding="utf-8")
                out_path = self.root / f"malformed-report-failed-{label}-out.json"
                out_path.write_text('{"ok": true}\n', encoding="utf-8")
                malformed = dict(base_report)
                malformed.update(changes)
                report_bytes = json.dumps(malformed).encode("utf-8")

                def fake_run_release_diff(
                    *, report_path, _report_bytes=report_bytes, **_kwargs
                ):
                    report_path.write_bytes(_report_bytes)
                    return 0

                err = io.StringIO()
                with (
                    mock.patch.object(
                        corpus, "_run_release_diff", side_effect=fake_run_release_diff
                    ),
                    redirect_stderr(err),
                ):
                    code = corpus.main(
                        [
                            "--baseline", str(baseline),
                            "--candidate", str(candidate),
                            "--golden-root", str(FIXTURE_ROOT / "repo_corpus"),
                            "--out", str(out_path),
                            "--archive", str(archive),
                            "--quiet",
                        ]
                    )
                self.assertEqual(code, 3, err.getvalue())
                self.assertNotIn("Traceback", err.getvalue())
                self.assertIn("warning", err.getvalue().lower())
                self.assertIn("archive", err.getvalue().lower())
                out_report = json.loads(out_path.read_text(encoding="utf-8"))
                self.assertFalse(out_report["ok"])
                self.assertTrue(out_report.get("blocked"))
                self.assertIn(reason_fragment, out_report["blocked_reason"])

    def test_corpus_materialization_oserror_gets_blocked_archive_and_out(self):
        import release_diff_corpus as corpus

        payload = document(0)
        baseline = self.make_release("v1.5.2", {"clean": payload})
        candidate = self.make_release("v1.6.0", {"clean": payload})
        archive = self.root / "materialize-error-archive"
        out_path = self.root / "materialize-error-out.json"
        err = io.StringIO()
        with (
            mock.patch.object(
                corpus, "materialize_case", side_effect=OSError("git binary missing")
            ),
            redirect_stderr(err),
        ):
            code = corpus.main(
                [
                    "--baseline", str(baseline),
                    "--candidate", str(candidate),
                    "--golden-root", str(FIXTURE_ROOT / "repo_corpus"),
                    "--out", str(out_path),
                    "--archive", str(archive),
                    "--quiet",
                ]
            )
        self.assertEqual(code, 2, err.getvalue())
        self.assertIn("git binary missing", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())
        for path in (out_path, archive / "release-diff.json"):
            report = json.loads(path.read_text(encoding="utf-8"))
            self.assertFalse(report["ok"])
            self.assertIn("git binary missing", report["blocked_reason"])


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


def _published_release_bundles() -> list[Path]:
    import re

    releases_dir = ROOT / "releases"
    found: list[tuple[tuple[int, ...], Path]] = []
    if releases_dir.is_dir():
        for path in releases_dir.iterdir():
            match = re.fullmatch(r"v(\d+)\.(\d+)\.(\d+)", path.name)
            if not match:
                continue
            bundle = path / "ligature.pyz"
            if bundle.is_file():
                found.append((tuple(int(part) for part in match.groups()), bundle))
    found.sort(key=lambda item: item[0])
    return [bundle for _version, bundle in found]


def _select_release_pair(bundles: list[Path]) -> tuple[Path | None, Path | None]:
    if not bundles:
        return None, None
    if len(bundles) > 1:
        return bundles[-2], bundles[-1]
    return bundles[0], bundles[0]


_RELEASE_BUNDLES = _published_release_bundles()
_RELEASE_BASELINE, _RELEASE_CANDIDATE = _select_release_pair(_RELEASE_BUNDLES)
_HAS_RELEASE_PAIR = len(_RELEASE_BUNDLES) > 1


class RepoReleaseCorpusTest(unittest.TestCase):
    GOLDEN = FIXTURE_ROOT / "repo_corpus"
    BASELINE = _RELEASE_BASELINE
    CANDIDATE = _RELEASE_CANDIDATE

    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory(prefix="ligature-release-corpus-test-")
        self.root = Path(self._temporary.name)
        self.addCleanup(self._temporary.cleanup)

    def make_release(
        self,
        name: str,
        responses: dict[str, dict],
        *,
        version: str | None = None,
        extra_files: dict[str, bytes] | None = None,
    ) -> Path:
        """Build a small attested zipapp release with matching provenance."""
        import adjudicator

        release = self.root / name
        release.mkdir(parents=True, exist_ok=True)
        (release / "responses").mkdir(parents=True, exist_ok=True)
        release_version = version if version is not None else name.removeprefix("v")
        artifact = release / "ligature.pyz"
        main_source = (
            "import sys\n"
            "from pathlib import Path\n"
            "release = str(Path(sys.argv[0]).resolve().parent)\n"
            "sys.argv = [sys.argv[0], release, *sys.argv[1:]]\n"
            "from fake_ligature import main\n"
            "raise SystemExit(main())\n"
        )
        members = {
            "__main__.py": main_source.encode("utf-8"),
            "fake_ligature.py": FAKE_BINARY.read_bytes(),
        }
        for arcname, data in (extra_files or {}).items():
            members[arcname] = data
        manifest = {
            arcname: "sha256:" + hashlib.sha256(data).hexdigest()
            for arcname, data in sorted(members.items())
        }
        content_hash = adjudicator.hash_manifest(manifest)
        attestation = {
            "attestation_version": "1.0",
            "product_name": adjudicator.PRODUCT_NAME,
            "product_version": release_version,
            "content_hash": content_hash,
            "bundle_file_count": len(manifest),
            "bundle_manifest": manifest,
        }
        with zipfile.ZipFile(artifact, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for arcname, data in sorted(members.items()):
                archive.writestr(arcname, data)
            archive.writestr(
                adjudicator.ATTESTATION_ARCNAME,
                json.dumps(attestation, indent=2, sort_keys=True) + "\n",
            )
        artifact_sha256 = "sha256:" + hashlib.sha256(artifact.read_bytes()).hexdigest()
        provenance = {
            "provenance_version": "1.0",
            "product_name": adjudicator.PRODUCT_NAME,
            "product_version": release_version,
            "artifact": artifact.name,
            "artifact_sha256": artifact_sha256,
            "content_hash": content_hash,
            "bundle_file_count": len(manifest),
        }
        (release / "PROVENANCE.json").write_text(
            json.dumps(provenance, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        for project, payload in responses.items():
            (release / "responses" / f"{project}.json").write_text(
                json.dumps(payload), encoding="utf-8"
            )
        return artifact

    def _golden_for_baseline(self, baseline: Path) -> Path:
        """Copy the committed corpus and pin its baseline identity to ``baseline``.

        The committed expected.json pins the newest published release for the
        release gate.  The real-bundle tests compare the previous release as
        baseline with the newest as candidate, so only the baseline identity
        pin is adjusted in a temporary copy; the committed observation, input
        and commit pins remain enforced unchanged.
        """
        if baseline is None:
            self.fail("no published release bundles found")
        golden = self.root / f"golden-{baseline.parent.name}"
        if not golden.exists():
            shutil.copytree(self.GOLDEN, golden)
            expected_path = golden / "expected.json"
            expected = json.loads(expected_path.read_text(encoding="utf-8"))
            bundle = release_diff.bundle_from_path(baseline)
            expected["baseline"] = {
                "version": bundle.version,
                "sha256": bundle.sha256,
                "content_hash": bundle.content_hash,
            }
            expected_path.write_text(
                json.dumps(expected, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
        return golden

    def test_golden_cases_materialize_deterministically_and_match_pins(self) -> None:
        import release_diff_corpus as corpus

        expected_path, expected = corpus.load_expected(self.GOLDEN)
        self.assertTrue(expected_path.is_file())
        self.assertEqual(
            [case.name for case in corpus.load_manifest(self.GOLDEN)[1]],
            [
                "clean",
                "blocking-protected-write",
                "warning",
                "invalid-descriptor",
                "stale-evidence",
            ],
        )
        _meta1, first = corpus.materialize_all(self.GOLDEN, self.root / "first")
        _meta2, second = corpus.materialize_all(self.GOLDEN, self.root / "second")
        corpus.verify_regeneration(first, expected)
        corpus.verify_regeneration(second, expected)
        self.assertEqual(
            [item.git_commit for item in first],
            [item.git_commit for item in second],
        )
        self.assertEqual(
            [item.inputs_sha256 for item in first],
            [item.inputs_sha256 for item in second],
        )
        observations = {
            name: record["baseline"] for name, record in expected["cases"].items()
        }
        self.assertEqual(observations["clean"]["exit_code"], 0)
        self.assertEqual(observations["blocking-protected-write"]["exit_code"], 1)
        self.assertEqual(observations["warning"]["exit_code"], 0)
        self.assertTrue(
            any(finding["gate_id"] == "G5" for finding in observations["warning"]["findings"])
        )
        self.assertEqual(observations["invalid-descriptor"]["exit_code"], 5)
        self.assertEqual(observations["stale-evidence"]["exit_code"], 1)

    def test_golden_input_drift_blocks_regeneration(self) -> None:
        import release_diff_corpus as corpus

        golden = self.root / "golden"
        shutil.copytree(self.GOLDEN, golden)
        changed = golden / "cases" / "clean" / "crates" / "alpha-core" / "src" / "lib.rs"
        changed.write_text(changed.read_text(encoding="utf-8") + "// drift\n", encoding="utf-8")
        _expected_path, expected = corpus.load_expected(golden)
        _meta, materialized = corpus.materialize_all(golden, self.root / "repos")
        with self.assertRaises(corpus.GateBlocked) as raised:
            corpus.verify_regeneration(materialized, expected)
        self.assertIn("clean", str(raised.exception))

    def test_committed_baseline_pin_is_newest_release_bundle(self) -> None:
        import release_diff_corpus as corpus

        _expected_path, expected = corpus.load_expected(self.GOLDEN)
        self.assertTrue(_RELEASE_BUNDLES, "no releases/vX.Y.Z bundles found")
        newest = _RELEASE_BUNDLES[-1]
        newest_name = newest.parent.name
        newest_version = newest_name.removeprefix("v")
        self.assertEqual(
            expected["baseline"]["version"],
            newest_version,
            f"expected.json baseline pin is {expected['baseline']['version']!r} "
            f"but the newest releases/vX.Y.Z bundle is {newest_name!r}; re-pin with "
            f"--update-expected --baseline releases/{newest_name}/ligature.pyz",
        )

    def test_release_pair_selection_matches_available_bundles(self) -> None:
        bundles = _published_release_bundles()
        if _HAS_RELEASE_PAIR:
            self.assertGreaterEqual(len(bundles), 2)
            self.assertEqual(self.BASELINE, bundles[-2])
            self.assertEqual(self.CANDIDATE, bundles[-1])
            self.assertNotEqual(self.BASELINE, self.CANDIDATE)
        else:
            expected = bundles[-1] if bundles else None
            self.assertEqual(self.BASELINE, expected)
            self.assertEqual(self.CANDIDATE, expected)
        older = Path("/releases/v1.0.0/ligature.pyz")
        newer = Path("/releases/v1.1.0/ligature.pyz")
        self.assertEqual(_select_release_pair([older, newer]), (older, newer))
        self.assertEqual(_select_release_pair([newer]), (newer, newer))
        self.assertEqual(_select_release_pair([]), (None, None))

    def test_regenerate_has_no_candidate_parameter(self) -> None:
        import inspect

        import release_diff_corpus as corpus

        self.assertNotIn("candidate", inspect.signature(corpus.regenerate).parameters)
        with self.assertRaises(TypeError):
            corpus.regenerate(
                golden_root=self.root,
                baseline=self.root / "bundle",
                candidate=self.root / "bundle",
                timeout=1,
            )

    def test_corpus_normal_path_unwritable_archive_returns_distinct_nonzero_exit(self):
        import release_diff_corpus as corpus

        golden = self._clean_golden()
        response = {"clean": self._clean_response()}
        baseline = self.make_release("v1.5.2", response)
        candidate = self.make_release("v1.6.0", response)
        self.assertEqual(
            corpus.main(
                [
                    "--baseline", str(baseline),
                    "--update-expected",
                    "--golden-root", str(golden),
                    "--quiet",
                ]
            ),
            0,
        )
        out_path = self.root / "full-report.json"
        archive = self.root / "archive-is-a-file"
        archive.write_text("not a directory\n", encoding="utf-8")
        err = io.StringIO()
        with redirect_stderr(err):
            code = corpus.main(
                [
                    "--baseline", str(baseline),
                    "--candidate", str(candidate),
                    "--golden-root", str(golden),
                    "--out", str(out_path),
                    "--archive", str(archive),
                    "--quiet",
                ]
            )
        self.assertEqual(code, 3, err.getvalue())
        self.assertIn("warning", err.getvalue().lower())
        self.assertIn("archive", err.getvalue().lower())
        self.assertNotIn("Traceback", err.getvalue())
        report = json.loads(out_path.read_text(encoding="utf-8"))
        self.assertTrue(report["ok"])
        self.assertFalse(report.get("blocked", False))
        self.assertEqual(len(report["projects"]), 1)

    def test_corpus_normal_path_unwritable_archive_keeps_blocked_verdict_code(self):
        import release_diff_corpus as corpus

        golden = self._clean_golden()
        response = {"clean": self._clean_response()}
        baseline = self.make_release("v1.5.2", response)
        candidate = self.make_release("v1.6.0", response)
        self.assertEqual(
            corpus.main(
                [
                    "--baseline", str(baseline),
                    "--update-expected",
                    "--golden-root", str(golden),
                    "--quiet",
                ]
            ),
            0,
        )
        allowlist = self.root / "stale-archive-allowlist.json"
        allowlist.write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "scope": "repo-corpus",
                    "entries": [
                        {
                            "id": "stale-entry",
                            "project": "clean",
                            "kind": "exit-code",
                            "exit_code_from": 0,
                            "exit_code_to": 1,
                            "changelog": "1.6.0",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        out_path = self.root / "blocked-full-report.json"
        archive = self.root / "archive-is-a-file-blocked"
        archive.write_text("not a directory\n", encoding="utf-8")
        err = io.StringIO()
        with redirect_stderr(err):
            code = corpus.main(
                [
                    "--baseline", str(baseline),
                    "--candidate", str(candidate),
                    "--golden-root", str(golden),
                    "--allowlist", str(allowlist),
                    "--out", str(out_path),
                    "--archive", str(archive),
                    "--quiet",
                ]
            )
        self.assertEqual(code, 3, err.getvalue())
        self.assertIn("warning", err.getvalue().lower())
        self.assertIn("archive", err.getvalue().lower())
        self.assertNotIn("Traceback", err.getvalue())
        report = json.loads(out_path.read_text(encoding="utf-8"))
        self.assertFalse(report["ok"])
        self.assertFalse(report.get("blocked", False))
        self.assertEqual(report["projects"][0]["name"], "clean")

    def test_corpus_early_regeneration_block_unwritable_archive_returns_archive_exit(self):
        import release_diff_corpus as corpus

        golden = self.root / "golden-blocked-unwritable"
        shutil.copytree(FIXTURE_ROOT / "repo_corpus", golden)
        changed = golden / "cases" / "clean" / "crates" / "alpha-core" / "src" / "lib.rs"
        changed.write_text(changed.read_text(encoding="utf-8") + "// drift\n", encoding="utf-8")
        payload = document(0)
        baseline = self.make_release("v1.5.2", {"clean": payload})
        candidate = self.make_release("v1.6.0", {"clean": payload})
        archive = self.root / "blocked-archive-is-a-file"
        archive.write_text("not a directory\n", encoding="utf-8")
        out_path = self.root / "blocked-out.json"
        err = io.StringIO()
        with redirect_stderr(err):
            code = corpus.main(
                [
                    "--baseline", str(baseline),
                    "--candidate", str(candidate),
                    "--golden-root", str(golden),
                    "--out", str(out_path),
                    "--archive", str(archive),
                    "--quiet",
                ]
            )
        self.assertEqual(code, 3, err.getvalue())
        self.assertIn("warning", err.getvalue().lower())
        self.assertIn("archive", err.getvalue().lower())
        self.assertNotIn("Traceback", err.getvalue())
        report = json.loads(out_path.read_text(encoding="utf-8"))
        self.assertFalse(report["ok"])
        self.assertTrue(report["blocked"])

    def test_corpus_normal_path_unwritable_out_warns_and_keeps_pass_exit(self):
        import release_diff_corpus as corpus

        golden = self._clean_golden()
        response = {"clean": self._clean_response()}
        baseline = self.make_release("v1.5.2", response)
        candidate = self.make_release("v1.6.0", response)
        self.assertEqual(
            corpus.main(
                [
                    "--baseline", str(baseline),
                    "--update-expected",
                    "--golden-root", str(golden),
                    "--quiet",
                ]
            ),
            0,
        )
        out_path = self.root / "out-is-a-directory-pass"
        out_path.mkdir()
        archive = self.root / "pass-verdict-archive"
        err = io.StringIO()
        with redirect_stderr(err):
            code = corpus.main(
                [
                    "--baseline", str(baseline),
                    "--candidate", str(candidate),
                    "--golden-root", str(golden),
                    "--out", str(out_path),
                    "--archive", str(archive),
                    "--quiet",
                ]
            )
        self.assertEqual(code, 0, err.getvalue())
        self.assertIn("warning", err.getvalue().lower())
        self.assertIn("report", err.getvalue().lower())
        self.assertNotIn("Traceback", err.getvalue())
        report = json.loads((archive / "release-diff.json").read_text(encoding="utf-8"))
        self.assertTrue(report["ok"])

    def test_corpus_normal_path_unwritable_out_warns_and_keeps_blocked_exit(self):
        import release_diff_corpus as corpus

        golden = self._clean_golden()
        response = {"clean": self._clean_response()}
        baseline = self.make_release("v1.5.2", response)
        candidate = self.make_release("v1.6.0", response)
        self.assertEqual(
            corpus.main(
                [
                    "--baseline", str(baseline),
                    "--update-expected",
                    "--golden-root", str(golden),
                    "--quiet",
                ]
            ),
            0,
        )
        allowlist = self.root / "stale-allowlist.json"
        allowlist.write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "scope": "repo-corpus",
                    "entries": [
                        {
                            "id": "stale-entry",
                            "project": "clean",
                            "kind": "exit-code",
                            "exit_code_from": 0,
                            "exit_code_to": 1,
                            "changelog": "1.6.0",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        out_path = self.root / "out-is-a-directory"
        out_path.mkdir()
        archive = self.root / "blocked-verdict-archive"
        err = io.StringIO()
        with redirect_stderr(err):
            code = corpus.main(
                [
                    "--baseline", str(baseline),
                    "--candidate", str(candidate),
                    "--golden-root", str(golden),
                    "--allowlist", str(allowlist),
                    "--out", str(out_path),
                    "--archive", str(archive),
                    "--quiet",
                ]
            )
        self.assertEqual(code, 1, err.getvalue())
        self.assertIn("warning", err.getvalue().lower())
        self.assertIn("report", err.getvalue().lower())
        self.assertNotIn("Traceback", err.getvalue())
        report = json.loads((archive / "release-diff.json").read_text(encoding="utf-8"))
        self.assertFalse(report["ok"])
        self.assertFalse(report.get("blocked", False))
        self.assertTrue(report["projects"])
        self.assertEqual(report["projects"][0]["name"], "clean")

    def test_blocked_writer_overwrites_stale_full_report(self):
        import release_diff_corpus as corpus

        out_path = self.root / "stale-full-report.json"
        stale = {
            "ok": True,
            "projects": [{"name": "clean", "status": "unchanged"}],
            "summary": {"projects": 1},
        }
        out_path.write_text(
            json.dumps(stale, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        err = io.StringIO()
        with redirect_stderr(err):
            corpus._record_blocked(
                archive=None,
                out=out_path,
                baseline=self.root / "baseline",
                candidate=self.root / "candidate",
                golden_root=self.root / "golden",
                expected_path=self.root / "golden" / "expected.json",
                allowlist=None,
                materialized=[],
                reason="late blocked report",
            )
        report = json.loads(out_path.read_text(encoding="utf-8"))
        self.assertFalse(report["ok"])
        self.assertTrue(report["blocked"])
        self.assertEqual(report["blocked_reason"], "late blocked report")
        self.assertNotIn("not overwriting", err.getvalue())

    def test_blocked_writer_preserves_full_report_written_by_current_run(self):
        import release_diff_corpus as corpus

        out_path = self.root / "current-full-report.json"
        full = {
            "ok": True,
            "projects": [{"name": "clean", "status": "unchanged"}],
            "summary": {"projects": 1},
        }
        original = json.dumps(full, indent=2, sort_keys=True) + "\n"
        out_path.write_text(original, encoding="utf-8")
        err = io.StringIO()
        with redirect_stderr(err):
            corpus._record_blocked(
                archive=None,
                out=out_path,
                preserve_out=True,
                baseline=self.root / "baseline",
                candidate=self.root / "candidate",
                golden_root=self.root / "golden",
                expected_path=self.root / "golden" / "expected.json",
                allowlist=None,
                materialized=[],
                reason="late blocked report",
            )
        self.assertEqual(out_path.read_text(encoding="utf-8"), original)
        self.assertIn("not overwriting", err.getvalue())

    def test_blocked_run_replaces_stale_passing_report_at_out(self):
        import release_diff_corpus as corpus

        stale = {
            "ok": True,
            "blocked": False,
            "projects": [{"name": "clean", "status": "unchanged"}],
            "summary": {"projects": 1},
        }
        stale_text = json.dumps(stale, indent=2, sort_keys=True) + "\n"
        baseline = self.make_release("v1.5.2", {})
        candidate = self.make_release("v1.6.0", {})

        # Exit 2 early failure (unreadable input): no full report is produced,
        # but the stale passing report at --out must still be replaced.
        out_path = self.root / "stale-out-input.json"
        out_path.write_text(stale_text, encoding="utf-8")
        with redirect_stderr(io.StringIO()):
            code = corpus.main(
                [
                    "--baseline", str(baseline),
                    "--candidate", str(candidate),
                    "--golden-root", str(self.root / "missing-golden"),
                    "--out", str(out_path),
                    "--quiet",
                ]
            )
        self.assertEqual(code, 2)
        report = json.loads(out_path.read_text(encoding="utf-8"))
        self.assertFalse(report["ok"])
        self.assertTrue(report["blocked"])
        self.assertIn("expected.json", report["blocked_reason"])

        # Exit 1 golden-corpus regeneration drift: also blocked before a full
        # report is produced.
        golden = self.root / "stale-out-golden"
        shutil.copytree(FIXTURE_ROOT / "repo_corpus", golden)
        changed = golden / "cases" / "clean" / "crates" / "alpha-core" / "src" / "lib.rs"
        changed.write_text(changed.read_text(encoding="utf-8") + "// drift\n", encoding="utf-8")
        out_path = self.root / "stale-out-drift.json"
        out_path.write_text(stale_text, encoding="utf-8")
        with redirect_stderr(io.StringIO()):
            code = corpus.main(
                [
                    "--baseline", str(baseline),
                    "--candidate", str(candidate),
                    "--golden-root", str(golden),
                    "--out", str(out_path),
                    "--quiet",
                ]
            )
        self.assertEqual(code, 1)
        report = json.loads(out_path.read_text(encoding="utf-8"))
        self.assertFalse(report["ok"])
        self.assertTrue(report["blocked"])
        self.assertIn("regeneration", report["blocked_reason"])

    def _clean_golden(self) -> Path:
        golden = self.root / "golden-clean"
        shutil.copytree(self.GOLDEN / "cases" / "clean", golden / "cases" / "clean")
        manifest = json.loads((self.GOLDEN / "manifest.json").read_text(encoding="utf-8"))
        manifest["cases"] = [
            case for case in manifest["cases"] if case["name"] == "clean"
        ]
        (golden / "manifest.json").write_text(
            json.dumps(manifest, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        return golden

    def _clean_response(self) -> dict:
        expected = json.loads((self.GOLDEN / "expected.json").read_text(encoding="utf-8"))
        base = expected["cases"]["clean"]["baseline"]
        return {
            "result": {
                "exit_code": base["reported_exit_code"],
                "conditions": base["conditions"],
            },
            "findings": base["findings"],
        }

    def _genuine_clean_report(self):
        import release_diff_corpus as corpus

        golden = self._clean_golden()
        response = {"clean": self._clean_response()}
        baseline = self.make_release("v1.5.2", response)
        candidate = self.make_release("v1.6.0", response)
        self.assertEqual(
            corpus.main(
                [
                    "--baseline", str(baseline),
                    "--update-expected",
                    "--golden-root", str(golden),
                    "--quiet",
                ]
            ),
            0,
        )
        report_path = self.root / "genuine-clean-report.json"
        self.assertEqual(
            corpus.main(
                [
                    "--baseline", str(baseline),
                    "--candidate", str(candidate),
                    "--golden-root", str(golden),
                    "--out", str(report_path),
                    "--quiet",
                ]
            ),
            0,
        )
        return golden, baseline, candidate, json.loads(report_path.read_text(encoding="utf-8"))

    def _run_gate_with_report_bytes(
        self,
        *,
        corpus,
        golden: Path,
        baseline: Path,
        candidate: Path,
        report_bytes: bytes,
        quiet: bool,
        out: Path,
        archive: Path | None = None,
    ) -> tuple[int, str]:
        def fake_run_release_diff(*, report_path, **_kwargs):
            report_path.write_bytes(report_bytes)
            return 0

        argv = [
            "--baseline", str(baseline),
            "--candidate", str(candidate),
            "--golden-root", str(golden),
            "--out", str(out),
        ]
        if archive is not None:
            argv.extend(["--archive", str(archive)])
        if quiet:
            argv.append("--quiet")
        err = io.StringIO()
        with (
            mock.patch.object(corpus, "_run_release_diff", side_effect=fake_run_release_diff),
            redirect_stderr(err),
        ):
            code = corpus.main(argv)
        return code, err.getvalue()

    def _field_malformed_report_cases(self, report: dict):
        def summary_empty(mutation):
            mutation["summary"] = {}

        def summary_counter_type(mutation):
            mutation["summary"]["projects"] = "1"

        def summary_counter_negative(mutation):
            mutation["summary"]["errors"] = -1

        def skipped_empty_entry(mutation):
            mutation["projects"][0]["reinstall_skipped"] = [{}]

        def skipped_missing_reason(mutation):
            mutation["projects"][0]["reinstall_skipped"] = [
                {"label": "baseline", "detail": "x"}
            ]

        def skipped_detail_type(mutation):
            mutation["projects"][0]["reinstall_skipped"] = [
                {"label": "baseline", "reason": "not-advertised", "detail": 1}
            ]

        def mapped_by_non_string(mutation):
            mutation["projects"][0]["status"] = "mapped"
            mutation["projects"][0]["differences"] = [{"mapped_by": [1]}]

        def mapped_by_not_array(mutation):
            mutation["projects"][0]["status"] = "mapped"
            mutation["projects"][0]["differences"] = [{"mapped_by": "entry"}]

        def finding_base():
            return {
                "kind": "finding-added",
                "mapped_by": [],
                "gate_id": "g1b",
                "subject": "alpha::widget",
                "dedup_key": "g1b:alpha::widget:key",
                "severity": "high",
            }

        def finding_missing_field(mutation):
            difference = finding_base()
            difference["finding"] = {
                "severity": "high",
                "gate_id": "g1b",
                "subject": "alpha::widget",
            }
            mutation["projects"][0]["status"] = "unmapped"
            mutation["projects"][0]["differences"] = [difference]

        def finding_non_object(mutation):
            difference = finding_base()
            difference["finding"] = [1]
            mutation["projects"][0]["status"] = "unmapped"
            mutation["projects"][0]["differences"] = [difference]

        def finding_field_type(mutation):
            difference = finding_base()
            difference["finding"] = {
                "severity": 7,
                "gate_id": "g1b",
                "subject": "alpha::widget",
                "dedup_key": "g1b:alpha::widget:key",
            }
            mutation["projects"][0]["status"] = "unmapped"
            mutation["projects"][0]["differences"] = [difference]

        return [
            ("summary-empty", summary_empty, "summary.projects"),
            ("summary-counter-type", summary_counter_type, "summary.projects"),
            ("summary-counter-negative", summary_counter_negative, "summary.errors"),
            ("skipped-empty-entry", skipped_empty_entry, "reinstall_skipped[0].label"),
            ("skipped-missing-reason", skipped_missing_reason, "reinstall_skipped[0].reason"),
            ("skipped-detail-type", skipped_detail_type, "reinstall_skipped[0].detail"),
            ("mapped-by-non-string", mapped_by_non_string, "mapped_by[0]"),
            ("mapped-by-not-array", mapped_by_not_array, "mapped_by"),
            ("finding-missing-field", finding_missing_field, "finding.dedup_key"),
            ("finding-non-object", finding_non_object, "finding"),
            ("finding-field-type", finding_field_type, "finding.severity"),
        ]

    def _candidate_malformed_report_cases(self, report: dict):
        def absent(mutation):
            del mutation["candidate"]

        def empty(mutation):
            mutation["candidate"] = {}

        def missing_version(mutation):
            del mutation["candidate"]["version"]

        def missing_sha256(mutation):
            del mutation["candidate"]["sha256"]

        def missing_content_hash(mutation):
            del mutation["candidate"]["content_hash"]

        def empty_version(mutation):
            mutation["candidate"]["version"] = ""

        def empty_sha256(mutation):
            mutation["candidate"]["sha256"] = ""

        def empty_content_hash(mutation):
            mutation["candidate"]["content_hash"] = ""

        def all_empty(mutation):
            mutation["candidate"] = {
                "version": "",
                "sha256": "",
                "content_hash": "",
            }

        return [
            ("candidate-absent", absent, "'candidate'"),
            ("candidate-empty-object", empty, "candidate.version"),
            ("candidate-missing-version", missing_version, "candidate.version"),
            ("candidate-missing-sha256", missing_sha256, "candidate.sha256"),
            ("candidate-missing-content-hash", missing_content_hash, "candidate.content_hash"),
            ("candidate-empty-version", empty_version, "candidate.version"),
            ("candidate-empty-sha256", empty_sha256, "candidate.sha256"),
            ("candidate-empty-content-hash", empty_content_hash, "candidate.content_hash"),
            ("candidate-all-empty", all_empty, "candidate.version"),
        ]

    def _assert_malformed_report_case(
        self,
        *,
        corpus,
        golden: Path,
        baseline: Path,
        candidate: Path,
        mutation,
        report: dict,
        fragment: str,
        quiet: bool,
        label: str,
    ) -> None:
        mutated = json.loads(json.dumps(report))
        mutation(mutated)
        mode = "quiet" if quiet else "normal"
        out_path = self.root / f"mutated-{mode}-{label}-out.json"
        out_path.write_text('{"ok": true}\n', encoding="utf-8")
        archive = self.root / f"mutated-{mode}-{label}-archive"
        code, err = self._run_gate_with_report_bytes(
            corpus=corpus,
            golden=golden,
            baseline=baseline,
            candidate=candidate,
            report_bytes=json.dumps(mutated).encode("utf-8"),
            quiet=quiet,
            out=out_path,
            archive=archive,
        )
        self.assertEqual(code, 2, err)
        self.assertNotIn("Traceback", err)
        self.assertIn(fragment, err)
        out_report = json.loads(out_path.read_text(encoding="utf-8"))
        self.assertFalse(out_report["ok"])
        self.assertTrue(out_report.get("blocked"))
        self.assertIn(fragment, out_report["blocked_reason"])
        archived_report = json.loads(
            (archive / "release-diff.json").read_text(encoding="utf-8")
        )
        self.assertEqual(archived_report, out_report)
        hashes = json.loads((archive / "bundle-hashes.json").read_text(encoding="utf-8"))
        self.assertEqual(hashes["candidate"]["version"], report["candidate"]["version"])
        self.assertEqual(hashes["candidate"]["sha256"], report["candidate"]["sha256"])
        self.assertEqual(
            hashes["candidate"]["content_hash"], report["candidate"]["content_hash"]
        )

    def test_corpus_mutated_report_fields_block_in_normal_and_quiet_modes(self) -> None:
        import release_diff_corpus as corpus

        golden, baseline, candidate, report = self._genuine_clean_report()
        for quiet in (False, True):
            for label, mutation, fragment in self._field_malformed_report_cases(report):
                with self.subTest(quiet=quiet, mutation=label):
                    self._assert_malformed_report_case(
                        corpus=corpus,
                        golden=golden,
                        baseline=baseline,
                        candidate=candidate,
                        mutation=mutation,
                        report=report,
                        fragment=fragment,
                        quiet=quiet,
                        label=label,
                    )

    def test_corpus_candidate_identity_missing_or_empty_is_malformed(self) -> None:
        import release_diff_corpus as corpus

        golden, baseline, candidate, report = self._genuine_clean_report()
        for quiet in (False, True):
            for label, mutation, fragment in self._candidate_malformed_report_cases(report):
                with self.subTest(quiet=quiet, mutation=label):
                    self._assert_malformed_report_case(
                        corpus=corpus,
                        golden=golden,
                        baseline=baseline,
                        candidate=candidate,
                        mutation=mutation,
                        report=report,
                        fragment=fragment,
                        quiet=quiet,
                        label=label,
                    )

    def test_corpus_mutated_report_archive_failure_returns_3_and_keeps_blocked_out(self) -> None:
        import release_diff_corpus as corpus

        golden, baseline, candidate, report = self._genuine_clean_report()
        cases = self._field_malformed_report_cases(report) + self._candidate_malformed_report_cases(report)
        selected = {
            "summary-empty",
            "skipped-empty-entry",
            "mapped-by-non-string",
            "finding-missing-field",
            "candidate-empty-object",
            "candidate-missing-sha256",
        }
        for quiet in (False, True):
            for label, mutation, fragment in cases:
                if label not in selected:
                    continue
                with self.subTest(quiet=quiet, mutation=label):
                    mutated = json.loads(json.dumps(report))
                    mutation(mutated)
                    mode = "quiet" if quiet else "normal"
                    out_path = self.root / f"archive-failed-{mode}-{label}-out.json"
                    out_path.write_text('{"ok": true}\n', encoding="utf-8")
                    archive = self.root / f"archive-failed-{mode}-{label}-archive"
                    archive.write_text("not a directory\n", encoding="utf-8")
                    code, err = self._run_gate_with_report_bytes(
                        corpus=corpus,
                        golden=golden,
                        baseline=baseline,
                        candidate=candidate,
                        report_bytes=json.dumps(mutated).encode("utf-8"),
                        quiet=quiet,
                        out=out_path,
                        archive=archive,
                    )
                    self.assertEqual(code, 3, err)
                    self.assertNotIn("Traceback", err)
                    self.assertIn("warning", err.lower())
                    self.assertIn("archive", err.lower())
                    out_report = json.loads(out_path.read_text(encoding="utf-8"))
                    self.assertFalse(out_report["ok"])
                    self.assertTrue(out_report.get("blocked"))
                    self.assertIn(fragment, out_report["blocked_reason"])

    def test_corpus_candidate_identity_mismatch_blocks_in_normal_and_quiet_modes(self) -> None:
        import release_diff_corpus as corpus

        golden, baseline, candidate, report = self._genuine_clean_report()
        mutations = [
            (
                "version",
                lambda mutation: mutation["candidate"].__setitem__("version", "9.9.9"),
            ),
            (
                "sha256",
                lambda mutation: mutation["candidate"].__setitem__(
                    "sha256", "sha256:" + "0" * 64
                ),
            ),
            (
                "content_hash",
                lambda mutation: mutation["candidate"].__setitem__(
                    "content_hash", "sha256:" + "1" * 64
                ),
            ),
        ]
        for quiet in (False, True):
            for field, mutate_field in mutations:
                with self.subTest(quiet=quiet, field=field):
                    mutated = json.loads(json.dumps(report))
                    mutate_field(mutated)
                    mode = "quiet" if quiet else "normal"
                    out_path = self.root / f"identity-mismatch-{mode}-{field}-out.json"
                    out_path.write_text('{"ok": true}\n', encoding="utf-8")
                    archive = self.root / f"identity-mismatch-{mode}-{field}-archive"
                    code, err = self._run_gate_with_report_bytes(
                        corpus=corpus,
                        golden=golden,
                        baseline=baseline,
                        candidate=candidate,
                        report_bytes=json.dumps(mutated).encode("utf-8"),
                        quiet=quiet,
                        out=out_path,
                        archive=archive,
                    )
                    self.assertEqual(code, 1, err)
                    self.assertNotIn("Traceback", err)
                    out_report = json.loads(out_path.read_text(encoding="utf-8"))
                    self.assertFalse(out_report["ok"])
                    self.assertTrue(
                        any(
                            "candidate identity mismatch" in problem
                            and field in problem
                            for problem in out_report.get("problems", [])
                        ),
                        out_report,
                    )
                    archived_report = json.loads(
                        (archive / "release-diff.json").read_text(encoding="utf-8")
                    )
                    self.assertEqual(archived_report, out_report)
                    self.assertTrue((archive / "bundle-hashes.json").is_file())

    def test_corpus_same_version_candidate_with_different_content_matches_identity(self) -> None:
        import release_diff_corpus as corpus

        golden = self._clean_golden()
        response = {"clean": self._clean_response()}
        import adjudicator

        baseline = self.make_release("v1.7.1", response)
        candidate = self.make_release(
            "v1.7.1-alt",
            response,
            version="1.7.1",
            extra_files={"variant.txt": b"same version, different content\n"},
        )
        attested_hash, _manifest = adjudicator.compute_content_hash(candidate)
        self.assertNotEqual(baseline.read_bytes(), candidate.read_bytes())
        self.assertEqual(
            corpus.main(
                [
                    "--baseline", str(baseline),
                    "--update-expected",
                    "--golden-root", str(golden),
                    "--quiet",
                ]
            ),
            0,
        )
        actual = release_diff.bundle_from_path(candidate)
        self.assertEqual(actual.version, "1.7.1")
        self.assertEqual(actual.content_hash, attested_hash)
        for quiet in (False, True):
            with self.subTest(quiet=quiet):
                mode = "quiet" if quiet else "normal"
                out_path = self.root / f"same-version-{mode}-out.json"
                archive = self.root / f"same-version-{mode}-archive"
                self.assertEqual(
                    corpus.main(
                        [
                            "--baseline", str(baseline),
                            "--candidate", str(candidate),
                            "--golden-root", str(golden),
                            "--out", str(out_path),
                            "--archive", str(archive),
                        ]
                        + (["--quiet"] if quiet else [])
                    ),
                    0,
                )
                report = json.loads(out_path.read_text(encoding="utf-8"))
                self.assertTrue(report["ok"])
                self.assertEqual(report["baseline"]["version"], "1.7.1")
                self.assertEqual(report["candidate"]["version"], "1.7.1")
                self.assertNotEqual(report["baseline"]["sha256"], report["candidate"]["sha256"])
                self.assertEqual(report["candidate"]["sha256"], actual.sha256)
                self.assertEqual(report["candidate"]["content_hash"], attested_hash)
                hashes = json.loads(
                    (archive / "bundle-hashes.json").read_text(encoding="utf-8")
                )
                self.assertEqual(hashes["candidate"]["sha256"], actual.sha256)
                self.assertEqual(hashes["candidate"]["content_hash"], attested_hash)
                self.assertEqual(
                    json.loads(
                        (archive / "release-diff.json").read_text(encoding="utf-8")
                    ),
                    report,
                )
        # A report that drops the attested content hash must still block.
        good_path = self.root / "same-version-genuine-report.json"
        self.assertEqual(
            corpus.main(
                [
                    "--baseline", str(baseline),
                    "--candidate", str(candidate),
                    "--golden-root", str(golden),
                    "--out", str(good_path),
                    "--quiet",
                ]
            ),
            0,
        )
        genuine = json.loads(good_path.read_text(encoding="utf-8"))
        mutated = json.loads(json.dumps(genuine))
        mutated["candidate"]["content_hash"] = None
        for quiet in (False, True):
            with self.subTest(quiet=quiet, dropped_content_hash=True):
                mode = "quiet" if quiet else "normal"
                out_path = self.root / f"same-version-mismatch-{mode}-out.json"
                out_path.write_text('{"ok": true}\n', encoding="utf-8")
                code, err = self._run_gate_with_report_bytes(
                    corpus=corpus,
                    golden=golden,
                    baseline=baseline,
                    candidate=candidate,
                    report_bytes=json.dumps(mutated).encode("utf-8"),
                    quiet=quiet,
                    out=out_path,
                    archive=self.root / f"same-version-mismatch-{mode}-archive",
                )
                self.assertEqual(code, 1, err)
                report = json.loads(out_path.read_text(encoding="utf-8"))
                self.assertFalse(report["ok"])
                self.assertTrue(
                    any(
                        "candidate identity mismatch" in problem
                        and "content_hash" in problem
                        for problem in report.get("problems", [])
                    )
                )

    def _copy_genuine_release(self, label: str, mutate=None) -> Path:
        source = ROOT / "releases" / "v1.7.1"
        destination = self.root / label
        destination.mkdir(parents=True, exist_ok=True)
        bundle = destination / "ligature.pyz"
        sidecar = destination / "PROVENANCE.json"
        shutil.copy2(source / "ligature.pyz", bundle)
        shutil.copy2(source / "PROVENANCE.json", sidecar)
        if mutate is not None:
            mutate(bundle, sidecar)
        return bundle

    def _rewrite_attestation(self, bundle: Path, mutate) -> None:
        temporary = bundle.with_suffix(".pyz.tmp")
        with zipfile.ZipFile(bundle) as source_zip, zipfile.ZipFile(
            temporary, "w", compression=zipfile.ZIP_DEFLATED
        ) as target_zip:
            for info in source_zip.infolist():
                data = source_zip.read(info.filename)
                if info.filename == "ligature_data/BUILD_ATTESTATION.json":
                    attestation = json.loads(data.decode("utf-8"))
                    mutate(attestation)
                    data = (json.dumps(attestation, indent=2, sort_keys=True) + "\n").encode(
                        "utf-8"
                    )
                target_zip.writestr(info.filename, data)
        temporary.replace(bundle)

    def _replace_attestation_bytes(self, bundle: Path, data: bytes) -> None:
        temporary = bundle.with_suffix(".pyz.tmp")
        with zipfile.ZipFile(bundle) as source_zip, zipfile.ZipFile(
            temporary, "w", compression=zipfile.ZIP_DEFLATED
        ) as target_zip:
            for info in source_zip.infolist():
                member = source_zip.read(info.filename)
                if info.filename == "ligature_data/BUILD_ATTESTATION.json":
                    member = data
                target_zip.writestr(info.filename, member)
        temporary.replace(bundle)

    def test_bundle_from_path_rejects_unreadable_provenance(self) -> None:
        malformed = [
            ("invalid-utf8", b"\xff", "UTF-8"),
            ("big-int", b'{"product_version": ' + b"9" * 5000 + b"}\n", "JSON"),
            ("invalid-json", b"{not valid json", "JSON"),
            ("non-object", b"[]", "JSON object"),
        ]
        for label, payload, fragment in malformed:
            with self.subTest(case=label):
                bundle = self._copy_genuine_release(
                    f"bundle-from-path-{label}",
                    lambda _bundle, sidecar, _payload=payload: sidecar.write_bytes(_payload),
                )
                with self.assertRaises(release_diff.ReleaseDiffError) as raised:
                    release_diff.bundle_from_path(bundle)
                self.assertIn("PROVENANCE.json", str(raised.exception))
                self.assertIn(fragment, str(raised.exception))

    def test_malformed_provenance_blocks_with_archive_and_replaces_stale_out(self) -> None:
        import release_diff_corpus as corpus

        golden, baseline, candidate, _report = self._genuine_clean_report()
        malformed = [
            ("invalid-utf8", b"\xff", "UTF-8"),
            ("big-int", b'{"product_version": ' + b"9" * 5000 + b"}\n", "JSON"),
            ("invalid-json", b"{not valid json", "JSON"),
        ]
        for quiet in (False, True):
            mode = "quiet" if quiet else "normal"
            for label, payload, fragment in malformed:
                with self.subTest(quiet=quiet, case=label):
                    mutated_candidate = self._copy_genuine_release(
                        f"malformed-provenance-{mode}-{label}",
                        lambda _bundle, sidecar, _payload=payload: sidecar.write_bytes(_payload),
                    )
                    out_path = self.root / f"malformed-provenance-{mode}-{label}-out.json"
                    out_path.write_text('{"ok": true}\n', encoding="utf-8")
                    archive = self.root / f"malformed-provenance-{mode}-{label}-archive"
                    err = io.StringIO()
                    with redirect_stderr(err):
                        code = corpus.main(
                            [
                                "--baseline", str(baseline),
                                "--candidate", str(mutated_candidate),
                                "--golden-root", str(golden),
                                "--out", str(out_path),
                                "--archive", str(archive),
                            ]
                            + (["--quiet"] if quiet else [])
                        )
                    self.assertEqual(code, 2, err.getvalue())
                    self.assertNotIn("Traceback", err.getvalue())
                    self.assertIn("PROVENANCE.json", err.getvalue())
                    self.assertIn(fragment, err.getvalue())
                    out_report = json.loads(out_path.read_text(encoding="utf-8"))
                    self.assertFalse(out_report["ok"])
                    self.assertTrue(out_report.get("blocked"))
                    self.assertIn("PROVENANCE.json", out_report["blocked_reason"])
                    self.assertIn(fragment, out_report["blocked_reason"])
                    archived_report = json.loads(
                        (archive / "release-diff.json").read_text(encoding="utf-8")
                    )
                    self.assertEqual(archived_report, out_report)
                    hashes = json.loads(
                        (archive / "bundle-hashes.json").read_text(encoding="utf-8")
                    )
                    self.assertIn("baseline", hashes)
                    self.assertIn("candidate", hashes)
                    self.assertIn("corpus", hashes)

            with self.subTest(quiet=quiet, case="baseline-malformed"):
                mutated_baseline = self._copy_genuine_release(
                    f"malformed-provenance-baseline-{mode}",
                    lambda _bundle, sidecar: sidecar.write_bytes(b"\xff"),
                )
                out_path = self.root / f"malformed-provenance-baseline-{mode}-out.json"
                out_path.write_text('{"ok": true}\n', encoding="utf-8")
                archive = self.root / f"malformed-provenance-baseline-{mode}-archive"
                err = io.StringIO()
                with redirect_stderr(err):
                    code = corpus.main(
                        [
                            "--baseline", str(mutated_baseline),
                            "--candidate", str(candidate),
                            "--golden-root", str(golden),
                            "--out", str(out_path),
                            "--archive", str(archive),
                        ]
                        + (["--quiet"] if quiet else [])
                    )
                self.assertEqual(code, 2, err.getvalue())
                self.assertNotIn("Traceback", err.getvalue())
                self.assertIn("PROVENANCE.json", err.getvalue())
                out_report = json.loads(out_path.read_text(encoding="utf-8"))
                self.assertFalse(out_report["ok"])
                self.assertTrue(out_report.get("blocked"))
                self.assertIn("PROVENANCE.json", out_report["blocked_reason"])
                self.assertEqual(
                    json.loads((archive / "release-diff.json").read_text(encoding="utf-8")),
                    out_report,
                )
                self.assertTrue((archive / "bundle-hashes.json").is_file())

    def test_malformed_provenance_archive_failure_and_out_warning(self) -> None:
        import release_diff_corpus as corpus

        golden, baseline, _candidate, _report = self._genuine_clean_report()
        malformed = [
            ("invalid-utf8", b"\xff", "UTF-8"),
            ("big-int", b'{"product_version": ' + b"9" * 5000 + b"}\n", "JSON"),
        ]
        for quiet in (False, True):
            mode = "quiet" if quiet else "normal"
            for label, payload, fragment in malformed:
                with self.subTest(quiet=quiet, case=label, failure="archive"):
                    candidate = self._copy_genuine_release(
                        f"copy-malformed-archive-{mode}-{label}",
                        lambda _bundle, sidecar, _payload=payload: sidecar.write_bytes(_payload),
                    )
                    out_path = self.root / f"malformed-archive-{mode}-{label}-out.json"
                    out_path.write_text('{"ok": true}\n', encoding="utf-8")
                    archive = self.root / f"malformed-archive-{mode}-{label}"
                    archive.write_text("not a directory\n", encoding="utf-8")
                    err = io.StringIO()
                    with redirect_stderr(err):
                        code = corpus.main(
                            [
                                "--baseline", str(baseline),
                                "--candidate", str(candidate),
                                "--golden-root", str(golden),
                                "--out", str(out_path),
                                "--archive", str(archive),
                            ]
                            + (["--quiet"] if quiet else [])
                        )
                    self.assertEqual(code, 3, err.getvalue())
                    self.assertNotIn("Traceback", err.getvalue())
                    self.assertIn("warning", err.getvalue().lower())
                    self.assertIn("archive", err.getvalue().lower())
                    out_report = json.loads(out_path.read_text(encoding="utf-8"))
                    self.assertFalse(out_report["ok"])
                    self.assertTrue(out_report.get("blocked"))
                    self.assertIn(fragment, out_report["blocked_reason"])

                with self.subTest(quiet=quiet, case=label, failure="out"):
                    candidate = self._copy_genuine_release(
                        f"copy-malformed-out-{mode}-{label}",
                        lambda _bundle, sidecar, _payload=payload: sidecar.write_bytes(_payload),
                    )
                    out_path = self.root / f"malformed-out-{mode}-{label}"
                    out_path.mkdir()
                    archive = self.root / f"malformed-out-{mode}-{label}-archive"
                    err = io.StringIO()
                    with redirect_stderr(err):
                        code = corpus.main(
                            [
                                "--baseline", str(baseline),
                                "--candidate", str(candidate),
                                "--golden-root", str(golden),
                                "--out", str(out_path),
                                "--archive", str(archive),
                            ]
                            + (["--quiet"] if quiet else [])
                        )
                    self.assertEqual(code, 2, err.getvalue())
                    self.assertNotIn("Traceback", err.getvalue())
                    self.assertIn("warning", err.getvalue().lower())
                    self.assertIn("report", err.getvalue().lower())
                    archived_report = json.loads(
                        (archive / "release-diff.json").read_text(encoding="utf-8")
                    )
                    self.assertFalse(archived_report["ok"])
                    self.assertTrue(archived_report.get("blocked"))
                    self.assertIn(fragment, archived_report["blocked_reason"])
                    self.assertTrue((archive / "bundle-hashes.json").is_file())

    def test_malformed_embedded_attestation_blocks_without_traceback(self) -> None:
        import release_diff_corpus as corpus

        golden, baseline, _candidate, _report = self._genuine_clean_report()
        malformed = [
            ("invalid-utf8", b"\xff", "UTF-8"),
            ("big-int", b'{"product_version": ' + b"9" * 5000 + b"}\n", "JSON"),
        ]
        for quiet in (False, True):
            mode = "quiet" if quiet else "normal"
            for label, payload, fragment in malformed:
                with self.subTest(quiet=quiet, case=label):
                    candidate = self._copy_genuine_release(
                        f"malformed-attestation-{mode}-{label}",
                        lambda bundle, _sidecar, _payload=payload: self._replace_attestation_bytes(
                            bundle, _payload
                        ),
                    )
                    out_path = self.root / f"malformed-attestation-{mode}-{label}-out.json"
                    out_path.write_text('{"ok": true}\n', encoding="utf-8")
                    archive = self.root / f"malformed-attestation-{mode}-{label}-archive"
                    err = io.StringIO()
                    with redirect_stderr(err):
                        code = corpus.main(
                            [
                                "--baseline", str(baseline),
                                "--candidate", str(candidate),
                                "--golden-root", str(golden),
                                "--out", str(out_path),
                                "--archive", str(archive),
                            ]
                            + (["--quiet"] if quiet else [])
                        )
                    self.assertEqual(code, 1, err.getvalue())
                    self.assertNotIn("Traceback", err.getvalue())
                    out_report = json.loads(out_path.read_text(encoding="utf-8"))
                    self.assertFalse(out_report["ok"])
                    self.assertTrue(
                        any(
                            "candidate identity evidence invalid" in problem
                            and "embedded build attestation" in problem
                            and fragment in problem
                            for problem in out_report.get("problems", [])
                        ),
                        out_report,
                    )
                    archived_report = json.loads(
                        (archive / "release-diff.json").read_text(encoding="utf-8")
                    )
                    self.assertEqual(archived_report, out_report)
                    self.assertTrue((archive / "bundle-hashes.json").is_file())

    def test_genuine_release_copy_passes_and_sidecar_mismatches_block(self) -> None:
        import release_diff_corpus as corpus

        golden, baseline, _candidate, _report = self._genuine_clean_report()
        release_dir = ROOT / "releases" / "v1.7.1"
        genuine_provenance = json.loads(
            (release_dir / "PROVENANCE.json").read_text(encoding="utf-8")
        )

        def change_sidecar(**changes):
            def mutate(bundle, sidecar):
                document = json.loads(sidecar.read_text(encoding="utf-8"))
                document.update(changes)
                sidecar.write_text(json.dumps(document), encoding="utf-8")

            return mutate

        def remove_sidecar(bundle, sidecar):
            sidecar.unlink()

        def missing_content_hash(bundle, sidecar):
            document = json.loads(sidecar.read_text(encoding="utf-8"))
            document.pop("content_hash")
            sidecar.write_text(json.dumps(document), encoding="utf-8")

        def append_byte(bundle, sidecar):
            bundle.write_bytes(bundle.read_bytes() + b"\n")

        def tamper_embedded_version(bundle, sidecar):
            self._rewrite_attestation(
                bundle, lambda attestation: attestation.__setitem__("product_version", "9.9.9")
            )

        def tamper_embedded_content_hash(bundle, sidecar):
            self._rewrite_attestation(
                bundle,
                lambda attestation: attestation.__setitem__(
                    "content_hash", "sha256:" + "a" * 64
                ),
            )

        # A genuine copy with matching evidence passes and is accepted as the
        # same-version, different-content candidate the build now is.
        genuine = self._copy_genuine_release("genuine-release-copy")
        for quiet in (False, True):
            with self.subTest(case="genuine", quiet=quiet):
                out_path = self.root / f"genuine-copy-{'quiet' if quiet else 'normal'}-out.json"
                archive = self.root / f"genuine-copy-{'quiet' if quiet else 'normal'}-archive"
                code = corpus.main(
                    [
                        "--baseline", str(baseline),
                        "--candidate", str(genuine),
                        "--golden-root", str(golden),
                        "--out", str(out_path),
                        "--archive", str(archive),
                    ]
                    + (["--quiet"] if quiet else [])
                )
                self.assertEqual(code, 0)
                report = json.loads(out_path.read_text(encoding="utf-8"))
                self.assertTrue(report["ok"])
                self.assertEqual(
                    report["candidate"]["sha256"],
                    "sha256:" + hashlib.sha256(genuine.read_bytes()).hexdigest(),
                )
                self.assertEqual(
                    report["candidate"]["content_hash"],
                    genuine_provenance["content_hash"],
                )
                self.assertEqual(json.loads((archive / "release-diff.json").read_text()), report)
                self.assertTrue((archive / "bundle-hashes.json").is_file())

        mismatches = [
            (
                "sidecar-version",
                lambda bundle, sidecar: change_sidecar(product_version="9.9.9")(bundle, sidecar),
                "product_version",
            ),
            (
                "sidecar-content-hash",
                lambda bundle, sidecar: change_sidecar(
                    content_hash="sha256:" + "a" * 64
                )(bundle, sidecar),
                "content_hash",
            ),
            (
                "sidecar-version-and-content-hash",
                lambda bundle, sidecar: change_sidecar(
                    product_version="9.9.9",
                    content_hash="sha256:" + "a" * 64,
                )(bundle, sidecar),
                "content_hash",
            ),
            ("sidecar-removed", remove_sidecar, "PROVENANCE.json"),
            (
                "sidecar-artifact-sha",
                lambda bundle, sidecar: change_sidecar(
                    artifact_sha256="sha256:" + "0" * 64
                )(bundle, sidecar),
                "artifact_sha256",
            ),
            ("sidecar-missing-field", missing_content_hash, "content_hash"),
            ("artifact-bytes-appended", append_byte, "artifact_sha256"),
            (
                "embedded-version",
                tamper_embedded_version,
                "product_version",
            ),
            (
                "embedded-content-hash",
                tamper_embedded_content_hash,
                "content_hash",
            ),
        ]
        for label, mutate, fragment in mismatches:
            with self.subTest(case=label):
                candidate = self._copy_genuine_release(f"copy-{label}", mutate)
                out_path = self.root / f"{label}-out.json"
                out_path.write_text('{"ok": true}\n', encoding="utf-8")
                archive = self.root / f"{label}-archive"
                err = io.StringIO()
                with redirect_stderr(err):
                    code = corpus.main(
                        [
                            "--baseline", str(baseline),
                            "--candidate", str(candidate),
                            "--golden-root", str(golden),
                            "--out", str(out_path),
                            "--archive", str(archive),
                            "--quiet",
                        ]
                    )
                self.assertEqual(code, 1, err.getvalue())
                self.assertNotIn("Traceback", err.getvalue())
                report = json.loads(out_path.read_text(encoding="utf-8"))
                self.assertFalse(report["ok"])
                self.assertTrue(
                    any(
                        "candidate identity" in problem and fragment in problem
                        for problem in report.get("problems", [])
                    ),
                    report,
                )
                archived = json.loads(
                    (archive / "release-diff.json").read_text(encoding="utf-8")
                )
                self.assertEqual(archived, report)
                self.assertTrue((archive / "bundle-hashes.json").is_file())

    def test_corpus_observation_mutations_are_rejected_in_both_modes(self) -> None:
        import release_diff_corpus as corpus

        golden, baseline, candidate, report = self._genuine_clean_report()

        def remove_candidate(mutation):
            del mutation["projects"][0]["candidate"]

        def remove_baseline(mutation):
            del mutation["projects"][0]["baseline"]

        def change_candidate_exit(mutation):
            observation = mutation["projects"][0]["candidate"]
            observation["exit_code"] = 1
            observation["reported_exit_code"] = 1

        def change_baseline_exit(mutation):
            observation = mutation["projects"][0]["baseline"]
            observation["exit_code"] = 1
            observation["reported_exit_code"] = 1

        def contradict_candidate_exit(mutation):
            mutation["projects"][0]["candidate"]["reported_exit_code"] = 1

        def contradict_baseline_exit(mutation):
            mutation["projects"][0]["baseline"]["reported_exit_code"] = 1

        def change_candidate_conditions(mutation):
            mutation["projects"][0]["candidate"]["conditions"] = ["blocking_findings"]

        def non_object_candidate(mutation):
            mutation["projects"][0]["candidate"] = []

        def candidate_exit_type(mutation):
            mutation["projects"][0]["candidate"]["exit_code"] = "0"

        def missing_reported_exit(mutation):
            del mutation["projects"][0]["candidate"]["reported_exit_code"]

        def malformed_conditions(mutation):
            mutation["projects"][0]["candidate"]["conditions"] = "clean"

        def malformed_finding(mutation):
            mutation["projects"][0]["candidate"]["findings"] = [{"severity": "high"}]

        mutations = [
            ("candidate-conflict", contradict_candidate_exit, "candidate.reported_exit_code"),
            ("baseline-conflict", contradict_baseline_exit, "baseline.reported_exit_code"),
            ("remove-candidate", remove_candidate, "'projects[0].candidate'"),
            ("remove-baseline", remove_baseline, "'projects[0].baseline'"),
            (
                "change-candidate-exit",
                change_candidate_exit,
                "baseline/candidate observations",
            ),
            (
                "change-baseline-exit",
                change_baseline_exit,
                "baseline/candidate observations",
            ),
            (
                "change-candidate-conditions",
                change_candidate_conditions,
                "baseline/candidate observations",
            ),
            ("non-object-candidate", non_object_candidate, "'projects[0].candidate'"),
            ("candidate-exit-type", candidate_exit_type, "candidate.exit_code"),
            (
                "missing-reported-exit",
                missing_reported_exit,
                "candidate.reported_exit_code",
            ),
            ("malformed-conditions", malformed_conditions, "candidate.conditions"),
            (
                "malformed-finding",
                malformed_finding,
                "candidate.findings[0]",
            ),
        ]
        for quiet in (False, True):
            for label, mutation, fragment in mutations:
                with self.subTest(quiet=quiet, mutation=label):
                    self._assert_malformed_report_case(
                        corpus=corpus,
                        golden=golden,
                        baseline=baseline,
                        candidate=candidate,
                        mutation=mutation,
                        report=report,
                        fragment=fragment,
                        quiet=quiet,
                        label=f"observation-{label}",
                    )

    def test_corpus_contradictory_report_is_rejected_in_both_modes(self) -> None:
        import release_diff_corpus as corpus

        golden, baseline, candidate, report = self._genuine_clean_report()

        def unmapped_difference_but_passing(mutation):
            mutation["projects"][0]["status"] = "unmapped"
            mutation["projects"][0]["differences"] = [
                {"kind": "exit-code", "from": 0, "to": 1, "mapped_by": []}
            ]

        def wrong_summary_counter(mutation):
            mutation["summary"]["unchanged"] = 2

        def wrong_verdict(mutation):
            mutation["ok"] = False

        def wrong_allowlist_count(mutation):
            mutation["unused_allowlist_entries"] = ["ghost"]
            mutation["summary"]["unused_allowlist_entries"] = 1

        contradictions = [
            (
                "unmapped-difference-but-passing",
                unmapped_difference_but_passing,
                "unmapped",
            ),
            ("wrong-summary-counter", wrong_summary_counter, "summary.unchanged"),
            ("wrong-verdict", wrong_verdict, "ok reports"),
            ("wrong-allowlist-count", wrong_allowlist_count, "unused_allowlist_entries"),
        ]
        for quiet in (False, True):
            for label, mutate, fragment in contradictions:
                with self.subTest(quiet=quiet, contradiction=label):
                    mutated = json.loads(json.dumps(report))
                    mutate(mutated)
                    mode = "quiet" if quiet else "normal"
                    out_path = self.root / f"contradiction-{mode}-{label}-out.json"
                    out_path.write_text('{"ok": true}\n', encoding="utf-8")
                    archive = self.root / f"contradiction-{mode}-{label}-archive"
                    code, err = self._run_gate_with_report_bytes(
                        corpus=corpus,
                        golden=golden,
                        baseline=baseline,
                        candidate=candidate,
                        report_bytes=json.dumps(mutated).encode("utf-8"),
                        quiet=quiet,
                        out=out_path,
                        archive=archive,
                    )
                    self.assertEqual(code, 2, err)
                    self.assertNotIn("Traceback", err)
                    self.assertIn(fragment, err)
                    out_report = json.loads(out_path.read_text(encoding="utf-8"))
                    self.assertFalse(out_report["ok"])
                    self.assertTrue(out_report["blocked"])
                    self.assertIn("contradicts", out_report["blocked_reason"])
                    self.assertIn(fragment, out_report["blocked_reason"])
                    archived = json.loads(
                        (archive / "release-diff.json").read_text(encoding="utf-8")
                    )
                    self.assertEqual(archived, out_report)
                    self.assertTrue((archive / "bundle-hashes.json").is_file())

    def test_corpus_contradiction_preserves_archive_exit_3_and_out_warning(self) -> None:
        import release_diff_corpus as corpus

        golden, baseline, candidate, report = self._genuine_clean_report()
        mutated = json.loads(json.dumps(report))
        mutated["projects"][0]["status"] = "unmapped"
        mutated["projects"][0]["differences"] = [
            {"kind": "exit-code", "from": 0, "to": 1, "mapped_by": []}
        ]
        for quiet in (False, True):
            with self.subTest(quiet=quiet, archive_failure=True):
                mode = "quiet" if quiet else "normal"
                out_path = self.root / f"contradiction-archive-fail-{mode}-out.json"
                out_path.write_text('{"ok": true}\n', encoding="utf-8")
                archive = self.root / f"contradiction-archive-fail-{mode}-archive"
                archive.write_text("not a directory\n", encoding="utf-8")
                code, err = self._run_gate_with_report_bytes(
                    corpus=corpus,
                    golden=golden,
                    baseline=baseline,
                    candidate=candidate,
                    report_bytes=json.dumps(mutated).encode("utf-8"),
                    quiet=quiet,
                    out=out_path,
                    archive=archive,
                )
                self.assertEqual(code, 3, err)
                self.assertNotIn("Traceback", err)
                self.assertIn("warning", err.lower())
                self.assertIn("archive", err.lower())
                out_report = json.loads(out_path.read_text(encoding="utf-8"))
                self.assertFalse(out_report["ok"])
                self.assertTrue(out_report["blocked"])
                self.assertIn("contradicts", out_report["blocked_reason"])

            with self.subTest(quiet=quiet, out_failure=True):
                mode = "quiet" if quiet else "normal"
                out_path = self.root / f"contradiction-out-dir-{mode}"
                out_path.mkdir()
                archive = self.root / f"contradiction-out-dir-{mode}-archive"
                code, err = self._run_gate_with_report_bytes(
                    corpus=corpus,
                    golden=golden,
                    baseline=baseline,
                    candidate=candidate,
                    report_bytes=json.dumps(mutated).encode("utf-8"),
                    quiet=quiet,
                    out=out_path,
                    archive=archive,
                )
                self.assertEqual(code, 2, err)
                self.assertNotIn("Traceback", err)
                self.assertIn("warning", err.lower())
                self.assertIn("report", err.lower())
                archived = json.loads(
                    (archive / "release-diff.json").read_text(encoding="utf-8")
                )
                self.assertFalse(archived["ok"])
                self.assertTrue(archived["blocked"])
                self.assertIn("contradicts", archived["blocked_reason"])
                self.assertTrue((archive / "bundle-hashes.json").is_file())

    def test_corpus_accepts_genuine_mapped_blocked_error_and_unchanged_reports(self) -> None:
        import release_diff_corpus as corpus

        golden = self._clean_golden()
        clean = self._clean_response()
        changed = json.loads(json.dumps(clean))
        changed["result"]["exit_code"] = 1
        responses = {"clean": clean}
        baseline = self.make_release("v1.5.2", responses)
        candidate_unchanged = self.make_release("v1.6.0", responses)
        candidate_mapped = self.make_release("v1.6.1", {"clean": changed})
        candidate_error = self.make_release("v1.6.2", {})
        self.assertEqual(
            corpus.main(
                [
                    "--baseline", str(baseline),
                    "--update-expected",
                    "--golden-root", str(golden),
                    "--quiet",
                ]
            ),
            0,
        )
        allowlist = self.root / "reviewed-exit.json"
        allowlist.write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "scope": "repo-corpus",
                    "entries": [
                        {
                            "id": "reviewed-exit",
                            "project": "clean",
                            "kind": "exit-code",
                            "exit_code_from": 0,
                            "exit_code_to": 1,
                            "changelog": "1.6.0",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        stale_allowlist = self.root / "stale-error-allowlist.json"
        stale_allowlist.write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "scope": "repo-corpus",
                    "entries": [
                        {
                            "id": "stale-error-entry",
                            "project": "clean",
                            "kind": "exit-code",
                            "exit_code_from": 7,
                            "exit_code_to": 8,
                            "changelog": "1.6.0",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        cases = [
            ("unchanged", candidate_unchanged, None, 0, "unchanged"),
            ("mapped", candidate_mapped, allowlist, 0, "mapped"),
            ("blocked", candidate_mapped, None, 1, "unmapped"),
            ("error", candidate_error, stale_allowlist, 1, "error"),
        ]
        for label, candidate, allowlist_path, expected_code, expected_status in cases:
            with self.subTest(case=label):
                out_path = self.root / f"genuine-{label}-out.json"
                archive = self.root / f"genuine-{label}-archive"
                argv = [
                    "--baseline", str(baseline),
                    "--candidate", str(candidate),
                    "--golden-root", str(golden),
                    "--out", str(out_path),
                    "--archive", str(archive),
                    "--quiet",
                ]
                if allowlist_path is not None:
                    argv.extend(["--allowlist", str(allowlist_path)])
                code = corpus.main(argv)
                self.assertEqual(code, expected_code)
                report = json.loads(out_path.read_text(encoding="utf-8"))
                self.assertFalse(report.get("blocked", False), report)
                self.assertEqual(report["projects"][0]["status"], expected_status)
                if expected_status == "error":
                    self.assertEqual(report["unevaluated_allowlist_entries"], ["stale-error-entry"])
                    self.assertEqual(report["unused_allowlist_entries"], [])
                if expected_status == "mapped":
                    self.assertEqual(report["projects"][0]["differences"][0]["mapped_by"], ["reviewed-exit"])
                    self.assertTrue(report["ok"])
                if expected_status == "unmapped":
                    self.assertFalse(report["ok"])
                self.assertEqual(
                    json.loads((archive / "release-diff.json").read_text(encoding="utf-8")),
                    report,
                )
                self.assertTrue((archive / "bundle-hashes.json").is_file())

    def test_baseline_identity_rollover_fails_before_repin_and_passes_after(self) -> None:
        import release_diff_corpus as corpus

        golden = self._clean_golden()
        response = {"clean": self._clean_response()}
        old_baseline = self.make_release("v1.5.2", response)
        candidate = self.make_release("v1.6.0", response)
        code = corpus.main(
            [
                "--baseline", str(old_baseline),
                "--update-expected",
                "--golden-root", str(golden),
                "--quiet",
            ]
        )
        self.assertEqual(code, 0)
        expected_path = golden / "expected.json"
        pinned = json.loads(expected_path.read_text(encoding="utf-8"))
        self.assertEqual(pinned["baseline"]["version"], "1.5.2")
        self.assertEqual(
            pinned["baseline"]["sha256"],
            "sha256:" + hashlib.sha256(Path(old_baseline).read_bytes()).hexdigest(),
        )
        self.assertEqual(
            pinned["baseline"]["content_hash"],
            release_diff.bundle_from_path(old_baseline).content_hash,
        )
        self.assertIsNotNone(pinned["baseline"]["content_hash"])

        # The unpinned corpus allowlist default is empty and this unchanged
        # synthetic corpus passes with the pinned baseline.
        code = corpus.main(
            [
                "--baseline", str(old_baseline),
                "--candidate", str(candidate),
                "--golden-root", str(golden),
                "--quiet",
            ]
        )
        self.assertEqual(code, 0)

        new_baseline = self.make_release("v1.7.9", response)
        before = expected_path.read_bytes()
        rollover_report = self.root / "rollover-report.json"
        err = io.StringIO()
        with redirect_stderr(err):
            code = corpus.main(
                [
                    "--baseline", str(new_baseline),
                    "--candidate", str(candidate),
                    "--golden-root", str(golden),
                    "--out", str(rollover_report),
                ]
            )
        self.assertEqual(code, 1)
        self.assertIn("pins were made for", err.getvalue())
        self.assertIn("--update-expected", err.getvalue())
        self.assertEqual(expected_path.read_bytes(), before)
        report = json.loads(rollover_report.read_text(encoding="utf-8"))
        self.assertFalse(report["ok"])
        self.assertTrue(
            any("pins were made for" in problem for problem in report["problems"])
        )

        code = corpus.main(
            [
                "--baseline", str(new_baseline),
                "--update-expected",
                "--golden-root", str(golden),
                "--quiet",
            ]
        )
        self.assertEqual(code, 0)
        repinned = json.loads(expected_path.read_text(encoding="utf-8"))
        self.assertEqual(repinned["baseline"]["version"], "1.7.9")
        code = corpus.main(
            [
                "--baseline", str(new_baseline),
                "--candidate", str(candidate),
                "--golden-root", str(golden),
                "--quiet",
            ]
        )
        self.assertEqual(code, 0)

    def test_failed_regeneration_preserves_existing_pins_and_rejects_mixed_modes(self) -> None:
        import release_diff_corpus as corpus

        golden = self._clean_golden()
        response = {"clean": self._clean_response()}
        baseline = self.make_release("v1.5.2", response)
        code = corpus.main(
            [
                "--baseline", str(baseline),
                "--update-expected",
                "--golden-root", str(golden),
                "--quiet",
            ]
        )
        self.assertEqual(code, 0)
        expected_path = golden / "expected.json"
        before = expected_path.read_bytes()

        failing = self.make_release("v1.8.0", {})
        err = io.StringIO()
        with redirect_stderr(err):
            code = corpus.main(
                [
                    "--baseline", str(failing),
                    "--update-expected",
                    "--golden-root", str(golden),
                    "--quiet",
                ]
            )
        self.assertEqual(code, 1)
        self.assertIn("existing pins were preserved", err.getvalue())
        self.assertEqual(expected_path.read_bytes(), before)

        candidate = self.make_release("v1.6.0", response)
        err = io.StringIO()
        with redirect_stderr(err):
            code = corpus.main(
                [
                    "--baseline", str(baseline),
                    "--candidate", str(candidate),
                    "--update-expected",
                    "--golden-root", str(golden),
                    "--quiet",
                ]
            )
        self.assertEqual(code, 2)
        self.assertIn("--candidate", err.getvalue())
        self.assertEqual(expected_path.read_bytes(), before)

    def _check_real_release_pass_and_archive_hashes(
        self, *, expect_two_bundles: bool
    ) -> None:
        import release_diff_corpus as corpus

        self.assertIsNotNone(self.BASELINE)
        self.assertIsNotNone(self.CANDIDATE)
        if expect_two_bundles:
            self.assertNotEqual(self.BASELINE, self.CANDIDATE)
        else:
            self.assertEqual(self.CANDIDATE, self.BASELINE)
        golden = self._golden_for_baseline(self.BASELINE)
        archive = self.root / "archive"
        out = self.root / "report.json"
        code = corpus.main(
            [
                "--baseline", str(self.BASELINE),
                "--candidate", str(self.CANDIDATE),
                "--golden-root", str(golden),
                "--allowlist", str(ROOT / "release-diff-corpus-allowlist.json"),
                "--archive", str(archive),
                "--out", str(out),
                "--quiet",
            ]
        )
        self.assertEqual(code, 0)
        report = json.loads((archive / "release-diff.json").read_text(encoding="utf-8"))
        self.assertEqual(report, json.loads(out.read_text(encoding="utf-8")))
        self.assertTrue(report["ok"])
        self.assertFalse(report["revalidation"])
        self.assertEqual(report["summary"]["projects"], 5)
        self.assertEqual(report["summary"]["unchanged"], 5)
        self.assertEqual(report["summary"]["unmapped"], 0)
        self.assertEqual(report["summary"]["errors"], 0)
        self.assertEqual(report["unused_allowlist_entries"], [])
        self.assertTrue(report["baseline"]["no_revalidate_supported"])
        self.assertEqual(
            report["baseline"]["sha256"],
            "sha256:" + hashlib.sha256(self.BASELINE.read_bytes()).hexdigest(),
        )
        hashes = json.loads((archive / "bundle-hashes.json").read_text(encoding="utf-8"))
        self.assertEqual(hashes["baseline"]["sha256"], report["baseline"]["sha256"])
        self.assertEqual(hashes["baseline"]["content_hash"], report["baseline"]["content_hash"])
        if expect_two_bundles:
            self.assertTrue(report["candidate"]["no_revalidate_supported"])
            self.assertEqual(
                report["candidate"]["sha256"],
                "sha256:" + hashlib.sha256(self.CANDIDATE.read_bytes()).hexdigest(),
            )
            self.assertNotEqual(report["baseline"]["sha256"], report["candidate"]["sha256"])
            self.assertEqual(hashes["candidate"]["sha256"], report["candidate"]["sha256"])
        self.assertEqual(
            len(hashes["corpus"]["cases"]),
            5,
        )

    def _check_real_corpus_gate_blocks_unused_allowlist_entry(self) -> None:
        import release_diff_corpus as corpus

        self.assertIsNotNone(self.BASELINE)
        self.assertIsNotNone(self.CANDIDATE)
        golden = self._golden_for_baseline(self.BASELINE)
        allowlist = self.root / "stale-allowlist.json"
        allowlist.write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "scope": "repo-corpus",
                    "entries": [
                        {
                            "id": "stale-corpus-entry",
                            "project": "clean",
                            "kind": "exit-code",
                            "exit_code_from": 0,
                            "exit_code_to": 1,
                            "changelog": "1.6.0",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        archive = self.root / "blocked-archive"
        code = corpus.main(
            [
                "--baseline", str(self.BASELINE),
                "--candidate", str(self.CANDIDATE),
                "--golden-root", str(golden),
                "--allowlist", str(allowlist),
                "--archive", str(archive),
                "--quiet",
            ]
        )
        self.assertEqual(code, 1)
        report = json.loads((archive / "release-diff.json").read_text(encoding="utf-8"))
        self.assertFalse(report["ok"])
        self.assertEqual(report["unused_allowlist_entries"], ["stale-corpus-entry"])
        self.assertTrue((archive / "bundle-hashes.json").is_file())

    def _check_real_initialized_port_workspace_is_repinned(
        self, *, expect_two_bundles: bool
    ) -> None:
        self.assertIsNotNone(self.BASELINE)
        self.assertIsNotNone(self.CANDIDATE)
        if expect_two_bundles:
            self.assertNotEqual(self.BASELINE, self.CANDIDATE)
        else:
            self.assertEqual(self.CANDIDATE, self.BASELINE)
        workspace = self.root / "port-workspace"
        workspace.mkdir()
        init = subprocess.run(
            [
                sys.executable, "-I", str(self.BASELINE),
                "--workspace", str(workspace),
                "init", "--mode", "port", "--name", "alpha",
            ],
            cwd=str(self.root),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(init.returncode, 0, init.stdout + init.stderr)
        env = dict(os.environ)
        env.update(
            {
                "GIT_AUTHOR_NAME": "Release Diff Test",
                "GIT_AUTHOR_EMAIL": "release-diff@example.invalid",
                "GIT_COMMITTER_NAME": "Release Diff Test",
                "GIT_COMMITTER_EMAIL": "release-diff@example.invalid",
            }
        )
        subprocess.run(["git", "init", "-q", str(workspace)], check=True)
        subprocess.run(["git", "-C", str(workspace), "add", "-A"], check=True)
        subprocess.run(
            ["git", "-C", str(workspace), "commit", "-q", "-m", "initialized port"], check=True, env=env
        )
        commit = subprocess.check_output(
            ["git", "-C", str(workspace), "rev-parse", "HEAD"], text=True
        ).strip()
        corpus_path = self.root / "installed-corpus.json"
        corpus_path.write_text(
            json.dumps(
                [
                    {
                        "name": "alpha",
                        "root": str(workspace),
                        "commit": commit,
                        "descriptor": "project-descriptor.json",
                    }
                ]
            ),
            encoding="utf-8",
        )
        out = self.root / "installed-report.json"
        code = release_diff.main(
            [
                "--baseline", str(self.BASELINE),
                "--candidate", str(self.CANDIDATE),
                "--corpus", str(corpus_path),
                "--out", str(out),
                "--quiet",
            ]
        )
        report = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(code, 0, report)
        self.assertTrue(report["ok"])
        self.assertEqual(
            report["baseline"]["version"], self.BASELINE.parent.name.removeprefix("v")
        )
        if expect_two_bundles:
            self.assertEqual(
                report["candidate"]["version"], self.CANDIDATE.parent.name.removeprefix("v")
            )
            self.assertNotEqual(report["baseline"]["sha256"], report["candidate"]["sha256"])
        project = report["projects"][0]
        self.assertEqual(project["status"], "unchanged")
        self.assertEqual(project["differences"], [])
        self.assertNotIn("gate_integrity_failed", project["baseline"]["conditions"])
        self.assertNotIn("gate_integrity_failed", project["candidate"]["conditions"])

    if _HAS_RELEASE_PAIR:

        def test_real_previous_and_candidate_bundles_pass_and_archive_hashes(self) -> None:
            self._check_real_release_pass_and_archive_hashes(expect_two_bundles=True)

        def test_real_corpus_gate_blocks_unused_allowlist_entry(self) -> None:
            self._check_real_corpus_gate_blocks_unused_allowlist_entry()

        def test_real_initialized_port_workspace_is_repinned_per_bundle(self) -> None:
            self._check_real_initialized_port_workspace_is_repinned(expect_two_bundles=True)

    elif _RELEASE_BUNDLES:

        def test_real_single_release_bundle_passes_and_archive_hashes(self) -> None:
            self._check_real_release_pass_and_archive_hashes(expect_two_bundles=False)

        def test_real_single_release_corpus_gate_blocks_unused_allowlist_entry(self) -> None:
            self._check_real_corpus_gate_blocks_unused_allowlist_entry()

        def test_real_initialized_port_workspace_is_repinned(self) -> None:
            self._check_real_initialized_port_workspace_is_repinned(expect_two_bundles=False)


if __name__ == "__main__":
    unittest.main()
