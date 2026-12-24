from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import io
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))

import gate_g14
import generate_work_package
import input_domain_spec
import pipeline
import project_state
import scope_reduction
import write_authorization
import write_set
from schema_utils import make_validator
from test_work_package_manifest import make_request, make_state

AUDIT_SCHEMA = json.loads(
    (ROOT / "docs/work-package-generation-audit-schema.json").read_text()
)
LEDGER_REL = "ci/results/protected-writes.jsonl"
MANIFEST_REL = "ci/manifest/WP-SCHED-001.json"


class Workspace:
    def __init__(self, path: Path, monkeypatch):
        self.root = path
        fixture = ROOT / "tests/fixtures/work_packages/valid"
        shutil.copytree(fixture, path, dirs_exist_ok=True)
        self.descriptor_path = path / "project-descriptor.json"
        self.descriptor = json.loads(self.descriptor_path.read_text())
        self.descriptor["write_set"]["protected_roots"].append("ci/manifest/**")
        self.descriptor_path.write_text(json.dumps(self.descriptor, indent=2) + "\n")
        request = make_request(issue="chainlink:122")
        self.plan_path = path / "wp-plan.json"
        self.plan_path.write_text(
            json.dumps(dataclasses.asdict(request), indent=2) + "\n"
        )
        if (path / MANIFEST_REL).exists():
            (path / MANIFEST_REL).unlink()
        fixture_state = make_state(path, descriptor=self.descriptor)
        self.state = generate_work_package.work_package_manifest.AuthoritativeState(
            **fixture_state.__dict__
        )
        monkeypatch.setattr(
            generate_work_package,
            "_load_authoritative_state",
            lambda _workspace, _descriptor, **_kwargs: self.state,
        )

    @property
    def ledger(self) -> Path:
        return self.root / LEDGER_REL

    @property
    def manifest(self) -> Path:
        return self.root / MANIFEST_REL

    def run(self, *args: str) -> tuple[int, str, str]:
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = pipeline.main(
                [
                    "--workspace",
                    str(self.root),
                    "--descriptor",
                    str(self.descriptor_path),
                    *args,
                ]
            )
        return code, stdout.getvalue(), stderr.getvalue()

    def authorize(
        self,
        *,
        issue: int = 122,
        path: str = MANIFEST_REL,
        op: str = "write",
        extra: tuple[str, ...] = (),
    ) -> str:
        code, output, error = self.run(
            "authorize-write",
            "--issue",
            str(issue),
            "--path",
            path,
            "--op",
            op,
            "--issuer",
            "operator",
            "--one-shot",
            *extra,
        )
        assert code == 0, error
        return next(
            line.split(": ", 1)[1]
            for line in output.splitlines()
            if line.startswith("grant: ")
        )

    def generate(self, *extra: str) -> tuple[int, dict, str]:
        code, output, error = self.run(
            "generate-work-package",
            "--plan",
            str(self.plan_path),
            "--issue",
            "122",
            "--toolchain",
            "nightly-2026-05-01",
            "--target",
            "x86_64-unknown-linux-gnu",
            "--feature",
            "default",
            "--json",
            *extra,
        )
        return code, json.loads(output) if output.strip() else {}, error


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    return Workspace(tmp_path / "project", monkeypatch)


class IntegratedWorkspace:
    """Small real project assembled from the repository's validated fixtures.

    Unlike Workspace above, this deliberately leaves the generator's
    authoritative loader in place, so a successful manifest has crossed
    the real source validators before the downstream gates see it.
    """

    def __init__(self, root: Path):
        self.root = root
        fixture = ROOT / "tests/fixtures/work_packages/valid"
        shutil.copytree(
            fixture,
            root,
            dirs_exist_ok=True,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        self.descriptor_path = root / "project-descriptor.json"
        descriptor = json.loads(self.descriptor_path.read_text())
        descriptor["write_set"]["allowed_roots"].append("scripts/**")
        descriptor["write_set"]["protected_roots"].append("ci/manifest/**")
        # chainlink #131: the canonical workspace-level closure artifacts are
        # protected, so the sanctioned draft -> approve route can create the
        # profile this fixture uses.
        descriptor["write_set"]["protected_roots"].append("specs/_closure/**")
        self.descriptor_path.write_text(json.dumps(descriptor, indent=2) + "\n")

        for path in (root / "ci/manifest").glob("WP-SCHED-001.*"):
            path.unlink()

        crate_specs = root / "crates/scheduler/specs"
        # Supply the evidence the reviewed interaction fixture references
        # (`I-SCHED-TQ-001.json` links `E-0143`). chainlink #162 makes an
        # approved interaction's reviewed `reliances[]` the authoritative
        # assurance source, so without the evidence the interaction fails its
        # own G4 check and is dropped -- leaving `TaskQueue.C003` (a provided
        # obligation *and* the bridge's own callee requirement) with no source.
        # Copying the referenced evidence is the legitimate reviewed-reliance
        # route; production source validation is untouched.
        evidence_dir = root / "evidence"
        evidence_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(
            ROOT / "tests/fixtures/evidence/valid/evidence/E-0143.json",
            evidence_dir / "E-0143.json",
        )
        (crate_specs / "_interactions").mkdir(parents=True, exist_ok=True)
        (crate_specs / "_bridges").mkdir(parents=True, exist_ok=True)
        shutil.copy2(
            ROOT / "tests/fixtures/promotions/valid/crates/scheduler/specs/_boundaries/scheduler_dispatch__to__task_queue_pop_ready.json",
            crate_specs / "_boundaries/scheduler_dispatch__to__task_queue_pop_ready.json",
        )
        shutil.copy2(
            ROOT / "tests/fixtures/interactions/valid/specs/_interactions/I-SCHED-TQ-001.json",
            crate_specs / "_interactions/I-SCHED-TQ-001.json",
        )
        shutil.copy2(
            ROOT / "tests/fixtures/bridges/valid/specs/_bridges/BR-SCHED-TQ-001.json",
            crate_specs / "_bridges/BR-SCHED-TQ-001.json",
        )

        closure_dir = root / "specs/_closure"
        closure_dir.mkdir(parents=True, exist_ok=True)
        profile = json.loads(
            (ROOT / "tests/fixtures/closure/stale/specs/_closure/scheduler-core.json").read_text()
        )
        profile["cluster"] = "scheduling"
        profile["work_packages"] = ["WP-SCHED-001"]
        (closure_dir / "scheduling.json").write_text(
            json.dumps(profile, indent=2) + "\n"
        )

        promotion_source = ROOT / "tests/fixtures/promotions/valid"
        (root / "specs/_promotions").mkdir(parents=True, exist_ok=True)
        shutil.copy2(
            promotion_source / "specs/_promotions/scheduling.json",
            root / "specs/_promotions/scheduling.json",
        )
        (root / "docs").mkdir(parents=True, exist_ok=True)
        shutil.copy2(
            promotion_source / "docs/reliance-policy.md",
            root / "docs/reliance-policy.md",
        )
        self.plan_path = root.parent / "wp-plan.json"
        # A real plan preserves every protected root its descriptor
        # declares, plus the gate-adjacent renderer paths G13 pins; the
        # fixture adds ci/manifest and the closure directory on top of the
        # shipped example.
        plan_protected = tuple(
            dict.fromkeys(
                (
                    *make_request().protected_write_set,
                    *descriptor["write_set"]["protected_roots"],
                )
            )
        )
        request = make_request(
            issue="chainlink:123",
            depends_on=(),
            protected_write_set=plan_protected,
        )
        self.plan_path.write_text(json.dumps(dataclasses.asdict(request), indent=2) + "\n")

        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        subprocess.run(["git", "config", "user.email", "ligature-tests@example.invalid"], cwd=root, check=True)
        subprocess.run(["git", "config", "user.name", "Ligature integration test"], cwd=root, check=True)
        subprocess.run(["git", "add", "-A"], cwd=root, check=True)
        subprocess.run(["git", "commit", "-qm", "fixture baseline"], cwd=root, check=True)

    @property
    def manifest(self) -> Path:
        return self.root / MANIFEST_REL

    def run(self, *args: str) -> tuple[int, str, str]:
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = pipeline.main(
                [
                    "--workspace",
                    str(self.root),
                    "--descriptor",
                    str(self.descriptor_path),
                    *args,
                ]
            )
        return code, stdout.getvalue(), stderr.getvalue()

    def authorize(self, path: str) -> None:
        code, _output, error = self.run(
            "authorize-write",
            "--issue",
            "123",
            "--path",
            path,
            "--op",
            "write",
            "--issuer",
            "integration-test",
            "--one-shot",
        )
        assert code == 0, error

    def generate(self) -> tuple[int, str, str]:
        return self.run(
            "generate-work-package",
            "--plan",
            str(self.plan_path),
            "--issue",
            "123",
            "--toolchain",
            "nightly-2026-05-01",
            "--target",
            "x86_64-unknown-linux-gnu",
            "--feature",
            "default",
            "--json",
        )

    def authorize_existing_protected_artifacts(self) -> None:
        for path in sorted(
            file.relative_to(self.root).as_posix()
            for file in (self.root / "crates/scheduler/specs").rglob("*.json")
        ):
            self.authorize(path)


@pytest.fixture
def integrated_workspace(tmp_path):
    project = IntegratedWorkspace(tmp_path / "project")
    project.authorize_existing_protected_artifacts()
    project.authorize(MANIFEST_REL)
    return project


@pytest.fixture(scope="module")
def packaged_cli(tmp_path_factory):
    output = tmp_path_factory.mktemp("ligature-zipapp")
    subprocess.run(
        [sys.executable, str(ROOT / "scripts/build_zipapp.py"), "--out", str(output)],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    executable = output / "ligature.pyz"
    assert executable.is_file()
    return executable


class PackagedWorkspace:
    """Clean target initialized and exercised only through ligature.pyz."""

    def __init__(self, root: Path, executable: Path):
        self.root = root
        self.executable = executable
        self.root.mkdir(parents=True)
        self.descriptor_path = root / "project-descriptor.json"
        self.plan_path = root.parent / "work-package-plan.json"
        initialized = subprocess.run(
            [
                sys.executable,
                str(executable),
                "--workspace",
                str(root),
                "init",
                "--mode",
                "greenfield",
                "--name",
                "black-box-fixture",
            ],
            cwd=ROOT,
            check=False,
            capture_output=True,
            text=True,
        )
        assert initialized.returncode == 0, initialized.stderr + initialized.stdout

        descriptor = json.loads(self.descriptor_path.read_text())
        crate_dir = "crates/black-box-fixture-core"
        descriptor["crates"] = [
            {
                "crate_dir": crate_dir,
                "contracts_crate": "contracts",
                "specs_search_root": f"{crate_dir}/specs",
            }
        ]
        descriptor["verifier_policy"]["clusters"]["scheduling"] = "creusot"
        descriptor["compatibility_policy"] = {
            "reliance_policy_path": "docs/reliance-policy.md"
        }
        descriptor["review"] = {
            "reviewer": "black-box-test-reviewer",
            "reviewed_at": "2026-10-06",
        }
        self.descriptor_path.write_text(json.dumps(descriptor, indent=2) + "\n")

        evidence_dir = root / "evidence"
        evidence_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(
            ROOT / "tests/fixtures/evidence/valid/evidence/E-0143.json",
            evidence_dir / "E-0143.json",
        )

        crate_root = root / crate_dir
        crate_specs = crate_root / "specs"
        for directory in (crate_specs / "_boundaries", crate_specs / "_interactions", crate_specs / "_bridges"):
            directory.mkdir(parents=True, exist_ok=True)
        (crate_root / "src").mkdir(parents=True, exist_ok=True)
        (crate_root / "Cargo.toml").write_text(
            "[package]\nname = \"black-box-fixture-core\"\nversion = \"0.1.0\"\nedition = \"2021\"\n"
        )
        (crate_root / "src/lib.rs").write_text("pub fn fixture() {}\n")

        boundary = "scheduler_dispatch__to__task_queue_pop_ready.json"
        shutil.copy2(
            ROOT / f"tests/fixtures/promotions/valid/crates/scheduler/specs/_boundaries/{boundary}",
            crate_specs / "_boundaries" / boundary,
        )
        shutil.copy2(
            ROOT / "tests/fixtures/interactions/valid/specs/_interactions/I-SCHED-TQ-001.json",
            crate_specs / "_interactions/I-SCHED-TQ-001.json",
        )
        shutil.copy2(
            ROOT / "tests/fixtures/bridges/valid/specs/_bridges/BR-SCHED-TQ-001.json",
            crate_specs / "_bridges/BR-SCHED-TQ-001.json",
        )

        closure_dir = root / "specs/_closure"
        closure_dir.mkdir(parents=True, exist_ok=True)
        profile = json.loads(
            (ROOT / "tests/fixtures/closure/stale/specs/_closure/scheduler-core.json").read_text()
        )
        profile["cluster"] = "scheduling"
        profile["work_packages"] = ["WP-BLACK-BOX-001"]
        (closure_dir / "scheduling.json").write_text(json.dumps(profile, indent=2) + "\n")

        accepted = self.run(
            "accept-policy",
            "--reviewer",
            "black-box-test-reviewer",
            "--version",
            "fixture-policy@1.0",
        )
        assert accepted.returncode == 0, accepted.stderr + accepted.stdout

        promotion_dir = root / "specs/_promotions"
        promotion_dir.mkdir(parents=True, exist_ok=True)
        promotion = json.loads(
            (ROOT / "tests/fixtures/promotions/valid/specs/_promotions/scheduling.json").read_text()
        )
        promotion["policy_version"] = "fixture-policy@1.0"
        for entry in promotion["artifact_manifest"]:
            if entry["path"].startswith("crates/scheduler/"):
                entry["path"] = f"{crate_dir}/specs/_boundaries/{boundary}"
            digest = hashlib.sha256((root / entry["path"]).read_bytes()).hexdigest()
            entry["hash"] = f"sha256:{digest}"
        (promotion_dir / "scheduling.json").write_text(json.dumps(promotion, indent=2) + "\n")

        request = make_request(
            work_package="WP-BLACK-BOX-001",
            issue="chainlink:124",
            functions=("black_box_fixture_core::TaskQueue::pop_ready",),
            depends_on=(),
            allowed_write_set=(f"{crate_dir}/src/lib.rs",),
            protected_write_set=(
                *descriptor["write_set"]["protected_roots"],
                ".codex/skills/**",
                ".ligature/schemas/**",
            ),
        )
        self.plan_path.write_text(json.dumps(dataclasses.asdict(request), indent=2) + "\n")

        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        subprocess.run(["git", "config", "user.email", "ligature-tests@example.invalid"], cwd=root, check=True)
        subprocess.run(["git", "config", "user.name", "Ligature packaged test"], cwd=root, check=True)
        subprocess.run(["git", "add", "-A"], cwd=root, check=True)
        subprocess.run(["git", "commit", "-qm", "initialized fixture"], cwd=root, check=True)

    @property
    def manifest(self) -> Path:
        return self.root / "ci/manifest/WP-BLACK-BOX-001.json"

    def run(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                str(self.executable),
                "--workspace",
                str(self.root),
                "--descriptor",
                str(self.descriptor_path),
                *args,
            ],
            cwd=self.root,
            check=False,
            capture_output=True,
            text=True,
        )

    def authorize(self, path: str, *extra: str) -> dict:
        result = self.run(
            "authorize-write",
            "--issue",
            "124",
            "--path",
            path,
            "--op",
            "write",
            "--issuer",
            "black-box-test-reviewer",
            "--one-shot",
            "--json",
            *extra,
        )
        assert result.returncode == 0, result.stderr + result.stdout
        return json.loads(result.stdout)

    def authorize_sources(self) -> None:
        for file in sorted((self.root / "crates/black-box-fixture-core/specs").rglob("*.json")):
            self.authorize(file.relative_to(self.root).as_posix())

    def generate(self, *extra: str) -> subprocess.CompletedProcess[str]:
        return self.run(
            "generate-work-package",
            "--plan",
            str(self.plan_path),
            "--issue",
            "124",
            "--toolchain",
            "nightly-2026-05-01",
            "--target",
            "x86_64-unknown-linux-gnu",
            "--feature",
            "default",
            "--json",
            *extra,
        )


@pytest.fixture
def packaged_workspace(tmp_path, packaged_cli):
    return PackagedWorkspace(tmp_path / "project", packaged_cli)


def test_packaged_clean_init_generation_is_idempotent_and_reaches_all_surfaces(
    packaged_workspace,
):
    project = packaged_workspace
    project.authorize_sources()
    grant = project.authorize("ci/manifest/WP-BLACK-BOX-001.json")

    first = project.generate()
    assert first.returncode == 0, first.stderr + first.stdout
    first_record = json.loads(first.stdout)
    first_bytes = project.manifest.read_bytes()
    manifest = json.loads(first_bytes)
    assert manifest["work_package"] == "WP-BLACK-BOX-001"
    assert manifest["issue"] == "chainlink:124"
    assert first_record["event"] == "work-package-generation"
    assert first_record["result"] == "created"
    assert first_record["grant_id"] == grant["grant_id"]
    assert first_record["path"] == "ci/manifest/WP-BLACK-BOX-001.json"
    assert first_record["before_hash"] is None
    assert first_record["after_hash"] == "sha256:" + hashlib.sha256(first_bytes).hexdigest()
    make_validator(AUDIT_SCHEMA).validate(first_record)
    for entry in manifest["gate_integrity"]:
        assert entry["runner"] != "@adjudicator"
        runner = project.root / entry["runner"]
        assert runner.is_file()
        assert entry["hash"] == "sha256:" + hashlib.sha256(runner.read_bytes()).hexdigest()

    second = project.generate()
    assert second.returncode == 0, second.stderr + second.stdout
    second_record = json.loads(second.stdout)
    assert second_record["result"] == "unchanged"
    assert second_record["before_hash"] == first_record["after_hash"]
    assert second_record["after_hash"] == first_record["after_hash"]
    assert project.manifest.read_bytes() == first_bytes
    generation_rows = [
        json.loads(line)
        for line in (project.root / LEDGER_REL).read_text().splitlines()
        if json.loads(line).get("event") == "work-package-generation"
    ]
    assert [row["result"] for row in generation_rows] == ["created", "unchanged"]

    validated = project.run("validate-work-package", str(project.manifest))
    assert validated.returncode == 0, validated.stderr + validated.stdout
    assert "passes G1a and §10.1" in validated.stdout

    doctor = project.run("doctor")
    assert doctor.returncode == 0, doctor.stderr + doctor.stdout
    assert "installation: current" in doctor.stdout

    checked = project.run("check", "--json", "--issue", "124")
    check = json.loads(checked.stdout)
    assert checked.returncode == check["result"]["exit_code"]
    assert any(run["gate_id"] == "g14" for run in check["gates"])
    assert not any(
        finding["gate_id"] == "g14" and "not schema-valid" in finding["reason"]
        for finding in check["findings"]
    )

    write_set = project.run("write-set-check", "--json", "--issue", "124")
    report = json.loads(write_set.stdout)
    assert write_set.returncode == 0, write_set.stderr + write_set.stdout
    assert report["write_set"]["state"] == "clean"
    assert not report["write_set"]["violations"]


def test_packaged_manifest_first_bootstrap_defers_membership_to_g14(
    packaged_workspace,
):
    project = packaged_workspace
    profile_path = project.root / "specs/_closure/scheduling.json"
    profile_path.unlink()

    project.authorize_sources()
    project.authorize("ci/manifest/WP-BLACK-BOX-001.json")
    generated = project.generate()
    assert generated.returncode == 0, generated.stderr + generated.stdout
    manifest = json.loads(project.manifest.read_text())
    assert manifest["work_package"] == "WP-BLACK-BOX-001"

    profile = json.loads(
        (ROOT / "tests/fixtures/closure/stale/specs/_closure/scheduler-core.json").read_text()
    )
    profile["cluster"] = "scheduling"
    profile["work_packages"] = ["WP-OTHER-001"]
    profile_path.write_text(json.dumps(profile, indent=2) + "\n")

    mismatch = project.run("gate", "g14")
    assert mismatch.returncode != 0
    assert "do not match manifests tied to promotion" in mismatch.stdout
    assert "WP-BLACK-BOX-001" in mismatch.stdout

    profile["work_packages"] = ["WP-BLACK-BOX-001"]
    profile_path.write_text(json.dumps(profile, indent=2) + "\n")
    matched = project.run("gate", "g14")
    assert "do not match manifests tied to promotion" not in matched.stdout


def test_packaged_generation_reports_refusals_without_creating_a_manifest(
    packaged_workspace,
):
    project = packaged_workspace
    project.authorize_sources()

    unauthorized = project.generate()
    refusal = json.loads(unauthorized.stdout)
    assert unauthorized.returncode == 2
    assert refusal["error"]["code"] == "missing-or-invalid-grant"
    assert "authorize-write" in refusal["error"]["required_inputs"][0]
    assert not project.manifest.exists()

    plan = json.loads(project.plan_path.read_text())
    plan["unexpected_policy"] = True
    project.plan_path.write_text(json.dumps(plan) + "\n")
    invalid_plan = project.generate()
    refusal = json.loads(invalid_plan.stdout)
    assert invalid_plan.returncode == 2
    assert refusal["error"]["code"] == "unsupported-field"
    assert not project.manifest.exists()

    plan.pop("unexpected_policy")
    project.plan_path.write_text(json.dumps(plan) + "\n")
    shutil.rmtree(project.root / "specs/_promotions")
    missing_source = project.generate()
    refusal = json.loads(missing_source.stdout)
    assert missing_source.returncode == 2
    assert refusal["error"]["code"] in {"missing-source", "invalid-promotion-input"}
    assert not project.manifest.exists()

    missing_manifest = project.run(
        "validate-work-package", "ci/manifest/WP-BLACK-BOX-001.json"
    )
    assert missing_manifest.returncode == 1
    assert "manifest not found" in missing_manifest.stderr


def test_packaged_regeneration_is_grant_bound_and_preserves_on_refusal(packaged_workspace):
    """chainlink #164 through the packaged binary: the separately built
    artifact regenerates an existing generated manifest under a fresh grant,
    refuses without the flag, and keeps the old bytes on a refusal."""
    project = packaged_workspace
    project.authorize_sources()
    creation = project.authorize("ci/manifest/WP-BLACK-BOX-001.json")
    first = project.generate()
    assert first.returncode == 0, first.stderr + first.stdout
    original = project.manifest.read_bytes()

    plan = json.loads(project.plan_path.read_text())
    plan["coupling_notes"] = ["changed after review"]
    project.plan_path.write_text(json.dumps(plan, indent=2) + "\n")

    refused = project.generate()
    assert refused.returncode == 2
    assert json.loads(refused.stdout)["error"]["code"] == "target-conflict"
    assert project.manifest.read_bytes() == original

    fresh = project.authorize(
        "ci/manifest/WP-BLACK-BOX-001.json", "--ttl", "1800"
    )
    regenerated = project.generate("--regenerate")
    assert regenerated.returncode == 0, regenerated.stderr + regenerated.stdout
    record = json.loads(regenerated.stdout)
    assert record["result"] == "regenerated"
    assert record["before_hash"] == "sha256:" + hashlib.sha256(original).hexdigest()
    assert record["grant_id"] == fresh["grant_id"]
    assert record["grant_id"] != creation["grant_id"]
    assert project.manifest.read_bytes() != original

    # chainlink #164: a same-package edit that keeps the schema and package id
    # is still refused, with the edited bytes preserved, even under a fresh grant.
    generated = json.loads(project.manifest.read_text())
    generated["report"]["emit"] = "ci/results/manually-changed.json"
    project.manifest.write_text(json.dumps(generated) + "\n")
    edited = project.manifest.read_bytes()
    project.authorize("ci/manifest/WP-BLACK-BOX-001.json", "--ttl", "2400")
    refused = project.generate("--regenerate")
    assert refused.returncode == 2
    assert json.loads(refused.stdout)["error"]["code"] == "target-provenance-mismatch"
    assert project.manifest.read_bytes() == edited


def test_legacy_function_upgrade_refuses_without_grant_and_preserves_bytes(workspace):
    candidate = generate_work_package.work_package_manifest.derive_manifest(
        generate_work_package._load_plan(workspace.plan_path), workspace.state
    )
    candidate["functions"] = ["pop_ready"]
    workspace.manifest.write_text(json.dumps(candidate, indent=2) + "\n")
    original = workspace.manifest.read_bytes()
    code, output, _error = workspace.run(
        "migrate-work-package", "--upgrade", "--issue", "122", "--json",
    )
    assert code == 2
    assert json.loads(output)["error"]["code"] == "missing-or-invalid-grant"
    assert workspace.manifest.read_bytes() == original


def test_legacy_function_upgrade_refuses_ambiguous_crate_mapping(workspace):
    descriptor = json.loads(workspace.descriptor_path.read_text())
    other = json.loads(json.dumps(descriptor["crates"][0]))
    other["crate_dir"] = "crates/other"
    descriptor["crates"].append(other)
    workspace.descriptor_path.write_text(json.dumps(descriptor, indent=2) + "\n")

    candidate = generate_work_package.work_package_manifest.derive_manifest(
        generate_work_package._load_plan(workspace.plan_path), workspace.state
    )
    candidate["functions"] = ["pop_ready"]
    candidate["write_policy"]["allowed_write_set"].append("crates/other/src/")
    workspace.manifest.write_text(json.dumps(candidate, indent=2) + "\n")
    original = workspace.manifest.read_bytes()
    workspace.authorize()

    code, output, _error = workspace.run(
        "migrate-work-package", "--upgrade", "--issue", "122", "--json",
    )
    assert code == 2
    assert json.loads(output)["error"]["code"] == "function-crate-ambiguous"
    assert workspace.manifest.read_bytes() == original
    assert not any(
        json.loads(line).get("result") == "upgraded"
        for line in workspace.ledger.read_text().splitlines()
    )


def test_legacy_function_upgrade_refuses_grant_replay_and_preserves_bytes(workspace):
    grant = workspace.authorize()
    candidate = generate_work_package.work_package_manifest.derive_manifest(
        generate_work_package._load_plan(workspace.plan_path), workspace.state
    )
    candidate["functions"] = ["pop_ready"]
    workspace.manifest.write_text(json.dumps(candidate, indent=2) + "\n")
    first = workspace.run(
        "migrate-work-package", "--upgrade", "--issue", "122",
        "--grant-id", grant, "--json",
    )
    assert first[0] == 0, first[2] + first[1]

    migrated = json.loads(workspace.manifest.read_text())
    migrated["functions"] = ["pop_ready"]
    workspace.manifest.write_text(json.dumps(migrated, indent=2) + "\n")
    replay_bytes = workspace.manifest.read_bytes()
    replay = workspace.run(
        "migrate-work-package", "--upgrade", "--issue", "122",
        "--grant-id", grant, "--json",
    )
    assert replay[0] == 2
    assert json.loads(replay[1])["error"]["code"] == "grant-replayed"
    assert workspace.manifest.read_bytes() == replay_bytes


def test_legacy_function_upgrade_supports_single_crate_at_workspace_root(workspace):
    descriptor = json.loads(workspace.descriptor_path.read_text())
    descriptor["crates"][0]["crate_dir"] = "."
    descriptor["crates"][0]["specs_search_root"] = "crates/scheduler/specs"
    descriptor["write_set"]["allowed_roots"] = ["src/"]
    workspace.descriptor_path.write_text(json.dumps(descriptor, indent=2) + "\n")
    (workspace.root / "Cargo.toml").write_text(
        '[package]\nname = "scheduler"\nversion = "0.1.0"\nedition = "2021"\n'
    )
    grant = workspace.authorize()
    candidate = generate_work_package.work_package_manifest.derive_manifest(
        generate_work_package._load_plan(workspace.plan_path), workspace.state
    )
    candidate["functions"] = ["pop_ready"]
    workspace.manifest.write_text(json.dumps(candidate, indent=2) + "\n")

    result = workspace.run(
        "migrate-work-package", "--upgrade", "--issue", "122",
        "--grant-id", grant, "--json",
    )
    assert result[0] == 0, result[2] + result[1]
    migrated = json.loads(workspace.manifest.read_text())
    assert migrated["functions"] == ["scheduler::pop_ready"]
    validated = workspace.run("validate-work-package", str(workspace.manifest))
    assert validated[0] == 0, validated[1] + validated[2]


def test_legacy_bare_function_manifest_upgrades_under_grant_without_changing_obligations(workspace):
    """Legacy function names are qualified, while all obligation/proof data stays byte-for-byte equivalent."""
    grant = workspace.authorize()
    candidate = generate_work_package.work_package_manifest.derive_manifest(
        generate_work_package._load_plan(workspace.plan_path), workspace.state
    )
    candidate["functions"] = ["pop_ready"]
    workspace.manifest.write_text(json.dumps(candidate, indent=2) + "\n")
    before = json.loads(workspace.manifest.read_text())
    result = workspace.run(
        "migrate-work-package", "--upgrade", "--issue", "122",
        "--grant-id", grant, "--json",
    )
    assert result[0] == 0, result[2] + result[1]
    record = json.loads(result[1])
    after = json.loads(workspace.manifest.read_text())
    assert after["functions"] == ["scheduler::pop_ready"]
    assert after["obligations"] == before["obligations"]
    assert after["definition_of_done"] == before["definition_of_done"]
    assert record["result"] == "upgraded"
    audit = [json.loads(line) for line in workspace.ledger.read_text().splitlines()]
    migration = [row for row in audit if row.get("result") == "upgraded"]
    assert len(migration) == 1
    assert migration[0]["grant_id"] == grant
    validated = workspace.run("validate-work-package", str(workspace.manifest))
    assert validated[0] == 0, validated[1] + validated[2]


def test_missing_promotion_receipt_refusal_carries_structured_next_action(workspace):
    """chainlink #236 (parent #234 defect 2): the missing receipt names the
    human accept-promotion checkpoint and the approved Stage 3 artifacts it
    needs, not a generic five-input list."""
    workspace.state = dataclasses.replace(workspace.state, promotion_receipts=())

    code, refusal, _ = workspace.generate()
    assert code == 2
    assert refusal["error"]["code"] == "missing-source"
    assert "no promotion receipt found for" in refusal["error"]["message"]

    action = refusal["next_action"]
    assert action["kind"] == "human-decision"
    assert action["supplied_by"] == "human"
    assert "promotion receipt" in action["missing"]
    assert "accept-promotion" in action["description"]
    assert "human checkpoint" in action["description"]
    assert "approved Stage 3" in action["description"]
    assert [step["supplied_by"] for step in action["prerequisite"]] == [
        "agent",
        "human",
        "human",
    ]
    assert "accept-promotion" in action["prerequisite"][-1]["command"]

    required = " ".join(refusal["error"]["required_inputs"])
    assert "accept-promotion" in required
    assert "approved Stage 3" in required
    assert (
        "valid canonical closure, promotion, interaction, boundary, and bridge inputs"
        not in required
    )

    code, output, error = workspace.run(
        "generate-work-package",
        "--plan",
        str(workspace.plan_path),
        "--issue",
        "122",
        "--toolchain",
        "nightly-2026-05-01",
        "--target",
        "x86_64-unknown-linux-gnu",
        "--feature",
        "default",
    )
    assert code == 2
    assert output == ""
    assert "error:" in error
    assert "next action (human-decision)" in error
    assert "accept-promotion" in error
    assert "approved Stage 3" in error


def test_cli_help_and_missing_inputs_name_the_required_values():
    help_text = pipeline.registered_commands()["generate-work-package"].format_help()
    for required in (
        "--plan",
        "--issue",
        "--toolchain",
        "--target",
        "--feature",
        "--grant-id",
        "--regenerate",
        "--adopt-existing",
        "--json",
    ):
        assert required in help_text

    output, error = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(output), contextlib.redirect_stderr(error):
        code = pipeline.main(["generate-work-package", "--json"])
    refusal = json.loads(output.getvalue())
    assert code == 2
    assert refusal["error"]["code"] == "missing-input"
    assert refusal["error"]["required_inputs"] == [
        "--plan",
        "--issue",
        "--toolchain",
        "--target",
    ]


def test_authoritative_loader_uses_the_repository_validators(workspace, monkeypatch):
    monkeypatch.setattr(
        generate_work_package, "_git_head", lambda _workspace: "a1b2c3d"
    )

    state = generate_work_package._load_authoritative_state(
        workspace.root,
        workspace.descriptor_path,
        toolchain="nightly-2026-05-01",
        target="x86_64-unknown-linux-gnu",
        features=["default"],
    )

    assert state.base_commit == "a1b2c3d"
    assert state.workspace_root == workspace.root.resolve()
    assert state.boundary_contracts
    assert len(state.promotion_receipts) == 1
    assert state.promotion_receipts[0]["cluster"] == "scheduling"


def test_authoritative_loader_loads_only_approved_concept_specs(workspace, monkeypatch):
    """chainlink #162: only a *reviewed* concept spec is a standalone
    obligation's authoritative assurance source; a draft and an artifact
    buried under an underscore directory are both excluded."""
    # The `workspace` fixture stubs the whole loader for its other tests;
    # this one exercises the real loader, so undo that stub.
    monkeypatch.undo()
    monkeypatch.setattr(
        generate_work_package, "_git_head", lambda _workspace: "a1b2c3d"
    )
    specs_dir = workspace.root / "crates/scheduler/specs"
    specs_dir.mkdir(parents=True, exist_ok=True)
    approved = json.loads(
        (
            ROOT / "tests/fixtures/boundary_contracts/valid_crate/specs/task_queue.json"
        ).read_text()
    )
    (specs_dir / "task_queue.json").write_text(json.dumps(approved, indent=2) + "\n")
    unreviewed = dict(approved)
    unreviewed["concept"] = "Scheduler"
    del unreviewed["review"]
    (specs_dir / "scheduler.json").write_text(json.dumps(unreviewed, indent=2) + "\n")
    buried = specs_dir / "_interactions"
    buried.mkdir(parents=True, exist_ok=True)
    hidden = dict(approved)
    hidden["concept"] = "Hidden"
    (buried / "hidden.json").write_text(json.dumps(hidden, indent=2) + "\n")

    state = generate_work_package._load_authoritative_state(
        workspace.root,
        workspace.descriptor_path,
        toolchain="nightly-2026-05-01",
        target="x86_64-unknown-linux-gnu",
        features=["default"],
    )

    assert [spec["concept"] for spec in state.concept_specs] == ["TaskQueue"]


def test_authorized_generation_appends_complete_audit_and_identical_rerun_is_noop(
    workspace,
):
    grant_id = workspace.authorize()

    code, first, error = workspace.generate("--grant-id", grant_id)
    assert code == 0, error
    assert first["event"] == "work-package-generation"
    assert first["issue"] == 122
    assert first["grant_id"] == grant_id
    assert first["path"] == MANIFEST_REL
    assert first["before_hash"] is None
    assert first["result"] == "created"
    assert first["command_result"] == 0
    assert workspace.manifest.is_file()
    make_validator(AUDIT_SCHEMA).validate(first)

    code, second, error = workspace.generate("--grant-id", grant_id)
    assert code == 0, error
    assert second["result"] == "unchanged"
    assert second["before_hash"] == first["after_hash"]
    assert second["after_hash"] == first["after_hash"]
    lines = [json.loads(line) for line in workspace.ledger.read_text().splitlines()]
    audit = [line for line in lines if line.get("event") == "work-package-generation"]
    assert [row["result"] for row in audit] == ["created", "unchanged"]
    assert (
        len(
            [
                entry
                for entry in write_authorization.read_grant_ledger(
                    workspace.root
                ).entries
            ]
        )
        == 1
    )


def test_successful_grant_cannot_be_replayed_after_manifest_deletion(workspace):
    grant_id = workspace.authorize()
    code, _, error = workspace.generate("--grant-id", grant_id)
    assert code == 0, error
    workspace.manifest.unlink()

    code, refusal, _ = workspace.generate("--grant-id", grant_id)
    assert code == 2
    assert refusal["error"]["code"] == "grant-replayed"
    assert not workspace.manifest.exists()


def test_missing_grant_fails_without_creating_output(workspace):
    code, refusal, _ = workspace.generate()
    assert code == 2
    assert refusal["error"]["code"] == "missing-or-invalid-grant"
    assert "authorize-write" in refusal["error"]["required_inputs"][0]
    assert not workspace.manifest.exists()


def test_unknown_feature_is_refused_before_any_write(workspace, monkeypatch):
    """chainlink #231: ``--feature`` is checked against Cargo's declared graph
    at generation time rather than failing later in ``run-verifier``."""
    monkeypatch.setattr(
        generate_work_package,
        "_cargo_declared_features",
        lambda *_args, **_kwargs: ("extra",),
    )

    code, refusal, _ = workspace.generate("--feature", "bogus")
    assert code == 2
    assert refusal["error"]["code"] == "unknown-feature"
    message = refusal["error"]["message"]
    assert "'bogus'" in message
    assert "extra" in message
    assert "'default' is always accepted" in message
    assert not workspace.manifest.exists()
    assert not workspace.ledger.exists()


@pytest.mark.parametrize("declared", [(), ("extra",)], ids=["no-table", "table"])
def test_default_feature_is_accepted_with_and_without_a_features_table(
    workspace, monkeypatch, declared
):
    """``default`` names Cargo's default set and must never be sent through
    the literal-feature check, whether or not the crate has a table."""
    calls = []

    def fake_declared(*args, **kwargs):
        calls.append((args, kwargs))
        return declared

    monkeypatch.setattr(
        generate_work_package, "_cargo_declared_features", fake_declared
    )
    grant_id = workspace.authorize()

    code, record, error = workspace.generate("--grant-id", grant_id)
    assert code == 0, error
    assert record["result"] == "created"
    assert calls == []


def test_declared_feature_is_accepted_and_recorded(workspace, monkeypatch):
    monkeypatch.setattr(
        generate_work_package,
        "_cargo_declared_features",
        lambda *_args, **_kwargs: ("extra",),
    )
    original_state = workspace.state
    interactions = tuple(
        {
            **interaction,
            "realization": {
                **interaction["realization"],
                "config_scope": {
                    **interaction["realization"]["config_scope"],
                    "features": ["default", "extra"],
                },
            },
        }
        for interaction in original_state.interactions
    )
    monkeypatch.setattr(
        generate_work_package,
        "_load_authoritative_state",
        lambda _workspace, _descriptor, **kwargs: dataclasses.replace(
            original_state,
            interactions=interactions,
            features=tuple(sorted(kwargs["features"])),
        ),
    )
    grant_id = workspace.authorize()

    code, record, error = workspace.generate(
        "--grant-id", grant_id, "--feature", "extra"
    )
    assert code == 0, error
    assert record["result"] == "created"
    manifest = json.loads(workspace.manifest.read_text())
    assert manifest["provenance"]["features"] == ["default", "extra"]


@pytest.mark.skipif(
    shutil.which("cargo") is None, reason="cargo is required to read Cargo features"
)
def test_optional_dependency_implicit_feature_is_accepted(tmp_path):
    """Cargo generates an implicit feature for an optional dependency; it is
    declared by the metadata feature graph even with no literal table entry."""
    crate = tmp_path / "crates" / "optional-dep"
    (crate / "src").mkdir(parents=True)
    (crate / "src/lib.rs").write_text("pub fn fixture() {}\n")
    (crate / "Cargo.toml").write_text(
        '[package]\nname = "optional-dep"\nversion = "0.1.0"\nedition = "2021"\n\n'
        '[dependencies]\nhelper = { path = "helper", optional = true }\n\n'
        "[features]\nextra = []\n"
    )
    helper = crate / "helper"
    (helper / "src").mkdir(parents=True)
    (helper / "src/lib.rs").write_text("pub fn helper() {}\n")
    (helper / "Cargo.toml").write_text(
        '[package]\nname = "helper"\nversion = "0.1.0"\nedition = "2021"\n'
    )

    declared = generate_work_package._cargo_declared_features(
        tmp_path, "crates/optional-dep", "x86_64-unknown-linux-gnu"
    )
    assert "extra" in declared
    assert "helper" in declared

    generate_work_package._validate_requested_features(
        tmp_path,
        {"crates": [{"crate_dir": "crates/optional-dep"}]},
        ("optional_dep::Thing::fixture",),
        ["default", "helper"],
        "x86_64-unknown-linux-gnu",
    )


@pytest.mark.parametrize(
    ("grant_options", "expected_code"),
    [
        ({"issue": 321}, "missing-or-invalid-grant"),
        ({"path": "ci/manifest/WP-OTHER-001.json"}, "missing-or-invalid-grant"),
        ({"op": "delete"}, "missing-or-invalid-grant"),
        (
            {"extra": ("--issued-at", "2020-01-01T00:00:00+00:00")},
            "missing-or-invalid-grant",
        ),
    ],
)
def test_wrong_issue_path_operation_and_expired_grants_fail_closed(
    workspace, grant_options, expected_code
):
    workspace.authorize(**grant_options)

    code, refusal, _ = workspace.generate()
    assert code == 2
    assert refusal["error"]["code"] == expected_code
    assert not workspace.manifest.exists()
    assert not [
        row
        for row in (
            json.loads(line) for line in workspace.ledger.read_text().splitlines()
        )
        if row.get("event") == "work-package-generation"
    ]


def test_conflicting_manifest_is_not_overwritten(workspace):
    workspace.authorize()
    workspace.manifest.parent.mkdir(parents=True, exist_ok=True)
    workspace.manifest.write_bytes(b"operator content\n")

    code, refusal, _ = workspace.generate()
    assert code == 2
    assert refusal["error"]["code"] == "target-conflict"
    assert workspace.manifest.read_bytes() == b"operator content\n"


def test_regeneration_replaces_changed_manifest_under_a_fresh_grant(workspace):
    """chainlink #164: a grant-bound, atomically validated in-place update
    of an existing generated manifest whose derived bytes changed."""
    creation_grant = workspace.authorize()
    code, first, error = workspace.generate("--grant-id", creation_grant)
    assert code == 0, error
    original = workspace.manifest.read_bytes()

    plan = json.loads(workspace.plan_path.read_text())
    plan["coupling_notes"] = ["scope refined after review"]
    workspace.plan_path.write_text(json.dumps(plan, indent=2) + "\n")

    # The default path still refuses a change, preserving the old bytes.
    code, refusal, _ = workspace.generate()
    assert code == 2
    assert refusal["error"]["code"] == "target-conflict"
    assert workspace.manifest.read_bytes() == original

    # A distinct grant (different TTL changes the binding hash): the grant
    # that created the manifest cannot authorize a later change.
    fresh_grant = workspace.authorize(extra=("--ttl", "1800"))
    code, record, error = workspace.generate(
        "--grant-id", fresh_grant, "--regenerate"
    )
    assert code == 0, error
    assert record["result"] == "regenerated"
    assert record["before_hash"] == "sha256:" + hashlib.sha256(original).hexdigest()
    assert workspace.manifest.read_bytes() != original
    make_validator(AUDIT_SCHEMA).validate(record)
    rows = [
        json.loads(line)
        for line in workspace.ledger.read_text().splitlines()
        if json.loads(line).get("event") == "work-package-generation"
    ]
    assert [row["result"] for row in rows] == ["created", "regenerated"]
    # An identical rerun after regeneration is still a no-op.
    code, again, error = workspace.generate(
        "--grant-id", fresh_grant, "--regenerate"
    )
    assert code == 0, error
    assert again["result"] == "unchanged"
    assert workspace.manifest.read_bytes() != original


def test_regeneration_reusing_the_creating_grant_is_refused(workspace):
    grant = workspace.authorize()
    code, _first, error = workspace.generate("--grant-id", grant)
    assert code == 0, error
    original = workspace.manifest.read_bytes()

    plan = json.loads(workspace.plan_path.read_text())
    plan["coupling_notes"] = ["changed"]
    workspace.plan_path.write_text(json.dumps(plan, indent=2) + "\n")

    code, refusal, _ = workspace.generate("--grant-id", grant, "--regenerate")
    assert code == 2
    assert refusal["error"]["code"] == "grant-replayed"
    assert workspace.manifest.read_bytes() == original


SCOPE_EVIDENCE_REL = "analysis/kani-attempt.log"
SCOPE_UPGRADED_EVIDENCE_REL = "analysis/kani-0.68-attempt.log"
SCOPE_OLD_VERSION = "kani 0.67.0 / CBMC 6.8.0"
SCOPE_NEW_VERSION = "kani 0.68.0 / CBMC 6.9.0"


def _write_scope_evidence(workspace) -> None:
    attempt = workspace.root / SCOPE_EVIDENCE_REL
    attempt.parent.mkdir(parents=True, exist_ok=True)
    attempt.write_text("kani 0.67.0 failed: unsupported SSSE3 intrinsic\n")
    (workspace.root / SCOPE_UPGRADED_EVIDENCE_REL).write_text(
        "kani 0.68.0 lowered the intrinsic\n"
    )


def _reduce_scope(workspace, *, functions=(), obligation_ids=()) -> dict:
    profile = workspace.root / "specs" / "_closure" / "scheduling.json"
    if not profile.exists():
        profile.parent.mkdir(parents=True, exist_ok=True)
        profile.write_text(
            json.dumps({"cluster": "scheduling", "work_packages": ["WP-SCHED-001"]})
        )
    return scope_reduction.reduce_scope(
        workspace_root=workspace.root,
        cluster="scheduling",
        work_package="WP-SCHED-001",
        functions=list(functions),
        obligation_ids=list(obligation_ids),
        reason="Kani 0.67 cannot lower the SSSE3 pshufb intrinsic.",
        capability_gap="kani-ssse3-intrinsic-lowering",
        evidence_path=SCOPE_EVIDENCE_REL,
        verifier="kani",
        tool_version=SCOPE_OLD_VERSION,
        reviewer="alice",
    )


def _restore_scope(workspace, reduction_id: str) -> dict:
    return scope_reduction.restore_scope(
        workspace_root=workspace.root,
        reduction_id=reduction_id,
        evidence_path=SCOPE_UPGRADED_EVIDENCE_REL,
        tool_version=SCOPE_NEW_VERSION,
        reviewer="alice",
    )


def _write_two_function_plan(workspace) -> None:
    plan = json.loads(workspace.plan_path.read_text())
    plan["functions"] = [
        "scheduler::TaskQueue::pop_ready",
        "scheduler::TaskQueue::push",
    ]
    workspace.plan_path.write_text(json.dumps(plan, indent=2) + "\n")


def _generation_events(workspace) -> list[dict]:
    return [
        json.loads(line)
        for line in workspace.ledger.read_text().splitlines()
        if json.loads(line).get("event") == "work-package-generation"
    ]


def test_generation_without_scope_reductions_is_byte_identical(workspace):
    """No ci/results/scope_reductions.jsonl means no narrowing: the derived
    manifest, its provenance and the audit event are unchanged (#239)."""
    workspace.authorize()
    code, first, error = workspace.generate()
    assert code == 0, error
    assert first["result"] == "created"
    assert "scope_reductions" not in first
    manifest = json.loads(workspace.manifest.read_text())
    assert "scope_reductions" not in manifest["provenance"]
    baseline = workspace.manifest.read_bytes()

    fresh = workspace.authorize(extra=("--ttl", "1800"))
    code, again, error = workspace.generate("--regenerate", "--grant-id", fresh)
    assert code == 0, error
    assert again["result"] == "unchanged"
    assert "scope_reductions" not in again
    assert workspace.manifest.read_bytes() == baseline


def test_regeneration_subtracts_active_reductions_and_records_the_ids(workspace):
    """A reduce entry for this cluster/work package is subtracted from the
    regenerated functions, flat obligations and provided guarantees, and its
    id is carried in the manifest provenance and the audit event (#239)."""
    _write_two_function_plan(workspace)
    _write_scope_evidence(workspace)
    workspace.authorize()
    code, created, error = workspace.generate()
    assert code == 0, error
    assert created["result"] == "created"
    manifest = json.loads(workspace.manifest.read_text())
    assert manifest["functions"] == [
        "scheduler::TaskQueue::pop_ready",
        "scheduler::TaskQueue::push",
    ]

    function_reduction = _reduce_scope(
        workspace, functions=["scheduler::TaskQueue::pop_ready"]
    )
    obligation_reduction = _reduce_scope(
        workspace, obligation_ids=["TaskQueue.C003"]
    )
    expected_ids = sorted(
        [function_reduction["reduction_id"], obligation_reduction["reduction_id"]]
    )

    fresh = workspace.authorize(extra=("--ttl", "1800"))
    code, record, error = workspace.generate("--regenerate", "--grant-id", fresh)
    assert code == 0, error
    assert record["result"] == "regenerated"
    assert record["scope_reductions"] == expected_ids

    narrowed = json.loads(workspace.manifest.read_text())
    assert narrowed["functions"] == ["scheduler::TaskQueue::push"]
    assert "TaskQueue.C003" not in narrowed["obligations"]
    assert "BR-SCHED-TQ-001" in narrowed["obligations"]
    assert narrowed["definition_of_done"]["provided_guarantees"] == []
    assert narrowed["provenance"]["scope_reductions"] == expected_ids

    assert _generation_events(workspace)[-1]["scope_reductions"] == expected_ids
    make_validator(AUDIT_SCHEMA).validate(_generation_events(workspace)[-1])
    code, output, error = workspace.run(
        "validate-work-package", str(workspace.manifest)
    )
    assert code == 0, output + error


def test_restore_and_regenerate_readds_the_reduced_region(workspace):
    """A restore that names the reduction removes it from the active set, so
    the next regeneration re-adds the functions/obligations it had
    subtracted and drops the provenance ids (#239)."""
    _write_two_function_plan(workspace)
    _write_scope_evidence(workspace)
    workspace.authorize()
    code, _created, error = workspace.generate()
    assert code == 0, error

    reduction = _reduce_scope(
        workspace,
        functions=["scheduler::TaskQueue::pop_ready"],
        obligation_ids=["TaskQueue.C003"],
    )
    fresh = workspace.authorize(extra=("--ttl", "1800"))
    code, record, error = workspace.generate("--regenerate", "--grant-id", fresh)
    assert code == 0, error
    assert record["scope_reductions"] == [reduction["reduction_id"]]
    assert json.loads(workspace.manifest.read_text())["functions"] == [
        "scheduler::TaskQueue::push"
    ]

    _restore_scope(workspace, reduction["reduction_id"])
    fresh = workspace.authorize(extra=("--ttl", "3600"))
    code, record, error = workspace.generate("--regenerate", "--grant-id", fresh)
    assert code == 0, error
    assert record["result"] == "regenerated"
    assert "scope_reductions" not in record

    restored = json.loads(workspace.manifest.read_text())
    assert restored["functions"] == [
        "scheduler::TaskQueue::pop_ready",
        "scheduler::TaskQueue::push",
    ]
    assert "TaskQueue.C003" in restored["obligations"]
    assert [entry["obligation_id"] for entry in restored["definition_of_done"]["provided_guarantees"]] == [
        "TaskQueue.C003"
    ]
    assert "scope_reductions" not in restored["provenance"]
    assert "scope_reductions" not in _generation_events(workspace)[-1]
    code, output, error = workspace.run(
        "validate-work-package", str(workspace.manifest)
    )
    assert code == 0, output + error


def test_unverifiable_reduction_ledger_refusal_preserves_the_manifest(workspace):
    """Generation may only narrow on a verifiable ledger: a corrupt entry is
    a refusal that leaves the existing generated bytes untouched (#239)."""
    workspace.authorize()
    code, _record, error = workspace.generate()
    assert code == 0, error
    baseline = workspace.manifest.read_bytes()
    ledger = workspace.root / "ci/results/scope_reductions.jsonl"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text("{not json}\n")

    fresh = workspace.authorize(extra=("--ttl", "1800"))
    code, refusal, _ = workspace.generate("--regenerate", "--grant-id", fresh)
    assert code == 2
    assert refusal["error"]["code"] == "scope-reduction-ledger-invalid"
    assert workspace.manifest.read_bytes() == baseline


def test_regeneration_refuses_hand_edited_or_foreign_content(workspace):
    workspace.authorize()
    workspace.manifest.parent.mkdir(parents=True, exist_ok=True)
    workspace.manifest.write_bytes(b"operator content\n")

    code, refusal, _ = workspace.generate("--regenerate")
    assert code == 2
    assert refusal["error"]["code"] == "target-not-generated"
    assert workspace.manifest.read_bytes() == b"operator content\n"

    workspace.manifest.write_text(
        json.dumps(
            {"schema": "work-package-manifest/1.0", "work_package": "WP-OTHER-001"}
        )
        + "\n"
    )
    code, refusal, _ = workspace.generate("--regenerate")
    assert code == 2
    assert refusal["error"]["code"] == "target-not-generated"


@pytest.mark.parametrize("edit", ["report", "scope", "formatting", "rollback"])
def test_regeneration_requires_the_latest_generated_bytes(workspace, edit):
    """chainlink #164: a same-package edit (report.emit or obligation scope),
    a mere reformatting, or a rollback to a byte string an *earlier* event
    recorded must all be refused, with the manifest and the audit ledger left
    exactly as they were."""
    workspace.authorize()
    code, _record, error = workspace.generate()
    assert code == 0, error
    original = workspace.manifest.read_bytes()

    plan = json.loads(workspace.plan_path.read_text())
    plan["coupling_notes"] = ["reviewed change"]
    workspace.plan_path.write_text(json.dumps(plan) + "\n")
    fresh = workspace.authorize(extra=("--ttl", "1800"))

    if edit == "rollback":
        # A legitimate regeneration first, so the older byte string still has
        # a matching historical event and only "latest" can reject it.
        code, _record, error = workspace.generate("--grant-id", fresh, "--regenerate")
        assert code == 0, error
        workspace.manifest.write_bytes(original)
        fresh = workspace.authorize(extra=("--ttl", "2400"))
    elif edit == "formatting":
        workspace.manifest.write_bytes(original + b"\n")
    else:
        data = json.loads(original)
        if edit == "report":
            data["report"]["emit"] = "ci/results/manually-changed.json"
        else:
            data["provided_guarantees"] = []
        workspace.manifest.write_text(json.dumps(data) + "\n")

    before = workspace.manifest.read_bytes()
    ledger = workspace.ledger.read_bytes()
    code, refusal, _ = workspace.generate("--grant-id", fresh, "--regenerate")
    assert code == 2
    assert refusal["error"]["code"] == "target-provenance-mismatch"
    assert workspace.manifest.read_bytes() == before
    assert workspace.ledger.read_bytes() == ledger


def test_rolled_back_bytes_are_refused_even_when_the_plan_matches_them(workspace):
    """chainlink #164: after a legitimate regeneration, rolling the manifest
    and the plan back to the previous generated state is a byte-for-byte
    no-op against the *old* derivation -- but the latest event is the newer
    one, so the run must refuse rather than append an `unchanged` event that
    would silently re-establish provenance for the rolled-back bytes."""
    workspace.authorize()
    code, _record, error = workspace.generate()
    assert code == 0, error
    old_manifest = workspace.manifest.read_bytes()
    old_plan = workspace.plan_path.read_text()

    plan = json.loads(old_plan)
    plan["coupling_notes"] = ["newer reviewed scope"]
    workspace.plan_path.write_text(json.dumps(plan) + "\n")
    fresh = workspace.authorize(extra=("--ttl", "1800"))
    code, _record, error = workspace.generate("--grant-id", fresh, "--regenerate")
    assert code == 0, error

    workspace.manifest.write_bytes(old_manifest)
    workspace.plan_path.write_text(old_plan)

    before = workspace.manifest.read_bytes()
    ledger = workspace.ledger.read_bytes()
    code, refusal, _ = workspace.generate()
    assert code == 2
    assert refusal["error"]["code"] == "target-provenance-mismatch"
    assert workspace.manifest.read_bytes() == before
    assert workspace.ledger.read_bytes() == ledger


def test_legacy_manifest_requires_explicit_exact_candidate_adoption(workspace):
    """chainlink #164: a manifest with no generation event is not provenance.
    Adoption is the sanctioned path and only blesses bytes identical to the
    fully validated candidate; it never rewrites them and its grant cannot
    authorize a later change."""
    workspace.authorize()
    code, _record, error = workspace.generate()
    assert code == 0, error
    original = workspace.manifest.read_bytes()
    rows = [json.loads(line) for line in workspace.ledger.read_text().splitlines()]
    workspace.ledger.write_text(
        "".join(
            json.dumps(row) + "\n" for row in rows if row.get("event") == "grant"
        )
    )
    fresh = workspace.authorize(extra=("--ttl", "1800"))

    code, refusal, _ = workspace.generate("--grant-id", fresh, "--regenerate")
    assert code == 2
    assert refusal["error"]["code"] == "target-provenance-missing"

    workspace.manifest.write_bytes(original + b"\n")
    code, refusal, _ = workspace.generate(
        "--grant-id", fresh, "--adopt-existing", "--regenerate"
    )
    assert code == 2
    assert refusal["error"]["code"] == "target-adoption-refused"
    assert workspace.manifest.read_bytes() == original + b"\n"

    workspace.manifest.write_bytes(original)
    code, record, error = workspace.generate("--grant-id", fresh, "--adopt-existing")
    assert code == 0, error
    assert record["result"] == "adopted"
    assert record["before_hash"] == record["after_hash"]
    assert workspace.manifest.read_bytes() == original
    make_validator(AUDIT_SCHEMA).validate(record)

    code, _record, error = workspace.generate("--grant-id", fresh)
    assert code == 0, error

    plan = json.loads(workspace.plan_path.read_text())
    plan["coupling_notes"] = ["subsequent reviewed change"]
    workspace.plan_path.write_text(json.dumps(plan) + "\n")
    code, refusal, _ = workspace.generate("--grant-id", fresh, "--regenerate")
    assert code == 2
    assert refusal["error"]["code"] == "grant-replayed"

    newer = workspace.authorize(extra=("--ttl", "2400"))
    code, record, error = workspace.generate("--grant-id", newer, "--regenerate")
    assert code == 0, error
    assert record["result"] == "regenerated"


@pytest.mark.parametrize(
    "mutation", ["grant-missing", "wrong-issue", "wrong-time", "deleted"]
)
def test_regeneration_refuses_invalid_or_deleted_generation_provenance(
    workspace, mutation
):
    """chainlink #164: a generation event with no unique backing grant, one
    bound to the wrong issue or recorded outside its grant window, and a
    deleted manifest with prior provenance all fail closed without touching
    the manifest or the ledger."""
    workspace.authorize()
    code, _record, error = workspace.generate()
    assert code == 0, error
    rows = [json.loads(line) for line in workspace.ledger.read_text().splitlines()]
    audit = next(
        row for row in rows if row.get("event") == "work-package-generation"
    )
    if mutation == "grant-missing":
        rows = [row for row in rows if row.get("event") != "grant"]
    elif mutation == "wrong-issue":
        audit["issue"] += 1
    elif mutation == "wrong-time":
        audit["recorded_at"] = "2020-01-01T00:00:00Z"
    else:
        workspace.manifest.unlink()
    workspace.ledger.write_text("".join(json.dumps(row) + "\n" for row in rows))
    fresh = workspace.authorize(extra=("--ttl", "1800"))

    before = workspace.manifest.read_bytes() if workspace.manifest.exists() else None
    ledger = workspace.ledger.read_bytes()
    code, refusal, _ = workspace.generate("--grant-id", fresh, "--regenerate")
    assert code == 2
    assert refusal["error"]["code"] == (
        "target-generation-missing"
        if mutation == "deleted"
        else "target-provenance-invalid"
    )
    assert (
        workspace.manifest.read_bytes() if workspace.manifest.exists() else None
    ) == before
    assert workspace.ledger.read_bytes() == ledger


def test_regeneration_keeps_the_assurance_report_and_feature_ledger_separate(
    workspace,
):
    """chainlink #164: the manifest emits its assurance report at the canonical
    ci/results/<WP>.json, and regenerating it never touches the separate
    ci/results/feature_ledger.json projection."""
    workspace.authorize()
    code, _record, error = workspace.generate()
    assert code == 0, error
    manifest = json.loads(workspace.manifest.read_text())
    assert manifest["report"]["emit"] == "ci/results/WP-SCHED-001.json"

    feature_ledger = workspace.root / "ci/results/feature_ledger.json"
    feature_ledger.parent.mkdir(parents=True, exist_ok=True)
    feature_ledger.write_text('{"schema": "feature-ledger/1.0"}\n')
    ledger_bytes = feature_ledger.read_bytes()

    plan = json.loads(workspace.plan_path.read_text())
    plan["coupling_notes"] = ["regenerated alongside the ledger"]
    workspace.plan_path.write_text(json.dumps(plan) + "\n")
    fresh = workspace.authorize(extra=("--ttl", "1800"))
    code, record, error = workspace.generate("--grant-id", fresh, "--regenerate")
    assert code == 0, error
    assert record["result"] == "regenerated"
    regenerated = json.loads(workspace.manifest.read_text())
    assert regenerated["report"]["emit"] == "ci/results/WP-SCHED-001.json"
    assert feature_ledger.read_bytes() == ledger_bytes


def test_grant_cannot_authorize_a_target_outside_protected_roots(workspace):
    workspace.authorize()
    descriptor = dict(workspace.state.descriptor)
    descriptor["write_set"] = dict(descriptor["write_set"])
    descriptor["write_set"]["protected_roots"] = ["crates/scheduler/specs/**"]
    workspace.state = generate_work_package.work_package_manifest.AuthoritativeState(
        **{**workspace.state.__dict__, "descriptor": descriptor}
    )

    code, refusal, _ = workspace.generate()
    assert code == 2
    assert refusal["error"]["code"] == "target-not-protected"
    assert not workspace.manifest.exists()


def test_malformed_generation_audit_history_fails_closed(workspace):
    workspace.authorize()
    workspace.ledger.write_text(
        workspace.ledger.read_text()
        + json.dumps({"event": "work-package-generation", "schema_version": "1.0"})
        + "\n"
    )

    code, refusal, _ = workspace.generate()
    assert code == 2
    assert refusal["error"]["code"] == "ledger-invalid"
    assert not workspace.manifest.exists()


def test_plan_issue_must_match_cli_issue(workspace):
    code, refusal, _ = workspace.run(
        "generate-work-package",
        "--plan",
        str(workspace.plan_path),
        "--issue",
        "123",
        "--toolchain",
        "nightly",
        "--target",
        "x86_64-unknown-linux-gnu",
        "--json",
    )
    assert code == 2
    assert json.loads(refusal)["error"]["code"] == "issue-mismatch"
    assert not workspace.manifest.exists()


def test_real_generation_passes_validator_and_is_consumed_by_project_gates(
    integrated_workspace,
):
    project = integrated_workspace
    code, output, error = project.generate()
    assert code == 0, error
    result = json.loads(output)
    assert result["event"] == "work-package-generation"
    assert project.manifest.is_file()

    code, validation, error = project.run(
        "validate-work-package", str(project.manifest)
    )
    assert code == 0, error + validation
    assert "passes G1a and §10.1" in validation

    manifests, findings = gate_g14.load_manifests(project.root)
    assert "WP-SCHED-001" in manifests
    assert not [finding for finding in findings if "WP-SCHED-001" in str(finding)]

    state = project_state.build_project_state(
        project.root, project.descriptor_path, issue=123
    )
    artifact = next(
        artifact
        for artifact in state["artifacts"]
        if artifact["path"] == MANIFEST_REL
    )
    assert artifact["lifecycle"] == "validated"

    doctor_code, doctor, error = project.run("doctor")
    assert doctor_code == 0, error + doctor
    assert "Installation:" in doctor

    check_code, check_output, error = project.run("check", "--json", "--issue", "123")
    check = json.loads(check_output)
    assert check_code == check["result"]["exit_code"], error
    assert check["result"]["conditions"]
    assert any(
        run["gate_id"] == "g14" and run["outcome"] == "executed"
        for run in check["gates"]
    )
    assert not any(
        finding["gate_id"] == "g14" and "not schema-valid" in finding["reason"]
        for finding in check["findings"]
    )
    # The fixture has no proof report, callsite extraction, or human review;
    # check must preserve its usual fail-closed result even though it found
    # and loaded this structurally valid generated manifest.
    assert check_code != 0

    write_code, write_output, error = project.run(
        "write-set-check", "--json", "--issue", "123"
    )
    write_report = json.loads(write_output)
    assert write_code == 0, error + json.dumps(write_report, sort_keys=True)
    assert write_report["write_set"]["state"] == "clean"
    assert write_report["write_set"]["grants"]["ignored"] == 1
    assert not write_report["write_set"]["violations"]


def test_profile_first_bootstrap_drafts_approves_then_generates(
    integrated_workspace, monkeypatch
):
    """chainlink #131: the sanctioned profile-first order must be usable from
    an empty closure directory. Membership comes from the approved Stage 7
    plan id, the human approve checkpoint promotes the draft, and Stage 7
    then consumes the approved profile without a circular missing-source
    failure. G14 confirms the final profile/manifest membership match."""
    project = integrated_workspace
    profile_path = project.root / "specs/_closure/scheduling.json"
    profile_path.unlink()
    profile = json.loads(
        (ROOT / "tests/fixtures/closure/stale/specs/_closure/scheduler-core.json").read_text()
    )
    profile["cluster"] = "scheduling"
    profile["work_packages"] = ["WP-SCHED-001"]
    profile.pop("review", None)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(profile)))
    draft_code, draft_out, draft_err = project.run(
        "draft",
        "3",
        "closure-profile-drafting",
        str(profile_path),
        "--var",
        "cluster=scheduling",
        "--var",
        'work_packages=["WP-SCHED-001"]',
        "--var",
        "prior_artifact=(none)",
        "--var",
        "finding=(none)",
    )
    assert draft_code == 0, draft_err + draft_out
    staged = profile_path.with_suffix(".json.draft")
    assert staged.is_file()
    approve_code, approve_out, approve_err = project.run(
        "approve", str(profile_path), "--reviewer", "alice"
    )
    assert approve_code == 0, approve_err + approve_out
    assert profile_path.is_file()
    assert not staged.exists()
    code, output, error = project.generate()
    assert code == 0, error + output
    assert project.manifest.is_file()
    manifest = json.loads(project.manifest.read_text())
    assert manifest["work_package"] == "WP-SCHED-001"
    _g14_code, g14_out, g14_err = project.run("gate", "g14")
    assert "do not match manifests tied to promotion" not in g14_out + g14_err


@pytest.mark.parametrize(
    "failure",
    ["stale-policy", "invalid-plan", "missing-interaction"],
)
def test_invalid_authoritative_or_plan_input_never_produces_a_manifest(
    integrated_workspace, failure
):
    project = integrated_workspace
    if failure == "stale-policy":
        (project.root / "docs/reliance-policy.md").write_text("changed after approval\n")
    elif failure == "invalid-plan":
        plan = json.loads(project.plan_path.read_text())
        plan["unexpected_policy"] = True
        project.plan_path.write_text(json.dumps(plan) + "\n")
    else:
        (project.root / "crates/scheduler/specs/_interactions/I-SCHED-TQ-001.json").unlink()

    code, output, error = project.generate()
    refusal = json.loads(output)
    assert code == 2, error
    assert refusal["error"]["code"] in {
        "invalid-promotion-input",
        "unsupported-field",
        "missing-source",
        "invalid-authoritative-state",
    }
    assert not project.manifest.exists()


def test_standalone_integration_refuses_a_missing_reviewed_assurance_source(
    integrated_workspace,
):
    """chainlink #165: the repaired fixture relies on the reviewed interaction.
    Removing it (and there being no reviewed concept spec) must still fail
    closed -- the fixture repair does not weaken #162's source validation."""
    project = integrated_workspace
    (project.root / "crates/scheduler/specs/_interactions/I-SCHED-TQ-001.json").unlink()

    code, output, error = project.generate()
    assert code == 2, error
    assert json.loads(output)["error"]["code"] == "missing-source"
    assert not project.manifest.exists()


def test_downstream_validation_and_check_reject_tampered_generated_fields(
    integrated_workspace,
):
    project = integrated_workspace
    code, _output, error = project.generate()
    assert code == 0, error
    generated = json.loads(project.manifest.read_text())
    generated["unrecognized"] = "not valid in schema 1.0"
    project.manifest.write_text(json.dumps(generated, indent=2) + "\n")

    validation_code, validation, error = project.run(
        "validate-work-package", str(project.manifest)
    )
    assert validation_code == 1, error
    assert "FAIL:" in validation
    assert "unrecognized" in validation

    manifests, findings = gate_g14.load_manifests(project.root)
    assert "WP-SCHED-001" not in manifests
    assert any("not schema-valid" in finding.reason for finding in findings)

    check_code, check_output, error = project.run("check", "--json", "--issue", "123")
    check = json.loads(check_output)
    assert check_code != 0, error
    assert check["result"]["exit_code"] != 0


def test_gate_integrity_is_derived_from_live_files_and_stale_runners_block(
    integrated_workspace,
):
    project = integrated_workspace
    code, _output, error = project.generate()
    assert code == 0, error
    original = project.manifest.read_bytes()
    manifest = json.loads(original)
    assert manifest["gate_integrity"]
    for entry in manifest["gate_integrity"]:
        actual = hashlib.sha256((project.root / entry["runner"]).read_bytes()).hexdigest()
        assert entry["hash"] == f"sha256:{actual}"

    runner = project.root / manifest["gate_integrity"][0]["runner"]
    runner.write_bytes(runner.read_bytes() + b"# changed after generation\n")

    validation_code, validation, error = project.run(
        "validate-work-package", str(project.manifest)
    )
    assert validation_code == 1, error
    assert "gate_integrity hash mismatch" in validation

    # Regeneration cannot replace the stale canonical output without an
    # operator choosing a new package or reviewing the conflict.
    code, output, error = project.generate()
    refusal = json.loads(output)
    assert code == 2, error
    assert refusal["error"]["code"] == "target-conflict"
    assert project.manifest.read_bytes() == original

    check_code, check_output, error = project.run("check", "--json", "--issue", "123")
    check = json.loads(check_output)
    assert check_code != 0, error
    assert any(run["gate_id"] == "g14" for run in check["gates"])


def test_candidate_validation_refusal_leaves_no_manifest_or_success_audit(
    workspace, monkeypatch
):
    grant_id = workspace.authorize()
    monkeypatch.setattr(
        generate_work_package.work_package_manifest,
        "validate_derived_manifest",
        lambda *_args, **_kwargs: [
            type(
                "Finding",
                (),
                {"severity": "error", "__str__": lambda _self: "G1a refused"},
            )()
        ],
    )

    code, output, error = workspace.generate("--grant-id", grant_id)
    refusal = output
    assert code == 2, error
    assert refusal["error"]["code"] == "derived-manifest-invalid"
    assert not workspace.manifest.exists()
    assert not [
        row
        for row in (json.loads(line) for line in workspace.ledger.read_text().splitlines())
        if row.get("event") == "work-package-generation"
    ]


def _validate_with(monkeypatch, per_crate, features):
    monkeypatch.setattr(
        generate_work_package, "_package_crate_dirs", lambda *_a, **_k: sorted(per_crate)
    )
    monkeypatch.setattr(
        generate_work_package,
        "_cargo_declared_features",
        lambda _workspace, crate_dir, _target: per_crate[crate_dir],
    )
    generate_work_package._validate_requested_features(
        Path("."), {}, ("a::f", "b::g"), features, "x86_64-unknown-linux-gnu"
    )


def test_feature_must_be_declared_by_every_owning_crate(monkeypatch):
    """Review of #231: the verifier runs one crate at a time, so a feature
    only one of the plan's crates declares must not pass."""
    per_crate = {"a": ("extra",), "b": ("other",)}
    with pytest.raises(generate_work_package.GenerationError) as excinfo:
        _validate_with(monkeypatch, per_crate, ["extra"])
    assert excinfo.value.code == "unknown-feature"
    assert "a declares extra" in str(excinfo.value)
    assert "b declares other" in str(excinfo.value)
    _validate_with(monkeypatch, {"a": ("extra",), "b": ("extra",)}, ["extra"])


def test_dependency_feature_forwarding_is_not_refused(monkeypatch):
    """`dep/feature` and `dep?/feature` are valid Cargo syntax the offline
    no-deps metadata cannot check."""
    _validate_with(monkeypatch, {"a": (), "b": ()}, ["serde/derive", "helper?/std"])


def _install_verus_predicate_state(workspace: Workspace) -> dict:
    descriptor = json.loads(json.dumps(workspace.descriptor))
    descriptor["verifier_policy"] = {"default": "verus"}
    base = make_state(workspace.root, descriptor=descriptor)
    closure = json.loads(json.dumps(base.closure_profiles))
    closure[0]["conditions"]["owning_verifier"] = "verus"
    interactions = json.loads(json.dumps(base.interactions))
    interactions[0]["reliances"][0]["required_assurance"] = {
        "required_claims": ["postcondition-holds"],
        "accepted_evidence_kinds": ["verus-deductive-check"],
        "minimum_scope": {
            "input_domain": "queue length at most eight",
            "feature_set": "default",
        },
        "input_domain_predicate": {
            "language": "verus",
            "bindings": [{"name": "queue_len", "type": "usize"}],
            "expression": "queue_len <= 8",
        },
        "trust_policy": {"assumptions_allowed": []},
    }
    state = make_state(
        workspace.root,
        descriptor=descriptor,
        closure_profiles=closure,
        interactions=interactions,
    )
    request = make_request(
        issue="chainlink:122", harnesses={"TaskQueue.C003": "verus"}
    )
    workspace.plan_path.write_text(json.dumps(dataclasses.asdict(request), indent=2) + "\n")
    return state


def test_generation_writes_and_binds_the_verus_input_domain_spec(workspace):
    state = _install_verus_predicate_state(workspace)
    workspace.state = generate_work_package.work_package_manifest.AuthoritativeState(
        **state.__dict__
    )
    workspace.authorize()

    code, document, error = workspace.generate()
    assert code == 0, error
    assert document["result"] == "created"

    manifest = json.loads(workspace.manifest.read_text())
    guarantee = manifest["definition_of_done"]["provided_guarantees"][0]
    binding = guarantee["input_domain_spec"]
    spec_path = workspace.root / binding["path"]
    assert spec_path == workspace.root / "ci/harness/input_domain_TaskQueue_C003.rs"
    assert spec_path.is_file()
    assert (
        "sha256:" + hashlib.sha256(spec_path.read_bytes()).hexdigest()
        == binding["sha256"]
    )
    assert (
        guarantee["required_assurance"]["minimum_scope"]["input_domain"]
        == "queue length at most eight"
    )
    # The reviewed predicate stays in the manifest; the source is a pure
    # projection of it.
    assert input_domain_spec.render_input_domain_spec(
        "TaskQueue.C003", guarantee["required_assurance"]["input_domain_predicate"]
    ).source == spec_path.read_text()

    # G14 re-derives the file and the write set recognizes exactly that
    # byte content, not merely its location under ci/harness.
    assert gate_g14.check_input_domain_bindings(
        workspace.root, {"WP-SCHED-001": manifest}
    ) == []
    recognized, _dirs = write_set._pipeline_artifacts(
        workspace.root, workspace.descriptor
    )
    assert binding["path"] in recognized

    spec_path.write_text(spec_path.read_text() + "// hand edit\n")
    problems = gate_g14.check_input_domain_bindings(
        workspace.root, {"WP-SCHED-001": manifest}
    )
    assert problems
    recognized, _dirs = write_set._pipeline_artifacts(
        workspace.root, workspace.descriptor
    )
    assert binding["path"] not in recognized

    # Regeneration restores the deterministic file and the same manifest is
    # still an unchanged no-op once it matches.
    workspace.authorize(extra=("--ttl", "1800"))
    code, document, error = workspace.generate("--regenerate")
    assert code == 0, error
    assert spec_path.read_text() == input_domain_spec.render_input_domain_spec(
        "TaskQueue.C003", guarantee["required_assurance"]["input_domain_predicate"]
    ).source
