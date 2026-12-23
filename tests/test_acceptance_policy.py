"""Stage acceptance under a human-signed policy (chainlink #283).

The feature's value is the trust model, so these tests are mostly negative:
an authoring agent cannot approve its own artifact, a declared agent cannot
mint human authority, a policy edit without a fresh signature is inert, an
approval needs a verification record from a different identity and run, and
a stale or tampered record/policy is refused. The positive path proves a
whole stage can be one batch approval under policy while human-required
items become DRY=1 pending steps instead of stalling the batch.

The end-to-end cases drive the real CLI through `pipeline.main()` against a
real `ligature init` workspace; the unit cases call
`scripts/acceptance_policy.py` directly for policy parsing and record
determinism.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import shlex
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import acceptance_policy
import pipeline
import write_authorization
from extract_c_static import extract_crate
from schema_utils import make_validator

BOUNDARY_ID = "scheduler_dispatch__to__task_queue_pop_ready"
BOUNDARY_REL = f"crates/scheduler/specs/_boundaries/{BOUNDARY_ID}.json"
CONCEPT_REL = "crates/scheduler/specs/task_queue.json"
POLICY_REL = "docs/acceptance-policy.json"
VERIFIER = "verifier-01"
AUTHOR = "author-01"
SIGNING_KEY_REL = "test-signing-key"
ALLOWED_SIGNERS_REL = "test-allowed-signers"
AUTHOR_OS = {"uid": 1000, "username": "author"}
VERIFIER_OS = {"uid": 1001, "username": "verifier"}
SSH_KEYGEN = shutil.which("ssh-keygen")


def _policy_document(
    rules=None,
    version="acceptance-test@1.0",
    default_risk_tier="high",
    artifact_risk_tiers=None,
    spot_check_rate=None,
    separation=None,
):
    document = {
        "schema_version": "1.0",
        "policy_id": "AP-acceptance-test",
        "version": version,
        "default_risk_tier": default_risk_tier,
        "artifact_risk_tiers": (
            artifact_risk_tiers
            if artifact_risk_tiers is not None
            else [
                {
                    "path_glob": "crates/*/specs/_boundaries/*.json",
                    "risk_tier": "medium",
                }
            ]
        ),
        "rules": rules
        if rules is not None
        else [
            {
                "artifact_kind": "boundary",
                "risk_tier": "medium",
                "authority": "verifier-agent-allowed",
            }
        ],
    }
    if spot_check_rate is not None:
        document["spot_check_rate"] = spot_check_rate
    if separation is not None:
        document["separation"] = separation
    return document


class AcceptanceFixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmp.name).resolve()
        self.descriptor_path = self.workspace / "project-descriptor.json"
        code, out, err = self.run_cli("init", "--mode", "port", "--name", "acceptance")
        self.assertEqual(code, 0, out + err)

        descriptor = json.loads(self.descriptor_path.read_text())
        descriptor["crates"] = [
            {
                "crate_dir": "crates/scheduler",
                "contracts_crate": "contracts",
                "specs_search_root": "crates/scheduler/specs",
            }
        ]
        descriptor["write_set"]["protected_roots"] = list(
            dict.fromkeys(list(descriptor["write_set"]["protected_roots"]) + [POLICY_REL])
        )
        descriptor["write_set"]["authorized_verifiers"] = [VERIFIER]
        descriptor["review"] = {"reviewer": "pilot", "reviewed_at": "2026-12-12"}
        self.write_json(self.descriptor_path, descriptor)
        acceptance_policy.clear_policy_cache()

        fixtures = ROOT / "tests" / "fixtures" / "boundary_contracts" / "valid_crate"
        specs = self.workspace / "crates" / "scheduler" / "specs"
        (specs / "_boundaries").mkdir(parents=True, exist_ok=True)
        (specs / "task_queue.json").write_text(
            (fixtures / "specs" / "task_queue.json").read_text()
        )
        boundary = (fixtures / "specs" / "_boundaries" / f"{BOUNDARY_ID}.json").read_text()
        (self.workspace / (BOUNDARY_REL + ".draft")).write_text(boundary)
        self.write_json(self.workspace / POLICY_REL, _policy_document())

        # Chainlink #285: the human's SSH key and allowed_signers are real
        # files in the fixture workspace; every signing test signs and
        # verifies through the actual ssh-keygen binary.
        if SSH_KEYGEN:
            self.signing_key_path = self.workspace / SIGNING_KEY_REL
            subprocess.run(
                [SSH_KEYGEN, "-q", "-t", "ed25519", "-N", "", "-f", str(self.signing_key_path)],
                check=True,
            )
            public = (self.workspace / (SIGNING_KEY_REL + ".pub")).read_text().split()
            self.allowed_signers_path = self.workspace / ALLOWED_SIGNERS_REL
            self.allowed_signers_path.write_text(f"alice {public[0]} {public[1]}\n")
            descriptor = json.loads(self.descriptor_path.read_text())
            descriptor["write_set"]["acceptance_allowed_signers_sha256"] = (
                acceptance_policy.sha256_text(self.allowed_signers_path.read_text())
            )
            self.write_json(self.descriptor_path, descriptor)
        # The author and verifier run as different OS users in a real
        # deployment. Tests default to that separation; the same-uid negative
        # test overrides these seams.
        for patcher in (
            mock.patch.object(
                acceptance_policy, "file_owner_identity", return_value=dict(AUTHOR_OS)
            ),
            mock.patch.object(
                acceptance_policy, "current_os_identity", return_value=dict(VERIFIER_OS)
            ),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def tearDown(self):
        self._tmp.cleanup()

    # -- helpers ------------------------------------------------------------
    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = pipeline.main(["--workspace", str(self.workspace), *args])
        return code, out.getvalue(), err.getvalue()

    def write_json(self, path: Path, data: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2) + "\n")

    def sign(self, reviewer="alice", policy=POLICY_REL, *, signing_key=None, signature=None, allowed_signers=None, signer="alice"):
        args = [
            "sign-acceptance-policy",
            "--reviewer",
            reviewer,
            "--policy",
            policy,
            "--allowed-signers",
            str(allowed_signers or self.allowed_signers_path),
            "--signer",
            signer,
        ]
        if signature is not None:
            args.extend(["--signature", str(signature)])
        else:
            args.extend(["--signing-key", str(signing_key or self.signing_key_path)])
        return self.run_cli(*args)

    def revoke(self, reviewer="alice", policy=POLICY_REL, *, reason="policy withdrawn for review",
               signing_key=None, signature=None, allowed_signers=None, signer="alice"):
        args = [
            "revoke-acceptance-policy",
            "--reviewer",
            reviewer,
            "--reason",
            reason,
            "--policy",
            policy,
            "--allowed-signers",
            str(allowed_signers or self.allowed_signers_path),
            "--signer",
            signer,
        ]
        if signature is not None:
            args.extend(["--signature", str(signature)])
        else:
            args.extend(["--signing-key", str(signing_key or self.signing_key_path)])
        return self.run_cli(*args)

    def spot_check(self, verification_id, decision, reviewer="alice", batch_id=None):
        return self.run_cli(
            "spot-check-approval",
            "--verification-id",
            verification_id,
            "--batch-id",
            batch_id or "batch-1",
            "--decision",
            decision,
            "--reviewer",
            reviewer,
            "--reviewed-at",
            "2026-12-12",
            "--signing-key",
            str(self.signing_key_path),
            "--allowed-signers",
            str(self.allowed_signers_path),
            "--signer",
            "alice",
            "--json",
        )

    def batch_secret(self, batch_id="batch-1"):
        path = self.workspace / f"{batch_id}.secret"
        if not path.exists():
            # A distinct secret per batch: reusing one commitment is refused
            # (chainlink #298), so batch-2 needs its own fresh secret.
            path.write_text(hashlib.sha256(batch_id.encode("utf-8")).hexdigest() + "\n")
        return path

    def open_batch(self, batch_id="batch-1", *, reviewer="alice"):
        return self.run_cli(
            "spot-check-batch",
            "--stage",
            "open",
            "--batch-id",
            batch_id,
            "--secret-file",
            str(self.batch_secret(batch_id)),
            "--reviewer",
            reviewer,
            "--reviewed-at",
            "2026-12-12",
            "--signing-key",
            str(self.signing_key_path),
            "--allowed-signers",
            str(self.allowed_signers_path),
            "--signer",
            "alice",
            "--json",
        )

    def seal_batch(self, verification_ids, batch_id="batch-1", *, reviewer="alice"):
        path = self.workspace / f"{batch_id}.candidates"
        path.write_text(json.dumps({"verification_ids": list(verification_ids)}) + "\n")
        return self.run_cli(
            "spot-check-batch",
            "--stage",
            "seal",
            "--batch-id",
            batch_id,
            "--candidates",
            str(path),
            "--reviewer",
            reviewer,
            "--reviewed-at",
            "2026-12-12",
            "--signing-key",
            str(self.signing_key_path),
            "--allowed-signers",
            str(self.allowed_signers_path),
            "--signer",
            "alice",
            "--json",
        )

    def close_batch(self, batch_id="batch-1", *, reviewer="alice"):
        return self.run_cli(
            "spot-check-batch",
            "--stage",
            "close",
            "--batch-id",
            batch_id,
            "--secret-file",
            str(self.batch_secret(batch_id)),
            "--reviewer",
            reviewer,
            "--reviewed-at",
            "2026-12-12",
            "--signing-key",
            str(self.signing_key_path),
            "--allowed-signers",
            str(self.allowed_signers_path),
            "--signer",
            "alice",
            "--json",
        )

    def run_batch(self, verification_ids, batch_id="batch-1"):
        self.assertEqual(self.open_batch(batch_id)[0], 0)
        code, out, err = self.seal_batch(verification_ids, batch_id)
        self.assertEqual(code, 0, out + err)
        code, out, err = self.close_batch(batch_id)
        self.assertEqual(code, 0, out + err)
        return json.loads(out)

    def audit(self, policy=POLICY_REL):
        args = ["acceptance-audit", "--json"]
        if policy is not None:
            args.extend(["--policy", policy])
        return self.run_cli(*args)

    def verify(self, target=BOUNDARY_REL, *, author=AUTHOR, author_run="run-author", verifier=VERIFIER, verifier_run="run-verifier", policy=POLICY_REL, stage="stage-3", risk_tier=None):
        args = [
            "verify-stage",
            stage,
            "--artifact",
            target,
            "--author",
            author,
            "--author-run",
            author_run,
            "--verifier",
            verifier,
            "--verifier-run",
            verifier_run,
            "--policy",
            policy,
            "--source-commit",
            "deadbeef",
            "--gate",
            "g18",
            "--json",
        ]
        if risk_tier is not None:
            args.extend(["--risk-tier", risk_tier])
        return self.run_cli(*args)

    def register(self, role, identity, run, *, model=None):
        args = [
            "register-agent",
            "--role",
            role,
            "--identity",
            identity,
            "--run",
            run,
        ]
        if model is not None:
            args.extend(["--model", model])
        return self.run_cli(*args)

    def approve(self, target=BOUNDARY_REL, *, approver=VERIFIER, approver_run="run-verifier", policy=POLICY_REL, stage="stage-3", issue="283", risk_tier=None):
        args = [
            "approve-stage",
            stage,
            "--issue",
            issue,
            "--artifact",
            target,
            "--approver",
            approver,
            "--approver-run",
            approver_run,
            "--reviewed-at",
            "2026-12-12",
            "--json",
        ]
        if policy is not None:
            args.extend(["--policy", policy])
        if risk_tier is not None:
            args.extend(["--risk-tier", risk_tier])
        return self.run_cli(*args)

    def verification_files(self):
        return sorted((self.workspace / "ci" / "results" / "verifications").glob("*.json"))

    def append_grant(self, *, path: str, issuer: str, verification_id: str, issue: int = 283):
        """Hand-append one verifier-agent grant line, as an intruder or a
        second writer could, so the READER's rules are exercised directly."""
        now = datetime.now(timezone.utc).replace(microsecond=0)
        binding = {
            "issue": issue,
            "path": path,
            "path_kind": "exact",
            "op": "write",
            "one_shot": True,
            "issuer": issuer,
            "issuer_kind": "verifier-agent",
            "issued_at": now.isoformat(),
            "ttl_seconds": 900,
        }
        record = dict(binding)
        record.update(
            {
                "event": "grant",
                "schema_version": write_authorization.GRANT_SCHEMA_VERSION,
                "grant_id": write_authorization.grant_id_for(binding),
                "expires_at": (now + timedelta(seconds=900)).isoformat(),
                "note": f"acceptance verification={verification_id}",
            }
        )
        ledger = self.workspace / write_authorization.GRANT_LEDGER_REL
        ledger.parent.mkdir(parents=True, exist_ok=True)
        with ledger.open("a") as stream:
            stream.write(json.dumps(record, sort_keys=True) + "\n")
        return record

    def approval_rows(self):
        path = self.workspace / "ci" / "results" / "acceptance_approvals.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]

    def synthetic_verification(
        self,
        *,
        draft: Path,
        target_rel: str,
        kind: str = "boundary",
        risk_tier: str = "medium",
        author_uid: int = 1000,
        author_username: str = "author",
        verifier_uid: int = 1001,
        verifier_username: str = "verifier",
        checks: list[dict] | None = None,
    ):
        """A hand-built passing verification record for tests that need to get
        past `_find_verification` to exercise a later refusal."""
        descriptor = json.loads(self.descriptor_path.read_text())
        policy = acceptance_policy.load_policy(
            self.workspace, descriptor, policy_path=self.workspace / POLICY_REL
        )
        draft_data = json.loads(draft.read_text())
        draft_sha = acceptance_policy.sha256_file(draft)
        record = acceptance_policy.build_verification_record(
            stage="stage-3",
            artifact_rel=target_rel,
            artifact_sha256=draft_sha,
            artifact_kind=kind,
            risk_tier=risk_tier,
            body_sha256=acceptance_policy.sha256_text(
                acceptance_policy.canonical_json(
                    {k: v for k, v in draft_data.items() if k != "review"}
                )
            ),
            canonical_sha256=None,
            author_identity=AUTHOR,
            author_run_id="run-author",
            author_model=None,
            author_uid=author_uid,
            author_username=author_username,
            verifier_identity=VERIFIER,
            verifier_run_id="run-verifier",
            verifier_model=None,
            verifier_uid=verifier_uid,
            verifier_username=verifier_username,
            source_commit_value="deadbeef",
            ligature_version="1.7.1",
            ligature_content_hash=None,
            checks=(
                [{"name": "validate", "status": "pass", "detail": None, "inputs": {}}]
                if checks is None
                else checks
            ),
            inputs={
                "artifact_sha256": draft_sha,
                "source_commit": "deadbeef",
                "reports": {},
                "gate_reports": {},
                "ligature_content_hash": None,
            },
            policy=policy,
        )
        acceptance_policy.write_verification_record(self.workspace, record)
        return record

    def expected_policy_payload(
        self,
        *,
        reviewer="alice",
        reviewed_at="2026-12-12",
        signer="alice",
        allowed_signers=None,
    ) -> bytes:
        document = json.loads((self.workspace / POLICY_REL).read_text())
        document["review"] = {"reviewer": reviewer, "reviewed_at": reviewed_at}
        content = json.dumps(document, indent=2) + "\n"
        signers = (
            allowed_signers
            if allowed_signers is not None
            else self.allowed_signers_path.read_text()
        )
        ledger = self.workspace / acceptance_policy.POLICY_LEDGER_REL
        chains = []
        if ledger.exists():
            for line in ledger.read_text().splitlines():
                if not line.strip():
                    continue
                row = json.loads(line)
                if (
                    row.get("kind") == acceptance_policy.POLICY_KIND
                    and row.get("schema_version") == acceptance_policy.POLICY_LEDGER_SCHEMA_VERSION
                    and row.get("policy_path") == POLICY_REL
                ):
                    chains.append(row)
        if chains:
            latest = chains[-1]
            sequence = latest["sequence"] + 1
            previous = latest["acceptance_hash"]
            legacy_digest = None
            legacy_state = None
        else:
            sequence = 1
            previous = None
            legacy_digest = acceptance_policy.sha256_bytes(
                ledger.read_bytes() if ledger.exists() else b""
            )
            legacy_state = "active"
        entry = {
            "kind": acceptance_policy.POLICY_KIND,
            "schema_version": acceptance_policy.POLICY_LEDGER_SCHEMA_VERSION,
            "event": "accept",
            "policy_path": POLICY_REL,
            "policy_sha256": acceptance_policy.sha256_bytes(content.encode("utf-8")),
            "policy_id": document["policy_id"],
            "policy_version": document["version"],
            "reviewer": reviewer,
            "reviewed_at": reviewed_at,
            "sequence": sequence,
            "previous_event_sha256": previous,
            "legacy_ledger_sha256": legacy_digest,
            "legacy_state": legacy_state,
            "signer": signer,
            "signature_namespace": acceptance_policy.POLICY_SIGNATURE_NAMESPACE,
            "allowed_signers": signers,
            "allowed_signers_sha256": acceptance_policy.sha256_text(signers),
        }
        return acceptance_policy.policy_signature_payload(entry)

    # -- chainlink #285 SSH signature helpers --------------------------------
    def ssh_sign(self, payload: bytes, *, key: Path | None = None, namespace: str = acceptance_policy.POLICY_SIGNATURE_NAMESPACE) -> str:
        with tempfile.TemporaryDirectory() as raw:
            payload_path = Path(raw) / "payload"
            payload_path.write_bytes(payload)
            subprocess.run(
                [
                    SSH_KEYGEN,
                    "-Y",
                    "sign",
                    "-f",
                    str(key or self.signing_key_path),
                    "-n",
                    namespace,
                    str(payload_path),
                ],
                check=True,
                capture_output=True,
            )
            return Path(str(payload_path) + ".sig").read_text()

    def rewrite_latest_policy_row(self, mutate) -> dict:
        path = self.workspace / acceptance_policy.POLICY_LEDGER_REL
        rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
        row = rows[-1]
        mutate(row)
        # An attacker can recompute the self-hash; the SSH signature is the
        # part they cannot forge without the human's key.
        row["acceptance_hash"] = acceptance_policy._policy_hash(row)
        path.write_text("".join(json.dumps(item, sort_keys=True) + "\n" for item in rows))
        return row


class PolicyUnitTest(unittest.TestCase):
    def test_default_policy_is_human_required(self):
        policy = acceptance_policy.effective_policy()
        for lane in (
            acceptance_policy.Lane.ARTIFACT_APPROVAL,
            acceptance_policy.Lane.CALLSITE_DECISION,
        ):
            for kind in (
                "concept",
                "boundary",
                "interaction",
                "bridge",
                "witness",
                "callsite-risk-decision",
            ):
                with self.subTest(lane=lane.name, kind=kind):
                    self.assertEqual(
                        acceptance_policy.policy_decision(
                            policy, kind, "low", lane=lane
                        ),
                        acceptance_policy.AUTHORITY_HUMAN,
                    )

    def test_reserved_kinds_and_high_tiers_cannot_be_agent_approved(self):
        for rules in (
            [
                {
                    "artifact_kind": "promotion",
                    "risk_tier": "low",
                    "authority": "verifier-agent-allowed",
                }
            ],
            [
                {
                    "artifact_kind": "boundary",
                    "risk_tier": "high",
                    "authority": "verifier-agent-allowed",
                }
            ],
            [
                {
                    "artifact_kind": "callsite-risk-decision",
                    "risk_tier": "medium",
                    "authority": "verifier-agent-allowed",
                }
            ],
            [
                {
                    "artifact_kind": "callsite-risk-decision",
                    "risk_tier": "high",
                    "authority": "verifier-agent-allowed",
                }
            ],
            [
                {
                    "artifact_kind": "callsite-risk-decision",
                    "risk_tier": "critical",
                    "authority": "verifier-agent-allowed",
                }
            ],
            [
                {
                    "artifact_kind": "closure",
                    "risk_tier": "low",
                    "authority": "verifier-agent-allowed",
                }
            ],
            [
                {
                    "artifact_kind": "policy",
                    "risk_tier": "low",
                    "authority": "verifier-agent-allowed",
                }
            ],
            [
                {
                    "artifact_kind": "risk-tier-lowering",
                    "risk_tier": "low",
                    "authority": "verifier-agent-allowed",
                }
            ],
        ):
            with self.subTest(rules=rules), self.assertRaises(acceptance_policy.AcceptanceError):
                acceptance_policy.validate_policy_rules(_policy_document(rules=rules))

    def test_auto_on_mechanical_pass_is_accepted_only_for_low_tier_stage_kinds(self):
        for kind in ("concept", "boundary", "interaction", "bridge", "witness"):
            with self.subTest(kind=kind):
                acceptance_policy.validate_policy_rules(
                    _policy_document(
                        rules=[
                            {
                                "artifact_kind": kind,
                                "risk_tier": "low",
                                "authority": "auto-on-mechanical-pass",
                            }
                        ]
                    )
                )
        for kind, tier in (
            ("boundary", "medium"),
            ("boundary", "high"),
            ("boundary", "critical"),
            ("evidence", "low"),
            ("conflict-resolution", "low"),
            ("closure-profile", "low"),
            ("degradation-record", "low"),
            ("callsite-risk-decision", "low"),
            ("promotion", "low"),
            ("closure", "low"),
            ("policy", "low"),
            ("risk-tier-lowering", "low"),
        ):
            with self.subTest(kind=kind, tier=tier):
                with self.assertRaises(acceptance_policy.AcceptanceError):
                    acceptance_policy.validate_policy_rules(
                        _policy_document(
                            rules=[
                                {
                                    "artifact_kind": kind,
                                    "risk_tier": tier,
                                    "authority": "auto-on-mechanical-pass",
                                }
                            ]
                        )
                    )

    def test_policy_decision_is_fail_closed_for_hand_built_auto_rules(self):
        def policy_for(rules):
            return acceptance_policy.Policy(
                path=Path("/tmp/policy.json"),
                rel_path="docs/acceptance-policy.json",
                sha256="sha256:" + "1" * 64,
                policy_id="AP-test",
                version="test@1.0",
                rules=rules,
                signed=True,
            )

        low_auto = policy_for({("boundary", "low"): acceptance_policy.AUTHORITY_AUTO})
        self.assertEqual(
            acceptance_policy.policy_decision(
                low_auto,
                "boundary",
                "low",
                lane=acceptance_policy.Lane.ARTIFACT_APPROVAL,
            ),
            acceptance_policy.AUTHORITY_AUTO,
        )
        # The loader refuses these, but a hand-built Policy must not approve.
        for kind, tier in (
            ("boundary", "medium"),
            ("evidence", "low"),
            ("callsite-risk-decision", "low"),
            ("promotion", "low"),
        ):
            with self.subTest(kind=kind, tier=tier):
                self.assertEqual(
                    acceptance_policy.policy_decision(
                        policy_for({(kind, tier): acceptance_policy.AUTHORITY_AUTO}),
                        kind,
                        tier,
                        lane=acceptance_policy.Lane.ARTIFACT_APPROVAL,
                    ),
                    acceptance_policy.AUTHORITY_HUMAN,
                )

    def test_call_site_verifier_rules_are_low_tier_only(self):
        acceptance_policy.validate_policy_rules(
            _policy_document(
                rules=[
                    {
                        "artifact_kind": "callsite-risk-decision",
                        "risk_tier": "low",
                        "authority": "verifier-agent-allowed",
                    }
                ]
            )
        )
        for tier in ("medium", "high", "critical"):
            with self.subTest(tier=tier):
                with self.assertRaises(acceptance_policy.AcceptanceError):
                    acceptance_policy.validate_policy_rules(
                        _policy_document(
                            rules=[
                                {
                                    "artifact_kind": "callsite-risk-decision",
                                    "risk_tier": tier,
                                    "authority": "verifier-agent-allowed",
                                }
                            ]
                        )
                    )

    def test_policy_decision_lanes_do_not_cross(self):
        """Chainlink #295: artifact rules and call-site rules are separate
        lanes. Neither lane may borrow the other's verifier authority."""

        def policy_for(rules):
            return acceptance_policy.Policy(
                path=Path("/tmp/policy.json"),
                rel_path="docs/acceptance-policy.json",
                sha256="sha256:" + "1" * 64,
                policy_id="AP-test",
                version="test@1.0",
                rules=rules,
                signed=True,
            )

        artifact_lane = acceptance_policy.Lane.ARTIFACT_APPROVAL
        callsite_lane = acceptance_policy.Lane.CALLSITE_DECISION
        self.assertEqual(
            acceptance_policy.policy_decision(
                policy_for(
                    {("boundary", "low"): acceptance_policy.AUTHORITY_VERIFIER}
                ),
                "boundary",
                "low",
                lane=artifact_lane,
            ),
            acceptance_policy.AUTHORITY_VERIFIER,
        )
        # A call-site rule must not approve a draft.
        self.assertEqual(
            acceptance_policy.policy_decision(
                policy_for(
                    {
                        ("callsite-risk-decision", "low"): (
                            acceptance_policy.AUTHORITY_VERIFIER
                        )
                    }
                ),
                "callsite-risk-decision",
                "low",
                lane=artifact_lane,
            ),
            acceptance_policy.AUTHORITY_HUMAN,
        )
        # The call-site lane sees its own rule ...
        self.assertEqual(
            acceptance_policy.policy_decision(
                policy_for(
                    {
                        ("callsite-risk-decision", "low"): (
                            acceptance_policy.AUTHORITY_VERIFIER
                        )
                    }
                ),
                "callsite-risk-decision",
                "low",
                lane=callsite_lane,
            ),
            acceptance_policy.AUTHORITY_VERIFIER,
        )
        # ... and never a stage-artifact rule.
        self.assertEqual(
            acceptance_policy.policy_decision(
                policy_for(
                    {("boundary", "low"): acceptance_policy.AUTHORITY_VERIFIER}
                ),
                "boundary",
                "low",
                lane=callsite_lane,
            ),
            acceptance_policy.AUTHORITY_HUMAN,
        )

    def test_policy_decision_call_site_lane_is_never_auto(self):
        """Chainlink #295: a call-site decision is a verifier act, never an
        automatic one, even for a hand-built Policy that names auto."""
        policy = acceptance_policy.Policy(
            path=Path("/tmp/policy.json"),
            rel_path="docs/acceptance-policy.json",
            sha256="sha256:" + "1" * 64,
            policy_id="AP-test",
            version="test@1.0",
            rules={
                ("callsite-risk-decision", "low"): acceptance_policy.AUTHORITY_AUTO
            },
            signed=True,
        )
        self.assertEqual(
            acceptance_policy.policy_decision(
                policy,
                "callsite-risk-decision",
                "low",
                lane=acceptance_policy.Lane.CALLSITE_DECISION,
            ),
            acceptance_policy.AUTHORITY_HUMAN,
        )
        self.assertEqual(
            acceptance_policy.policy_decision(
                policy,
                "callsite-risk-decision",
                "low",
                lane=acceptance_policy.Lane.ARTIFACT_APPROVAL,
            ),
            acceptance_policy.AUTHORITY_HUMAN,
        )

    def test_policy_decision_requires_a_known_lane(self):
        """Chainlink #295: omitting the lane or naming an unknown one is an
        error, never an implicit fall back to an eligible lane."""
        policy = acceptance_policy.effective_policy()
        with self.assertRaises(TypeError):
            acceptance_policy.policy_decision(policy, "boundary", "low")
        for lane in ("artifact-approval", None, 1):
            with self.subTest(lane=lane):
                with self.assertRaisesRegex(
                    acceptance_policy.AcceptanceError, "unknown policy lane"
                ):
                    acceptance_policy.policy_decision(
                        policy, "boundary", "low", lane=lane
                    )

    def test_revoked_policy_is_human_required_in_both_lanes(self):
        """Chainlink #295: revocation closes both lanes, including one that
        would otherwise allow a low-tier call-site decision."""
        policy = acceptance_policy.Policy(
            path=Path("/tmp/policy.json"),
            rel_path="docs/acceptance-policy.json",
            sha256="sha256:" + "1" * 64,
            policy_id="AP-test",
            version="test@1.0",
            rules={
                ("boundary", "low"): acceptance_policy.AUTHORITY_VERIFIER,
                ("callsite-risk-decision", "low"): acceptance_policy.AUTHORITY_VERIFIER,
            },
            signed=True,
            revoked=True,
        )
        for kind, lane in (
            ("boundary", acceptance_policy.Lane.ARTIFACT_APPROVAL),
            ("callsite-risk-decision", acceptance_policy.Lane.CALLSITE_DECISION),
        ):
            with self.subTest(kind=kind, lane=lane.name):
                self.assertEqual(
                    acceptance_policy.policy_decision(
                        policy, kind, "low", lane=lane
                    ),
                    acceptance_policy.AUTHORITY_HUMAN,
                )

    def test_duplicate_rules_are_refused(self):
        rule = {
            "artifact_kind": "boundary",
            "risk_tier": "medium",
            "authority": "human-required",
        }
        with self.assertRaisesRegex(acceptance_policy.AcceptanceError, "duplicate"):
            acceptance_policy.validate_policy_rules(_policy_document(rules=[rule, rule]))

    def test_verification_record_is_deterministic_and_self_hashing(self):
        record = acceptance_policy.build_verification_record(
            stage="stage-3",
            artifact_rel=BOUNDARY_REL,
            artifact_sha256="sha256:" + "1" * 64,
            artifact_kind="boundary",
            risk_tier="medium",
            body_sha256="sha256:" + "2" * 64,
            canonical_sha256=None,
            author_identity=AUTHOR,
            author_run_id="run-author",
            author_model="model-a",
            author_uid=1000,
            author_username="author",
            verifier_identity=VERIFIER,
            verifier_run_id="run-verifier",
            verifier_model="model-b",
            verifier_uid=1001,
            verifier_username="verifier",
            source_commit_value="deadbeef",
            ligature_version="1.7.1",
            ligature_content_hash=None,
            checks=[{"name": "validate", "status": "pass", "detail": None, "inputs": {}}],
            inputs={
                "artifact_sha256": "sha256:" + "1" * 64,
                "source_commit": "deadbeef",
                "reports": {},
                "gate_reports": {},
                "ligature_content_hash": None,
            },
            policy=None,
        )
        second = acceptance_policy.build_verification_record(
            stage="stage-3",
            artifact_rel=BOUNDARY_REL,
            artifact_sha256="sha256:" + "1" * 64,
            artifact_kind="boundary",
            risk_tier="medium",
            body_sha256="sha256:" + "2" * 64,
            canonical_sha256=None,
            author_identity=AUTHOR,
            author_run_id="run-author",
            author_model="model-a",
            author_uid=1000,
            author_username="author",
            verifier_identity=VERIFIER,
            verifier_run_id="run-verifier",
            verifier_model="model-b",
            verifier_uid=1001,
            verifier_username="verifier",
            source_commit_value="deadbeef",
            ligature_version="1.7.1",
            ligature_content_hash=None,
            checks=[{"name": "validate", "status": "pass", "detail": None, "inputs": {}}],
            inputs={
                "artifact_sha256": "sha256:" + "1" * 64,
                "source_commit": "deadbeef",
                "reports": {},
                "gate_reports": {},
                "ligature_content_hash": None,
            },
            policy=None,
        )
        self.assertEqual(record, second)
        self.assertEqual(record["verification_id"], second["verification_id"])
        ok, reason = acceptance_policy.validate_verification_record(record)
        self.assertIsNone(reason)
        self.assertIsNotNone(ok)

        record["artifact"]["sha256"] = "sha256:" + "3" * 64
        ok, reason = acceptance_policy.validate_verification_record(record)
        self.assertIsNone(ok)
        self.assertIn("edited after it was written", reason)

    def test_verification_id_is_stable_across_uid_only_changes(self):
        def build(author_uid, verifier_uid):
            return acceptance_policy.build_verification_record(
                stage="stage-3",
                artifact_rel=BOUNDARY_REL,
                artifact_sha256="sha256:" + "1" * 64,
                artifact_kind="boundary",
                risk_tier="medium",
                body_sha256="sha256:" + "2" * 64,
                canonical_sha256=None,
                author_identity=AUTHOR,
                author_run_id="run-author",
                author_model=None,
                author_uid=author_uid,
                author_username=f"author-{author_uid}",
                verifier_identity=VERIFIER,
                verifier_run_id="run-verifier",
                verifier_model=None,
                verifier_uid=verifier_uid,
                verifier_username=f"verifier-{verifier_uid}",
                source_commit_value="deadbeef",
                ligature_version="1.7.1",
                ligature_content_hash=None,
                checks=[{"name": "validate", "status": "pass", "detail": None, "inputs": {}}],
                inputs={
                    "artifact_sha256": "sha256:" + "1" * 64,
                    "source_commit": "deadbeef",
                    "reports": {},
                    "gate_reports": {},
                    "ligature_content_hash": None,
                },
                policy=None,
            )

        first = build(1000, 1001)
        other_machine = build(2000, 2001)
        # The id is archive-portable: a different pair of separated uids is
        # the same attestation. The uid evidence itself still differs, so the
        # record's own self-hash changes.
        self.assertEqual(first["verification_id"], other_machine["verification_id"])
        self.assertNotEqual(first["record_sha256"], other_machine["record_sha256"])

        same_user = build(1000, 1000)
        self.assertNotEqual(first["verification_id"], same_user["verification_id"])

        # The pre-#287 id shape (raw uid fields in the id body) is still
        # accepted on read so records written by #285 keep working -- but only
        # when the record predates #287 (no scheme marker). #288.
        old_shape = build(1000, 1001)
        old_shape.pop("verification_id_scheme", None)
        old_shape["verification_id"] = acceptance_policy.legacy_verification_id_for(old_shape)
        old_shape["record_sha256"] = acceptance_policy.verification_record_hash(old_shape)
        self.assertNotEqual(old_shape["verification_id"], first["verification_id"])
        validated, reason = acceptance_policy.validate_verification_record(old_shape)
        self.assertIsNone(reason)
        self.assertIsNotNone(validated)

        # A record written after #288 carries the marker and must use the
        # derived id; opting back into the legacy shape is refused.
        rewritten = dict(first)
        rewritten["verification_id"] = acceptance_policy.legacy_verification_id_for(rewritten)
        rewritten["record_sha256"] = acceptance_policy.verification_record_hash(rewritten)
        validated, reason = acceptance_policy.validate_verification_record(rewritten)
        self.assertIsNone(validated)
        self.assertIn("legacy", reason)
        self.assertIn("pre-#287", reason)

    def test_os_identity_helpers_use_effective_uid_and_file_owner(self):
        with tempfile.NamedTemporaryFile() as handle:
            identity = acceptance_policy.current_os_identity()
            self.assertEqual(identity["uid"], os.geteuid())
            self.assertTrue(identity["username"])
            self.assertEqual(
                acceptance_policy.path_owner_identity(Path(handle.name))["uid"],
                os.geteuid(),
            )
            self.assertTrue(
                acceptance_policy.same_os_user(
                    {"uid": identity["uid"]}, {"uid": identity["uid"]}
                )
            )
            self.assertFalse(
                acceptance_policy.same_os_user(
                    {"uid": identity["uid"]}, {"uid": identity["uid"] + 1}
                )
            )

    def test_path_owner_identity_refuses_symlinks_and_non_regular_files(self):
        with tempfile.TemporaryDirectory() as raw:
            real = Path(raw) / "real.json"
            real.write_text("{}")
            link = Path(raw) / "link.json"
            link.symlink_to(real)
            with self.assertRaisesRegex(acceptance_policy.AcceptanceError, "symbolic link"):
                acceptance_policy.path_owner_identity(link)
            with self.assertRaisesRegex(acceptance_policy.AcceptanceError, "not a regular file"):
                acceptance_policy.path_owner_identity(Path(raw))

    def test_verification_record_schema_is_valid(self):
        schema = json.loads(
            (ROOT / "docs" / "verification-record-schema.json").read_text()
        )
        policy_schema = json.loads(
            (ROOT / "docs" / "acceptance-policy-schema.json").read_text()
        )
        approval_schema = json.loads(
            (ROOT / "docs" / "acceptance-approval-schema.json").read_text()
        )
        for document in (schema, policy_schema, approval_schema):
            with self.subTest(document=document.get("$id")):
                make_validator(document)


@unittest.skipUnless(SSH_KEYGEN, "ssh-keygen is required for policy signing tests")
class StageAcceptanceCliTest(AcceptanceFixture):
    def test_verify_then_approve_writes_audit_and_one_shot_grant(self):
        code, out, err = self.sign()
        self.assertEqual(code, 0, out + err)

        code, out, err = self.verify()
        self.assertEqual(code, 0, out + err)
        records = self.verification_files()
        self.assertEqual(len(records), 1)
        record = json.loads(records[0].read_text())
        self.assertEqual(record["result"], "pass")
        self.assertEqual(record["author"]["identity"], AUTHOR)
        self.assertEqual(record["verifier"]["identity"], VERIFIER)
        self.assertNotEqual(record["author"]["run_id"], record["verifier"]["run_id"])
        self.assertNotIn(str(self.workspace), records[0].read_text())

        code, out, err = self.approve()
        self.assertEqual(code, 0, out + err)
        target = self.workspace / BOUNDARY_REL
        self.assertTrue(target.exists())
        self.assertFalse((self.workspace / (BOUNDARY_REL + ".draft")).exists())
        self.assertEqual(
            json.loads(target.read_text())["review"]["reviewer"],
            f"verifier-agent:{VERIFIER}",
        )

        rows = self.approval_rows()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["artifact"]["path"], BOUNDARY_REL)
        self.assertEqual(row["verifier"]["identity"], VERIFIER)
        self.assertEqual(row["author"]["identity"], AUTHOR)
        self.assertEqual(row["verification_record"]["id"], record["verification_id"])
        self.assertEqual(row["policy"]["sha256"], acceptance_policy.sha256_file(self.workspace / POLICY_REL))
        self.assertRegex(row["artifact"]["sha256"], r"^sha256:[0-9a-f]{64}$")
        self.assertRegex(row["approval_id"], r"^AA-[0-9a-f]{16}$")

        ledger = (self.workspace / "ci" / "results" / "protected-writes.jsonl").read_text()
        grant = next(json.loads(line) for line in ledger.splitlines() if line.strip())
        self.assertEqual(grant["issuer_kind"], "verifier-agent")
        self.assertEqual(grant["issuer"], VERIFIER)
        self.assertTrue(grant["one_shot"])
        self.assertEqual(grant["path"], BOUNDARY_REL)
        self.assertIn(record["verification_id"], grant["note"])

    def test_authoring_agent_cannot_verify_its_own_artifact(self):
        self.assertEqual(self.sign()[0], 0)
        same_identity = self.verify(author=VERIFIER, author_run="run-verifier")
        self.assertEqual(same_identity[0], 1)
        self.assertRegex(
            same_identity[1] + same_identity[2],
            "cannot verify|automation identity",
        )

        # A fresh draft, because the first refusal may not consume it.
        (self.workspace / (BOUNDARY_REL + ".draft")).write_text(
            (ROOT / "tests" / "fixtures" / "boundary_contracts" / "valid_crate" / "specs" / "_boundaries" / f"{BOUNDARY_ID}.json").read_text()
        )
        same_run = self.verify(author="someone-else", author_run="run-verifier")
        self.assertEqual(same_run[0], 1)
        self.assertIn("different run", same_run[1] + same_run[2])

    def test_approval_rejects_a_record_whose_author_is_the_verifier(self):
        """Defence in depth: even a hand-built record that slipped past
        verify-stage (or was edited and re-hashed) is not approval evidence
        when its author identity/run equals the verifier's."""
        self.assertEqual(self.sign()[0], 0)
        descriptor = json.loads(self.descriptor_path.read_text())
        policy = acceptance_policy.load_policy(
            self.workspace, descriptor, policy_path=self.workspace / POLICY_REL
        )
        draft = self.workspace / (BOUNDARY_REL + ".draft")
        draft_data = json.loads(draft.read_text())
        record = acceptance_policy.build_verification_record(
            stage="stage-3",
            artifact_rel=BOUNDARY_REL,
            artifact_sha256=acceptance_policy.sha256_file(draft),
            artifact_kind="boundary",
            risk_tier="medium",
            body_sha256=acceptance_policy.sha256_text(
                acceptance_policy.canonical_json(
                    {k: v for k, v in draft_data.items() if k != "review"}
                )
            ),
            canonical_sha256=None,
            author_identity=VERIFIER,
            author_run_id="run-verifier",
            author_model=None,
            author_uid=1001,
            author_username="verifier",
            verifier_identity=VERIFIER,
            verifier_run_id="run-verifier",
            verifier_model=None,
            verifier_uid=1001,
            verifier_username="verifier",
            source_commit_value="deadbeef",
            ligature_version="1.7.1",
            ligature_content_hash=None,
            checks=[
                {"name": "validate", "status": "pass", "detail": None, "inputs": {}}
            ],
            inputs={
                "artifact_sha256": acceptance_policy.sha256_file(draft),
                "source_commit": "deadbeef",
                "reports": {},
                "gate_reports": {},
                "ligature_content_hash": None,
            },
            policy=policy,
        )
        acceptance_policy.write_verification_record(self.workspace, record)

        code, out, err = self.approve()
        self.assertEqual(code, 3, out + err)
        self.assertIn("no valid verification record", out)
        self.assertFalse((self.workspace / BOUNDARY_REL).exists())

    def test_declared_verifier_cannot_mint_human_authority(self):
        code, _out, err = self.run_cli(
            "authorize-write",
            "--issue",
            "283",
            "--path",
            BOUNDARY_REL,
            "--op",
            "write",
            "--issuer",
            VERIFIER,
            "--issuer-kind",
            "human",
        )
        self.assertEqual(code, 2)
        self.assertIn("cannot mint", err)

        code, _out, err = self.sign(reviewer=VERIFIER)
        self.assertEqual(code, 2)
        self.assertIn("automation identity", err)

    def test_verifier_agent_grant_scope_is_structural(self):
        common = [
            "authorize-write",
            "--issue",
            "283",
            "--op",
            "write",
            "--issuer-kind",
            "verifier-agent",
            "--issuer",
            VERIFIER,
        ]
        # Undeclared identity.
        code, out, err = self.run_cli(
            *common[:-1], "someone-undeclared", "--path", BOUNDARY_REL, "--one-shot"
        )
        self.assertEqual(code, 2)
        self.assertIn("not a declared verifier-agent", err)

        # A standing grant is refused: the acceptance lane is one-shot only.
        code, out, err = self.run_cli(*common, "--path", BOUNDARY_REL)
        self.assertEqual(code, 2)
        self.assertIn("must be --one-shot", err)

        # Outside specs/ and evidence/ is refused even for a declared identity.
        code, _out, err = self.run_cli(*common, "--path", "scripts/pipeline.py", "--one-shot")
        self.assertEqual(code, 2)
        self.assertIn("outside the stage-artifact trees", err)

        # A declared identity still needs a passing verification record.
        code, _out, err = self.run_cli(*common, "--path", BOUNDARY_REL, "--one-shot")
        self.assertEqual(code, 2)
        self.assertIn("requires a passing verification record", err)

        # A note that does not cite the supplied record is dead on arrival,
        # so the writer refuses it instead of recording an unusable line.
        self.assertEqual(self.sign()[0], 0)
        self.assertEqual(self.verify()[0], 0)
        record = self.verification_files()[0]
        code, _out, err = self.run_cli(
            *common,
            "--path",
            BOUNDARY_REL,
            "--one-shot",
            "--verification",
            str(record),
            "--note",
            "acceptance verification=trust-me",
        )
        self.assertEqual(code, 2)
        self.assertIn("must cite", err)

        # The one allowed shape records a one-shot grant, citing the record.
        verification_id = json.loads(record.read_text())["verification_id"]
        code, out, err = self.run_cli(
            *common,
            "--path",
            BOUNDARY_REL,
            "--one-shot",
            "--verification",
            str(record),
            "--note",
            f"acceptance verification={verification_id}",
        )
        self.assertEqual(code, 0, out + err)

    def test_policy_edit_without_fresh_signature_is_refused(self):
        self.assertEqual(self.sign()[0], 0)
        document = json.loads((self.workspace / POLICY_REL).read_text())
        document["rules"][0]["risk_tier"] = "low"
        self.write_json(self.workspace / POLICY_REL, document)

        code, _out, err = self.verify()
        self.assertEqual(code, 1)
        self.assertIn("changed since it was signed", err)

        # Deleting the pin is not a way around it either.
        (self.workspace / "ci" / "results" / "acceptance_policy.jsonl").unlink()
        code, _out, err = self.verify()
        self.assertEqual(code, 1)
        self.assertIn("no signed acceptance row", err)

    def test_unsigned_policy_is_refused(self):
        (self.workspace / "ci" / "results" / "acceptance_policy.jsonl").unlink(missing_ok=True)
        code, _out, err = self.verify()
        self.assertEqual(code, 1)
        self.assertTrue(
            "no signed acceptance row" in err or "never signed" in err,
            err,
        )

    def test_approval_needs_a_verification_and_emits_a_dry_run_step(self):
        self.assertEqual(self.sign()[0], 0)
        code, out, err = self.approve()
        self.assertEqual(code, 3, out + err)
        payload = json.loads(out)
        self.assertEqual(payload["pending"], 1)
        result = payload["results"][0]
        self.assertEqual(result["status"], "pending-human")
        self.assertTrue(result["pending_record"].endswith(".json"))
        script = Path(result["script"])
        self.assertTrue(script.exists())
        content = script.read_text()
        self.assertIn("DRY:=1", content)
        self.assertIn("printf", content)

        preview = subprocess.run(
            [str(script)],
            cwd=self.workspace,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertTrue(
            "ligature approve" in preview.stdout or "ligature verify-stage" in preview.stdout
        )
        self.assertFalse((self.workspace / BOUNDARY_REL).exists())

    def test_tampered_verification_record_is_refused(self):
        self.assertEqual(self.sign()[0], 0)
        self.assertEqual(self.verify()[0], 0)
        path = self.verification_files()[0]
        record = json.loads(path.read_text())
        record["artifact"]["sha256"] = "sha256:" + "0" * 64
        path.write_text(json.dumps(record, indent=2) + "\n")

        code, _out, err = self.approve()
        self.assertEqual(code, 1)
        self.assertIn("unusable records", err)
        self.assertFalse((self.workspace / BOUNDARY_REL).exists())

    def test_stale_verification_after_draft_change_is_not_approved(self):
        self.assertEqual(self.sign()[0], 0)
        self.assertEqual(self.verify()[0], 0)
        draft = self.workspace / (BOUNDARY_REL + ".draft")
        data = json.loads(draft.read_text())
        data["callee_guarantees"] = ["TaskQueue.C003"]
        # A whitespace-only rewrite changes the bytes and therefore the hash.
        draft.write_text(json.dumps(data, indent=4) + "\n")

        code, out, err = self.approve()
        self.assertEqual(code, 3, out + err)
        self.assertIn("no valid verification record", out)
        self.assertFalse((self.workspace / BOUNDARY_REL).exists())

    def test_policy_hash_change_after_verification_makes_the_record_stale(self):
        self.assertEqual(self.sign()[0], 0)
        self.assertEqual(self.verify()[0], 0)
        document = json.loads((self.workspace / POLICY_REL).read_text())
        document["rules"].append(
            {
                "artifact_kind": "concept",
                "risk_tier": "low",
                "authority": "verifier-agent-allowed",
            }
        )
        # A new version makes it a real policy change.
        document["version"] = "acceptance-test@1.1"
        self.write_json(self.workspace / POLICY_REL, document)
        self.assertEqual(self.sign()[0], 0)

        code, out, err = self.approve()
        self.assertEqual(code, 3, out + err)
        self.assertIn("no valid verification record", out)
        self.assertFalse((self.workspace / BOUNDARY_REL).exists())

    def test_high_tier_rule_is_refused_by_the_signer(self):
        self.write_json(
            self.workspace / POLICY_REL,
            _policy_document(
                rules=[
                    {
                        "artifact_kind": "boundary",
                        "risk_tier": "high",
                        "authority": "verifier-agent-allowed",
                    }
                ]
            ),
        )
        code, _out, err = self.sign()
        self.assertEqual(code, 2)
        self.assertIn("always human-required", err)

    def test_a_low_callsite_rule_cannot_approve_a_c_static_draft(self):
        """Chainlink #295: a `callsite-risk-decision/low` rule is call-site
        authority only. Approving a staged C_static draft is the artifact
        lane, so it must stay human-required even at low risk."""
        c_static_rel = "crates/scheduler/c_static/report.json"
        draft = self.workspace / (c_static_rel + ".draft")
        draft.parent.mkdir(parents=True, exist_ok=True)
        self.write_json(draft, {"schema_version": "1.0", "callsites": []})
        self.write_json(
            self.workspace / POLICY_REL,
            _policy_document(
                rules=[
                    {
                        "artifact_kind": "callsite-risk-decision",
                        "risk_tier": "low",
                        "authority": "verifier-agent-allowed",
                    }
                ],
                artifact_risk_tiers=[
                    {
                        "path_glob": "crates/*/c_static/*.json",
                        "risk_tier": "low",
                    }
                ],
            ),
        )
        self.assertEqual(self.sign()[0], 0)

        code, out, err = self.approve(target=c_static_rel)
        self.assertEqual(code, 3, out + err)
        result = json.loads(out)["results"][0]
        self.assertEqual(result["status"], "pending-human")
        self.assertIn("callsite-risk-decision", result["reason"])
        self.assertIn("human-required", result["reason"])
        self.assertFalse((self.workspace / c_static_rel).exists())

    def test_no_policy_defaults_to_human_and_human_approve_still_works(self):
        (self.workspace / POLICY_REL).unlink()

        code, out, err = self.approve(policy=None)
        self.assertEqual(code, 3, out + err)
        result = json.loads(out)["results"][0]
        self.assertEqual(result["status"], "pending-human")
        self.assertIn("human-required", result["reason"])

        code, out, err = self.run_cli(
            "approve",
            str(self.workspace / BOUNDARY_REL),
            "--reviewer",
            "alice",
            "--reviewed-at",
            "2026-12-12",
        )
        self.assertEqual(code, 0, out + err)
        self.assertEqual(
            json.loads((self.workspace / BOUNDARY_REL).read_text())["review"]["reviewer"],
            "alice",
        )

    def test_batch_approval_continues_after_a_human_required_artifact(self):
        self.assertEqual(self.sign()[0], 0)
        # A concept spec draft (human-required: the policy only allows boundary)
        # and the boundary draft in one batch.
        concept = (self.workspace / CONCEPT_REL).read_text()
        (self.workspace / (CONCEPT_REL + ".draft")).write_text(concept)
        self.assertEqual(self.verify(target=BOUNDARY_REL)[0], 0)
        self.assertEqual(self.verify(target=CONCEPT_REL)[0], 0)

        code, out, err = self.run_cli(
            "approve-stage",
            "stage-3",
            "--issue",
            "283",
            "--artifact",
            BOUNDARY_REL,
            "--artifact",
            CONCEPT_REL,
            "--approver",
            VERIFIER,
            "--approver-run",
            "run-verifier",
            "--policy",
            POLICY_REL,
            "--reviewed-at",
            "2026-12-12",
            "--json",
        )
        self.assertEqual(code, 3, out + err)
        payload = json.loads(out)
        statuses = {result["artifact"]: result["status"] for result in payload["results"]}
        self.assertEqual(statuses[BOUNDARY_REL], "approved")
        self.assertEqual(statuses[CONCEPT_REL], "pending-human")
        self.assertTrue((self.workspace / BOUNDARY_REL).exists())
        self.assertTrue((self.workspace / (CONCEPT_REL + ".draft")).exists())

    # -- chainlink #284 negative tests ---------------------------------------
    def test_refused_approval_leaves_no_active_grant(self):
        """F2: a validation refusal must happen before a grant is issued, and
        repeating the refusal must still leave zero active grants."""
        self.assertEqual(self.sign()[0], 0)
        draft = self.workspace / (BOUNDARY_REL + ".draft")
        data = json.loads(draft.read_text())
        data.pop("boundary_id", None)
        draft.write_text(json.dumps(data, indent=2) + "\n")
        self.synthetic_verification(draft=draft, target_rel=BOUNDARY_REL)

        for _attempt in range(2):
            code, out, err = self.approve()
            self.assertEqual(code, 3, out + err)
            self.assertIn("refused", out + err)
            ledger = write_authorization.read_grant_ledger(self.workspace)
            self.assertEqual(
                ledger.active_grants(
                    issue=283,
                    verifiers=frozenset({VERIFIER}),
                    verification_ids=write_authorization.passing_verification_ids(self.workspace),
                ),
                [],
            )

    def test_grant_is_revoked_when_promotion_fails_after_issuance(self):
        """F2: if the promotion still fails after the grant exists, the reader
        must see it revoked rather than live."""
        self.assertEqual(self.sign()[0], 0)
        self.assertEqual(self.verify()[0], 0)

        with mock.patch.object(
            pipeline,
            "checkpoint_approve",
            side_effect=pipeline.ApprovalRefused("simulated promotion failure"),
        ):
            code, out, err = self.approve()
        self.assertEqual(code, 3, out + err)

        ledger = write_authorization.read_grant_ledger(self.workspace)
        statuses = [
            status
            for _, status in ledger.statuses(
                issue=283,
                verifiers=frozenset({VERIFIER}),
                verification_ids=write_authorization.passing_verification_ids(self.workspace),
            )
        ]
        self.assertEqual(statuses, ["revoked"])
        self.assertEqual(
            ledger.active_grants(
                issue=283,
                verifiers=frozenset({VERIFIER}),
                verification_ids=write_authorization.passing_verification_ids(self.workspace),
            ),
            [],
        )

    # -- chainlink #286: partial state, revocation failures, stale records ----
    def test_a_review_log_failure_after_promotion_is_a_partial_state(self):
        """`approve()` writes the target and deletes the draft before appending
        the review log. An OSError there must be reported as a promoted-but-
        unaudited partial state, not as a refused approval."""
        self.assertEqual(self.sign()[0], 0)
        self.assertEqual(self.verify()[0], 0)
        target = self.workspace / BOUNDARY_REL

        def promote_then_fail(
            draft_path, target_path, *, reviewer, reviewed_at, review_log, validate_fn
        ):
            data = json.loads(draft_path.read_text())
            data["review"] = {"reviewer": reviewer, "reviewed_at": reviewed_at}
            target_path.write_text(json.dumps(data, indent=2) + "\n")
            draft_path.unlink()
            raise OSError("simulated review-log append failure")

        with mock.patch.object(pipeline, "checkpoint_approve", side_effect=promote_then_fail):
            code, out, err = self.approve()
        self.assertEqual(code, 1, out + err)
        result = json.loads(out)["results"][0]
        self.assertEqual(result["status"], "failed")
        self.assertIn("partial state", result["reason"])
        self.assertIn("promoted", result["reason"])
        self.assertTrue(target.exists())
        self.assertFalse((self.workspace / (BOUNDARY_REL + ".draft")).exists())
        self.assertFalse(
            (self.workspace / "ci" / "results" / "acceptance_approvals.jsonl").exists()
        )
        ledger = write_authorization.read_grant_ledger(self.workspace)
        self.assertEqual(
            [
                status
                for _, status in ledger.statuses(
                    issue=283,
                    verifiers=frozenset({VERIFIER}),
                    verification_ids=write_authorization.passing_verification_ids(self.workspace),
                )
            ],
            ["revoked"],
        )

    def test_a_concurrent_draft_edit_is_restored_not_promoted(self):
        """`approve()` re-reads the draft, so a change between validation and
        promotion can reach the target. The pipeline must restore the
        pre-promotion target instead of claiming an approval for bytes no
        validator saw."""
        self.assertEqual(self.sign()[0], 0)
        self.assertEqual(self.verify()[0], 0)
        target = self.workspace / BOUNDARY_REL

        def promote_edited(
            draft_path, target_path, *, reviewer, reviewed_at, review_log, validate_fn
        ):
            data = json.loads(draft_path.read_text())
            data["review"] = {"reviewer": reviewer, "reviewed_at": reviewed_at}
            data["boundary_id"] = "edited_after_validation"
            target_path.write_text(json.dumps(data, indent=2) + "\n")
            draft_path.unlink()

        with mock.patch.object(pipeline, "checkpoint_approve", side_effect=promote_edited):
            code, out, err = self.approve()
        self.assertEqual(code, 1, out + err)
        result = json.loads(out)["results"][0]
        self.assertEqual(result["status"], "failed")
        self.assertIn("restored", result["reason"])
        self.assertIn("partial state", result["reason"])
        # The artifact did not exist before, so restoring removes it.
        self.assertFalse(target.exists())
        self.assertFalse(
            (self.workspace / "ci" / "results" / "acceptance_approvals.jsonl").exists()
        )
        ledger = write_authorization.read_grant_ledger(self.workspace)
        self.assertEqual(
            [
                status
                for _, status in ledger.statuses(
                    issue=283,
                    verifiers=frozenset({VERIFIER}),
                    verification_ids=write_authorization.passing_verification_ids(self.workspace),
                )
            ],
            ["revoked"],
        )

    def test_a_failed_revocation_is_reported_with_the_still_active_grant(self):
        """A withdrawal that itself fails must not be swallowed, and must not
        abort the batch: the result names the grant that is still live."""
        self.assertEqual(self.sign()[0], 0)
        self.assertEqual(self.verify()[0], 0)
        with (
            mock.patch.object(
                pipeline,
                "checkpoint_approve",
                side_effect=pipeline.ApprovalRefused("simulated promotion failure"),
            ),
            mock.patch.object(
                pipeline.write_authorization,
                "revoke_grant",
                side_effect=OSError("simulated read-only ledger"),
            ),
        ):
            code, out, err = self.approve()
        self.assertEqual(code, 3, out + err)
        result = json.loads(out)["results"][0]
        self.assertEqual(result["status"], "pending-human")
        self.assertIn("still active", result["reason"])
        self.assertRegex(result["active_grant_id"], r"^GW-[0-9a-f]+$")

    def test_a_failed_revocation_on_a_restore_path_does_not_abort(self):
        """The hash-mismatch branch used to call `revoke_grant()` outside any
        except; an OSError there aborted the whole command."""
        self.assertEqual(self.sign()[0], 0)
        self.assertEqual(self.verify()[0], 0)

        def promote_edited(
            draft_path, target_path, *, reviewer, reviewed_at, review_log, validate_fn
        ):
            data = json.loads(draft_path.read_text())
            data["review"] = {"reviewer": reviewer, "reviewed_at": reviewed_at}
            data["boundary_id"] = "edited_after_validation"
            target_path.write_text(json.dumps(data, indent=2) + "\n")
            draft_path.unlink()

        with (
            mock.patch.object(pipeline, "checkpoint_approve", side_effect=promote_edited),
            mock.patch.object(
                pipeline.write_authorization,
                "revoke_grant",
                side_effect=OSError("simulated read-only ledger"),
            ),
        ):
            code, out, err = self.approve()
        self.assertEqual(code, 1, out + err)
        result = json.loads(out)["results"][0]
        self.assertEqual(result["status"], "failed")
        self.assertIn("still active", result["reason"])
        self.assertRegex(result["active_grant_id"], r"^GW-[0-9a-f]+$")
        self.assertFalse((self.workspace / BOUNDARY_REL).exists())

    def test_passing_verification_ids_requires_the_current_policy_and_draft(self):
        """Chainlink #286: a passing record only backs a grant while the
        policy it pinned and the draft it hashed are still current."""
        self.assertEqual(self.sign()[0], 0)
        self.assertEqual(self.verify()[0], 0)
        record = json.loads(self.verification_files()[0].read_text())
        mapping = write_authorization.passing_verification_ids(self.workspace)
        self.assertIn(record["verification_id"], mapping)
        backing = mapping[record["verification_id"]]
        self.assertEqual(backing.path, BOUNDARY_REL)
        self.assertEqual(backing.verifier, VERIFIER)
        self.assertEqual(backing.artifact_sha256, record["artifact"]["sha256"])
        self.assertEqual(backing.policy_sha256, record["policy"]["sha256"])

        draft = self.workspace / (BOUNDARY_REL + ".draft")
        original = draft.read_bytes()
        draft.write_bytes(original + b"\n")
        self.assertEqual(write_authorization.passing_verification_ids(self.workspace), {})
        draft.write_bytes(original)
        self.assertIn(
            record["verification_id"],
            write_authorization.passing_verification_ids(self.workspace),
        )

        document = json.loads((self.workspace / POLICY_REL).read_text())
        document["version"] = "acceptance-test@1.1"
        self.write_json(self.workspace / POLICY_REL, document)
        self.assertEqual(self.sign()[0], 0)
        self.assertEqual(write_authorization.passing_verification_ids(self.workspace), {})

    def test_a_grant_citing_another_verifiers_record_for_the_same_path_is_inert(self):
        """Chainlink #286: the id->path mapping let a hand-appended grant by
        one verifier borrow another verifier's passing record for the same
        path. The record's verifier must be the grant's issuer."""
        self.assertEqual(self.sign()[0], 0)
        self.assertEqual(self.verify()[0], 0)
        record = json.loads(self.verification_files()[0].read_text())
        descriptor = json.loads(self.descriptor_path.read_text())
        descriptor["write_set"]["authorized_verifiers"] = [VERIFIER, "verifier-02"]
        self.write_json(self.descriptor_path, descriptor)

        def statuses():
            ledger = write_authorization.read_grant_ledger(self.workspace)
            return [
                status
                for _, status in ledger.statuses(
                    issue=283,
                    verifiers=frozenset({VERIFIER, "verifier-02"}),
                    verification_ids=write_authorization.passing_verification_ids(self.workspace),
                )
            ]

        self.append_grant(
            path=BOUNDARY_REL, issuer=VERIFIER, verification_id=record["verification_id"]
        )
        self.assertEqual(statuses(), ["active"])
        self.append_grant(
            path=BOUNDARY_REL, issuer="verifier-02", verification_id=record["verification_id"]
        )
        self.assertEqual(statuses(), ["active", "no-verification-record"])

    def test_a_grant_citing_a_human_required_artifact_record_is_inert(self):
        """The writer refuses a verifier-agent grant for a human-required
        kind/tier; a hand-appended grant must not read that policy decision
        away, even with a genuine passing record for the same path."""
        self.assertEqual(self.sign()[0], 0)
        concept = (self.workspace / CONCEPT_REL).read_text()
        (self.workspace / (CONCEPT_REL + ".draft")).write_text(concept)
        self.assertEqual(self.verify(target=CONCEPT_REL)[0], 0)
        record = json.loads(self.verification_files()[0].read_text())
        self.append_grant(
            path=CONCEPT_REL, issuer=VERIFIER, verification_id=record["verification_id"]
        )
        ledger = write_authorization.read_grant_ledger(self.workspace)
        self.assertEqual(
            [
                status
                for _, status in ledger.statuses(
                    issue=283,
                    verifiers=frozenset({VERIFIER}),
                    verification_ids=write_authorization.passing_verification_ids(self.workspace),
                )
            ],
            ["no-verification-record"],
        )

    def test_a_callsite_rule_cannot_issue_a_direct_verifier_grant(self):
        """Chainlink #295: write_authorization asks in the artifact lane, so a
        `callsite-risk-decision/low` rule cannot mint or back a draft grant --
        even when a hand-built record names that kind for a spec path."""
        self.write_json(
            self.workspace / POLICY_REL,
            _policy_document(
                rules=[
                    {
                        "artifact_kind": "callsite-risk-decision",
                        "risk_tier": "low",
                        "authority": "verifier-agent-allowed",
                    }
                ],
                artifact_risk_tiers=[],
            ),
        )
        self.assertEqual(self.sign()[0], 0)
        record = self.synthetic_verification(
            draft=self.workspace / (BOUNDARY_REL + ".draft"),
            target_rel=BOUNDARY_REL,
            kind="callsite-risk-decision",
            risk_tier="low",
        )
        descriptor = json.loads(self.descriptor_path.read_text())
        with self.assertRaisesRegex(
            write_authorization.WriteAuthorizationError,
            "not verifier-agent-allowed",
        ):
            write_authorization.authorize_write(
                self.workspace,
                issue=283,
                path=BOUNDARY_REL,
                op=write_authorization.OP_WRITE,
                issuer=VERIFIER,
                issuer_kind=write_authorization.ISSUER_KIND_VERIFIER_AGENT,
                one_shot=True,
                note=f"acceptance verification={record['verification_id']}",
                descriptor=descriptor,
                verification_record=record,
            )
        self.assertNotIn(
            record["verification_id"],
            write_authorization.passing_verification_ids(self.workspace, descriptor),
        )

    def test_authorize_write_refuses_a_verifier_note_that_omits_the_record_id(self):
        """Chainlink #286: such a grant is dead on arrival for the reader, so
        the writer refuses it instead of recording an unusable line."""
        self.assertEqual(self.sign()[0], 0)
        self.assertEqual(self.verify()[0], 0)
        record = json.loads(self.verification_files()[0].read_text())
        descriptor = json.loads(self.descriptor_path.read_text())
        with self.assertRaises(write_authorization.WriteAuthorizationError) as raised:
            write_authorization.authorize_write(
                self.workspace,
                issue=283,
                path=BOUNDARY_REL,
                op=write_authorization.OP_WRITE,
                issuer=VERIFIER,
                issuer_kind=write_authorization.ISSUER_KIND_VERIFIER_AGENT,
                one_shot=True,
                note="acceptance verification=trust-me",
                descriptor=descriptor,
                verification_record=record,
            )
        self.assertIn(record["verification_id"], str(raised.exception))
        self.assertFalse(
            (self.workspace / write_authorization.GRANT_LEDGER_REL).exists()
        )

    def test_verify_stage_refuses_a_tier_lower_than_the_signed_policy(self):
        """F3: the caller cannot choose a lower tier than the policy maps."""
        self.write_json(
            self.workspace / POLICY_REL,
            _policy_document(
                artifact_risk_tiers=[
                    {
                        "path_glob": "crates/*/specs/_boundaries/*.json",
                        "risk_tier": "high",
                    }
                ]
            ),
        )
        self.assertEqual(self.sign()[0], 0)
        code, out, err = self.verify(risk_tier="low")
        self.assertEqual(code, 1, out + err)
        self.assertIn("less conservative", out + err)
        self.assertEqual(self.verification_files(), [])

    def test_unmapped_artifact_derives_the_default_high_tier(self):
        """F3: the policy default is high, not the old blanket medium."""
        self.assertEqual(self.sign()[0], 0)
        concept = (self.workspace / CONCEPT_REL).read_text()
        (self.workspace / (CONCEPT_REL + ".draft")).write_text(concept)
        self.assertEqual(self.verify(target=CONCEPT_REL)[0], 0)

        code, out, err = self.approve(target=CONCEPT_REL)
        self.assertEqual(code, 3, out + err)
        result = json.loads(out)["results"][0]
        self.assertEqual(result["status"], "pending-human")
        self.assertIn("high risk", result["reason"])

    def test_high_bridge_cannot_be_approved_by_claiming_low(self):
        """F3: a high-mapped bridge stays human-required even when the caller
        passes --risk-tier low; the claim is refused, not silently honored."""
        bridge_rel = "crates/scheduler/specs/_bridges/BR-SCHED-TQ-001.json"
        fixture = (
            ROOT
            / "tests"
            / "fixtures"
            / "bridges"
            / "valid"
            / "specs"
            / "_bridges"
            / "BR-SCHED-TQ-001.json"
        )
        draft = self.workspace / (bridge_rel + ".draft")
        draft.parent.mkdir(parents=True, exist_ok=True)
        draft.write_text(fixture.read_text())
        self.write_json(
            self.workspace / POLICY_REL,
            _policy_document(
                artifact_risk_tiers=[
                    {
                        "path_glob": "crates/*/specs/_bridges/*.json",
                        "risk_tier": "high",
                    }
                ]
            ),
        )
        self.assertEqual(self.sign()[0], 0)

        code, out, err = self.approve(target=bridge_rel, risk_tier="low")
        self.assertEqual(code, 1, out + err)
        self.assertIn("less conservative", out + err)
        self.assertFalse((self.workspace / bridge_rel).exists())

    def test_pending_human_script_keeps_reviewer_literal_in_dry_run(self):
        """F4: `$REVIEWER` must not be expanded at assignment under set -eu."""
        artifact = "crates/scheduler/specs/x$y`z.json"
        command = f'printf "%s\\n" "$REVIEWER" {shlex.quote(artifact)}'
        _record, script = acceptance_policy.write_pending_step(
            self.workspace,
            stage="stage-3",
            artifact_path=artifact,
            artifact_sha256="sha256:" + "0" * 64,
            reason="test",
            command=command,
            policy=None,
            directory=self.workspace / "tmp-pending",
        )
        env = {key: value for key, value in os.environ.items() if key != "REVIEWER"}
        env["DRY"] = "1"
        preview = subprocess.run(
            ["sh", str(script)],
            cwd=self.workspace,
            capture_output=True,
            text=True,
            check=False,
            env=env,
        )
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertIn("$REVIEWER", preview.stdout)
        self.assertIn(artifact, preview.stdout)

        env["DRY"] = "0"
        env["REVIEWER"] = 'a"b'
        executed = subprocess.run(
            ["sh", str(script)],
            cwd=self.workspace,
            capture_output=True,
            text=True,
            check=False,
            env=env,
        )
        self.assertEqual(executed.returncode, 0, executed.stderr)
        self.assertEqual(executed.stdout.splitlines(), ['a"b', artifact])

    # -- chainlink #285 negative tests ---------------------------------------
    def test_tampered_policy_signature_is_refused(self):
        self.assertEqual(self.sign()[0], 0)
        forged = self.ssh_sign(b"a different message entirely")
        self.rewrite_latest_policy_row(lambda row: row.update(signature=forged))

        code, out, err = self.verify()
        self.assertEqual(code, 1, out + err)
        self.assertIn("does not verify", err)
        self.assertEqual(self.verification_files(), [])

        # A re-sign repairs a row whose signature no longer verifies; the
        # human's fresh signature is appended and the policy becomes usable.
        code, out, err = self.sign()
        self.assertEqual(code, 0, out + err)
        code, out, err = self.verify()
        self.assertEqual(code, 0, out + err)

    def test_wrong_namespace_signature_is_refused_at_signing(self):
        payload = self.expected_policy_payload()
        with tempfile.TemporaryDirectory() as raw:
            signature = Path(raw) / "policy.sig"
            signature.write_text(self.ssh_sign(payload, namespace="not-ligature-policy"))
            code, _out, err = self.sign(signature=signature)
        self.assertEqual(code, 2, err)
        self.assertIn("does not verify", err)
        self.assertFalse(
            (self.workspace / acceptance_policy.POLICY_LEDGER_REL).exists()
        )

    def test_unknown_signer_is_refused_at_signing(self):
        payload = self.expected_policy_payload()
        with tempfile.TemporaryDirectory() as raw:
            other_key = Path(raw) / "other-key"
            subprocess.run(
                [SSH_KEYGEN, "-q", "-t", "ed25519", "-N", "", "-f", str(other_key)],
                check=True,
            )
            signature = Path(raw) / "policy.sig"
            signature.write_text(self.ssh_sign(payload, key=other_key))
            code, _out, err = self.sign(signature=signature)
        self.assertEqual(code, 2, err)
        self.assertIn("does not verify", err)
        self.assertFalse(
            (self.workspace / acceptance_policy.POLICY_LEDGER_REL).exists()
        )

    def test_missing_ssh_keygen_fails_closed(self):
        with mock.patch.object(acceptance_policy, "ssh_keygen_path", return_value=None):
            code, _out, err = self.sign()
            self.assertEqual(code, 2, err)
            self.assertIn("ssh-keygen", err)
            self.assertFalse(
                (self.workspace / acceptance_policy.POLICY_LEDGER_REL).exists()
            )

        self.assertEqual(self.sign()[0], 0)
        with mock.patch.object(acceptance_policy, "ssh_keygen_path", return_value=None):
            code, _out, err = self.verify()
        self.assertEqual(code, 1, err)
        self.assertIn("ssh-keygen", err)
        self.assertEqual(self.verification_files(), [])

    def test_same_os_user_verification_is_not_approvable(self):
        self.assertEqual(self.sign()[0], 0)
        with (
            mock.patch.object(
                acceptance_policy, "file_owner_identity", return_value=dict(AUTHOR_OS)
            ),
            mock.patch.object(
                acceptance_policy, "current_os_identity", return_value=dict(AUTHOR_OS)
            ),
        ):
            code, out, err = self.verify()
            self.assertEqual(code, 0, out + err)
            record = json.loads(self.verification_files()[0].read_text())
            self.assertEqual(record["author"]["uid"], AUTHOR_OS["uid"])
            self.assertEqual(record["verifier"]["uid"], AUTHOR_OS["uid"])

            code, out, err = self.approve()
        self.assertEqual(code, 3, out + err)
        self.assertIn("same OS user", out)
        result = json.loads(out)["results"][0]
        self.assertEqual(result["reason_code"], "same-user")
        # #288: doctor --strict reports the deployment, it does not fix a
        # same-user verification; the pending action must be a re-verify.
        self.assertNotIn("doctor acceptance --strict", Path(result["script"]).read_text())
        self.assertIn("verify-stage", Path(result["script"]).read_text())
        self.assertFalse((self.workspace / BOUNDARY_REL).exists())
        self.assertFalse(
            (self.workspace / "ci" / "results" / "acceptance_approvals.jsonl").exists()
        )

    def test_legacy_hash_only_policy_row_requires_a_re_sign(self):
        # The old signing command stamped the review block and wrote a
        # self-hash row. Reproduce that state, then show it is no longer
        # authority until it is re-signed with ssh-keygen.
        document = json.loads((self.workspace / POLICY_REL).read_text())
        document["review"] = {"reviewer": "alice", "reviewed_at": "2026-12-12"}
        self.write_json(self.workspace / POLICY_REL, document)
        ledger = self.workspace / acceptance_policy.POLICY_LEDGER_REL
        ledger.parent.mkdir(parents=True, exist_ok=True)
        # The pre-#285 row: a self-hash acceptance with no SSH signature.
        ledger.write_text(
            json.dumps(
                {
                    "kind": acceptance_policy.POLICY_KIND,
                    "schema_version": acceptance_policy.LEGACY_POLICY_LEDGER_SCHEMA_VERSION,
                    "policy_path": POLICY_REL,
                    "policy_sha256": "sha256:" + "0" * 64,
                    "policy_id": "AP-acceptance-test",
                    "policy_version": "acceptance-test@1.0",
                    "reviewer": "alice",
                    "reviewed_at": "2026-12-12",
                    "acceptance_hash": "sha256:" + "1" * 64,
                    "logged_at": "2026-12-12T00:00:00+00:00",
                },
                sort_keys=True,
            )
            + "\n"
        )
        code, _out, err = self.verify()
        self.assertEqual(code, 1, err)
        self.assertIn("legacy", err)
        self.assertIn("re-sign", err)

        self.assertEqual(self.sign()[0], 0)
        code, out, err = self.verify()
        self.assertEqual(code, 0, out + err)


@unittest.skipUnless(SSH_KEYGEN, "ssh-keygen is required for policy signing tests")
class Acceptance287HardeningTest(AcceptanceFixture):
    """Chainlink #287: anchor the signer list, enforce uid separation on every
    grant path, tolerate legacy records, and refuse symlinked drafts."""

    def test_forged_row_with_its_own_signer_list_fails_the_descriptor_anchor(self):
        self.assertEqual(self.sign()[0], 0)
        with tempfile.TemporaryDirectory() as raw:
            attacker_key = Path(raw) / "attacker-key"
            subprocess.run(
                [SSH_KEYGEN, "-q", "-t", "ed25519", "-N", "", "-f", str(attacker_key)],
                check=True,
            )
            public = Path(str(attacker_key) + ".pub").read_text().split()
            attacker_signers = f"alice {public[0]} {public[1]}\n"
            payload = self.expected_policy_payload(allowed_signers=attacker_signers)
            forged = self.ssh_sign(payload, key=attacker_key)

            def mutate(row):
                row["allowed_signers"] = attacker_signers
                row["allowed_signers_sha256"] = acceptance_policy.sha256_text(attacker_signers)
                row["signature"] = forged

            self.rewrite_latest_policy_row(mutate)

        code, _out, err = self.verify()
        self.assertEqual(code, 1, err)
        self.assertIn("anchor", err)
        self.assertEqual(self.verification_files(), [])

    def test_authorize_write_and_grant_reader_enforce_uid_separation(self):
        self.assertEqual(self.sign()[0], 0)
        draft = self.workspace / (BOUNDARY_REL + ".draft")
        record = self.synthetic_verification(
            draft=draft,
            target_rel=BOUNDARY_REL,
            author_uid=1000,
            author_username="author",
            verifier_uid=1000,
            verifier_username="author",
        )
        self.assertEqual(
            write_authorization.passing_verification_ids(self.workspace),
            {},
        )
        descriptor = json.loads(self.descriptor_path.read_text())
        with self.assertRaises(write_authorization.WriteAuthorizationError) as raised:
            write_authorization.authorize_write(
                self.workspace,
                issue=283,
                path=BOUNDARY_REL,
                op=write_authorization.OP_WRITE,
                issuer=VERIFIER,
                issuer_kind=write_authorization.ISSUER_KIND_VERIFIER_AGENT,
                one_shot=True,
                note=f"acceptance verification={record['verification_id']}",
                descriptor=descriptor,
                verification_record=record,
            )
        self.assertIn("same OS user", str(raised.exception))

    def test_legacy_verification_records_are_skipped_not_fatal(self):
        self.assertEqual(self.sign()[0], 0)
        draft = self.workspace / (BOUNDARY_REL + ".draft")
        record = self.synthetic_verification(draft=draft, target_rel=BOUNDARY_REL)
        for path in self.verification_files():
            path.unlink()
        record.pop("logged_at", None)
        for side in ("author", "verifier"):
            record[side].pop("uid", None)
            record[side].pop("username", None)
        record["verification_id"] = acceptance_policy.legacy_verification_id_for(record)
        record["record_sha256"] = acceptance_policy.verification_record_hash(record)
        path = acceptance_policy.verification_path(self.workspace, record)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n")
        self.assertEqual(write_authorization.passing_verification_ids(self.workspace), {})

        # The legacy file is readable and skipped; the batch is pending a
        # human, not failed as an unusable verification directory.
        code, out, err = self.approve()
        self.assertEqual(code, 3, out + err)
        self.assertIn("predates", out)
        self.assertNotIn("unusable records", err)
        self.assertFalse((self.workspace / BOUNDARY_REL).exists())

        # A fresh verify-stage record replaces it as authority.
        self.assertEqual(self.verify()[0], 0)
        code, out, err = self.approve()
        self.assertEqual(code, 0, out + err)
        self.assertTrue((self.workspace / BOUNDARY_REL).exists())

    def test_symlink_draft_is_refused(self):
        self.assertEqual(self.sign()[0], 0)
        draft = self.workspace / (BOUNDARY_REL + ".draft")
        real = self.workspace / "real-boundary.json"
        real.write_bytes(draft.read_bytes())
        draft.unlink()
        draft.symlink_to(real)

        code, _out, err = self.verify()
        self.assertEqual(code, 1, err)
        self.assertIn("symbolic link", _out + err)
        self.assertEqual(self.verification_files(), [])

    def test_print_signing_payload_and_signature_round_trip(self):
        expected = self.expected_policy_payload()
        with mock.patch.object(acceptance_policy, "ssh_keygen_path", return_value=None):
            code, out, err = self.run_cli(
                "sign-acceptance-policy",
                "--reviewer",
                "alice",
                "--reviewed-at",
                "2026-12-12",
                "--policy",
                POLICY_REL,
                "--allowed-signers",
                str(self.allowed_signers_path),
                "--signer",
                "alice",
                "--print-signing-payload",
            )
        self.assertEqual(code, 0, err)
        self.assertEqual(out.encode("utf-8"), expected)
        self.assertFalse(
            (self.workspace / acceptance_policy.POLICY_LEDGER_REL).exists()
        )

        with tempfile.TemporaryDirectory() as raw:
            signature = Path(raw) / "policy.sig"
            signature.write_text(self.ssh_sign(out.encode("utf-8")))
            code, out, err = self.run_cli(
                "sign-acceptance-policy",
                "--reviewer",
                "alice",
                "--reviewed-at",
                "2026-12-12",
                "--policy",
                POLICY_REL,
                "--allowed-signers",
                str(self.allowed_signers_path),
                "--signer",
                "alice",
                "--signature",
                str(signature),
            )
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.verify()[0], 0)

    def test_signer_automation_identity_is_refused(self):
        code, _out, err = self.sign(signer=VERIFIER)
        self.assertEqual(code, 2)
        self.assertIn("automation identity", err)

    def test_relative_signing_inputs_resolve_against_cwd(self):
        previous = os.getcwd()
        try:
            os.chdir(self.workspace)
            code, out, err = self.run_cli(
                "sign-acceptance-policy",
                "--reviewer",
                "alice",
                "--policy",
                POLICY_REL,
                "--allowed-signers",
                ALLOWED_SIGNERS_REL,
                "--signer",
                "alice",
                "--signing-key",
                SIGNING_KEY_REL,
            )
        finally:
            os.chdir(previous)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.verify()[0], 0)

    def test_policy_load_is_cached_in_process(self):
        self.assertEqual(self.sign()[0], 0)
        descriptor = json.loads(self.descriptor_path.read_text())
        acceptance_policy.clear_policy_cache()
        with mock.patch.object(
            acceptance_policy,
            "verify_policy_signature",
            wraps=acceptance_policy.verify_policy_signature,
        ) as verify:
            first = acceptance_policy.load_policy(
                self.workspace, descriptor, policy_path=self.workspace / POLICY_REL
            )
            second = acceptance_policy.load_policy(
                self.workspace, descriptor, policy_path=self.workspace / POLICY_REL
            )
        self.assertEqual(verify.call_count, 1)
        self.assertIs(first, second)

    def test_grant_status_reports_missing_ssh_keygen(self):
        self.assertEqual(self.sign()[0], 0)
        self.assertEqual(self.verify()[0], 0)
        record = json.loads(self.verification_files()[0].read_text())
        self.append_grant(
            path=BOUNDARY_REL, issuer=VERIFIER, verification_id=record["verification_id"]
        )
        with mock.patch.object(acceptance_policy, "ssh_keygen_path", return_value=None):
            backing = write_authorization.passing_verification_ids(self.workspace)
            self.assertEqual(backing, {})
            self.assertTrue(backing.ssh_keygen_unavailable)
            ledger = write_authorization.read_grant_ledger(self.workspace)
            statuses = [
                status
                for _, status in ledger.statuses(
                    issue=283,
                    verifiers=frozenset({VERIFIER}),
                    verification_ids=backing,
                )
            ]
        self.assertEqual(statuses, ["ssh-keygen-unavailable"])


@unittest.skipUnless(SSH_KEYGEN, "ssh-keygen is required for policy signing tests")
class Acceptance288HardeningTest(AcceptanceFixture):
    """Chainlink #288: a re-run as another uid writes its own record, the
    legacy id shape is bounded, print mode pins its stamp, separation
    refusals carry a code, and the write path trusts the stored record."""

    def test_rerun_as_separated_uid_writes_a_new_record(self):
        self.assertEqual(self.sign()[0], 0)
        draft = self.workspace / (BOUNDARY_REL + ".draft")
        same_user = self.synthetic_verification(
            draft=draft,
            target_rel=BOUNDARY_REL,
            author_uid=1000,
            author_username="author",
            verifier_uid=1002,
            verifier_username="verifier-other",
        )
        self.assertEqual(len(self.verification_files()), 1)

        separated = self.synthetic_verification(
            draft=draft,
            target_rel=BOUNDARY_REL,
            author_uid=1000,
            author_username="author",
            verifier_uid=1001,
            verifier_username="verifier",
        )
        # #287 removed the uid fields from the id, so two separated verifier
        # uids share an id; the evidence still changes the self-hash. The old
        # writer returned the existing file and dropped this run.
        self.assertEqual(same_user["verification_id"], separated["verification_id"])
        self.assertNotEqual(same_user["record_sha256"], separated["record_sha256"])
        files = self.verification_files()
        self.assertEqual(len(files), 2)
        self.assertEqual(
            {json.loads(path.read_text())["record_sha256"] for path in files},
            {same_user["record_sha256"], separated["record_sha256"]},
        )

        # The separated record is the authority, so approve-stage succeeds.
        code, out, err = self.approve()
        self.assertEqual(code, 0, out + err)
        self.assertTrue((self.workspace / BOUNDARY_REL).exists())

    def test_second_conflicting_record_for_one_uid_refuses_to_overwrite(self):
        self.assertEqual(self.sign()[0], 0)
        draft = self.workspace / (BOUNDARY_REL + ".draft")
        first = self.synthetic_verification(
            draft=draft,
            target_rel=BOUNDARY_REL,
            verifier_uid=1001,
            verifier_username="verifier",
        )
        # A different username is outside the derived id but inside the
        # record hash, so this collides with the same uid-derived filename
        # while carrying different evidence.
        second = json.loads(json.dumps(first))
        second.pop("logged_at", None)
        second["verifier"]["username"] = "another-name"
        second["record_sha256"] = acceptance_policy.verification_record_hash(second)
        self.assertEqual(first["verification_id"], second["verification_id"])
        acceptance_policy.write_verification_record(self.workspace, second)
        # A third, different body for the same id and uid hits the written
        # alternative and must refuse with the stale-record remedy.
        third = json.loads(json.dumps(second))
        third["verifier"]["username"] = "third-name"
        third["record_sha256"] = acceptance_policy.verification_record_hash(third)
        with self.assertRaises(acceptance_policy.AcceptanceError) as raised:
            acceptance_policy.write_verification_record(self.workspace, third)
        self.assertIn("remove the stale record", str(raised.exception))

    def test_print_signing_payload_pins_the_stamp_and_rejects_signing_inputs(self):
        common = [
            "sign-acceptance-policy",
            "--reviewer",
            "alice",
            "--policy",
            POLICY_REL,
            "--allowed-signers",
            str(self.allowed_signers_path),
            "--signer",
            "alice",
            "--print-signing-payload",
        ]
        code, out, err = self.run_cli(*common)
        self.assertEqual(code, 0, err)
        self.assertIn("reviewed-at:", err)
        self.assertIn("pass the same --reviewed-at", err)
        import re

        stamp = re.search(r"reviewed-at: (\d{4}-\d{2}-\d{2})", err).group(1)
        self.assertIn(f'"reviewed_at":"{stamp}"', out)
        self.assertFalse(
            (self.workspace / acceptance_policy.POLICY_LEDGER_REL).exists()
        )

        code, _out, err = self.run_cli(
            *common, "--signing-key", str(self.signing_key_path)
        )
        self.assertEqual(code, 2, err)
        self.assertIn("cannot be combined", err)

        code, _out, err = self.run_cli(*common, "--signature", "/tmp/not-a-signature")
        self.assertEqual(code, 2, err)
        self.assertIn("cannot be combined", err)

    def test_os_separation_error_returns_structured_codes(self):
        legacy = acceptance_policy.os_separation_error({}, {}, {"uid": 1001})
        self.assertEqual(legacy.code, acceptance_policy.SEPARATION_LEGACY)
        same_user = acceptance_policy.os_separation_error(
            {"uid": 1000}, {"uid": 1000}, {"uid": 1000}
        )
        self.assertEqual(same_user.code, acceptance_policy.SEPARATION_SAME_USER)
        approving_as_author = acceptance_policy.os_separation_error(
            {"uid": 1000}, {"uid": 1001}, {"uid": 1000}
        )
        self.assertEqual(
            approving_as_author.code, acceptance_policy.SEPARATION_SAME_USER
        )
        wrong_approver = acceptance_policy.os_separation_error(
            {"uid": 1000}, {"uid": 1001}, {"uid": 1002}
        )
        self.assertEqual(
            wrong_approver.code, acceptance_policy.SEPARATION_WRONG_APPROVER
        )
        self.assertIsNone(
            acceptance_policy.os_separation_error(
                {"uid": 1000}, {"uid": 1001}, {"uid": 1001}
            )
        )

    def test_authorize_write_refuses_a_record_not_stored_on_disk(self):
        self.assertEqual(self.sign()[0], 0)
        self.assertEqual(self.verify()[0], 0)
        record = json.loads(self.verification_files()[0].read_text())
        forged = json.loads(json.dumps(record))
        forged["verifier"]["uid"] = 1002
        forged["verifier"]["username"] = "forged-verifier"
        forged["record_sha256"] = acceptance_policy.verification_record_hash(forged)
        descriptor = json.loads(self.descriptor_path.read_text())
        with self.assertRaises(write_authorization.WriteAuthorizationError) as raised:
            write_authorization.authorize_write(
                self.workspace,
                issue=283,
                path=BOUNDARY_REL,
                op=write_authorization.OP_WRITE,
                issuer=VERIFIER,
                issuer_kind=write_authorization.ISSUER_KIND_VERIFIER_AGENT,
                one_shot=True,
                note=f"acceptance verification={forged['verification_id']}",
                descriptor=descriptor,
                verification_record=forged,
            )
        self.assertIn("not the stored attestation", str(raised.exception))
        self.assertFalse(
            (self.workspace / write_authorization.GRANT_LEDGER_REL).exists()
        )

    def test_verify_artifact_uses_one_nofollow_fd_for_the_draft(self):
        self.assertEqual(self.sign()[0], 0)
        draft = (self.workspace / (BOUNDARY_REL + ".draft")).resolve()
        with mock.patch.object(
            acceptance_policy.os, "open", wraps=os.open
        ) as opened:
            code, out, err = self.verify()
        self.assertEqual(code, 0, out + err)
        draft_calls = [
            call
            for call in opened.call_args_list
            if isinstance(call.args[0], (str, os.PathLike))
            and Path(call.args[0]).resolve() == draft
        ]
        self.assertEqual(len(draft_calls), 1)
        self.assertTrue(draft_calls[0].args[1] & os.O_NOFOLLOW)
        self.assertEqual(len(self.verification_files()), 1)

    def test_doctor_reports_missing_malformed_and_mismatched_anchor(self):
        anchor = "write_set.acceptance_allowed_signers_sha256"
        descriptor = json.loads(self.descriptor_path.read_text())
        original = descriptor["write_set"][
            "acceptance_allowed_signers_sha256"
        ]

        descriptor["write_set"].pop("acceptance_allowed_signers_sha256")
        self.write_json(self.descriptor_path, descriptor)
        code, out, err = self.run_cli("doctor", "acceptance", "--json")
        self.assertEqual(code, 0, out + err)
        report = json.loads(out)
        self.assertEqual(report["signers_anchor"]["state"], "missing")
        self.assertIn(
            "missing-signers-anchor",
            {finding["code"] for finding in report["findings"]},
        )

        descriptor["write_set"]["acceptance_allowed_signers_sha256"] = "not-a-hash"
        self.write_json(self.descriptor_path, descriptor)
        code, out, err = self.run_cli("doctor", "acceptance", "--json")
        self.assertEqual(code, 0, out + err)
        report = json.loads(out)
        self.assertEqual(report["signers_anchor"]["state"], "malformed")
        self.assertIn(
            "malformed-signers-anchor",
            {finding["code"] for finding in report["findings"]},
        )

        descriptor["write_set"]["acceptance_allowed_signers_sha256"] = original
        self.write_json(self.descriptor_path, descriptor)
        self.assertEqual(self.sign()[0], 0)
        descriptor["write_set"]["acceptance_allowed_signers_sha256"] = (
            "sha256:" + "0" * 64
        )
        self.write_json(self.descriptor_path, descriptor)
        code, out, err = self.run_cli("doctor", "acceptance", "--json")
        self.assertEqual(code, 0, out + err)
        report = json.loads(out)
        self.assertEqual(report["signers_anchor"]["state"], "mismatched")
        self.assertIn(
            "mismatched-signers-anchor",
            {finding["code"] for finding in report["findings"]},
        )
        self.assertEqual(report["signers_anchor"]["field"], anchor)


@unittest.skipUnless(SSH_KEYGEN, "ssh-keygen is required for policy signing tests")
class Acceptance289HardeningTest(AcceptanceFixture):
    """Chainlink #289: audit the chosen record file, treat marker-less evidence
    as the same attestation, and keep the batch alive on a bad draft."""

    def test_approval_row_cites_the_uid_suffixed_record_it_read(self):
        self.assertEqual(self.sign()[0], 0)
        draft = self.workspace / (BOUNDARY_REL + ".draft")
        self.synthetic_verification(
            draft=draft,
            target_rel=BOUNDARY_REL,
            author_uid=1000,
            author_username="author",
            verifier_uid=1002,
            verifier_username="verifier-other",
        )
        separated = self.synthetic_verification(
            draft=draft,
            target_rel=BOUNDARY_REL,
            author_uid=1000,
            author_username="author",
            verifier_uid=1001,
            verifier_username="verifier",
        )
        stale = acceptance_policy.verification_path(self.workspace, separated)
        chosen = acceptance_policy.verification_path(
            self.workspace, separated, uid_suffix=True
        )
        self.assertTrue(stale.exists())
        self.assertTrue(chosen.exists())
        self.assertNotEqual(stale, chosen)
        # With both files present, the chosen one is the uid-suffixed record.
        self.assertEqual(
            acceptance_policy.stored_verification_path(self.workspace, separated),
            chosen,
        )
        # The old code rebuilt the audit path from the id, so removing the
        # stale same-user file made approve-stage fail to hash a missing file.
        stale.unlink()

        code, out, err = self.approve()
        self.assertEqual(code, 0, out + err)
        row = self.approval_rows()[0]
        self.assertEqual(row["verification_record"]["id"], separated["verification_id"])
        self.assertEqual(
            row["verification_record"]["path"],
            acceptance_policy.workspace_rel(chosen, self.workspace),
        )
        self.assertEqual(
            row["verification_record"]["sha256"],
            acceptance_policy.sha256_file(chosen),
        )

    def test_markerless_record_with_same_evidence_is_not_forked(self):
        self.assertEqual(self.sign()[0], 0)
        draft = self.workspace / (BOUNDARY_REL + ".draft")
        record = self.synthetic_verification(
            draft=draft, target_rel=BOUNDARY_REL
        )
        path = self.verification_files()[0]
        # Rewrite the file as a pre-#288 record: same evidence, no scheme tag,
        # and therefore a different full self-hash.
        markerless = json.loads(json.dumps(record))
        markerless.pop("verification_id_scheme", None)
        markerless["record_sha256"] = acceptance_policy.verification_record_hash(
            markerless
        )
        path.write_text(json.dumps(markerless, indent=2, sort_keys=True) + "\n")
        self.assertEqual(len(self.verification_files()), 1)

        written = acceptance_policy.write_verification_record(self.workspace, record)
        self.assertEqual(written, path)
        self.assertEqual(len(self.verification_files()), 1)
        # A second re-run still resolves the original attestation instead of
        # hitting the uid-suffixed duplicate's stale-record refusal.
        self.assertEqual(
            acceptance_policy.write_verification_record(self.workspace, record),
            path,
        )
        self.assertEqual(len(self.verification_files()), 1)

    def test_wrong_approver_step_names_os_user_and_pins_policy(self):
        self.assertEqual(self.sign()[0], 0)
        draft = self.workspace / (BOUNDARY_REL + ".draft")
        self.synthetic_verification(
            draft=draft,
            target_rel=BOUNDARY_REL,
            author_uid=1000,
            author_username="author",
            verifier_uid=1002,
            verifier_username="verifier-other",
        )
        code, out, err = self.approve(risk_tier="medium")
        self.assertEqual(code, 3, out + err)
        result = json.loads(out)["results"][0]
        self.assertEqual(result["reason_code"], "wrong-approver")
        script = Path(result["script"]).read_text()
        self.assertIn("--policy", script)
        self.assertIn("--risk-tier", script)
        self.assertIn("verifier OS user", script)
        self.assertFalse((self.workspace / BOUNDARY_REL).exists())

    def test_doctor_validates_the_rest_with_the_anchor_neutralised(self):
        descriptor = json.loads(self.descriptor_path.read_text())
        descriptor["write_set"]["acceptance_allowed_signers_sha256"] = "not-a-hash"
        descriptor["crates"] = "not-a-list"
        self.write_json(self.descriptor_path, descriptor)

        code, out, err = self.run_cli("doctor", "acceptance", "--json")
        self.assertEqual(code, 2, out + err)
        self.assertEqual(out, "")
        self.assertIn("error:", err)
        self.assertIn("crates", err)

    def test_invalid_utf8_draft_is_a_per_artifact_refusal(self):
        self.assertEqual(self.sign()[0], 0)
        draft = self.workspace / (BOUNDARY_REL + ".draft")
        draft.write_bytes(b"\xff\xfe\xfd not utf-8")

        code, out, err = self.verify()
        self.assertEqual(code, 1, out + err)
        payload = json.loads(out)
        self.assertEqual(payload["records"], [])
        self.assertEqual(len(payload["failures"]), 1)
        self.assertIn("cannot read staged draft", payload["failures"][0])
        self.assertEqual(self.verification_files(), [])


@unittest.skipUnless(SSH_KEYGEN, "ssh-keygen is required for policy signing tests")
class AcceptanceDoctorTest(AcceptanceFixture):
    """`ligature doctor acceptance` reports the OS-separation preconditions."""

    def test_reports_writable_files_and_ssh_auth_sock(self):
        env = dict(os.environ)
        env["SSH_AUTH_SOCK"] = "/tmp/fake-agent.sock"
        with mock.patch.dict(os.environ, env, clear=True):
            code, out, err = self.run_cli("doctor", "acceptance", "--json")
        self.assertEqual(code, 0, out + err)
        report = json.loads(out)
        self.assertEqual(report["ssh_auth_sock"], "/tmp/fake-agent.sock")
        policy = next(item for item in report["files"] if item["role"] == "policy")
        self.assertEqual(policy["state"], "writable")
        codes = {finding["code"] for finding in report["findings"]}
        self.assertIn("ssh-auth-sock", codes)
        self.assertIn("writable", codes)

        with mock.patch.dict(os.environ, env, clear=True):
            code, out, err = self.run_cli("doctor", "acceptance", "--strict")
        self.assertEqual(code, 1, out + err)
        self.assertIn("acceptance separation: FAIL", out)

    def test_reports_same_user_verification_runs(self):
        self.assertEqual(self.sign()[0], 0)
        with (
            mock.patch.object(
                acceptance_policy, "file_owner_identity", return_value=dict(AUTHOR_OS)
            ),
            mock.patch.object(
                acceptance_policy, "current_os_identity", return_value=dict(AUTHOR_OS)
            ),
        ):
            self.assertEqual(self.verify()[0], 0)
        code, out, err = self.run_cli("doctor", "acceptance", "--json")
        self.assertEqual(code, 0, out + err)
        report = json.loads(out)
        self.assertEqual(len(report["verification"]["same_user"]), 1)
        self.assertEqual(
            report["verification"]["same_user"][0]["verification_id"],
            json.loads(self.verification_files()[0].read_text())["verification_id"],
        )
        codes = {finding["code"] for finding in report["findings"]}
        self.assertIn("same-user-verification", codes)

    def test_reports_a_missing_ssh_keygen(self):
        with mock.patch.object(acceptance_policy, "ssh_keygen_path", return_value=None):
            code, out, err = self.run_cli("doctor", "acceptance", "--json")
        self.assertEqual(code, 0, out + err)
        report = json.loads(out)
        self.assertIsNone(report["ssh_keygen"])
        codes = {finding["code"] for finding in report["findings"]}
        self.assertIn("ssh-keygen-missing", codes)
        with mock.patch.object(acceptance_policy, "ssh_keygen_path", return_value=None):
            code, out, err = self.run_cli("doctor", "acceptance", "--strict")
        self.assertEqual(code, 1, out + err)


@unittest.skipUnless(SSH_KEYGEN, "ssh-keygen is required to sign a policy")
class Acceptance303RoleProfileTest(AcceptanceFixture):
    """Chainlink #303: `doctor acceptance --role` profiles and their findings."""

    PROFILE_CODES = {"writable", "inherited-socket", "signing-key-reachable"}

    def role_report(self, role, *flags, sockets=None, env=None, uid=None, access=None):
        """Run `doctor acceptance --role ROLE --json` under the given overrides.

        `sockets` pins the inherited-fd scan; `uid` and `access` replace the
        effective identity and the access check, so a separated author or
        verifier can be simulated inside one test account."""
        base = {
            key: value
            for key, value in os.environ.items()
            if key not in ("SSH_AUTH_SOCK", "POLICY_SIGNING_KEY", "POLICY_ALLOWED_SIGNERS")
        }
        base.update(env or {})
        with ExitStack() as stack:
            stack.enter_context(mock.patch.dict(os.environ, base, clear=True))
            if sockets is not None:
                stack.enter_context(
                    mock.patch.object(acceptance_policy, "_inherited_sockets", return_value=list(sockets))
                )
            if uid is not None:
                stack.enter_context(mock.patch.object(acceptance_policy, "_effective_uid", return_value=uid))
            if access is not None:
                stack.enter_context(mock.patch.object(acceptance_policy, "_access", side_effect=access))
            code, out, err = self.run_cli("doctor", "acceptance", "--role", role, "--json", *flags)
        self.assertIn(code, (0, 1), out + err)
        return code, json.loads(out)

    def writable_keys(self, report):
        return {finding["role"] for finding in report["findings"] if finding["code"] == "writable"}

    def write_registered_policy(self):
        self.write_json(
            self.workspace / POLICY_REL,
            _policy_document(separation="registered-agent", spot_check_rate=1.0),
        )
        self.assertEqual(self.sign()[0], 0)

    def register_both(self):
        self.assertEqual(self.register("author", AUTHOR, "run-author")[0], 0)
        self.assertEqual(self.register("verifier", VERIFIER, "run-verifier")[0], 0)

    def profile_codes(self, report):
        return {
            finding["code"]
            for finding in report["findings"]
            if finding["code"].startswith("role-") or finding["code"] in self.PROFILE_CODES
        }

    def test_owner_profile_is_clean_when_the_owner_owns_the_protected_files(self):
        for dirpath, dirnames, filenames in os.walk(self.workspace):
            os.chmod(dirpath, 0o755)
            for name in filenames:
                os.chmod(os.path.join(dirpath, name), 0o644)
        # The verifier's outputs exist and are read-only to the owner, as the
        # reference layout in acceptance-policy.md sets them up.
        ledgers = [
            self.workspace / acceptance_policy.APPROVAL_LEDGER_REL,
            self.workspace / acceptance_policy.SAMPLING_LEDGER_REL,
            self.workspace / write_authorization.GRANT_LEDGER_REL,
        ]
        for ledger in ledgers:
            ledger.parent.mkdir(parents=True, exist_ok=True)
            os.chmod(ledger.parent, 0o755)
            for path in (ledger, acceptance_policy.ledger_lock_path(ledger)):
                path.touch()
                os.chmod(path, 0o444)
        records = self.workspace / acceptance_policy.VERIFICATION_DIR_REL
        records.mkdir(parents=True, exist_ok=True)
        os.chmod(records, 0o555)
        code, report = self.role_report("owner", "--strict", sockets=[])
        self.assertEqual(self.profile_codes(report), set(), report["findings"])
        self.assertEqual(report["role"]["name"], "owner")
        self.assertTrue(report["role"]["ok"])

    def test_owner_profile_flags_group_writable_protected_files(self):
        os.chmod(self.workspace / POLICY_REL, 0o664)
        code, report = self.role_report("owner", "--strict", sockets=[])
        self.assertEqual(code, 1, report["findings"])
        self.assertIn("role-protected-mode", self.profile_codes(report))

    def test_owner_profile_flags_a_named_user_acl_write_grant(self):
        entries = [(0x01, 6, 0xFFFFFFFF), (0x02, 2, 1001), (0x04, 4, 0xFFFFFFFF), (0x10, 6, 0xFFFFFFFF), (0x20, 4, 0xFFFFFFFF)]
        blob = struct.pack("<I", 2) + b"".join(struct.pack("<HHI", *entry) for entry in entries)
        policy = self.workspace / POLICY_REL

        def acl(path):
            return blob if Path(path) == policy else None

        with mock.patch.object(acceptance_policy, "_read_acl_xattr", side_effect=acl):
            code, report = self.role_report("owner", "--strict", sockets=[])
        self.assertEqual(code, 1, report["findings"])
        self.assertIn("role-protected-mode", self.profile_codes(report))

    def test_verifier_owning_the_policy_is_flagged(self):
        self.assertEqual(self.sign()[0], 0)
        code, report = self.role_report("verifier", "--strict", sockets=[])
        self.assertEqual(code, 1, report["findings"])
        codes = self.profile_codes(report)
        self.assertIn("role-owns-protected", codes)
        self.assertIn("role-write-forbidden", codes)

    def test_author_able_to_write_verifier_records_is_flagged_as_forgery(self):
        records = self.workspace / acceptance_policy.VERIFICATION_DIR_REL
        records.mkdir(parents=True)
        code, report = self.role_report(
            "author",
            "--strict",
            sockets=[],
            access=lambda path, mode: Path(path) == records,
        )
        self.assertEqual(code, 1, report["findings"])
        forged = [
            finding
            for finding in report["findings"]
            if finding["code"] == "role-write-forbidden"
            and finding["path"] == acceptance_policy.VERIFICATION_DIR_REL
        ]
        self.assertTrue(forged, report["findings"])

    def test_verifier_able_to_replace_the_policy_through_its_directory_is_flagged(self):
        self.assertEqual(self.sign()[0], 0)
        code, report = self.role_report(
            "verifier",
            "--strict",
            sockets=[],
            uid=4242,
            access=lambda path, mode: Path(path).is_dir(),
        )
        self.assertEqual(code, 1, report["findings"])
        replaced = [
            finding
            for finding in report["findings"]
            if finding["code"] == "role-replaceable-ancestor" and finding["path"] == POLICY_REL
        ]
        self.assertTrue(replaced, report["findings"])
        self.assertFalse(
            any(
                finding["code"] == "role-write-forbidden" and finding["path"] == POLICY_REL
                for finding in report["findings"]
            )
        )

    def test_inherited_socket_is_flagged_for_an_agent_role_only(self):
        left, right = socket.socketpair()
        self.addCleanup(left.close)
        self.addCleanup(right.close)
        _, report = self.role_report("verifier", sockets=None)
        self.assertIn("inherited-socket", self.profile_codes(report))
        _, report = self.role_report("owner", sockets=None)
        self.assertNotIn("inherited-socket", self.profile_codes(report))

    def test_role_running_as_root_is_flagged(self):
        _, report = self.role_report("author", sockets=[], uid=0)
        self.assertIn("role-root", self.profile_codes(report))

    def test_author_able_to_read_the_signing_key_is_flagged(self):
        key = self.workspace / "agent-readable-key"
        key.write_text("PRIVATE KEY\n")
        _, report = self.role_report("author", sockets=[], env={"POLICY_SIGNING_KEY": str(key)})
        self.assertIn("signing-key-reachable", self.profile_codes(report))

    def test_verifier_profile_is_clean_when_only_its_outputs_are_writable(self):
        self.assertEqual(self.sign()[0], 0)
        ledgers = {
            self.workspace / acceptance_policy.APPROVAL_LEDGER_REL,
            self.workspace / acceptance_policy.SAMPLING_LEDGER_REL,
            self.workspace / write_authorization.GRANT_LEDGER_REL,
        }
        outputs = ledgers | {acceptance_policy.ledger_lock_path(path) for path in ledgers}
        for path in outputs:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        records = self.workspace / acceptance_policy.VERIFICATION_DIR_REL
        records.mkdir(parents=True, exist_ok=True)
        spot_check = self.workspace / acceptance_policy.SPOT_CHECK_LEDGER_REL
        spot_check.parent.mkdir(parents=True, exist_ok=True)
        spot_check.touch()
        writable = outputs | {records}
        _, report = self.role_report(
            "verifier",
            "--strict",
            sockets=[],
            uid=4242,
            access=lambda path, mode: Path(path) in writable,
        )
        self.assertEqual(report["role"]["lane"], "verifier-agent")
        self.assertEqual(self.profile_codes(report), set(), report["findings"])

    def test_unsigned_policy_keeps_the_verifier_outputs_out_of_the_required_set(self):
        _, report = self.role_report("verifier", sockets=[], access=lambda path, mode: False)
        self.assertEqual(report["role"]["lane"], "human-required")
        self.assertIsNone(report["policy_state"])
        self.assertNotIn("role-must-write-missing", self.profile_codes(report))

    def test_registered_agent_mode_requires_both_roles_to_be_registered(self):
        self.write_registered_policy()
        _, report = self.role_report("author", sockets=[])
        self.assertIn("role-registration-missing", self.profile_codes(report))
        self.assertIn("role-signing-key-undeclared", self.profile_codes(report))
        self.assertEqual(self.register("author", AUTHOR, "run-author")[0], 0)
        self.assertEqual(self.register("verifier", VERIFIER, "run-verifier")[0], 0)
        _, report = self.role_report("author", sockets=[])
        self.assertNotIn("role-registration-missing", self.profile_codes(report))

    def test_registered_agent_profiles_are_clean_without_os_account_checks(self):
        if os.geteuid() == 0:
            self.skipTest("root reads every path, so an unreadable signing key cannot be built")
        self.write_registered_policy()
        self.register_both()
        key = self.workspace / "policy-signing-key"
        key.write_text("PRIVATE KEY\n")
        os.chmod(key, 0)
        for role in ("author", "verifier"):
            _, report = self.role_report(
                role, "--strict", sockets=[], env={"POLICY_SIGNING_KEY": str(key)}
            )
            self.assertEqual(report["separation_mode"], "registered-agent")
            self.assertEqual(report["role"]["checks"], "registered-agent")
            self.assertEqual(report["role"]["must_write"], [])
            self.assertEqual(self.profile_codes(report), set(), report["findings"])
            self.assertTrue(report["role"]["ok"])

    def test_registered_agent_flags_an_agent_readable_signing_key(self):
        self.write_registered_policy()
        self.register_both()
        key = self.workspace / "policy-signing-key"
        key.write_text("PRIVATE KEY\n")
        _, report = self.role_report("verifier", sockets=[], env={"POLICY_SIGNING_KEY": str(key)})
        self.assertIn("signing-key-reachable", self.profile_codes(report))

    def test_registered_agent_registrations_must_be_role_distinct(self):
        def codes_for(registrations):
            findings: list[dict] = []
            with mock.patch.object(acceptance_policy, "_inherited_sockets", return_value=[]):
                acceptance_policy._role_profile(
                    "author",
                    workspace=self.workspace,
                    targets={},
                    lane_active=True,
                    separation_mode=acceptance_policy.SEPARATION_REGISTERED_AGENT,
                    registrations=registrations,
                    signing_key=None,
                    findings=findings,
                )
            return {finding["code"] for finding in findings}

        def row(role, identity, run_id):
            return {"role": role, "identity": identity, "run_id": run_id}

        self.assertNotIn(
            "role-registration-not-distinct",
            codes_for([row("author", AUTHOR, "run-a"), row("verifier", VERIFIER, "run-v")]),
        )
        self.assertIn(
            "role-registration-not-distinct",
            codes_for([row("author", AUTHOR, "run-a"), row("verifier", AUTHOR, "run-v")]),
        )
        self.assertIn(
            "role-registration-not-distinct",
            codes_for([row("author", AUTHOR, "run-a"), row("verifier", VERIFIER, "run-a")]),
        )

    def test_os_user_role_keeps_generic_writable_findings_for_keys_it_does_not_write(self):
        self.assertEqual(self.sign()[0], 0)
        _, verifier_report = self.role_report("verifier", sockets=[])
        _, owner_report = self.role_report("owner", sockets=[])
        self.assertIn("policy", self.writable_keys(verifier_report))
        self.assertNotIn("policy", self.writable_keys(owner_report))

    def test_registered_agent_role_drops_generic_writable_but_plain_doctor_keeps_it(self):
        self.write_registered_policy()
        self.register_both()
        _, report = self.role_report("author", sockets=[])
        self.assertEqual(self.writable_keys(report), set())
        code, out, err = self.run_cli("doctor", "acceptance", "--json")
        self.assertIn("policy", self.writable_keys(json.loads(out)), out + err)

    def test_ledger_lock_files_follow_their_ledgers_into_the_role_profiles(self):
        self.assertEqual(self.sign()[0], 0)
        _, owner = self.role_report("owner", sockets=[])
        _, verifier = self.role_report("verifier", sockets=[])
        owner_writes = {row["key"] for row in owner["role"]["must_write"]}
        self.assertIn("policy-ledger-lock", owner_writes)
        self.assertIn("spot-check-ledger-lock", owner_writes)
        self.assertIn("approval-ledger-lock", {row["key"] for row in verifier["role"]["must_write"]})
        self.assertIn("policy-ledger-lock", {row["key"] for row in verifier["role"]["must_not_write"]})

    def test_role_requires_the_acceptance_section(self):
        code, out, err = self.run_cli("doctor", "--role", "owner")
        self.assertEqual(code, 2, out + err)
        self.assertIn("--role", err)

    def test_text_report_says_doctor_cannot_prove_host_integrity(self):
        code, out, err = self.run_cli("doctor", "acceptance", "--role", "owner")
        self.assertEqual(code, 0, out + err)
        self.assertIn("cannot prove host integrity", out)

    def test_report_has_no_role_block_without_a_role(self):
        code, out, err = self.run_cli("doctor", "acceptance", "--json")
        self.assertEqual(code, 0, out + err)
        self.assertNotIn("role", json.loads(out))


@unittest.skipUnless(SSH_KEYGEN, "ssh-keygen is required for policy revocation/spot-check tests")
class Acceptance291RevokeSpotCheckAuditTest(AcceptanceFixture):
    """Chainlink #291: revoke, deterministic spot checks and the audit report.

    The negative rules are the point: an agent identity cannot revoke a policy
    or lower its spot-check rate, a revoked policy approves nothing, a sampled
    approval is never auto-approved, and sampling does not depend on
    randomness or process state.
    """

    def _fresh_draft(self):
        fixture = (
            ROOT
            / "tests"
            / "fixtures"
            / "boundary_contracts"
            / "valid_crate"
            / "specs"
            / "_boundaries"
            / f"{BOUNDARY_ID}.json"
        )
        (self.workspace / (BOUNDARY_REL + ".draft")).write_text(fixture.read_text())

    def _policy(self):
        descriptor = json.loads(self.descriptor_path.read_text())
        return acceptance_policy.load_policy(
            self.workspace, descriptor, policy_path=self.workspace / POLICY_REL
        )

    def test_agent_identities_cannot_revoke_a_policy(self):
        self.assertEqual(self.sign()[0], 0)
        code, _out, err = self.revoke(reviewer=VERIFIER)
        self.assertEqual(code, 2)
        self.assertIn("automation identity", err)
        ledger = (self.workspace / acceptance_policy.POLICY_LEDGER_REL).read_text()
        self.assertNotIn(acceptance_policy.POLICY_REVOCATION_KIND, ledger)

    def test_revoke_requires_an_anchored_signature(self):
        self.assertEqual(self.sign()[0], 0)
        other_key = self.workspace / "other-signing-key"
        subprocess.run(
            [SSH_KEYGEN, "-q", "-t", "ed25519", "-N", "", "-f", str(other_key)],
            check=True,
        )
        code, _out, err = self.revoke(signing_key=other_key)
        self.assertEqual(code, 2)
        self.assertIn("does not verify", err)
        self.assertFalse(self._policy().revoked)

    def test_revoked_policy_fails_closed_and_lists_re_review(self):
        self.assertEqual(self.sign()[0], 0)
        self.assertEqual(self.verify()[0], 0)
        code, out, err = self.approve()
        self.assertEqual(code, 0, out + err)
        approval = self.approval_rows()[0]
        self.assertEqual(self.audit()[0], 0)
        before = json.loads(self.audit()[1])
        self.assertEqual(len(before["approvals"]), 1)
        listed = before["approvals"][0]
        self.assertEqual(listed["artifact"]["sha256"], approval["artifact"]["sha256"])
        self.assertEqual(listed["verifier"], VERIFIER)
        self.assertEqual(listed["verification_id"], approval["verification_record"]["id"])
        self.assertEqual(listed["policy_sha256"], approval["policy"]["sha256"])
        self.assertEqual(listed["grant_id"], approval["grant_id"])
        self.assertFalse(listed["re_review_required"])

        code, out, err = self.revoke(reason="suspected policy weakness")
        self.assertEqual(code, 0, out + err)
        policy = self._policy()
        self.assertTrue(policy.revoked)
        self.assertEqual(policy.revoked_at, datetime.now(timezone.utc).date().isoformat())
        self.assertEqual(policy.revocation_reason, "suspected policy weakness")
        self.assertEqual(
            acceptance_policy.policy_decision(
                policy, "boundary", "medium", lane=acceptance_policy.Lane.ARTIFACT_APPROVAL
            ),
            acceptance_policy.AUTHORITY_HUMAN,
        )

        # A revoked policy approves nothing: a fresh staged artifact and a
        # passing verification record still become a pending-human step, and
        # the already-promoted target is not rewritten.
        promoted_before = (self.workspace / BOUNDARY_REL).read_bytes()
        self._fresh_draft()
        self.assertEqual(self.verify()[0], 0)
        code, out, err = self.approve()
        self.assertEqual(code, 3, out + err)
        payload = json.loads(out)
        self.assertEqual(payload["results"][0]["status"], "pending-human")
        self.assertEqual((self.workspace / BOUNDARY_REL).read_bytes(), promoted_before)

        code, out, err = self.audit()
        self.assertEqual(code, 0, out + err)
        report = json.loads(out)
        self.assertEqual(report["policy"]["revoked"], True)
        self.assertTrue(report["revocations"][0]["valid"])
        self.assertEqual(report["re_review_policies"], [approval["policy"]["sha256"]])
        self.assertTrue(report["approvals"][0]["policy_revoked"])
        self.assertTrue(report["approvals"][0]["re_review_required"])
        self.assertIn(
            {"kind": "approval", "id": approval["approval_id"], "policy_sha256": approval["policy"]["sha256"]},
            report["re_review_required"],
        )

    def test_revoked_policy_backs_no_verifier_grant(self):
        self.assertEqual(self.sign()[0], 0)
        code, out, err = self.verify()
        self.assertEqual(code, 0, out + err)
        record_path = self.verification_files()[0]
        record = json.loads(record_path.read_text())
        self.assertEqual(self.revoke()[0], 0)
        code, _out, err = self.run_cli(
            "authorize-write",
            "--issue",
            "283",
            "--path",
            BOUNDARY_REL,
            "--op",
            "write",
            "--issuer",
            VERIFIER,
            "--issuer-kind",
            "verifier-agent",
            "--one-shot",
            "--verification",
            str(record_path),
            "--note",
            f"acceptance verification={record['verification_id']} "
            f"policy={record['policy']['sha256']}",
        )
        self.assertEqual(code, 2)
        self.assertIn("human-required", err)

    def test_re_sign_after_revocation_reactivates_the_policy(self):
        self.assertEqual(self.sign()[0], 0)
        self.assertEqual(self.revoke()[0], 0)
        self.assertTrue(self._policy().revoked)
        code, out, err = self.sign()
        self.assertEqual(code, 0, out + err)
        self.assertFalse(self._policy().revoked)

    def test_spot_check_sampling_is_deterministic(self):
        candidate = {
            "verification_id": "VR-0123456789abcdef",
            "verification_sha256": "sha256:" + "1" * 64,
            "artifact_path": BOUNDARY_REL,
            "artifact_sha256": "sha256:" + "2" * 64,
            "slot": BOUNDARY_REL,
        }
        secret = bytes(range(32))
        self.assertFalse(acceptance_policy.sampling_candidate_selected(secret, candidate, 0))
        self.assertTrue(acceptance_policy.sampling_candidate_selected(secret, candidate, 1))
        first = acceptance_policy.sampling_candidate_selected(secret, candidate, 0.5)
        second = acceptance_policy.sampling_candidate_selected(secret, candidate, 0.5)
        self.assertEqual(first, second)
        self.assertEqual(
            acceptance_policy.sampling_candidate_digest(secret, candidate),
            acceptance_policy.sampling_candidate_digest(secret, candidate),
        )

    def test_spot_check_rate_one_routes_every_approval_to_a_human(self):
        self.write_json(
            self.workspace / POLICY_REL, _policy_document(spot_check_rate=1.0)
        )
        self.assertEqual(self.sign()[0], 0)
        code, out, err = self.verify()
        self.assertEqual(code, 0, out + err)
        verification_id = json.loads(out)["records"][0]["verification_id"]
        closed = self.run_batch([verification_id])
        self.assertEqual([item["verification_id"] for item in closed["selected"]], [verification_id])

        first = self.approve()
        self.assertEqual(first[0], 3, first[1] + first[2])
        result = json.loads(first[1])["results"][0]
        self.assertEqual(result["spot_check"], "pending")
        self.assertIn("selected by sampling batch", result["reason"])
        self.assertEqual(self.approval_rows(), [])
        self.assertFalse((self.workspace / BOUNDARY_REL).exists())

        # Re-running cannot see a different selection: the batch is closed and
        # the commitment is fixed.
        second = self.approve()
        self.assertEqual(second[0], 3, second[1] + second[2])
        self.assertEqual(json.loads(second[1])["results"][0]["spot_check"], "pending")

    def test_spot_check_confirm_allows_the_approval(self):
        self.write_json(
            self.workspace / POLICY_REL, _policy_document(spot_check_rate=1.0)
        )
        self.assertEqual(self.sign()[0], 0)
        code, out, err = self.verify()
        self.assertEqual(code, 0, out + err)
        verification_id = json.loads(out)["records"][0]["verification_id"]
        self.run_batch([verification_id])
        pending = self.approve()
        self.assertEqual(pending[0], 3, pending[1] + pending[2])

        code, _out, err = self.spot_check(verification_id, "confirm", reviewer=VERIFIER)
        self.assertEqual(code, 2)
        self.assertIn("automation identity", err)
        code, out, err = self.spot_check(verification_id, "confirm")
        self.assertEqual(code, 0, out + err)
        code, out, err = self.approve()
        self.assertEqual(code, 0, out + err)
        self.assertEqual(len(self.approval_rows()), 1)

        code, out, err = self.audit()
        self.assertEqual(code, 0, out + err)
        report = json.loads(out)
        self.assertEqual(report["approvals"][0]["spot_check"], "confirmed")
        self.assertTrue(report["approvals"][0]["sampled"])
        self.assertFalse(report["approvals"][0]["re_review_required"])

    def test_spot_check_reject_blocks_approval_and_lists_the_policy(self):
        self.write_json(
            self.workspace / POLICY_REL, _policy_document(spot_check_rate=1.0)
        )
        self.assertEqual(self.sign()[0], 0)
        code, out, err = self.verify()
        self.assertEqual(code, 0, out + err)
        verification_id = json.loads(out)["records"][0]["verification_id"]
        self.run_batch([verification_id])
        self.assertEqual(self.approve()[0], 3)

        code, out, err = self.spot_check(verification_id, "reject")
        self.assertEqual(code, 0, out + err)
        code, out, err = self.approve()
        self.assertEqual(code, 3, out + err)
        self.assertIn("rejected", json.loads(out)["results"][0]["reason"])
        self.assertEqual(self.approval_rows(), [])

        code, out, err = self.audit()
        self.assertEqual(code, 0, out + err)
        report = json.loads(out)
        policy_sha = acceptance_policy.sha256_file(self.workspace / POLICY_REL)
        self.assertEqual(report["re_review_policies"], [policy_sha])
        self.assertEqual(report["spot_checks"][0]["decision"], "reject")

    def test_a_corrupt_spot_check_ledger_blocks_a_sampled_approval(self):
        """Chainlink #297: malformed history fails closed, never as "unsampled"."""
        self.write_json(
            self.workspace / POLICY_REL, _policy_document(spot_check_rate=1.0)
        )
        self.assertEqual(self.sign()[0], 0)
        code, out, err = self.verify()
        self.assertEqual(code, 0, out + err)
        verification_id = json.loads(out)["records"][0]["verification_id"]
        self.run_batch([verification_id])
        ledger = self.workspace / "ci" / "results" / "acceptance_spot_checks.jsonl"
        ledger.parent.mkdir(parents=True, exist_ok=True)
        ledger.write_text("{not json\n")
        code, out, err = self.approve()
        self.assertEqual(code, 1, out + err)
        result = json.loads(out)["results"][0]
        self.assertEqual(result["status"], "failed")
        self.assertIn("corrupt", result["reason"])
        self.assertEqual(self.approval_rows(), [])
        self.assertFalse((self.workspace / BOUNDARY_REL).exists())

    def test_lowering_spot_check_rate_without_a_signature_is_refused(self):
        self.write_json(
            self.workspace / POLICY_REL, _policy_document(spot_check_rate=1.0)
        )
        self.assertEqual(self.sign()[0], 0)
        document = json.loads((self.workspace / POLICY_REL).read_text())
        document["spot_check_rate"] = 0.0
        self.write_json(self.workspace / POLICY_REL, document)
        code, _out, err = self.verify()
        self.assertEqual(code, 1)
        self.assertIn("changed since it was signed", err)


class GateAndVerificationSelectionUnitTest(unittest.TestCase):
    """The #284 nits that are pure selection logic, pinned without a CLI."""

    @staticmethod
    def _record(verification_id: str, logged_at: str) -> dict:
        return {
            "verification_id": verification_id,
            "logged_at": logged_at,
            "artifact": {
                "path": BOUNDARY_REL,
                "sha256": "sha256:" + "1" * 64,
                "kind": "boundary",
                "risk_tier": "medium",
            },
            "author": {"identity": AUTHOR, "run_id": "run-author"},
            "verifier": {"identity": VERIFIER, "run_id": "run-verifier"},
            "policy": {"sha256": "sha256:" + "2" * 64},
            "result": "pass",
        }

    def test_find_verification_picks_the_newest_logged_record(self):
        policy = type("P", (), {"sha256": "sha256:" + "2" * 64})()
        older = self._record("VR-" + "0" * 16, "2026-12-13T10:00:00+00:00")
        newer = self._record("VR-" + "f" * 16, "2026-12-13T11:00:00+00:00")
        chosen, reason = pipeline._find_verification(
            [newer, older],
            target_rel=BOUNDARY_REL,
            artifact_sha256="sha256:" + "1" * 64,
            artifact_kind="boundary",
            risk_tier="medium",
            approver=VERIFIER,
            approver_run="run-verifier",
            policy=policy,
        )
        self.assertIsNone(reason)
        self.assertIs(chosen, newer)

    def test_find_verification_filters_separation_before_picking_newest(self):
        policy = type("P", (), {"sha256": "sha256:" + "2" * 64})()
        separated = self._record("VR-" + "1" * 16, "2026-12-13T10:00:00+00:00")
        separated["author"]["uid"] = 1000
        separated["author"]["username"] = "author"
        separated["verifier"]["uid"] = 1001
        separated["verifier"]["username"] = "verifier"
        same_user = self._record("VR-" + "2" * 16, "2026-12-13T11:00:00+00:00")
        same_user["author"]["uid"] = 1000
        same_user["author"]["username"] = "author"
        same_user["verifier"]["uid"] = 1000
        same_user["verifier"]["username"] = "author"

        chosen, reason = pipeline._find_verification(
            [same_user, separated],
            target_rel=BOUNDARY_REL,
            artifact_sha256="sha256:" + "1" * 64,
            artifact_kind="boundary",
            risk_tier="medium",
            approver=VERIFIER,
            approver_run="run-verifier",
            policy=policy,
            approver_os=VERIFIER_OS,
        )
        self.assertIsNone(reason)
        self.assertIs(chosen, separated)

        chosen, reason = pipeline._find_verification(
            [same_user],
            target_rel=BOUNDARY_REL,
            artifact_sha256="sha256:" + "1" * 64,
            artifact_kind="boundary",
            risk_tier="medium",
            approver=VERIFIER,
            approver_run="run-verifier",
            policy=policy,
            approver_os=VERIFIER_OS,
        )
        self.assertIsNone(chosen)
        self.assertIn("same OS user", reason)

    def test_gates_run_once_and_findings_are_scoped_to_the_target(self):
        class Finding:
            def __init__(self, subject):
                self.subject = subject
                self.severity = "error"

            def __str__(self):
                return self.subject

        targets = (
            "crates/a/specs/_boundaries/one.json",
            "crates/a/specs/_boundaries/two.json",
        )
        calls = []

        def raw(name):
            calls.append(name)
            return acceptance_policy.GateResult(
                tuple(Finding(target) for target in targets), len(targets)
            )

        cache = {}
        first = pipeline._scoped_gate_runner(raw, cache, targets[0], targets)("g18")
        second = pipeline._scoped_gate_runner(raw, cache, targets[1], targets)("g18")
        self.assertEqual([str(finding) for finding in first.findings], [targets[0]])
        self.assertEqual([str(finding) for finding in second.findings], [targets[1]])
        self.assertEqual(calls, ["g18"])

    def test_finding_scoping_compares_normalized_paths_not_substrings(self):
        """Chainlink #286: a finding naming a different artifact must not be
        kept for this one because its file name is a substring or shares a
        stem."""

        class Finding:
            def __init__(self, subject):
                self.subject = subject
                self.severity = "error"

        one = "crates/a/specs/one.json"
        xone = "crates/a/specs/xone.json"
        # `one.json` is a substring of `xone.json`.
        self.assertFalse(pipeline._finding_matches_target(Finding("one.json"), xone, (one, xone)))
        self.assertTrue(
            pipeline._finding_matches_target(Finding("./crates/a/specs/one.json"), one, (one, xone))
        )
        self.assertTrue(
            pipeline._finding_matches_target(
                Finding("crates\\a\\specs\\one.json"), one, (one, xone)
            )
        )
        # A bare id/stem still names the artifact.
        self.assertTrue(pipeline._finding_matches_target(Finding("one"), one, (one, xone)))
        # Same file name in another directory is a different artifact.
        one_b = "crates/b/specs/one.json"
        self.assertFalse(
            pipeline._finding_matches_target(Finding(one_b), one, (one, one_b))
        )


def test_a_non_utf8_verification_record_is_a_problem_not_a_crash(tmp_path):
    """#290: one binary file in ci/results/verifications/ must be reported as
    an unusable record, not abort every artifact with UnicodeDecodeError."""
    import acceptance_policy

    vdir = tmp_path / "ci" / "results" / "verifications"
    vdir.mkdir(parents=True)
    (vdir / "VR-bad.json").write_bytes(b"\xff\xfe\x00{")
    records, problems = acceptance_policy.read_verification_records(tmp_path)
    assert records == []
    assert problems and "VR-bad.json" in problems[0]


@unittest.skipUnless(SSH_KEYGEN, "ssh-keygen is required to sign a policy")
class Acceptance292AutoMechanicalPassTest(AcceptanceFixture):
    """Chainlink #292: auto-on-mechanical-pass is a real, bounded authority."""

    def write_low_boundary_policy(self, *, authority="auto-on-mechanical-pass", spot_check_rate=None):
        document = _policy_document(
            rules=[
                {
                    "artifact_kind": "boundary",
                    "risk_tier": "low",
                    "authority": authority,
                }
            ],
            artifact_risk_tiers=[
                {
                    "path_glob": "crates/*/specs/_boundaries/*.json",
                    "risk_tier": "low",
                }
            ],
            spot_check_rate=spot_check_rate,
        )
        self.write_json(self.workspace / POLICY_REL, document)
        code, out, err = self.sign()
        self.assertEqual(code, 0, out + err)

    def test_a_clean_mechanical_pass_is_approved_and_audited_as_auto(self):
        self.write_low_boundary_policy()
        record = self.synthetic_verification(
            draft=self.workspace / (BOUNDARY_REL + ".draft"),
            target_rel=BOUNDARY_REL,
            kind="boundary",
            risk_tier="low",
        )
        code, out, err = self.approve()
        self.assertEqual(code, 0, out + err)
        row = self.approval_rows()[-1]
        self.assertEqual(
            row["policy"]["authority"], acceptance_policy.AUTHORITY_AUTO
        )
        self.assertEqual(row["verification_record"]["id"], record["verification_id"])
        self.assertFalse((self.workspace / (BOUNDARY_REL + ".draft")).exists())

    def test_a_not_applicable_check_is_not_a_mechanical_pass(self):
        self.write_low_boundary_policy()
        self.synthetic_verification(
            draft=self.workspace / (BOUNDARY_REL + ".draft"),
            target_rel=BOUNDARY_REL,
            kind="boundary",
            risk_tier="low",
            checks=[
                {"name": "validate", "status": "pass", "detail": None, "inputs": {}},
                {"name": "gate:g18", "status": "not-applicable", "detail": "no prerequisite", "inputs": {}},
            ],
        )
        code, out, err = self.approve()
        self.assertEqual(code, 3, out + err)
        pending = json.loads(
            next(
                (self.workspace / "ci" / "results" / "pending_human_steps").glob("*.json")
            ).read_text()
        )
        self.assertIn("not a clean mechanical pass", pending["reason"])
        self.assertTrue((self.workspace / (BOUNDARY_REL + ".draft")).exists())

    def test_a_deferred_check_named_as_passed_is_refused(self):
        self.write_low_boundary_policy()
        self.synthetic_verification(
            draft=self.workspace / (BOUNDARY_REL + ".draft"),
            target_rel=BOUNDARY_REL,
            kind="boundary",
            risk_tier="low",
            checks=[
                {"name": "validate", "status": "pass", "detail": None, "inputs": {}},
                {"name": "record-signing", "status": "pass", "detail": "claimed", "inputs": {}},
            ],
        )
        code, out, err = self.approve()
        self.assertEqual(code, 3, out + err)
        pending = json.loads(
            next(
                (self.workspace / "ci" / "results" / "pending_human_steps").glob("*.json")
            ).read_text()
        )
        self.assertIn("deferred check(s) were recorded as passed", pending["reason"])

    def test_auto_still_requires_os_separation(self):
        self.write_low_boundary_policy()
        self.synthetic_verification(
            draft=self.workspace / (BOUNDARY_REL + ".draft"),
            target_rel=BOUNDARY_REL,
            kind="boundary",
            risk_tier="low",
            verifier_uid=1000,
            verifier_username="author",
        )
        code, out, err = self.approve()
        self.assertEqual(code, 3, out + err)
        pending = json.loads(
            next(
                (self.workspace / "ci" / "results" / "pending_human_steps").glob("*.json")
            ).read_text()
        )
        self.assertIn("OS", pending["reason"])
        self.assertTrue((self.workspace / (BOUNDARY_REL + ".draft")).exists())

    def test_the_grant_reader_backs_a_clean_auto_record(self):
        self.write_low_boundary_policy()
        record = self.synthetic_verification(
            draft=self.workspace / (BOUNDARY_REL + ".draft"),
            target_rel=BOUNDARY_REL,
            kind="boundary",
            risk_tier="low",
        )
        descriptor = json.loads(self.descriptor_path.read_text())
        backing = write_authorization.passing_verification_ids(self.workspace, descriptor)
        self.assertIn(record["verification_id"], backing)

    def test_the_grant_reader_refuses_a_not_applicable_auto_record(self):
        self.write_low_boundary_policy()
        record = self.synthetic_verification(
            draft=self.workspace / (BOUNDARY_REL + ".draft"),
            target_rel=BOUNDARY_REL,
            kind="boundary",
            risk_tier="low",
            checks=[
                {"name": "validate", "status": "pass", "detail": None, "inputs": {}},
                {
                    "name": "gate:g18",
                    "status": "not-applicable",
                    "detail": "no prerequisite",
                    "inputs": {},
                },
            ],
        )
        descriptor = json.loads(self.descriptor_path.read_text())
        backing = write_authorization.passing_verification_ids(self.workspace, descriptor)
        self.assertNotIn(record["verification_id"], backing)

    def _callsite_report_and_decision(self, tier="low"):
        fixture = ROOT / "tests" / "fixtures" / "callsites" / "crate_scheduler" / "src" / "lib.rs"
        crate_root = self.workspace / "crates" / "scheduler"
        (crate_root / "src").mkdir(parents=True, exist_ok=True)
        shutil.copyfile(fixture, crate_root / "src" / "lib.rs")
        report = extract_crate(
            crate_root,
            self.workspace,
            "crates_scheduler",
            "crates/scheduler",
            {"target": "x86_64-unknown-linux-gnu", "features": [], "cfg": []},
        )
        report_path = (
            self.workspace / "ci" / "results" / "c_static" / "crates_scheduler.json"
        )
        self.write_json(report_path, report)
        unresolved = [
            row["callsite_id"]
            for row in report["callsites"]
            if row["call_class"] != "definite-direct-call"
        ][0]
        decisions_path = self.workspace / "decisions.json"
        self.write_json(
            decisions_path,
            {
                "schema_version": "1.0",
                "decisions": [
                    {
                        "callsite_id": unresolved,
                        "risk_tier": tier,
                        "rationale": "low-risk intra-concept helper",
                    }
                ],
            },
        )
        return report_path, decisions_path, unresolved

    def test_a_sampled_call_site_decision_waits_for_a_human_spot_check(self):
        document = _policy_document(
            rules=[
                {
                    "artifact_kind": "boundary",
                    "risk_tier": "low",
                    "authority": "verifier-agent-allowed",
                },
                {
                    "artifact_kind": "callsite-risk-decision",
                    "risk_tier": "low",
                    "authority": "verifier-agent-allowed",
                },
            ],
            artifact_risk_tiers=[
                {"path_glob": "crates/*/specs/_boundaries/*.json", "risk_tier": "low"}
            ],
            spot_check_rate=1.0,
        )
        self.write_json(self.workspace / POLICY_REL, document)
        code, out, err = self.sign()
        self.assertEqual(code, 0, out + err)
        report_path, decisions_path, callsite_id = self._callsite_report_and_decision()
        code, out, err = self.run_cli(
            "verify-stage", "stage-8a",
            "--decisions", str(decisions_path),
            "--artifact", str(report_path),
            "--author", AUTHOR,
            "--author-run", "run-author",
            "--verifier", VERIFIER,
            "--verifier-run", "run-verifier",
            "--policy", POLICY_REL,
            "--source-commit", "deadbeef",
            "--json",
        )
        self.assertEqual(code, 0, out + err)
        verification = json.loads(self.verification_files()[-1].read_text())
        before = report_path.read_text()
        base_args = [
            "decide-callsites",
            "--decisions", str(decisions_path),
            "--reviewer", VERIFIER,
            "--issuer-kind", "verifier-agent",
            "--verification-id", verification["verification_id"],
            "--policy", POLICY_REL,
            "--decided-at", "2026-12-12",
        ]
        code, out, err = self.run_cli(*base_args)
        self.assertEqual(code, 2, out + err)
        self.assertIn("no closed commit-reveal sampling batch", err)
        self.assertEqual(report_path.read_text(), before)
        self.assertTrue(
            (self.workspace / "ci" / "results" / "pending_human_steps").is_dir()
        )
        # A human seals and closes the batch, confirms the selected sample,
        # and the re-run records the low-tier decision with the verification
        # id and policy hash in both the report and ledger.
        self._run_callsite_batch(verification)
        code, out, err = self.run_cli(*base_args)
        self.assertEqual(code, 2, out + err)
        self.assertIn("signed human confirm or reject", err)
        code, out, err = self.spot_check(verification["verification_id"], "confirm")
        self.assertEqual(code, 0, out + err)
        code, out, err = self.run_cli(*base_args)
        self.assertEqual(code, 0, out + err)
        report = json.loads(report_path.read_text())
        row = next(item for item in report["callsites"] if item["callsite_id"] == callsite_id)
        self.assertEqual(row["risk_tier_source"], "verifier-agent")
        self.assertEqual(
            row["risk_review"]["verification_id"], verification["verification_id"]
        )
        self.assertEqual(row["risk_review"]["policy_sha256"], verification["policy"]["sha256"])
        ledger = (
            self.workspace / "ci" / "results" / "callsite_decisions.jsonl"
        ).read_text().splitlines()[-1]
        entry = json.loads(ledger)
        self.assertEqual(entry["issuer_kind"], "verifier-agent")
        self.assertEqual(entry["verification_id"], verification["verification_id"])
        self.assertEqual(entry["policy_sha256"], verification["policy"]["sha256"])

    # -- #297: validate the lane before sampling; a reject is terminal -------
    def _callsite_policy(self, rate=1.0):
        document = _policy_document(
            rules=[
                {
                    "artifact_kind": "callsite-risk-decision",
                    "risk_tier": "low",
                    "authority": "verifier-agent-allowed",
                }
            ],
            artifact_risk_tiers=[
                {"path_glob": "ci/results/c_static/*.json", "risk_tier": "low"}
            ],
            spot_check_rate=rate,
        )
        self.write_json(self.workspace / POLICY_REL, document)
        code, out, err = self.sign()
        self.assertEqual(code, 0, out + err)

    def _verify_callsite_decisions(self, decisions_path, report_path):
        code, out, err = self.run_cli(
            "verify-stage", "stage-8a",
            "--decisions", str(decisions_path),
            "--artifact", str(report_path),
            "--author", AUTHOR,
            "--author-run", "run-author",
            "--verifier", VERIFIER,
            "--verifier-run", "run-verifier",
            "--policy", POLICY_REL,
            "--source-commit", "deadbeef",
            "--json",
        )
        self.assertEqual(code, 0, out + err)
        return json.loads(self.verification_files()[-1].read_text())

    def _decide_callsite(self, decisions_path, verification_id, *, reviewer=VERIFIER):
        return self.run_cli(
            "decide-callsites",
            "--decisions", str(decisions_path),
            "--reviewer", reviewer,
            "--issuer-kind", "verifier-agent",
            "--verification-id", verification_id,
            "--policy", POLICY_REL,
            "--decided-at", "2026-12-12",
        )

    def _pending_files(self):
        directory = self.workspace / "ci" / "results" / "pending_human_steps"
        return sorted(directory.glob("*.json")) if directory.is_dir() else []

    def _append_spot_row(self, verification, decision, reviewer="alice", batch_id="batch-1"):
        """Append a correctly signed spot-check row without the writer's guard.

        Simulates a human writing the two-row reject-then-confirm case (or a
        rewritten history): the read path must still refuse it because a
        reject is terminal. The row is signed, so the test exercises the
        reducer rather than signature verification (chainlink #293).
        """
        descriptor = json.loads(self.descriptor_path.read_text())
        batches, _problems = acceptance_policy.read_sampling_events(
            self.workspace, descriptor
        )
        batch = batches[batch_id]
        row = acceptance_policy.build_spot_check_record(
            verification_id=verification["verification_id"],
            verification_sha256=verification["record_sha256"],
            artifact={
                "path": verification["artifact"]["path"],
                "sha256": verification["artifact"]["sha256"],
            },
            policy={
                "path": verification["policy"]["path"],
                "sha256": verification["policy"]["sha256"],
                "event_sha256": verification["policy"].get("event_sha256"),
                "policy_id": verification["policy"].get("policy_id"),
                "version": verification["policy"].get("version"),
            },
            sampling={"batch_id": batch_id, "commitment": batch["commitment"]},
            decision=decision,
            reviewer=reviewer,
            reviewed_at="2026-12-12",
            signer="alice",
            allowed_signers=self.allowed_signers_path.read_text(),
        )
        row["signature"] = acceptance_policy.sign_policy_payload(
            acceptance_policy.spot_check_signature_payload(row),
            signing_key=self.signing_key_path,
            namespace=acceptance_policy.SPOT_CHECK_SIGNATURE_NAMESPACE,
        )
        row["spot_check_hash"] = acceptance_policy.spot_check_hash(row)
        acceptance_policy.append_spot_check(self.workspace, row)

    def _run_callsite_batch(self, verification, batch_id="batch-1"):
        code, out, err = self.open_batch(batch_id)
        self.assertEqual(code, 0, out + err)
        code, out, err = self.seal_batch(
            [verification["verification_id"]], batch_id
        )
        self.assertEqual(code, 0, out + err)
        code, out, err = self.close_batch(batch_id)
        self.assertEqual(code, 0, out + err)

    def test_an_ineligible_sampled_decision_emits_no_confirm_remedy(self):
        """Chainlink #297 finding B: the lane is validated before sampling.

        A record the verifier lane refuses (wrong reviewer) must not leave a
        pending spot-check remedy, because that remedy would name a decision
        the command will refuse even after a human confirms it.
        """
        self._callsite_policy()
        report_path, decisions_path, _ = self._callsite_report_and_decision()
        verification = self._verify_callsite_decisions(decisions_path, report_path)
        before = report_path.read_text()
        code, out, err = self._decide_callsite(
            decisions_path, verification["verification_id"], reviewer="someone-else"
        )
        self.assertEqual(code, 2, out + err)
        self.assertIn("not the verification record's verifier", err)
        self.assertNotIn("sampled for human spot-check", out + err)
        self.assertEqual(self._pending_files(), [])
        self.assertEqual(report_path.read_text(), before)
        self.assertFalse(
            (self.workspace / "ci" / "results" / "callsite_decisions.jsonl").exists()
        )

    def test_a_rejected_spot_check_is_terminal_and_emits_no_confirm_remedy(self):
        self._callsite_policy()
        report_path, decisions_path, _ = self._callsite_report_and_decision()
        verification = self._verify_callsite_decisions(decisions_path, report_path)
        self._run_callsite_batch(verification)
        code, out, err = self.spot_check(verification["verification_id"], "reject")
        self.assertEqual(code, 0, out + err)
        before = report_path.read_text()
        code, out, err = self._decide_callsite(
            decisions_path, verification["verification_id"]
        )
        self.assertEqual(code, 2, out + err)
        self.assertIn("terminal", err)
        self.assertNotIn("--decision confirm", out + err)
        self.assertEqual(self._pending_files(), [])
        self.assertEqual(report_path.read_text(), before)
        self.assertFalse(
            (self.workspace / "ci" / "results" / "callsite_decisions.jsonl").exists()
        )

    def test_a_confirm_cannot_be_recorded_after_a_reject(self):
        self._callsite_policy()
        report_path, decisions_path, _ = self._callsite_report_and_decision()
        verification = self._verify_callsite_decisions(decisions_path, report_path)
        self._run_callsite_batch(verification)
        code, out, err = self.spot_check(verification["verification_id"], "reject")
        self.assertEqual(code, 0, out + err)
        code, out, err = self.spot_check(verification["verification_id"], "confirm")
        self.assertEqual(code, 2, out + err)
        self.assertIn("terminal", err)

    def test_a_reject_then_confirm_history_is_still_terminal(self):
        self._callsite_policy()
        report_path, decisions_path, _ = self._callsite_report_and_decision()
        verification = self._verify_callsite_decisions(decisions_path, report_path)
        self._run_callsite_batch(verification)
        self._append_spot_row(verification, "reject")
        self._append_spot_row(verification, "confirm")
        before = report_path.read_text()
        code, out, err = self._decide_callsite(
            decisions_path, verification["verification_id"]
        )
        self.assertEqual(code, 2, out + err)
        self.assertIn("terminal", err)
        self.assertNotIn("--decision confirm", out + err)
        self.assertEqual(self._pending_files(), [])
        self.assertEqual(report_path.read_text(), before)

    def test_a_corrupt_spot_check_ledger_fails_closed(self):
        self._callsite_policy()
        report_path, decisions_path, _ = self._callsite_report_and_decision()
        verification = self._verify_callsite_decisions(decisions_path, report_path)
        self._run_callsite_batch(verification)
        ledger = self.workspace / "ci" / "results" / "acceptance_spot_checks.jsonl"
        ledger.parent.mkdir(parents=True, exist_ok=True)
        ledger.write_text("this is not a spot-check row\n")
        before = report_path.read_text()
        code, out, err = self._decide_callsite(
            decisions_path, verification["verification_id"]
        )
        self.assertEqual(code, 2, out + err)
        self.assertIn("corrupt", err)
        self.assertNotIn("--decision confirm", out + err)
        self.assertEqual(self._pending_files(), [])
        self.assertEqual(report_path.read_text(), before)
        self.assertFalse(
            (self.workspace / "ci" / "results" / "callsite_decisions.jsonl").exists()
        )

    def test_verify_stage_binds_a_call_site_batch_and_consumes_it_once(self):
        """Chainlink #296: verify-stage records the exact batch; decide-callsites
        accepts it once and refuses a replay."""
        document = _policy_document(
            rules=[
                {
                    "artifact_kind": "callsite-risk-decision",
                    "risk_tier": "low",
                    "authority": "verifier-agent-allowed",
                }
            ],
            artifact_risk_tiers=[
                {"path_glob": "ci/results/c_static/*.json", "risk_tier": "low"}
            ],
        )
        self.write_json(self.workspace / POLICY_REL, document)
        code, out, err = self.sign()
        self.assertEqual(code, 0, out + err)
        report_path, decisions_path, callsite_id = self._callsite_report_and_decision()

        code, out, err = self.run_cli(
            "verify-stage", "stage-8a",
            "--decisions", str(decisions_path),
            "--artifact", str(report_path),
            "--author", AUTHOR,
            "--author-run", "run-author",
            "--verifier", VERIFIER,
            "--verifier-run", "run-verifier",
            "--policy", POLICY_REL,
            "--source-commit", "deadbeef",
            "--json",
        )
        self.assertEqual(code, 0, out + err)
        record = json.loads(self.verification_files()[-1].read_text())
        self.assertEqual(record["artifact"]["kind"], "callsite-risk-decision")
        self.assertEqual(record["artifact"]["risk_tier"], "low")
        self.assertEqual(record["stage"], "stage-8a")
        manifest = record["inputs"]["callsite_decisions"]
        self.assertEqual(manifest["version"], 1)
        self.assertEqual(manifest["decisions"], [{
            "report_id": "crates_scheduler",
            "callsite_id": callsite_id,
            "risk_tier": "low",
            "rationale": "low-risk intra-concept helper",
        }])
        self.assertEqual(
            manifest["reports"],
            {
                "ci/results/c_static/crates_scheduler.json": acceptance_policy.sha256_file(
                    report_path
                )
            },
        )

        args = [
            "decide-callsites",
            "--decisions", str(decisions_path),
            "--reviewer", VERIFIER,
            "--issuer-kind", "verifier-agent",
            "--verification-id", record["verification_id"],
            "--policy", POLICY_REL,
            "--decided-at", "2026-12-12",
        ]
        code, out, err = self.run_cli(*args)
        self.assertEqual(code, 0, out + err)
        ledger = (
            self.workspace / "ci" / "results" / "callsite_decisions.jsonl"
        ).read_text().splitlines()
        self.assertEqual(len([line for line in ledger if line.strip()]), 1)

        # The same verification record cannot authorize a second batch.
        code, out, err = self.run_cli(*args)
        self.assertEqual(code, 2, out + err)
        self.assertIn("already been consumed", err)

    def test_human_callsite_lane_refuses_verifier_flags(self):
        self._callsite_policy()
        _report_path, decisions_path, _ = self._callsite_report_and_decision()
        code, _out, err = self.run_cli(
            "decide-callsites",
            "--decisions",
            str(decisions_path),
            "--reviewer",
            "alice",
            "--verification-id",
            "VR-" + "a" * 16,
            "--decided-at",
            "2026-12-12",
        )
        self.assertEqual(code, 2)
        self.assertIn("only meaningful with --issuer-kind verifier-agent", err)

    def test_decide_callsites_refuses_a_decisions_file_outside_the_workspace(self):
        self._callsite_policy()
        self._callsite_report_and_decision()
        with tempfile.TemporaryDirectory() as outside:
            path = Path(outside) / "decisions.json"
            path.write_text(json.dumps({"decisions": []}))
            code, _out, err = self.run_cli(
                "decide-callsites",
                "--decisions",
                str(path),
                "--reviewer",
                "alice",
            )
        self.assertEqual(code, 2)
        self.assertIn("outside the workspace", err)


@unittest.skipUnless(SSH_KEYGEN, "ssh-keygen is required for signed policy tests")
class Acceptance293ChainedPolicyTest(AcceptanceFixture):
    """Chainlink #293: replay-resistant policy history and signed spot checks.

    The negative cases are the design: a copied acceptance after a revocation,
    a skipped sequence, a wrong predecessor and concurrent siblings all break
    the chain; legacy rows are archived, never authority; and re-accepting
    identical policy bytes is a new event that cannot revive an old grant.
    """

    def policy_rows(self):
        path = self.workspace / acceptance_policy.POLICY_LEDGER_REL
        return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]

    def write_policy_rows(self, rows):
        path = self.workspace / acceptance_policy.POLICY_LEDGER_REL
        path.write_text("".join(json.dumps(row, sort_keys=True) + "\n" for row in rows))

    def test_a_replayed_acceptance_after_a_revocation_breaks_the_chain(self):
        self.assertEqual(self.sign()[0], 0)
        self.assertEqual(self.revoke()[0], 0)
        rows = self.policy_rows()
        # An agent able to append to the ledger copies the old signed
        # acceptance after the signed revocation to un-revoke the policy.
        self.write_policy_rows([*rows, rows[0]])

        code, _out, err = self.verify()
        self.assertEqual(code, 1, err)
        self.assertIn("sequence", err)
        self.assertIn("not authority", err)

    def test_a_skipped_sequence_is_refused(self):
        self.assertEqual(self.sign()[0], 0)
        self.assertEqual(self.revoke()[0], 0)
        rows = self.policy_rows()
        rows[-1]["sequence"] = 4
        rows[-1]["revocation_hash"] = acceptance_policy._policy_revocation_hash(rows[-1])
        self.write_policy_rows(rows)
        code, _out, err = self.verify()
        self.assertEqual(code, 1, err)
        self.assertIn("sequence", err)

    def test_a_wrong_predecessor_is_refused(self):
        self.assertEqual(self.sign()[0], 0)
        self.assertEqual(self.revoke()[0], 0)
        rows = self.policy_rows()
        rows[-1]["previous_event_sha256"] = "sha256:" + "9" * 64
        rows[-1]["revocation_hash"] = acceptance_policy._policy_revocation_hash(rows[-1])
        self.write_policy_rows(rows)
        code, _out, err = self.verify()
        self.assertEqual(code, 1, err)
        self.assertIn("predecessor", err)

    def test_concurrent_siblings_are_refused(self):
        self.assertEqual(self.sign()[0], 0)
        rows = self.policy_rows()
        self.write_policy_rows([*rows, rows[0]])
        code, _out, err = self.verify()
        self.assertEqual(code, 1, err)
        self.assertIn("sequence", err)

    def test_a_legacy_signed_row_is_archived_not_authority(self):
        # A pre-#293 1.1 row is a real SSH signature, but it has no chain.
        document = json.loads((self.workspace / POLICY_REL).read_text())
        document["review"] = {"reviewer": "alice", "reviewed_at": "2026-12-12"}
        self.write_json(self.workspace / POLICY_REL, document)
        content = json.dumps(document, indent=2) + "\n"
        row = {
            "kind": acceptance_policy.POLICY_KIND,
            "schema_version": acceptance_policy.PREVIOUS_SIGNED_POLICY_LEDGER_SCHEMA_VERSION,
            "policy_path": POLICY_REL,
            "policy_sha256": acceptance_policy.sha256_bytes(content.encode("utf-8")),
            "policy_id": document["policy_id"],
            "policy_version": document["version"],
            "reviewer": "alice",
            "reviewed_at": "2026-12-12",
            "signer": "alice",
            "signature_namespace": acceptance_policy.POLICY_SIGNATURE_NAMESPACE,
            "allowed_signers": self.allowed_signers_path.read_text(),
            "allowed_signers_sha256": acceptance_policy.sha256_text(
                self.allowed_signers_path.read_text()
            ),
            "signature": "-----BEGIN SSH SIGNATURE-----\nAAAA\n-----END SSH SIGNATURE-----\n",
            "acceptance_hash": "sha256:" + "0" * 64,
            "logged_at": "2026-12-12T00:00:00+00:00",
        }
        ledger = self.workspace / acceptance_policy.POLICY_LEDGER_REL
        ledger.parent.mkdir(parents=True, exist_ok=True)
        ledger.write_text(json.dumps(row, sort_keys=True) + "\n")

        code, _out, err = self.verify()
        self.assertEqual(code, 1, err)
        self.assertIn("legacy", err)
        self.assertIn("re-sign", err)

        self.assertEqual(self.sign()[0], 0)
        genesis = self.policy_rows()[-1]
        self.assertEqual(genesis["sequence"], 1)
        self.assertTrue(genesis["legacy_ledger_sha256"].startswith("sha256:"))
        code, out, err = self.verify()
        self.assertEqual(code, 0, out + err)

    def test_reaccepting_identical_bytes_cannot_revive_an_old_grant(self):
        self.assertEqual(self.sign()[0], 0)
        code, out, err = self.verify()
        self.assertEqual(code, 0, out + err)
        record_path = self.verification_files()[0]
        record = json.loads(record_path.read_text())
        first_event = record["policy"]["event_sha256"]

        # Revoke and re-accept the identical bytes: the policy hash is the
        # same, but the acceptance event hash is new.
        self.assertEqual(self.revoke()[0], 0)
        self.assertEqual(self.sign()[0], 0)
        descriptor = json.loads(self.descriptor_path.read_text())
        current = acceptance_policy.load_policy(
            self.workspace, descriptor, policy_path=self.workspace / POLICY_REL
        )
        self.assertNotEqual(current.event_hash, first_event)

        code, _out, err = self.run_cli(
            "authorize-write",
            "--issue",
            "283",
            "--path",
            BOUNDARY_REL,
            "--op",
            "write",
            "--issuer",
            VERIFIER,
            "--issuer-kind",
            "verifier-agent",
            "--one-shot",
            "--verification",
            str(record_path),
            "--note",
            f"acceptance verification={record['verification_id']} "
            f"policy={record['policy']['sha256']} event={first_event}",
        )
        self.assertEqual(code, 2)
        self.assertIn("acceptance event", err)

        # approve-stage also refuses to select the old record: it must be
        # re-made under the new acceptance.
        code, out, err = self.approve()
        self.assertEqual(code, 3, out + err)
        self.assertIn("no valid verification record", out)

    def test_a_forged_self_hashed_confirm_cannot_release_a_sampled_approval(self):
        self.write_json(
            self.workspace / POLICY_REL, _policy_document(spot_check_rate=1.0)
        )
        self.assertEqual(self.sign()[0], 0)
        code, out, err = self.verify()
        self.assertEqual(code, 0, out + err)
        verification = json.loads(self.verification_files()[-1].read_text())
        self.run_batch([verification["verification_id"]])

        # The #291 self-hashed shape: an agent can fabricate it.
        ledger = self.workspace / acceptance_policy.SPOT_CHECK_LEDGER_REL
        ledger.parent.mkdir(parents=True, exist_ok=True)
        forged = {
            "kind": acceptance_policy.SPOT_CHECK_KIND,
            "schema_version": acceptance_policy.LEGACY_SPOT_CHECK_SCHEMA_VERSION,
            "verification_id": verification["verification_id"],
            "artifact": {
                "path": verification["artifact"]["path"],
                "sha256": verification["artifact"]["sha256"],
            },
            "policy": {
                "path": POLICY_REL,
                "sha256": verification["policy"]["sha256"],
            },
            "decision": "confirm",
            "review": {"reviewer": "alice", "reviewed_at": "2026-12-12"},
            "logged_at": "2026-12-12T00:00:00+00:00",
        }
        forged["spot_check_id"] = acceptance_policy.spot_check_id_for(forged)
        forged["spot_check_hash"] = acceptance_policy.spot_check_hash(forged)
        ledger.write_text(json.dumps(forged, sort_keys=True) + "\n")

        code, out, err = self.approve()
        self.assertEqual(code, 3, out + err)
        self.assertEqual(json.loads(out)["results"][0]["spot_check"], "pending")
        self.assertEqual(self.approval_rows(), [])

    def test_a_tampered_signed_confirm_is_refused_not_trusted(self):
        self.write_json(
            self.workspace / POLICY_REL, _policy_document(spot_check_rate=1.0)
        )
        self.assertEqual(self.sign()[0], 0)
        code, out, err = self.verify()
        self.assertEqual(code, 0, out + err)
        verification = json.loads(out)["records"][0]
        self.run_batch([verification["verification_id"]])
        self.assertEqual(self.spot_check(verification["verification_id"], "confirm")[0], 0)

        ledger = self.workspace / acceptance_policy.SPOT_CHECK_LEDGER_REL
        row = json.loads(ledger.read_text().splitlines()[-1])
        row["decision"] = "reject"
        row["spot_check_hash"] = acceptance_policy.spot_check_hash(row)
        row["spot_check_id"] = acceptance_policy.spot_check_id_for(row)
        ledger.write_text(json.dumps(row, sort_keys=True) + "\n")

        code, out, err = self.approve()
        self.assertEqual(code, 1, out + err)
        self.assertIn("does not verify", json.loads(out)["results"][0]["reason"])

    def test_a_confirm_signed_in_the_policy_namespace_is_refused(self):
        self.write_json(
            self.workspace / POLICY_REL, _policy_document(spot_check_rate=1.0)
        )
        self.assertEqual(self.sign()[0], 0)
        code, out, err = self.verify()
        self.assertEqual(code, 0, out + err)
        verification = json.loads(out)["records"][0]
        self.run_batch([verification["verification_id"]])
        self.assertEqual(self.spot_check(verification["verification_id"], "confirm")[0], 0)

        ledger = self.workspace / acceptance_policy.SPOT_CHECK_LEDGER_REL
        row = json.loads(ledger.read_text().splitlines()[-1])
        row["signature_namespace"] = acceptance_policy.POLICY_SIGNATURE_NAMESPACE
        row["spot_check_hash"] = acceptance_policy.spot_check_hash(row)
        ledger.write_text(json.dumps(row, sort_keys=True) + "\n")
        code, out, err = self.approve()
        self.assertEqual(code, 1, out + err)
        self.assertIn("namespace", json.loads(out)["results"][0]["reason"])

    def test_a_reject_excludes_the_confirm_remedy_for_approve_stage(self):
        self.write_json(
            self.workspace / POLICY_REL, _policy_document(spot_check_rate=1.0)
        )
        self.assertEqual(self.sign()[0], 0)
        code, out, err = self.verify()
        self.assertEqual(code, 0, out + err)
        verification = json.loads(out)["records"][0]
        self.run_batch([verification["verification_id"]])
        self.assertEqual(self.spot_check(verification["verification_id"], "reject")[0], 0)
        code, out, err = self.approve()
        self.assertEqual(code, 3, out + err)
        result = json.loads(out)["results"][0]
        self.assertIn("rejected", result["reason"])
        script = Path(result["script"]).read_text()
        record = Path(result["pending_record"]).read_text()
        self.assertNotIn("--decision confirm", script)
        self.assertNotIn("--decision confirm", record)
        self.assertIn("verify-stage", script)

    def test_a_candidate_is_pending_until_the_batch_closes(self):
        self.write_json(
            self.workspace / POLICY_REL, _policy_document(spot_check_rate=1.0)
        )
        self.assertEqual(self.sign()[0], 0)
        code, out, err = self.verify()
        self.assertEqual(code, 0, out + err)
        verification = json.loads(out)["records"][0]
        self.assertEqual(self.open_batch()[0], 0)
        self.assertEqual(self.seal_batch([verification["verification_id"]])[0], 0)
        code, out, err = self.approve()
        self.assertEqual(code, 3, out + err)
        self.assertIn("not closed", json.loads(out)["results"][0]["reason"])
        self.assertEqual(self.approval_rows(), [])

    def test_an_incorrect_reveal_is_refused(self):
        self.write_json(
            self.workspace / POLICY_REL, _policy_document(spot_check_rate=1.0)
        )
        self.assertEqual(self.sign()[0], 0)
        code, out, err = self.verify()
        self.assertEqual(code, 0, out + err)
        verification = json.loads(out)["records"][0]
        self.assertEqual(self.open_batch()[0], 0)
        self.assertEqual(self.seal_batch([verification["verification_id"]])[0], 0)
        wrong = self.workspace / "wrong.secret"
        wrong.write_text("cd" * 32 + "\n")
        code, _out, err = self.run_cli(
            "spot-check-batch",
            "--stage",
            "close",
            "--batch-id",
            "batch-1",
            "--secret-file",
            str(wrong),
            "--reviewer",
            "alice",
            "--signing-key",
            str(self.signing_key_path),
            "--allowed-signers",
            str(self.allowed_signers_path),
            "--signer",
            "alice",
        )
        self.assertEqual(code, 2)
        self.assertIn("does not reproduce", err)

    def test_a_confirm_from_an_earlier_acceptance_does_not_carry_over(self):
        self.write_json(
            self.workspace / POLICY_REL, _policy_document(spot_check_rate=1.0)
        )
        self.assertEqual(self.sign()[0], 0)
        code, out, err = self.verify()
        self.assertEqual(code, 0, out + err)
        verification = json.loads(out)["records"][0]
        self.run_batch([verification["verification_id"]])
        self.assertEqual(self.spot_check(verification["verification_id"], "confirm")[0], 0)

        # A new acceptance event (revoke + re-sign) retires the old batch and
        # the old verification record: neither the confirm nor the record
        # carries over.
        self.assertEqual(self.revoke()[0], 0)
        self.assertEqual(self.sign()[0], 0)
        code, out, err = self.approve()
        self.assertEqual(code, 3, out + err)
        self.assertIn("no valid verification record", json.loads(out)["results"][0]["reason"])
        self.assertEqual(self.approval_rows(), [])

    def test_duplicate_artifact_slots_are_refused_at_seal(self):
        self.write_json(
            self.workspace / POLICY_REL, _policy_document(spot_check_rate=1.0)
        )
        self.assertEqual(self.sign()[0], 0)
        code, out, err = self.verify()
        self.assertEqual(code, 0, out + err)
        first = json.loads(self.verification_files()[0].read_text())
        second = json.loads(json.dumps(first))
        second["verifier"]["run_id"] = "run-verifier-2"
        second["verification_id"] = acceptance_policy.verification_id_for(second)
        second["record_sha256"] = acceptance_policy.verification_record_hash(second)
        acceptance_policy.write_verification_record(self.workspace, second)
        self.assertEqual(len(self.verification_files()), 2)

        self.assertEqual(self.open_batch()[0], 0)
        code, _out, err = self.seal_batch(
            [first["verification_id"], second["verification_id"]]
        )
        self.assertEqual(code, 2)
        self.assertIn("duplicate slots", err)

    def test_a_second_closed_batch_for_one_candidate_is_refused(self):
        self.write_json(
            self.workspace / POLICY_REL, _policy_document(spot_check_rate=1.0)
        )
        self.assertEqual(self.sign()[0], 0)
        code, out, err = self.verify()
        self.assertEqual(code, 0, out + err)
        verification = json.loads(out)["records"][0]
        self.run_batch([verification["verification_id"]], "batch-1")
        self.run_batch([verification["verification_id"]], "batch-2")
        code, out, err = self.approve()
        self.assertEqual(code, 1, out + err)
        self.assertIn("more than one closed sampling batch", json.loads(out)["results"][0]["reason"])

    def test_a_candidate_added_after_the_seal_is_not_trusted(self):
        self.write_json(
            self.workspace / POLICY_REL, _policy_document(spot_check_rate=1.0)
        )
        self.assertEqual(self.sign()[0], 0)
        code, out, err = self.verify()
        self.assertEqual(code, 0, out + err)
        verification = json.loads(out)["records"][0]
        self.assertEqual(self.open_batch()[0], 0)
        self.assertEqual(self.seal_batch([verification["verification_id"]])[0], 0)
        ledger = self.workspace / acceptance_policy.SAMPLING_LEDGER_REL
        rows = [json.loads(line) for line in ledger.read_text().splitlines() if line.strip()]
        rows[-1]["candidates"].append(
            {
                "verification_id": "VR-" + "f" * 16,
                "verification_sha256": "sha256:" + "1" * 64,
                "artifact_path": "specs/other.json",
                "artifact_sha256": "sha256:" + "2" * 64,
                "slot": "specs/other.json",
            }
        )
        rows[-1]["sampling_hash"] = acceptance_policy.sampling_event_hash(rows[-1])
        ledger.write_text("".join(json.dumps(row, sort_keys=True) + "\n" for row in rows))
        code, _out, err = self.close_batch()
        self.assertEqual(code, 2)
        self.assertIn("does not verify", err)

    def test_a_selected_unconfirmed_record_backs_no_grant(self):
        self.write_json(
            self.workspace / POLICY_REL, _policy_document(spot_check_rate=1.0)
        )
        self.assertEqual(self.sign()[0], 0)
        code, out, err = self.verify()
        self.assertEqual(code, 0, out + err)
        record_path = self.verification_files()[0]
        record = json.loads(record_path.read_text())
        self.run_batch([record["verification_id"]])
        descriptor = json.loads(self.descriptor_path.read_text())
        self.assertEqual(
            write_authorization.passing_verification_ids(self.workspace, descriptor), {}
        )
        code, _out, err = self.run_cli(
            "authorize-write",
            "--issue",
            "283",
            "--path",
            BOUNDARY_REL,
            "--op",
            "write",
            "--issuer",
            VERIFIER,
            "--issuer-kind",
            "verifier-agent",
            "--one-shot",
            "--verification",
            str(record_path),
            "--note",
            f"acceptance verification={record['verification_id']} "
            f"policy={record['policy']['sha256']} event={record['policy']['event_sha256']}",
        )
        self.assertEqual(code, 2)
        self.assertIn("no signed human confirm", err)

        self.assertEqual(self.spot_check(record["verification_id"], "confirm")[0], 0)
        backing = write_authorization.passing_verification_ids(self.workspace, descriptor)
        self.assertIn(record["verification_id"], backing)

    def test_doctor_reports_a_revoked_policy(self):
        self.assertEqual(self.sign()[0], 0)
        self.assertEqual(self.revoke(reason="suspected weakness")[0], 0)
        code, out, err = self.run_cli("doctor", "acceptance", "--json")
        self.assertEqual(code, 0, out + err)
        report = json.loads(out)
        self.assertTrue(report["policy_state"]["revoked"])
        self.assertIn("revoked-policy", [finding["code"] for finding in report["findings"]])

    def test_revoke_uses_the_latest_signed_row_when_the_file_was_edited(self):
        self.assertEqual(self.sign()[0], 0)
        descriptor = json.loads(self.descriptor_path.read_text())
        signed_sha = acceptance_policy.load_policy(
            self.workspace, descriptor, policy_path=self.workspace / POLICY_REL
        ).sha256
        document = json.loads((self.workspace / POLICY_REL).read_text())
        document["rules"][0]["risk_tier"] = "low"
        self.write_json(self.workspace / POLICY_REL, document)

        code, out, err = self.revoke(reason="revoke the signed pin, not the edit")
        self.assertEqual(code, 0, out + err)
        descriptor = json.loads(self.descriptor_path.read_text())
        policy = acceptance_policy.load_policy(
            self.workspace, descriptor, policy_path=self.workspace / POLICY_REL
        )
        self.assertTrue(policy.revoked)
        self.assertEqual(policy.revocation_reason, "revoke the signed pin, not the edit")
        self.assertEqual(policy.sha256, signed_sha)

    def test_already_revoked_message_names_the_reason_not_the_actor(self):
        self.assertEqual(self.sign()[0], 0)
        self.assertEqual(self.revoke(reason="do-not-trust")[0], 0)
        code, _out, err = self.revoke(reason="again")
        self.assertEqual(code, 2)
        self.assertIn("reason: 'do-not-trust'", err)
        self.assertNotIn("revoked at 2026-12-14 by do-not-trust", err)


@unittest.skipUnless(SSH_KEYGEN, "ssh-keygen is required for policy signing tests")
class Acceptance294StageManifestTest(AcceptanceFixture):
    """Chainlink #294: stage manifest + check-stage orchestration."""

    MANIFEST_REL = "specs/stage-manifest.json"
    CONCEPT_REL_ABS = CONCEPT_REL

    def default_declaration(self, **overrides):
        declaration = {
            "artifact_kind": "boundary",
            "permitted_paths": [BOUNDARY_REL],
            "producer": {"identity": AUTHOR, "run_id": "run-author", "kind": "agent"},
            "verifier": {"identity": VERIFIER, "run_id": "run-verifier", "kind": "agent"},
            "approver": {"identity": VERIFIER, "run_id": "run-verifier", "kind": "agent"},
            "required_checks": ["validate", "gate:g18"],
            "predecessors": [],
            "handoff_evidence": [],
        }
        declaration.update(overrides)
        return declaration

    def manifest_document(self, declarations=None, stage="stage-3"):
        return {
            "schema_version": "1.0",
            "kind": "ligature.stage-manifest",
            "stages": [
                {
                    "stage": stage,
                    "artifacts": declarations
                    if declarations is not None
                    else [self.default_declaration()],
                }
            ],
        }

    def pin_manifest(self, document, *, sign_policy=True, mutate_policy=None):
        manifest_path = self.workspace / self.MANIFEST_REL
        self.write_json(manifest_path, document)
        policy_doc = json.loads((self.workspace / POLICY_REL).read_text())
        policy_doc["stage_manifest"] = {
            "path": self.MANIFEST_REL,
            "sha256": acceptance_policy.sha256_file(manifest_path),
        }
        if mutate_policy:
            mutate_policy(policy_doc)
        self.write_json(self.workspace / POLICY_REL, policy_doc)
        if sign_policy:
            return self.sign()
        return (0, "", "")

    def check_stage(self, stage="stage-3"):
        return self.run_cli("check-stage", "--stage", stage, "--policy", POLICY_REL, "--json")

    def test_manifest_check_stage_ready_approve_complete(self):
        self.assertEqual(self.pin_manifest(self.manifest_document())[0], 0)
        code, out, err = self.check_stage()
        self.assertEqual(code, 0, out + err)
        report = json.loads(out)
        self.assertEqual(report["kind"], "ligature.stage-check")
        self.assertTrue(report["read_only"])
        self.assertEqual(report["summary"]["ready"], 1)
        item = report["artifacts"][0]
        self.assertEqual(item["status"], "ready")
        self.assertEqual(item["reasons"][0]["code"], "needs-verification")

        code, out, err = self.verify()
        self.assertEqual(code, 0, out + err)
        code, out, err = self.check_stage()
        self.assertEqual(code, 0, out + err)
        item = json.loads(out)["artifacts"][0]
        self.assertEqual(item["status"], "ready")
        self.assertEqual(item["reasons"][0]["code"], "verification-passed")

        code, out, err = self.approve()
        self.assertEqual(code, 0, out + err)
        code, out, err = self.check_stage()
        self.assertEqual(code, 0, out + err)
        report = json.loads(out)
        item = report["artifacts"][0]
        self.assertEqual(item["status"], "complete")
        self.assertEqual(item["reasons"][0]["code"], "verifier-approved")
        self.assertEqual(report["summary"]["complete"], 1)

    def test_missing_manifest_declaration_is_human_required(self):
        # The manifest declares only a different path: the staged boundary is
        # not declared and must stay pending-human even though policy allows it.
        declaration = self.default_declaration(
            permitted_paths=["crates/other/specs/_boundaries/*.json"]
        )
        self.assertEqual(self.pin_manifest(self.manifest_document([declaration]))[0], 0)
        code, out, err = self.verify()
        self.assertEqual(code, 1)
        self.assertIn("not declared", out + err)
        code, out, err = self.check_stage()
        self.assertEqual(code, 3, out + err)
        item = json.loads(out)["artifacts"][0]
        self.assertEqual(item["status"], "pending-human")
        self.assertEqual(item["reasons"][0]["code"], "manifest-undeclared")
        code, out, err = self.approve()
        self.assertEqual(code, 3, out + err)
        self.assertEqual(json.loads(out)["results"][0]["reason_code"], "manifest-undeclared")

    def test_manifest_cannot_widen_policy_authority(self):
        self.assertEqual(
            self.pin_manifest(
                self.manifest_document(),
                mutate_policy=lambda doc: doc.update(
                    {
                        "rules": [
                            {
                                "artifact_kind": "boundary",
                                "risk_tier": "medium",
                                "authority": "human-required",
                            }
                        ]
                    }
                ),
            )[0],
            0,
        )
        code, out, err = self.verify()
        self.assertEqual(code, 0, out + err)
        code, out, err = self.approve()
        self.assertEqual(code, 3, out + err)
        result = json.loads(out)["results"][0]
        self.assertEqual(result["status"], "pending-human")
        self.assertFalse((self.workspace / BOUNDARY_REL).exists())
        code, out, err = self.check_stage()
        self.assertEqual(code, 3, out + err)
        item = json.loads(out)["artifacts"][0]
        self.assertEqual(item["status"], "pending-human")
        self.assertEqual(item["reasons"][0]["code"], "policy-human-required")

    def test_reserved_human_decision_delegation_is_refused(self):
        for kind, extra in (
            ("promotion", {}),
            ("closure", {}),
            ("policy", {}),
            ("risk-tier-lowering", {}),
            (
                "callsite-risk-decision",
                {"risk_tiers": ["high"], "permitted_paths": ["specs/_callsites/*.json"]},
            ),
        ):
            with self.subTest(kind=kind):
                declaration = self.default_declaration(
                    artifact_kind=kind,
                    permitted_paths=extra.get(
                        "permitted_paths", ["specs/_reserved/*.json"]
                    ),
                    **({"risk_tiers": extra["risk_tiers"]} if "risk_tiers" in extra else {}),
                )
                code, out, err = self.pin_manifest(
                    self.manifest_document([declaration]), sign_policy=False
                )
                code, out, err = self.sign()
                self.assertEqual(code, 2, out + err)
                self.assertIn("reserved human decision", out + err)

    def test_role_impersonation_is_refused(self):
        # Manifest producer must not be the declared verifier identity.
        bad_manifest = self.manifest_document(
            [
                self.default_declaration(
                    producer={"identity": VERIFIER, "run_id": "run-author", "kind": "agent"}
                )
            ]
        )
        self.assertEqual(self.pin_manifest(bad_manifest, sign_policy=False)[0], 0)
        code, out, err = self.sign()
        self.assertEqual(code, 2, out + err)
        self.assertTrue(
            "producer identity" in out + err or "automation identity" in out + err,
            out + err,
        )

        # verify-stage refuses a record attempting to act as the verifier role.
        self.assertEqual(
            self.pin_manifest(self.manifest_document())[0], 0
        )
        code, out, err = self.verify(author="someone-else", author_run="run-author")
        self.assertEqual(code, 1, out + err)
        self.assertIn("does not match the manifest role", out + err)

        # A hand-built record naming the wrong author is blocked by check-stage
        # and not approved.
        self.assertEqual(self.verify()[0], 0)
        record_path = self.verification_files()[0]
        record = json.loads(record_path.read_text())
        record["author"]["identity"] = "impostor"
        record["verification_id"] = acceptance_policy.verification_id_for(record)
        record["record_sha256"] = acceptance_policy.verification_record_hash(record)
        record_path.unlink()
        # Re-write under the recomputed id via the normal writer so it validates.
        record_path = acceptance_policy.write_verification_record(self.workspace, record)
        code, out, err = self.check_stage()
        self.assertEqual(code, 1, out + err)
        item = json.loads(out)["artifacts"][0]
        self.assertEqual(item["status"], "blocked")
        self.assertIn("role-impersonation", [r["code"] for r in item["reasons"]])
        code, out, err = self.approve()
        self.assertEqual(code, 3, out + err)
        self.assertFalse((self.workspace / BOUNDARY_REL).exists())

    def test_same_uid_approval_is_refused(self):
        self.assertEqual(self.pin_manifest(self.manifest_document())[0], 0)
        with mock.patch.object(
            acceptance_policy, "current_os_identity", return_value=dict(AUTHOR_OS)
        ):
            code, out, err = self.verify()
        self.assertEqual(code, 0, out + err)
        code, out, err = self.check_stage()
        self.assertEqual(code, 1, out + err)
        item = json.loads(out)["artifacts"][0]
        self.assertEqual(item["status"], "blocked")
        self.assertIn("same-user", [r["code"] for r in item["reasons"]])
        with mock.patch.object(
            acceptance_policy, "current_os_identity", return_value=dict(AUTHOR_OS)
        ):
            code, out, err = self.approve()
        self.assertEqual(code, 3, out + err)
        self.assertFalse((self.workspace / BOUNDARY_REL).exists())

    def test_stale_predecessor_hash_blocks_and_same_uid_both_ways(self):
        predecessor_rel = "crates/scheduler/specs/predecessor.json"
        predecessor = self.workspace / predecessor_rel
        self.write_json(predecessor, {"id": "p1"})
        digest = acceptance_policy.sha256_file(predecessor)
        declaration = self.default_declaration(
            predecessors=[{"path": predecessor_rel, "sha256": digest}]
        )
        self.assertEqual(
            self.pin_manifest(self.manifest_document([declaration]))[0], 0
        )
        code, out, err = self.check_stage()
        self.assertEqual(code, 0, out + err)
        self.assertEqual(json.loads(out)["artifacts"][0]["status"], "ready")

        self.write_json(predecessor, {"id": "p2"})
        code, out, err = self.check_stage()
        self.assertEqual(code, 1, out + err)
        item = json.loads(out)["artifacts"][0]
        self.assertEqual(item["status"], "blocked")
        self.assertEqual(item["reasons"][0]["code"], "stale-predecessor-hash")
        code, out, err = self.verify()
        self.assertEqual(code, 1, out + err)
        self.assertIn("hashes to", out + err)

    def test_cyclic_predecessor_dependencies_are_refused(self):
        concept = self.default_declaration(
            artifact_kind="concept",
            permitted_paths=[CONCEPT_REL],
            predecessors=[{"path": BOUNDARY_REL}],
        )
        boundary = self.default_declaration(
            predecessors=[{"path": CONCEPT_REL}]
        )
        document = self.manifest_document([concept, boundary])
        with self.assertRaisesRegex(acceptance_policy.AcceptanceError, "cyclic"):
            acceptance_policy.validate_stage_manifest(
                document,
                {
                    "write_set": {
                        "authorized_verifiers": [VERIFIER],
                    }
                },
            )
        self.assertEqual(
            self.pin_manifest(document, sign_policy=False)[0], 0
        )
        code, out, err = self.sign()
        self.assertEqual(code, 2, out + err)
        self.assertIn("cyclic", out + err)

    def test_manifest_digest_tamper_is_refused(self):
        self.assertEqual(self.pin_manifest(self.manifest_document())[0], 0)
        manifest_path = self.workspace / self.MANIFEST_REL
        document = json.loads(manifest_path.read_text())
        document["stages"][0]["artifacts"][0]["required_checks"] = ["validate"]
        self.write_json(manifest_path, document)
        code, out, err = self.check_stage()
        self.assertEqual(code, 1, out + err)
        report = json.loads(out)
        self.assertEqual(report["errors"][0]["code"], "manifest-invalid")
        self.assertIn("pinned", report["errors"][0]["message"])

@unittest.skipUnless(SSH_KEYGEN, "ssh-keygen is required for signed policy tests")
class Acceptance298HardeningTest(AcceptanceFixture):
    """Chainlink #298: review hardening of #293/#294."""

    MANIFEST_REL = "specs/stage-manifest.json"

    def default_declaration(self, **overrides):
        declaration = {
            "artifact_kind": "boundary",
            "permitted_paths": [BOUNDARY_REL],
            "producer": {"identity": AUTHOR, "run_id": "run-author", "kind": "agent"},
            "verifier": {"identity": VERIFIER, "run_id": "run-verifier", "kind": "agent"},
            "approver": {"identity": VERIFIER, "run_id": "run-verifier", "kind": "agent"},
            "required_checks": ["validate", "gate:g18"],
            "predecessors": [],
            "handoff_evidence": [],
        }
        declaration.update(overrides)
        return declaration

    def manifest_document(self, declarations=None, stage="stage-3"):
        return {
            "schema_version": "1.0",
            "kind": "ligature.stage-manifest",
            "stages": [
                {
                    "stage": stage,
                    "artifacts": declarations
                    if declarations is not None
                    else [self.default_declaration()],
                }
            ],
        }

    def pin_manifest(self, document):
        manifest_path = self.workspace / self.MANIFEST_REL
        self.write_json(manifest_path, document)
        policy_doc = json.loads((self.workspace / POLICY_REL).read_text())
        policy_doc["stage_manifest"] = {
            "path": self.MANIFEST_REL,
            "sha256": acceptance_policy.sha256_file(manifest_path),
        }
        self.write_json(self.workspace / POLICY_REL, policy_doc)
        code, out, err = self.sign()
        self.assertEqual(code, 0, out + err)

    def check_stage(self, stage="stage-3"):
        return self.run_cli("check-stage", "--stage", stage, "--policy", POLICY_REL, "--json")

    def descriptor(self):
        return json.loads(self.descriptor_path.read_text())

    def direct_open(self, descriptor, batch_id, secret_path):
        return acceptance_policy.open_sampling_batch(
            self.workspace,
            descriptor,
            batch_id=batch_id,
            secret_path=secret_path,
            reviewer="alice",
            policy_path=self.workspace / POLICY_REL,
            reviewed_at="2026-12-12",
            signing_key=self.signing_key_path,
            allowed_signers_path=self.allowed_signers_path,
            signer="alice",
        )

    def direct_seal(self, descriptor, batch_id, candidates_path):
        return acceptance_policy.seal_sampling_batch(
            self.workspace,
            descriptor,
            batch_id=batch_id,
            candidates_path=candidates_path,
            reviewer="alice",
            reviewed_at="2026-12-12",
            signing_key=self.signing_key_path,
            allowed_signers_path=self.allowed_signers_path,
            signer="alice",
        )

    def direct_close(self, descriptor, batch_id, secret_path):
        return acceptance_policy.close_sampling_batch(
            self.workspace,
            descriptor,
            batch_id=batch_id,
            secret_path=secret_path,
            reviewer="alice",
            reviewed_at="2026-12-12",
            signing_key=self.signing_key_path,
            allowed_signers_path=self.allowed_signers_path,
            signer="alice",
        )

    def direct_spot(self, descriptor, verification, decision):
        return acceptance_policy.record_spot_check(
            self.workspace,
            descriptor,
            verification_id=verification["verification_id"],
            decision=decision,
            reviewer="alice",
            reviewed_at="2026-12-12",
            sampling_batch_id="batch-1",
            signing_key=self.signing_key_path,
            allowed_signers_path=self.allowed_signers_path,
            signer="alice",
        )

    def signed_policy_with_rate(self, rate=1.0):
        self.write_json(
            self.workspace / POLICY_REL, _policy_document(spot_check_rate=rate)
        )
        code, out, err = self.sign()
        self.assertEqual(code, 0, out + err)

    def test_open_sampling_batch_refuses_a_reused_secret_commitment(self):
        self.signed_policy_with_rate()
        self.assertEqual(self.verify()[0], 0)
        secret = self.batch_secret("batch-1")
        self.assertEqual(self.open_batch("batch-1")[0], 0)
        self.assertEqual(self.seal_batch([json.loads(self.verification_files()[0].read_text())["verification_id"]], "batch-1")[0], 0)
        self.assertEqual(self.close_batch("batch-1")[0], 0)
        # A closed batch publishes the raw secret; reusing it for batch-2
        # would make the next selection predictable.
        code, _out, err = self.run_cli(
            "spot-check-batch",
            "--stage",
            "open",
            "--batch-id",
            "batch-2",
            "--secret-file",
            str(secret),
            "--reviewer",
            "alice",
            "--reviewed-at",
            "2026-12-12",
            "--signing-key",
            str(self.signing_key_path),
            "--allowed-signers",
            str(self.allowed_signers_path),
            "--signer",
            "alice",
        )
        self.assertEqual(code, 2, err)
        self.assertIn("reuses the secret", err)
        self.assertIn("batch-1", err)

    def test_concurrent_open_seal_close_keep_one_sampling_chain(self):
        self.signed_policy_with_rate()
        code, out, err = self.verify()
        self.assertEqual(code, 0, out + err)
        verification = json.loads(out)["records"][0]
        descriptor = self.descriptor()
        barrier = threading.Barrier(2)
        outcomes = []

        def run(worker, *args):
            barrier.wait()
            try:
                worker(*args)
                outcomes.append("ok")
            except acceptance_policy.AcceptanceError as exc:
                outcomes.append(str(exc))

        s1 = self.workspace / "s1.secret"
        s2 = self.workspace / "s2.secret"
        s1.write_text("11" * 32 + "\n")
        s2.write_text("22" * 32 + "\n")
        threads = [
            threading.Thread(target=run, args=(self.direct_open, descriptor, "batch-1", path))
            for path in (s1, s2)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertEqual(outcomes.count("ok"), 1, outcomes)
        batches, problems = acceptance_policy.read_sampling_events(self.workspace, descriptor)
        self.assertEqual(problems, [])
        self.assertEqual(len(batches["batch-1"]["events"]), 1)

        candidates = self.workspace / "candidates.json"
        candidates.write_text(json.dumps([verification["verification_id"]]) + "\n")
        outcomes.clear()
        barrier = threading.Barrier(2)
        threads = [
            threading.Thread(target=run, args=(self.direct_seal, descriptor, "batch-1", candidates))
            for _ in range(2)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertEqual(outcomes.count("ok"), 1, outcomes)
        batches, problems = acceptance_policy.read_sampling_events(self.workspace, descriptor)
        self.assertEqual(problems, [])
        self.assertEqual([e["sequence"] for e in batches["batch-1"]["events"]], [1, 2])

        # Identify which secret won the open race from the published
        # commitment.
        used_secret = s1
        opening = batches["batch-1"]["events"][0]
        expected_commitment = opening["commitment"]
        for candidate_path in (s1, s2):
            if acceptance_policy.sha256_bytes(bytes.fromhex(candidate_path.read_text().strip())) == expected_commitment:
                used_secret = candidate_path
                break
        outcomes.clear()
        barrier = threading.Barrier(2)
        threads = [
            threading.Thread(target=run, args=(self.direct_close, descriptor, "batch-1", used_secret))
            for _ in range(2)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertEqual(outcomes.count("ok"), 1, outcomes)
        batches, problems = acceptance_policy.read_sampling_events(self.workspace, descriptor)
        self.assertEqual(problems, [])
        self.assertEqual(
            [e["sequence"] for e in batches["batch-1"]["events"]], [1, 2, 3]
        )

    def test_record_spot_check_lock_prevents_confirm_past_a_pending_reject(self):
        self.signed_policy_with_rate()
        code, out, err = self.verify()
        self.assertEqual(code, 0, out + err)
        verification = json.loads(out)["records"][0]
        self.run_batch([verification["verification_id"]])
        descriptor = self.descriptor()
        original_append = acceptance_policy.append_spot_check
        started = threading.Event()
        release = threading.Event()
        appended_decisions = []

        def slow_append(workspace, record):
            appended_decisions.append(record["decision"])
            started.set()
            release.wait(timeout=10)
            return original_append(workspace, record)

        outcomes = {}

        def worker(name, decision):
            try:
                self.direct_spot(descriptor, verification, decision)
                outcomes[name] = "ok"
            except Exception as exc:  # noqa: BLE001
                outcomes[name] = str(exc)

        with mock.patch.object(acceptance_policy, "append_spot_check", side_effect=slow_append):
            reject_thread = threading.Thread(target=worker, args=("reject", "reject"))
            reject_thread.start()
            self.assertTrue(started.wait(timeout=5))
            confirm_thread = threading.Thread(target=worker, args=("confirm", "confirm"))
            confirm_thread.start()
            time.sleep(0.25)
            # Under the lock the confirm cannot even read the ledger until
            # the reject append finishes, so it cannot reach append.
            self.assertEqual(appended_decisions, ["reject"])
            release.set()
            reject_thread.join(timeout=20)
            confirm_thread.join(timeout=20)
        self.assertEqual(outcomes.get("reject"), "ok", outcomes)
        self.assertIn("terminal", outcomes.get("confirm", ""))
        self.assertEqual(appended_decisions, ["reject"])

    def test_agent_approver_must_match_the_verifier(self):
        descriptor = self.descriptor()
        descriptor["write_set"]["authorized_verifiers"] = [VERIFIER, "verifier-02"]
        mismatched = self.manifest_document(
            [
                self.default_declaration(
                    approver={"identity": "verifier-02", "run_id": "run-verifier", "kind": "agent"}
                )
            ]
        )
        with self.assertRaisesRegex(
            acceptance_policy.AcceptanceError, "agent approver identity"
        ):
            acceptance_policy.validate_stage_manifest(mismatched, descriptor)
        different_run = self.manifest_document(
            [
                self.default_declaration(
                    approver={"identity": VERIFIER, "run_id": "run-other", "kind": "agent"}
                )
            ]
        )
        with self.assertRaisesRegex(acceptance_policy.AcceptanceError, "run_id"):
            acceptance_policy.validate_stage_manifest(different_run, descriptor)

    def test_check_stage_replays_sampling_batch_and_confirm(self):
        self.signed_policy_with_rate()
        self.pin_manifest(self.manifest_document())
        self.assertEqual(self.verify()[0], 0)
        code, out, err = self.check_stage()
        self.assertEqual(code, 3, out + err)
        item = json.loads(out)["artifacts"][0]
        self.assertEqual(item["status"], "pending-human")
        self.assertEqual(item["reasons"][0]["code"], "sampling-not-covered")
        self.assertIn("spot-check-batch", item["next_action"]["command"])

        verification_id = item["verification_id"]
        self.assertEqual(self.open_batch()[0], 0)
        # An opened batch has no sealed candidate manifest yet, so the
        # candidate is still not covered; both states carry the batch remedy.
        code, out, err = self.check_stage()
        self.assertEqual(code, 3, out + err)
        item = json.loads(out)["artifacts"][0]
        self.assertEqual(item["status"], "pending-human")
        self.assertEqual(item["reasons"][0]["code"], "sampling-not-covered")
        self.assertIn("spot-check-batch", item["next_action"]["command"])

        self.assertEqual(self.seal_batch([verification_id])[0], 0)
        code, out, err = self.check_stage()
        self.assertEqual(code, 3, out + err)
        item = json.loads(out)["artifacts"][0]
        self.assertEqual(item["status"], "pending-human")
        self.assertEqual(item["reasons"][0]["code"], "sampling-pending")
        self.assertEqual(self.close_batch()[0], 0)

        code, out, err = self.check_stage()
        self.assertEqual(code, 3, out + err)
        item = json.loads(out)["artifacts"][0]
        self.assertEqual(item["status"], "pending-human")
        self.assertEqual(item["reasons"][0]["code"], "spot-check-pending")
        command = item["next_action"]["command"]
        self.assertIn("spot-check-approval", command)
        self.assertIn("--decision confirm", command)
        self.assertIn(verification_id, command)

        self.assertEqual(self.spot_check(verification_id, "confirm")[0], 0)
        code, out, err = self.check_stage()
        self.assertEqual(code, 0, out + err)
        item = json.loads(out)["artifacts"][0]
        self.assertEqual(item["status"], "ready")
        self.assertEqual(item["reasons"][0]["code"], "verification-passed")
        approve_args = shlex.split(item["next_action"]["command"])
        self.assertEqual(approve_args[approve_args.index("--approver") + 1], VERIFIER)
        self.assertEqual(self.approve()[0], 0)
        code, out, err = self.check_stage()
        self.assertEqual(code, 0, out + err)
        self.assertEqual(json.loads(out)["artifacts"][0]["status"], "complete")

    def test_check_stage_reject_points_at_fresh_verification_not_confirm(self):
        self.signed_policy_with_rate()
        self.pin_manifest(self.manifest_document())
        self.assertEqual(self.verify()[0], 0)
        verification_id = json.loads(self.verification_files()[0].read_text())["verification_id"]
        self.run_batch([verification_id])
        self.assertEqual(self.spot_check(verification_id, "reject")[0], 0)
        code, out, err = self.check_stage()
        self.assertEqual(code, 3, out + err)
        item = json.loads(out)["artifacts"][0]
        self.assertEqual(item["status"], "pending-human")
        self.assertEqual(item["reasons"][0]["code"], "spot-check-rejected")
        self.assertIn("verify-stage", item["next_action"]["command"])
        self.assertNotIn("--decision confirm", item["next_action"]["command"])

    def test_verify_stage_writes_record_when_manifest_check_is_missing(self):
        declaration = self.default_declaration(
            required_checks=["validate", "callsite-decisions"]
        )
        self.pin_manifest(self.manifest_document([declaration]))
        code, out, err = self.verify()
        self.assertEqual(code, 1, out + err)
        self.assertEqual(len(self.verification_files()), 1)
        self.assertIn("does not satisfy the signed stage manifest", out + err)
        self.assertIn("callsite-decisions", out + err)
        record = json.loads(self.verification_files()[0].read_text())
        # #299: the stored record must not read `pass` to consumers that
        # trust the result alone (grant reader, call-site lane, sampling).
        self.assertEqual(record["result"], "fail")
        self.assertEqual(
            record["verification_id"], acceptance_policy.verification_id_for(record)
        )
        self.assertEqual(
            record["record_sha256"], acceptance_policy.verification_record_hash(record)
        )
        self.assertNotIn(
            record["verification_id"],
            write_authorization.passing_verification_ids(self.workspace, self.descriptor()),
        )
        code, out, err = self.check_stage()
        self.assertEqual(code, 1, out + err)
        item = json.loads(out)["artifacts"][0]
        self.assertEqual(item["status"], "blocked")
        # #299 review: check-stage still names the missing check (it used to
        # collapse to a stale-record reason with a verify-stage that cannot help).
        self.assertEqual(item["reasons"][0]["code"], "required-check-missing")
        self.assertIsNone(item["next_action"])

    def test_passing_verification_ids_reads_each_ledger_once_per_call(self):
        self.signed_policy_with_rate()
        code, out, err = self.verify()
        self.assertEqual(code, 0, out + err)
        first = json.loads(self.verification_files()[0].read_text())
        second = json.loads(json.dumps(first))
        other_rel = "crates/scheduler/specs/extra-boundary.json"
        other_draft = self.workspace / (other_rel + ".draft")
        other_draft.write_text("{}\n")
        second["artifact"]["path"] = other_rel
        second["artifact"]["sha256"] = acceptance_policy.sha256_bytes(other_draft.read_bytes())
        second["verifier"]["run_id"] = "run-verifier-2"
        second["verification_id"] = acceptance_policy.verification_id_for(second)
        second["record_sha256"] = acceptance_policy.verification_record_hash(second)
        acceptance_policy.write_verification_record(self.workspace, second)
        self.run_batch([first["verification_id"], second["verification_id"]])
        self.assertEqual(self.spot_check(first["verification_id"], "confirm")[0], 0)
        self.assertEqual(self.spot_check(second["verification_id"], "confirm")[0], 0)
        descriptor = self.descriptor()
        acceptance_policy.clear_policy_cache()
        with mock.patch.object(
            acceptance_policy,
            "verify_sampling_event",
            wraps=acceptance_policy.verify_sampling_event,
        ) as sampling_verify, mock.patch.object(
            acceptance_policy,
            "verify_spot_check_signature",
            wraps=acceptance_policy.verify_spot_check_signature,
        ) as spot_verify:
            backing = write_authorization.passing_verification_ids(
                self.workspace, descriptor
            )
        self.assertIn(first["verification_id"], backing)
        self.assertIn(second["verification_id"], backing)
        self.assertEqual(sampling_verify.call_count, 3)
        self.assertEqual(spot_verify.call_count, 2)

    def test_check_stage_scan_skips_symlinks_and_vendored_target_trees(self):
        self.pin_manifest(self.manifest_document())
        boundary_dir = self.workspace / "crates/scheduler/specs/_boundaries"
        draft = self.workspace / (BOUNDARY_REL + ".draft")
        os.symlink(draft, boundary_dir / "linked.json")
        os.symlink(draft, self.workspace / "crates/scheduler/specs/linked.draft")
        for tree in ("vendor", "vendored", "target"):
            path = self.workspace / tree / "x.draft"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("{}\n")
        code, out, err = self.check_stage()
        report = json.loads(out)
        by_name = {item["artifact"]: item for item in report["artifacts"]}
        # #299: vendored/target trees no manifest pattern targets stay pruned,
        # but a symlink is named as blocked instead of vanishing.
        self.assertFalse(any(name.startswith(("vendor", "target")) for name in by_name))
        self.assertEqual(
            by_name["crates/scheduler/specs/linked.draft"]["reasons"][0]["code"],
            "symlink-not-followed",
        )
        self.assertEqual(by_name["crates/scheduler/specs/linked.draft"]["status"], "blocked")
        self.assertIn(BOUNDARY_REL, by_name)
        self.assertEqual(code, 1, out + err)

    def test_nested_ledger_lock_does_not_deadlock_on_a_symlinked_workspace(self):
        """#299 review: the re-entrancy key must not change after the mkdir."""
        real = self.workspace / "real-ws"
        real.mkdir()
        link = self.workspace / "link-ws"
        os.symlink(real, link)
        with acceptance_policy._sampling_ledger_lock(link):
            acceptance_policy._append_sampling_event(real, {"x": 1})
        self.assertTrue((real / acceptance_policy.SAMPLING_LEDGER_REL).exists())

    def test_a_symlinked_source_file_under_a_permitted_glob_does_not_block_the_stage(self):
        self.pin_manifest(self.manifest_document())
        src = self.workspace / "crates/scheduler/src"
        src.mkdir(parents=True, exist_ok=True)
        os.symlink(self.workspace / "README.md" if (self.workspace / "README.md").exists() else __file__, src / "lib.rs")
        code, out, err = self.check_stage()
        names = [item["artifact"] for item in json.loads(out)["artifacts"]]
        self.assertNotIn("crates/scheduler/src/lib.rs", names)

    def test_ledger_appenders_take_the_ledger_lock_themselves(self):
        """#299: a direct caller of the low-level appenders is serialized too."""
        import threading as _threading

        done = _threading.Event()

        def append():
            acceptance_policy._append_sampling_event(self.workspace, {"x": 1})
            done.set()

        with acceptance_policy._sampling_ledger_lock(self.workspace):
            worker = _threading.Thread(target=append)
            worker.start()
            self.assertFalse(done.wait(0.5), "appender ignored the held ledger lock")
        worker.join(5)
        self.assertTrue(done.is_set())



@unittest.skipUnless(SSH_KEYGEN, "ssh-keygen is required to sign a policy")
class Acceptance306RegisteredAgentTest(AcceptanceFixture):
    """Chainlink #306: explicit registered-agent separation mode."""

    def write_registered_policy(
        self,
        *,
        tier="low",
        authority="verifier-agent-allowed",
        spot_check_rate=0.1,
        separation="registered-agent",
    ):
        document = _policy_document(
            rules=[
                {
                    "artifact_kind": "boundary",
                    "risk_tier": tier,
                    "authority": authority,
                }
            ],
            artifact_risk_tiers=[
                {
                    "path_glob": "crates/*/specs/_boundaries/*.json",
                    "risk_tier": tier,
                }
            ],
            spot_check_rate=spot_check_rate,
            separation=separation,
        )
        self.write_json(self.workspace / POLICY_REL, document)
        code, out, err = self.sign()
        self.assertEqual(code, 0, out + err)

    def register_both(self):
        self.assertEqual(self.register("author", AUTHOR, "run-author", model="author-model")[0], 0)
        self.assertEqual(self.register("verifier", VERIFIER, "run-verifier")[0], 0)

    def registrations(self):
        path = self.workspace / acceptance_policy.AGENT_REGISTRATIONS_REL
        return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]

    def test_register_agent_appends_a_self_hashed_row(self):
        code, out, err = self.register("author", AUTHOR, "run-author", model="m1")
        self.assertEqual(code, 0, out + err)
        rows = self.registrations()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["role"], "author")
        self.assertEqual(row["identity"], AUTHOR)
        self.assertEqual(row["run_id"], "run-author")
        self.assertEqual(row["model"], "m1")
        self.assertEqual(row["pid"], os.getpid())
        self.assertIn("ppid", row)
        self.assertIn("registered_at", row)
        self.assertIn("process_start_time", row)
        self.assertEqual(row["registration_id"], acceptance_policy.agent_registration_id_for(row))
        self.assertEqual(row["registration_hash"], acceptance_policy.agent_registration_hash(row))
        # Editing the row in place breaks the self-hash on read.
        row["role"] = "verifier"
        path = self.workspace / acceptance_policy.AGENT_REGISTRATIONS_REL
        path.write_text(json.dumps(row) + "\n")
        entries, problems = acceptance_policy.read_agent_registrations(self.workspace)
        self.assertEqual(entries, [])
        self.assertTrue(problems)

    def test_registered_agent_single_user_verify_approve_audit(self):
        self.write_registered_policy()
        with mock.patch.object(
            acceptance_policy, "current_os_identity", return_value=dict(AUTHOR_OS)
        ):
            self.register_both()
            code, out, err = self.verify()
            self.assertEqual(code, 0, out + err)
            record = json.loads(self.verification_files()[0].read_text())
            # A same-OS-user record is usable in registered-agent mode.
            self.assertEqual(record["author"]["uid"], record["verifier"]["uid"])
            batch = self.run_batch([record["verification_id"]])
            selected_ids = [
                item["verification_id"]
                for item in (batch.get("selected") or [])
                if isinstance(item, dict)
            ]
            if record["verification_id"] in selected_ids:
                self.assertEqual(self.spot_check(record["verification_id"], "confirm")[0], 0)
            code, out, err = self.approve()
            self.assertEqual(code, 0, out + err)
        row = self.approval_rows()[-1]
        self.assertIn("agent_registrations", row)
        regs = {r["role"]: r["registration_id"] for r in self.registrations()}
        self.assertEqual(row["agent_registrations"], {"author": regs["author"], "verifier": regs["verifier"]})
        audit_code, audit_out, audit_err = self.audit()
        self.assertEqual(audit_code, 0, audit_out + audit_err)
        audit = json.loads(audit_out)
        self.assertEqual(audit["separation_mode"], "registered-agent")
        approval = audit["approvals"][-1]
        self.assertEqual(approval["agent_registrations"], row["agent_registrations"])
        self.assertEqual(approval["author_registration_id"], regs["author"])
        self.assertEqual(approval["verifier_registration_id"], regs["verifier"])
        doctor_code, doctor_out, doctor_err = self.run_cli("doctor", "acceptance", "--json")
        self.assertEqual(doctor_code, 0, doctor_out + doctor_err)
        report = json.loads(doctor_out)
        self.assertEqual(report["separation_mode"], "registered-agent")
        self.assertIn("self-declared", report["separation_mode_note"])
        self.assertIn("signing_key_exposure", report)
        self.assertEqual(report["registrations"]["without_activity"], [])

    def test_unregistered_author_and_verifier_are_refused_with_remedy(self):
        self.write_registered_policy()
        code, out, err = self.register("verifier", VERIFIER, "run-verifier")
        self.assertEqual(code, 0, out + err)
        code, out, err = self.verify()
        self.assertEqual(code, 1)
        text = out + err
        self.assertIn(acceptance_policy.REG_AUTHOR_UNREGISTERED, text)
        self.assertIn("register-agent", text)

        # Now register the author but point the verifier at a different run
        # so it is unregistered.
        self.assertEqual(self.register("author", AUTHOR, "run-author")[0], 0)
        code, out, err = self.verify(verifier_run="run-unregistered")
        self.assertEqual(code, 1)
        text = out + err
        self.assertIn(acceptance_policy.REG_VERIFIER_UNREGISTERED, text)
        self.assertIn("register-agent", text)

    def test_role_mismatch_is_refused(self):
        self.write_registered_policy()
        # Register the verifier identity as an author for its run.
        self.assertEqual(self.register("author", AUTHOR, "run-author")[0], 0)
        self.assertEqual(self.register("author", VERIFIER, "run-verifier")[0], 0)
        code, out, err = self.verify()
        self.assertEqual(code, 1)
        text = out + err
        self.assertIn(acceptance_policy.REG_VERIFIER_ROLE_MISMATCH, text)
        self.assertIn("register-agent", text)

    def test_same_identity_registered_under_both_roles_is_refused(self):
        self.write_registered_policy()
        self.assertEqual(self.register("author", AUTHOR, "run-author")[0], 0)
        self.assertEqual(self.register("verifier", AUTHOR, "run-verifier")[0], 0)
        descriptor = json.loads(self.descriptor_path.read_text())
        descriptor["write_set"]["authorized_verifiers"] = [VERIFIER, AUTHOR]
        self.write_json(self.descriptor_path, descriptor)
        code, out, err = self.verify(verifier=AUTHOR)
        self.assertEqual(code, 1)
        text = out + err
        self.assertTrue(
            acceptance_policy.REG_IDENTITY_CONFLICT in text
            or "equals verifier identity" in text
            or "declared verifier-agent" in text
        )

    def test_registration_after_the_record_is_refused(self):
        self.write_registered_policy()
        self.register_both()
        self.assertEqual(self.verify()[0], 0)
        # Replace the ledger with registrations written after the record.
        time.sleep(0.02)
        path = self.workspace / acceptance_policy.AGENT_REGISTRATIONS_REL
        path.unlink()
        self.register_both()
        code, out, err = self.approve()
        self.assertEqual(code, 3, out + err)
        result = json.loads(out)["results"][0]
        self.assertEqual(result["status"], "pending-human")
        self.assertEqual(result["reason_code"], acceptance_policy.REG_AFTER_RECORD)
        self.assertIn("register-agent", result["reason"])
        pending_file = next(
            (self.workspace / "ci/results/pending_human_steps").glob("*.json")
        )
        self.assertIn("verify-stage", json.loads(pending_file.read_text())["command"])
        self.assertTrue((self.workspace / (BOUNDARY_REL + ".draft")).exists())

    def test_medium_tier_under_registered_agent_goes_human(self):
        self.write_registered_policy(tier="medium")
        self.register_both()
        self.assertEqual(self.verify()[0], 0)
        code, out, err = self.approve()
        self.assertEqual(code, 3, out + err)
        result = json.loads(out)["results"][0]
        self.assertEqual(result["status"], "pending-human")
        self.assertFalse((self.workspace / BOUNDARY_REL).exists())

    def test_policy_flip_without_human_signature_is_refused(self):
        self.write_registered_policy()
        document = json.loads((self.workspace / POLICY_REL).read_text())
        document["separation"] = "os-user"
        self.write_json(self.workspace / POLICY_REL, document)
        code, out, err = self.verify()
        self.assertEqual(code, 1)
        self.assertIn("changed since it was signed", out + err)

    def test_spot_check_rate_zero_under_registered_agent_is_refused(self):
        document = _policy_document(
            separation="registered-agent", spot_check_rate=0
        )
        with self.assertRaisesRegex(acceptance_policy.AcceptanceError, "spot_check_rate"):
            acceptance_policy.validate_policy_rules(document)
        self.write_json(self.workspace / POLICY_REL, document)
        code, out, err = self.sign()
        self.assertEqual(code, 2, out + err)
        self.assertIn("spot_check_rate", err)

    def test_doctor_reports_unregistered_role_mismatch_and_unused_registrations(self):
        self.write_registered_policy()
        # Only an extra registration that never acts; the record's actors are
        # therefore unregistered.
        self.assertEqual(self.register("verifier", VERIFIER, "run-extra")[0], 0)
        self.synthetic_verification(
            draft=self.workspace / (BOUNDARY_REL + ".draft"),
            target_rel=BOUNDARY_REL,
            kind="boundary",
            risk_tier="low",
        )
        code, out, err = self.run_cli("doctor", "acceptance", "--json")
        self.assertEqual(code, 0, out + err)
        report = json.loads(out)
        self.assertEqual(report["separation_mode"], "registered-agent")
        self.assertTrue(report["registrations"]["unregistered"])
        self.assertTrue(report["registrations"]["without_activity"])
        self.assertTrue(
            any(
                f["code"] == "registered-agent-without-activity"
                for f in report["findings"]
            )
        )


@unittest.skipUnless(SSH_KEYGEN, "ssh-keygen is required to sign a policy")
class Acceptance308RegisteredAgentNitsTest(AcceptanceFixture):
    """Chainlink #308: review nits from #306 (registered-agent mode)."""

    def write_registered_policy(
        self,
        *,
        tier="low",
        authority="verifier-agent-allowed",
        spot_check_rate=0.1,
        separation="registered-agent",
        extra_rules=None,
    ):
        rules = [
            {
                "artifact_kind": "boundary",
                "risk_tier": tier,
                "authority": authority,
            }
        ]
        if extra_rules:
            rules.extend(extra_rules)
        document = _policy_document(
            rules=rules,
            artifact_risk_tiers=[
                {
                    "path_glob": "crates/*/specs/_boundaries/*.json",
                    "risk_tier": tier,
                }
            ],
            spot_check_rate=spot_check_rate,
            separation=separation,
        )
        self.write_json(self.workspace / POLICY_REL, document)
        code, out, err = self.sign()
        self.assertEqual(code, 0, out + err)

    def register_both(self):
        self.assertEqual(self.register("author", AUTHOR, "run-author", model="author-model")[0], 0)
        self.assertEqual(self.register("verifier", VERIFIER, "run-verifier")[0], 0)

    def test_doctor_skips_same_user_verification_finding_in_registered_agent_mode(self):
        self.write_registered_policy()
        self.register_both()
        with (
            mock.patch.object(
                acceptance_policy, "file_owner_identity", return_value=dict(AUTHOR_OS)
            ),
            mock.patch.object(
                acceptance_policy, "current_os_identity", return_value=dict(AUTHOR_OS)
            ),
        ):
            code, out, err = self.verify()
            self.assertEqual(code, 0, out + err)
        code, out, err = self.run_cli("doctor", "acceptance", "--json")
        self.assertEqual(code, 0, out + err)
        report = json.loads(out)
        self.assertEqual(report["separation_mode"], "registered-agent")
        self.assertEqual(report["verification"]["same_user"], [])
        codes = [finding["code"] for finding in report["findings"]]
        self.assertNotIn("same-user-verification", codes)

    def test_register_agent_refuses_descriptor_and_signed_policy_human_reviewers(self):
        self.write_registered_policy()
        # Fixture descriptor names "pilot"; the signed policy names "alice".
        for identity in ("pilot", "alice"):
            code, out, err = self.register("verifier", identity, "run-verifier")
            self.assertEqual(code, 2, out + err)
            self.assertIn("human reviewer", err)
        ledger = self.workspace / acceptance_policy.AGENT_REGISTRATIONS_REL
        self.assertFalse(ledger.exists() and ledger.read_text().strip())

    def test_malformed_record_identity_or_run_has_its_own_code_and_reverify_remedy(self):
        self.write_registered_policy()
        descriptor = json.loads(self.descriptor_path.read_text())
        policy = acceptance_policy.load_policy(
            self.workspace, descriptor, policy_path=self.workspace / POLICY_REL
        )
        good_verifier = {"identity": VERIFIER, "run_id": "run-verifier"}
        cases = [
            ({}, good_verifier),
            ({"identity": "", "run_id": "run-author"}, good_verifier),
            ({"identity": AUTHOR, "run_id": 7}, good_verifier),
            ({"identity": AUTHOR, "run_id": "run-author"}, {"identity": VERIFIER}),
        ]
        for author, verifier in cases:
            failure = acceptance_policy.registered_agent_separation_error(
                author,
                verifier,
                policy=policy,
                descriptor=descriptor,
                registrations=[],
                registration_problems=[],
                record_logged_at="2026-12-12T00:00:00+00:00",
            )
            self.assertIsNotNone(failure)
            self.assertEqual(failure.code, acceptance_policy.REG_RECORD_MALFORMED)
            self.assertIn("verify-stage", str(failure))
            self.assertNotIn("register-agent", str(failure))

    def test_pending_remedies_match_each_registered_agent_code(self):
        base = dict(
            stage="stage-3",
            target_rel=BOUNDARY_REL,
            approver=VERIFIER,
            approver_run="run-verifier",
            policy_rel=POLICY_REL,
            risk_tier=None,
        )

        def remedy(code, actor="author"):
            failure = acceptance_policy.SeparationFailure(
                code, f"{code}: failed", actor=actor
            )
            return pipeline._registered_agent_pending_remedy(failure, **base)

        for code in (
            acceptance_policy.REG_IDENTITY_CONFLICT,
            acceptance_policy.REG_IDENTITIES_EQUAL,
            acceptance_policy.REG_RUNS_EQUAL,
        ):
            _reason, command = remedy(code)
            self.assertIn("verify-stage", command)
            self.assertNotIn("register-agent", command)

        reason, command = remedy(acceptance_policy.REG_AFTER_RECORD, "verifier")
        self.assertIn("register-agent", command)
        self.assertIn("--role verifier", command)
        self.assertIn("verify-stage", command)
        self.assertLess(command.index("register-agent"), command.index("verify-stage"))
        self.assertIn("after-record", reason)

        for code in (
            acceptance_policy.REG_AUTHOR_HUMAN,
            acceptance_policy.REG_VERIFIER_HUMAN,
            acceptance_policy.REG_VERIFIER_UNDECLARED,
        ):
            reason, command = remedy(code, "verifier")
            self.assertIn("ligature approve", command)
            self.assertIn("--reviewer", command)
            self.assertNotIn("register-agent", command)

        _reason, malformed_command = remedy(acceptance_policy.REG_RECORD_MALFORMED)
        self.assertIn("verify-stage", malformed_command)
        self.assertNotIn("register-agent", malformed_command)

        ledger_reason, ledger_command = remedy(acceptance_policy.REG_LEDGER_PROBLEM)
        self.assertIn("ligature doctor acceptance", ledger_command)
        self.assertNotIn("verify-stage", ledger_command)
        self.assertNotIn("register-agent", ledger_command)
        self.assertIn("ledger", ledger_reason.lower())
        self.assertIn("repair", ledger_reason.lower())

        # The human-lane hint is always present, even when the failure prose
        # already mentions the human lane.
        human_reason, _human_command = remedy(
            acceptance_policy.REG_VERIFIER_HUMAN, "verifier"
        )
        self.assertIn("descriptor", human_reason)
        self.assertIn("human lane", human_reason)

        # The actor comes from the structured actor field, never a substring
        # derived from the code.
        _reason, no_actor_command = remedy(
            acceptance_policy.REG_AUTHOR_UNREGISTERED, None
        )
        self.assertNotIn("--role author", no_actor_command)
        self.assertNotIn("--role verifier", no_actor_command)

    def test_unmapped_registered_agent_code_falls_back_without_abort(self):
        base = {
            "stage": "stage-3",
            "target_rel": BOUNDARY_REL,
            "approver": VERIFIER,
            "approver_run": "run-verifier",
            "policy_rel": POLICY_REL,
            "risk_tier": None,
        }
        failure = acceptance_policy.SeparationFailure(
            "registered-agent-future-code",
            "raw refusal reason without the code",
            actor="author",
        )
        reason, command = pipeline._registered_agent_pending_remedy(failure, **base)
        self.assertIn("raw refusal reason without the code", reason)
        self.assertIn("registered-agent-future-code", reason)
        self.assertIn("verify-stage", command)

    def test_registered_agent_remedy_code_list_is_exhaustive(self):
        constants = {
            name: value
            for name, value in vars(acceptance_policy).items()
            if name.startswith("REG_") and isinstance(value, str)
        }
        self.assertTrue(constants)
        base = {
            "stage": "stage-3",
            "target_rel": BOUNDARY_REL,
            "approver": VERIFIER,
            "approver_run": "run-verifier",
            "policy_rel": POLICY_REL,
            "risk_tier": None,
        }
        register_verify = {
            "REG_AUTHOR_UNREGISTERED",
            "REG_VERIFIER_UNREGISTERED",
            "REG_AUTHOR_ROLE_MISMATCH",
            "REG_VERIFIER_ROLE_MISMATCH",
            "REG_AFTER_RECORD",
            "REG_INVALID_TIMESTAMP",
        }
        re_verify = {
            "REG_IDENTITY_CONFLICT",
            "REG_IDENTITIES_EQUAL",
            "REG_RUNS_EQUAL",
            "REG_RECORD_MALFORMED",
        }
        human = {
            "REG_AUTHOR_HUMAN",
            "REG_VERIFIER_HUMAN",
            "REG_VERIFIER_UNDECLARED",
        }
        for name, code in constants.items():
            actor = "verifier" if name.startswith("REG_VERIFIER") else "author"
            failure = acceptance_policy.SeparationFailure(
                code, f"{code}: raw reason", actor=actor
            )
            reason, command = pipeline._registered_agent_pending_remedy(failure, **base)
            self.assertIn(code, reason)
            if name in register_verify:
                self.assertIn("register-agent", command)
                self.assertIn("verify-stage", command)
            elif name in re_verify:
                self.assertIn("verify-stage", command)
                self.assertNotIn("register-agent", command)
            elif name in human:
                self.assertIn("ligature approve", command)
                self.assertNotIn("register-agent", command)
            else:
                self.assertEqual(name, "REG_LEDGER_PROBLEM")
                self.assertIn("ligature doctor acceptance", command)

    def test_author_human_remedy_uses_author_specific_text(self):
        failure = acceptance_policy.SeparationFailure(
            acceptance_policy.REG_AUTHOR_HUMAN,
            f"{acceptance_policy.REG_AUTHOR_HUMAN}: identity is the human reviewer",
            actor="author",
        )
        reason, command = pipeline._registered_agent_pending_remedy(
            failure,
            stage="stage-3",
            target_rel=BOUNDARY_REL,
            approver=VERIFIER,
            approver_run="run-verifier",
            policy_rel=POLICY_REL,
            risk_tier=None,
        )
        self.assertIn("ligature approve", command)
        self.assertIn("different author identity", reason)
        self.assertNotIn("declare a distinct verifier", reason)

    def test_passing_verification_ids_reads_registration_ledger_once(self):
        self.write_registered_policy()
        self.register_both()
        self.assertEqual(self.verify()[0], 0)
        record = json.loads(self.verification_files()[0].read_text())
        descriptor = json.loads(self.descriptor_path.read_text())
        copies = []
        for index in range(3):
            copy = dict(record)
            copy["verification_id"] = f"VR-copy-{index}"
            copies.append(copy)
        calls = 0
        original = acceptance_policy.read_agent_registrations

        def counting(workspace):
            nonlocal calls
            calls += 1
            return original(workspace)

        with (
            mock.patch.object(
                acceptance_policy, "read_verification_records", return_value=(copies, [])
            ),
            mock.patch.object(
                acceptance_policy, "read_agent_registrations", side_effect=counting
            ),
        ):
            write_authorization.passing_verification_ids(self.workspace, descriptor)
        self.assertEqual(calls, 1)

    def test_corrupt_registration_ledger_is_surfaced_as_a_ledger_error(self):
        import callsite_decisions

        self.write_registered_policy(
            extra_rules=[
                {
                    "artifact_kind": "callsite-risk-decision",
                    "risk_tier": "low",
                    "authority": "verifier-agent-allowed",
                }
            ]
        )
        descriptor = json.loads(self.descriptor_path.read_text())
        policy = acceptance_policy.load_policy(
            self.workspace, descriptor, policy_path=self.workspace / POLICY_REL
        )
        ledger = self.workspace / acceptance_policy.AGENT_REGISTRATIONS_REL
        ledger.parent.mkdir(parents=True, exist_ok=True)
        ledger.write_text("this is not an agent registration\n")
        manifest = {
            "version": 1,
            "decisions": [
                {
                    "report_id": "crates_scheduler",
                    "callsite_id": "c1",
                    "risk_tier": "low",
                    "rationale": "low-risk intra-concept helper",
                }
            ],
            "reports": {
                "ci/results/c_static/crates_scheduler.json": "sha256:" + "a" * 64
            },
        }
        record = {
            "verification_id": "VR-callsite",
            "result": "pass",
            "stage": "stage-8a",
            "artifact": {
                "path": "ci/results/c_static/crates_scheduler.json",
                "kind": "callsite-risk-decision",
                "risk_tier": "low",
            },
            "inputs": {"callsite_decisions": manifest},
            "policy": {"sha256": policy.sha256},
            "verifier": {"identity": VERIFIER, "run_id": "run-verifier"},
            "author": {"identity": AUTHOR, "run_id": "run-author"},
            "logged_at": "2026-12-12T00:00:00+00:00",
        }
        with self.assertRaises(callsite_decisions.CallsiteDecisionError) as raised:
            callsite_decisions._validate_verifier_lane(
                [{"risk_tier": "low"}],
                VERIFIER,
                record,
                policy,
                workspace_root=self.workspace,
                descriptor=descriptor,
            )
        message = str(raised.exception)
        self.assertIn("registration ledger", message)
        self.assertNotIn("does not prove registered-agent separation", message)

        # authorize_write reports the same ledger error, not a separation refusal.
        ledger.unlink()
        self.register_both()
        self.assertEqual(self.verify()[0], 0)
        stored = json.loads(self.verification_files()[0].read_text())
        ledger.write_text("this is not an agent registration\n")
        with self.assertRaises(write_authorization.WriteAuthorizationError) as raised:
            write_authorization.authorize_write(
                self.workspace,
                issue=283,
                path=BOUNDARY_REL,
                op=write_authorization.OP_WRITE,
                issuer=VERIFIER,
                issuer_kind=write_authorization.ISSUER_KIND_VERIFIER_AGENT,
                one_shot=True,
                note=f"acceptance verification={stored['verification_id']}",
                descriptor=descriptor,
                verification_record=stored,
            )
        self.assertIn("registration ledger", str(raised.exception))
        self.assertNotIn("cannot authorize a grant", str(raised.exception))

    def test_one_corrupt_registration_line_is_reported_once_and_skips_per_record_checks(self):
        self.write_registered_policy()
        self.register_both()
        self.assertEqual(self.verify()[0], 0)
        record_path = self.verification_files()[0]
        shutil.copyfile(record_path, record_path.with_name("duplicate-record.json"))
        ledger = self.workspace / acceptance_policy.AGENT_REGISTRATIONS_REL
        with ledger.open("a") as stream:
            stream.write("not json\n")
        code, out, err = self.run_cli("doctor", "acceptance", "--json")
        self.assertEqual(code, 0, out + err)
        report = json.loads(out)
        codes = [finding["code"] for finding in report["findings"]]
        self.assertEqual(codes.count("unusable-agent-registration"), 1)
        self.assertEqual(codes.count(acceptance_policy.REG_LEDGER_PROBLEM), 0)
        self.assertIn("record_failures", report["registrations"])

    def test_doctor_emits_record_failures_for_non_role_registration_errors(self):
        self.write_registered_policy()
        self.register_both()
        self.assertEqual(self.verify()[0], 0)
        time.sleep(0.02)
        ledger = self.workspace / acceptance_policy.AGENT_REGISTRATIONS_REL
        ledger.unlink()
        self.register_both()
        code, out, err = self.run_cli("doctor", "acceptance", "--json")
        self.assertEqual(code, 0, out + err)
        report = json.loads(out)
        failures = report["registrations"].get("record_failures") or []
        self.assertTrue(
            any(item["code"] == acceptance_policy.REG_AFTER_RECORD for item in failures)
        )

    def test_doctor_buckets_registration_failures_by_explicit_constants(self):
        self.write_registered_policy()
        self.register_both()
        self.synthetic_verification(
            draft=self.workspace / (BOUNDARY_REL + ".draft"),
            target_rel=BOUNDARY_REL,
            kind="boundary",
            risk_tier="low",
        )
        # A code containing the substrings "role" and "unregistered" but not
        # one of the explicit REG_* constants must stay in record_failures.
        fake_code = "registered-agent-role-unregistered-probe"
        fake = acceptance_policy.SeparationFailure(fake_code, f"{fake_code}: probe")
        descriptor = json.loads(self.descriptor_path.read_text())
        with mock.patch.object(
            acceptance_policy, "registered_agent_separation_error", return_value=fake
        ):
            report = acceptance_policy.acceptance_doctor(
                self.workspace,
                descriptor,
                self.descriptor_path,
                policy_path=self.workspace / POLICY_REL,
            )
        registrations = report["registrations"]
        self.assertEqual(registrations["role_mismatched"], [])
        self.assertEqual(registrations["unregistered"], [])
        self.assertTrue(
            any(item["code"] == fake_code for item in registrations["record_failures"])
        )

    def test_doctor_buckets_identity_conflict_separately(self):
        self.write_registered_policy()
        # Register one identity as both author and verifier so the record
        # carries a genuine dual-role identity conflict.
        self.assertEqual(self.register("author", AUTHOR, "run-author")[0], 0)
        self.assertEqual(self.register("verifier", AUTHOR, "run-verifier")[0], 0)
        self.assertEqual(self.register("verifier", VERIFIER, "run-verifier")[0], 0)
        self.synthetic_verification(
            draft=self.workspace / (BOUNDARY_REL + ".draft"),
            target_rel=BOUNDARY_REL,
            kind="boundary",
            risk_tier="low",
        )
        code, out, err = self.run_cli("doctor", "acceptance", "--json")
        self.assertEqual(code, 0, out + err)
        report = json.loads(out)
        registrations = report["registrations"]
        conflicts = registrations.get("identity_conflicts") or []
        self.assertTrue(
            any(
                item["code"] == acceptance_policy.REG_IDENTITY_CONFLICT
                for item in conflicts
            )
        )
        self.assertNotIn(
            acceptance_policy.REG_IDENTITY_CONFLICT,
            [item["code"] for item in registrations["role_mismatched"]],
        )
        self.assertNotIn(
            acceptance_policy.REG_IDENTITY_CONFLICT,
            [item["code"] for item in registrations["record_failures"]],
        )
        findings = [
            item
            for item in report["findings"]
            if item["code"] == acceptance_policy.REG_IDENTITY_CONFLICT
        ]
        self.assertTrue(findings)
        self.assertIn("distinct identity", findings[0]["message"])

        code, out, err = self.run_cli("doctor", "acceptance")
        self.assertEqual(code, 0, out + err)
        self.assertIn("- identity conflict:", out)
        self.assertIn(acceptance_policy.REG_IDENTITY_CONFLICT, out)
        self.assertNotIn("- role-mismatched:", out)

    def test_register_agent_uses_custom_descriptor_path_for_human_reviewer(self):
        custom = json.loads(self.descriptor_path.read_text())
        custom["review"]["reviewer"] = "custom-human"
        custom_path = self.workspace / "alt-descriptor.json"
        self.write_json(custom_path, custom)
        code, out, err = self.run_cli(
            "--descriptor",
            str(custom_path),
            "register-agent",
            "--role",
            "verifier",
            "--identity",
            "custom-human",
            "--run",
            "run-verifier",
        )
        self.assertEqual(code, 2, out + err)
        self.assertIn("human reviewer", err)
        ledger = self.workspace / acceptance_policy.AGENT_REGISTRATIONS_REL
        self.assertFalse(ledger.exists() and ledger.read_text().strip())

    def test_register_agent_uses_custom_policy_path_for_human_reviewer(self):
        alt_policy_rel = "docs/alt-acceptance-policy.json"
        descriptor = json.loads(self.descriptor_path.read_text())
        descriptor["write_set"]["protected_roots"] = list(
            dict.fromkeys(
                list(descriptor["write_set"]["protected_roots"]) + [alt_policy_rel]
            )
        )
        self.write_json(self.descriptor_path, descriptor)
        self.write_json(self.workspace / alt_policy_rel, _policy_document())
        code, out, err = self.sign(reviewer="bob", policy=alt_policy_rel)
        self.assertEqual(code, 0, out + err)
        code, out, err = self.run_cli(
            "register-agent",
            "--policy",
            alt_policy_rel,
            "--role",
            "verifier",
            "--identity",
            "bob",
            "--run",
            "run-verifier",
        )
        self.assertEqual(code, 2, out + err)
        self.assertIn("human reviewer", err)

    def test_register_agent_warns_when_human_reviewer_check_cannot_load_descriptor(self):
        self.descriptor_path.unlink()
        code, out, err = self.register("verifier", "some-agent", "run-verifier")
        self.assertEqual(code, 0, out + err)
        self.assertIn("warning", err.lower())
        self.assertIn("descriptor", err.lower())
        self.assertIn("human-reviewer", err.lower())

    def test_register_agent_warns_when_human_reviewer_check_cannot_load_policy(self):
        self.write_registered_policy()
        policy_path = self.workspace / POLICY_REL
        policy_path.write_text(policy_path.read_text() + "\n", encoding="utf-8")
        code, out, err = self.register("verifier", "some-agent", "run-verifier")
        self.assertEqual(code, 0, out + err)
        self.assertIn("warning", err.lower())
        self.assertIn("policy", err.lower())
        self.assertIn("human-reviewer", err.lower())
