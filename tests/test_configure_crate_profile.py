"""Black-box coverage for the authorized crate-scoped Cargo-Verus profile."""
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import tomllib
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import configure_crate_profile  # noqa: E402
import pipeline  # noqa: E402
import verifier_pins  # noqa: E402
from project_descriptor import load_project_descriptor  # noqa: E402
from schema_utils import make_validator  # noqa: E402

ISSUE = 125
CRATE_DIR = "rust/demo-core"
MANIFEST_REL = f"{CRATE_DIR}/Cargo.toml"
LEDGER_REL = "ci/results/protected-writes.jsonl"
VERUS_VERSION = "0.2025.10.0"
TOOLCHAIN = "1.88.0-x86_64-unknown-linux-gnu"
VSTD_VERSION = "0.2025.10.0"


class CrateProfileFixture:
    def setup(self, *, standalone=False):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmp.name).resolve()
        self.descriptor_path = self.workspace / "project-descriptor.json"
        self.crate = self.workspace / CRATE_DIR
        self.manifest = self.crate / "Cargo.toml"
        self.ledger = self.workspace / LEDGER_REL
        self.bin_dir = self.workspace / "fake-bin"

        code, _, err = self.run("init", "--mode", "port", "--name", "profile-pilot")
        assert code == 0, err
        descriptor = json.loads(self.descriptor_path.read_text())
        descriptor["crates"] = [
            {"crate_dir": CRATE_DIR, "contracts_crate": "contracts", "specs_search_root": "rust"},
            {"crate_dir": "rust/sibling", "contracts_crate": "contracts", "specs_search_root": "rust"},
        ]
        descriptor["write_set"] = {
            "allowed_roots": ["rust/*/src/", "rust/*/tests/"],
            "protected_roots": ["rust/*/Cargo.toml"],
        }
        self.descriptor_path.write_text(json.dumps(descriptor, indent=2) + "\n")
        self.crate.mkdir(parents=True)
        self.manifest.write_text(
            "[package]\n"
            'name = "demo-core"\n'
            'version = "0.1.0"\n'
            'edition = "2021"\n'
            "\n"
            "[features]\n"
            'default = ["std"]\n'
            'std = ["dep:serde"]\n'
            "\n"
            "[dependencies]\n"
            'serde = { version = "1", optional = true }\n'
        )
        self.sibling = self.workspace / "rust/sibling/Cargo.toml"
        self.sibling.parent.mkdir(parents=True)
        self.sibling.write_text(
            '[package]\nname = "sibling"\nversion = "0.1.0"\nedition = "2021"\n'
        )
        if not standalone:
            (self.workspace / "Cargo.toml").write_text(
                '[workspace]\nmembers = ["rust/demo-core", "rust/sibling"]\nresolver = "2"\n'
            )
        self.lock = (self.crate if standalone else self.workspace) / "Cargo.lock"
        self.lock.write_bytes(b"# preserved lockfile\nversion = 4\n")
        self.install_fake_toolchain()

    def teardown(self):
        self._tmp.cleanup()

    def run(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = pipeline.main(["--workspace", str(self.workspace), "--descriptor", str(self.descriptor_path), *args])
        return code, out.getvalue(), err.getvalue()

    def install_fake_toolchain(self, *, vstd_version=VSTD_VERSION, rust_release="1.88.0", nested_verus_version=False,
                               kani_version="0.68.0", creusot_version="0.16.0",
                               creusot_toolchain="nightly-2026-10-26"):
        self.bin_dir.mkdir(exist_ok=True)
        cargo = self.bin_dir / "cargo"
        cargo.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, pathlib, sys, tomllib\n"
            "args = sys.argv[1:]\n"
            "manifest = pathlib.Path(args[args.index('--manifest-path') + 1]).resolve() if '--manifest-path' in args else None\n"
            "project_root = pathlib.Path.cwd().resolve()\n"
            "project_manifest = project_root / 'Cargo.toml'\n"
            "if project_manifest.is_file() and '[workspace]' in project_manifest.read_text():\n"
            "    cargo_root = project_root\n"
            "else:\n"
            "    cargo_root = manifest.parent if manifest is not None else project_root\n"
            "cargo_root = pathlib.Path(os.environ.get('LIGATURE_FAKE_CARGO_ROOT', str(cargo_root))).resolve()\n"
            "if args and args[0] == 'metadata':\n"
            "    data = tomllib.loads(manifest.read_text())\n"
            "    package = data['package']\n"
            "    print(json.dumps({'workspace_root': str(cargo_root), 'packages': [{\n"
            "        'name': package['name'], 'version': package['version'],\n"
            "        'id': package['name'] + '@' + package['version'],\n"
              "        'manifest_path': str(manifest), 'metadata': package.get('metadata', {})\n"
              "    }]}))\n"
              "else:\n"
              "    lock = cargo_root / 'Cargo.lock'\n"
              "    if '--locked' in args:\n"
              "        if not lock.is_file() or lock.read_text().startswith('# stale'):\n"
              "            print('error: the lock file needs to be updated but --locked was passed to prevent this', file=sys.stderr)\n"
              "            sys.exit(101)\n"
              "    else:\n"
              "        trace = os.environ.get('LIGATURE_FAKE_CARGO_TRACE')\n"
              "        if trace:\n"
              "            with open(trace, 'a') as stream:\n"
              "                stream.write(str(lock) + '\\n')\n"
              "        lock.write_text('# changed by fake cargo\\n')\n"
              "    if args and args[0] == 'check' and pathlib.Path.cwd().joinpath('FAIL_CHECK').exists():\n"
              "        print('injected cargo check failure', file=sys.stderr)\n"
              "        sys.exit(1)\n"
        )
        cargo.chmod(0o755)

        rustc = self.bin_dir / "rustc"
        rustc.write_text(
            "#!/usr/bin/env python3\n"
            "print('rustc 1.88.0 (fake)')\n"
            "print('binary: rustc')\n"
            "print('host: x86_64-unknown-linux-gnu')\n"
            f"print('release: {rust_release}')\n"
            "print('LLVM version: 19.1.0')\n"
        )
        rustc.chmod(0o755)

        verus = self.bin_dir / "verus"
        version_info = {"version": VERUS_VERSION, "toolchain": TOOLCHAIN}
        version_json = json.dumps({"verus": version_info} if nested_verus_version else version_info)
        verus.write_text(
            "#!/usr/bin/env python3\n"
            f"print({version_json!r})\n"
        )
        verus.chmod(0o755)
        vstd = self.bin_dir / "vstd"
        vstd.mkdir(exist_ok=True)
        (vstd / "Cargo.toml").write_text(
            f'[package]\nname = "vstd"\nversion = "{vstd_version}"\nedition = "2021"\n'
        )

        # The verifier plugins the profile now probes directly.  cargo-creusot
        # 0.16.0 deliberately accepts only the argv cargo passes for
        # `cargo creusot version` (``creusot version``); it rejects --version.
        kani = self.bin_dir / "cargo-kani"
        kani.write_text(
            "#!/usr/bin/env python3\n"
            f"print({f'cargo-kani {kani_version}'!r})\n"
        )
        kani.chmod(0o755)

        creusot = self.bin_dir / "cargo-creusot"
        creusot.write_text(
            "#!/usr/bin/env python3\n"
            "import sys\n"
            "if sys.argv[1:] != ['creusot', 'version']:\n"
            "    print('cargo-creusot: unsupported arguments: ' + ' '.join(sys.argv[1:]), file=sys.stderr)\n"
            "    sys.exit(2)\n"
            f"print({f'cargo-creusot {creusot_version}'!r})\n"
            f"print({f'Rust toolchain {creusot_toolchain}'!r})\n"
        )
        creusot.chmod(0o755)

    def set_version_output(self, name, text, *, exit_code=0):
        script = self.bin_dir / name
        script.write_text(
            "#!/usr/bin/env python3\n"
            "import sys\n"
            f"sys.stdout.write({text!r})\n"
            f"sys.exit({exit_code})\n"
        )
        script.chmod(0o755)

    def grant(self, *, issue=ISSUE, path=MANIFEST_REL, ttl=3600):
        code, out, err = self.run(
            "authorize-write", "--issue", str(issue), "--path", path,
            "--op", "write", "--issuer", "reviewer", "--ttl", str(ttl), "--json",
        )
        assert code == 0, err
        return json.loads(out)["grant_id"]

    def configure(self, *args, issue=ISSUE, crate="demo-core", env=None, profile="cargo-verus"):
        environment = {"PATH": f"{self.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"}
        if env:
            environment.update(env)
        with patch.dict(os.environ, environment):
            return self.run(
                "configure-crate", "--issue", str(issue), "--crate", crate,
                "--profile", profile, *args, "--json",
            )

    def declare_toolchain(self, verifier, matrix_entry, *, project_root="."):
        descriptor = json.loads(self.descriptor_path.read_text())
        descriptor["toolchains"] = [{
            "project_root": project_root,
            "verifier": verifier,
            "matrix_entry": matrix_entry,
        }]
        self.descriptor_path.write_text(json.dumps(descriptor, indent=2) + "\n")

    def protect_build_files(self):
        descriptor = json.loads(self.descriptor_path.read_text())
        protected = descriptor["write_set"]["protected_roots"]
        for pattern in (
            "rust/*/rust-toolchain.toml",
            "rust/*/.cargo/config.toml",
            "rust/*/Cargo.lock",
        ):
            if pattern not in protected:
                protected.append(pattern)
        self.descriptor_path.write_text(json.dumps(descriptor, indent=2) + "\n")


@pytest.fixture
def workspace():
    fixture = CrateProfileFixture()
    fixture.setup()
    try:
        yield fixture
    finally:
        fixture.teardown()


@pytest.fixture
def standalone_workspace():
    fixture = CrateProfileFixture()
    fixture.setup(standalone=True)
    try:
        yield fixture
    finally:
        fixture.teardown()


def events(path: Path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_initial_profile_hashes_only_the_selected_crate_and_preserves_other_manifests(workspace):
    before = workspace.manifest.read_bytes()
    sibling_before = workspace.sibling.read_bytes()
    lock_before = workspace.lock.read_bytes()
    grant = workspace.grant()

    code, output, err = workspace.configure("--grant-id", grant)

    assert code == 0, output + err
    record = json.loads(output)
    schema = json.loads((ROOT / "docs/cargo-verus-profile-audit-schema.json").read_text())
    assert not list(make_validator(schema).iter_errors(record))
    updated = workspace.manifest.read_bytes()
    parsed = tomllib.loads(updated.decode())
    assert parsed["dependencies"]["serde"] == {"version": "1", "optional": True}
    assert parsed["dependencies"]["vstd"] == {"version": f"={VSTD_VERSION}"}
    assert parsed["features"] == {"default": ["std"], "std": ["dep:serde"]}
    assert parsed["package"]["metadata"]["verus"]["verify"] is True
    assert parsed["lints"]["rust"]["unexpected_cfgs"] == {
        "level": "warn", "check-cfg": ["cfg(verus_only)"]
    }
    assert record["path"] == MANIFEST_REL
    assert record["crate"] == "demo-core"
    assert record["grant_id"] == grant
    assert record["before_hash"] == "sha256:" + hashlib.sha256(before).hexdigest()
    assert record["after_hash"] == "sha256:" + hashlib.sha256(updated).hexdigest()
    manifest_hashes = {row["path"]: row for row in record["crate_manifest_hashes"]}
    assert manifest_hashes[MANIFEST_REL]["before_hash"] == record["before_hash"]
    assert manifest_hashes[MANIFEST_REL]["after_hash"] == record["after_hash"]
    assert manifest_hashes[MANIFEST_REL]["result"] == "updated"
    for path, raw in (("Cargo.toml", (workspace.workspace / "Cargo.toml").read_bytes()),
                      ("rust/sibling/Cargo.toml", sibling_before)):
        assert manifest_hashes[path]["before_hash"] == manifest_hashes[path]["after_hash"]
        assert manifest_hashes[path]["before_hash"] == "sha256:" + hashlib.sha256(raw).hexdigest()
        assert manifest_hashes[path]["result"] == "unchanged"
    assert record["validation"]["crate_manifests_preserved"] == "passed"
    assert record["validation"]["cargo_lock_preserved"] == "passed"
    assert record["validation"]["cargo_lock_validated"] == "cargo check --locked --offline passed"
    assert workspace.sibling.read_bytes() == sibling_before
    assert workspace.lock.read_bytes() == lock_before
    assert record["cargo_lock_hashes"] == {
        "before_hash": "sha256:" + hashlib.sha256(lock_before).hexdigest(),
        "after_hash": "sha256:" + hashlib.sha256(lock_before).hexdigest(),
        "result": "preserved",
    }
    assert f"--- {MANIFEST_REL}" in err
    assert "[ligature] Verus: verifying crate rust/demo-core (demo-core)" in err
    assert "[ligature] Verus: building crate rust/demo-core (demo-core)" in err
    assert len(events(workspace.ledger)) == 2


def test_standalone_declared_crate_needs_no_project_cargo_manifest_and_preserves_its_lockfile(standalone_workspace):
    before = standalone_workspace.manifest.read_bytes()
    lock_before = standalone_workspace.lock.read_bytes()
    assert not (standalone_workspace.workspace / "Cargo.toml").exists()
    grant = standalone_workspace.grant()

    code, output, err = standalone_workspace.configure("--grant-id", grant)

    assert code == 0, output + err
    record = json.loads(output)
    parsed = tomllib.loads(standalone_workspace.manifest.read_text())
    assert parsed["dependencies"]["vstd"] == {"version": f"={VSTD_VERSION}"}
    assert parsed["package"]["metadata"]["verus"]["verify"] is True
    assert record["path"] == MANIFEST_REL
    assert record["before_hash"] == "sha256:" + hashlib.sha256(before).hexdigest()
    assert standalone_workspace.lock.read_bytes() == lock_before
    assert not (standalone_workspace.workspace / "Cargo.lock").exists()
    assert record["cargo_lock_hashes"] == {
        "before_hash": "sha256:" + hashlib.sha256(lock_before).hexdigest(),
        "after_hash": "sha256:" + hashlib.sha256(lock_before).hexdigest(),
        "result": "preserved",
    }


def test_standalone_declared_crate_accepts_nested_verus_version_json(standalone_workspace):
    standalone_workspace.install_fake_toolchain(nested_verus_version=True)
    before = standalone_workspace.manifest.read_bytes()
    grant = standalone_workspace.grant()

    code, output, err = standalone_workspace.configure("--grant-id", grant)

    assert code == 0, output + err
    record = json.loads(output)
    assert record["verus_version"] == VERUS_VERSION
    assert record["rust_toolchain"] == TOOLCHAIN
    assert record["before_hash"] == "sha256:" + hashlib.sha256(before).hexdigest()
    assert tomllib.loads(standalone_workspace.manifest.read_text())["dependencies"]["vstd"] == {
        "version": f"={VSTD_VERSION}"
    }

def test_verus_toolchain_ignores_rustup_diagnostic_suffix(standalone_workspace):
    fixture = standalone_workspace
    fixture.install_fake_toolchain()
    version_info = {"version": VERUS_VERSION, "toolchain": f"{TOOLCHAIN} (overridden by environment variable RUSTUP_TOOLCHAIN)"}
    fixture.set_version_output("verus", json.dumps(version_info))
    grant = fixture.grant()

    code, output, err = fixture.configure("--grant-id", grant)

    assert code == 0, output + err
    assert json.loads(output)["rust_toolchain"] == TOOLCHAIN
    assert tomllib.loads(fixture.manifest.read_text())["dependencies"]["vstd"] == {
        "version": f"={VSTD_VERSION}"
    }

def test_verus_toolchain_suffix_does_not_hide_a_mismatch(standalone_workspace):
    fixture = standalone_workspace
    fixture.install_fake_toolchain(rust_release="1.87.0")
    version_info = {"version": VERUS_VERSION, "toolchain": f"{TOOLCHAIN} (overridden by environment variable RUSTUP_TOOLCHAIN)"}
    fixture.set_version_output("verus", json.dumps(version_info))
    manifest_before = fixture.manifest.read_bytes()
    grant = fixture.grant()

    code, output, _ = fixture.configure("--grant-id", grant)

    assert code == 2
    assert json.loads(output)["error"]["code"] == "verifier-version-mismatch"
    assert fixture.manifest.read_bytes() == manifest_before


def test_nix_verus_wrapper_resolves_vstd_from_wrapped_distribution(standalone_workspace):
    wrapper = standalone_workspace.bin_dir / "verus"
    adjacent_vstd_manifest = standalone_workspace.bin_dir / "vstd" / "Cargo.toml"
    adjacent_vstd_manifest.unlink()
    adjacent_vstd_manifest.parent.rmdir()

    distribution = standalone_workspace.workspace / "nix-store-source"
    distribution.mkdir()
    actual_verus = distribution / "verus"
    version_json = json.dumps({"verus": {"version": VERUS_VERSION, "toolchain": TOOLCHAIN}})
    actual_verus.write_text(
        "#!/usr/bin/env python3\n"
        f"print({version_json!r})\n"
    )
    actual_verus.chmod(0o755)
    vstd = distribution / "vstd"
    vstd.mkdir()
    (vstd / "Cargo.toml").write_text(
        f'[package]\nname = "vstd"\nversion = "{VSTD_VERSION}"\nedition = "2021"\n'
    )
    wrapper.write_text(f'#!/bin/sh\nexec "{actual_verus}" "$@"\n')
    wrapper.chmod(0o755)

    before = standalone_workspace.manifest.read_bytes()
    grant = standalone_workspace.grant()
    code, output, err = standalone_workspace.configure("--grant-id", grant)

    assert code == 0, output + err
    record = json.loads(output)
    assert record["vstd_version"] == VSTD_VERSION
    assert record["verus_version"] == VERUS_VERSION
    assert record["rust_toolchain"] == TOOLCHAIN
    assert record["before_hash"] == "sha256:" + hashlib.sha256(before).hexdigest()
    assert tomllib.loads(standalone_workspace.manifest.read_text())["dependencies"]["vstd"] == {
        "version": f"={VSTD_VERSION}"
    }


def test_nested_verus_json_missing_toolchain_refuses_without_manifest_write(standalone_workspace):
    standalone_workspace.install_fake_toolchain()
    verus = standalone_workspace.bin_dir / "verus"
    verus.write_text(
        "#!/usr/bin/env python3\n"
        f"print({json.dumps(json.dumps({'verus': {'version': VERUS_VERSION}}))})\n"
    )
    verus.chmod(0o755)
    before = standalone_workspace.manifest.read_bytes()
    grant = standalone_workspace.grant()

    code, output, err = standalone_workspace.configure("--grant-id", grant)

    assert code == 2, output + err
    assert json.loads(output)["error"]["code"] == "verus-version-unavailable"
    assert standalone_workspace.manifest.read_bytes() == before
    assert len(events(standalone_workspace.ledger)) == 1


def test_cargo_metadata_root_must_be_an_ancestor_of_the_declared_crate(workspace):
    original_manifest = workspace.manifest.read_bytes()
    original_lock = workspace.lock.read_bytes()
    workspace.grant()

    code, output, _ = workspace.configure(
        env={"LIGATURE_FAKE_CARGO_ROOT": str(workspace.workspace / "rust/sibling")}
    )

    assert code == 2
    assert json.loads(output)["error"]["code"] == "cargo-root-not-ancestor"
    assert workspace.manifest.read_bytes() == original_manifest
    assert workspace.lock.read_bytes() == original_lock
    assert len(events(workspace.ledger)) == 1


def test_idempotent_rerun_records_identical_hashes_and_no_diff(workspace):
    grant = workspace.grant()
    code, first, err = workspace.configure("--grant-id", grant)
    assert code == 0, err
    first_record = json.loads(first)
    configured_bytes = workspace.manifest.read_bytes()

    code, second, err = workspace.configure("--grant-id", grant)

    assert code == 0, err
    second_record = json.loads(second)
    assert second_record["result"] == "unchanged"
    assert second_record["transition"] == "unchanged"
    assert second_record["before_hash"] == second_record["after_hash"]
    assert second_record["before_hash"] == first_record["after_hash"]
    assert workspace.manifest.read_bytes() == configured_bytes
    assert "diff" not in err
    assert len(events(workspace.ledger)) == 3


def test_cargo_created_lockfile_is_refused_when_none_existed_before(workspace):
    workspace.lock.unlink()
    original_manifest = workspace.manifest.read_bytes()
    workspace.grant()

    code, output, _ = workspace.configure()

    assert code == 2
    error = json.loads(output)["error"]
    assert error["code"] == "cargo-lock-unvalidated"
    assert "cargo check --locked --offline" in error["message"]
    assert not workspace.lock.exists()
    assert workspace.manifest.read_bytes() == original_manifest
    assert len(events(workspace.ledger)) == 1


def test_stale_lock_is_refused_for_verus_when_the_retained_state_cannot_validate(workspace):
    workspace.lock.write_text("# stale lock that predates the vstd dependency\n")
    original_manifest = workspace.manifest.read_bytes()
    workspace.grant()

    code, output, _ = workspace.configure()

    assert code == 2
    error = json.loads(output)["error"]
    assert error["code"] == "cargo-lock-unvalidated"
    assert "cargo check --locked --offline" in error["message"]
    assert workspace.lock.read_text() == "# stale lock that predates the vstd dependency\n"
    assert workspace.manifest.read_bytes() == original_manifest
    assert len(events(workspace.ledger)) == 1


def test_missing_wrong_issue_and_mismatched_toolchain_refuse_without_manifest_write(workspace):
    original = workspace.manifest.read_bytes()
    workspace.grant(issue=ISSUE - 1)
    code, output, _ = workspace.configure()
    assert code == 2
    assert json.loads(output)["error"]["code"] == "missing-or-invalid-grant"
    assert workspace.manifest.read_bytes() == original

    workspace.grant()
    code, output, _ = workspace.configure(issue=ISSUE + 1)
    assert code == 2
    assert json.loads(output)["error"]["code"] == "missing-or-invalid-grant"
    assert workspace.manifest.read_bytes() == original

    workspace.install_fake_toolchain(rust_release="1.89.0")
    code, output, _ = workspace.configure()
    assert code == 2
    assert json.loads(output)["error"]["code"] == "verifier-version-mismatch"
    assert workspace.manifest.read_bytes() == original


def test_foreign_vstd_source_is_refused_without_mutating_dependencies(workspace):
    original = workspace.manifest.read_text() + '\n[dependencies.vstd]\npath = "../vstd"\n'
    workspace.manifest.write_text(original)
    workspace.grant()

    code, output, _ = workspace.configure()

    assert code == 2
    assert json.loads(output)["error"]["code"] == "conflicting-vstd-source"
    assert workspace.manifest.read_text() == original


def test_validation_failure_restores_manifest_and_lockfile_without_a_success_event(workspace):
    original_manifest = workspace.manifest.read_bytes()
    original_lock = workspace.lock.read_bytes()
    workspace.grant()
    (workspace.workspace / "FAIL_CHECK").touch()

    code, output, _ = workspace.configure()

    assert code == 2
    assert json.loads(output)["error"]["code"] == "validation-failed"
    assert workspace.manifest.read_bytes() == original_manifest
    assert workspace.lock.read_bytes() == original_lock
    assert len(events(workspace.ledger)) == 1


def test_existing_vstd_features_and_cfg_lints_are_preserved(workspace):
    original = (
        "[package]\n"
        'name = "demo-core"\n'
        'version = "0.1.0"\n'
        'edition = "2021"\n'
        "\n"
        "[dependencies]\n"
        f'vstd = {{ version = "={VSTD_VERSION}", features = ["alloc"], default-features = false }}\n'
        "serde = { version = \"1\", optional = true }\n"
        "\n"
        "[lints.rust]\n"
        'unexpected_cfgs = { level = "deny", check-cfg = ["cfg(project)",] }\n'
    )
    workspace.manifest.write_text(original)
    grant = workspace.grant()

    code, output, err = workspace.configure("--grant-id", grant)

    assert code == 0, output + err
    record = json.loads(output)
    parsed = tomllib.loads(workspace.manifest.read_text())
    assert record["transition"] == "initial"
    assert parsed["dependencies"]["vstd"] == {
        "version": f"={VSTD_VERSION}", "features": ["alloc"], "default-features": False
    }
    assert parsed["lints"]["rust"]["unexpected_cfgs"] == {
        "level": "deny", "check-cfg": ["cfg(project)", "cfg(verus_only)"]
    }
    assert parsed["dependencies"]["serde"] == {"version": "1", "optional": True}


def _seed_may_vstd_pin(fixture, version="0.0.0-2026-05-24-0157"):
    text = fixture.manifest.read_text()
    fixture.manifest.write_text(
        text.replace("[dependencies]\n", f'[dependencies]\nvstd = "={version}"\n', 1)
    )


def test_verus_pre_profile_may_pin_migrates_with_grant_authorized_lockfile(standalone_workspace):
    fixture = standalone_workspace
    fixture.protect_build_files()
    may_pin = "0.0.0-2026-05-24-0157"
    _seed_may_vstd_pin(fixture, may_pin)
    fixture.lock.write_bytes(b"# stale\nversion = 4\n")
    manifest_before = fixture.manifest.read_bytes()
    lock_before = fixture.lock.read_bytes()
    manifest_grant = fixture.grant()
    lock_grant = fixture.grant(path=f"{CRATE_DIR}/Cargo.lock")

    code, output, err = fixture.configure("--grant-id", manifest_grant)

    assert code == 0, output + err
    record = json.loads(output)
    schema = json.loads((ROOT / "docs/cargo-verus-profile-audit-schema.json").read_text())
    assert not list(make_validator(schema).iter_errors(record))
    parsed = tomllib.loads(fixture.manifest.read_text())
    assert parsed["dependencies"]["vstd"] == f"={VSTD_VERSION}"
    assert record["transition"] == "initial"
    assert record["result"] == "updated"
    assert record["vstd_version"] == VSTD_VERSION
    assert record["before_hash"] == "sha256:" + hashlib.sha256(manifest_before).hexdigest()
    assert record["after_hash"] == "sha256:" + hashlib.sha256(fixture.manifest.read_bytes()).hexdigest()
    changed = {item["path"]: item for item in record["changed_fields"]}
    assert changed["dependencies.vstd.version"] == {
        "path": "dependencies.vstd.version",
        "before": f"={may_pin}",
        "after": f"={VSTD_VERSION}",
    }
    assert fixture.lock.read_text() == "# changed by fake cargo\n"
    assert record["lock_path"] == f"{CRATE_DIR}/Cargo.lock"
    assert record["cargo_lock_hashes"] == {
        "before_hash": "sha256:" + hashlib.sha256(lock_before).hexdigest(),
        "after_hash": "sha256:" + hashlib.sha256(fixture.lock.read_bytes()).hexdigest(),
        "result": "updated",
        "grant_id": lock_grant,
    }
    assert record["validation"]["cargo_lock_validated"] == "cargo check --locked --offline passed"
    descriptor = load_project_descriptor(fixture.descriptor_path)
    assert configure_crate_profile.profile_build_file_errors(fixture.workspace, descriptor) == []


def test_verus_consistent_manifest_updates_grant_authorized_stale_lock(standalone_workspace):
    fixture = standalone_workspace
    fixture.protect_build_files()
    initial_grant = fixture.grant()
    code, output, err = fixture.configure("--grant-id", initial_grant)
    assert code == 0, output + err
    configured_manifest = fixture.manifest.read_bytes()
    fixture.lock.write_bytes(b"# stale\nversion = 4\n")
    stale_lock = fixture.lock.read_bytes()
    manifest_grant = fixture.grant(ttl=1800)

    code, output, _ = fixture.configure("--grant-id", manifest_grant)
    assert code == 2
    assert json.loads(output)["error"]["code"] == "cargo-lock-unvalidated"
    assert fixture.manifest.read_bytes() == configured_manifest
    assert fixture.lock.read_bytes() == stale_lock

    lock_grant = fixture.grant(path=f"{CRATE_DIR}/Cargo.lock", ttl=1800)
    code, output, err = fixture.configure("--grant-id", manifest_grant)
    assert code == 0, output + err
    record = json.loads(output)
    schema = json.loads((ROOT / "docs/cargo-verus-profile-audit-schema.json").read_text())
    assert not list(make_validator(schema).iter_errors(record))
    assert record["result"] == "unchanged"
    assert record["transition"] == "unchanged"
    assert fixture.manifest.read_bytes() == configured_manifest
    assert fixture.lock.read_text() == "# changed by fake cargo\n"
    assert record["cargo_lock_hashes"]["result"] == "updated"
    assert record["cargo_lock_hashes"]["grant_id"] == lock_grant
    assert record["lock_path"] == f"{CRATE_DIR}/Cargo.lock"
    descriptor = load_project_descriptor(fixture.descriptor_path)
    assert configure_crate_profile.profile_build_file_errors(fixture.workspace, descriptor) == []


def test_verus_lock_update_under_allowed_roots_needs_no_lock_grant(standalone_workspace):
    fixture = standalone_workspace
    may_pin = "0.0.0-2026-05-24-0157"
    _seed_may_vstd_pin(fixture, may_pin)
    descriptor = json.loads(fixture.descriptor_path.read_text())
    descriptor["write_set"]["allowed_roots"].append(f"{CRATE_DIR}/Cargo.lock")
    fixture.descriptor_path.write_text(json.dumps(descriptor, indent=2) + "\n")
    fixture.lock.write_bytes(b"# stale\nversion = 4\n")
    manifest_grant = fixture.grant()

    code, output, err = fixture.configure("--grant-id", manifest_grant)

    assert code == 0, output + err
    record = json.loads(output)
    assert fixture.lock.read_text() == "# changed by fake cargo\n"
    assert record["cargo_lock_hashes"]["result"] == "updated"
    assert "grant_id" not in record["cargo_lock_hashes"]
    descriptor = load_project_descriptor(fixture.descriptor_path)
    assert configure_crate_profile.profile_build_file_errors(fixture.workspace, descriptor) == []


def test_verus_authorized_lock_update_rolls_back_when_validation_fails(standalone_workspace):
    fixture = standalone_workspace
    fixture.protect_build_files()
    may_pin = "0.0.0-2026-05-24-0157"
    _seed_may_vstd_pin(fixture, may_pin)
    fixture.lock.write_bytes(b"# stale\nversion = 4\n")
    manifest_before = fixture.manifest.read_bytes()
    lock_before = fixture.lock.read_bytes()
    manifest_grant = fixture.grant()
    fixture.grant(path=f"{CRATE_DIR}/Cargo.lock")
    (fixture.crate / "FAIL_CHECK").write_text("fail\n")

    code, output, _ = fixture.configure("--grant-id", manifest_grant)

    assert code == 2
    assert json.loads(output)["error"]["code"] == "validation-failed"
    assert fixture.manifest.read_bytes() == manifest_before
    assert fixture.lock.read_bytes() == lock_before
    assert len(events(fixture.ledger)) == 2
    assert all(row["event"] == "grant" for row in events(fixture.ledger))


def test_verus_post_profile_conflicting_pin_still_refuses(workspace):
    grant = workspace.grant()
    code, output, err = workspace.configure("--grant-id", grant)
    assert code == 0, output + err
    conflicting_pin = "0.0.0-2026-05-24-0157"
    text = workspace.manifest.read_text()
    assert f"={VSTD_VERSION}" in text
    workspace.manifest.write_text(text.replace(f"={VSTD_VERSION}", f"={conflicting_pin}"))
    conflicting = workspace.manifest.read_bytes()
    next_grant = workspace.grant(ttl=1800)

    code, output, _ = workspace.configure("--grant-id", next_grant)

    assert code == 2
    assert json.loads(output)["error"]["code"] == "conflicting-vstd-version"
    assert workspace.manifest.read_bytes() == conflicting


def test_verus_unpinned_vstd_still_refuses_before_any_profile_event(workspace):
    workspace.manifest.write_text(
        workspace.manifest.read_text().replace(
            "[dependencies]\n", '[dependencies]\nvstd = "0.0.0-2026-12-06-0432"\n', 1
        )
    )
    original = workspace.manifest.read_bytes()
    grant = workspace.grant()

    code, output, _ = workspace.configure("--grant-id", grant)

    assert code == 2
    assert json.loads(output)["error"]["code"] == "unpinned-vstd-version"
    assert workspace.manifest.read_bytes() == original


def test_verus_one_shot_lock_grant_cannot_update_lock_twice(standalone_workspace):
    fixture = standalone_workspace
    fixture.protect_build_files()
    manifest_grant = fixture.grant()
    code, out, err = fixture.run(
        "authorize-write", "--issue", str(ISSUE), "--path", f"{CRATE_DIR}/Cargo.lock",
        "--op", "write", "--issuer", "reviewer", "--ttl", "3600", "--one-shot", "--json",
    )
    assert code == 0, err
    code, output, err = fixture.configure("--grant-id", manifest_grant)
    assert code == 0, output + err
    fixture.lock.write_bytes(b"# stale\nversion = 4\n")
    stale_lock = fixture.lock.read_bytes()
    next_manifest_grant = fixture.grant(ttl=1800)

    code, output, _ = fixture.configure("--grant-id", next_manifest_grant)

    assert code == 2
    assert json.loads(output)["error"]["code"] == "grant-replayed"
    assert fixture.lock.read_bytes() == stale_lock


def test_verus_toolchain_repin_is_explicit_and_hash_audited(workspace):
    grant = workspace.grant()
    code, _initial, err = workspace.configure("--grant-id", grant)
    assert code == 0, err
    original = workspace.manifest.read_bytes()
    new_version = "0.2025.11.0"
    workspace.install_fake_toolchain(vstd_version=new_version)
    next_grant = workspace.grant(ttl=1800)

    code, output, err = workspace.configure("--grant-id", next_grant)

    assert code == 0, output + err
    record = json.loads(output)
    assert record["transition"] == "verus-toolchain-repin"
    assert record["before_hash"] == "sha256:" + hashlib.sha256(original).hexdigest()
    assert record["after_hash"] == "sha256:" + hashlib.sha256(workspace.manifest.read_bytes()).hexdigest()
    assert tomllib.loads(workspace.manifest.read_text())["dependencies"]["vstd"]["version"] == f"={new_version}"


CREUSOT_ENTRY = "creusot-0.16.0-nightly-2026-10-26-x86_64-linux"
KANI_ENTRY = "kani-0.68.0-cbmc-6.11.0-rust-nightly-2026-08-21-x86_64-linux"


def _profile_schema():
    return json.loads((ROOT / "docs/crate-profile-audit-schema.json").read_text())


def test_creusot_profile_writes_dependency_toolchain_config_and_cfg(standalone_workspace):
    fixture = standalone_workspace
    fixture.protect_build_files()
    fixture.declare_toolchain("creusot", CREUSOT_ENTRY)
    std_dir = fixture.workspace / "creusot-std-source"
    std_dir.mkdir()
    manifest_grant = fixture.grant()
    fixture.grant(path=f"{CRATE_DIR}/rust-toolchain.toml")
    fixture.grant(path=f"{CRATE_DIR}/.cargo/config.toml")
    lock_before = fixture.lock.read_bytes()

    code, output, err = fixture.configure(
        "--grant-id", manifest_grant,
        "--creusot-std-path", str(std_dir),
        profile="cargo-creusot",
    )

    assert code == 0, output + err
    record = json.loads(output)
    assert not list(make_validator(_profile_schema()).iter_errors(record))
    parsed = tomllib.loads(fixture.manifest.read_text())
    assert parsed["dependencies"]["creusot-std"] == {"version": "=0.16.0"}
    assert parsed["lints"]["rust"]["unexpected_cfgs"]["check-cfg"] == ["cfg(creusot)"]
    toolchain = tomllib.loads((fixture.crate / "rust-toolchain.toml").read_text())
    assert toolchain == {"toolchain": {"channel": "nightly-2026-10-26"}}
    config = tomllib.loads((fixture.crate / ".cargo/config.toml").read_text())
    assert config["patch"]["crates-io"]["creusot-std"]["path"] == str(std_dir.resolve())
    assert fixture.lock.read_bytes() == lock_before
    assert record["profile"] == "cargo-creusot"
    assert record["matrix_entry"] == CREUSOT_ENTRY
    assert record["creusot_std_version"] == "0.16.0"
    assert record["verifier_version"] == "0.16.0"
    assert record["rust_toolchain"] == "nightly-2026-10-26"
    assert record["creusot_std_patch_path"] == str(std_dir.resolve())
    assert record["validation"]["creusot_version"] == "cargo creusot version passed"
    assert record["validation"]["verifier_identity"] == {
        "source": "path",
        "executable": str((fixture.bin_dir / "cargo-creusot").resolve()),
        "command": "cargo creusot version",
        "reported_version": "0.16.0",
        "matrix_version": "0.16.0",
        "reported_rust_toolchain": "nightly-2026-10-26",
        "matrix_rust_toolchain": "nightly-2026-10-26",
        "result": "match",
    }
    assert {item["role"] for item in record["build_files"]} == {
        "manifest", "rust-toolchain", "cargo-config", "cargo-lock",
    }
    assert record["cargo_lock_hashes"]["result"] == "preserved"
    assert record["validation"]["cargo_lock_validated"] == "cargo check --locked --offline passed"
    assert len(events(fixture.ledger)) == 4


def test_creusot_profile_migrates_legacy_unpinned_dependency_without_prior_event(standalone_workspace):
    fixture = standalone_workspace
    fixture.protect_build_files()
    fixture.declare_toolchain("creusot", CREUSOT_ENTRY)
    std_dir = fixture.workspace / "creusot-std-source"
    std_dir.mkdir()
    fixture.manifest.write_text(
        fixture.manifest.read_text().replace(
            "[dependencies]\n",
            '[dependencies]\ncreusot-std = "0.14.0-dev"\n',
        )
    )
    manifest_grant = fixture.grant()
    fixture.grant(path=f"{CRATE_DIR}/rust-toolchain.toml")
    fixture.grant(path=f"{CRATE_DIR}/.cargo/config.toml")

    code, output, err = fixture.configure(
        "--grant-id", manifest_grant,
        "--creusot-std-path", str(std_dir),
        profile="cargo-creusot",
    )

    assert code == 0, output + err
    record = json.loads(output)
    assert not list(make_validator(_profile_schema()).iter_errors(record))
    parsed = tomllib.loads(fixture.manifest.read_text())
    assert parsed["dependencies"]["creusot-std"] == "=0.16.0"
    assert record["transition"] == "initial"
    assert record["result"] == "updated"
    changed = {item["path"]: item for item in record["changed_fields"]}
    assert changed["dependencies.creusot-std.version"] == {
        "path": "dependencies.creusot-std.version",
        "before": "0.14.0-dev",
        "after": "=0.16.0",
    }
    assert _profile_events(fixture) == [record]


def test_creusot_profile_still_refuses_a_conflicting_pinned_dependency_without_prior_event(standalone_workspace):
    fixture = standalone_workspace
    fixture.protect_build_files()
    fixture.declare_toolchain("creusot", CREUSOT_ENTRY)
    fixture.manifest.write_text(
        fixture.manifest.read_text().replace(
            "[dependencies]\n",
            '[dependencies]\ncreusot-std = "=0.15.0"\n',
        )
    )
    before = fixture.manifest.read_bytes()
    manifest_grant = fixture.grant()
    fixture.grant(path=f"{CRATE_DIR}/rust-toolchain.toml")

    code, output, _ = fixture.configure(
        "--grant-id", manifest_grant,
        profile="cargo-creusot",
    )

    assert code == 2
    assert json.loads(output)["error"]["code"] == "conflicting-creusot-std-version"
    assert fixture.manifest.read_bytes() == before
    assert _profile_events(fixture) == []


def test_kani_profile_adds_only_cfg_and_pinned_toolchain(standalone_workspace):
    fixture = standalone_workspace
    fixture.protect_build_files()
    fixture.declare_toolchain("kani", KANI_ENTRY)
    before = fixture.manifest.read_text()
    manifest_grant = fixture.grant()
    fixture.grant(path=f"{CRATE_DIR}/rust-toolchain.toml")

    code, output, err = fixture.configure("--grant-id", manifest_grant, profile="cargo-kani")

    assert code == 0, output + err
    record = json.loads(output)
    assert not list(make_validator(_profile_schema()).iter_errors(record))
    parsed = tomllib.loads(fixture.manifest.read_text())
    assert "creusot-std" not in parsed["dependencies"]
    assert "vstd" not in parsed["dependencies"]
    assert parsed["lints"]["rust"]["unexpected_cfgs"]["check-cfg"] == ["cfg(kani)"]
    assert "creusot-std" not in before
    toolchain = tomllib.loads((fixture.crate / "rust-toolchain.toml").read_text())
    assert toolchain == {"toolchain": {"channel": "nightly-2026-08-21"}}
    assert not (fixture.crate / ".cargo/config.toml").exists()
    assert record["profile"] == "cargo-kani"
    assert record["matrix_entry"] == KANI_ENTRY
    assert record["rust_toolchain"] == "nightly-2026-08-21"
    assert record["validation"]["kani_version"] == "cargo kani --version passed"
    assert record["validation"]["verifier_identity"] == {
        "source": "path",
        "executable": str((fixture.bin_dir / "cargo-kani").resolve()),
        "command": "cargo kani --version",
        "reported_version": "0.68.0",
        "matrix_version": "0.68.0",
        "result": "match",
    }


def test_grant_authorized_lockfile_change_is_kept(standalone_workspace):
    fixture = standalone_workspace
    fixture.protect_build_files()
    fixture.declare_toolchain("kani", KANI_ENTRY)
    manifest_grant = fixture.grant()
    fixture.grant(path=f"{CRATE_DIR}/rust-toolchain.toml")
    lock_grant = fixture.grant(path=f"{CRATE_DIR}/Cargo.lock")

    code, output, err = fixture.configure("--grant-id", manifest_grant, profile="cargo-kani")

    assert code == 0, output + err
    record = json.loads(output)
    assert fixture.lock.read_text() == "# changed by fake cargo\n"
    assert record["cargo_lock_hashes"]["result"] == "updated"
    assert record["validation"]["cargo_lock_validated"] == (
        "cargo check --locked --offline passed"
    )
    lock_rows = [item for item in record["build_files"] if item["role"] == "cargo-lock"]
    assert lock_rows[0]["grant_id"] == lock_grant


def _kani_fixture_without_lock_grant(fixture):
    fixture.protect_build_files()
    fixture.declare_toolchain("kani", KANI_ENTRY)
    manifest_grant = fixture.grant()
    fixture.grant(path=f"{CRATE_DIR}/rust-toolchain.toml")
    return manifest_grant


def test_absent_lock_without_grant_is_refused_and_rolled_back(standalone_workspace):
    fixture = standalone_workspace
    manifest_grant = _kani_fixture_without_lock_grant(fixture)
    manifest_before = fixture.manifest.read_bytes()
    fixture.lock.unlink()

    code, output, _ = fixture.configure("--grant-id", manifest_grant, profile="cargo-kani")

    assert code == 2
    error = json.loads(output)["error"]
    assert error["code"] == "cargo-lock-unauthorized-change"
    assert f"{CRATE_DIR}/Cargo.lock" in error["message"]
    assert any(
        "authorize-write" in item and f"{CRATE_DIR}/Cargo.lock" in item
        for item in error["required_inputs"]
    )
    assert not fixture.lock.exists()
    assert fixture.manifest.read_bytes() == manifest_before
    assert not (fixture.crate / "rust-toolchain.toml").exists()
    assert _profile_events(fixture) == []


def test_stale_lock_without_grant_is_refused_and_rolled_back(standalone_workspace):
    fixture = standalone_workspace
    manifest_grant = _kani_fixture_without_lock_grant(fixture)
    manifest_before = fixture.manifest.read_bytes()
    fixture.lock.write_text("# stale lock that predates the profile dependency\n")

    code, output, _ = fixture.configure("--grant-id", manifest_grant, profile="cargo-kani")

    assert code == 2
    error = json.loads(output)["error"]
    assert error["code"] == "cargo-lock-unauthorized-change"
    assert "does not satisfy `cargo check --locked --offline`" in error["message"]
    assert fixture.lock.read_text() == "# stale lock that predates the profile dependency\n"
    assert fixture.manifest.read_bytes() == manifest_before
    assert not (fixture.crate / "rust-toolchain.toml").exists()
    assert _profile_events(fixture) == []


def test_absent_lock_with_grant_is_created_and_validated(standalone_workspace):
    fixture = standalone_workspace
    manifest_grant = _kani_fixture_without_lock_grant(fixture)
    lock_grant = fixture.grant(path=f"{CRATE_DIR}/Cargo.lock")
    fixture.lock.unlink()

    code, output, err = fixture.configure("--grant-id", manifest_grant, profile="cargo-kani")

    assert code == 0, output + err
    record = json.loads(output)
    assert fixture.lock.read_text() == "# changed by fake cargo\n"
    assert record["cargo_lock_hashes"]["result"] == "updated"
    assert record["validation"]["cargo_lock_validated"] == (
        "cargo check --locked --offline passed"
    )
    lock_rows = [item for item in record["build_files"] if item["role"] == "cargo-lock"]
    assert lock_rows[0]["grant_id"] == lock_grant


def test_stale_lock_with_grant_is_replaced_and_validated(standalone_workspace):
    fixture = standalone_workspace
    manifest_grant = _kani_fixture_without_lock_grant(fixture)
    lock_grant = fixture.grant(path=f"{CRATE_DIR}/Cargo.lock")
    fixture.lock.write_text("# stale lock that predates the profile dependency\n")

    code, output, err = fixture.configure("--grant-id", manifest_grant, profile="cargo-kani")

    assert code == 0, output + err
    record = json.loads(output)
    assert fixture.lock.read_text() == "# changed by fake cargo\n"
    assert record["cargo_lock_hashes"]["result"] == "updated"
    assert record["validation"]["cargo_lock_validated"] == (
        "cargo check --locked --offline passed"
    )
    lock_rows = [item for item in record["build_files"] if item["role"] == "cargo-lock"]
    assert lock_rows[0]["grant_id"] == lock_grant


def _trace(fixture) -> Path:
    return fixture.workspace / "lock-writes.log"


def _assert_no_lock_write(trace: Path) -> None:
    assert not trace.exists() or trace.read_text() == ""


def test_absent_lock_without_grant_never_writes_during_execution(standalone_workspace):
    fixture = standalone_workspace
    manifest_grant = _kani_fixture_without_lock_grant(fixture)
    fixture.lock.unlink()
    trace = _trace(fixture)

    code, output, _ = fixture.configure(
        "--grant-id", manifest_grant,
        profile="cargo-kani",
        env={"LIGATURE_FAKE_CARGO_TRACE": str(trace)},
    )

    assert code == 2
    assert json.loads(output)["error"]["code"] == "cargo-lock-unauthorized-change"
    assert not fixture.lock.exists()
    _assert_no_lock_write(trace)


def test_stale_lock_without_grant_never_writes_during_execution(standalone_workspace):
    fixture = standalone_workspace
    manifest_grant = _kani_fixture_without_lock_grant(fixture)
    fixture.lock.write_text("# stale lock that predates the profile dependency\n")
    trace = _trace(fixture)

    code, output, _ = fixture.configure(
        "--grant-id", manifest_grant,
        profile="cargo-kani",
        env={"LIGATURE_FAKE_CARGO_TRACE": str(trace)},
    )

    assert code == 2
    assert json.loads(output)["error"]["code"] == "cargo-lock-unauthorized-change"
    assert fixture.lock.read_text() == "# stale lock that predates the profile dependency\n"
    _assert_no_lock_write(trace)


def test_locked_failure_rollback_never_rewrites_an_unchanged_lock(standalone_workspace):
    fixture = standalone_workspace
    manifest_grant = _kani_fixture_without_lock_grant(fixture)
    lock_before = fixture.lock.read_bytes()
    (fixture.crate / "FAIL_CHECK").touch()
    trace = _trace(fixture)

    code, output, _ = fixture.configure(
        "--grant-id", manifest_grant,
        profile="cargo-kani",
        env={"LIGATURE_FAKE_CARGO_TRACE": str(trace)},
    )

    assert code == 2
    assert json.loads(output)["error"]["code"] == "validation-failed"
    assert fixture.lock.read_bytes() == lock_before
    _assert_no_lock_write(trace)


def test_authorized_lock_update_is_written_during_execution(standalone_workspace):
    fixture = standalone_workspace
    manifest_grant = _kani_fixture_without_lock_grant(fixture)
    fixture.grant(path=f"{CRATE_DIR}/Cargo.lock")
    fixture.lock.write_text("# stale lock that predates the profile dependency\n")
    trace = _trace(fixture)

    code, output, err = fixture.configure(
        "--grant-id", manifest_grant,
        profile="cargo-kani",
        env={"LIGATURE_FAKE_CARGO_TRACE": str(trace)},
    )

    assert code == 0, output + err
    assert trace.is_file()
    assert str(fixture.lock) in trace.read_text()


def test_replayed_lock_grant_refuses_before_any_lock_write(standalone_workspace):
    fixture = standalone_workspace
    manifest_grant = _kani_fixture_without_lock_grant(fixture)
    code, out, err = fixture.run(
        "authorize-write", "--issue", str(ISSUE), "--path", f"{CRATE_DIR}/Cargo.lock",
        "--op", "write", "--issuer", "reviewer", "--ttl", "3600", "--one-shot", "--json",
    )
    assert code == 0, err
    lock_grant = json.loads(out)["grant_id"]
    fixture.lock.write_text("# stale lock that predates the profile dependency\n")
    code, output, err = fixture.configure("--grant-id", manifest_grant, profile="cargo-kani")
    assert code == 0, output + err
    first_record = json.loads(output)
    lock_rows = [item for item in first_record["build_files"] if item["role"] == "cargo-lock"]
    assert lock_rows[0]["grant_id"] == lock_grant

    fixture.lock.write_text("# stale again after the grant was spent\n")
    trace = _trace(fixture)
    code, output, _ = fixture.configure(
        "--grant-id", manifest_grant,
        profile="cargo-kani",
        env={"LIGATURE_FAKE_CARGO_TRACE": str(trace)},
    )

    assert code == 2
    assert json.loads(output)["error"]["code"] == "grant-replayed"
    assert fixture.lock.read_text() == "# stale again after the grant was spent\n"
    _assert_no_lock_write(trace)


def test_lock_outside_the_write_set_is_reported_without_a_write(standalone_workspace):
    fixture = standalone_workspace
    fixture.declare_toolchain("kani", KANI_ENTRY)
    descriptor = json.loads(fixture.descriptor_path.read_text())
    descriptor["write_set"]["protected_roots"].append("rust/*/rust-toolchain.toml")
    fixture.descriptor_path.write_text(json.dumps(descriptor, indent=2) + "\n")
    manifest_grant = fixture.grant()
    fixture.grant(path=f"{CRATE_DIR}/rust-toolchain.toml")
    fixture.lock.write_text("# stale lock that predates the profile dependency\n")
    trace = _trace(fixture)

    code, output, _ = fixture.configure(
        "--grant-id", manifest_grant,
        profile="cargo-kani",
        env={"LIGATURE_FAKE_CARGO_TRACE": str(trace)},
    )

    assert code == 2
    error = json.loads(output)["error"]
    assert error["code"] == "cargo-lock-not-in-write-set"
    assert "allowed_roots" in " ".join(error["required_inputs"])
    assert fixture.lock.read_text() == "# stale lock that predates the profile dependency\n"
    _assert_no_lock_write(trace)


def test_spent_lock_grant_still_allows_an_unchanged_rerun(standalone_workspace):
    fixture = standalone_workspace
    manifest_grant = _kani_fixture_without_lock_grant(fixture)
    code, _out, err = fixture.run(
        "authorize-write", "--issue", str(ISSUE), "--path", f"{CRATE_DIR}/Cargo.lock",
        "--op", "write", "--issuer", "reviewer", "--ttl", "3600", "--one-shot", "--json",
    )
    assert code == 0, err
    fixture.lock.write_text("# stale lock that predates the profile dependency\n")
    code, output, err = fixture.configure("--grant-id", manifest_grant, profile="cargo-kani")
    assert code == 0, output + err
    lock_after_first = fixture.lock.read_bytes()

    trace = _trace(fixture)
    code, output, err = fixture.configure(
        "--grant-id", manifest_grant,
        profile="cargo-kani",
        env={"LIGATURE_FAKE_CARGO_TRACE": str(trace)},
    )

    assert code == 0, output + err
    record = json.loads(output)
    assert record["cargo_lock_hashes"]["result"] == "preserved"
    assert fixture.lock.read_bytes() == lock_after_first
    _assert_no_lock_write(trace)


def test_verifier_profile_without_a_descriptor_selection_refuses(standalone_workspace):
    fixture = standalone_workspace
    fixture.protect_build_files()
    before = fixture.manifest.read_bytes()
    fixture.grant()

    code, output, _ = fixture.configure(profile="cargo-kani")

    assert code == 2
    assert json.loads(output)["error"]["code"] == "missing-toolchain-selection"
    assert fixture.manifest.read_bytes() == before
    assert not (fixture.crate / "rust-toolchain.toml").exists()


def test_configured_profile_detects_build_file_and_selection_drift(standalone_workspace):
    fixture = standalone_workspace
    fixture.protect_build_files()
    fixture.declare_toolchain("kani", KANI_ENTRY)
    grant = fixture.grant()
    fixture.grant(path=f"{CRATE_DIR}/rust-toolchain.toml")
    code, output, err = fixture.configure("--grant-id", grant, profile="cargo-kani")
    assert code == 0, output + err
    descriptor = load_project_descriptor(fixture.descriptor_path)
    assert configure_crate_profile.profile_build_file_errors(fixture.workspace, descriptor) == []

    (fixture.crate / "rust-toolchain.toml").write_text('[toolchain]\nchannel = "1.94.0"\n')

    errors = configure_crate_profile.profile_build_file_errors(fixture.workspace, descriptor)
    assert any("rust-toolchain.toml no longer matches" in error for error in errors)


def _protect_shared_build_files(fixture):
    """Protect the Cargo-workspace-root files two member crates share."""
    fixture.protect_build_files()
    descriptor = json.loads(fixture.descriptor_path.read_text())
    protected = descriptor["write_set"]["protected_roots"]
    for pattern in ("rust-toolchain.toml", "Cargo.lock"):
        if pattern not in protected:
            protected.append(pattern)
    fixture.descriptor_path.write_text(json.dumps(descriptor, indent=2) + "\n")


def _configure_kani(fixture, *, crate, manifest_rel):
    grant = fixture.grant(path=manifest_rel)
    code, output, err = fixture.configure("--grant-id", grant, crate=crate, profile="cargo-kani")
    assert code == 0, output + err
    return json.loads(output)


def _configure_shared_kani_workspace(fixture):
    """Configure both member crates in one Cargo workspace with Kani.

    The first event writes the shared root ``rust-toolchain.toml`` and
    ``Cargo.lock``; the second sees the toolchain unchanged and rewrites the
    lock only when the caller changes the fake cargo output beforehand.
    """
    _protect_shared_build_files(fixture)
    fixture.declare_toolchain("kani", KANI_ENTRY)
    fixture.grant(path="rust-toolchain.toml")
    fixture.grant(path="Cargo.lock")
    first = _configure_kani(fixture, crate="demo-core", manifest_rel=MANIFEST_REL)

    cargo = fixture.bin_dir / "cargo"
    cargo.write_text(cargo.read_text().replace("# changed by fake cargo", "# later lock"))
    fixture.grant(path="Cargo.lock", ttl=1800)
    second = _configure_kani(fixture, crate="sibling", manifest_rel="rust/sibling/Cargo.toml")
    return first, second


def test_shared_workspace_build_files_reconcile_by_path_across_crates(workspace):
    fixture = workspace
    first, second = _configure_shared_kani_workspace(fixture)
    descriptor = load_project_descriptor(fixture.descriptor_path)

    first_lock = next(item for item in first["build_files"] if item["path"] == "Cargo.lock")
    second_lock = next(item for item in second["build_files"] if item["path"] == "Cargo.lock")
    assert first_lock["after_hash"] != second_lock["after_hash"]
    assert fixture.lock.read_text() == "# later lock\n"

    assert configure_crate_profile.profile_build_file_errors(fixture.workspace, descriptor) == []


def test_shared_workspace_tampering_is_still_unaudited_drift(workspace):
    fixture = workspace
    _configure_shared_kani_workspace(fixture)
    descriptor = load_project_descriptor(fixture.descriptor_path)
    fixture.lock.write_text("# tampered after both audited profiles\n")

    errors = configure_crate_profile.profile_build_file_errors(fixture.workspace, descriptor)

    assert any("Cargo.lock no longer matches the audited profile" in error for error in errors)


def test_later_unchanged_reconfiguration_does_not_bless_a_tampered_shared_lock(workspace):
    fixture = workspace
    _configure_shared_kani_workspace(fixture)
    descriptor = load_project_descriptor(fixture.descriptor_path)
    tampered = b"# tampered before a successful reconfiguration\nversion = 4\n"
    fixture.lock.write_bytes(tampered)

    # A new issue has no lock grant, so Cargo must run --locked and the rerun
    # observes the tampered bytes without writing them.
    grant = fixture.grant(issue=ISSUE + 1, path=MANIFEST_REL)
    code, output, err = fixture.configure(
        "--grant-id", grant, issue=ISSUE + 1, crate="demo-core", profile="cargo-kani"
    )
    assert code == 0, output + err
    record = json.loads(output)
    lock_item = next(item for item in record["build_files"] if item["path"] == "Cargo.lock")
    assert lock_item["result"] == "preserved"
    assert lock_item["after_hash"] == "sha256:" + hashlib.sha256(tampered).hexdigest()

    errors = configure_crate_profile.profile_build_file_errors(fixture.workspace, descriptor)

    assert any("Cargo.lock no longer matches the audited profile" in error for error in errors)


def test_unchanged_shared_reconfiguration_keeps_the_authorized_baseline(workspace):
    fixture = workspace
    _configure_shared_kani_workspace(fixture)
    descriptor = load_project_descriptor(fixture.descriptor_path)
    audited_lock = fixture.lock.read_bytes()

    grant = fixture.grant(issue=ISSUE + 1, path=MANIFEST_REL)
    code, output, err = fixture.configure(
        "--grant-id", grant, issue=ISSUE + 1, crate="demo-core", profile="cargo-kani"
    )
    assert code == 0, output + err
    record = json.loads(output)
    lock_item = next(item for item in record["build_files"] if item["path"] == "Cargo.lock")
    assert lock_item["result"] == "preserved"
    assert fixture.lock.read_bytes() == audited_lock

    assert configure_crate_profile.profile_build_file_errors(fixture.workspace, descriptor) == []


def test_authorized_shared_lock_update_after_tampering_is_a_new_baseline(workspace):
    fixture = workspace
    _configure_shared_kani_workspace(fixture)
    descriptor = load_project_descriptor(fixture.descriptor_path)
    fixture.lock.write_bytes(b"# tampered before an authorized repair\n")
    cargo = fixture.bin_dir / "cargo"
    cargo.write_text(cargo.read_text().replace("# later lock", "# repaired lock"))

    grant = fixture.grant(issue=ISSUE + 1, path=MANIFEST_REL)
    lock_grant = fixture.grant(issue=ISSUE + 1, path="Cargo.lock", ttl=1800)
    code, output, err = fixture.configure(
        "--grant-id", grant, issue=ISSUE + 1, crate="demo-core", profile="cargo-kani"
    )
    assert code == 0, output + err
    record = json.loads(output)
    lock_item = next(item for item in record["build_files"] if item["path"] == "Cargo.lock")
    assert lock_item["result"] == "updated"
    assert lock_item["grant_id"] == lock_grant
    assert fixture.lock.read_text() == "# repaired lock\n"

    assert configure_crate_profile.profile_build_file_errors(fixture.workspace, descriptor) == []


def test_later_unchanged_event_cannot_supersede_shared_build_file_audit(workspace):
    fixture = workspace
    _configure_shared_kani_workspace(fixture)
    descriptor = load_project_descriptor(fixture.descriptor_path)
    tampered = b"# forged later unchanged lock observation\n"
    fixture.lock.write_bytes(tampered)
    tampered_hash = "sha256:" + hashlib.sha256(tampered).hexdigest()

    forged = json.loads(json.dumps(events(fixture.ledger)[-1]))
    for item in forged["build_files"]:
        if item["path"] == "Cargo.lock":
            item["before_hash"] = tampered_hash
            item["after_hash"] = tampered_hash
            item["result"] = "preserved"
            item.pop("grant_id", None)
    forged["result"] = "unchanged"
    # Same recorded_at as its source is fine: the appended ledger position is
    # the same-second tie-break that makes this the later observation.
    with fixture.ledger.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(forged, sort_keys=True, separators=(",", ":")) + "\n")

    errors = configure_crate_profile.profile_build_file_errors(fixture.workspace, descriptor)

    assert any("Cargo.lock no longer matches the audited profile" in error for error in errors)
    assert not any("update is not authorized" in error for error in errors)


def test_unauthorized_later_event_cannot_supersede_shared_build_file_audit(workspace):
    fixture = workspace
    _configure_shared_kani_workspace(fixture)
    descriptor = load_project_descriptor(fixture.descriptor_path)
    tampered = b"# forged later lock update\n"
    fixture.lock.write_bytes(tampered)

    forged = json.loads(json.dumps(events(fixture.ledger)[-1]))
    for item in forged["build_files"]:
        if item["path"] == "Cargo.lock":
            item["before_hash"] = item["after_hash"]
            item["after_hash"] = "sha256:" + hashlib.sha256(tampered).hexdigest()
            item["result"] = "updated"
            item.pop("grant_id", None)
    forged["result"] = "updated"
    forged["recorded_at"] = "2030-01-01T00:00:00Z"
    with fixture.ledger.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(forged, sort_keys=True, separators=(",", ":")) + "\n")

    errors = configure_crate_profile.profile_build_file_errors(fixture.workspace, descriptor)

    assert any(
        "build file Cargo.lock update is not authorized" in error
        and "records no grant id" in error
        for error in errors
    )
    assert any("Cargo.lock no longer matches the audited profile" in error for error in errors)


def test_shared_build_files_do_not_mask_incompatible_selection(workspace):
    fixture = workspace
    _configure_shared_kani_workspace(fixture)
    fixture.declare_toolchain("creusot", CREUSOT_ENTRY)
    descriptor = load_project_descriptor(fixture.descriptor_path)

    errors = configure_crate_profile.profile_build_file_errors(fixture.workspace, descriptor)

    assert len([error for error in errors if "selection no longer resolves" in error]) == 2
    assert not any("Cargo.lock no longer matches" in error for error in errors)


def test_independent_workspaces_do_not_reconcile_each_others_build_files():
    first, second = CrateProfileFixture(), CrateProfileFixture()
    try:
        for fixture in (first, second):
            fixture.setup(standalone=True)
            fixture.protect_build_files()
            fixture.declare_toolchain("kani", KANI_ENTRY)
            first_grant = fixture.grant()
            fixture.grant(path=f"{CRATE_DIR}/rust-toolchain.toml")
            fixture.grant(path=f"{CRATE_DIR}/Cargo.lock")
            code, output, err = fixture.configure("--grant-id", first_grant, profile="cargo-kani")
            assert code == 0, output + err

        second.lock.write_text("# tampered in the independent workspace\n")

        first_errors = configure_crate_profile.profile_build_file_errors(
            first.workspace, load_project_descriptor(first.descriptor_path)
        )
        second_errors = configure_crate_profile.profile_build_file_errors(
            second.workspace, load_project_descriptor(second.descriptor_path)
        )

        assert first_errors == []
        assert any("Cargo.lock no longer matches the audited profile" in error for error in second_errors)
    finally:
        for fixture in (first, second):
            fixture.teardown()


def test_legacy_verus_manifest_audit_still_detects_drift(workspace):
    fixture = workspace
    grant = fixture.grant()
    code, output, err = fixture.configure("--grant-id", grant)
    assert code == 0, output + err
    descriptor = load_project_descriptor(fixture.descriptor_path)

    assert configure_crate_profile.profile_build_file_errors(fixture.workspace, descriptor) == []

    fixture.manifest.write_text(fixture.manifest.read_text() + "\n# unaudited\n")
    errors = configure_crate_profile.profile_build_file_errors(fixture.workspace, descriptor)

    assert any(
        "rust/demo-core/Cargo.toml no longer matches its cargo-verus audit event" in error
        for error in errors
    )


def test_creusot_profile_refuses_an_unapproved_toolchain_channel_repin(standalone_workspace):
    fixture = standalone_workspace
    fixture.protect_build_files()
    fixture.declare_toolchain("creusot", CREUSOT_ENTRY)
    (fixture.crate / "rust-toolchain.toml").write_text(
        '[toolchain]\nchannel = "nightly-2026-01-01"\n'
    )
    before = fixture.manifest.read_bytes()
    fixture.grant()
    fixture.grant(path=f"{CRATE_DIR}/rust-toolchain.toml")

    code, output, _ = fixture.configure(profile="cargo-creusot")

    assert code == 2
    assert json.loads(output)["error"]["code"] == "conflicting-rust-toolchain"
    assert fixture.manifest.read_bytes() == before
    assert "nightly-2026-01-01" in (fixture.crate / "rust-toolchain.toml").read_text()


def _profile_events(fixture):
    return [
        event for event in events(fixture.ledger)
        if event.get("event") == "crate-profile-configuration"
    ]


def test_kani_profile_refuses_a_mismatched_installed_version_and_rolls_back(standalone_workspace):
    fixture = standalone_workspace
    fixture.protect_build_files()
    fixture.declare_toolchain("kani", KANI_ENTRY)
    manifest_before = fixture.manifest.read_bytes()
    lock_before = fixture.lock.read_bytes()
    manifest_grant = fixture.grant()
    fixture.grant(path=f"{CRATE_DIR}/rust-toolchain.toml")
    fixture.set_version_output("cargo-kani", "cargo-kani 9.9.9\n")

    code, output, _ = fixture.configure("--grant-id", manifest_grant, profile="cargo-kani")

    assert code == 2
    error = json.loads(output)["error"]
    assert error["code"] == "verifier-version-mismatch"
    assert "9.9.9" in error["message"] and "0.68.0" in error["message"]
    assert fixture.manifest.read_bytes() == manifest_before
    assert fixture.lock.read_bytes() == lock_before
    assert not (fixture.crate / "rust-toolchain.toml").exists()
    assert _profile_events(fixture) == []


def test_kani_profile_refuses_a_version_probe_with_no_observed_version(standalone_workspace):
    fixture = standalone_workspace
    fixture.protect_build_files()
    fixture.declare_toolchain("kani", KANI_ENTRY)
    manifest_before = fixture.manifest.read_bytes()
    manifest_grant = fixture.grant()
    fixture.grant(path=f"{CRATE_DIR}/rust-toolchain.toml")
    fixture.set_version_output("cargo-kani", "not a version line\n")

    code, output, _ = fixture.configure("--grant-id", manifest_grant, profile="cargo-kani")

    assert code == 2
    assert json.loads(output)["error"]["code"] == "kani-version-unavailable"
    assert fixture.manifest.read_bytes() == manifest_before
    assert not (fixture.crate / "rust-toolchain.toml").exists()
    assert _profile_events(fixture) == []


def test_creusot_profile_refuses_a_mismatched_installed_version_and_rolls_back(standalone_workspace):
    fixture = standalone_workspace
    fixture.protect_build_files()
    fixture.declare_toolchain("creusot", CREUSOT_ENTRY)
    std_dir = fixture.workspace / "creusot-std-source"
    std_dir.mkdir()
    manifest_before = fixture.manifest.read_bytes()
    manifest_grant = fixture.grant()
    fixture.grant(path=f"{CRATE_DIR}/rust-toolchain.toml")
    fixture.grant(path=f"{CRATE_DIR}/.cargo/config.toml")
    fixture.set_version_output(
        "cargo-creusot",
        "cargo-creusot 9.9.9\nRust toolchain nightly-2026-10-26\n",
    )

    code, output, _ = fixture.configure(
        "--grant-id", manifest_grant,
        "--creusot-std-path", str(std_dir),
        profile="cargo-creusot",
    )

    assert code == 2
    error = json.loads(output)["error"]
    assert error["code"] == "verifier-version-mismatch"
    assert "9.9.9" in error["message"] and "0.16.0" in error["message"]
    assert fixture.manifest.read_bytes() == manifest_before
    assert not (fixture.crate / "rust-toolchain.toml").exists()
    assert not (fixture.crate / ".cargo/config.toml").exists()
    assert _profile_events(fixture) == []


def test_creusot_profile_refuses_a_mismatched_installed_rust_toolchain(standalone_workspace):
    fixture = standalone_workspace
    fixture.protect_build_files()
    fixture.declare_toolchain("creusot", CREUSOT_ENTRY)
    std_dir = fixture.workspace / "creusot-std-source"
    std_dir.mkdir()
    manifest_before = fixture.manifest.read_bytes()
    manifest_grant = fixture.grant()
    fixture.grant(path=f"{CRATE_DIR}/rust-toolchain.toml")
    fixture.grant(path=f"{CRATE_DIR}/.cargo/config.toml")
    fixture.set_version_output(
        "cargo-creusot",
        "cargo-creusot 0.16.0\nRust toolchain nightly-2026-01-01\n",
    )

    code, output, _ = fixture.configure(
        "--grant-id", manifest_grant,
        "--creusot-std-path", str(std_dir),
        profile="cargo-creusot",
    )

    assert code == 2
    error = json.loads(output)["error"]
    assert error["code"] == "verifier-version-mismatch"
    assert "nightly-2026-01-01" in error["message"]
    assert fixture.manifest.read_bytes() == manifest_before
    assert not (fixture.crate / "rust-toolchain.toml").exists()
    assert not (fixture.crate / ".cargo/config.toml").exists()
    assert _profile_events(fixture) == []


def test_verifier_identity_falls_back_to_the_selected_matrix_wrapper(tmp_path, monkeypatch):
    wrapper = tmp_path / "wrapper"
    wrapper_bin = wrapper / "bin"
    wrapper_bin.mkdir(parents=True)
    executable = wrapper_bin / "cargo-creusot"
    executable.write_text(
        "#!/usr/bin/env python3\n"
        "import sys\n"
        "if sys.argv[1:] != ['creusot', 'version']:\n"
        "    sys.exit(2)\n"
        "print('cargo-creusot 0.16.0')\n"
        "print('Rust toolchain nightly-2026-10-26')\n"
    )
    executable.chmod(0o755)
    entry = {
        "id": "synthetic-creusot-entry",
        "toolchain": {
            "primary": {"name": "cargo-creusot", "version": "0.16.0"},
            "rust": {"toolchain": "nightly-2026-10-26"},
        },
        "nix": {"store": {"wrapper": {"path": str(wrapper)}}},
    }
    monkeypatch.setattr(configure_crate_profile.shutil, "which", lambda name: None)

    identity = configure_crate_profile._verifier_identity(
        configure_crate_profile.PROFILE_CREUSOT, entry, tmp_path
    )

    assert identity["source"] == "matrix-wrapper"
    assert identity["executable"] == str(executable.resolve())
    assert identity["reported_version"] == "0.16.0"
    assert identity["result"] == "match"


def test_verifier_identity_reports_an_unavailable_kani_executable(tmp_path, monkeypatch):
    monkeypatch.setattr(configure_crate_profile.shutil, "which", lambda name: None)
    entry = {
        "id": "synthetic-kani-entry",
        "toolchain": {"primary": {"name": "cargo-kani", "version": "0.68.0"}},
    }

    with pytest.raises(configure_crate_profile.CrateProfileError) as caught:
        configure_crate_profile._verifier_identity(
            configure_crate_profile.PROFILE_KANI, entry, tmp_path
        )

    assert caught.value.code == "kani-version-unavailable"
    assert "cannot discover" in str(caught.value)


REAL_KANI_ENTRY = "kani-0.68.0-cbmc-6.11.0-rust-nightly-2026-08-21-x86_64-linux"


class LockWriteObserver:
    """Watch a lockfile's identity while Cargo runs, not just at the end.

    A restore after validation would be invisible in the final bytes but not
    here: any create, replace or in-place rewrite changes the inode, mtime or
    size observed by the polling thread.
    """

    def __init__(self, path: Path, interval: float = 0.001):
        self.path = path
        self.interval = interval
        self.writes: list[tuple[int, int, int] | None] = []
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._signature = self._signature_of()

    def _signature_of(self) -> tuple[int, int, int] | None:
        try:
            status = self.path.stat()
        except FileNotFoundError:
            return None
        return (status.st_ino, status.st_mtime_ns, status.st_size)

    def _poll(self) -> None:
        while not self._stop.is_set():
            signature = self._signature_of()
            if signature != self._signature:
                self.writes.append(signature)
                self._signature = signature
            self._stop.wait(self.interval)

    def __enter__(self):
        self._thread = threading.Thread(target=self._poll, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc_info):
        self._stop.set()
        if self._thread is not None:
            self._thread.join()
        self.writes.extend(
            change for change in [self._signature_of()] if change != self._signature
        )
        return False


class RealCargoFixture:
    """Disposable workspace whose Cargo commands are the real toolchain.

    Only the Kani identity probe and the descriptor's matrix channel are
    synthetic; ``cargo metadata``/``check``/``test`` and the final
    ``cargo check --locked --offline`` are the installed Cargo.  This keeps the
    regression deterministic and offline while still proving the retained
    lockfile against real lock semantics.
    """

    ISSUE = 215

    def __init__(self, root: Path):
        self.workspace = root
        self.descriptor_path = root / "project-descriptor.json"
        self.crate = root / "rust/demo-core"
        self.manifest = self.crate / "Cargo.toml"
        self.lock_path = self.crate / "Cargo.lock"
        self.bin_dir = root / "fake-bin"

    def setup(self):
        code, _, err = self.cli("init", "--mode", "port", "--name", "real-lock")
        assert code == 0, err
        descriptor = json.loads(self.descriptor_path.read_text())
        descriptor["crates"] = [
            {
                "crate_dir": "rust/demo-core",
                "contracts_crate": "contracts",
                "specs_search_root": "rust",
            }
        ]
        descriptor["write_set"] = {
            "allowed_roots": ["rust/*/src/"],
            "protected_roots": [
                "rust/*/Cargo.toml",
                "rust/*/rust-toolchain.toml",
                "rust/*/Cargo.lock",
            ],
        }
        descriptor["toolchains"] = [
            {
                "project_root": ".",
                "verifier": "kani",
                "matrix_entry": REAL_KANI_ENTRY,
            }
        ]
        self.descriptor_path.write_text(json.dumps(descriptor, indent=2) + "\n")
        self.crate.mkdir(parents=True)
        (self.crate / "src").mkdir()
        self.manifest.write_text(
            "[package]\n"
            'name = "demo-core"\n'
            'version = "0.1.0"\n'
            'edition = "2021"\n'
        )
        (self.crate / "src/lib.rs").write_text("pub fn answer() -> u32 { 42 }\n")
        self.bin_dir.mkdir()
        kani = self.bin_dir / "cargo-kani"
        kani.write_text("#!/usr/bin/env python3\nprint('cargo-kani 0.68.0')\n")
        kani.chmod(0o755)
        generated = self.run_cargo("generate-lockfile", "--offline")
        assert generated.returncode == 0, generated.stderr
        assert self.lock_path.is_file()

    def _environment(self):
        env = dict(os.environ)
        env["PATH"] = f"{self.bin_dir}{os.pathsep}{env.get('PATH', '')}"
        return env

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, {"PATH": self._environment()["PATH"]}):
            with redirect_stdout(out), redirect_stderr(err):
                code = pipeline.main(
                    [
                        "--workspace", str(self.workspace),
                        "--descriptor", str(self.descriptor_path),
                        *args,
                    ]
                )
        return code, out.getvalue(), err.getvalue()

    def run_cargo(self, *args):
        return subprocess.run(
            ["cargo", *args],
            cwd=self.crate,
            capture_output=True,
            text=True,
            env=self._environment(),
        )

    def grant(self, path):
        code, out, err = self.cli(
            "authorize-write", "--issue", str(self.ISSUE), "--path", path,
            "--op", "write", "--issuer", "reviewer", "--ttl", "3600", "--json",
        )
        assert code == 0, err
        return json.loads(out)["grant_id"]

    def grant_build_files(self):
        self.grant("rust/demo-core/Cargo.toml")
        self.grant("rust/demo-core/rust-toolchain.toml")

    def configure(self, *args):
        return self.cli(
            "configure-crate", "--issue", str(self.ISSUE), "--crate", "demo-core",
            "--profile", "cargo-kani", *args, "--json",
        )


@pytest.fixture
def real_cargo_workspace(tmp_path, monkeypatch):
    if shutil.which("cargo") is None:
        pytest.skip("real cargo is not available")
    fixture = RealCargoFixture(tmp_path)
    fixture.setup()
    entry = {
        "id": REAL_KANI_ENTRY,
        "verifier": "kani",
        "toolchain": {
            "primary": {"name": "cargo-kani", "version": "0.68.0"},
            "rust": {"toolchain": "stable"},
        },
    }
    monkeypatch.setattr(
        configure_crate_profile.toolchain_selection,
        "resolve_entry",
        lambda *args, **kwargs: (entry, {}),
    )
    return fixture


def test_real_cargo_refuses_an_absent_lock_without_a_grant(real_cargo_workspace):
    fixture = real_cargo_workspace
    manifest_before = fixture.manifest.read_bytes()
    fixture.lock_path.unlink()
    fixture.grant_build_files()

    observer = LockWriteObserver(fixture.lock_path)
    with observer:
        code, output, _ = fixture.configure()

    assert code == 2
    error = json.loads(output)["error"]
    assert error["code"] == "cargo-lock-unauthorized-change"
    assert "rust/demo-core/Cargo.lock" in " ".join(error["required_inputs"])
    assert not fixture.lock_path.exists()
    assert fixture.manifest.read_bytes() == manifest_before
    assert not (fixture.crate / "rust-toolchain.toml").exists()
    assert observer.writes == []


def test_real_cargo_keeps_and_validates_an_authorized_absent_lock(real_cargo_workspace):
    fixture = real_cargo_workspace
    fixture.lock_path.unlink()
    fixture.grant_build_files()
    lock_grant = fixture.grant("rust/demo-core/Cargo.lock")

    observer = LockWriteObserver(fixture.lock_path)
    with observer:
        code, output, err = fixture.configure()

    assert code == 0, output + err
    assert observer.writes
    record = json.loads(output)
    assert fixture.lock_path.is_file()
    assert record["cargo_lock_hashes"]["result"] == "updated"
    assert record["validation"]["cargo_lock_validated"] == "cargo check --locked --offline passed"
    lock_rows = [item for item in record["build_files"] if item["role"] == "cargo-lock"]
    assert lock_rows[0]["grant_id"] == lock_grant
    retained = fixture.run_cargo("check", "--locked", "--offline")
    assert retained.returncode == 0, retained.stderr


def test_real_cargo_leaves_a_consistent_lock_untouched_without_a_grant(real_cargo_workspace):
    fixture = real_cargo_workspace
    fixture.grant_build_files()
    lock_before = fixture.lock_path.read_bytes()

    observer = LockWriteObserver(fixture.lock_path)
    with observer:
        code, output, err = fixture.configure()

    assert code == 0, output + err
    record = json.loads(output)
    assert fixture.lock_path.read_bytes() == lock_before
    assert record["cargo_lock_hashes"]["result"] == "preserved"
    assert observer.writes == []


def test_real_cargo_refuses_a_stale_lock_without_a_grant(real_cargo_workspace):
    fixture = real_cargo_workspace
    manifest_before = fixture.manifest.read_bytes()
    fixture.lock_path.write_text("version = 4\n")
    fixture.grant_build_files()

    observer = LockWriteObserver(fixture.lock_path)
    with observer:
        code, output, _ = fixture.configure()

    assert code == 2
    assert json.loads(output)["error"]["code"] == "cargo-lock-unauthorized-change"
    assert fixture.lock_path.read_text() == "version = 4\n"
    assert fixture.manifest.read_bytes() == manifest_before
    assert observer.writes == []


def test_real_cargo_replaces_and_validates_an_authorized_stale_lock(real_cargo_workspace):
    fixture = real_cargo_workspace
    fixture.lock_path.write_text("version = 4\n")
    fixture.grant_build_files()
    fixture.grant("rust/demo-core/Cargo.lock")

    observer = LockWriteObserver(fixture.lock_path)
    with observer:
        code, output, err = fixture.configure()

    assert code == 0, output + err
    assert observer.writes
    record = json.loads(output)
    assert "demo-core" in fixture.lock_path.read_text()
    assert record["cargo_lock_hashes"]["result"] == "updated"
    retained = fixture.run_cargo("check", "--locked", "--offline")
    assert retained.returncode == 0, retained.stderr


# --------------------------------------------------------------------------
# Real-tool integration coverage (chainlink #217)
#
# The tests above deliberately replace Cargo and the verifier plugins with
# synthetic processes so the fast suite is hermetic.  That let two real-world
# failures through: a fake Cargo accepted an empty ``creusot-std`` patch
# directory, and a synthetic version string cannot prove the installed wrapper
# actually answers ``cargo creusot version``.  These opt-in tests exercise the
# real selected tools from the compatibility matrix with the installed Cargo in
# disposable temporary workspaces.  They never touch a pilot workspace.
#
# Run them with:
#   LIGATURE_RUN_REAL_VERIFIER_INTEGRATION=1 \
#     python3 -m pytest tests/test_configure_crate_profile.py \
#     -k real_verifier_integration -q -s
#
# Missing tools/toolchains are reported as skips with the exact reason; a skip
# is never presented as real verifier validation.
# --------------------------------------------------------------------------

REAL_INTEGRATION_ENV = "LIGATURE_RUN_REAL_VERIFIER_INTEGRATION"
REAL_ALT_CREUSOT_ENV = "LIGATURE_REAL_CREUSOT_MISMATCH_EXECUTABLE"
REAL_CREUSOT_ENTRY = CREUSOT_ENTRY
# REAL_KANI_ENTRY is already declared by the #215 real-Cargo fixture above.


def _skip_unless_real_integration():
    if os.environ.get(REAL_INTEGRATION_ENV) != "1":
        pytest.skip(
            "real-tool integration coverage is opt-in; set "
            f"{REAL_INTEGRATION_ENV}=1 to exercise the installed "
            "cargo-creusot/cargo-kani with real Cargo"
        )


def _probe(argv, *, cwd=None):
    try:
        return subprocess.run(
            argv, cwd=cwd, capture_output=True, text=True, timeout=120, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return exc


def _probe_text(result):
    if isinstance(result, Exception):
        return str(result)
    return ((result.stdout or "") + (result.stderr or "")).strip()


def _line_version(output, names):
    for line in output.splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and parts[0] in names:
            return parts[1]
    return None


def _creusot_toolchain(output):
    for line in output.splitlines():
        if line.strip().startswith("Rust toolchain "):
            return line.strip().split()[-1]
    return None


def _matrix_wrapper(entry_id, name):
    entry = configure_crate_profile.verifier_matrix.entries_by_id().get(entry_id, {})
    path = (
        ((entry.get("nix") or {}).get("store") or {}).get("wrapper") or {}
    ).get("path")
    if not isinstance(path, str):
        return None
    candidate = Path(path) / "bin" / name
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return candidate
    return None


def _require_real_cargo():
    executable = shutil.which("cargo")
    if executable is None:
        pytest.skip("real Cargo is not on PATH")
    result = _probe([executable, "--version"])
    if isinstance(result, Exception) or result.returncode != 0:
        pytest.skip(f"cannot query real Cargo at {executable}: {_probe_text(result)}")
    return {
        "executable": executable,
        "version": _probe_text(result).splitlines()[0],
        "command": f"{executable} --version",
    }


def _rustup_has_toolchain(channel):
    executable = shutil.which("rustup")
    if executable is None:
        # Cargo may be installed without rustup; the installed Cargo is still
        # the real one, so do not turn that into a skip.
        return True
    result = _probe([executable, "toolchain", "list"])
    if isinstance(result, Exception) or result.returncode != 0:
        return False
    return any(
        line.split()
        and (
            line.split()[0] == channel
            or line.split()[0].startswith(f"{channel}-")
        )
        for line in result.stdout.splitlines()
    )


def _require_real_creusot():
    executable = _matrix_wrapper(REAL_CREUSOT_ENTRY, "cargo-creusot")
    if executable is None:
        pytest.skip(
            f"selected Creusot matrix wrapper {REAL_CREUSOT_ENTRY!r} has no installed "
            "bin/cargo-creusot"
        )
    result = _probe([str(executable), "creusot", "version"])
    output = _probe_text(result)
    if isinstance(result, Exception) or result.returncode != 0:
        pytest.skip(
            f"real cargo-creusot at {executable} cannot report its version: {output[-400:]!r}"
        )
    version = _line_version(output, {"cargo-creusot"})
    toolchain = _creusot_toolchain(output)
    if version != "0.16.0" or toolchain != "nightly-2026-10-26":
        pytest.skip(
            f"real cargo-creusot at {executable} reports {version!r}/{toolchain!r}, "
            "not the selected 0.16.0/nightly-2026-10-26 pair"
        )
    std_path = (executable.parent.parent / "share" / "creusot-std").resolve()
    if not (std_path / "Cargo.toml").is_file():
        pytest.skip(f"real cargo-creusot wrapper has no creusot-std source at {std_path}")
    if not _rustup_has_toolchain("nightly-2026-10-26"):
        pytest.skip("rustup does not have the selected nightly-2026-10-26 toolchain installed")
    return {
        "executable": executable.resolve(),
        "version": version,
        "toolchain": toolchain,
        "std_path": std_path,
        "command": f"{executable} creusot version",
        "output": output,
    }


def _require_real_kani():
    executable = shutil.which("cargo-kani")
    if executable is None:
        pytest.skip("real cargo-kani is not on PATH")
    result = _probe([executable, "--version"])
    output = _probe_text(result)
    if isinstance(result, Exception) or result.returncode != 0:
        pytest.skip(f"real cargo-kani at {executable} cannot report its version: {output[-400:]!r}")
    version = verifier_pins.normalize_version("kani", output)
    if version != "0.68.0":
        pytest.skip(
            f"real cargo-kani at {executable} reports {version!r}, "
            "not the selected 0.68.0 entry"
        )
    if not _rustup_has_toolchain("nightly-2026-08-21"):
        pytest.skip("rustup does not have the selected nightly-2026-08-21 toolchain installed")
    return {
        "executable": Path(executable).resolve(),
        "version": version,
        "command": f"{executable} --version",
        "output": output,
    }


def _require_alternate_real_creusot(selected):
    candidates = []
    explicit = os.environ.get(REAL_ALT_CREUSOT_ENV)
    if explicit:
        candidates.append(Path(explicit).expanduser())
    store = Path("/nix/store")
    if store.is_dir():
        candidates.extend(sorted(store.glob("*-cargo-creusot-*/bin/cargo-creusot")))
    tried = []
    for candidate in candidates:
        if not candidate.is_file() or not os.access(candidate, os.X_OK):
            continue
        if candidate.resolve() == selected["executable"]:
            continue
        result = _probe([str(candidate), "creusot", "version"])
        output = _probe_text(result)
        if isinstance(result, Exception) or result.returncode != 0:
            tried.append(f"{candidate}: {output[-160:]!r}")
            continue
        version = _line_version(output, {"cargo-creusot"})
        if version and version != selected["version"]:
            return {
                "executable": candidate.resolve(),
                "version": version,
                "command": f"{candidate} creusot version",
                "output": output,
            }
        tried.append(f"{candidate}: reports {version!r}")
    pytest.skip(
        "no second real cargo-creusot executable is available for a version-mismatch "
        f"run; set {REAL_ALT_CREUSOT_ENV} to one"
        + (f" (tried: {'; '.join(tried)})" if tried else "")
    )


def _controlled_bin(root: Path, *, include_kani: bool):
    """A PATH whose verifier plugins are exactly the ones this test chooses.

    The real installed Cargo/rustc are symlinked in, while any ambient
    ``cargo-creusot``/``cargo-kani`` directory is dropped so the selected
    matrix wrapper fallback is unambiguous.  These are links to real
    executables, not fake processes.
    """
    bin_dir = root / "real-bin"
    bin_dir.mkdir()
    names = ["cargo", "rustc", "rustup", "rustdoc"]
    if include_kani:
        names.append("cargo-kani")
    for name in names:
        found = shutil.which(name)
        if found is not None:
            (bin_dir / name).symlink_to(Path(found))
    path_parts = [str(bin_dir)]
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if not entry:
            continue
        if any(
            (Path(entry) / verifier).exists()
            for verifier in ("cargo-creusot", "cargo-kani")
        ):
            continue
        path_parts.append(entry)
    return bin_dir, os.pathsep.join(path_parts)


class RealVerifierToolchainFixture:
    """Disposable workspace run with real Cargo and the real selected verifier.

    Only the descriptor's matrix selection is test-authored; the version probe,
    Cargo metadata/check/test, and the retained ``cargo check --locked
    --offline`` all execute installed tools.
    """

    ISSUE = 217

    def __init__(self, root: Path, profile: str):
        self.workspace = root
        self.descriptor_path = root / "project-descriptor.json"
        self.crate = root / "rust/demo-core"
        self.manifest = self.crate / "Cargo.toml"
        self.lock_path = self.crate / "Cargo.lock"
        self.ledger = root / "ci/results/protected-writes.jsonl"
        self.profile = profile
        self.entry_id = (
            REAL_CREUSOT_ENTRY if profile == "cargo-creusot" else REAL_KANI_ENTRY
        )
        self.bin_dir, self.path = _controlled_bin(
            root, include_kani=profile == "cargo-kani"
        )

    def setup(self):
        code, _, err = self.cli("init", "--mode", "port", "--name", "real-verifier")
        assert code == 0, err
        descriptor = json.loads(self.descriptor_path.read_text())
        descriptor["crates"] = [
            {
                "crate_dir": "rust/demo-core",
                "contracts_crate": "contracts",
                "specs_search_root": "rust",
            }
        ]
        descriptor["write_set"] = {
            "allowed_roots": ["rust/*/src/"],
            "protected_roots": [
                "rust/*/Cargo.toml",
                "rust/*/rust-toolchain.toml",
                "rust/*/Cargo.lock",
                "rust/*/.cargo/config.toml",
            ],
        }
        descriptor["toolchains"] = [
            {
                "project_root": ".",
                "verifier": "creusot" if self.profile == "cargo-creusot" else "kani",
                "matrix_entry": self.entry_id,
            }
        ]
        self.descriptor_path.write_text(json.dumps(descriptor, indent=2) + "\n")
        self.crate.mkdir(parents=True)
        (self.crate / "src").mkdir()
        self.manifest.write_text(
            "[package]\n"
            'name = "demo-core"\n'
            'version = "0.1.0"\n'
            'edition = "2021"\n'
        )
        (self.crate / "src/lib.rs").write_text("pub fn answer() -> u32 { 42 }\n")

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, {"PATH": self.path}), redirect_stdout(out), redirect_stderr(err):
            code = pipeline.main(
                [
                    "--workspace", str(self.workspace),
                    "--descriptor", str(self.descriptor_path),
                    *args,
                ]
            )
        return code, out.getvalue(), err.getvalue()

    def grant(self, path):
        code, out, err = self.cli(
            "authorize-write", "--issue", str(self.ISSUE), "--path", path,
            "--op", "write", "--issuer", "reviewer", "--ttl", "3600", "--json",
        )
        assert code == 0, err
        return json.loads(out)["grant_id"]

    def grant_build_files(self):
        self.grant("rust/demo-core/Cargo.toml")
        self.grant("rust/demo-core/rust-toolchain.toml")
        self.grant("rust/demo-core/Cargo.lock")
        if self.profile == "cargo-creusot":
            self.grant("rust/demo-core/.cargo/config.toml")

    def configure(self, *args):
        return self.cli(
            "configure-crate", "--issue", str(self.ISSUE), "--crate", "demo-core",
            "--profile", self.profile, *args, "--json",
        )

    def run_cargo(self, *args):
        return subprocess.run(
            ["cargo", *args],
            cwd=self.crate,
            capture_output=True,
            text=True,
            env={**os.environ, "PATH": self.path},
            check=False,
        )


def test_real_verifier_integration_creusot_profile_uses_the_matrix_wrapper(tmp_path):
    _skip_unless_real_integration()
    cargo = _require_real_cargo()
    creusot = _require_real_creusot()
    fixture = RealVerifierToolchainFixture(tmp_path, "cargo-creusot")
    fixture.setup()
    fixture.grant_build_files()

    code, output, err = fixture.configure()

    assert code == 0, output + err
    record = json.loads(output)
    identity = record["validation"]["verifier_identity"]
    assert record["profile"] == "cargo-creusot"
    assert record["matrix_entry"] == REAL_CREUSOT_ENTRY
    assert identity["source"] == "matrix-wrapper"
    assert identity["executable"] == str(creusot["executable"])
    assert identity["command"] == "cargo creusot version"
    assert identity["reported_version"] == "0.16.0"
    assert identity["matrix_version"] == "0.16.0"
    assert identity["reported_rust_toolchain"] == "nightly-2026-10-26"
    assert identity["result"] == "match"
    assert record["validation"]["creusot_version"] == "cargo creusot version passed"
    config = tomllib.loads((fixture.crate / ".cargo/config.toml").read_text())
    patched = Path(config["patch"]["crates-io"]["creusot-std"]["path"])
    assert patched == creusot["std_path"]
    assert (patched / "Cargo.toml").is_file()
    assert record["validation"]["cargo_lock_validated"] == (
        "cargo check --locked --offline passed"
    )
    assert fixture.lock_path.is_file()
    retained = fixture.run_cargo("check", "--locked", "--offline")
    assert retained.returncode == 0, retained.stderr
    print(
        f"[real-integration] cargo={cargo['version']} ({cargo['executable']}); "
        f"cargo-creusot={creusot['version']} toolchain={creusot['toolchain']} "
        f"({creusot['executable']}); command={creusot['command']}; "
        f"patch={patched}; retained lock `cargo check --locked --offline` passed"
    )


def test_real_verifier_integration_kani_profile_uses_the_installed_plugin(tmp_path):
    _skip_unless_real_integration()
    cargo = _require_real_cargo()
    kani = _require_real_kani()
    fixture = RealVerifierToolchainFixture(tmp_path, "cargo-kani")
    fixture.setup()
    fixture.grant_build_files()

    code, output, err = fixture.configure()

    assert code == 0, output + err
    record = json.loads(output)
    identity = record["validation"]["verifier_identity"]
    assert record["profile"] == "cargo-kani"
    assert record["matrix_entry"] == REAL_KANI_ENTRY
    assert identity["source"] == "path"
    assert identity["executable"] == str(kani["executable"])
    assert identity["command"] == "cargo kani --version"
    assert identity["reported_version"] == "0.68.0"
    assert identity["matrix_version"] == "0.68.0"
    assert identity["result"] == "match"
    assert record["validation"]["kani_version"] == "cargo kani --version passed"
    parsed = tomllib.loads(fixture.manifest.read_text())
    assert "creusot-std" not in parsed.get("dependencies", {})
    assert "vstd" not in parsed.get("dependencies", {})
    assert parsed["lints"]["rust"]["unexpected_cfgs"]["check-cfg"] == ["cfg(kani)"]
    assert not (fixture.crate / ".cargo/config.toml").exists()
    assert record["validation"]["cargo_lock_validated"] == (
        "cargo check --locked --offline passed"
    )
    assert fixture.lock_path.is_file()
    retained = fixture.run_cargo("check", "--locked", "--offline")
    assert retained.returncode == 0, retained.stderr
    print(
        f"[real-integration] cargo={cargo['version']} ({cargo['executable']}); "
        f"cargo-kani={kani['version']} ({kani['executable']}); "
        f"command={kani['command']}; retained lock "
        f"`cargo check --locked --offline` passed"
    )


def test_real_verifier_integration_creusot_refuses_an_empty_patch_directory(tmp_path):
    _skip_unless_real_integration()
    cargo = _require_real_cargo()
    # The identity probe is never reached: real Cargo rejects the incomplete
    # patch source first.  The synthetic Cargo in the fast suite accepted it.
    fixture = RealVerifierToolchainFixture(tmp_path, "cargo-creusot")
    fixture.setup()
    manifest_before = fixture.manifest.read_bytes()
    fixture.grant_build_files()
    empty = tmp_path / "empty-creusot-std"
    empty.mkdir()

    code, output, _ = fixture.configure("--creusot-std-path", str(empty))

    assert code == 2, output
    error = json.loads(output)["error"]
    assert error["code"] == "validation-failed"
    assert "creusot-std" in error["message"]
    assert "Cargo.toml" in error["message"]
    assert fixture.manifest.read_bytes() == manifest_before
    assert not (fixture.crate / "rust-toolchain.toml").exists()
    assert not (fixture.crate / ".cargo/config.toml").exists()
    assert not fixture.lock_path.exists()
    assert _profile_events(fixture) == []
    print(
        f"[real-integration] cargo={cargo['version']} ({cargo['executable']}) "
        f"refused empty creusot-std patch {empty}: {error['code']}; rollback passed"
    )


def test_real_verifier_integration_creusot_version_mismatch_rolls_back(tmp_path):
    _skip_unless_real_integration()
    cargo = _require_real_cargo()
    creusot = _require_real_creusot()
    alternate = _require_alternate_real_creusot(creusot)
    fixture = RealVerifierToolchainFixture(tmp_path, "cargo-creusot")
    fixture.setup()
    # A PATH-first real cargo-creusot with another version; this is a real
    # executable reporting its own version, not a synthetic success process.
    (fixture.bin_dir / "cargo-creusot").symlink_to(alternate["executable"])
    manifest_before = fixture.manifest.read_bytes()
    fixture.grant_build_files()

    code, output, _ = fixture.configure()

    assert code == 2, output
    error = json.loads(output)["error"]
    assert error["code"] == "verifier-version-mismatch"
    assert alternate["version"] in error["message"]
    assert creusot["version"] in error["message"]
    assert fixture.manifest.read_bytes() == manifest_before
    assert not (fixture.crate / "rust-toolchain.toml").exists()
    assert not (fixture.crate / ".cargo/config.toml").exists()
    assert not fixture.lock_path.exists()
    assert _profile_events(fixture) == []
    print(
        f"[real-integration] cargo={cargo['version']} ({cargo['executable']}); "
        f"selected cargo-creusot={creusot['version']} but PATH reported "
        f"{alternate['version']} ({alternate['executable']}); "
        f"command={alternate['command']}; rollback passed"
    )


def test_the_creusot_rust_toolchain_line_pattern():
    pattern = configure_crate_profile._CREUSOT_TOOLCHAIN_LINE_RE
    for output in (
        "Rust toolchain nightly-2026-10-26\n",
        "Rust toolchain nightly-2026-10-26\r\n",
    ):
        assert pattern.search(output).group(1) == "nightly-2026-10-26"
    assert pattern.search("Rust toolchain\nnightly-2026-10-26\n") is None
    assert pattern.search("Rust toolchain\r\nnightly-2026-10-26\r\n") is None
